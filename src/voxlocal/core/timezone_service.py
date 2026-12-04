"""
VOX Global Time Zone Service (Zero-Dependency, Windows DST-Accurate).

Provides a single source of truth for:
- Global display timezone selection (synced across Settings, Calendar views, Home,
  Notetaker timestamps, Exports, and Meeting Intelligence relative date resolution).
- Multi-timezone Day/Week parallel gutter calculations (including half-hour / 45-min
  offset timezones like IST UTC+5:30, ACST UTC+9:30, NPT UTC+5:45).
- Deterministic DST rules on Windows even when `tzdata` is not installed.
"""

from __future__ import annotations

import calendar
from dataclasses import dataclass
from datetime import date, datetime, timedelta, timezone, tzinfo
import re
import threading
from typing import Any, Dict, List, Optional, Tuple
from zoneinfo import ZoneInfo

try:
    import time as _time_mod
except Exception:  # pragma: no cover
    _time_mod = None  # type: ignore[assignment]


@dataclass(frozen=True)
class TimezoneSpec:
    """Canonical metadata for a selectable global business timezone."""

    iana_id: str
    city_label: str          # Short, non-truncating column/chip name ("Pacific", "India", "Eastern")
    display_label: str       # Rich M3 dropdown label ("Pacific Time — Los Angeles, Seattle")
    std_abbr: str            # Standard abbreviation ("PST", "IST", "EST", "GMT")
    dst_abbr: str            # Daylight abbreviation ("PDT", "IST", "EDT", "BST")
    std_offset_min: int      # Standard UTC offset in minutes
    dst_offset_min: int      # Daylight UTC offset in minutes (same as std if no DST)
    dst_start: Optional[Tuple[int, int, int, int]] = None  # (month, nth_pos, weekday_mon0, hour)
    dst_end: Optional[Tuple[int, int, int, int]] = None
    windows_names: Tuple[str, ...] = ()
    region: str = "Global"


# Standard DST transition rules: (month, nth_weekday_pos, weekday[0=Mon..6=Sun], local_hour)
_US_DST_START = (3, 2, 6, 2)     # 2nd Sunday of March 02:00
_US_DST_END = (11, 1, 6, 2)      # 1st Sunday of November 02:00
_EU_DST_START = (3, -1, 6, 1)    # Last Sunday of March 01:00
_EU_DST_END = (10, -1, 6, 2)     # Last Sunday of October 02:00
_AU_DST_START = (10, 1, 6, 2)    # 1st Sunday of October 02:00 (Southern Hemisphere)
_AU_DST_END = (4, 1, 6, 3)       # 1st Sunday of April 03:00
_NZ_DST_START = (9, -1, 6, 2)    # Last Sunday of September 02:00
_NZ_DST_END = (4, 1, 6, 3)       # 1st Sunday of April 03:00


class RuleTimezone(tzinfo):
    """Pure-Python DST-aware tzinfo supporting Northern & Southern hemisphere rules."""

    def __init__(
        self,
        iana_id: str,
        std_offset_min: int,
        dst_offset_min: int,
        std_abbr: str,
        dst_abbr: str,
        dst_start: Optional[Tuple[int, int, int, int]] = None,
        dst_end: Optional[Tuple[int, int, int, int]] = None,
    ) -> None:
        self._iana_id = iana_id
        self._std = timedelta(minutes=std_offset_min)
        self._dst = timedelta(minutes=dst_offset_min)
        self._std_abbr = std_abbr
        self._dst_abbr = dst_abbr
        self._dst_start = dst_start
        self._dst_end = dst_end
        self._year_bounds: Dict[int, Tuple[datetime, datetime]] = {}

    @staticmethod
    def _nth_weekday_date(year: int, month: int, pos: int, weekday: int) -> date:
        days_in_m = calendar.monthrange(year, month)[1]
        matches = [
            date(year, month, d)
            for d in range(1, days_in_m + 1)
            if date(year, month, d).weekday() == weekday
        ]
        if not matches:
            return date(year, month, 1)
        if pos > 0:
            return matches[min(pos - 1, len(matches) - 1)]
        return matches[max(len(matches) + pos, 0)]

    def _get_year_bounds(self, year: int) -> Tuple[datetime, datetime]:
        cached = self._year_bounds.get(year)
        if cached is not None:
            return cached
        sm, spos, swd, sh = self._dst_start  # type: ignore[misc]
        em, epos, ewd, eh = self._dst_end  # type: ignore[misc]
        s_d = self._nth_weekday_date(year, sm, spos, swd)
        e_d = self._nth_weekday_date(year, em, epos, ewd)
        bounds = (
            datetime(s_d.year, s_d.month, s_d.day, sh, 0, 0),
            datetime(e_d.year, e_d.month, e_d.day, eh, 0, 0),
        )
        self._year_bounds[year] = bounds
        return bounds

    def _is_dst(self, dt: Optional[datetime]) -> bool:
        if dt is None or self._dst == self._std or not self._dst_start or not self._dst_end:
            return False
        s_dt, e_dt = self._get_year_bounds(dt.year)
        cur = datetime(dt.year, dt.month, dt.day, dt.hour, dt.minute, dt.second)
        if s_dt < e_dt:
            return s_dt <= cur < e_dt
        return cur >= s_dt or cur < e_dt

    def utcoffset(self, dt: Optional[datetime]) -> timedelta:
        return self._dst if self._is_dst(dt) else self._std

    def dst(self, dt: Optional[datetime]) -> timedelta:
        return (self._dst - self._std) if self._is_dst(dt) else timedelta(0)

    def tzname(self, dt: Optional[datetime]) -> str:
        return self._dst_abbr if self._is_dst(dt) else self._std_abbr

    def __repr__(self) -> str:
        return f"RuleTimezone({self._iana_id!r})"


CURATED_TIMEZONES: Tuple[TimezoneSpec, ...] = (
    # --- Americas ---
    TimezoneSpec("Pacific/Honolulu", "Hawaii", "Hawaii Time — Honolulu", "HST", "HST", -600, -600, None, None, ("Hawaiian Standard Time",), "Americas"),
    TimezoneSpec("America/Anchorage", "Alaska", "Alaska Time — Anchorage", "AKST", "AKDT", -540, -480, _US_DST_START, _US_DST_END, ("Alaskan Standard Time",), "Americas"),
    TimezoneSpec("America/Los_Angeles", "Pacific", "Pacific Time — Los Angeles, Seattle, SF", "PST", "PDT", -480, -420, _US_DST_START, _US_DST_END, ("Pacific Standard Time", "Pacific Daylight Time"), "Americas"),
    TimezoneSpec("America/Phoenix", "Arizona", "Arizona Time — Phoenix (no DST)", "MST", "MST", -420, -420, None, None, ("US Mountain Standard Time",), "Americas"),
    TimezoneSpec("America/Denver", "Mountain", "Mountain Time — Denver, Salt Lake City", "MST", "MDT", -420, -360, _US_DST_START, _US_DST_END, ("Mountain Standard Time", "Mountain Daylight Time"), "Americas"),
    TimezoneSpec("America/Chicago", "Central", "Central Time — Chicago, Dallas, Austin", "CST", "CDT", -360, -300, _US_DST_START, _US_DST_END, ("Central Standard Time", "Central Daylight Time"), "Americas"),
    TimezoneSpec("America/Mexico_City", "Mexico", "Mexico City Time", "CST", "CST", -360, -360, None, None, ("Central Standard Time (Mexico)",), "Americas"),
    TimezoneSpec("America/New_York", "Eastern", "Eastern Time — New York, Toronto, Boston", "EST", "EDT", -300, -240, _US_DST_START, _US_DST_END, ("Eastern Standard Time", "Eastern Daylight Time", "US Eastern Standard Time"), "Americas"),
    TimezoneSpec("America/Halifax", "Atlantic", "Atlantic Time — Halifax", "AST", "ADT", -240, -180, _US_DST_START, _US_DST_END, ("Atlantic Standard Time",), "Americas"),
    TimezoneSpec("America/Sao_Paulo", "São Paulo", "Brasília Time — São Paulo", "BRT", "BRT", -180, -180, None, None, ("E. South America Standard Time",), "Americas"),
    TimezoneSpec("America/Argentina/Buenos_Aires", "Buenos Aires", "Argentina Time — Buenos Aires", "ART", "ART", -180, -180, None, None, ("Argentina Standard Time",), "Americas"),
    # --- Europe & Africa ---
    TimezoneSpec("UTC", "UTC", "Coordinated Universal Time (UTC)", "UTC", "UTC", 0, 0, None, None, ("UTC", "Coordinated Universal Time", "Greenwich Standard Time"), "Global"),
    TimezoneSpec("Europe/London", "London", "UK Time — London, Dublin", "GMT", "BST", 0, 60, _EU_DST_START, _EU_DST_END, ("GMT Standard Time", "GMT Daylight Time"), "Europe"),
    TimezoneSpec("Europe/Paris", "Paris", "Central European — Paris, Amsterdam, Madrid", "CET", "CEST", 60, 120, _EU_DST_START, _EU_DST_END, ("Romance Standard Time",), "Europe"),
    TimezoneSpec("Europe/Berlin", "Berlin", "Central European — Berlin, Zurich, Rome", "CET", "CEST", 60, 120, _EU_DST_START, _EU_DST_END, ("W. Europe Standard Time", "Central Europe Standard Time", "Central European Standard Time"), "Europe"),
    TimezoneSpec("Europe/Athens", "Athens", "Eastern European — Athens, Helsinki, Bucharest", "EET", "EEST", 120, 180, _EU_DST_START, _EU_DST_END, ("GTB Standard Time", "FLE Standard Time", "E. Europe Standard Time"), "Europe"),
    TimezoneSpec("Africa/Johannesburg", "Johannesburg", "South Africa Time — Johannesburg", "SAST", "SAST", 120, 120, None, None, ("South Africa Standard Time",), "Africa"),
    TimezoneSpec("Europe/Istanbul", "Istanbul", "Turkey Time — Istanbul", "TRT", "TRT", 180, 180, None, None, ("Turkey Standard Time",), "Europe"),
    TimezoneSpec("Asia/Riyadh", "Riyadh", "Arabia Time — Riyadh, Doha", "AST", "AST", 180, 180, None, None, ("Arab Standard Time",), "Middle East"),
    # --- Middle East & Asia ---
    TimezoneSpec("Asia/Dubai", "Dubai", "Gulf Time — Dubai, Abu Dhabi", "GST", "GST", 240, 240, None, None, ("Arabian Standard Time",), "Middle East"),
    TimezoneSpec("Asia/Karachi", "Karachi", "Pakistan Time — Karachi, Lahore", "PKT", "PKT", 300, 300, None, None, ("Pakistan Standard Time",), "Asia"),
    TimezoneSpec("Asia/Kolkata", "India", "India Time — Bengaluru, Mumbai, New Delhi", "IST", "IST", 330, 330, None, None, ("India Standard Time", "Sri Lanka Standard Time"), "Asia"),
    TimezoneSpec("Asia/Kathmandu", "Nepal", "Nepal Time — Kathmandu", "NPT", "NPT", 345, 345, None, None, ("Nepal Standard Time",), "Asia"),
    TimezoneSpec("Asia/Dhaka", "Dhaka", "Bangladesh Time — Dhaka", "BST", "BST", 360, 360, None, None, ("Bangladesh Standard Time",), "Asia"),
    TimezoneSpec("Asia/Bangkok", "Bangkok", "Indochina Time — Bangkok, Jakarta, Ho Chi Minh", "ICT", "ICT", 420, 420, None, None, ("SE Asia Standard Time",), "Asia"),
    TimezoneSpec("Asia/Singapore", "Singapore", "Singapore Time — Singapore, Kuala Lumpur", "SGT", "SGT", 480, 480, None, None, ("Singapore Standard Time",), "Asia"),
    TimezoneSpec("Asia/Hong_Kong", "Hong Kong", "Hong Kong Time — Hong Kong", "HKT", "HKT", 480, 480, None, None, (), "Asia"),
    TimezoneSpec("Asia/Shanghai", "Shanghai", "China Time — Shanghai, Beijing, Taipei", "CST", "CST", 480, 480, None, None, ("China Standard Time", "Taipei Standard Time"), "Asia"),
    TimezoneSpec("Asia/Tokyo", "Tokyo", "Japan Time — Tokyo, Osaka", "JST", "JST", 540, 540, None, None, ("Tokyo Standard Time",), "Asia"),
    TimezoneSpec("Asia/Seoul", "Seoul", "Korea Time — Seoul", "KST", "KST", 540, 540, None, None, ("Korea Standard Time",), "Asia"),
    # --- Oceania ---
    TimezoneSpec("Australia/Perth", "Perth", "Australian Western — Perth", "AWST", "AWST", 480, 480, None, None, ("W. Australia Standard Time",), "Oceania"),
    TimezoneSpec("Australia/Adelaide", "Adelaide", "Australian Central — Adelaide", "ACST", "ACDT", 570, 630, _AU_DST_START, _AU_DST_END, ("Cen. Australia Standard Time",), "Oceania"),
    TimezoneSpec("Australia/Brisbane", "Brisbane", "Australian Eastern — Brisbane (no DST)", "AEST", "AEST", 600, 600, None, None, ("E. Australia Standard Time",), "Oceania"),
    TimezoneSpec("Australia/Sydney", "Sydney", "Australian Eastern — Sydney, Melbourne", "AEST", "AEDT", 600, 660, _AU_DST_START, _AU_DST_END, ("AUS Eastern Standard Time",), "Oceania"),
    TimezoneSpec("Pacific/Auckland", "Auckland", "New Zealand — Auckland, Wellington", "NZST", "NZDT", 720, 780, _NZ_DST_START, _NZ_DST_END, ("New Zealand Standard Time",), "Oceania"),
)

_SPEC_BY_IANA: Dict[str, TimezoneSpec] = {s.iana_id: s for s in CURATED_TIMEZONES}
_ALIAS_TO_IANA: Dict[str, str] = {}
for _s in CURATED_TIMEZONES:
    _ALIAS_TO_IANA[_s.iana_id.lower()] = _s.iana_id
    _ALIAS_TO_IANA[_s.city_label.lower()] = _s.iana_id
    for _wn in _s.windows_names:
        _ALIAS_TO_IANA[_wn.lower()] = _s.iana_id

# Common shorthand aliases
_ALIAS_TO_IANA.update({
    "asia/calcutta": "Asia/Kolkata",
    "ist": "Asia/Kolkata",
    "india": "Asia/Kolkata",
    "india time": "Asia/Kolkata",
    "pst": "America/Los_Angeles",
    "pdt": "America/Los_Angeles",
    "pacific": "America/Los_Angeles",
    "pacific time": "America/Los_Angeles",
    "mst": "America/Denver",
    "mdt": "America/Denver",
    "mountain": "America/Denver",
    "cst": "America/Chicago",
    "cdt": "America/Chicago",
    "central": "America/Chicago",
    "est": "America/New_York",
    "edt": "America/New_York",
    "eastern": "America/New_York",
    "eastern time": "America/New_York",
    "america/toronto": "America/New_York",
    "gmt": "Europe/London",
    "bst": "Europe/London",
    "uk": "Europe/London",
    "europe/dublin": "Europe/London",
    "cet": "Europe/Berlin",
    "cest": "Europe/Berlin",
    "europe/zurich": "Europe/Berlin",
    "europe/amsterdam": "Europe/Paris",
    "europe/madrid": "Europe/Paris",
    "europe/rome": "Europe/Berlin",
    "gst": "Asia/Dubai",
    "sgt": "Asia/Singapore",
    "jst": "Asia/Tokyo",
    "aest": "Australia/Sydney",
    "aedt": "Australia/Sydney",
    "nzst": "Pacific/Auckland",
    "utc": "UTC",
    "z": "UTC",
})

_TZ_CACHE_LOCK = threading.RLock()
_TZINFO_CACHE: Dict[str, tzinfo] = {}
_ACTIVE_DISPLAY_TZ_ID: str = "local"
_UTC_OFFSET_RE = re.compile(r"^(?:UTC|GMT)\s*([+-])\s*(\d{1,2})(?::?(\d{2}))?$", re.IGNORECASE)


def canonicalize_timezone_id(tz_id: Optional[str]) -> str:
    """Normalize any timezone identifier to `'local'` or a canonical IANA ID."""
    raw = str(tz_id or "").strip().strip('"')
    if not raw or raw.lower() in ("local", "system", "auto", "default"):
        return "local"
    low = raw.lower()
    if low in _ALIAS_TO_IANA:
        return _ALIAS_TO_IANA[low]
    # Handle "(UTC+05:30) Chennai, Kolkata, Mumbai, New Delhi" or similar Outlook labels
    if "kolkata" in low or "chennai" in low or "mumbai" in low or "new delhi" in low or "india" in low:
        return "Asia/Kolkata"
    if "pacific" in low and ("us" in low or "canada" in low or "-08" in low or "los angeles" in low):
        return "America/Los_Angeles"
    if "eastern" in low and ("us" in low or "canada" in low or "-05" in low or "new york" in low):
        return "America/New_York"
    if "central" in low and ("us" in low or "canada" in low or "-06" in low or "chicago" in low):
        return "America/Chicago"
    if "mountain" in low and ("us" in low or "canada" in low or "-07" in low or "denver" in low):
        return "America/Denver"
    # Check if valid IANA in ZoneInfo
    try:
        ZoneInfo(raw)
        return raw
    except Exception:
        pass
    # Keep raw UTC offset strings like UTC+05:30 if valid
    if _UTC_OFFSET_RE.match(raw):
        return raw.upper()
    return "local"


def get_system_local_tzinfo() -> tzinfo:
    """Return the host OS current local tzinfo safely."""
    try:
        tz = datetime.now().astimezone().tzinfo
        if tz is not None:
            return tz
    except Exception:
        pass
    return timezone.utc


def detect_system_iana_id() -> str:
    """Best-effort mapping of the Windows/OS system timezone to a curated IANA ID."""
    try:
        now_loc = datetime.now().astimezone()
        tz_name = str(now_loc.tzname() or "").strip()
        if tz_name:
            cand = canonicalize_timezone_id(tz_name)
            if cand != "local":
                return cand
        # Match by current UTC offset against curated zones
        off = now_loc.utcoffset()
        if off is not None:
            off_min = int(round(off.total_seconds() / 60.0))
            for spec in CURATED_TIMEZONES:
                tz = resolve_tzinfo(spec.iana_id)
                spec_off = tz.utcoffset(now_loc.replace(tzinfo=None))
                if spec_off is not None and int(round(spec_off.total_seconds() / 60.0)) == off_min:
                    return spec.iana_id
    except Exception:
        pass
    return "UTC"


def resolve_tzinfo(tz_id: Optional[str]) -> tzinfo:
    """Resolve `'local'`, IANA ID, Windows TZ name, or UTC±HH:MM to a reliable tzinfo."""
    canon = canonicalize_timezone_id(tz_id)
    if canon == "local":
        return get_system_local_tzinfo()

    with _TZ_CACHE_LOCK:
        cached = _TZINFO_CACHE.get(canon)
        if cached is not None:
            return cached

    resolved: Optional[tzinfo] = None
    # 1. Try standard ZoneInfo if tzdata is installed
    try:
        resolved = ZoneInfo(canon)
    except Exception:
        resolved = None

    # 2. Pure-Python DST-accurate fallback for Windows environments without tzdata
    if resolved is None:
        spec = _SPEC_BY_IANA.get(canon)
        if spec is not None:
            resolved = RuleTimezone(
                iana_id=spec.iana_id,
                std_offset_min=spec.std_offset_min,
                dst_offset_min=spec.dst_offset_min,
                std_abbr=spec.std_abbr,
                dst_abbr=spec.dst_abbr,
                dst_start=spec.dst_start,
                dst_end=spec.dst_end,
            )
        else:
            m = _UTC_OFFSET_RE.match(canon)
            if m:
                sign = 1 if m.group(1) == "+" else -1
                hh = int(m.group(2))
                mm = int(m.group(3) or "0")
                resolved = timezone(timedelta(hours=hh, minutes=mm) * sign)

    if resolved is None:
        resolved = get_system_local_tzinfo()

    with _TZ_CACHE_LOCK:
        _TZINFO_CACHE[canon] = resolved
    return resolved


def set_display_timezone(tz_id: Optional[str]) -> str:
    """Set the active process-wide VOX display timezone (`'local'` or canonical IANA ID)."""
    global _ACTIVE_DISPLAY_TZ_ID
    canon = canonicalize_timezone_id(tz_id)
    with _TZ_CACHE_LOCK:
        _ACTIVE_DISPLAY_TZ_ID = canon
    return canon


def get_display_timezone_id() -> str:
    """Return the active display timezone ID (`'local'` or canonical IANA ID)."""
    with _TZ_CACHE_LOCK:
        return _ACTIVE_DISPLAY_TZ_ID


def get_effective_iana_id(tz_id: Optional[str] = None) -> str:
    """Resolve `'local'` (or active display TZ) to its concrete IANA ID for comparisons."""
    target = get_display_timezone_id() if tz_id is None else canonicalize_timezone_id(tz_id)
    if target == "local":
        return detect_system_iana_id()
    return target


def get_display_tzinfo() -> tzinfo:
    """Return the tzinfo for the currently active VOX display timezone."""
    return resolve_tzinfo(get_display_timezone_id())


def now_in_display_tz() -> datetime:
    """Return current timezone-aware datetime projected into the active display timezone."""
    return datetime.now(timezone.utc).astimezone(get_display_tzinfo())


def today_in_display_tz() -> date:
    """Return today's calendar date in the active display timezone."""
    return now_in_display_tz().date()


def convert_to_tz(dt: datetime, tz_id: Optional[str]) -> datetime:
    """Project `dt` into `tz_id` (assuming system local tz if `dt` is naive)."""
    target_tz = resolve_tzinfo(tz_id)
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=get_system_local_tzinfo())
    return dt.astimezone(target_tz)


def convert_to_display_tz(dt: datetime) -> datetime:
    """Project `dt` into the currently active VOX display timezone."""
    return convert_to_tz(dt, get_display_timezone_id())


def get_tz_offset_minutes(tz_id: Optional[str] = None, ref_dt: Optional[datetime] = None) -> int:
    """Return UTC offset in whole minutes for `tz_id` at `ref_dt` (default now)."""
    target = get_display_timezone_id() if tz_id is None else tz_id
    base = ref_dt if ref_dt is not None else datetime.now(timezone.utc)
    projected = convert_to_tz(base, target)
    off = projected.utcoffset()
    if off is None:
        return 0
    return int(round(off.total_seconds() / 60.0))


def format_utc_offset(offset_minutes: int) -> str:
    """Format an offset in minutes as `UTC+05:30` or `UTC-08:00`."""
    sign = "+" if offset_minutes >= 0 else "-"
    total = abs(int(offset_minutes))
    hh, mm = divmod(total, 60)
    return f"UTC{sign}{hh:02d}:{mm:02d}"


def get_tz_offset_str(tz_id: Optional[str] = None, ref_dt: Optional[datetime] = None) -> str:
    return format_utc_offset(get_tz_offset_minutes(tz_id, ref_dt=ref_dt))


def get_tz_short_label(tz_id: Optional[str] = None, ref_dt: Optional[datetime] = None) -> str:
    """Return a crisp, never-truncating 3–4 char timezone code (`PST`, `PDT`, `IST`, `EST`, `UTC`)."""
    eff_iana = get_effective_iana_id(tz_id)
    spec = _SPEC_BY_IANA.get(eff_iana)
    base = ref_dt if ref_dt is not None else datetime.now(timezone.utc)
    projected = convert_to_tz(base, eff_iana)
    if spec is not None:
        dst_delta = projected.dst()
        is_dst = bool(dst_delta is not None and dst_delta.total_seconds() > 0)
        return spec.dst_abbr if is_dst else spec.std_abbr
    raw_name = str(projected.tzname() or "").strip()
    if raw_name and len(raw_name) <= 5 and " " not in raw_name:
        return raw_name.upper()
    off_m = get_tz_offset_minutes(eff_iana, ref_dt=base)
    sign = "+" if off_m >= 0 else "-"
    hh, mm = divmod(abs(off_m), 60)
    return f"{sign}{hh}:{mm:02d}" if mm else f"UTC{sign}{hh}"


def get_tz_city_label(tz_id: Optional[str] = None) -> str:
    """Return a clean short label suitable for tight column headers (`Pacific`, `India`, `Eastern`)."""
    target = get_display_timezone_id() if tz_id is None else canonicalize_timezone_id(tz_id)
    eff_iana = get_effective_iana_id(target)
    spec = _SPEC_BY_IANA.get(eff_iana)
    if spec is not None:
        return spec.city_label
    if "/" in eff_iana:
        return eff_iana.rsplit("/", 1)[-1].replace("_", " ")
    return eff_iana


def get_tz_display_name(tz_id: Optional[str] = None, ref_dt: Optional[datetime] = None) -> str:
    """Return a full human-readable timezone label with live UTC offset and code."""
    target = get_display_timezone_id() if tz_id is None else canonicalize_timezone_id(tz_id)
    eff_iana = get_effective_iana_id(target)
    abbr = get_tz_short_label(eff_iana, ref_dt=ref_dt)
    off_str = get_tz_offset_str(eff_iana, ref_dt=ref_dt)
    spec = _SPEC_BY_IANA.get(eff_iana)
    if target == "local":
        city = spec.city_label if spec is not None else eff_iana
        return f"System Local ({abbr} · {off_str} — {city})"
    if spec is not None:
        return f"({off_str}) {spec.display_label} ({abbr})"
    return f"({off_str}) {eff_iana} ({abbr})"


def list_selectable_timezones(ref_dt: Optional[datetime] = None) -> List[Dict[str, str]]:
    """Return ordered list of selectable timezones (System Local first, then sorted by UTC offset)."""
    base = ref_dt if ref_dt is not None else datetime.now(timezone.utc)
    items: List[Dict[str, str]] = [
        {
            "id": "local",
            "effective_iana": detect_system_iana_id(),
            "short": get_tz_short_label("local", ref_dt=base),
            "city": get_tz_city_label("local"),
            "offset": get_tz_offset_str("local", ref_dt=base),
            "label": get_tz_display_name("local", ref_dt=base),
            "region": "System",
        }
    ]
    sorted_specs = sorted(
        CURATED_TIMEZONES,
        key=lambda s: (get_tz_offset_minutes(s.iana_id, ref_dt=base), s.display_label),
    )
    for spec in sorted_specs:
        items.append({
            "id": spec.iana_id,
            "effective_iana": spec.iana_id,
            "short": get_tz_short_label(spec.iana_id, ref_dt=base),
            "city": spec.city_label,
            "offset": get_tz_offset_str(spec.iana_id, ref_dt=base),
            "label": get_tz_display_name(spec.iana_id, ref_dt=base),
            "region": spec.region,
        })
    return items


def normalize_secondary_timezones(
    tz_ids: Optional[List[str]],
    primary_tz_id: Optional[str] = None,
    max_secondary: int = 3,
) -> List[str]:
    """Sanitize, deduplicate (excluding primary), and cap secondary timezone IDs."""
    prim_eff = get_effective_iana_id(primary_tz_id)
    out: List[str] = []
    seen = {prim_eff}
    for raw in (tz_ids or []):
        canon = canonicalize_timezone_id(raw)
        if canon == "local":
            canon = detect_system_iana_id()
        eff = get_effective_iana_id(canon)
        if eff in seen:
            continue
        seen.add(eff)
        out.append(canon)
        if len(out) >= max(0, int(max_secondary)):
            break
    return out


def parse_meeting_timestamp(raw_dt: Any, source_tz_hint: Optional[str] = None) -> Optional[datetime]:
    """Parse stored SQLite/ISO meeting timestamps into timezone-aware datetimes."""
    if isinstance(raw_dt, datetime):
        if raw_dt.tzinfo is not None:
            return raw_dt
        src_tz = resolve_tzinfo(source_tz_hint) if source_tz_hint else get_system_local_tzinfo()
        return raw_dt.replace(tzinfo=src_tz)
    raw = str(raw_dt or "").strip()
    if not raw:
        return None
    try:
        cand = datetime.fromisoformat(raw.replace("Z", "+00:00"))
        if cand.tzinfo is not None:
            return cand
        src_tz = resolve_tzinfo(source_tz_hint) if source_tz_hint else get_system_local_tzinfo()
        return cand.replace(tzinfo=src_tz)
    except Exception:
        pass
    for fmt in ("%Y-%m-%d %H:%M:%S", "%Y-%m-%d %H:%M", "%Y-%m-%dT%H:%M:%S", "%Y-%m-%d"):
        try:
            naive = datetime.strptime(raw[:19].strip(), fmt)
            src_tz = resolve_tzinfo(source_tz_hint) if source_tz_hint else get_system_local_tzinfo()
            return naive.replace(tzinfo=src_tz)
        except Exception:
            continue
    return None


def format_timestamp_in_display_tz(
    raw_dt: Any,
    source_tz_hint: Optional[str] = None,
    *,
    fmt: str = "%b %d, %Y · %I:%M %p",
    include_tz_badge: bool = True,
) -> str:
    """Format a meeting/activity timestamp projected into VOX's active display timezone."""
    parsed = parse_meeting_timestamp(raw_dt, source_tz_hint=source_tz_hint)
    if parsed is None:
        raw = str(raw_dt or "").strip()
        return raw[:16].replace("T", " ") if raw else ""
    projected = convert_to_display_tz(parsed)
    base = projected.strftime(fmt).replace(" 0", " ")
    if include_tz_badge:
        abbr = get_tz_short_label(get_display_timezone_id(), ref_dt=projected)
        return f"{base} ({abbr})" if abbr else base
    return base
