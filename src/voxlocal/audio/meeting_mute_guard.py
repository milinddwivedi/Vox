"""Real-time Meeting App & Hardware Microphone Mute Privacy Guard for VOX.

When the user mutes themselves inside Microsoft Teams, Zoom, Google Meet, or Webex
(or mutes their Windows microphone), VOX detects the muted state locally using
pure-ctypes Windows UI Automation (`IUIAutomation`) + Windows Core Audio
(`IAudioEndpointVolume::GetMute`) and suppresses microphone recording into
`mic_track.wav` / `meeting_mixed.wav` / muxed video — even if the user speaks to
another person or dictates into a different application while muted on the call.

Design guarantees:
- Zero external Python dependencies (100% pure ctypes Windows APIs).
- Runs ONLY while a meeting recording is active (zero idle overhead).
- Fail-open on unknown/in-person meetings (never silences an unmuted user unless
  an explicit muted button state or hardware mic mute is positively confirmed).
- Preserves mute state cleanly when the user minimizes Teams/Zoom while muted,
  and also inspects Teams `Meeting compact view` / Zoom mini toolbars live.
"""

from __future__ import annotations

import ctypes
from ctypes import POINTER, WINFUNCTYPE, byref, c_int, c_long, c_uint32, c_void_p, wintypes
import re
import threading
import time
from typing import Callable, Iterable, List, Optional, Tuple

from voxlocal.core.logger import get_logger

logger = get_logger("audio.mute_guard")

user32 = ctypes.windll.user32
ole32 = getattr(ctypes.windll, "ole32", None)
oleaut32 = getattr(ctypes.windll, "oleaut32", None)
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


# Windows UI Automation COM IIDs
_CLSID_CUIAUTOMATION = _ComGuid.from_str("FF48DBA4-60EF-4201-AA87-54103EEF594E")
_IID_IUIAUTOMATION = _ComGuid.from_str("30CBE57D-D9D0-452A-AB13-7AC5AC4825EE")
_UIA_CONTROLTYPE_PROPERTY_ID = 30003
_UIA_BUTTON_CONTROL_TYPE_ID = 50000
_UIA_CHECKBOX_CONTROL_TYPE_ID = 50002
_UIA_SPLITBUTTON_CONTROL_TYPE_ID = 50031
_VT_I4 = 3
_TREESCOPE_DESCENDANTS = 4

# Windows Core Audio (WASAPI) COM IIDs for hardware/system mic mute
_CLSID_MMDEVICE_ENUMERATOR = _ComGuid.from_str("BCDE0395-E52F-467C-8E3D-C4579291692E")
_IID_IMMDEVICE_ENUMERATOR = _ComGuid.from_str("A95664D2-9614-4F35-A746-DE8DB63617E6")
_IID_IAUDIOENDPOINTVOLUME = _ComGuid.from_str("5CDF2C82-841E-4546-9722-0CF74078229A")


def _vtable_fn(obj: c_void_p, idx: int, restype, *argtypes):
    vt = ctypes.cast(ctypes.cast(obj, POINTER(c_void_p))[0], POINTER(c_void_p))
    return WINFUNCTYPE(restype, c_void_p, *argtypes)(vt[idx])


# Strictly ignore non-self mute controls (host "mute all", speaker mute, tab mute, audio settings)
_IGNORE_MUTE_BUTTON_RE = re.compile(
    r"(?:\bmute\s+all\b|\bunmute\s+all\b|\bmute\s+participant|\bunmute\s+participant|"
    r"\bmute\s+everyone\b|\bmute\s+notification|\bmute\s+sound|\bmute\s+speaker|"
    r"\bmute\s+site\b|\bmute\s+tab\b|\bopen\s+audio\s+options\b|\baudio\s+settings\b|"
    r"\bselect\s+a\s+microphone\b|\bmicrophone\s+settings\b|\bmore\s+audio\b)",
    re.IGNORECASE,
)

# Explicit positive signals that the user's OWN meeting microphone is currently MUTED
# Strict anchors prevent matching participant buttons like "Unmute John Smith" or "Unmute chat".
_MUTED_BUTTON_PATTERNS: Tuple[re.Pattern[str], ...] = (
    re.compile(r"^\s*unmute(?:\s+(?:mic|microphone|my\s+audio|audio|me))?(?:\s*(?:[\(\[,—\-].*)?)?$", re.IGNORECASE),
    re.compile(r"^\s*unmute\s+(?:mic|microphone|my\s+audio|audio|me)\b", re.IGNORECASE),
    re.compile(r"\bturn\s+on\s+microphone\b", re.IGNORECASE),
    re.compile(r"\bcurrently\s+muted\b", re.IGNORECASE),
    re.compile(r"\b(?:mic|microphone)\s+(?:is\s+)?muted\b", re.IGNORECASE),
    re.compile(r"\bunmute\s+mic\b", re.IGNORECASE),
)

# Explicit positive signals that the user's OWN meeting microphone is currently UNMUTED (live)
_UNMUTED_BUTTON_PATTERNS: Tuple[re.Pattern[str], ...] = (
    re.compile(r"^\s*mute(?:\s+(?:mic|microphone|my\s+audio|audio|me))?(?:\s*(?:[\(\[,—\-].*)?)?$", re.IGNORECASE),
    re.compile(r"^\s*mute\s+(?:mic|microphone|my\s+audio|audio|me)\b", re.IGNORECASE),
    re.compile(r"\bturn\s+off\s+microphone\b", re.IGNORECASE),
    re.compile(r"\bcurrently\s+unmuted\b", re.IGNORECASE),
    re.compile(r"\b(?:mic|microphone)\s+(?:is\s+)?unmuted\b", re.IGNORECASE),
    re.compile(r"\bmute\s+mic\b", re.IGNORECASE),
)


def classify_uia_mic_button_state(
    button_names: Iterable[str],
    platform_hint: str = "",
) -> Optional[bool]:
    """Classify self-microphone mute state from UI Automation button names.

    Returns:
        - `True`  if the meeting app positively shows the user's own mic is MUTED
                  (e.g. 'Unmute mic', 'Unmute my audio', 'Turn on microphone').
        - `False` if the meeting app positively shows the user's own mic is LIVE/UNMUTED
                  (e.g. 'Mute mic', 'Mute my audio', 'Turn off microphone').
        - `None`  if no self-microphone button was recognized.
    """
    saw_muted = False
    saw_unmuted = False
    for raw in button_names:
        name = (raw or "").strip()
        if not name or len(name) > 120:
            continue
        if _IGNORE_MUTE_BUTTON_RE.search(name):
            continue
        # Check muted patterns first (since "unmute" contains substring "mute")
        if any(pat.search(name) for pat in _MUTED_BUTTON_PATTERNS):
            saw_muted = True
            continue
        if any(pat.search(name) for pat in _UNMUTED_BUTTON_PATTERNS):
            saw_unmuted = True

    if saw_muted and not saw_unmuted:
        return True
    if saw_unmuted and not saw_muted:
        return False
    # If both appear (rare compound label), prefer explicit unmuted fail-open unless muted-only
    return False if saw_unmuted else None


def is_windows_default_mic_muted() -> bool:
    """Return True if the default Windows capture microphone endpoint is muted at OS/hardware level."""
    if ole32 is None:
        return False
    need_uninit = False
    try:
        hr_ci = int(ole32.CoInitializeEx(None, 0))
        if hr_ci in (0, 1):
            need_uninit = True
        elif (hr_ci & 0xFFFFFFFF) != 0x80010106:
            return False

        enum_ptr = c_void_p()
        hr = int(
            ole32.CoCreateInstance(
                byref(_CLSID_MMDEVICE_ENUMERATOR),
                None,
                23,
                byref(_IID_IMMDEVICE_ENUMERATOR),
                byref(enum_ptr),
            )
        )
        if hr != 0 or not enum_ptr.value:
            return False
        try:
            # Check eCapture (1) with eCommunications (2), fallback eConsole (0)
            for role in (2, 0):
                dev_ptr = c_void_p()
                # IMMDeviceEnumerator::GetDefaultAudioEndpoint (vtable idx 4)
                hr_d = _vtable_fn(enum_ptr, 4, c_long, c_int, c_int, POINTER(c_void_p))(
                    enum_ptr, 1, role, byref(dev_ptr)
                )
                if hr_d != 0 or not dev_ptr.value:
                    continue
                try:
                    vol_ptr = c_void_p()
                    # IMMDevice::Activate (vtable idx 3)
                    hr_v = _vtable_fn(
                        dev_ptr,
                        3,
                        c_long,
                        POINTER(_ComGuid),
                        wintypes.DWORD,
                        c_void_p,
                        POINTER(c_void_p),
                    )(dev_ptr, byref(_IID_IAUDIOENDPOINTVOLUME), 23, None, byref(vol_ptr))
                    if hr_v == 0 and vol_ptr.value:
                        try:
                            muted_flag = wintypes.BOOL(0)
                            # IAudioEndpointVolume::GetMute (vtable idx 15)
                            if (
                                _vtable_fn(vol_ptr, 15, c_long, POINTER(wintypes.BOOL))(
                                    vol_ptr, byref(muted_flag)
                                )
                                == 0
                            ):
                                return bool(muted_flag.value)
                        finally:
                            _vtable_fn(vol_ptr, 2, c_uint32)(vol_ptr)
                finally:
                    _vtable_fn(dev_ptr, 2, c_uint32)(dev_ptr)
        finally:
            _vtable_fn(enum_ptr, 2, c_uint32)(enum_ptr)
    except Exception:
        return False
    finally:
        if need_uninit:
            try:
                ole32.CoUninitialize()
            except Exception:
                pass
    return False


def _read_uia_button_names_for_hwnd(hwnd: int, max_buttons: int = 160) -> List[str]:
    """Read accessible Button/CheckBox/SplitButton names from `hwnd` via pure-ctypes IUIAutomation."""
    if not hwnd or hwnd <= 0 or ole32 is None or oleaut32 is None:
        return []
    if not user32.IsWindow(wintypes.HWND(hwnd)):
        return []

    names: List[str] = []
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
                    _UIA_BUTTON_CONTROL_TYPE_ID,
                    _UIA_SPLITBUTTON_CONTROL_TYPE_ID,
                    _UIA_CHECKBOX_CONTROL_TYPE_ID,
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
                            for i in range(min(int(n_items.value), max_buttons)):
                                btn = c_void_p()
                                if (
                                    _vtable_fn(arr, 4, c_long, c_int, POINTER(c_void_p))(
                                        arr, i, byref(btn)
                                    )
                                    != 0
                                    or not btn.value
                                ):
                                    continue
                                try:
                                    bstr = c_void_p()
                                    # IUIAutomationElement::get_CurrentName (vtable idx 23)
                                    if (
                                        _vtable_fn(btn, 23, c_long, POINTER(c_void_p))(
                                            btn, byref(bstr)
                                        )
                                        == 0
                                        and bstr.value
                                    ):
                                        try:
                                            txt = ctypes.wstring_at(bstr.value)
                                            if txt:
                                                names.append(txt)
                                        finally:
                                            oleaut32.SysFreeString(bstr)
                                finally:
                                    _vtable_fn(btn, 2, c_uint32)(btn)
                        finally:
                            _vtable_fn(arr, 2, c_uint32)(arr)
                    finally:
                        _vtable_fn(cond, 2, c_uint32)(cond)
                    # Short-circuit as soon as a clear mic button is found in Button controls
                    if classify_uia_mic_button_state(names) is not None:
                        break
            finally:
                _vtable_fn(elem, 2, c_uint32)(elem)
        finally:
            _vtable_fn(uia, 2, c_uint32)(uia)
    except Exception as exc:
        logger.debug("UIA button inspection skipped for HWND=%s: %s", hwnd, exc)
    finally:
        if need_uninit:
            try:
                ole32.CoUninitialize()
            except Exception:
                pass
    return names


def query_window_mic_mute_state(
    hwnd: int,
    platform_hint: str = "",
    pid: int = 0,
) -> Optional[bool]:
    """Query whether the user is muted inside the active Teams/Zoom/Meet/Webex window.

    When the main Teams window is minimized, also inspects Teams' floating
    `Meeting compact view` / Call Monitor overlay so live mute toggles work while minimized.
    """
    plat_low = (platform_hint or "").strip().lower()
    probe_hwnds: List[int] = []
    if hwnd and hwnd > 0 and user32.IsWindow(wintypes.HWND(hwnd)):
        if not user32.IsIconic(wintypes.HWND(hwnd)):
            probe_hwnds.append(int(hwnd))
        elif "teams" in plat_low:
            # Main Teams call window is minimized -> inspect compact view / PiP overlay if open
            try:
                from voxlocal.video.meeting_capture import find_teams_call_monitor_window
                mon = find_teams_call_monitor_window(pid or None)
                if mon and mon.get("hwnd"):
                    probe_hwnds.append(int(mon["hwnd"]))
            except Exception:
                pass
        elif "zoom" in plat_low:
            try:
                from voxlocal.video.meeting_capture import find_zoom_sharing_session
                shr = find_zoom_sharing_session(pid or None)
                if shr and shr.get("hwnd"):
                    probe_hwnds.append(int(shr["hwnd"]))
            except Exception:
                pass

    for ph in probe_hwnds:
        names = _read_uia_button_names_for_hwnd(ph)
        if names:
            state = classify_uia_mic_button_state(names, platform_hint=platform_hint)
            if state is not None:
                return state
    return None


class MeetingMuteGuard:
    """Background monitor synchronizing VOX's mic capture with the meeting app's Mute button."""

    def __init__(self, poll_interval_sec: float = 0.45) -> None:
        self._poll_interval = max(0.25, float(poll_interval_sec))
        self._lock = threading.RLock()
        self._stop_evt = threading.Event()
        self._thread: Optional[threading.Thread] = None
        self._hwnd: int = 0
        self._platform: str = ""
        self._pid: int = 0
        self._on_mute_changed: Optional[Callable[[bool, str], None]] = None
        self._is_muted: bool = False
        self._last_reason: str = ""
        self._ever_confirmed_uia: bool = False
        self._session_gen: int = 0

    @property
    def is_muted(self) -> bool:
        with self._lock:
            return self._is_muted

    def start(
        self,
        *,
        hwnd: Optional[int],
        platform: str = "",
        pid: Optional[int] = None,
        on_mute_changed: Optional[Callable[[bool, str], None]] = None,
    ) -> None:
        self.stop()
        with self._lock:
            self._hwnd = int(hwnd or 0)
            self._platform = (platform or "").strip()
            self._pid = int(pid or 0)
            self._on_mute_changed = on_mute_changed
            self._is_muted = False
            self._last_reason = ""
            self._ever_confirmed_uia = False
            self._session_gen += 1
            self._stop_evt.clear()
            self._thread = threading.Thread(
                target=self._poll_loop,
                name="VoxMeetingMuteGuard",
                daemon=True,
            )
            self._thread.start()

    def update_target(
        self,
        *,
        hwnd: Optional[int] = None,
        platform: Optional[str] = None,
        pid: Optional[int] = None,
    ) -> None:
        with self._lock:
            if hwnd is not None and int(hwnd) > 0:
                self._hwnd = int(hwnd)
            if platform:
                self._platform = platform.strip()
            if pid is not None and int(pid) > 0:
                self._pid = int(pid)

    def stop(self) -> None:
        self._stop_evt.set()
        with self._lock:
            self._session_gen += 1
            td = self._thread
            self._thread = None
        if td is not None and td.is_alive() and td is not threading.current_thread():
            td.join(timeout=1.5)
        with self._lock:
            was_muted = self._is_muted
            cb = self._on_mute_changed
            self._is_muted = False
            self._last_reason = ""
            self._on_mute_changed = None
        if was_muted and cb is not None:
            try:
                cb(False, "guard_stopped")
            except Exception:
                pass

    def poll_once(self) -> Tuple[bool, str]:
        """Evaluate one mute-state poll cycle and return `(is_muted, reason)`."""
        with self._lock:
            gen = self._session_gen
            hwnd = self._hwnd
            platform = self._platform
            pid = self._pid
            prev_muted = self._is_muted
            prev_reason = self._last_reason
            ever_confirmed = self._ever_confirmed_uia

        # 1. OS / hardware microphone mute always silences capture
        if is_windows_default_mic_muted():
            return self._apply_state(True, "system_mic_muted", expected_gen=gen)

        # 2. Meeting application UIA mute toggle state (Teams / Zoom / Meet / Webex)
        if hwnd > 0:
            app_muted = query_window_mic_mute_state(hwnd, platform_hint=platform, pid=pid)
            if app_muted is not None:
                with self._lock:
                    if gen != self._session_gen:
                        return False, "guard_stopped"
                    self._ever_confirmed_uia = True
                tag = (platform or "meeting").lower().replace(" ", "_")
                return self._apply_state(
                    bool(app_muted),
                    f"{tag}_muted" if app_muted else f"{tag}_unmuted",
                    expected_gen=gen,
                )

            # Preserve confirmed mute state if the call window is still open but controls are temporarily hidden
            # (minimized, Zoom auto-hide toolbar, or browser tab switched away from Google Meet/Teams Web).
            if user32.IsWindow(wintypes.HWND(hwnd)):
                if user32.IsIconic(wintypes.HWND(hwnd)):
                    return prev_muted, prev_reason or "minimized_state_held"
                if ever_confirmed and prev_muted:
                    return True, prev_reason or "controls_hidden_mute_held"

        # 3. Fail-open when no meeting app window is bound or no mute button is present (e.g. in-person room meeting)
        return self._apply_state(False, "unmuted_default", expected_gen=gen)

    def _apply_state(self, muted: bool, reason: str, expected_gen: Optional[int] = None) -> Tuple[bool, str]:
        cb = None
        changed = False
        with self._lock:
            if expected_gen is not None and expected_gen != self._session_gen:
                return False, "guard_stopped"
            if muted != self._is_muted:
                self._is_muted = muted
                self._last_reason = reason
                cb = self._on_mute_changed
                changed = True
            else:
                self._last_reason = reason
        if changed and cb is not None:
            try:
                cb(muted, reason)
            except Exception as exc:
                logger.debug("MeetingMuteGuard callback error: %s", exc)
        return muted, reason

    def _poll_loop(self) -> None:
        hdesk = None
        orig_desk = None
        try:
            orig_desk = user32.GetThreadDesktop(ctypes.windll.kernel32.GetCurrentThreadId())
            hdesk = user32.OpenInputDesktop(0, False, 0x01FF)
            if hdesk and not user32.SetThreadDesktop(hdesk):
                user32.CloseDesktop(hdesk)
                hdesk = None
        except Exception:
            hdesk = None

        try:
            while not self._stop_evt.is_set():
                try:
                    self.poll_once()
                except Exception as exc:
                    logger.debug("MeetingMuteGuard poll error: %s", exc)
                if self._stop_evt.wait(self._poll_interval):
                    break
        finally:
            if hdesk:
                try:
                    if orig_desk:
                        user32.SetThreadDesktop(orig_desk)
                    user32.CloseDesktop(hdesk)
                except Exception:
                    pass
