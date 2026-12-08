"""
VoxLocal ICS Calendar Feed Provider.
Zero-admin-approval Outlook / Microsoft 365 / Google Calendar support via:
- Published Outlook Web / New Outlook / Google Calendar .ics subscription URLs (webcal://, https://)
- Local .ics calendar files
- Complete Windows CLDR timezone + VTIMEZONE offset mapping + DST-safe wall-clock recurrence expansion
- RFC 5545 recurrence expansion (`DAILY`, `WEEKLY` with `WKST`, `MONTHLY` with `BYDAY`/`BYSETPOS`, `YEARLY`)
- `EXDATE`, `RECURRENCE-ID` overrides, `STATUS:CANCELLED` removal, and true `is_all_day` (`VALUE=DATE`) support
- Teams / Zoom / Google Meet / Webex link extraction & clean agenda formatting
- Honest sync health & DPAPI / SQLite vault encrypted persistence (multi-account safe)
"""

from __future__ import annotations

import calendar
import json
import re
import urllib.error
import urllib.request
from datetime import date, datetime, time as dt_time, timedelta, timezone, tzinfo
from pathlib import Path
from typing import Any, Dict, List, Optional, Set, Tuple
from zoneinfo import ZoneInfo

from voxlocal.calendar.auth_service import (
    classify_account_kind,
    dpapi_decrypt,
    dpapi_encrypt,
    make_account_id,
    sanitize_oauth_error_for_user,
)
from voxlocal.calendar.base import (
    AccountConnectionState,
    BaseCalendarProvider,
    CalendarMeeting,
    CalendarProviderType,
)
from voxlocal.calendar.graph_provider import extract_meeting_links
from voxlocal.core.logger import get_logger

logger = get_logger("calendar.ics")

# Comprehensive Windows CLDR -> IANA timezone table (covers Outlook / Exchange / M365 globally)
WINDOWS_TZ_TO_IANA: Dict[str, str] = {
    "Dateline Standard Time": "Etc/GMT+12",
    "UTC-11": "Etc/GMT+11",
    "Aleutian Standard Time": "America/Adak",
    "Hawaiian Standard Time": "Pacific/Honolulu",
    "Marquesas Standard Time": "Pacific/Marquesas",
    "Alaskan Standard Time": "America/Anchorage",
    "UTC-09": "Etc/GMT+9",
    "Pacific Standard Time (Mexico)": "America/Tijuana",
    "UTC-08": "Etc/GMT+8",
    "Pacific Standard Time": "America/Los_Angeles",
    "US Mountain Standard Time": "America/Phoenix",
    "Mountain Standard Time (Mexico)": "America/Mazatlan",
    "Mountain Standard Time": "America/Denver",
    "Yukon Standard Time": "America/Whitehorse",
    "Central America Standard Time": "America/Guatemala",
    "Central Standard Time": "America/Chicago",
    "Easter Island Standard Time": "Pacific/Easter",
    "Central Standard Time (Mexico)": "America/Mexico_City",
    "Canada Central Standard Time": "America/Regina",
    "SA Pacific Standard Time": "America/Bogota",
    "Eastern Standard Time (Mexico)": "America/Cancun",
    "Eastern Standard Time": "America/New_York",
    "Haiti Standard Time": "America/Port-au-Prince",
    "Cuba Standard Time": "America/Havana",
    "US Eastern Standard Time": "America/Indiana/Indianapolis",
    "Turks And Caicos Standard Time": "America/Grand_Turk",
    "Paraguay Standard Time": "America/Asuncion",
    "Atlantic Standard Time": "America/Halifax",
    "Venezuela Standard Time": "America/Caracas",
    "Central Brazilian Standard Time": "America/Cuiaba",
    "SA Western Standard Time": "America/La_Paz",
    "Pacific SA Standard Time": "America/Santiago",
    "Newfoundland Standard Time": "America/St_Johns",
    "Tocantins Standard Time": "America/Araguaina",
    "E. South America Standard Time": "America/Sao_Paulo",
    "SA Eastern Standard Time": "America/Cayenne",
    "Argentina Standard Time": "America/Argentina/Buenos_Aires",
    "Greenland Standard Time": "America/Nuuk",
    "Montevideo Standard Time": "America/Montevideo",
    "Magallanes Standard Time": "America/Punta_Arenas",
    "Saint Pierre Standard Time": "America/Miquelon",
    "Bahia Standard Time": "America/Bahia",
    "UTC-02": "Etc/GMT+2",
    "Azores Standard Time": "Atlantic/Azores",
    "Cape Verde Standard Time": "Atlantic/Cape_Verde",
    "UTC": "UTC",
    "Coordinated Universal Time": "UTC",
    "GMT Standard Time": "Europe/London",
    "Greenwich Standard Time": "Atlantic/Reykjavik",
    "Sao Tome Standard Time": "Africa/Sao_Tome",
    "Morocco Standard Time": "Africa/Casablanca",
    "W. Europe Standard Time": "Europe/Berlin",
    "Central Europe Standard Time": "Europe/Budapest",
    "Romance Standard Time": "Europe/Paris",
    "Central European Standard Time": "Europe/Warsaw",
    "W. Central Africa Standard Time": "Africa/Lagos",
    "Jordan Standard Time": "Asia/Amman",
    "GTB Standard Time": "Europe/Bucharest",
    "Middle East Standard Time": "Asia/Beirut",
    "Egypt Standard Time": "Africa/Cairo",
    "E. Europe Standard Time": "Europe/Chisinau",
    "Syria Standard Time": "Asia/Damascus",
    "West Bank Standard Time": "Asia/Hebron",
    "South Africa Standard Time": "Africa/Johannesburg",
    "FLE Standard Time": "Europe/Kiev",
    "Israel Standard Time": "Asia/Jerusalem",
    "South Sudan Standard Time": "Africa/Juba",
    "Kaliningrad Standard Time": "Europe/Kaliningrad",
    "Sudan Standard Time": "Africa/Khartoum",
    "Libya Standard Time": "Africa/Tripoli",
    "Namibia Standard Time": "Africa/Windhoek",
    "Arabic Standard Time": "Asia/Baghdad",
    "Turkey Standard Time": "Europe/Istanbul",
    "Arab Standard Time": "Asia/Riyadh",
    "Belarus Standard Time": "Europe/Minsk",
    "Russian Standard Time": "Europe/Moscow",
    "E. Africa Standard Time": "Africa/Nairobi",
    "Volgograd Standard Time": "Europe/Volgograd",
    "Iran Standard Time": "Asia/Tehran",
    "Arabian Standard Time": "Asia/Dubai",
    "Astrakhan Standard Time": "Europe/Astrakhan",
    "Azerbaijan Standard Time": "Asia/Baku",
    "Russia Time Zone 3": "Europe/Samara",
    "Mauritius Standard Time": "Indian/Mauritius",
    "Saratov Standard Time": "Europe/Saratov",
    "Georgian Standard Time": "Asia/Tbilisi",
    "Caucasus Standard Time": "Asia/Yerevan",
    "Afghanistan Standard Time": "Asia/Kabul",
    "West Asia Standard Time": "Asia/Tashkent",
    "Ekaterinburg Standard Time": "Asia/Yekaterinburg",
    "Pakistan Standard Time": "Asia/Karachi",
    "Qyzylorda Standard Time": "Asia/Qyzylorda",
    "India Standard Time": "Asia/Kolkata",
    "Sri Lanka Standard Time": "Asia/Colombo",
    "Nepal Standard Time": "Asia/Kathmandu",
    "Central Asia Standard Time": "Asia/Almaty",
    "Bangladesh Standard Time": "Asia/Dhaka",
    "Omsk Standard Time": "Asia/Omsk",
    "Myanmar Standard Time": "Asia/Yangon",
    "SE Asia Standard Time": "Asia/Bangkok",
    "Altai Standard Time": "Asia/Barnaul",
    "W. Mongolia Standard Time": "Asia/Hovd",
    "North Asia Standard Time": "Asia/Krasnoyarsk",
    "N. Central Asia Standard Time": "Asia/Novosibirsk",
    "Tomsk Standard Time": "Asia/Tomsk",
    "China Standard Time": "Asia/Shanghai",
    "North Asia East Standard Time": "Asia/Irkutsk",
    "Singapore Standard Time": "Asia/Singapore",
    "W. Australia Standard Time": "Australia/Perth",
    "Taipei Standard Time": "Asia/Taipei",
    "Ulaanbaatar Standard Time": "Asia/Ulaanbaatar",
    "Aus Central W. Standard Time": "Australia/Eucla",
    "Transbaikal Standard Time": "Asia/Chita",
    "Tokyo Standard Time": "Asia/Tokyo",
    "North Korea Standard Time": "Asia/Pyongyang",
    "Korea Standard Time": "Asia/Seoul",
    "Yakutsk Standard Time": "Asia/Yakutsk",
    "Cen. Australia Standard Time": "Australia/Adelaide",
    "AUS Central Standard Time": "Australia/Darwin",
    "E. Australia Standard Time": "Australia/Brisbane",
    "AUS Eastern Standard Time": "Australia/Sydney",
    "West Pacific Standard Time": "Pacific/Port_Moresby",
    "Tasmania Standard Time": "Australia/Hobart",
    "Vladivostok Standard Time": "Asia/Vladivostok",
    "Lord Howe Standard Time": "Australia/Lord_Howe",
    "Bougainville Standard Time": "Pacific/Bougainville",
    "Russia Time Zone 10": "Asia/Srednekolymsk",
    "Magadan Standard Time": "Asia/Magadan",
    "Norfolk Standard Time": "Pacific/Norfolk",
    "Sakhalin Standard Time": "Asia/Sakhalin",
    "Central Pacific Standard Time": "Pacific/Guadalcanal",
    "Russia Time Zone 11": "Asia/Kamchatka",
    "New Zealand Standard Time": "Pacific/Auckland",
    "UTC+12": "Etc/GMT-12",
    "Fiji Standard Time": "Pacific/Fiji",
    "Chatham Islands Standard Time": "Pacific/Chatham",
    "UTC+13": "Etc/GMT-13",
    "Tonga Standard Time": "Pacific/Tongatapu",
    "Samoa Standard Time": "Pacific/Apia",
    "Line Islands Standard Time": "Pacific/Kiritimati",
}

_WEEKDAY_MAP = {
    "MO": 0,
    "TU": 1,
    "WE": 2,
    "TH": 3,
    "FR": 4,
    "SA": 5,
    "SU": 6,
}

_BYDAY_TOKEN_RE = re.compile(r"^([+-]?\d+)?(MO|TU|WE|TH|FR|SA|SU)$")
_TZOFFSET_RE = re.compile(r"^([+-])(\d{2})(\d{2})$")

# Boilerplate markers commonly injected by Microsoft Teams / Outlook / Zoom into ICS descriptions
_BOILERPLATE_DIVIDER_RE = re.compile(r"_{12,}|-{16,}|={16,}")
_BOILERPLATE_LINE_PREFIXES = (
    "microsoft teams",
    "join the meeting now",
    "join on your computer",
    "need help?",
    "dial in by phone",
    "find a local number",
    "phone conference id",
    "for organizers:",
    "meeting options",
    "reset dial-in pin",
    "learn more",
    "privacy and security",
    "meeting id:",
    "passcode:",
    "join zoom meeting",
    "one tap mobile",
    "dial by your location",
)


def _unescape_ics_text(val: str) -> str:
    return (
        val.replace("\\n", "\n")
        .replace("\\N", "\n")
        .replace("\\,", ",")
        .replace("\\;", ";")
        .replace("\\\\", "\\")
        .strip()
    )


def clean_ics_description(raw_desc: str, max_len: int = 2000) -> str:
    """
    Strip noisy Microsoft Teams / Zoom / Outlook invitation footer boilerplate while preserving
    real human agenda text and concise notes. Call AFTER extracting join URLs!
    """
    if not raw_desc:
        return ""
    text = raw_desc.replace("\r\n", "\n").replace("\r", "\n")
    # Cut everything after Outlook's standard long underscore Teams footer divider
    parts = _BOILERPLATE_DIVIDER_RE.split(text, maxsplit=1)
    head = parts[0].strip()
    kept_lines: List[str] = []
    for raw_ln in head.splitlines():
        ln = raw_ln.strip()
        if not ln:
            if kept_lines and kept_lines[-1] != "":
                kept_lines.append("")
            continue
        low = ln.lower()
        if any(low.startswith(pref) for pref in _BOILERPLATE_LINE_PREFIXES):
            continue
        if low.startswith("<https://teams.microsoft.com") or low.startswith("https://teams.microsoft.com/l/meetup-join"):
            continue
        if low.startswith("<https://aka.ms/jointeamsmeeting"):
            continue
        kept_lines.append(ln)
    cleaned = "\n".join(kept_lines).strip()
    if len(cleaned) > max_len:
        cleaned = cleaned[:max_len].rstrip() + "..."
    return cleaned


class _IcsRuleTimezone(tzinfo):
    """
    Zero-dependency pure-Python DST-aware tzinfo parsed from ICS VTIMEZONE blocks
    or built-in Windows timezone rules (works identically on Windows even without `tzdata`).
    """

    def __init__(
        self,
        name: str,
        std_offset: timedelta,
        dst_offset: Optional[timedelta] = None,
        dst_start_rule: Optional[Tuple[int, int, int, int]] = None,  # (month, nth_weekday_pos, weekday, hour)
        dst_end_rule: Optional[Tuple[int, int, int, int]] = None,
    ) -> None:
        self._name = name
        self._std = std_offset
        self._dst = dst_offset if dst_offset is not None else std_offset
        self._dst_start = dst_start_rule
        self._dst_end = dst_end_rule

    @staticmethod
    def _nth_weekday_date(year: int, month: int, pos: int, weekday: int) -> date:
        days_in_m = calendar.monthrange(year, month)[1]
        matches = [date(year, month, d) for d in range(1, days_in_m + 1) if date(year, month, d).weekday() == weekday]
        if not matches:
            return date(year, month, 1)
        if pos > 0:
            return matches[min(pos - 1, len(matches) - 1)]
        return matches[max(len(matches) + pos, 0)]

    def _is_dst(self, dt: Optional[datetime]) -> bool:
        if dt is None or self._dst == self._std or not self._dst_start or not self._dst_end:
            return False
        sm, spos, swd, sh = self._dst_start
        em, epos, ewd, eh = self._dst_end
        s_d = self._nth_weekday_date(dt.year, sm, spos, swd)
        e_d = self._nth_weekday_date(dt.year, em, epos, ewd)
        s_dt = datetime(s_d.year, s_d.month, s_d.day, sh, 0, 0)
        e_dt = datetime(e_d.year, e_d.month, e_d.day, eh, 0, 0)
        cur = datetime(dt.year, dt.month, dt.day, dt.hour, dt.minute, dt.second)
        if s_dt < e_dt:
            return s_dt <= cur < e_dt
        # Southern hemisphere DST wraps across New Year
        return cur >= s_dt or cur < e_dt

    def utcoffset(self, dt: Optional[datetime]) -> timedelta:
        return self._dst if self._is_dst(dt) else self._std

    def dst(self, dt: Optional[datetime]) -> timedelta:
        return (self._dst - self._std) if self._is_dst(dt) else timedelta(0)

    def tzname(self, dt: Optional[datetime]) -> str:
        return self._name


# Built-in zero-dependency Windows & IANA timezone rules for Windows systems lacking `tzdata`
# Format: (std_minutes, dst_minutes, dst_start(month, pos, wd, hr), dst_end(month, pos, wd, hr))
_US_DST_START = (3, 2, 6, 2)    # 2nd Sunday of March 2:00 AM
_US_DST_END = (11, 1, 6, 2)     # 1st Sunday of November 2:00 AM
_EU_DST_START = (3, -1, 6, 1)   # Last Sunday of March 1:00 AM
_EU_DST_END = (10, -1, 6, 2)    # Last Sunday of October 2:00 AM
_AU_DST_START = (10, 1, 6, 2)   # 1st Sunday of October 2:00 AM
_AU_DST_END = (4, 1, 6, 3)      # 1st Sunday of April 3:00 AM

_BUILTIN_TZ_RULES: Dict[str, Tuple[int, int, Optional[Tuple[int, int, int, int]], Optional[Tuple[int, int, int, int]]]] = {
    "UTC": (0, 0, None, None),
    "Coordinated Universal Time": (0, 0, None, None),
    "Pacific Standard Time": (-480, -420, _US_DST_START, _US_DST_END),
    "America/Los_Angeles": (-480, -420, _US_DST_START, _US_DST_END),
    "Mountain Standard Time": (-420, -360, _US_DST_START, _US_DST_END),
    "America/Denver": (-420, -360, _US_DST_START, _US_DST_END),
    "US Mountain Standard Time": (-420, -420, None, None),
    "Central Standard Time": (-360, -300, _US_DST_START, _US_DST_END),
    "America/Chicago": (-360, -300, _US_DST_START, _US_DST_END),
    "Eastern Standard Time": (-300, -240, _US_DST_START, _US_DST_END),
    "US Eastern Standard Time": (-300, -240, _US_DST_START, _US_DST_END),
    "America/New_York": (-300, -240, _US_DST_START, _US_DST_END),
    "Atlantic Standard Time": (-240, -180, _US_DST_START, _US_DST_END),
    "Alaskan Standard Time": (-540, -480, _US_DST_START, _US_DST_END),
    "Hawaiian Standard Time": (-600, -600, None, None),
    "GMT Standard Time": (0, 60, _EU_DST_START, _EU_DST_END),
    "Europe/London": (0, 60, _EU_DST_START, _EU_DST_END),
    "W. Europe Standard Time": (60, 120, _EU_DST_START, _EU_DST_END),
    "Central Europe Standard Time": (60, 120, _EU_DST_START, _EU_DST_END),
    "Central European Standard Time": (60, 120, _EU_DST_START, _EU_DST_END),
    "Romance Standard Time": (60, 120, _EU_DST_START, _EU_DST_END),
    "Europe/Berlin": (60, 120, _EU_DST_START, _EU_DST_END),
    "Europe/Paris": (60, 120, _EU_DST_START, _EU_DST_END),
    "FLE Standard Time": (120, 180, _EU_DST_START, _EU_DST_END),
    "GTB Standard Time": (120, 180, _EU_DST_START, _EU_DST_END),
    "Turkey Standard Time": (180, 180, None, None),
    "Europe/Istanbul": (180, 180, None, None),
    "Russian Standard Time": (180, 180, None, None),
    "Arab Standard Time": (180, 180, None, None),
    "Arabian Standard Time": (240, 240, None, None),
    "Asia/Dubai": (240, 240, None, None),
    "Pakistan Standard Time": (300, 300, None, None),
    "India Standard Time": (330, 330, None, None),
    "Asia/Kolkata": (330, 330, None, None),
    "Sri Lanka Standard Time": (330, 330, None, None),
    "Nepal Standard Time": (345, 345, None, None),
    "Bangladesh Standard Time": (360, 360, None, None),
    "SE Asia Standard Time": (420, 420, None, None),
    "China Standard Time": (480, 480, None, None),
    "Asia/Shanghai": (480, 480, None, None),
    "Singapore Standard Time": (480, 480, None, None),
    "Asia/Singapore": (480, 480, None, None),
    "Taipei Standard Time": (480, 480, None, None),
    "W. Australia Standard Time": (480, 480, None, None),
    "Tokyo Standard Time": (540, 540, None, None),
    "Asia/Tokyo": (540, 540, None, None),
    "Korea Standard Time": (540, 540, None, None),
    "North Korea Standard Time": (540, 540, None, None),
    "AUS Eastern Standard Time": (600, 660, _AU_DST_START, _AU_DST_END),
    "Australia/Sydney": (600, 660, _AU_DST_START, _AU_DST_END),
    "E. Australia Standard Time": (600, 600, None, None),
    "New Zealand Standard Time": (720, 780, (9, -1, 6, 2), (4, 1, 6, 3)),
    "South Africa Standard Time": (120, 120, None, None),
    "E. South America Standard Time": (-180, -180, None, None),
}


def _parse_vtz_rule(rrule_val: str, dtstart_val: str) -> Optional[Tuple[int, int, int, int]]:
    parts = {kv.split("=")[0].upper(): kv.split("=")[1].upper() for kv in rrule_val.split(";") if "=" in kv}
    if not parts.get("BYMONTH") or not parts.get("BYDAY"):
        return None
    try:
        month = int(parts["BYMONTH"].split(",")[0])
    except ValueError:
        return None
    m = _BYDAY_TOKEN_RE.match(parts["BYDAY"].split(",")[0].strip())
    if not m or not m.group(1):
        return None
    pos = int(m.group(1))
    wd = _WEEKDAY_MAP[m.group(2)]
    hr = 2
    if "T" in dtstart_val:
        tpart = dtstart_val.split("T", 1)[1]
        if len(tpart) >= 2 and tpart[:2].isdigit():
            hr = int(tpart[:2])
    return (month, pos, wd, hr)


def _parse_vtimezone_offsets(lines: List[str]) -> Dict[str, tzinfo]:
    """Parse BEGIN:VTIMEZONE blocks (both STANDARD and DAYLIGHT DST rules!) into tzinfo objects."""
    parsed: Dict[str, Dict[str, Any]] = {}
    in_tz = False
    sub = ""  # "STANDARD" | "DAYLIGHT"
    cur_tzid = ""
    cur_sub: Dict[str, str] = {}
    for line in lines:
        s = line.strip()
        u = s.upper()
        if u == "BEGIN:VTIMEZONE":
            in_tz = True
            sub = ""
            cur_tzid = ""
            continue
        if u == "END:VTIMEZONE":
            in_tz = False
            sub = ""
            cur_tzid = ""
            continue
        if not in_tz:
            continue
        if u in ("BEGIN:STANDARD", "BEGIN:DAYLIGHT"):
            sub = u.split(":", 1)[1]
            cur_sub = {}
            continue
        if u in ("END:STANDARD", "END:DAYLIGHT"):
            if cur_tzid and sub:
                parsed.setdefault(cur_tzid, {})[sub] = dict(cur_sub)
            sub = ""
            cur_sub = {}
            continue
        if ":" not in s:
            continue
        prop, val = s.split(":", 1)
        pn = prop.split(";", 1)[0].upper()
        if pn == "TZID" and not sub:
            cur_tzid = val.strip().strip('"')
        elif sub and pn in ("TZOFFSETTO", "RRULE", "DTSTART"):
            cur_sub[pn] = val.strip()

    out: Dict[str, tzinfo] = {}
    for tzid, info in parsed.items():
        std_blk = info.get("STANDARD") or {}
        dst_blk = info.get("DAYLIGHT") or {}
        m_std = _TZOFFSET_RE.match(std_blk.get("TZOFFSETTO", ""))
        m_dst = _TZOFFSET_RE.match(dst_blk.get("TZOFFSETTO", ""))
        if not m_std and not m_dst:
            continue
        if m_std:
            s_sign = 1 if m_std.group(1) == "+" else -1
            std_td = timedelta(hours=int(m_std.group(2)), minutes=int(m_std.group(3))) * s_sign
        else:
            d_sign = 1 if m_dst.group(1) == "+" else -1  # type: ignore[union-attr]
            std_td = timedelta(hours=int(m_dst.group(2)), minutes=int(m_dst.group(3))) * d_sign  # type: ignore[union-attr]
        if m_dst:
            d_sign = 1 if m_dst.group(1) == "+" else -1
            dst_td = timedelta(hours=int(m_dst.group(2)), minutes=int(m_dst.group(3))) * d_sign
        else:
            dst_td = std_td
        dst_start = _parse_vtz_rule(dst_blk.get("RRULE", ""), dst_blk.get("DTSTART", "")) if dst_blk else None
        dst_end = _parse_vtz_rule(std_blk.get("RRULE", ""), std_blk.get("DTSTART", "")) if std_blk else None
        out[tzid] = _IcsRuleTimezone(tzid, std_td, dst_td, dst_start, dst_end)
    return out


def _resolve_tz(tzid: Optional[str], vtz_offsets: Optional[Dict[str, tzinfo]] = None) -> Any:
    if not tzid:
        return timezone.utc
    clean = tzid.strip().strip('"')
    # 1. Try system/IANA ZoneInfo first
    iana = WINDOWS_TZ_TO_IANA.get(clean, clean)
    try:
        return ZoneInfo(iana)
    except Exception:
        pass
    # 2. Try parsed VTIMEZONE block from the ICS feed (exact DST rules from Outlook!)
    if vtz_offsets and clean in vtz_offsets:
        return vtz_offsets[clean]
    # 3. Try built-in zero-dependency Windows/IANA DST rule table (reliable on Windows without tzdata!)
    rule = _BUILTIN_TZ_RULES.get(clean) or _BUILTIN_TZ_RULES.get(iana)
    if rule is None:
        low = clean.lower()
        for k, v in _BUILTIN_TZ_RULES.items():
            if k.lower() == low:
                rule = v
                break
    if rule is not None:
        std_m, dst_m, s_rule, e_rule = rule
        return _IcsRuleTimezone(clean, timedelta(minutes=std_m), timedelta(minutes=dst_m), s_rule, e_rule)
    return datetime.now().astimezone().tzinfo or timezone.utc


def _parse_ics_datetime_with_orig(
    raw_value: str,
    tzid: Optional[str] = None,
    value_param: Optional[str] = None,
    vtz_offsets: Optional[Dict[str, timezone]] = None,
) -> Tuple[Optional[datetime], Optional[datetime], bool]:
    """
    Parse an ICS date/datetime value.
    Returns (dt_utc, dt_in_orig_tz, is_date_only).
    Keeping dt_in_orig_tz lets RRULE expansion stay DST-accurate on wall-clock hours!
    """
    val = (raw_value or "").strip()
    if not val:
        return None, None, False
    local_tz = datetime.now().astimezone().tzinfo or timezone.utc
    is_date_only = (str(value_param or "").upper() == "DATE") or ("T" not in val and len(val) == 8 and val.isdigit())

    if is_date_only:
        try:
            d = datetime.strptime(val[:8], "%Y%m%d").date()
            dt_orig = datetime.combine(d, dt_time.min, tzinfo=local_tz)
            return dt_orig.astimezone(timezone.utc), dt_orig, True
        except ValueError:
            return None, None, False

    if val.endswith("Z"):
        for fmt in ("%Y%m%dT%H%M%SZ", "%Y%m%dT%H%MZ"):
            try:
                dt = datetime.strptime(val, fmt).replace(tzinfo=timezone.utc)
                return dt, dt, False
            except ValueError:
                continue
        return None, None, False

    if "T" in val:
        for fmt in ("%Y%m%dT%H%M%S", "%Y%m%dT%H%M"):
            try:
                naive = datetime.strptime(val, fmt)
                tz = _resolve_tz(tzid, vtz_offsets) if tzid else local_tz
                dt_orig = naive.replace(tzinfo=tz)
                return dt_orig.astimezone(timezone.utc), dt_orig, False
            except ValueError:
                continue
        return None, None, False

    return None, None, False


def _parse_ics_datetime(
    raw_value: str,
    tzid: Optional[str] = None,
    vtz_offsets: Optional[Dict[str, timezone]] = None,
) -> Optional[datetime]:
    dt_utc, _dt_orig, _is_date = _parse_ics_datetime_with_orig(raw_value, tzid=tzid, vtz_offsets=vtz_offsets)
    return dt_utc


def _parse_duration_iso(raw_dur: str) -> Optional[timedelta]:
    m = re.match(r"^P(?:(\d+)W)?(?:(\d+)D)?(?:T(?:(\d+)H)?(?:(\d+)M)?(?:(\d+)S)?)?$", raw_dur.strip())
    if not m:
        return None
    weeks, days, hours, mins, secs = (int(x or 0) for x in m.groups())
    return timedelta(weeks=weeks, days=days, hours=hours, minutes=mins, seconds=secs)


def _wall_key(dt: datetime, is_all_day: bool = False) -> Tuple[int, ...]:
    if is_all_day:
        return (dt.year, dt.month, dt.day)
    return (dt.year, dt.month, dt.day, dt.hour, dt.minute)


def parse_ics_events(
    ics_content: str,
    window_start: datetime,
    window_end: datetime,
    account_id: str = "",
    provider_account: str = "",
) -> Tuple[str, List[CalendarMeeting]]:
    """
    Parse RFC 5545 VCALENDAR text into CalendarMeeting instances overlapping
    [window_start - 15m, window_end], supporting:
    - DST-safe wall-clock RRULE expansion (DAILY, WEEKLY+WKST, MONTHLY+BYDAY/BYSETPOS, YEARLY)
    - `RECURRENCE-ID` modified occurrences & cancelled overrides
    - `EXDATE` exclusions (UTC, TZID, and date-only)
    - `STATUS:CANCELLED` filtering
    - True `is_all_day` (`VALUE=DATE` & `X-MICROSOFT-CDO-ALLDAYEVENT:TRUE`)
    Returns (calendar_name, meetings).
    """
    unfolded = re.sub(r"\r?\n[ \t]", "", ics_content)
    lines = unfolded.splitlines()
    vtz_offsets = _parse_vtimezone_offsets(lines)

    cal_name = "ICS Calendar"
    in_event = False
    in_subcomp = 0  # skip VALARM subcomponents inside VEVENT so TRIGGER/SUMMARY/DESCRIPTION don't overwrite event fields!
    cur: Dict[str, Any] = {}
    attendees: List[str] = []
    raw_events: List[Dict[str, Any]] = []
    override_ts_by_uid: Dict[str, Set[int]] = {}
    override_wall_by_uid: Dict[str, Set[Tuple[int, ...]]] = {}
    search_start = window_start - timedelta(minutes=15)

    for line in lines:
        stripped = line.strip()
        if not stripped:
            continue
        upper = stripped.upper()
        if upper == "BEGIN:VEVENT":
            in_event = True
            in_subcomp = 0
            cur = {}
            attendees = []
            continue
        if upper == "END:VEVENT":
            in_event = False
            in_subcomp = 0
            if cur.get("dtstart") is not None:
                cur["attendees"] = list(attendees)
                uid = str(cur.get("uid") or "")
                rec_id_dt: Optional[datetime] = cur.get("recurrence_id")
                rec_id_orig: Optional[datetime] = cur.get("recurrence_id_orig")
                is_ad = bool(cur.get("is_all_day"))
                if uid and rec_id_dt is not None:
                    override_ts_by_uid.setdefault(uid, set()).add(int(rec_id_dt.timestamp()))
                    if rec_id_orig is not None:
                        override_wall_by_uid.setdefault(uid, set()).add(_wall_key(rec_id_orig, is_ad))
                raw_events.append(cur)
            cur = {}
            attendees = []
            continue
        if in_event and upper.startswith("BEGIN:"):
            in_subcomp += 1
            continue
        if in_event and upper.startswith("END:"):
            in_subcomp = max(0, in_subcomp - 1)
            continue
        if in_event and in_subcomp > 0:
            continue

        if ":" not in stripped:
            continue
        # RFC 5545 quote-aware ':' split so TZID="(UTC+05:30) Chennai, Kolkata" parses cleanly
        colon_idx = -1
        in_quotes = False
        for ci, ch in enumerate(stripped):
            if ch == '"':
                in_quotes = not in_quotes
            elif ch == ":" and not in_quotes:
                colon_idx = ci
                break
        if colon_idx < 0:
            continue
        prop_part, raw_val = stripped[:colon_idx], stripped[colon_idx + 1:]
        # Quote-aware ';' parameter split
        prop_segs: List[str] = []
        seg_start = 0
        in_q = False
        for si, ch in enumerate(prop_part):
            if ch == '"':
                in_q = not in_q
            elif ch == ";" and not in_q:
                prop_segs.append(prop_part[seg_start:si])
                seg_start = si + 1
        prop_segs.append(prop_part[seg_start:])
        prop_name = prop_segs[0].upper()
        params: Dict[str, str] = {}
        for p in prop_segs[1:]:
            if "=" in p:
                pk, pv = p.split("=", 1)
                params[pk.upper()] = pv.strip().strip('"')

        if not in_event:
            if prop_name in ("X-WR-CALNAME", "NAME"):
                cal_name = _unescape_ics_text(raw_val) or cal_name
            continue

        if prop_name == "UID":
            cur["uid"] = raw_val.strip()
        elif prop_name == "SUMMARY":
            cur["summary"] = _unescape_ics_text(raw_val)
        elif prop_name == "LOCATION":
            cur["location"] = _unescape_ics_text(raw_val)
        elif prop_name == "DESCRIPTION":
            cur["description"] = _unescape_ics_text(raw_val)
        elif prop_name == "STATUS":
            cur["status"] = raw_val.strip()
        elif prop_name == "CLASS":
            cur["class"] = raw_val.strip()
        elif prop_name == "X-MICROSOFT-CDO-ALLDAYEVENT":
            if raw_val.strip().upper() == "TRUE":
                cur["is_all_day"] = True
        elif prop_name == "X-MICROSOFT-CDO-BUSYSTATUS":
            bs = raw_val.strip().upper()
            bs_map = {
                "FREE": "free",
                "TENTATIVE": "tentative",
                "BUSY": "busy",
                "OOF": "oof",
                "WORKINGELSEWHERE": "working_elsewhere",
            }
            if bs in bs_map:
                cur["show_as"] = bs_map[bs]
        elif prop_name == "TRANSP":
            if raw_val.strip().upper() == "TRANSPARENT" and not cur.get("show_as"):
                cur["show_as"] = "free"
        elif prop_name in ("X-MICROSOFT-SKYPETEAMSMEETINGURL", "X-GOOGLE-CONFERENCE", "URL"):
            if not cur.get("join_url"):
                cur["join_url"] = raw_val.strip()
        elif prop_name == "DTSTART":
            dt_utc, dt_orig, is_date = _parse_ics_datetime_with_orig(
                raw_val,
                tzid=params.get("TZID"),
                value_param=params.get("VALUE"),
                vtz_offsets=vtz_offsets,
            )
            cur["dtstart"] = dt_utc
            cur["dtstart_orig"] = dt_orig
            cur["tzid"] = params.get("TZID") or ("Local" if is_date else "UTC")
            if is_date:
                cur["is_all_day"] = True
        elif prop_name == "DTEND":
            dt_utc, dt_orig, is_date = _parse_ics_datetime_with_orig(
                raw_val,
                tzid=params.get("TZID"),
                value_param=params.get("VALUE"),
                vtz_offsets=vtz_offsets,
            )
            cur["dtend"] = dt_utc
            cur["dtend_orig"] = dt_orig
            if is_date:
                cur["is_all_day"] = True
        elif prop_name == "RECURRENCE-ID":
            rec_utc, rec_orig, rec_is_date = _parse_ics_datetime_with_orig(
                raw_val,
                tzid=params.get("TZID"),
                value_param=params.get("VALUE"),
                vtz_offsets=vtz_offsets,
            )
            cur["recurrence_id"] = rec_utc
            cur["recurrence_id_orig"] = rec_orig
            if rec_is_date:
                cur["is_all_day"] = True
        elif prop_name == "DURATION":
            cur["duration"] = _parse_duration_iso(raw_val)
        elif prop_name == "RRULE":
            cur["rrule"] = raw_val.strip()
        elif prop_name == "EXDATE":
            ex_ts = cur.setdefault("exdates", set())
            ex_wall = cur.setdefault("exdate_walls", set())
            for part in raw_val.split(","):
                p_utc, p_orig, p_is_date = _parse_ics_datetime_with_orig(
                    part,
                    tzid=params.get("TZID"),
                    value_param=params.get("VALUE"),
                    vtz_offsets=vtz_offsets,
                )
                if p_utc is not None:
                    ex_ts.add(int(p_utc.timestamp()))
                if p_orig is not None:
                    ex_wall.add(_wall_key(p_orig, p_is_date))
        elif prop_name == "ORGANIZER":
            raw_addr = raw_val.replace("mailto:", "").replace("MAILTO:", "").strip()
            cn = _unescape_ics_text(params.get("CN") or "").strip()
            if cn and raw_addr and "@" in raw_addr and cn.lower() != raw_addr.lower():
                cur["organizer"] = f"{cn} ({raw_addr})"
            else:
                cur["organizer"] = cn or _unescape_ics_text(raw_addr)
        elif prop_name == "ATTENDEE":
            raw_addr = raw_val.replace("mailto:", "").replace("MAILTO:", "").strip()
            cn = _unescape_ics_text(params.get("CN") or "").strip()
            partstat = (params.get("PARTSTAT") or "").strip().upper()
            cutype = (params.get("CUTYPE") or "").strip().upper()
            is_res = cutype in ("ROOM", "RESOURCE")
            disp = f"{cn} ({raw_addr})" if (cn and raw_addr and "@" in raw_addr and cn.lower() != raw_addr.lower()) else (cn or _unescape_ics_text(raw_addr))
            if disp:
                cur.setdefault("attendees_detailed", []).append({
                    "name": cn,
                    "email": raw_addr if "@" in raw_addr else "",
                    "display": disp,
                    "response": partstat.lower(),
                    "role": (params.get("ROLE") or "").strip().lower(),
                    "is_resource": is_res,
                    "is_self": False,
                })
                if not is_res and partstat != "DECLINED" and disp not in attendees:
                    attendees.append(disp)
            if partstat:
                cur.setdefault("attendee_partstats", []).append((raw_addr.lower(), partstat))

    meetings: List[CalendarMeeting] = []
    for ev in raw_events:
        dtstart: datetime = ev["dtstart"]
        dtstart_orig: datetime = ev.get("dtstart_orig") or dtstart
        dtend: Optional[datetime] = ev.get("dtend")
        is_all_day = bool(ev.get("is_all_day"))
        if dtend is None:
            dur = ev.get("duration") or (timedelta(days=1) if is_all_day else timedelta(minutes=30))
            dtend = dtstart + dur
        if is_all_day:
            ev_dur = max(timedelta(days=1), dtend - dtstart)
        else:
            ev_dur = max(timedelta(minutes=5), dtend - dtstart)

        uid = str(ev.get("uid") or f"ics-{abs(hash((ev.get('summary', ''), dtstart.isoformat())))}")
        raw_summary = str(ev.get("summary") or "").strip()
        is_cancelled = (
            str(ev.get("status") or "").upper() == "CANCELLED"
            or raw_summary.lower().startswith(("canceled:", "cancelled:"))
        )
        rec_id: Optional[datetime] = ev.get("recurrence_id")
        is_override = rec_id is not None

        # Skip cancelled master events and cancelled overrides cleanly
        if is_cancelled:
            continue

        if is_override:
            occ_starts = [dtstart]
        else:
            exdates = set(ev.get("exdates") or set())
            exdates.update(override_ts_by_uid.get(uid, set()))
            exdate_walls = set(ev.get("exdate_walls") or set())
            exdate_walls.update(override_wall_by_uid.get(uid, set()))
            occ_starts = _expand_rrule_occurrences(
                dtstart=dtstart,
                rrule=ev.get("rrule", ""),
                search_start=search_start,
                search_end=window_end,
                exdates=exdates,
                dtstart_orig=dtstart_orig,
                exdate_walls=exdate_walls,
                is_all_day=is_all_day,
                vtz_offsets=vtz_offsets,
            )

        raw_desc = str(ev.get("description") or "")
        join_url = ev.get("join_url")
        platform = "generic"
        if join_url:
            _, platform = extract_meeting_links(str(join_url))
        else:
            found_url, found_plat = extract_meeting_links(f"{ev.get('location', '')}\n{raw_desc}")
            if found_url:
                join_url = found_url
                platform = found_plat

        loc = ev.get("location", "") or ("Online Meeting" if join_url else "")
        is_online = bool(join_url) or any(
            kw in loc.lower() for kw in ("teams", "zoom", "meet.google", "webex")
        )
        rrule_str = str(ev.get("rrule") or "")
        cleaned_desc = clean_ics_description(raw_desc, max_len=2000)
        eff_organizer = str(ev.get("organizer") or "").strip()
        if not eff_organizer and raw_desc:
            try:
                from voxlocal.engine.speaker_intelligence import extract_organizer_from_calendar_description
                eff_organizer = extract_organizer_from_calendar_description(raw_desc)
            except Exception:
                eff_organizer = ""

        # Detect declined status via explicit Outlook "Declined:" summary prefix or owner PARTSTAT=DECLINED
        resp_status = ""
        if raw_summary.lower().startswith("declined:"):
            resp_status = "declined"
        else:
            pstats = list(ev.get("attendee_partstats") or [])
            acct_low = (provider_account or "").strip().lower()
            if pstats:
                if acct_low and "@" in acct_low:
                    for addr, ps in pstats:
                        if addr == acct_low:
                            resp_status = ps.lower()
                            break
                elif len(pstats) == 1 and pstats[0][1] == "DECLINED":
                    resp_status = "declined"
        show_as = str(ev.get("show_as") or "")

        for idx, occ_s in enumerate(occ_starts):
            occ_e = occ_s + ev_dur
            if occ_e < search_start or occ_s > window_end:
                continue
            if is_override and rec_id is not None:
                occ_id = f"{uid}_mod_{int(rec_id.timestamp())}"
            else:
                occ_id = uid if (idx == 0 and not rrule_str) else f"{uid}_{int(occ_s.timestamp())}"
            meetings.append(
                CalendarMeeting(
                    id=occ_id,
                    title=ev.get("summary") or "Untitled Meeting",
                    start_time=occ_s,
                    end_time=occ_e,
                    location=loc,
                    join_url=join_url,
                    attendees=list(ev.get("attendees") or []),
                    organizer=eff_organizer,
                    is_online=is_online,
                    is_cancelled=False,
                    is_all_day=is_all_day,
                    sensitivity=str(ev.get("class") or "normal").lower(),
                    platform=platform,
                    is_recurring=bool(rrule_str or is_override),
                    provider_type=CalendarProviderType.ICS.value,
                    provider_account=provider_account or cal_name,
                    description=cleaned_desc,
                    account_id=account_id,
                    calendar_name=cal_name,
                    ical_uid=uid,
                    series_master_id=uid if (rrule_str or is_override) else "",
                    is_modified_occurrence=is_override,
                    timezone_name=str(ev.get("tzid") or "UTC"),
                    response_status=resp_status,
                    show_as=show_as,
                    attendees_detailed=list(ev.get("attendees_detailed") or []),
                )
            )

    meetings.sort(key=lambda m: m.start_time)
    return cal_name, meetings


def _make_wall_dt(cand_date: date, dtstart_orig: datetime, is_all_day: bool) -> Tuple[datetime, datetime]:
    """
    Construct (utc_dt, orig_tz_dt) for `cand_date` preserving `dtstart_orig`'s local wall-clock time
    across Daylight Saving Time transitions.
    """
    orig_tz = dtstart_orig.tzinfo or timezone.utc
    if is_all_day:
        dt_orig = datetime(cand_date.year, cand_date.month, cand_date.day, 0, 0, 0, tzinfo=orig_tz)
    else:
        dt_orig = datetime(
            cand_date.year,
            cand_date.month,
            cand_date.day,
            dtstart_orig.hour,
            dtstart_orig.minute,
            dtstart_orig.second,
            tzinfo=orig_tz,
        )
    return dt_orig.astimezone(timezone.utc), dt_orig


def _month_byday_dates(year: int, month: int, byday_raw: str, bysetpos_raw: str = "") -> List[date]:
    """Resolve RFC 5545 MONTHLY/YEARLY BYDAY (e.g. '2TU', '-1FR', 'MO,TU,WE,TH,FR' + BYSETPOS=-1)."""
    days_in_month = calendar.monthrange(year, month)[1]
    all_month_dates = [date(year, month, d) for d in range(1, days_in_month + 1)]
    matched: Set[date] = set()
    for tok in byday_raw.split(","):
        m = _BYDAY_TOKEN_RE.match(tok.strip())
        if not m:
            continue
        ord_str, wd_str = m.group(1), m.group(2)
        wd = _WEEKDAY_MAP[wd_str]
        matching_wd = [d for d in all_month_dates if d.weekday() == wd]
        if not matching_wd:
            continue
        if ord_str:
            pos = int(ord_str)
            if pos > 0 and pos <= len(matching_wd):
                matched.add(matching_wd[pos - 1])
            elif pos < 0 and abs(pos) <= len(matching_wd):
                matched.add(matching_wd[pos])
        else:
            matched.update(matching_wd)

    ordered = sorted(matched)
    if bysetpos_raw and ordered:
        picked: List[date] = []
        for p_str in bysetpos_raw.split(","):
            try:
                pos = int(p_str.strip())
            except ValueError:
                continue
            if pos > 0 and pos <= len(ordered):
                picked.append(ordered[pos - 1])
            elif pos < 0 and abs(pos) <= len(ordered):
                picked.append(ordered[pos])
        return sorted(set(picked))
    return ordered


def _expand_rrule_occurrences(
    dtstart: datetime,
    rrule: str,
    search_start: datetime,
    search_end: datetime,
    exdates: set[int],
    dtstart_orig: Optional[datetime] = None,
    exdate_walls: Optional[Set[Tuple[int, ...]]] = None,
    is_all_day: bool = False,
    vtz_offsets: Optional[Dict[str, timezone]] = None,
) -> List[datetime]:
    orig = dtstart_orig or dtstart
    walls = exdate_walls or set()

    def _is_excluded(cand_utc: datetime, cand_orig: datetime) -> bool:
        if int(cand_utc.timestamp()) in exdates:
            return True
        if _wall_key(cand_orig, is_all_day) in walls:
            return True
        if is_all_day and (cand_orig.year, cand_orig.month, cand_orig.day) in walls:
            return True
        return False

    if not rrule:
        return [] if _is_excluded(dtstart, orig) else [dtstart]

    parts: Dict[str, str] = {}
    for kv in rrule.split(";"):
        if "=" in kv:
            k, v = kv.split("=", 1)
            parts[k.upper().strip()] = v.upper().strip()

    freq = parts.get("FREQ", "")
    try:
        interval = max(1, int(parts.get("INTERVAL", "1") or "1"))
    except ValueError:
        interval = 1
    raw_until = parts.get("UNTIL", "").strip()
    until_dt = _parse_ics_datetime(raw_until, vtz_offsets=vtz_offsets) if raw_until else None
    if until_dt is not None and len(raw_until) == 8 and raw_until.isdigit():
        # RFC 5545 DATE-only UNTIL is inclusive through the end of that calendar day (+24h - 1us preserves timezone shift)
        until_dt = until_dt + timedelta(days=1) - timedelta(microseconds=1)
    max_count = int(parts["COUNT"]) if "COUNT" in parts and parts["COUNT"].isdigit() else None

    if dtstart > search_end:
        return []

    hard_end = search_end if until_dt is None else min(search_end, until_dt)
    if hard_end < search_start:
        return []

    # Generous lookback margin for search_start so multi-day/in-progress occurrences aren't clipped
    emit_start = search_start - timedelta(days=1) if is_all_day else search_start
    results: List[datetime] = []

    if freq == "DAILY":
        start_d = orig.date()
        idx = 0
        # Fast-forward past historical years when COUNT is not set so long-lived dailies never hit iteration cap
        if max_count is None:
            search_start_orig_d = emit_start.astimezone(orig.tzinfo or timezone.utc).date()
            if start_d < search_start_orig_d - timedelta(days=2):
                steps_skip = max(0, ((search_start_orig_d - start_d).days - 2) // interval)
                cur_d = start_d + timedelta(days=steps_skip * interval)
            else:
                cur_d = start_d
        else:
            cur_d = start_d

        for _ in range(5000):
            cand_utc, cand_orig = _make_wall_dt(cur_d, orig, is_all_day)
            if cand_utc > hard_end:
                break
            if max_count is not None and idx >= max_count:
                break
            if cand_utc >= emit_start and not _is_excluded(cand_utc, cand_orig):
                results.append(cand_utc)
            cur_d += timedelta(days=interval)
            idx += 1
        return results

    if freq == "WEEKLY":
        byday_raw = parts.get("BYDAY", "")
        target_days = sorted({
            _WEEKDAY_MAP[d.strip()[-2:]]
            for d in byday_raw.split(",")
            if len(d.strip()) >= 2 and d.strip()[-2:] in _WEEKDAY_MAP
        })
        if not target_days:
            target_days = [orig.weekday()]

        wkst = _WEEKDAY_MAP.get(parts.get("WKST", "MO"), 0)
        # Order target weekdays within a week starting on `wkst`
        ordered_offsets = sorted((wd - wkst) % 7 for wd in target_days)
        week0_start = orig.date() - timedelta(days=(orig.weekday() - wkst) % 7)

        if max_count is None:
            search_start_orig_d = emit_start.astimezone(orig.tzinfo or timezone.utc).date()
            if week0_start < search_start_orig_d - timedelta(days=14):
                weeks_skip = max(0, ((search_start_orig_d - week0_start).days // 7 - 2) // interval)
                cur_week_start = week0_start + timedelta(weeks=weeks_skip * interval)
            else:
                cur_week_start = week0_start
        else:
            cur_week_start = week0_start

        idx = 0
        for _ in range(1500):
            for off in ordered_offsets:
                cand_d = cur_week_start + timedelta(days=off)
                cand_utc, cand_orig = _make_wall_dt(cand_d, orig, is_all_day)
                if cand_utc < dtstart:
                    continue
                if cand_utc > hard_end:
                    return results
                if max_count is not None and idx >= max_count:
                    return results
                idx += 1
                if cand_utc >= emit_start and not _is_excluded(cand_utc, cand_orig):
                    results.append(cand_utc)
            cur_week_start += timedelta(weeks=interval)
            if datetime(cur_week_start.year, cur_week_start.month, cur_week_start.day, tzinfo=timezone.utc) > hard_end + timedelta(days=7):
                break
        return results

    if freq == "MONTHLY":
        byday_raw = parts.get("BYDAY", "")
        bymonthday_raw = parts.get("BYMONTHDAY", "")
        bysetpos_raw = parts.get("BYSETPOS", "")

        year = orig.year
        month = orig.month
        if max_count is None:
            search_start_orig = emit_start.astimezone(orig.tzinfo or timezone.utc)
            months_diff = (search_start_orig.year - year) * 12 + (search_start_orig.month - month)
            if months_diff > 2:
                steps_skip = max(0, (months_diff - 2) // interval)
                total_m = year * 12 + (month - 1) + steps_skip * interval
                year, m0 = divmod(total_m, 12)
                month = m0 + 1

        idx = 0
        for _ in range(480):
            days_in_m = calendar.monthrange(year, month)[1]
            cand_dates: List[date] = []
            if byday_raw:
                cand_dates = _month_byday_dates(year, month, byday_raw, bysetpos_raw)
            elif bymonthday_raw:
                md_set: Set[date] = set()
                for part in bymonthday_raw.split(","):
                    try:
                        d_num = int(part.strip())
                    except ValueError:
                        continue
                    if d_num > 0 and d_num <= days_in_m:
                        md_set.add(date(year, month, d_num))
                    elif d_num < 0 and (days_in_m + 1 + d_num) >= 1:
                        md_set.add(date(year, month, days_in_m + 1 + d_num))
                cand_dates = sorted(md_set)
            else:
                if orig.day <= days_in_m:
                    cand_dates = [date(year, month, orig.day)]

            for cand_d in cand_dates:
                cand_utc, cand_orig = _make_wall_dt(cand_d, orig, is_all_day)
                if cand_utc < dtstart:
                    continue
                if cand_utc > hard_end:
                    return results
                if max_count is not None and idx >= max_count:
                    return results
                idx += 1
                if cand_utc >= emit_start and not _is_excluded(cand_utc, cand_orig):
                    results.append(cand_utc)

            total_months = year * 12 + (month - 1) + interval
            year, m0 = divmod(total_months, 12)
            month = m0 + 1
            if datetime(year, month, 1, tzinfo=timezone.utc) > hard_end + timedelta(days=31):
                break
        return results

    if freq == "YEARLY":
        bymonth_raw = parts.get("BYMONTH", "")
        byday_raw = parts.get("BYDAY", "")
        bymonthday_raw = parts.get("BYMONTHDAY", "")
        bysetpos_raw = parts.get("BYSETPOS", "")
        months = sorted({
            int(m.strip())
            for m in bymonth_raw.split(",")
            if m.strip().isdigit() and 1 <= int(m.strip()) <= 12
        }) or [orig.month]

        year = orig.year
        if max_count is None:
            search_start_orig = emit_start.astimezone(orig.tzinfo or timezone.utc)
            if search_start_orig.year - year > 1:
                steps_skip = max(0, (search_start_orig.year - year - 1) // interval)
                year += steps_skip * interval

        idx = 0
        for _ in range(100):
            for m in months:
                days_in_m = calendar.monthrange(year, m)[1]
                if byday_raw:
                    cand_dates = _month_byday_dates(year, m, byday_raw, bysetpos_raw)
                elif bymonthday_raw:
                    cand_dates = sorted({
                        date(year, m, int(p.strip()))
                        for p in bymonthday_raw.split(",")
                        if p.strip().isdigit() and 1 <= int(p.strip()) <= days_in_m
                    })
                else:
                    cand_dates = [date(year, m, orig.day)] if orig.day <= days_in_m else []

                for cand_d in cand_dates:
                    cand_utc, cand_orig = _make_wall_dt(cand_d, orig, is_all_day)
                    if cand_utc < dtstart:
                        continue
                    if cand_utc > hard_end:
                        return results
                    if max_count is not None and idx >= max_count:
                        return results
                    idx += 1
                    if cand_utc >= emit_start and not _is_excluded(cand_utc, cand_orig):
                        results.append(cand_utc)
            year += interval
            if year > hard_end.year + 1:
                break
        return results

    return [] if _is_excluded(dtstart, orig) else [dtstart]


class IcsCalendarProvider(BaseCalendarProvider):
    """Outlook / Microsoft 365 / Google / Standard iCalendar (.ics URL or file) provider."""

    def __init__(
        self,
        feed_url: str = "",
        auth_file_path: Optional[Path] = None,
        account_id: str = "",
        user_id: str = "default",
        auth_broker: Any = None,
    ) -> None:
        self.user_id = (user_id or "default").strip() or "default"
        self._auth_broker = auth_broker
        self._explicit_auth_file_path = auth_file_path is not None
        self.auth_file_path = auth_file_path or (Path("data") / "calendar_ics.dat")
        self._feed_url: str = self._normalize_url(feed_url)
        self._calendar_name: str = ""
        self._last_ics_text: str = ""
        self._authenticated: bool = False
        self._account_id: str = (account_id or "").strip() or (
            make_account_id(CalendarProviderType.ICS.value, fallback_label=self._feed_url) if self._feed_url else ""
        )
        self._account_kind: str = classify_account_kind("ics", "")
        self._status: Dict[str, Any] = {
            "provider_type": CalendarProviderType.ICS.value,
            "account_id": self._account_id,
            "is_healthy": True,
            "last_poll_time": None,
            "last_sync_at": None,
            "error_state": None,
            "error_detail": None,
            "friendly_error": None,
            "connection_state": AccountConnectionState.DISCONNECTED.value,
            "account_upn": None,
            "display_name": "",
            "account_kind": self._account_kind,
            "source_mode": "ics",
        }
        if not self._feed_url:
            self._load_cached_config()

    @staticmethod
    def _normalize_url(raw: str) -> str:
        val = (raw or "").strip()
        if val.lower().startswith("webcal://"):
            return "https://" + val[len("webcal://") :]
        return val

    def _load_cached_config(self) -> None:
        if self._auth_broker is not None and self._account_id:
            vault_data = self._auth_broker.load_credentials(self.user_id, self._account_id)
            if isinstance(vault_data, dict) and vault_data.get("feed_url"):
                self._feed_url = self._normalize_url(vault_data.get("feed_url", ""))
                self._calendar_name = str(vault_data.get("calendar_name", "") or "")
                self._authenticated = True
                self._status["connection_state"] = AccountConnectionState.CONNECTED.value
                self._status["account_upn"] = self._display_source_label()
                self._status["display_name"] = self._display_source_label()
                return
        if not self.auth_file_path.exists():
            return
        try:
            raw = dpapi_decrypt(self.auth_file_path.read_bytes())
            data = json.loads(raw.decode("utf-8"))
            self._feed_url = self._normalize_url(data.get("feed_url", ""))
            self._calendar_name = str(data.get("calendar_name", "") or "")
            if self._feed_url:
                self._account_id = self._account_id or make_account_id(CalendarProviderType.ICS.value, fallback_label=self._feed_url)
                self._authenticated = True
                self._status["account_id"] = self._account_id
                self._status["connection_state"] = AccountConnectionState.CONNECTED.value
                self._status["account_upn"] = self._display_source_label()
                self._status["display_name"] = self._display_source_label()
        except Exception as exc:
            logger.debug("Could not load cached ICS calendar config: %s", exc)

    def _save_config(self) -> None:
        if not self._account_id and self._feed_url:
            self._account_id = make_account_id(CalendarProviderType.ICS.value, fallback_label=self._feed_url)
        self._status["account_id"] = self._account_id
        payload_dict = {
            "feed_url": self._feed_url,
            "calendar_name": self._calendar_name,
        }
        if self._auth_broker is not None and self._account_id:
            try:
                self._auth_broker.save_credentials(
                    self.user_id,
                    self._account_id,
                    CalendarProviderType.ICS.value,
                    payload_dict,
                )
            except Exception as exc:
                logger.warning("Failed storing ICS config in DB vault: %s", exc)
        if self._explicit_auth_file_path or self._auth_broker is None:
            try:
                self.auth_file_path.parent.mkdir(parents=True, exist_ok=True)
                payload = json.dumps(payload_dict).encode("utf-8")
                self.auth_file_path.write_bytes(dpapi_encrypt(payload, "VoxLocal ICS Calendar"))
            except Exception as exc:
                logger.error("Failed saving encrypted ICS calendar config: %s", exc)

    def _display_source_label(self) -> str:
        low = self._feed_url.lower()
        if self._calendar_name and self._calendar_name.strip().lower() not in ("calendar", "ics calendar"):
            return self._calendar_name
        if "outlook" in low or "office365" in low:
            # Extract domain gently without exposing secret path tokens
            m_dom = re.search(r"@([a-z0-9.-]+\.[a-z]{2,})", low)
            if m_dom:
                return f"Outlook Calendar ({m_dom.group(1)})"
            return "Outlook ICS Calendar"
        if "calendar.google.com" in low:
            return "Google ICS Calendar"
        if self._calendar_name:
            return self._calendar_name
        return Path(self._feed_url).name if self._feed_url and not self._feed_url.startswith("http") else "ICS Calendar Feed"

    def _fetch_ics_text(self) -> str:
        target = self._feed_url
        if not target:
            raise ValueError("No ICS calendar link or file path provided.")
        if target.lower().startswith(("http://", "https://")):
            req = urllib.request.Request(target, method="GET")
            req.add_header("User-Agent", "VOX-Desktop/2.9 (Calendar Sync)")
            req.add_header("Accept", "text/calendar, text/plain, */*")
            with urllib.request.urlopen(req, timeout=20) as resp:
                max_bytes = 25 * 1024 * 1024  # 25 MB safety cap
                raw_bytes = resp.read(max_bytes + 1)
                if len(raw_bytes) > max_bytes:
                    raise ValueError("Calendar feed exceeds maximum supported size (25 MB).")
                body = raw_bytes.decode("utf-8", errors="replace")
            if "BEGIN:VCALENDAR" not in body.upper():
                raise ValueError("Calendar server did not return a valid iCalendar (.ics) feed.")
            return body
        path = Path(target)
        if not path.exists():
            raise FileNotFoundError(f"ICS file not found: {path}")
        body = path.read_text(encoding="utf-8", errors="replace")
        if "BEGIN:VCALENDAR" not in body.upper():
            raise ValueError("File is not a valid iCalendar (.ics) feed (missing BEGIN:VCALENDAR).")
        return body

    @staticmethod
    def _classify_fetch_error(exc: Exception) -> Tuple[str, str, str]:
        """Return (error_code, connection_state, friendly_message) without exposing secret URLs."""
        if isinstance(exc, urllib.error.HTTPError):
            code = int(getattr(exc, "code", 0) or 0)
            if code in (401, 403):
                return (
                    "ICS_ACCESS_DENIED",
                    AccountConnectionState.FAILED.value,
                    f"Calendar feed access denied (HTTP {code}). Check if the calendar link was unpublished or restricted.",
                )
            if code in (404, 410):
                return (
                    "ICS_NOT_FOUND",
                    AccountConnectionState.FAILED.value,
                    f"Calendar feed link not found (HTTP {code}). Re-publish your .ics link in Outlook and reconnect.",
                )
            return (
                "ICS_FETCH_FAILED",
                AccountConnectionState.FAILED.value,
                f"Calendar server returned HTTP {code}. VOX will retry automatically.",
            )
        if isinstance(exc, FileNotFoundError):
            return (
                "FILE_NOT_FOUND",
                AccountConnectionState.FAILED.value,
                "ICS file not found at its saved location.",
            )
        if isinstance(exc, ValueError):
            return (
                "ICS_INVALID_FEED",
                AccountConnectionState.FAILED.value,
                str(exc),
            )
        if isinstance(exc, (urllib.error.URLError, TimeoutError, OSError)):
            return (
                "NETWORK_OFFLINE",
                "offline_cached",
                "Could not reach calendar feed right now. Showing last synced events — check your connection or click Retry.",
            )
        _, friendly = sanitize_oauth_error_for_user(str(exc), "ics")
        return ("ICS_FETCH_FAILED", AccountConnectionState.FAILED.value, friendly)

    def authenticate(self, interactive: bool = True) -> bool:
        if not self._feed_url:
            self._authenticated = False
            self._status["error_state"] = "AUTH_REQUIRED"
            self._status["error_detail"] = "Enter your Outlook/Google .ics URL or choose a local .ics file."
            self._status["connection_state"] = AccountConnectionState.DISCONNECTED.value
            return False
        try:
            raw_ics = self._fetch_ics_text()
            self._last_ics_text = raw_ics
            now_dt = datetime.now(timezone.utc)
            cal_name, _ = parse_ics_events(raw_ics, now_dt, now_dt + timedelta(hours=24))
            self._calendar_name = cal_name
            self._authenticated = True
            if not self._account_id:
                self._account_id = make_account_id(CalendarProviderType.ICS.value, fallback_label=self._feed_url)
            now_iso = now_dt.isoformat()
            self._status["is_healthy"] = True
            self._status["error_state"] = None
            self._status["error_detail"] = None
            self._status["friendly_error"] = None
            self._status["connection_state"] = AccountConnectionState.CONNECTED.value
            self._status["last_sync_at"] = now_iso
            self._status["account_upn"] = self._display_source_label()
            self._status["display_name"] = self._display_source_label()
            self._save_config()
            return True
        except Exception as exc:
            err_code, _conn_state, friendly = self._classify_fetch_error(exc)
            self._authenticated = False
            self._status["is_healthy"] = False
            self._status["error_state"] = err_code
            self._status["error_detail"] = friendly
            self._status["friendly_error"] = friendly
            self._status["connection_state"] = AccountConnectionState.FAILED.value
            logger.warning("ICS calendar validation failed (%s): %s", err_code, friendly)
            return False

    @property
    def is_local_file(self) -> bool:
        """Return True if this ICS provider is backed by a local .ics file rather than a remote HTTP/webcal feed."""
        if not self._feed_url:
            return False
        low = self._feed_url.strip().lower()
        return not low.startswith(("http://", "https://", "webcal://"))

    def is_authenticated(self) -> bool:
        return bool(self._authenticated and self._feed_url)

    def disconnect(self) -> bool:
        if self._auth_broker is not None and self._account_id:
            self._auth_broker.delete_credentials(self.user_id, self._account_id)
        self._authenticated = False
        self._feed_url = ""
        self._last_ics_text = ""
        self._calendar_name = ""
        try:
            if self.auth_file_path.exists():
                self.auth_file_path.unlink()
        except Exception:
            pass
        self._status["is_healthy"] = True
        self._status["error_state"] = "DISCONNECTED"
        self._status["error_detail"] = None
        self._status["friendly_error"] = None
        self._status["connection_state"] = AccountConnectionState.DISCONNECTED.value
        self._status["account_upn"] = None
        return True

    def get_events_in_range(
        self,
        start_dt: datetime,
        end_dt: datetime,
        *,
        refresh_network: bool = False,
    ) -> List[CalendarMeeting]:
        """Parse events for any arbitrary [start_dt, end_dt] calendar navigation range (uses cached ICS unless refresh_network=True)."""
        if not self.is_authenticated():
            return []
        raw_ics = self._last_ics_text
        if refresh_network or not raw_ics:
            try:
                raw_ics = self._fetch_ics_text()
                self._last_ics_text = raw_ics
            except Exception:
                if not raw_ics:
                    return []
        label = self._display_source_label()
        _cal_name, meetings = parse_ics_events(
            raw_ics,
            start_dt,
            end_dt,
            account_id=self._account_id,
            provider_account=label,
        )
        return meetings

    def get_upcoming_meetings(self, window_minutes: int = 60, lookback_days: int = 0) -> List[CalendarMeeting]:
        now_iso = datetime.now(timezone.utc).isoformat()
        self._status["last_poll_time"] = now_iso
        if not self.is_authenticated():
            return []
        try:
            raw_ics = self._fetch_ics_text()
            self._last_ics_text = raw_ics
            self._status["is_healthy"] = True
            self._status["error_state"] = None
            self._status["error_detail"] = None
            self._status["friendly_error"] = None
            self._status["connection_state"] = AccountConnectionState.CONNECTED.value
            self._status["last_sync_at"] = now_iso
        except Exception as exc:
            err_code, conn_state, friendly = self._classify_fetch_error(exc)
            logger.warning("ICS refresh failed (%s); preserving cached events if available.", err_code)
            self._status["is_healthy"] = False
            self._status["error_state"] = err_code
            self._status["error_detail"] = friendly
            self._status["friendly_error"] = friendly
            self._status["connection_state"] = conn_state
            # NEVER overwrite last_sync_at on failure!
            raw_ics = self._last_ics_text
            if not raw_ics:
                return []

        now_dt = datetime.now(timezone.utc)
        start_dt = now_dt - timedelta(days=max(0, int(lookback_days or 0)))
        end_dt = now_dt + timedelta(minutes=window_minutes)
        label = self._display_source_label()
        cal_name, meetings = parse_ics_events(
            raw_ics,
            start_dt,
            end_dt,
            account_id=self._account_id,
            provider_account=label,
        )
        if cal_name:
            self._calendar_name = cal_name
            self._status["account_upn"] = self._display_source_label()
            self._status["display_name"] = self._display_source_label()
        return meetings

    def get_provider_status(self) -> Dict[str, Any]:
        return dict(self._status)
