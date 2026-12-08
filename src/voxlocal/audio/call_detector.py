"""
Layered Automatic Meeting & Call Detection Engine for VoxLocal.
Detects active meeting participation across:
- Microsoft Teams (Desktop & Web): isolates dedicated Call Stage windows from hub chat/calendar tabs.
- Zoom (Desktop): isolates meeting/webinar windows from launcher/home screen.
- Google Meet (Chrome/Edge): detects live Meet tabs via LocalBrowserTabCaptureBridge or window title.
- Webex.
State Machine transitions:
NOT_RUNNING -> APPLICATION_DETECTED -> MEETING_SUSPECTED -> MEETING_CONFIRMED -> AWAITING_USER_DECISION -> RECORDING -> MEETING_ENDED
Features:
- Stable session deduplication via meeting_session_id (resizing, moving, or layout changes do not re-prompt).
- Layered detection (window discovery, UI classification, mic consent registry verification).
- 100% offline, local Windows APIs (zero cloud dependency).
"""
from __future__ import annotations
import atexit
import ctypes
from ctypes import wintypes
from enum import Enum
import json
import re
import threading
import time
import weakref
import winreg
from dataclasses import dataclass, field
from typing import Dict, List, Optional, Set, Tuple
from voxlocal.core.logger import get_logger
logger = get_logger("audio.calls")
user32 = ctypes.windll.user32
kernel32 = ctypes.windll.kernel32
WNDENUMPROC = ctypes.WINFUNCTYPE(wintypes.BOOL, wintypes.HWND, wintypes.LPARAM)
WINEVENTPROC = ctypes.WINFUNCTYPE(
    None,
    wintypes.HANDLE,
    wintypes.DWORD,
    wintypes.HWND,
    wintypes.LONG,
    wintypes.LONG,
    wintypes.DWORD,
    wintypes.DWORD,
)

user32.SetWinEventHook.argtypes = [
    wintypes.DWORD,
    wintypes.DWORD,
    wintypes.HMODULE,
    WINEVENTPROC,
    wintypes.DWORD,
    wintypes.DWORD,
    wintypes.DWORD,
]
user32.SetWinEventHook.restype = wintypes.HANDLE
user32.UnhookWinEvent.argtypes = [wintypes.HANDLE]
user32.UnhookWinEvent.restype = wintypes.BOOL
kernel32.OpenProcess.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
kernel32.OpenProcess.restype = wintypes.HANDLE
kernel32.CloseHandle.argtypes = [wintypes.HANDLE]
kernel32.CloseHandle.restype = wintypes.BOOL

_ACTIVE_WINEVENT_HOOKS: Dict[int, object] = {}
_ACTIVE_CALL_DETECTORS: "weakref.WeakSet[CallDetector]" = weakref.WeakSet()


def _cleanup_all_winevent_hooks() -> None:
    """Safely unhook any registered WinEvent listeners before process/test teardown."""
    for det in list(_ACTIVE_CALL_DETECTORS):
        try:
            det.stop_winevent_listener()
        except Exception:
            pass
    for h_val in list(_ACTIVE_WINEVENT_HOOKS.keys()):
        try:
            ok = bool(user32.UnhookWinEvent(wintypes.HANDLE(h_val)))
            if ok:
                _ACTIVE_WINEVENT_HOOKS.pop(h_val, None)
        except Exception:
            pass


atexit.register(_cleanup_all_winevent_hooks)

def is_pid_alive(pid: Optional[int]) -> bool:
    if not pid or pid <= 0:
        return False
    h = kernel32.OpenProcess(0x1000, False, pid)
    if h:
        kernel32.CloseHandle(h)
        return True
    return False
CONSENT_KEY = (
    r"Software\Microsoft\Windows\CurrentVersion\CapabilityAccessManager\ConsentStore\microphone"
)
# (substring in registry key, lowercase) -> (friendly name, is_browser)
CALL_APPS: List[Tuple[str, str, bool]] = [
    ("zoom.exe", "Zoom", False),
    ("cpthost.exe", "Zoom", False),
    ("msteams_", "Microsoft Teams", False),
    ("ms-teams.exe", "Microsoft Teams", False),
    ("msteams.exe", "Microsoft Teams", False),
    ("#teams.exe", "Microsoft Teams", False),
    ("teams.exe", "Microsoft Teams", False),
    ("webex", "Webex", False),
    ("atmgr.exe", "Webex", False),
    ("ciscocollabhost", "Webex", False),
    ("skype", "Skype", False),
    ("discord.exe", "Discord", False),
    ("whatsapp", "WhatsApp", False),
    ("telegram", "Telegram", False),
    ("chrome.exe", "Browser call (Meet/Web)", True),
    ("msedge.exe", "Browser call (Meet/Web)", True),
    ("firefox.exe", "Browser call (Meet/Web)", True),
    ("brave.exe", "Browser call (Meet/Web)", True),
    ("comet.exe", "Browser call (Meet/Web)", True),
    ("opera.exe", "Browser call (Meet/Web)", True),
]
IGNORE = ("python", "voxlocal", "soundrecorder", "read_ai", "nvcontainer", "msedgewebview2")
NATIVE_MIN_SEC = 2.5
BROWSER_MIN_SEC = 10.0
END_GRACE_SEC = 12.0

class MeetingDetectorState(str, Enum):
    NOT_RUNNING = "NOT_RUNNING"
    APPLICATION_DETECTED = "APPLICATION_DETECTED"
    MEETING_SUSPECTED = "MEETING_SUSPECTED"
    MEETING_CONFIRMED = "MEETING_CONFIRMED"
    AWAITING_USER_DECISION = "AWAITING_USER_DECISION"
    RECORDING = "RECORDING"
    MEETING_ENDED = "MEETING_ENDED"


class MeetingLifecycleState(str, Enum):
    """Explicit 10-state Meeting Studio recording lifecycle state machine."""
    NO_MEETING_DETECTED = "no_meeting_detected"
    MEETING_DETECTED = "meeting_detected"
    AWAITING_CONFIRMATION = "awaiting_confirmation"
    PREPARING_CAPTURE = "preparing_capture"
    RECORDING = "recording"
    TEMPORARILY_INTERRUPTED = "temporarily_interrupted"
    MEETING_ENDING = "meeting_ending"
    FINALIZING = "finalizing"
    COMPLETED = "completed"
    FAILED = "failed"


@dataclass
class MeetingSessionInfo:
    """Stable metadata describing an ongoing detected meeting session."""
    session_id: str                      # Stable across window moves/resizes (e.g. "teams_66990_2230116")
    platform: str                        # "Microsoft Teams", "Zoom", "Google Meet", etc.
    window_hwnd: Optional[int]           # HWND of the meeting call stage
    window_title: str                    # Raw title of the call window
    clean_title: str                     # Cleaned, presentation-ready title
    bounds: Tuple[int, int, int, int]    # (left, top, width, height)
    is_call_stage: bool                  # True if verified dedicated call stage window
    mic_active: bool                     # True if application holds Windows mic consent
    pid: Optional[int] = None
    browser_tab_id: Optional[int] = None
    first_detected_at: float = 0.0
    confirmed_at: float = 0.0
    decision: Optional[str] = None       # None, "approved", "dismissed", "ignored"

    @property
    def is_active(self) -> bool:
        """True while this MeetingSessionInfo represents an active detected call."""
        return True

    @property
    def hwnd(self) -> Optional[int]:
        """Alias for window_hwnd used by UI components."""
        return self.window_hwnd
@dataclass

class ActiveCall:
    """Backwards-compatible adapter for existing call detection callers."""
    app_name: str
    key: str
    since: float
    window_hwnd: Optional[int] = None
    window_title: str = ""
    session_id: str = ""

def clean_meeting_title(raw_title: str, platform: str) -> str:
    """Produce a concise, human-readable meeting title free from browser/app suffixes and call prefixes."""
    tl = (raw_title or "").strip()
    if not tl:
        return f"{platform} Meeting"
    # Strip common bracketed call prefixes, e.g. '[Microsoft Teams Call] Vox Testing - 2', '[Teams] Daily Sync'
    tl = re.sub(
        r"^\[\s*(?:microsoft\s+teams|teams|zoom|google\s+meet|meet|webex)?(?:\s*(?:call|meeting))?\s*\]\s*[-:\u2013\u2014]?\s*",
        "",
        tl,
        flags=re.IGNORECASE,
    ).strip()
    tl = re.sub(
        r"^(?:microsoft\s+teams\s+call|teams\s+call|zoom\s+meeting|google\s+meet)\s*[-:\u2013\u2014]\s*",
        "",
        tl,
        flags=re.IGNORECASE,
    ).strip()
    # Strip common leading Teams tab prefixes like 'Chat | ' or 'Meeting | '
    tl = re.sub(
        r"^(?:chat|meeting(?:\s+join)?|calls?|stage)\s*\|\s*",
        "",
        tl,
        flags=re.IGNORECASE,
    ).strip()
    # Strip platform suffixes and trailing meeting annotations like '(Meeting)', '(Call)', '[Call]'
    suffixes = (
        "| microsoft teams",
        "- microsoft teams",
        "microsoft teams",
        "- google chrome",
        "- google meet",
        "- personal - microsoft edge",
        "- work - microsoft edge",
        "- microsoft edge",
        "- edge",
        "- zoom workplace",
        "- zoom",
        "zoom",
    )
    for _ in range(2):
        lower = tl.lower()
        for suff in suffixes:
            if lower.endswith(suff):
                tl = tl[: -len(suff)].strip(" |-\u2013\u2014")
                lower = tl.lower()
                break
        tl = re.sub(
            r"\s*[\(\[]\s*(?:call|meeting|huddle|in call)\s*[\)\]]$",
            "",
            tl,
            flags=re.IGNORECASE,
        ).strip(" |-\u2013\u2014")
    lower = tl.lower()
    # Format Google Meet titles cleanly
    if lower.startswith("meet -"):
        code_part = tl[6:].strip()
        tl = f"Google Meet: {code_part}" if code_part else "Google Meet"
    return tl if tl else f"{platform} Meeting"

_DOCUMENT_VIEWER_EXES: Set[str] = {
    "acrobat.exe",
    "acrord32.exe",
    "foxitpdfreader.exe",
    "foxitreader.exe",
    "sumatrapdf.exe",
    "winword.exe",
    "excel.exe",
    "powerpnt.exe",
    "notepad.exe",
    "notepad++.exe",
    "code.exe",
}

_BROWSER_EXES: Set[str] = {
    "chrome.exe",
    "msedge.exe",
    "firefox.exe",
    "brave.exe",
    "opera.exe",
    "comet.exe",
    "vivaldi.exe",
    "arc.exe",
}

_NON_MEETING_DOC_TITLE_RE = re.compile(
    r"(?:\.(?:pdf|html?|md|txt|docx?|xlsx?|pptx?|csv|json|png|jpe?g|mp4|wav)\b|"
    r"file:///|\badobe\s+acrobat\b|\bfoxit\b|\bsumatrapdf\b|"
    r"\bmeeting\s+minutes\b|\bmeeting\s+report\b|\u2014\s*vox\b|-\s*vox\b)",
    re.IGNORECASE,
)

_NON_MEETING_WEB_PORTAL_RE = re.compile(
    r"(?:developers?\.zoom\.us|marketplace\.zoom\.us|support\.zoom\.(?:us|com)|"
    r"\bapp\s+marketplace\b|\bzoom\s+(?:marketplace|developers?|docs?)\b|"
    r"docs\.zoom\.us|zoom\.us/docs\b|/build-flow/|/app-credentials/|"
    r"zoom\.us/(?:signin|signup|profile|account|billing|meeting(?:/schedule)?|download|pricing|plans|support|contact|test|postattendee|webclient)(?:[/?#\s]|$)|"
    r"zoom\.us/j/\d+\?.*status=|"
    r"\b(?:developer\s+portal|api\s+reference|documentation|build\s+flow|admin\s+center|admin\s+portal)\b|"
    r"\bapp\s+credentials\b|\boauth\b.*\bzoom\b|\bzoom\b.*\bdeveloper\b|"
    r"learn\.microsoft\.com|support\.google\.com|workspace\.google\.com/products|"
    r"docs\.google\.com|drive\.google\.com|mail\.google\.com|github\.com|"
    r"console\.cloud\.google\.com|supabase\.com/dashboard|vercel\.com)",
    re.IGNORECASE,
)

_PRE_JOIN_OR_NON_LIVE_RE = re.compile(
    r"(?:\bready\s+to\s+join\b|\bgetting\s+ready\b|\bask\s+to\s+join\b|"
    r"\bjoin\s+(?:a\s+|this\s+)?meeting\b|\blaunch\s+meeting\b|\bopen\s+zoom\b|\bzoom\s+launcher\b|"
    r"\bchoose\s+your\s+video\b|\bwaiting\s+in\s+the\s+lobby\b|\bin\s+the\s+lobby\b|"
    r"\bwaiting\s+for\s+(?:the\s+)?host\b|\bwaiting\s+room\b|\bwaiting\s+for\s+others\b|"
    r"\bbefore\s+you\s+join\b|\bcheck\s+your\s+audio\b|\btest\s+(?:speaker|mic)\b|"
    r"\bsign\s+in\b|\blog\s+in\b|\bschedule\s+(?:a\s+)?meeting\b|\bnew\s+meeting\b|"
    r"\bmeeting\s+details\b|\bmeeting\s+link\b|\bcreate\s+(?:a\s+)?meeting\b|"
    r"\bpost\s*attendee\b|\byou\s+left\s+the\s+meeting\b|\breturning\s+to\s+home\s+screen\b|"
    r"\bjoining\s+meeting\b|\bconnecting\.\.\.)",
    re.IGNORECASE,
)

_LIVE_ZOOM_BROWSER_PATH_RE = re.compile(
    r"(?:zoom\.us/wc/\d+/(?:start|join)\b|"
    r"\bzoom\s+meeting\b|"
    r"\bzoom\s+webinar\b)",
    re.IGNORECASE,
)

_MEET_SLUG_RE = re.compile(r"\b[a-z]{3}-[a-z]{4}-[a-z]{3}\b", re.IGNORECASE)
_MEET_CODE_TITLE_RE = re.compile(r"\bmeet\s*[-:/]\s*[a-z]{3}-[a-z]{4}-[a-z]{3}\b", re.IGNORECASE)

_ZOOM_NATIVE_CALL_CLASSES: Set[str] = {
    "zpcontentviewwndclass",
    "zpptmainfrmwndclassex",
    "confmultitabcontentwndclass",
}


_COMPACT_OR_PIP_TITLE_RE = re.compile(
    r"(?:\bmeeting\s+compact\s+view\b|\bcompact\s+view\s*\||\bcall\s+monitor\b|"
    r"\bpicture[\s-]+in[\s-]+picture\b|\bfloating\s+meeting\b|\bmini\s+window\b)",
    re.IGNORECASE,
)


def is_compact_or_pip_window(
    plat: str,
    title: str,
    bounds: Tuple[int, int, int, int] = (0, 0, 0, 0),
    ex_style: int = 0,
) -> bool:
    """Return True for Teams/Zoom floating PiP / compact-view companion overlays (never primary call stages)."""
    t = (title or "").strip()
    if t and _COMPACT_OR_PIP_TITLE_RE.search(t):
        return True
    w, h = int(bounds[2] or 0), int(bounds[3] or 0)
    is_topmost = bool(ex_style & 0x00000008)
    plat_low = (plat or "").strip().lower()
    if is_topmost and w > 0 and h > 0 and (w < 540 or h < 360):
        if any(p in plat_low for p in ("teams", "zoom", "meet", "webex")):
            return True
    return False


def is_pre_join_or_non_live_title(title: str) -> bool:
    """Return True when a title indicates pre-join, lobby, launcher, auth, or scheduler UI."""
    t = (title or "").strip()
    if not t:
        return False
    return bool(_PRE_JOIN_OR_NON_LIVE_RE.search(t))


def is_non_meeting_web_portal(title: str) -> bool:
    """Return True when a browser window title points to docs, admin, or marketplace portals."""
    t = (title or "").strip()
    if not t:
        return False
    return bool(_NON_MEETING_WEB_PORTAL_RE.search(t))


def is_live_zoom_browser_title(title: str) -> bool:
    """Return True only when a browser window clearly represents a live Zoom Web Client call."""
    t = (title or "").strip()
    if not t or _NON_MEETING_DOC_TITLE_RE.search(t) or is_non_meeting_web_portal(t) or is_pre_join_or_non_live_title(t):
        return False
    t_low = t.lower()
    if _LIVE_ZOOM_BROWSER_PATH_RE.search(t):
        return True
    # Only accept Zoom Workplace when paired with explicit active-call indicators, never hub/portal tabs.
    if "zoom workplace" in t_low and any(k in t_low for k in ("meeting", "webinar", "screen sharing", "huddle")):
        return True
    return False


def is_live_google_meet_title(title: str) -> bool:
    """Return True only when a browser window shows an active 3-4-3 Google Meet call (never landing/pre-join)."""
    t = (title or "").strip()
    if not t or _NON_MEETING_DOC_TITLE_RE.search(t) or is_non_meeting_web_portal(t) or is_pre_join_or_non_live_title(t):
        return False
    t_low = t.lower()
    if "meet.google.com/" in t_low and _MEET_SLUG_RE.search(t_low):
        return True
    if _MEET_CODE_TITLE_RE.search(t_low):
        return True
    if _MEET_SLUG_RE.search(t_low) and "meet" in t_low:
        return True
    return False


def is_live_teams_browser_title(title: str) -> bool:
    """Return True only when a browser window is a Microsoft Teams web call stage (not Chat/Calendar/Home)."""
    t = (title or "").strip()
    if not t or _NON_MEETING_DOC_TITLE_RE.search(t) or is_non_meeting_web_portal(t) or is_pre_join_or_non_live_title(t):
        return False
    t_low = t.lower()
    if t_low in (
        "microsoft teams",
        "microsoft teams - google chrome",
        "microsoft teams - microsoft edge",
        "microsoft teams - brave",
        "microsoft teams - firefox",
        "microsoft teams - opera",
    ):
        return False
    if is_non_call_hub("Microsoft Teams", t):
        return False
    return any(tok in t_low for tok in ("teams.microsoft.com", "teams.live.com", "| microsoft teams"))


def _is_non_meeting_document_window(title_lower: str, proc_name: str = "") -> bool:
    """True when window is a PDF/document viewer, local exported file tab, or VOX report."""
    proc = (proc_name or "").strip().lower()
    if proc in _DOCUMENT_VIEWER_EXES:
        return True
    tl = (title_lower or "").strip().lower()
    if not tl:
        return False
    return bool(_NON_MEETING_DOC_TITLE_RE.search(tl))


def list_all_meeting_windows(
    include_minimized: bool = True,
    include_non_call_hubs: bool = False,
) -> List[Tuple[int, str, str, Tuple[int, int, int, int]]]:
    """
    Scans and returns all open meeting call windows across
    Zoom, Microsoft Teams, Google Meet (in browsers), and Webex.
    By default excludes non-call hubs (Chat/Calendar/Home), document/PDF viewers,
    and includes minimized active call stages.
    Returns list of (hwnd, platform_name, window_title, (left, top, width, height)).
    """
    candidates: List[Tuple[int, str, str, Tuple[int, int, int, int]]] = []
    hdesk = None
    try:
        hdesk = user32.OpenInputDesktop(0, False, 0x01FF)
    except Exception:
        hdesk = None
    dwmapi = getattr(ctypes.windll, "dwmapi", None)

    def _enum_proc(hwnd, _lparam):
        if not user32.IsWindowVisible(hwnd):
            return True
        if dwmapi:
            try:
                cloaked = ctypes.c_int(0)
                if dwmapi.DwmGetWindowAttribute(wintypes.HWND(hwnd), wintypes.DWORD(14), ctypes.byref(cloaked), ctypes.sizeof(cloaked)) == 0 and cloaked.value:
                    return True
            except Exception:
                pass
        is_iconic = bool(user32.IsIconic(hwnd))
        if is_iconic and not include_minimized:
            return True
        length = user32.GetWindowTextLengthW(hwnd)
        if length <= 0:
            return True
        buf = ctypes.create_unicode_buffer(length + 1)
        user32.GetWindowTextW(hwnd, buf, length + 1)
        title = buf.value.strip()
        title_lower = title.lower()
        # Exclude VoxLocal itself, exact Windows system shells, and non-call apps (avoid substring match on "settings")
        if (
            title_lower in ("settings", "calculator", "program manager", "task switching")
            or any(ign in title_lower for ign in ("voxlocal", "program manager", "task switching"))
        ):
            return True
        if is_iconic:
            rect_left, rect_top, w, h = 0, 0, 1280, 720
        else:
            rect = wintypes.RECT()
            got_bounds = False
            if dwmapi:
                try:
                    res = dwmapi.DwmGetWindowAttribute(
                        wintypes.HWND(hwnd),
                        wintypes.DWORD(9),  # DWMWA_EXTENDED_FRAME_BOUNDS
                        ctypes.byref(rect),
                        ctypes.sizeof(rect),
                    )
                    if res == 0:
                        got_bounds = True
                except Exception:
                    pass
            if not got_bounds:
                user32.GetWindowRect(hwnd, ctypes.byref(rect))
            rect_left, rect_top = rect.left, rect.top
            w = rect.right - rect.left
            h = rect.bottom - rect.top
            # Reject windows smaller than minimum call stage canvas (toasts, mini-prompts)
            if w < 480 or h < 340:
                return True
        # Reject notification toasts and pre-join/lobby prompts (use specific phrases, not bare words like "prompt"/"alert")
        if (
            is_compact_or_pip_window("", title, (rect_left, rect_top, w, h))
            or is_pre_join_or_non_live_title(title)
            or is_non_meeting_web_portal(title)
            or any(skip in title_lower for skip in (
            "waiting in the lobby",
            "in the lobby",
            "waiting for host",
            "waiting for the host",
            "ready to join?",
            "join a meeting",
            "choose your video and audio options",
            "let them in",
            "incoming call",
            "is calling",
            "calling...",
            "teams notification",
            "notification toast",
            "toast notification",
            "system alert",
        ))
        ):
            return True
        ex_style = 0
        try:
            style = user32.GetWindowLongW(hwnd, -16)  # GWL_STYLE
            ex_style = user32.GetWindowLongW(hwnd, -20)  # GWL_EXSTYLE
            # Reject tool windows and fixed, non-maximizable cards under 600x450
            if bool(ex_style & 0x00000080):  # WS_EX_TOOLWINDOW
                return True
            if not is_iconic and not bool(style & 0x00010000) and (w < 600 or h < 450):  # WS_MAXIMIZEBOX
                return True
        except Exception:
            pass
        cls_low = ""
        try:
            cls_buf = ctypes.create_unicode_buffer(256)
            user32.GetClassNameW(hwnd, cls_buf, 256)
            cls_low = cls_buf.value.strip().lower()
        except Exception:
            cls_low = ""
        platform = ""
        proc_name = ""
        try:
            from voxlocal.video.meeting_capture import get_window_pid_and_process_name
            _pid, proc_name = get_window_pid_and_process_name(int(hwnd))
        except Exception:
            proc_name = ""
        proc_low = (proc_name or "").strip().lower()
        if _is_non_meeting_document_window(title_lower, proc_low):
            return True
        is_browser = proc_low in _BROWSER_EXES
        if is_browser and is_non_meeting_web_portal(title):
            return True
        # Check Zoom (never match Zoom Workplace launcher/home or arbitrary browser tabs/portals)
        if proc_low in ("zoom.exe", "cpthost.exe"):
            if cls_low in _ZOOM_NATIVE_CALL_CLASSES or any(
                kw in title_lower for kw in ("zoom meeting", "zoom webinar", "zoom share", "screen sharing")
            ):
                platform = "Zoom"
        elif not is_browser and (
            "zoom meeting" in title_lower
            or "zoom webinar" in title_lower
        ):
            platform = "Zoom"
        elif is_browser and is_live_zoom_browser_title(title):
            platform = "Zoom"
        # Check Microsoft Teams (strict URL/stage check on browsers to avoid hubs/chats/PDFs)
        elif proc_low in ("ms-teams.exe", "teams.exe", "msteams.exe"):
            if any(skip in title_lower for skip in ("sharing control bar", "microsoft teams notification")):
                return True
            platform = "Microsoft Teams"
        elif not is_browser and (
            ("teams" in title_lower and any(kw in title_lower for kw in ("meeting", "call", "sharing", "|")))
            or "microsoft teams" in title_lower
        ):
            if any(skip in title_lower for skip in ("sharing control bar", "microsoft teams notification")):
                return True
            platform = "Microsoft Teams"
        elif is_browser and is_live_teams_browser_title(title):
            if any(skip in title_lower for skip in ("sharing control bar", "microsoft teams notification")):
                return True
            platform = "Microsoft Teams"
        # Check Google Meet (require explicit 3-4-3 active meeting code; never landing/pre-join)
        elif is_live_google_meet_title(title):
            platform = "Google Meet"
        # Check Webex
        elif proc_low in ("atmgr.exe", "ciscocollabhost.exe") or (
            not is_browser and ("webex" in title_lower or "cisco" in title_lower)
        ):
            platform = "Webex"
        if platform:
            if is_compact_or_pip_window(platform, title, (rect_left, rect_top, w, h), ex_style):
                return True
            if is_iconic and (is_non_call_hub(platform, title) or is_leaving_title(title)):
                return True
            candidates.append((hwnd, platform, title, (rect_left, rect_top, w, h)))
        return True
    try:
        proc = WNDENUMPROC(_enum_proc)
        if hdesk:
            user32.EnumDesktopWindows(hdesk, proc, 0)
        if not candidates:
            user32.EnumWindows(proc, 0)
    except Exception:
        pass
    finally:
        if hdesk:
            try:
                user32.CloseDesktop(hdesk)
            except Exception:
                pass
    candidates.sort(key=_rank_candidate, reverse=True)
    # Filter out non-call hub windows and leaving screens
    call_stage_only = [c for c in candidates if not is_non_call_hub(c[1], c[2]) and not is_leaving_title(c[2])]
    if not include_non_call_hubs:
        return call_stage_only
    if call_stage_only:
        return call_stage_only
    return candidates

def is_non_call_hub(plat: str, t_title: str) -> bool:
    """True if window is a main hub/launcher/chat/waiting-room, compact PiP overlay, web portal, or document/PDF rather than a live active call stage."""
    tl = (t_title or "").strip().lower()
    if (
        is_compact_or_pip_window(plat, t_title)
        or _is_non_meeting_document_window(tl, "")
        or is_non_meeting_web_portal(t_title)
        or is_pre_join_or_non_live_title(t_title)
    ):
        return True
    plat_norm = (plat or "").strip().lower()
    if any(skip in tl for skip in (
        "waiting in the lobby",
        "in the lobby",
        "waiting for host",
        "waiting for the host",
        "ready to join?",
        "join a meeting",
        "choose your video and audio options",
        "let them in",
        "incoming call",
        "is calling",
        "calling...",
        "teams notification",
        "notification toast",
        "toast notification",
        "system alert",
    )):
        return True
    # Microsoft Teams hub detection (works whether plat is "Microsoft Teams" or generic "Call")
    if plat_norm in ("microsoft teams", "microsoft teams (browser)", "teams", "call", "") or "teams" in tl:
        if tl in (
            "microsoft teams",
            "microsoft teams classic",
            "teams",
            "microsoft teams - google chrome",
            "microsoft teams - microsoft edge",
            "microsoft teams - brave",
            "microsoft teams - firefox",
            "microsoft teams - opera",
        ):
            return True
        if tl.startswith((
            "chat |",
            "activity |",
            "calendar |",
            "teams |",
            "calls |",
            "onedrive |",
            "files |",
            "approvals |",
            "shifts |",
            "settings |",
            "meet |",
            "apps |",
            "search |",
            "copilot |",
            "planner |",
            "people |",
            "notifications |",
            "workflows |",
            "community |",
            "home |",
            "feed |",
            "notes |",
            "whiteboard |",
        )):
            return True
    # Zoom hub / portal detection
    if plat_norm in ("zoom", "zoom (browser)", "call", "") or "zoom" in tl:
        if tl in (
            "zoom workplace",
            "zoom - free account",
            "zoom - pro account",
            "zoom cloud meetings",
            "zoom",
            "zoom - sign in",
            "zoom - home",
            "zoom - meetings",
            "zoom - team chat",
            "zoom - mail",
            "zoom - calendar",
            "zoom - contacts",
            "zoom - clips",
            "zoom - notes",
            "schedule meeting",
        ):
            return True
        if plat_norm == "zoom" and ("update" in tl or "settings" in tl):
            return True
        if re.search(r"zoom\.us/[jsw]/", tl) and not is_live_zoom_browser_title(t_title):
            return True
    # Google Meet hub / landing detection (require actual 3-4-3 meeting code)
    if plat_norm in ("google meet", "meet", "browser call (meet/web)") or ("meet.google.com" in tl or tl in ("google meet", "meet")):
        if not is_live_google_meet_title(t_title):
            return True
    return False
_is_non_call_hub = is_non_call_hub

LEAVING_TITLES = (
    "leaving...",
    "leaving meeting",
    "leaving call",
    "leaving the meeting",
    "left the meeting",
    "call ended",
    "meeting ended",
    "you left the meeting",
    "reconnecting...",
    "ended call",
)

def is_leaving_title(title: str) -> bool:
    """True if window title indicates the user has hung up or the meeting is terminating."""
    if not title:
        return False
    tl = title.strip().lower()
    if tl == "leaving":
        return True
    return any(lt in tl for lt in LEAVING_TITLES)

def _rank_candidate(c: Tuple[int, str, str, Tuple[int, int, int, int]]) -> Tuple[int, int]:
    _h, plat, t_title, bounds = c
    tl = t_title.lower()
    if is_non_call_hub(plat, t_title):
        score = 5
    elif plat == "Microsoft Teams":
        score = 220
        if any(kw in tl for kw in ("meeting", "call", "sharing", "scrum", "standup", "sync")):
            score += 20
    elif any(kw in tl for kw in ("meeting", "call", "sharing", "huddle", "webinar", "meet -", "google meet")):
        score = 200
    else:
        score = 50
    area = bounds[2] * bounds[3]
    return (score, area)

def find_meeting_window(app_name: str = "") -> Optional[Tuple[int, str, Tuple[int, int, int, int]]]:
    """Finds the active top-level meeting window for the detected call app."""
    all_wins = list_all_meeting_windows()
    if not all_wins:
        return None
    if not app_name:
        h, _plat, title, bounds = all_wins[0]
        return (h, title, bounds)
    app_lower = app_name.lower()
    for h, plat, title, bounds in all_wins:
        plat_lower = plat.lower()
        if "zoom" in app_lower and "zoom" in plat_lower:
            return (h, title, bounds)
        if "teams" in app_lower and "teams" in plat_lower:
            return (h, title, bounds)
        if ("meet" in app_lower or "browser" in app_lower) and "meet" in plat_lower:
            return (h, title, bounds)
        if "webex" in app_lower and "webex" in plat_lower:
            return (h, title, bounds)
    h, _plat, title, bounds = all_wins[0]
    return (h, title, bounds)

_WASAPI_NATIVE_RENDER_EXES: Tuple[str, ...] = (
    "ms-teams.exe",
    "teams.exe",
    "msteams.exe",
    "zoom.exe",
    "cpthost.exe",
    "ciscocollabhost.exe",
    "atmgr.exe",
    "webex",
    "skype",
    "discord.exe",
    "whatsapp",
    "telegram",
)


class _ComGuid(ctypes.Structure):
    _fields_ = [
        ("Data1", wintypes.DWORD),
        ("Data2", wintypes.WORD),
        ("Data3", wintypes.WORD),
        ("Data4", ctypes.c_ubyte * 8),
    ]

    @classmethod
    def from_str(cls, s: str) -> "_ComGuid":
        parts = s.strip("{}").split("-")
        d4 = bytes.fromhex(parts[3] + parts[4])
        return cls(
            int(parts[0], 16),
            int(parts[1], 16),
            int(parts[2], 16),
            (ctypes.c_ubyte * 8)(*d4),
        )


_CLSID_MMDEVICE_ENUMERATOR = _ComGuid.from_str("BCDE0395-E52F-467C-8E3D-C4579291692E")
_IID_IMMDEVICE_ENUMERATOR = _ComGuid.from_str("A95664D2-9614-4F35-A746-DE8DB63617E6")
_IID_IAUDIOSESSION_MANAGER2 = _ComGuid.from_str("77AA99A0-1BD6-484F-8BC7-2C654C9A9B6F")
_IID_IAUDIOSESSION_CONTROL2 = _ComGuid.from_str("BFB7FF88-7239-4FC9-8FA2-07C950BE9C6D")
_WASAPI_CACHE_LOCK = threading.Lock()
_WASAPI_CACHE_TS = 0.0
_WASAPI_CACHE_VAL: Tuple[Set[str], Set[str]] = (set(), set())


def _com_vtable_fn(obj: ctypes.c_void_p, idx: int, restype, *argtypes):
    vt = ctypes.cast(ctypes.cast(obj, ctypes.POINTER(ctypes.c_void_p))[0], ctypes.POINTER(ctypes.c_void_p))
    return ctypes.WINFUNCTYPE(restype, ctypes.c_void_p, *argtypes)(vt[idx])


def _pid_to_exe_basename(pid: int) -> str:
    if not pid or pid <= 0:
        return ""
    h_proc = kernel32.OpenProcess(0x1000, False, int(pid))
    if not h_proc:
        return ""
    try:
        import os as _os
        buf_len = wintypes.DWORD(1024)
        buf = ctypes.create_unicode_buffer(1024)
        if kernel32.QueryFullProcessImageNameW(h_proc, 0, buf, ctypes.byref(buf_len)):
            return _os.path.basename(buf.value).lower()
    except Exception:
        return ""
    finally:
        kernel32.CloseHandle(h_proc)
    return ""


def _wasapi_active_audio_exes(cache_ttl_sec: float = 0.45) -> Tuple[Set[str], Set[str]]:
    """Query Windows Core Audio (WASAPI IAudioSessionManager2) for processes with ACTIVE audio sessions.

    Returns `(active_capture_exes, active_render_exes)` using pure ctypes (zero external deps).
    Crucially works on Windows 11 builds where `ConsentStore\\microphone` registry stops updating,
    and detects muted native Teams/Zoom calls via active `eRender` call-audio sessions.
    """
    global _WASAPI_CACHE_TS, _WASAPI_CACHE_VAL
    now = time.monotonic()
    with _WASAPI_CACHE_LOCK:
        if (now - _WASAPI_CACHE_TS) < cache_ttl_sec:
            return set(_WASAPI_CACHE_VAL[0]), set(_WASAPI_CACHE_VAL[1])

    capture_exes: Set[str] = set()
    render_exes: Set[str] = set()
    ole32 = getattr(ctypes.windll, "ole32", None)
    if ole32 is None:
        return capture_exes, render_exes

    co_init_hr = -1
    need_uninit = False
    try:
        co_init_hr = int(ole32.CoInitializeEx(None, 0))  # COINIT_MULTITHREADED
        # S_OK (0) or S_FALSE (1) -> balanced CoUninitialize required.
        # RPC_E_CHANGED_MODE (0x80010106) -> COM already initialized as STA on this thread; do NOT uninit.
        if co_init_hr in (0, 1):
            need_uninit = True
        elif (co_init_hr & 0xFFFFFFFF) != 0x80010106:
            return capture_exes, render_exes

        enum_ptr = ctypes.c_void_p()
        hr = int(
            ole32.CoCreateInstance(
                ctypes.byref(_CLSID_MMDEVICE_ENUMERATOR),
                None,
                23,  # CLSCTX_ALL
                ctypes.byref(_IID_IMMDEVICE_ENUMERATOR),
                ctypes.byref(enum_ptr),
            )
        )
        if hr != 0 or not enum_ptr.value:
            return capture_exes, render_exes

        try:
            for flow, target_set in ((0, render_exes), (1, capture_exes)):  # eRender=0, eCapture=1
                coll_ptr = ctypes.c_void_p()
                hr_e = _com_vtable_fn(
                    enum_ptr, 3, ctypes.c_long, ctypes.c_int, wintypes.DWORD, ctypes.POINTER(ctypes.c_void_p)
                )(enum_ptr, flow, 1, ctypes.byref(coll_ptr))  # DEVICE_STATE_ACTIVE=1
                if hr_e != 0 or not coll_ptr.value:
                    continue
                try:
                    dev_cnt = ctypes.c_uint32(0)
                    _com_vtable_fn(coll_ptr, 3, ctypes.c_long, ctypes.POINTER(ctypes.c_uint32))(
                        coll_ptr, ctypes.byref(dev_cnt)
                    )
                    for di in range(min(int(dev_cnt.value), 32)):
                        dev_ptr = ctypes.c_void_p()
                        if (
                            _com_vtable_fn(
                                coll_ptr, 4, ctypes.c_long, ctypes.c_uint32, ctypes.POINTER(ctypes.c_void_p)
                            )(coll_ptr, di, ctypes.byref(dev_ptr))
                            != 0
                            or not dev_ptr.value
                        ):
                            continue
                        try:
                            mgr_ptr = ctypes.c_void_p()
                            hr_a = _com_vtable_fn(
                                dev_ptr,
                                3,
                                ctypes.c_long,
                                ctypes.POINTER(_ComGuid),
                                wintypes.DWORD,
                                ctypes.c_void_p,
                                ctypes.POINTER(ctypes.c_void_p),
                            )(dev_ptr, ctypes.byref(_IID_IAUDIOSESSION_MANAGER2), 23, None, ctypes.byref(mgr_ptr))
                            if hr_a != 0 or not mgr_ptr.value:
                                continue
                            try:
                                se_ptr = ctypes.c_void_p()
                                if (
                                    _com_vtable_fn(mgr_ptr, 5, ctypes.c_long, ctypes.POINTER(ctypes.c_void_p))(
                                        mgr_ptr, ctypes.byref(se_ptr)
                                    )
                                    != 0
                                    or not se_ptr.value
                                ):
                                    continue
                                try:
                                    scnt = ctypes.c_int(0)
                                    _com_vtable_fn(se_ptr, 3, ctypes.c_long, ctypes.POINTER(ctypes.c_int))(
                                        se_ptr, ctypes.byref(scnt)
                                    )
                                    for si in range(min(int(scnt.value), 64)):
                                        ctl_ptr = ctypes.c_void_p()
                                        if (
                                            _com_vtable_fn(
                                                se_ptr, 4, ctypes.c_long, ctypes.c_int, ctypes.POINTER(ctypes.c_void_p)
                                            )(se_ptr, si, ctypes.byref(ctl_ptr))
                                            != 0
                                            or not ctl_ptr.value
                                        ):
                                            continue
                                        try:
                                            state = ctypes.c_int(-1)
                                            _com_vtable_fn(ctl_ptr, 3, ctypes.c_long, ctypes.POINTER(ctypes.c_int))(
                                                ctl_ptr, ctypes.byref(state)
                                            )
                                            if state.value != 1:  # AudioSessionStateActive == 1
                                                continue
                                            ctl2_ptr = ctypes.c_void_p()
                                            if (
                                                _com_vtable_fn(
                                                    ctl_ptr,
                                                    0,
                                                    ctypes.c_long,
                                                    ctypes.POINTER(_ComGuid),
                                                    ctypes.POINTER(ctypes.c_void_p),
                                                )(ctl_ptr, ctypes.byref(_IID_IAUDIOSESSION_CONTROL2), ctypes.byref(ctl2_ptr))
                                                == 0
                                                and ctl2_ptr.value
                                            ):
                                                try:
                                                    spid = wintypes.DWORD(0)
                                                    _com_vtable_fn(
                                                        ctl2_ptr, 14, ctypes.c_long, ctypes.POINTER(wintypes.DWORD)
                                                    )(ctl2_ptr, ctypes.byref(spid))
                                                    exe = _pid_to_exe_basename(int(spid.value))
                                                    if exe:
                                                        target_set.add(exe)
                                                finally:
                                                    _com_vtable_fn(ctl2_ptr, 2, ctypes.c_uint32)(ctl2_ptr)
                                        finally:
                                            _com_vtable_fn(ctl_ptr, 2, ctypes.c_uint32)(ctl_ptr)
                                finally:
                                    _com_vtable_fn(se_ptr, 2, ctypes.c_uint32)(se_ptr)
                            finally:
                                _com_vtable_fn(mgr_ptr, 2, ctypes.c_uint32)(mgr_ptr)
                        finally:
                            _com_vtable_fn(dev_ptr, 2, ctypes.c_uint32)(dev_ptr)
                finally:
                    _com_vtable_fn(coll_ptr, 2, ctypes.c_uint32)(coll_ptr)
        finally:
            _com_vtable_fn(enum_ptr, 2, ctypes.c_uint32)(enum_ptr)
    except Exception as exc:
        logger.debug("WASAPI audio session probe skipped: %s", exc)
    finally:
        if need_uninit:
            try:
                ole32.CoUninitialize()
            except Exception:
                pass

    with _WASAPI_CACHE_LOCK:
        _WASAPI_CACHE_TS = time.monotonic()
        _WASAPI_CACHE_VAL = (set(capture_exes), set(render_exes))
    return capture_exes, render_exes


def _mic_users_now() -> List[str]:
    """Active call-app audio keys (lowercased) from Windows ConsentStore AND live WASAPI audio sessions."""
    users: List[str] = []
    seen: Set[str] = set()
    for sub in ("", "\\NonPackaged"):
        try:
            root = winreg.OpenKey(winreg.HKEY_CURRENT_USER, CONSENT_KEY + sub)
        except OSError:
            continue
        with root:
            i = 0
            while True:
                try:
                    name = winreg.EnumKey(root, i)
                except OSError:
                    break
                i += 1
                if name == "NonPackaged":
                    continue
                try:
                    with winreg.OpenKey(root, name) as k:
                        start = winreg.QueryValueEx(k, "LastUsedTimeStart")[0]
                        stop = winreg.QueryValueEx(k, "LastUsedTimeStop")[0]
                    if start and (stop == 0 or (start > stop)):
                        low = name.lower()
                        if low not in seen:
                            seen.add(low)
                            users.append(low)
                except OSError:
                    continue

    # Layer 2 (Authoritative on Windows 11 where ConsentStore may lag/freeze):
    # - Any active eCapture (microphone) session (browsers + native apps)
    # - Any active eRender (call playback) session ONLY for dedicated native call apps
    #   (never browsers on eRender alone, so YouTube/media tabs never trigger false calls).
    try:
        cap_exes, ren_exes = _wasapi_active_audio_exes()
        for exe in cap_exes:
            if exe not in seen:
                seen.add(exe)
                users.append(exe)
        for exe in ren_exes:
            if any(tok in exe for tok in _WASAPI_NATIVE_RENDER_EXES):
                if exe not in seen:
                    seen.add(exe)
                    users.append(exe)
    except Exception:
        pass
    return users

def classify(key: str) -> Optional[Tuple[str, bool]]:
    if any(x in key for x in IGNORE):
        return None
    for needle, name, is_browser in CALL_APPS:
        if needle in key:
            return name, is_browser
    return None

_BROWSER_TITLE_SUFFIXES = (
    " - google chrome",
    " - microsoft edge",
    " - brave",
    " - firefox",
    " - opera",
    " - vivaldi",
    " - arc",
)


def _is_browser_meeting_window(platform: str, title: str, proc_name: str) -> bool:
    """True when a detected window lives inside a web browser rather than a dedicated native call window."""
    proc_low = (proc_name or "").strip().lower()
    if proc_low:
        if proc_low in _BROWSER_EXES:
            return True
    plat_low = (platform or "").strip().lower()
    if "(browser)" in plat_low:
        return True
    tl = (title or "").strip().lower()
    return any(tl.endswith(sfx) for sfx in _BROWSER_TITLE_SUFFIXES)


def _is_live_native_teams_window(title: str, pid: Optional[int], candidates: Dict[str, Tuple[str, bool]]) -> bool:
    """Verify a real ms-teams.exe/teams.exe window is actually in a live call (not a popped-out chat window)."""
    if is_compact_or_pip_window("Microsoft Teams", title) or is_non_call_hub("Microsoft Teams", title):
        return False
    if any("teams" in str(nm or "").lower() for nm, _ in candidates.values()):
        return True
    tl = (title or "").strip().lower()
    if any(
        tok in tl
        for tok in (
            "(meeting)",
            "(call)",
            "(in call)",
            "meeting in progress",
            "meeting join |",
            "screen sharing",
            "presentation",
        )
    ):
        return True
    if pid and pid > 0:
        try:
            from voxlocal.video.meeting_capture import find_teams_call_monitor_window, find_teams_sharing_session
            if find_teams_call_monitor_window(pid) is not None or find_teams_sharing_session(pid) is not None:
                return True
        except Exception:
            pass
    return False


class CallDetector:
    """
    Multi-Signal Meeting State Detector with stable session tracking and zero duplicate alerts.
    State machine:
    NOT_RUNNING -> APPLICATION_DETECTED -> MEETING_SUSPECTED -> MEETING_CONFIRMED -> AWAITING_USER_DECISION -> RECORDING -> MEETING_ENDED
    """

    def __init__(self) -> None:
        self._lock = threading.RLock()
        self.state: MeetingDetectorState = MeetingDetectorState.NOT_RUNNING
        self._first_seen: Dict[str, float] = {}
        self._window_first_seen: Dict[str, float] = {}
        self._hwnd_first_seen: Dict[int, int] = {}
        self._suppression_timestamps: Dict[str, float] = {}
        self.active_session: Optional[MeetingSessionInfo] = None
        self.active: Optional[ActiveCall] = None  # Backwards compatibility adapter
        self.last_ended_session: Optional[MeetingSessionInfo] = None
        self.last_ended_active: Optional[ActiveCall] = None
        self._released_at: Optional[float] = None
        self._is_recording: bool = False
        # Session deduplication sets
        self.prompted_session_ids: Set[str] = set()
        self.dismissed_session_ids: Set[str] = set()
        self.ignored_session_ids: Set[str] = set()
        # WinEvent Hook handles
        self._winevent_hook = None
        self._winevent_cb = None
        self._winevent_stopped = False
        self._last_winevent_time = 0.0
        _ACTIVE_CALL_DETECTORS.add(self)

    def __del__(self) -> None:
        try:
            self.stop_winevent_listener()
        except Exception:
            pass

    def start_winevent_listener(self, on_change_callback) -> None:
        """Register OS WinEvent hook for instant, event-driven detection of call window creation/titles."""
        self.stop_winevent_listener()
        self._winevent_stopped = False
        det_ref = weakref.ref(self)
        try:
            def _hook_proc(hHook, event, hwnd, idObject, idChild, dwEventThread, dwmsEventTime):
                det = det_ref()
                if det is None or getattr(det, "_winevent_stopped", False):
                    return
                if idObject == 0:  # OBJID_WINDOW
                    now = time.monotonic()
                    # Throttle hook events to max once every 0.8s so UI isn't flooded
                    if now - getattr(det, "_last_winevent_time", 0.0) >= 0.8:
                        det._last_winevent_time = now
                        try:
                            from PyQt6.QtCore import QCoreApplication, QTimer
                            if QCoreApplication.instance() is not None:
                                QTimer.singleShot(0, on_change_callback)
                            else:
                                on_change_callback()
                        except Exception:
                            try:
                                on_change_callback()
                            except Exception:
                                pass
            cb = WINEVENTPROC(_hook_proc)
            hook = user32.SetWinEventHook(
                0x8000, 0x800C,  # EVENT_OBJECT_CREATE to EVENT_OBJECT_NAMECHANGE
                None, cb, 0, 0,
                0x0002,  # WINEVENT_OUTOFCONTEXT | WINEVENT_SKIPOWNPROCESS
            )
            if hook:
                self._winevent_cb = cb
                self._winevent_hook = hook
                try:
                    h_int = int(hook.value if hasattr(hook, "value") else hook)
                    _ACTIVE_WINEVENT_HOOKS[h_int] = cb
                except Exception:
                    pass
        except Exception as exc:
            logger.debug("WinEvent hook registration skipped: %s", exc)

    def stop_winevent_listener(self) -> None:
        """Safely unhook WinEvent listener on shutdown."""
        self._winevent_stopped = True
        hook = getattr(self, "_winevent_hook", None)
        self._winevent_hook = None
        if hook:
            ok = False
            try:
                ok = bool(user32.UnhookWinEvent(hook))
            except Exception:
                ok = False
            if ok:
                try:
                    h_int = int(hook.value if hasattr(hook, "value") else hook)
                    _ACTIVE_WINEVENT_HOOKS.pop(h_int, None)
                except Exception:
                    pass
                self._winevent_cb = None
        else:
            self._winevent_cb = None

    def set_recording_active(self, is_recording: bool) -> None:
        """Update detector recording state."""
        self._is_recording = is_recording
        if is_recording:
            self.state = MeetingDetectorState.RECORDING
        elif self.active_session:
            self.state = MeetingDetectorState.MEETING_CONFIRMED

    def rebind_active_meeting_hwnd(
        self,
        new_hwnd: int,
        new_title: Optional[str] = None,
        new_platform: Optional[str] = None,
        new_pid: Optional[int] = None,
    ) -> None:
        """
        Seamlessly update the currently tracked active session's HWND when a meeting app
        transitions from a pre-call/chat/lobby window to the real call stage window, preventing
        false back-to-back self-switch alerts while keeping lifecycle auto-stop accurate.
        """
        h_int = int(new_hwnd or 0)
        if h_int <= 0:
            return
        now_epoch = int(time.time())
        self._hwnd_first_seen.setdefault(h_int, now_epoch)
        sess = self.active_session
        if sess is None:
            return
        old_hwnd = sess.window_hwnd
        sess.window_hwnd = h_int
        sess.is_call_stage = True
        if new_pid is not None and int(new_pid) > 0:
            sess.pid = int(new_pid)
        if new_platform and str(new_platform).strip():
            sess.platform = str(new_platform).strip()
        if new_title and str(new_title).strip():
            sess.window_title = str(new_title).strip()
        self.prompted_session_ids.add(sess.session_id)
        if old_hwnd != h_int:
            logger.info(
                "CallDetector rebound active session '%s' HWND %s -> %s (%s)",
                sess.clean_title,
                old_hwnd,
                h_int,
                sess.platform,
            )

    def bind_active_meeting(
        self,
        hwnd: Optional[int] = None,
        platform: Optional[str] = None,
        title: Optional[str] = None,
        pid: Optional[int] = None,
    ) -> MeetingSessionInfo:
        """
        Manually or programmatically bind an active meeting session to the detector.
        Used when recording starts from UI toggle bar, drawer, shortcut, or calendar auto-start,
        ensuring the detector actively tracks call lifecycle, detects call endings, and enables auto-stop.
        """
        now = time.monotonic()
        # Discover window info if not provided
        if hwnd is None:
            all_wins = list_all_meeting_windows(include_non_call_hubs=False)
            plat_hint = (platform or "").strip().lower()
            known_hints = ("zoom", "teams", "microsoft teams", "meet", "google meet", "webex", "slack")
            if plat_hint and any(h == plat_hint or h in plat_hint for h in known_hints):
                matched_wins = [w for w in all_wins if plat_hint in w[1].lower() or w[1].lower() in plat_hint]
                all_wins = matched_wins
            if all_wins:
                hwnd, win_plat, win_title, bounds = all_wins[0]
                platform = platform or win_plat
                title = title or win_title

        plat = platform or "Meeting"
        raw_title = title or "Active Call"
        clean_title_str = clean_meeting_title(raw_title, plat)
        title_slug = re.sub(r"[^a-zA-Z0-9]", "", clean_title_str.lower())[:32]
        h_val = hwnd or 0
        epoch = self._hwnd_first_seen.setdefault(h_val, int(time.time()))
        plat_slug = plat.lower().replace(" ", "_")
        sess_id = f"{plat_slug}_{title_slug or 'call'}_{h_val}_{epoch}"

        if pid is None and hwnd:
            try:
                from voxlocal.video.meeting_capture import get_window_pid_and_process_name
                pid, _ = get_window_pid_and_process_name(hwnd)
            except Exception:
                pid = None

        existing_sess = self.active_session
        existing_tab_id = existing_sess.browser_tab_id if existing_sess else None
        if (
            existing_sess is not None
            and (
                (hwnd is not None and existing_sess.window_hwnd == hwnd)
                or (existing_tab_id is not None and existing_sess.platform.lower() == plat.lower())
            )
        ):
            existing_sess.decision = "approved"
            existing_sess.confirmed_at = existing_sess.confirmed_at or now
            if hwnd is not None:
                existing_sess.window_hwnd = hwnd
                existing_sess.is_call_stage = True
            if pid is not None:
                existing_sess.pid = pid
            self.prompted_session_ids.add(existing_sess.session_id)
            self.state = MeetingDetectorState.RECORDING
            self._is_recording = True
            self._released_at = None
            logger.info(
                "Bound existing active meeting to CallDetector: %s (HWND=%s, PID=%s, tab_id=%s, title='%s')",
                plat,
                existing_sess.window_hwnd,
                existing_sess.pid,
                existing_sess.browser_tab_id,
                existing_sess.clean_title,
            )
            return existing_sess

        sess = MeetingSessionInfo(
            session_id=sess_id,
            platform=plat,
            window_hwnd=hwnd,
            window_title=raw_title,
            clean_title=clean_title_str,
            bounds=(0, 0, 1280, 720),
            is_call_stage=bool(hwnd is not None),
            mic_active=True,
            pid=pid,
            browser_tab_id=existing_tab_id,
            first_detected_at=now,
            confirmed_at=now,
            decision="approved",
        )
        self.active_session = sess
        self.active = ActiveCall(
            app_name=plat,
            key=f"manual_{sess_id}",
            since=now,
            window_hwnd=hwnd,
            window_title=clean_title_str,
            session_id=sess_id,
        )
        self.prompted_session_ids.add(sess_id)
        self.state = MeetingDetectorState.RECORDING
        self._is_recording = True
        self._released_at = None
        logger.info("Bound active meeting to CallDetector: %s (HWND=%s, PID=%s, title='%s')", plat, hwnd, pid, clean_title_str)
        return sess

    def mark_decision(self, session_id: str, decision: str) -> None:
        """Record user decision ('approved', 'dismissed', 'ignored') for this session ID."""
        now = time.monotonic()
        if self.active_session and self.active_session.session_id == session_id:
            self.active_session.decision = decision
        if decision == "dismissed":
            self.dismissed_session_ids.add(session_id)
            self._suppression_timestamps[session_id] = now
        elif decision == "ignored":
            self.ignored_session_ids.add(session_id)
            self._suppression_timestamps[session_id] = now
        elif decision == "approved":
            self.state = MeetingDetectorState.RECORDING

    def _prune_session_suppression(self, session_id: Optional[str], hwnd: Optional[int] = None) -> None:
        """Prune suppression records for a specific session upon completion or teardown."""
        if session_id:
            self.prompted_session_ids.discard(session_id)
            self.dismissed_session_ids.discard(session_id)
            self.ignored_session_ids.discard(session_id)
            self._window_first_seen.pop(session_id, None)
            self._suppression_timestamps.pop(session_id, None)
        if hwnd is not None:
            self._hwnd_first_seen.pop(hwnd, None)

    def prune_expired_suppressions(self, now: float, max_age_sec: float = 600.0) -> None:
        """Prune suppression records older than max_age_sec (default 10 minutes) to prevent memory leak."""
        expired = [sid for sid, ts in list(self._suppression_timestamps.items()) if (now - ts) > max_age_sec]
        for sid in expired:
            self.prompted_session_ids.discard(sid)
            self.dismissed_session_ids.discard(sid)
            self.ignored_session_ids.discard(sid)
            self._window_first_seen.pop(sid, None)
            self._suppression_timestamps.pop(sid, None)
        if len(self._hwnd_first_seen) > 100:
            dead_hwnds = [h for h in list(self._hwnd_first_seen.keys()) if not user32.IsWindow(wintypes.HWND(h))]
            for h in dead_hwnds:
                self._hwnd_first_seen.pop(h, None)

    def poll(self, now: Optional[float] = None) -> Optional[str]:
        """
        Poll system state. Returns:
        - 'started' (meeting confirmed and ready for consent / recording)
        - 'ended' (meeting call ended)
        - None
        """
        now = time.monotonic() if now is None else now
        try:
            users = _mic_users_now()
        except Exception as exc:
            logger.debug("Microphone consent poll failed: %s", exc)
            users = []
        return self.update(users, now)

    def update(self, users: List[str], now: float) -> Optional[str]:
        """Layered multi-signal evaluation logic for meeting participation."""
        self.prune_expired_suppressions(now)
        # 1. Inspect Windows microphone consent registry
        candidates = {u: classify(u) for u in users}
        candidates = {u: c for u, c in candidates.items() if c}
        for u in list(self._first_seen):
            if u not in candidates:
                del self._first_seen[u]
        for u in candidates:
            self._first_seen.setdefault(u, now)
        # 2. Check for active browser tabs via LocalBrowserTabCaptureBridge
        active_meet_tabs: List[Dict[str, Any]] = []
        meet_tab_info = None
        try:
            from voxlocal.video.meeting_capture import LocalBrowserTabCaptureBridge
            bridge = LocalBrowserTabCaptureBridge.get_instance()
            active_meet_tabs = bridge.list_active_tabs() or []
            if active_meet_tabs:
                meet_tab_info = active_meet_tabs[0]
        except Exception:
            active_meet_tabs = []
            meet_tab_info = None
        # 3. Discover all candidate meeting windows
        all_wins = list_all_meeting_windows()
        verified_call_stages = [w for w in all_wins if not is_non_call_hub(w[1], w[2])]
        # If no active session currently tracked:
        if self.active_session is None:
            # Check for Google Meet extension bridge first
            if meet_tab_info is not None:
                tab_id = int(meet_tab_info.get("tab_id", 0))
                m_slug = meet_tab_info.get("meeting_slug") or "active_call"
                tab_epoch = self._hwnd_first_seen.setdefault(tab_id, int(time.time()))
                sess_id = f"meet_tab_{tab_id}_{m_slug}_{tab_epoch}"
                if sess_id not in self.ignored_session_ids and sess_id not in self.dismissed_session_ids:
                    if sess_id not in self.prompted_session_ids:
                        title = meet_tab_info.get("title") or "Google Meet Call"
                        clean_title_str = clean_meeting_title(title, "Google Meet")
                        sess = MeetingSessionInfo(
                            session_id=sess_id,
                            platform="Google Meet",
                            window_hwnd=None,
                            window_title=title,
                            clean_title=clean_title_str,
                            bounds=(0, 0, 1920, 1080),
                            is_call_stage=True,
                            mic_active=True,
                            browser_tab_id=tab_id,
                            first_detected_at=now,
                            confirmed_at=now,
                        )
                        self.active_session = sess
                        self.active = ActiveCall(
                            app_name="Google Meet",
                            key=f"chrome.exe_{tab_id}",
                            since=now,
                            window_hwnd=None,
                            window_title=clean_title_str,
                            session_id=sess_id,
                        )
                        self.state = MeetingDetectorState.AWAITING_USER_DECISION
                        self.prompted_session_ids.add(sess_id)
                        logger.info("Google Meet tab detected via bridge: session_id=%s ('%s')", sess_id, clean_title_str)
                        return "started"
            # PRIMARY DIRECT SIGNAL: Iterate verified call stage windows with live call verification
            for hwnd, app_name, w_title, bounds in verified_call_stages:
                clean_title_str = clean_meeting_title(w_title, app_name)
                title_slug = re.sub(r"[^a-zA-Z0-9]", "", clean_title_str.lower())[:32]
                epoch = self._hwnd_first_seen.setdefault(hwnd, int(time.time()))
                plat_slug = app_name.lower().replace(" ", "_")
                sess_id = f"{plat_slug}_{title_slug}_{hwnd}_{epoch}"
                if sess_id in self.ignored_session_ids or sess_id in self.dismissed_session_ids:
                    continue
                pid = None
                proc_name = ""
                try:
                    from voxlocal.video.meeting_capture import get_window_pid_and_process_name
                    pid, proc_name = get_window_pid_and_process_name(hwnd)
                except Exception:
                    pid, proc_name = None, ""
                proc_low = (proc_name or "").strip().lower()

                can_confirm_window = True
                if _is_browser_meeting_window(app_name, w_title, proc_low):
                    browser_mic_active = any(is_b for _, is_b in candidates.values())
                    if not browser_mic_active:
                        can_confirm_window = False
                elif proc_low in ("ms-teams.exe", "teams.exe", "msteams.exe"):
                    if not _is_live_native_teams_window(w_title, pid, candidates):
                        can_confirm_window = False

                if not can_confirm_window:
                    self._window_first_seen.pop(sess_id, None)
                    if self.state == MeetingDetectorState.NOT_RUNNING:
                        self.state = MeetingDetectorState.MEETING_SUSPECTED
                else:
                    # Debounce: ensure live call window is visible and stable for at least 1.0s
                    self._window_first_seen.setdefault(sess_id, now)
                    if (now - self._window_first_seen[sess_id]) >= 1.0:
                        if sess_id not in self.prompted_session_ids:
                            sess = MeetingSessionInfo(
                                session_id=sess_id,
                                platform=app_name,
                                window_hwnd=hwnd,
                                window_title=w_title,
                                clean_title=clean_title_str,
                                bounds=bounds,
                                is_call_stage=True,
                                mic_active=bool(candidates),
                                pid=pid,
                                first_detected_at=self._window_first_seen[sess_id],
                                confirmed_at=now,
                            )
                            self.active_session = sess
                            self.active = ActiveCall(
                                app_name=app_name,
                                key=sess_id,
                                since=now,
                                window_hwnd=hwnd,
                                window_title=clean_title_str,
                                session_id=sess_id,
                            )
                            self._released_at = None
                            self.state = MeetingDetectorState.AWAITING_USER_DECISION
                            self.prompted_session_ids.add(sess_id)
                            logger.info("Meeting confirmed: %s session_id=%s, hwnd=%s ('%s')", app_name, sess_id, hwnd, clean_title_str)
                            return "started"
            # SUPPORTING SIGNAL: Check candidate windows and mic consent
            for u, (app_name, is_browser) in candidates.items():
                min_sec = BROWSER_MIN_SEC if is_browser else NATIVE_MIN_SEC
                if now - self._first_seen.get(u, now) >= min_sec:
                    win_info = find_meeting_window(app_name)
                    # Do not trigger false meeting detections on browser mic activity without an active call window
                    if win_info is None and is_browser:
                        continue
                    hwnd = win_info[0] if win_info else None
                    w_title = win_info[1] if win_info else ""
                    bounds = win_info[2] if win_info else (0, 0, 1280, 720)
                    pid = None
                    try:
                        from voxlocal.video.meeting_capture import get_window_pid_and_process_name
                        if hwnd:
                            pid, _ = get_window_pid_and_process_name(hwnd)
                    except Exception:
                        pid = None
                    clean_title_str = clean_meeting_title(w_title, app_name)
                    title_slug = re.sub(r"[^a-zA-Z0-9]", "", clean_title_str.lower())[:32]
                    h_val = hwnd or 0
                    epoch = self._hwnd_first_seen.setdefault(h_val, int(time.time()))
                    plat_slug = app_name.lower().replace(" ", "_")
                    sess_id = f"{plat_slug}_{title_slug or 'call'}_{h_val}_{epoch}"
                    if sess_id in self.ignored_session_ids or sess_id in self.dismissed_session_ids:
                        continue
                    if sess_id in self.prompted_session_ids:
                        continue
                    sess = MeetingSessionInfo(
                        session_id=sess_id,
                        platform=app_name,
                        window_hwnd=hwnd,
                        window_title=w_title,
                        clean_title=clean_title_str,
                        bounds=bounds,
                        is_call_stage=bool(hwnd is not None),
                        mic_active=True,
                        pid=pid,
                        first_detected_at=self._first_seen.get(u, now),
                        confirmed_at=now,
                    )
                    self.active_session = sess
                    self.active = ActiveCall(
                        app_name=app_name,
                        key=u,
                        since=now,
                        window_hwnd=hwnd,
                        window_title=clean_title_str,
                        session_id=sess_id,
                    )
                    self._released_at = None
                    self.state = MeetingDetectorState.AWAITING_USER_DECISION
                    self.prompted_session_ids.add(sess_id)
                    logger.info("Meeting confirmed via mic consent: %s session_id=%s, hwnd=%s ('%s')", app_name, sess_id, hwnd, clean_title_str)
                    return "started"
            return None
        # Session is currently active: track whether it has ended
        still_alive = False
        is_explicit_leave = False
        window_confirmed_closed_or_hub = False

        # 1. If tab capture bridge (Google Meet) — scan ALL active tabs, not only tabs[0]
        if self.active_session.browser_tab_id:
            if any(int(t.get("tab_id", 0)) == self.active_session.browser_tab_id for t in active_meet_tabs):
                still_alive = True

        # 2. If verified call stage windows still contains a matching window for this platform
        if not still_alive and verified_call_stages:
            # First, check if the CURRENT active session window is still present
            same_session_window = None
            for v_hwnd, v_plat, v_title, v_bounds in verified_call_stages:
                if is_compact_or_pip_window(v_plat, v_title, v_bounds):
                    continue
                if v_plat.lower() == self.active_session.platform.lower():
                    v_clean = clean_meeting_title(v_title, v_plat)
                    is_same_hwnd = (self.active_session.window_hwnd is not None and self.active_session.window_hwnd == v_hwnd)
                    is_same_title = (self.active_session.clean_title.strip().lower() == v_clean.strip().lower())
                    if is_same_hwnd and is_same_title:
                        same_session_window = (v_hwnd, v_title)
                        break

            if same_session_window:
                s_hwnd, s_title = same_session_window
                if is_leaving_title(s_title):
                    is_explicit_leave = True
                else:
                    self.active_session.window_hwnd = s_hwnd
                    still_alive = True
            else:
                # Check if our currently bound window is ACTUALLY minimized (still alive — NEVER a back-to-back split!)
                bound_hwnd = self.active_session.window_hwnd
                bound_minimized_alive = False
                if bound_hwnd and user32.IsWindow(wintypes.HWND(bound_hwnd)) and user32.IsIconic(wintypes.HWND(bound_hwnd)):
                    blen = user32.GetWindowTextLengthW(wintypes.HWND(bound_hwnd))
                    if blen > 0:
                        bbuf = ctypes.create_unicode_buffer(blen + 1)
                        user32.GetWindowTextW(wintypes.HWND(bound_hwnd), bbuf, blen + 1)
                        btitle = bbuf.value.strip()
                        if not is_leaving_title(btitle) and not is_non_call_hub(self.active_session.platform, btitle):
                            bound_minimized_alive = True

                if bound_minimized_alive:
                    still_alive = True
                else:
                    # Active session window is genuinely gone (or was a pre-call/non-call hub).
                    # Check if a primary call stage window on this platform exists.
                    old_bound_hwnd = self.active_session.window_hwnd
                    old_was_non_call_hub = False
                    if not old_bound_hwnd:
                        old_was_non_call_hub = True
                    elif user32.IsWindow(wintypes.HWND(old_bound_hwnd)):
                        try:
                            olen = user32.GetWindowTextLengthW(wintypes.HWND(old_bound_hwnd))
                            if olen > 0:
                                obuf = ctypes.create_unicode_buffer(olen + 1)
                                user32.GetWindowTextW(wintypes.HWND(old_bound_hwnd), obuf, olen + 1)
                                old_was_non_call_hub = is_non_call_hub(self.active_session.platform, obuf.value.strip())
                        except Exception:
                            old_was_non_call_hub = False

                    for v_hwnd, v_plat, v_title, v_bounds in verified_call_stages:
                        if is_compact_or_pip_window(v_plat, v_title, v_bounds):
                            continue
                        if v_plat.lower() == self.active_session.platform.lower():
                            v_clean = clean_meeting_title(v_title, v_plat)
                            is_same_hwnd = (old_bound_hwnd is not None and old_bound_hwnd == v_hwnd)
                            is_same_title = (self.active_session.clean_title.strip().lower() == v_clean.strip().lower())
                            v_low = (v_title or "").strip().lower()
                            is_join_transition = (
                                old_was_non_call_hub
                                or not getattr(self.active_session, "is_call_stage", True)
                                or is_same_title
                                or any(tok in v_low for tok in ("meeting join", "microsoft teams meeting", "joining"))
                            )

                            if is_leaving_title(v_title):
                                is_explicit_leave = True
                            elif is_same_hwnd or (old_bound_hwnd is None and is_same_title) or (old_was_non_call_hub and is_join_transition):
                                # Genuine rebound / upgrade from chat/lobby/unbound -> real call stage
                                logger.info(
                                    "Rebound active %s session '%s' HWND %s -> call stage HWND=%s ('%s')",
                                    v_plat,
                                    self.active_session.clean_title,
                                    old_bound_hwnd,
                                    v_hwnd,
                                    v_clean,
                                )
                                self.active_session.window_hwnd = v_hwnd
                                self.active_session.is_call_stage = True
                                self._hwnd_first_seen.setdefault(int(v_hwnd), int(time.time()))
                                still_alive = True
                                break
                            else:
                                # HWND or clean title differs: genuine back-to-back meeting transition!
                                logger.info(
                                    "Detected back-to-back meeting transition on %s: ending '%s' (HWND=%s), pending '%s' (HWND=%s)",
                                    v_plat,
                                    self.active_session.clean_title,
                                    self.active_session.window_hwnd,
                                    v_clean,
                                    v_hwnd,
                                )
                                is_explicit_leave = True
                                still_alive = False
                                break

        # 2b. Check cross-platform verified call stages if current active platform window disappeared
        if not still_alive and not is_explicit_leave and verified_call_stages:
            for v_hwnd, v_plat, v_title, v_bounds in verified_call_stages:
                if is_compact_or_pip_window(v_plat, v_title, v_bounds):
                    continue
                if v_plat.lower() != self.active_session.platform.lower() and not is_leaving_title(v_title):
                    v_clean = clean_meeting_title(v_title, v_plat)
                    logger.info(
                        "Detected cross-platform consecutive call transition (%s -> %s '%s', HWND=%s)",
                        self.active_session.platform,
                        v_plat,
                        v_clean,
                        v_hwnd,
                    )
                    is_explicit_leave = True
                    still_alive = False
                    break

        # 3. Check active presentation / screen sharing session or Teams compact call monitor PiP
        if not still_alive and not is_explicit_leave:
            try:
                from voxlocal.video.meeting_capture import (
                    find_teams_call_monitor_window,
                    find_teams_sharing_session,
                    find_zoom_sharing_session,
                )
                bound_h = self.active_session.window_hwnd
                bound_exists = bool(not bound_h or user32.IsWindow(wintypes.HWND(bound_h)))
                if "teams" in self.active_session.platform.lower():
                    if find_teams_sharing_session(self.active_session.pid) is not None or (
                        bound_exists and find_teams_call_monitor_window(self.active_session.pid) is not None
                    ):
                        still_alive = True
                elif "zoom" in self.active_session.platform.lower():
                    if find_zoom_sharing_session(self.active_session.pid) is not None:
                        still_alive = True
            except Exception:
                pass

        # 4. If native window handle is still valid and not destroyed or turned into a non-call hub
        # Note: In Windows, minimized windows have user32.IsIconic(w_hwnd) == True, but are STILL ALIVE!
        # Users frequently minimize Teams/Zoom to look at docs or take notes. Never stop recording on minimization!
        if not still_alive and not is_explicit_leave and self.active_session.window_hwnd:
            w_hwnd = wintypes.HWND(self.active_session.window_hwnd)
            if user32.IsWindow(w_hwnd):
                length = user32.GetWindowTextLengthW(w_hwnd)
                if length > 0:
                    buf = ctypes.create_unicode_buffer(length + 1)
                    user32.GetWindowTextW(w_hwnd, buf, length + 1)
                    title_str = buf.value.strip()
                    if is_leaving_title(title_str):
                        is_explicit_leave = True
                        still_alive = False
                        window_confirmed_closed_or_hub = True
                    elif user32.IsIconic(w_hwnd):
                        # Minimized call stage window: alive, as long as it's not a non-call hub
                        if not is_non_call_hub(self.active_session.platform, title_str):
                            still_alive = True
                        else:
                            window_confirmed_closed_or_hub = True
                    elif not is_non_call_hub(self.active_session.platform, title_str):
                        # For browser-hosted calls, if the tab navigated away from Teams/Zoom/Webex/Meet
                        # (e.g. user closed the call tab and is now on Gmail/Docs), do NOT hold session alive forever.
                        plat_l = (self.active_session.platform or "").lower()
                        is_browser_sess = ("browser" in plat_l) or ("google meet" in plat_l)
                        if is_browser_sess:
                            t_low_chk = title_str.lower()
                            still_on_call_site = (
                                is_live_google_meet_title(title_str)
                                or is_live_zoom_browser_title(title_str)
                                or ("teams" in t_low_chk)
                                or ("webex" in t_low_chk)
                            )
                            if still_on_call_site:
                                still_alive = True
                            else:
                                window_confirmed_closed_or_hub = True
                        else:
                            still_alive = True
                    else:
                        window_confirmed_closed_or_hub = True
            else:
                window_confirmed_closed_or_hub = True

        # 5. Check mic consent if still active for native app without a closed/hub window
        if (
            not still_alive
            and not is_explicit_leave
            and not window_confirmed_closed_or_hub
            and self.active
            and self.active.key in candidates
        ):
            still_alive = True

        if still_alive:
            self._released_at = None
            return None

        # App has closed window and released mic: handle bounded grace period
        if self._released_at is None:
            self._released_at = now
            return None

        if is_explicit_leave:
            effective_grace = 1.0
        elif self.active_session and self.active_session.window_hwnd:
            effective_grace = 2.0
        else:
            effective_grace = 8.5
        if now - self._released_at >= effective_grace:
            ended_name = self.active_session.platform if self.active_session else "Meeting"
            logger.info("Meeting ended: %s (session_id=%s, explicit_leave=%s)", ended_name, self.active_session.session_id if self.active_session else "", is_explicit_leave)
            self.state = MeetingDetectorState.MEETING_ENDED
            # Clean up suppression sets & caches for this session
            if self.active_session:
                self._prune_session_suppression(
                    self.active_session.session_id,
                    self.active_session.window_hwnd,
                )
            self.last_ended_session = self.active_session
            self.last_ended_active = self.active
            self.active_session = None
            self.active = None
            self._released_at = None
            return "ended"
        return None

    def end_active_session_immediately(self) -> None:
        """
        Instantly clear active session tracking, reset detector state to NOT_RUNNING,
        and prune suppression sets so next meeting detection is immediately enabled.
        Invoked when recording is stopped (manual or automated) or meeting is dismissed.
        """
        if self.active_session:
            logger.info(
                "Ending active call detector session immediately: %s (HWND=%s)",
                self.active_session.session_id,
                self.active_session.window_hwnd,
            )
            self._prune_session_suppression(
                self.active_session.session_id,
                self.active_session.window_hwnd,
            )
            self.last_ended_session = self.active_session
            self.last_ended_active = self.active
            self.active_session = None
            self.active = None
        self._released_at = None
        self._is_recording = False
        self.state = MeetingDetectorState.NOT_RUNNING

    def get_active_meeting_count(self) -> int:
        """Return the number of concurrent open meeting windows / active sessions."""
        try:
            wins = list_all_meeting_windows(include_non_call_hubs=False)
            count = len(wins)
            if self.active_session and count == 0:
                return 1
            return count
        except Exception:
            return 1 if self.active_session else 0

    def reset(self) -> None:
        self.state = MeetingDetectorState.NOT_RUNNING
        self._window_first_seen.clear()
        self._hwnd_first_seen.clear()
        self._suppression_timestamps.clear()
        self.prompted_session_ids.clear()
        self.dismissed_session_ids.clear()
        self.ignored_session_ids.clear()
        self.active_session = None
        self.active = None
        self.last_ended_session = None
        self.last_ended_active = None
        self._released_at = None
        self._is_recording = False

    def is_bot_free(self) -> bool:
        """
        Verify native desktop bot-free capture invariant.
        VOX captures 100% locally via Windows loopback & microphone audio APIs;
        zero third-party bot accounts (Otter, Read.ai, etc.) are ever deployed.
        """
        return True

    def get_supported_platforms(self) -> List[str]:
        """Return list of officially verified and detected meeting platforms."""
        return [
            "Microsoft Teams",
            "Zoom",
            "Google Meet",
            "Webex",
        ]

    def create_consent_prompt_data(
        self, session_info: Optional[MeetingSessionInfo] = None
    ) -> Dict[str, Any]:
        """
        Generate structured metadata for the 1-click recording consent dialog.
        Provides platform, clean title, window handle, bounds, and audio stream guarantees.
        """
        info = session_info or self.active_session
        if not info:
            return {
                "active": False,
                "is_bot_free": True,
                "message": "No active meeting session detected.",
            }

        return {
            "active": True,
            "session_id": info.session_id,
            "platform": info.platform,
            "clean_title": info.clean_title,
            "window_title": info.window_title,
            "window_hwnd": info.window_hwnd,
            "bounds": info.bounds,
            "is_bot_free": True,
            "bot_free_assurance": "100% native local capture via Windows audio APIs. Zero bot accounts deployed.",
            "audio_streams": [
                "Microphone (Local Voice)",
                "System Audio / Loopback (Remote Speakers)",
            ],
            "capture_modes": ["dual_track_audio", "audio_and_screen"],
            "suggested_prompt": f"Record {info.platform} call '{info.clean_title}'? (1-click consent, zero bots)",
        }

    def request_consent(
        self,
        controller: Any = None,
        session_info: Optional[MeetingSessionInfo] = None,
        on_decision: Optional[Callable[[str], None]] = None,
    ) -> Any:
        """
        Trigger 1-click recording consent flow for the detected meeting.
        If a UI controller is available and Qt is running, opens the non-activating CallConsentDialog.
        Otherwise returns prompt metadata and executes on_decision callback if provided.
        """
        info = session_info or self.active_session
        prompt_data = self.create_consent_prompt_data(info)

        if not prompt_data.get("active"):
            return None

        sess_id = prompt_data["session_id"]
        self.prompted_session_ids.add(sess_id)
        if self.active_session is None and info is not None:
            self.active_session = info

        # If Qt environment and controller are active, attempt launching CallConsentDialog
        if controller is not None:
            try:
                from voxlocal.ui.call_consent_dialog import CallConsentDialog
                dialog = CallConsentDialog(
                    app_name=prompt_data["platform"],
                    suggested_title=prompt_data["clean_title"],
                    controller=controller,
                    window_title=prompt_data["window_title"],
                    window_hwnd=prompt_data["window_hwnd"],
                )
                if on_decision:
                    def _wrap_approved():
                        self.mark_decision(sess_id, "approved")
                        on_decision("approved")
                    def _wrap_dismissed():
                        self.mark_decision(sess_id, "dismissed")
                        on_decision("dismissed")
                    dialog.accepted.connect(_wrap_approved)
                    dialog.rejected.connect(_wrap_dismissed)
                dialog.show()
                return dialog
            except Exception as exc:
                logger.warning("Could not launch CallConsentDialog UI: %s", exc)

        return prompt_data

