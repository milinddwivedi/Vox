"""Read-only Live Meeting Participant & Active-Speaker Tracker for VOX (v2.11.0).

Runs ONLY while a meeting recording is active, using pure-ctypes Windows UI Automation
(`IUIAutomation`) to passively read visible participant tiles, roster items, and active-speaker
indicators from Microsoft Teams (New & Classic), Zoom Desktop, Google Meet (Chrome/Edge),
and Webex.

Design guarantees:
- Zero meeting bots, zero cloud calls, zero IT admin permissions, zero external Python deps.
- Strictly read-only UIA queries (`ElementFromHandle` + `FindAll` + `get_CurrentName`).
- Zero COM reference leaks (`Release()` + `SysFreeString()` + `CoUninitialize()` in try/finally).
- Zero UI thread impact: runs in a low-frequency daemon thread (every 2.0s) only during recording.
- Strict positive classification filters out UI chrome, buttons, navigation labels, bots, and
  the local user (`You (Mic)`).
- Gracefully skips polling when the meeting window is minimized while preserving discovered names.
"""

from __future__ import annotations

import ctypes
from ctypes import POINTER, WINFUNCTYPE, byref, c_int, c_long, c_uint32, c_void_p, wintypes
import re
import threading
import time
from typing import Any, Callable, Dict, Iterable, List, Optional, Sequence, Set, Tuple

from voxlocal.core.logger import get_logger
from voxlocal.engine.speaker_intelligence import (
    clean_participant_display_name,
    deduplicate_participant_names,
    is_local_user_name,
    is_valid_human_speaker_name,
    normalize_person_key,
)

logger = get_logger("audio.live_participant_tracker")

user32 = getattr(ctypes, "windll", None) and getattr(ctypes.windll, "user32", None)
ole32 = getattr(ctypes, "windll", None) and getattr(ctypes.windll, "ole32", None)
oleaut32 = getattr(ctypes, "windll", None) and getattr(ctypes.windll, "oleaut32", None)
if oleaut32 is not None:
    try:
        oleaut32.SysFreeString.argtypes = [c_void_p]
        oleaut32.SysFreeString.restype = None
    except Exception:
        pass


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


class _Variant(ctypes.Structure):
    _fields_ = [
        ("vt", wintypes.WORD),
        ("r1", wintypes.WORD),
        ("r2", wintypes.WORD),
        ("r3", wintypes.WORD),
        ("val", ctypes.c_longlong),
        ("pad", ctypes.c_longlong),
    ]


# Windows UI Automation COM IIDs & ControlType IDs
_CLSID_CUIAUTOMATION = _ComGuid.from_str("FF48DBA4-60EF-4201-AA87-54103EEF594E")
_IID_IUIAUTOMATION = _ComGuid.from_str("30CBE57D-D9D0-452A-AB13-7AC5AC4825EE")
_UIA_CONTROLTYPE_PROPERTY_ID = 30003
_UIA_BUTTON_CONTROL_TYPE_ID = 50000
_UIA_LISTITEM_CONTROL_TYPE_ID = 50007
_UIA_TEXT_CONTROL_TYPE_ID = 50020
_UIA_TREEITEM_CONTROL_TYPE_ID = 50024
_UIA_CUSTOM_CONTROL_TYPE_ID = 50025
_UIA_GROUP_CONTROL_TYPE_ID = 50026
_UIA_DATAITEM_CONTROL_TYPE_ID = 50029
_UIA_PANE_CONTROL_TYPE_ID = 50033
_VT_I4 = 3
_TREESCOPE_DESCENDANTS = 4


def _vtable_fn(obj: c_void_p, idx: int, restype, *argtypes):
    vt = ctypes.cast(ctypes.cast(obj, POINTER(c_void_p))[0], POINTER(c_void_p))
    return WINFUNCTYPE(restype, c_void_p, *argtypes)(vt[idx])


# Explicit active-speaker banner / tile patterns across Teams, Zoom, Google Meet, Webex
_ACTIVE_SPEAKER_PREFIX_RE = re.compile(
    r"^\s*(?:currently\s+speaking|active\s+speaker|now\s+speaking|speaking|talking)\s*[:\-–—]\s*(.+?)\s*$",
    re.IGNORECASE,
)
_ACTIVE_SPEAKER_LABEL_ONLY_RE = re.compile(
    r"^\s*(?:currently\s+speaking|active\s+speaker|now\s+speaking|speaking|talking)\s*[:\-–—]?\s*$",
    re.IGNORECASE,
)
_ACTIVE_SPEAKER_IS_RE = re.compile(
    r"^\s*(.+?)\s+is\s+(?:currently\s+)?(?:speaking|talking)\b",
    re.IGNORECASE,
)
_ACTIVE_SPEAKER_SUFFIX_RE = re.compile(
    r"^\s*(.+?)(?:\s*,\s*[^,]{1,40})*?\s*(?:,\s*|\(\s*(?:[^()]{0,24},\s*)?)(?:\s*currently\s+)?(?:speaking|talking|active\s+speaker)(?:\s*\)|,.*|\s*$)",
    re.IGNORECASE,
)

# Explicit participant tile / roster status qualifiers (guarantees this UI element is a person tile)
_PARTICIPANT_STATUS_RE = re.compile(
    r"(?:,\s*(?:muted|unmuted|microphone\s+(?:is\s+)?(?:muted|unmuted|on|off)|"
    r"audio\s+(?:is\s+)?(?:muted|unmuted|on|off)|(?:computer|phone)\s+audio(?:\s+(?:muted|unmuted|on|off))?|"
    r"camera\s+(?:is\s+)?(?:on|off)|video\s+(?:is\s+)?(?:on|off|started|stopped)|"
    r"is\s+(?:muted|unmuted|speaking|talking|presenting|sharing|pinned|spotlighted)|"
    r"hand\s+(?:is\s+)?raised|raised\s+hand|presenting|sharing(?:\s+screen)?|screen\s+sharing|"
    r"pinned|spotlighted|in\s+waiting\s+room|in\s+this\s+meeting|in\s+meeting|"
    r"organizer|meeting\s+organizer|host|co-host|attendee|presenter|external|guest|unverified|verified)"
    r"|\s*\((?:external|guest|unverified|verified|organizer|meeting\s+organizer|host|co-host|presenter|presentation|in\s+meeting|muted|unmuted|host,\s*me)\))",
    re.IGNORECASE,
)

# Action / UI-chrome prefixes & phrases that are NEVER participant names
_UI_ACTION_PREFIX_RE = re.compile(
    r"^\s*(?:mute|unmute|pin|unpin|spotlight|remove|admit|deny|more\s+options|chat\s+with|"
    r"call|send|ask|make|lower|raise|show|hide|open|close|turn\s+on|turn\s+off|switch|"
    r"share|leave|end|join|record|start|stop|copy|download|upload|invite|search|filter|"
    r"select|toggle|view|change|manage|add|edit|delete|settings|audio|video|camera|"
    r"microphone|speaker|react|reaction|raise\s+hand|lower\s+hand|pop\s+out|enter|exit)\b",
    re.IGNORECASE,
)

_UI_CHROME_EXACT: Set[str] = {
    "in this meeting", "others invited", "meeting chat", "waiting room", "breakout rooms",
    "together mode", "large gallery", "gallery view", "speaker view", "focus mode",
    "full screen", "share screen", "meeting notes", "meeting details", "meeting info",
    "meeting options", "call health", "device settings", "audio settings", "video settings",
    "background effects", "live captions", "live transcription", "start recording",
    "stop recording", "microsoft teams", "zoom workplace", "zoom meeting", "google meet",
    "webex meeting", "raise hand", "lower hand", "more actions", "more options",
    "leave meeting", "end meeting", "new meeting", "join now", "add people", "copy link",
    "invite people", "show participants", "hide participants", "open chat", "close chat",
    "in call", "on hold", "currently speaking", "active speaker", "no one",
    "you are speaking", "you are muted", "my team", "my dev team", "asana",
}

_UI_CHROME_WORDS: Set[str] = {
    "meeting", "meetings", "call", "calls", "chat", "chats", "channel", "channels",
    "settings", "options", "details", "actions", "controls", "toolbar", "window",
    "screen", "gallery", "speaker", "speakers", "microphone", "camera", "audio",
    "video", "volume", "captions", "transcript", "recording", "recorder", "notes",
    "files", "calendar", "activity", "teams", "team", "dev", "zoom", "webex", "chrome", "edge",
    "notifications", "notification", "reactions", "apps", "copilot", "summary",
    "room", "rooms", "lobby", "waiting", "invited", "participants", "people",
    "present", "presenting", "share", "sharing", "screen", "window", "tab",
    "speaking", "talking", "pinned", "unpinned", "spotlight",
    "available", "busy", "away", "offline", "asana", "jira", "hubspot",
    "scrum", "standup", "weekly", "daily", "monthly", "sprint", "planning", "review",
    "demo", "training", "connector", "implementation", "management", "mgmt", "group",
    "plm", "wfx", "erp", "today", "yesterday", "tomorrow", "monday", "tuesday",
    "wednesday", "thursday", "friday", "saturday", "sunday",
}


def _extract_clean_person_from_tile(
    raw_head: str,
    *,
    local_user_name: str = "",
    local_user_email: str = "",
) -> Optional[str]:
    """Validate and clean the person-name portion extracted from a UIA label."""
    head = str(raw_head or "").strip()
    if not head or len(head) > 96:
        return None
    if _UI_ACTION_PREFIX_RE.match(head):
        return None
    # Strip trailing ", ..." status chain before cleaning
    if "," in head:
        # Preserve "Last, First" only when it has exactly 1 comma and no status keywords
        parts = [p.strip() for p in head.split(",") if p.strip()]
        if len(parts) >= 2:
            if not re.fullmatch(r"[A-Za-z][A-Za-z'\-]{1,22}", parts[1]):
                head = parts[0]
            elif parts[1].lower() in (
                "muted", "unmuted", "speaking", "talking", "host", "organizer",
                "guest", "external", "presenting", "unverified", "verified",
            ):
                head = parts[0]

    cleaned = clean_participant_display_name(head)
    if not cleaned:
        return None
    low = cleaned.lower()
    if low in _UI_CHROME_EXACT:
        return None
    if is_local_user_name(cleaned, local_user_name=local_user_name, local_user_email=local_user_email):
        return None
    if not is_valid_human_speaker_name(
        cleaned,
        local_user_name=local_user_name,
        local_user_email=local_user_email,
    ):
        return None
    words = [w.strip(".").lower() for w in cleaned.split() if w.strip(".")]
    if not words or any(w in _UI_CHROME_WORDS for w in words):
        return None
    return cleaned


def _looks_like_bare_roster_person(
    raw_label: str,
    *,
    local_user_name: str = "",
    local_user_email: str = "",
) -> Optional[str]:
    """Conservative check for plain ListItem/TreeItem names without status qualifiers (must be 2-3 Title-Case words)."""
    s = str(raw_label or "").strip()
    if not s or len(s) < 5 or len(s) > 48:
        return None
    if _UI_ACTION_PREFIX_RE.match(s):
        return None
    if any(ch in s for ch in (":", "/", "\\", "|", "@", "#", "$", "%", "?", "!", "0", "1", "2", "3", "4", "5", "6", "7", "8", "9")):
        return None
    cleaned = _extract_clean_person_from_tile(
        s,
        local_user_name=local_user_name,
        local_user_email=local_user_email,
    )
    if not cleaned:
        return None
    words = cleaned.split()
    if not (2 <= len(words) <= 3):
        return None
    if not all(re.fullmatch(r"[A-Z][a-z'\-]{1,22}(?:[A-Z][a-z'\-]{1,16})?", w) for w in words):
        return None
    return cleaned


def extract_participants_and_active_speaker(
    uia_items: Iterable[Any],
    *,
    platform_hint: str = "",
    local_user_name: str = "",
    local_user_email: str = "",
) -> Tuple[List[str], Optional[str]]:
    """
    Pure, deterministic parser converting raw UIA labels into `(participants, active_speaker)`.

    `uia_items` accepts either plain strings (convenient for unit tests) OR `(control_type_id, name)`
    tuples returned by `_read_uia_participant_elements_for_hwnd()`.
    """
    del platform_hint  # Parser is cross-platform (Teams, Zoom, Meet, Webex)
    items_list = list(uia_items)
    participants_raw: List[str] = []
    active_candidates: List[str] = []

    idx = 0
    n_items = len(items_list)
    while idx < n_items:
        item = items_list[idx]
        idx += 1
        if isinstance(item, tuple) and len(item) >= 2:
            ctype_id = int(item[0])
            label = str(item[1] or "").strip()
        else:
            ctype_id = _UIA_LISTITEM_CONTROL_TYPE_ID
            label = str(item or "").strip()

        if not label or len(label) < 2 or len(label) > 180:
            continue
        if _UI_ACTION_PREFIX_RE.match(label):
            continue

        # 0. Zoom Workplace 6.x split active-speaker header: ("Talking:", "Abhilash Mishra")
        if _ACTIVE_SPEAKER_LABEL_ONLY_RE.match(label) and idx < n_items:
            nxt_item = items_list[idx]
            nxt_label = str(nxt_item[1] if (isinstance(nxt_item, tuple) and len(nxt_item) >= 2) else nxt_item or "").strip()
            if nxt_label and not _UI_ACTION_PREFIX_RE.match(nxt_label):
                head_nxt = _PARTICIPANT_STATUS_RE.split(nxt_label, maxsplit=1)[0].strip(" ,-|")
                person_nxt = _extract_clean_person_from_tile(
                    head_nxt,
                    local_user_name=local_user_name,
                    local_user_email=local_user_email,
                )
                if person_nxt:
                    participants_raw.append(person_nxt)
                    active_candidates.append(person_nxt)
                    idx += 1
            continue

        # 1. Explicit active-speaker indicators ("Talking: Mike Emanuel", "Amar Vohra, speaking", "Riya is speaking")
        m_pre = _ACTIVE_SPEAKER_PREFIX_RE.match(label)
        if m_pre:
            person = _extract_clean_person_from_tile(
                m_pre.group(1),
                local_user_name=local_user_name,
                local_user_email=local_user_email,
            )
            if person:
                participants_raw.append(person)
                active_candidates.append(person)
            continue

        m_is = _ACTIVE_SPEAKER_IS_RE.match(label)
        if m_is:
            person = _extract_clean_person_from_tile(
                m_is.group(1),
                local_user_name=local_user_name,
                local_user_email=local_user_email,
            )
            if person:
                participants_raw.append(person)
                active_candidates.append(person)
            continue

        m_suf = _ACTIVE_SPEAKER_SUFFIX_RE.match(label)
        if m_suf:
            # Take prefix before the first status comma/parenthetical
            raw_head = m_suf.group(1)
            person = _extract_clean_person_from_tile(
                raw_head,
                local_user_name=local_user_name,
                local_user_email=local_user_email,
            )
            if person:
                participants_raw.append(person)
                active_candidates.append(person)
            continue

        # 2. Explicit participant tile / roster item with status qualifier
        if _PARTICIPANT_STATUS_RE.search(label):
            # Split before the first qualifier so clean name remains
            head = _PARTICIPANT_STATUS_RE.split(label, maxsplit=1)[0].strip(" ,-|")
            person = _extract_clean_person_from_tile(
                head,
                local_user_name=local_user_name,
                local_user_email=local_user_email,
            )
            if person:
                participants_raw.append(person)
            continue

        # 3. Clean 2-3 word Title-Case name directly inside a ListItem/TreeItem roster element
        if ctype_id in (_UIA_LISTITEM_CONTROL_TYPE_ID, _UIA_TREEITEM_CONTROL_TYPE_ID):
            person = _looks_like_bare_roster_person(
                label,
                local_user_name=local_user_name,
                local_user_email=local_user_email,
            )
            if person:
                participants_raw.append(person)

    participants = deduplicate_participant_names(participants_raw)
    active_speaker: Optional[str] = None
    if active_candidates:
        # Prefer the fullest canonical spelling from `participants` if available
        cand_dedup = deduplicate_participant_names(active_candidates)
        if len(cand_dedup) == 1:
            active_speaker = cand_dedup[0]
        elif cand_dedup:
            # Multiple tiles simultaneously flagged speaking: keep first unique non-ambiguous only if same person
            norms = {normalize_person_key(c) for c in cand_dedup}
            if len(norms) == 1:
                active_speaker = cand_dedup[0]
        if active_speaker:
            anorm = normalize_person_key(active_speaker)
            for p in participants:
                if normalize_person_key(p) == anorm or (
                    len(anorm.split()) == 1 and p.lower().split()[0] == anorm
                ):
                    active_speaker = p
                    break

    return participants, active_speaker


def _get_hwnd_title(hwnd: int) -> str:
    if not hwnd or hwnd <= 0 or user32 is None:
        return ""
    try:
        n = int(user32.GetWindowTextLengthW(wintypes.HWND(hwnd)) or 0)
        if n <= 0:
            return ""
        buf = ctypes.create_unicode_buffer(n + 1)
        user32.GetWindowTextW(wintypes.HWND(hwnd), buf, n + 1)
        return str(buf.value or "").strip()
    except Exception:
        return ""


def _is_non_call_chat_or_hub_title(win_title: str, platform_hint: str = "") -> bool:
    """Return True if a top-level window is Teams/Zoom main Chat/Calendar/Home hub (never scan for participants!)."""
    tl = (win_title or "").strip().lower()
    if not tl:
        return False
    plat = (platform_hint or "").strip().lower()
    if tl in (
        "microsoft teams",
        "microsoft teams classic",
        "teams",
        "zoom",
        "zoom workplace",
        "zoom cloud meetings",
        "program manager",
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
        "feeds |",
        "meet |",
        "assignments |",
        "grades |",
    )):
        return True
    if "zoom" in plat and tl in ("home", "team chat", "meetings", "contacts", "mail", "calendar"):
        return True
    return False


def _enumerate_same_pid_visible_hwnds(
    primary_hwnd: int,
    pid: int = 0,
    platform_hint: str = "",
) -> List[int]:
    """Return visible call/participant windows for the meeting PID (or sibling Zoom/Teams PIDs), strictly excluding Chat/Sidebar hubs."""
    hwnds: List[int] = []
    if user32 is None:
        return [primary_hwnd] if primary_hwnd > 0 else []
    target_pid = int(pid or 0)
    if target_pid <= 0 and primary_hwnd > 0:
        try:
            proc_id = wintypes.DWORD(0)
            user32.GetWindowThreadProcessId(wintypes.HWND(primary_hwnd), byref(proc_id))
            target_pid = int(proc_id.value or 0)
        except Exception:
            target_pid = 0
    if primary_hwnd > 0:
        try:
            if user32.IsWindow(wintypes.HWND(primary_hwnd)) and not user32.IsIconic(wintypes.HWND(primary_hwnd)):
                p_title = _get_hwnd_title(primary_hwnd)
                if not _is_non_call_chat_or_hub_title(p_title, platform_hint):
                    hwnds.append(int(primary_hwnd))
        except Exception:
            pass
    if target_pid <= 0 and not platform_hint:
        return hwnds

    target_proc_names: Set[str] = set()
    pl_low = (platform_hint or "").lower()
    if "zoom" in pl_low:
        target_proc_names.update({"zoom.exe", "cpthost.exe"})
    elif "teams" in pl_low:
        target_proc_names.update({"ms-teams.exe", "teams.exe"})

    found: List[int] = list(hwnds)
    seen = set(found)
    try:
        from voxlocal.video.meeting_capture import get_window_pid_and_process_name
    except Exception:
        get_window_pid_and_process_name = None  # type: ignore

    try:
        EnumWindowsProc = WINFUNCTYPE(wintypes.BOOL, wintypes.HWND, wintypes.LPARAM)

        def _cb(h: int, _lp: int) -> bool:
            hi = int(h or 0)
            if hi <= 0 or hi in seen:
                return True
            try:
                if not user32.IsWindowVisible(wintypes.HWND(hi)) or user32.IsIconic(wintypes.HWND(hi)):
                    return True
                p = wintypes.DWORD(0)
                user32.GetWindowThreadProcessId(wintypes.HWND(hi), byref(p))
                p_int = int(p.value or 0)
                same_pid = bool(target_pid > 0 and p_int == target_pid)
                same_app = False
                if not same_pid and target_proc_names and get_window_pid_and_process_name is not None:
                    _, proc_nm = get_window_pid_and_process_name(hi)
                    same_app = str(proc_nm or "").lower() in target_proc_names
                if same_pid or same_app:
                    w_title = _get_hwnd_title(hi)
                    if _is_non_call_chat_or_hub_title(w_title, platform_hint):
                        return True
                    seen.add(hi)
                    found.append(hi)
            except Exception:
                pass
            return len(found) < 6

        user32.EnumWindows(EnumWindowsProc(_cb), 0)
    except Exception:
        pass
    return found


def _read_uia_participant_elements_for_hwnd(
    hwnd: int,
    *,
    max_items_per_type: int = 350,
    allow_minimized: bool = False,
) -> List[Tuple[int, str]]:
    """Read accessible participant & active-speaker UIA names from `hwnd` via pure-ctypes IUIAutomation."""
    if not hwnd or hwnd <= 0 or user32 is None or ole32 is None or oleaut32 is None:
        return []
    try:
        if not user32.IsWindow(wintypes.HWND(hwnd)):
            return []
        if (not allow_minimized) and user32.IsIconic(wintypes.HWND(hwnd)):
            return []
    except Exception:
        return []

    items: List[Tuple[int, str]] = []
    need_uninit = False
    try:
        hr_ci = int(ole32.CoInitializeEx(None, 0))
        if hr_ci in (0, 1):
            need_uninit = True
        elif (hr_ci & 0xFFFFFFFF) != 0x80010106:
            return []

        uia = c_void_p()
        hr = int(
            ole32.CoCreateInstance(
                byref(_CLSID_CUIAUTOMATION),
                None,
                1,  # CLSCTX_INPROC_SERVER
                byref(_IID_IUIAUTOMATION),
                byref(uia),
            )
        )
        if hr != 0 or not uia.value:
            return []

        try:
            elem = c_void_p()
            # IUIAutomation::ElementFromHandle (vtable idx 6)
            hr_el = _vtable_fn(uia, 6, c_long, wintypes.HWND, POINTER(c_void_p))(
                uia, wintypes.HWND(hwnd), byref(elem)
            )
            if hr_el != 0 or not elem.value:
                return []
            try:
                for ctype_id in (
                    _UIA_LISTITEM_CONTROL_TYPE_ID,
                    _UIA_GROUP_CONTROL_TYPE_ID,
                    _UIA_TEXT_CONTROL_TYPE_ID,
                    _UIA_TREEITEM_CONTROL_TYPE_ID,
                    _UIA_BUTTON_CONTROL_TYPE_ID,
                    _UIA_DATAITEM_CONTROL_TYPE_ID,
                    _UIA_CUSTOM_CONTROL_TYPE_ID,
                    _UIA_PANE_CONTROL_TYPE_ID,
                ):
                    var = _Variant()
                    var.vt = _VT_I4
                    var.val = ctype_id
                    cond = c_void_p()
                    # IUIAutomation::CreatePropertyCondition (vtable idx 23)
                    if (
                        _vtable_fn(uia, 23, c_long, c_int, _Variant, POINTER(c_void_p))(
                            uia, _UIA_CONTROLTYPE_PROPERTY_ID, var, byref(cond)
                        )
                        != 0
                        or not cond.value
                    ):
                        continue
                    try:
                        arr = c_void_p()
                        # IUIAutomationElement::FindAll (vtable idx 6)
                        if (
                            _vtable_fn(elem, 6, c_long, c_int, c_void_p, POINTER(c_void_p))(
                                elem, _TREESCOPE_DESCENDANTS, cond, byref(arr)
                            )
                            != 0
                            or not arr.value
                        ):
                            continue
                        try:
                            n_items = c_int(0)
                            _vtable_fn(arr, 3, c_long, POINTER(c_int))(arr, byref(n_items))
                            for i in range(min(int(n_items.value), max_items_per_type)):
                                node = c_void_p()
                                if (
                                    _vtable_fn(arr, 4, c_long, c_int, POINTER(c_void_p))(
                                        arr, i, byref(node)
                                    )
                                    != 0
                                    or not node.value
                                ):
                                    continue
                                try:
                                    bstr = c_void_p()
                                    # IUIAutomationElement::get_CurrentName (vtable idx 23)
                                    if (
                                        _vtable_fn(node, 23, c_long, POINTER(c_void_p))(
                                            node, byref(bstr)
                                        )
                                        == 0
                                        and bstr.value
                                    ):
                                        try:
                                            txt = ctypes.wstring_at(bstr.value).strip()
                                            if txt:
                                                items.append((ctype_id, txt))
                                        finally:
                                            oleaut32.SysFreeString(bstr)
                                finally:
                                    _vtable_fn(node, 2, c_uint32)(node)
                        finally:
                            _vtable_fn(arr, 2, c_uint32)(arr)
                    finally:
                        _vtable_fn(cond, 2, c_uint32)(cond)
            finally:
                _vtable_fn(elem, 2, c_uint32)(elem)
        finally:
            _vtable_fn(uia, 2, c_uint32)(uia)
    except Exception as exc:
        logger.debug("Live UIA participant scan skipped for HWND=%s: %s", hwnd, exc)
    finally:
        if need_uninit:
            try:
                ole32.CoUninitialize()
            except Exception:
                pass
    return items


class LiveParticipantTracker:
    """
    Lightweight background tracker capturing live participant roster & active-speaker intervals
    from the active Teams/Zoom/Meet/Webex call window during an active recording.
    """

    def __init__(
        self,
        hwnd_provider: Callable[[], int],
        *,
        pid_provider: Optional[Callable[[], int]] = None,
        platform_provider: Optional[Callable[[], str]] = None,
        elapsed_sec_provider: Optional[Callable[[], float]] = None,
        is_paused_provider: Optional[Callable[[], bool]] = None,
        platform_hint: str = "",
        local_user_name: str = "",
        local_user_email: str = "",
        local_user_emails: Optional[Sequence[str]] = None,
        poll_interval: float = 1.0,
        uia_reader: Optional[Callable[[int], List[Tuple[int, str]]]] = None,
    ) -> None:
        self._hwnd_provider = hwnd_provider
        self._pid_provider = pid_provider
        self._platform_provider = platform_provider
        self._elapsed_sec_provider = elapsed_sec_provider
        self._is_paused_provider = is_paused_provider
        self._platform_hint = str(platform_hint or "")
        self._local_user_name = str(local_user_name or "")
        all_em = [str(e or "").strip().lower() for e in (local_user_emails or []) if str(e or "").strip()]
        if local_user_email and str(local_user_email).strip().lower() not in all_em:
            all_em.insert(0, str(local_user_email).strip().lower())
        self._local_user_email = all_em[0] if all_em else ""
        self._local_user_emails = all_em
        self._poll_interval = max(0.5, float(poll_interval or 1.0))
        self._custom_uia_reader = uia_reader is not None
        self._uia_reader = uia_reader or _read_uia_participant_elements_for_hwnd

        self._lock = threading.Lock()
        self._stop_evt = threading.Event()
        self._thread: Optional[threading.Thread] = None
        self._start_mono: float = 0.0
        self._max_elapsed_sec: float = 0.0
        self._minimized_poll_counter: int = 0
        self._participants: List[str] = []
        self._timeline: List[Dict[str, Any]] = []
        self._participant_events: Dict[str, Dict[str, Any]] = {}
        self._polls_completed: int = 0

    def start(self) -> None:
        with self._lock:
            if self._thread is not None and self._thread.is_alive():
                return
            self._stop_evt.clear()
            self._start_mono = time.monotonic()
            self._thread = threading.Thread(
                target=self._run_loop,
                name="VOX-LiveParticipantTracker",
                daemon=True,
            )
            self._thread.start()

    def stop(self) -> Tuple[List[str], List[Dict[str, Any]]]:
        self._stop_evt.set()
        thr = self._thread
        if thr is not None and thr.is_alive():
            try:
                thr.join(timeout=1.5)
            except Exception:
                pass
        self._thread = None
        return self.snapshot()

    def snapshot(self) -> Tuple[List[str], List[Dict[str, Any]]]:
        with self._lock:
            return list(self._participants), [dict(item) for item in self._timeline]

    def get_participant_events(self) -> List[Dict[str, Any]]:
        """Return structured join/leave/presence telemetry per observed participant."""
        with self._lock:
            return [
                {
                    "name": ev["name"],
                    "first_seen_sec": ev["first_seen_sec"],
                    "last_seen_sec": ev["last_seen_sec"],
                    "polls_seen": ev["polls_seen"],
                    "intervals": [list(iv) for iv in ev.get("intervals") or []],
                    "source": "uia_live",
                }
                for ev in self._participant_events.values()
            ]

    def poll_once(self, *, elapsed_sec: Optional[float] = None) -> Tuple[List[str], Optional[str]]:
        """Execute a single read-only poll cycle (exposed cleanly for deterministic unit tests)."""
        if self._is_paused_provider is not None:
            try:
                if bool(self._is_paused_provider()):
                    return [], None
            except Exception:
                pass
        hwnd = 0
        try:
            hwnd = int(self._hwnd_provider() or 0)
        except Exception:
            hwnd = 0
        pid = 0
        if self._pid_provider is not None:
            try:
                pid = int(self._pid_provider() or 0)
            except Exception:
                pid = 0
        if hwnd <= 0 and pid <= 0:
            return [], None

        eff_plat = self._platform_hint
        if self._platform_provider is not None:
            try:
                eff_plat = str(self._platform_provider() or eff_plat)
            except Exception:
                pass

        if self._custom_uia_reader:
            raw_elements = self._uia_reader(hwnd) if hwnd > 0 else []
        else:
            target_hwnds = _enumerate_same_pid_visible_hwnds(hwnd, pid=pid, platform_hint=eff_plat)
            raw_elements = []
            for th in target_hwnds:
                raw_elements.extend(self._uia_reader(th))
            # Minimized Teams/Zoom fallback: Chromium/WebView2 retains its accessible UIA tree even when
            # minimized; poll cleanly every 3rd cycle without stealing focus or restoring the window!
            if (not raw_elements) and hwnd > 0 and user32 is not None:
                try:
                    self._minimized_poll_counter += 1
                    if (
                        self._minimized_poll_counter % 3 == 1
                        and user32.IsWindow(wintypes.HWND(hwnd))
                        and user32.IsIconic(wintypes.HWND(hwnd))
                        and not _is_non_call_chat_or_hub_title(_get_hwnd_title(hwnd), eff_plat)
                    ):
                        raw_elements = _read_uia_participant_elements_for_hwnd(
                            hwnd, max_items_per_type=180, allow_minimized=True
                        )
                except Exception:
                    pass
        if not raw_elements:
            return [], None

        found_parts, active_spk = extract_participants_and_active_speaker(
            raw_elements,
            platform_hint=eff_plat,
            local_user_name=self._local_user_name,
            local_user_email=self._local_user_email,
        )
        # Filter against any additional local user emails (multi-account safety)
        if len(self._local_user_emails) > 1:
            from voxlocal.engine.speaker_intelligence import is_local_user_name
            found_parts = [
                p for p in found_parts
                if not any(is_local_user_name(p, self._local_user_name, em) for em in self._local_user_emails)
            ]
            if active_spk and any(is_local_user_name(active_spk, self._local_user_name, em) for em in self._local_user_emails):
                active_spk = None

        if elapsed_sec is not None:
            now_sec = float(elapsed_sec)
        elif self._elapsed_sec_provider is not None:
            try:
                now_sec = max(0.0, float(self._elapsed_sec_provider()))
            except Exception:
                now_sec = max(0.0, time.monotonic() - (self._start_mono or time.monotonic()))
            if now_sec <= 0.0 and self._max_elapsed_sec > 0.0:
                now_sec = self._max_elapsed_sec
        else:
            now_sec = max(0.0, time.monotonic() - (self._start_mono or time.monotonic()))
        if now_sec > self._max_elapsed_sec:
            self._max_elapsed_sec = now_sec
        elif now_sec < self._max_elapsed_sec and elapsed_sec is None:
            now_sec = self._max_elapsed_sec

        half_step = min(0.75, self._poll_interval * 0.5)
        iv_start = round(max(0.0, now_sec - half_step), 2)
        iv_end = round(now_sec + half_step, 2)

        with self._lock:
            self._polls_completed += 1
            if found_parts:
                self._participants = deduplicate_participant_names(self._participants + found_parts)
                for p in found_parts:
                    pk = normalize_person_key(p)
                    ev = self._participant_events.get(pk)
                    if ev is None:
                        self._participant_events[pk] = {
                            "name": p,
                            "first_seen_sec": round(now_sec, 2),
                            "last_seen_sec": round(now_sec, 2),
                            "polls_seen": 1,
                            "intervals": [[round(now_sec, 2), round(now_sec, 2)]],
                        }
                    else:
                        if len(p) > len(ev["name"]):
                            ev["name"] = p
                        ev["last_seen_sec"] = round(now_sec, 2)
                        ev["polls_seen"] = int(ev["polls_seen"]) + 1
                        ivs = ev["intervals"]
                        if ivs and (now_sec - float(ivs[-1][1])) <= max(12.0, self._poll_interval * 6.0):
                            ivs[-1][1] = round(now_sec, 2)
                        else:
                            ivs.append([round(now_sec, 2), round(now_sec, 2)])
            if active_spk:
                if (
                    self._timeline
                    and normalize_person_key(self._timeline[-1]["speaker"]) == normalize_person_key(active_spk)
                    and (iv_start - float(self._timeline[-1]["end_sec"])) <= (self._poll_interval * 1.6)
                ):
                    self._timeline[-1]["end_sec"] = max(float(self._timeline[-1]["end_sec"]), iv_end)
                    # Upgrade to fuller canonical spelling if newly discovered
                    if len(active_spk) > len(str(self._timeline[-1]["speaker"])):
                        self._timeline[-1]["speaker"] = active_spk
                else:
                    self._timeline.append(
                        {
                            "start_sec": iv_start,
                            "end_sec": iv_end,
                            "speaker": active_spk,
                        }
                    )
        return found_parts, active_spk

    def _run_loop(self) -> None:
        # Small initial delay so recording streams initialize cleanly first
        if self._stop_evt.wait(0.8):
            return
        while not self._stop_evt.is_set():
            try:
                self.poll_once()
            except Exception as exc:
                logger.debug("LiveParticipantTracker poll note: %s", exc)
            if self._stop_evt.wait(self._poll_interval):
                break
