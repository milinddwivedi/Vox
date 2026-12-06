"""
VoxLocal Calendar Base Provider and Dataclass Contracts.
Defines:
- CalendarMeeting: meeting event entity with platform link extraction, attendee normalization, and multi-provider deduplication
- CalendarProviderType: MS_GRAPH, GOOGLE, ZOOM, ICS, LOCAL_MAPI, MOCK
- AccountConnectionState & MeetingPlatform enums
- CalendarAccountInfo: multi-account & multi-tenant state container
- BaseCalendarProvider: abstract interface contract
"""

from __future__ import annotations

from abc import ABC, abstractmethod
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from enum import Enum
from typing import Any, Dict, List, Optional

from voxlocal.core.timezone_service import (
    convert_to_display_tz,
    get_display_timezone_id,
    get_display_tzinfo,
    get_tz_short_label,
    now_in_display_tz,
)


class CalendarProviderType(str, Enum):
    MS_GRAPH = "ms_graph"
    GOOGLE = "google"
    ZOOM = "zoom"
    ICS = "ics"
    LOCAL_MAPI = "local_mapi"
    MOCK = "mock"


class AccountConnectionState(str, Enum):
    DISCONNECTED = "disconnected"
    CONNECTING = "connecting"
    SYNCING = "syncing"
    CONNECTED = "connected"
    EXPIRED = "expired"
    ADMIN_APPROVAL_REQUIRED = "admin_approval_required"
    FAILED = "failed"


class MeetingPlatform(str, Enum):
    TEAMS = "teams"
    MEET = "meet"
    ZOOM = "zoom"
    WEBEX = "webex"
    IN_PERSON = "in_person"
    GENERIC = "generic"


@dataclass
class CalendarAccountInfo:
    """Persistent state and metadata for one connected calendar account."""
    account_id: str
    user_id: str = "default"
    provider_type: str = CalendarProviderType.MS_GRAPH.value
    account_email: str = ""
    display_name: str = ""
    account_kind: str = "personal"  # "personal" | "work" | "school" | "unknown"
    tenant_id: str = ""
    organization_name: str = ""
    enabled: bool = True
    connection_state: str = AccountConnectionState.DISCONNECTED.value
    last_sync_at: Optional[str] = None
    last_error: Optional[str] = None
    error_code: Optional[str] = None
    selected_calendars: List[str] = field(default_factory=list)
    available_calendars: List[Dict[str, Any]] = field(default_factory=list)
    delta_links: Dict[str, str] = field(default_factory=dict)
    sync_tokens: Dict[str, str] = field(default_factory=dict)


@dataclass
class CalendarMeeting:
    """Unified Calendar Meeting entity across Microsoft 365, Google Calendar, Zoom, and ICS."""
    id: str
    title: str
    start_time: datetime
    end_time: datetime
    location: str = ""
    join_url: Optional[str] = None
    attendees: List[str] = field(default_factory=list)
    organizer: str = ""
    is_online: bool = False
    is_cancelled: bool = False
    is_all_day: bool = False
    sensitivity: str = "normal"
    platform: str = MeetingPlatform.GENERIC.value
    is_recurring: bool = False
    provider_type: str = "ms_graph"
    provider_account: str = ""
    source_event_ids: List[str] = field(default_factory=list)
    description: str = ""
    account_id: str = ""
    calendar_id: str = ""
    calendar_name: str = ""
    ical_uid: str = ""
    series_master_id: str = ""
    is_modified_occurrence: bool = False
    timezone_name: str = ""
    source_accounts: List[str] = field(default_factory=list)
    source_providers: List[str] = field(default_factory=list)
    conference_id: str = ""
    response_status: str = ""  # accepted | tentative | declined | not_responded | organizer | ""
    show_as: str = ""          # busy | tentative | free | oof | working_elsewhere | ""
    attendees_detailed: List[Dict[str, Any]] = field(default_factory=list)

    def __post_init__(self) -> None:
        if not self.source_event_ids and self.id:
            self.source_event_ids = [self.id]
        if self.account_id and self.account_id not in self.source_accounts:
            self.source_accounts.append(self.account_id)
        elif self.provider_account and self.provider_account not in self.source_accounts:
            self.source_accounts.append(self.provider_account)
        if self.provider_type and self.provider_type not in self.source_providers:
            self.source_providers.append(self.provider_type)
        if self.join_url and not self.is_online:
            self.is_online = True
        if self.join_url and self.platform in ("generic", "teams", "in_person", ""):
            self.platform = self._detect_platform_from_url(self.join_url)
        elif not self.join_url and not self.is_online and self.location and self.platform in ("", "generic"):
            self.platform = MeetingPlatform.IN_PERSON.value

    @staticmethod
    def _detect_platform_from_url(url: str) -> str:
        u = (url or "").lower()
        if "teams.microsoft.com" in u or "teams.live.com" in u or "teams.cloud.microsoft" in u:
            return MeetingPlatform.TEAMS.value
        if "zoom.us" in u or "zoomgov.com" in u:
            return MeetingPlatform.ZOOM.value
        if "meet.google.com" in u:
            return MeetingPlatform.MEET.value
        if "webex.com" in u:
            return MeetingPlatform.WEBEX.value
        return MeetingPlatform.GENERIC.value

    @property
    def subject(self) -> str:
        return self.title

    @property
    def event_id(self) -> str:
        return self.id

    @property
    def organizer_name(self) -> str:
        return self.organizer

    @property
    def attendees_str(self) -> str:
        return ", ".join(self.attendees) if self.attendees else ""

    @property
    def local_start_time(self) -> datetime:
        st = self.start_time
        try:
            disp_tz = get_display_tzinfo()
            if self.is_all_day:
                # RFC 5545 all-day events are floating calendar dates — keep date anchored across display TZ switches
                base_d = st.astimezone().date() if st.tzinfo is not None else st.date()
                return datetime(base_d.year, base_d.month, base_d.day, 0, 0, 0, tzinfo=disp_tz)
            if st.tzinfo is not None:
                return convert_to_display_tz(st)
            return st.replace(tzinfo=disp_tz)
        except Exception:
            if st.tzinfo is not None:
                try:
                    return st.astimezone()
                except Exception:
                    return st
            return st

    @property
    def local_end_time(self) -> datetime:
        et = self.end_time
        try:
            disp_tz = get_display_tzinfo()
            if self.is_all_day:
                base_d = et.astimezone().date() if et.tzinfo is not None else et.date()
                return datetime(base_d.year, base_d.month, base_d.day, 0, 0, 0, tzinfo=disp_tz)
            if et.tzinfo is not None:
                return convert_to_display_tz(et)
            return et.replace(tzinfo=disp_tz)
        except Exception:
            if et.tzinfo is not None:
                try:
                    return et.astimezone()
                except Exception:
                    return et
            return et

    @property
    def duration_minutes(self) -> int:
        try:
            return max(0, int((self.end_time - self.start_time).total_seconds() // 60))
        except Exception:
            return 0

    @property
    def local_dates(self) -> List[Any]:
        """Inclusive list of local calendar date objects covered by this event."""
        try:
            ls = self.local_start_time
            le = self.local_end_time
            start_d = ls.date()
            if self.is_all_day:
                # RFC 5545 DTEND for VALUE=DATE is exclusive (e.g., Dec 4 -> Dec 5 is 1 day: Dec 4).
                end_exclusive = le.date()
                if le.hour == 0 and le.minute == 0 and le.second == 0 and end_exclusive > start_d:
                    end_d = end_exclusive - timedelta(days=1)
                else:
                    end_d = max(start_d, end_exclusive)
            else:
                end_d = le.date()
                if le.hour == 0 and le.minute == 0 and le.second == 0 and end_d > start_d:
                    end_d = end_d - timedelta(days=1)
            span = max(0, min(60, (end_d - start_d).days))
            return [start_d + timedelta(days=i) for i in range(span + 1)]
        except Exception:
            return []

    def occurs_on_date(self, target_date: Any) -> bool:
        try:
            dates = self.local_dates
            if dates:
                return target_date in dates
            return self.local_start_time.date() == target_date
        except Exception:
            return False

    @property
    def is_past(self) -> bool:
        try:
            now = now_in_display_tz()
            if self.is_all_day:
                dates = self.local_dates
                return bool(dates and dates[-1] < now.date())
            le = self.local_end_time
            if le.tzinfo is None:
                le = le.replace(tzinfo=now.tzinfo)
            return le < now
        except Exception:
            return False

    @property
    def is_today(self) -> bool:
        now = now_in_display_tz()
        return self.occurs_on_date(now.date())

    @property
    def is_tomorrow(self) -> bool:
        now = now_in_display_tz()
        return self.occurs_on_date((now + timedelta(days=1)).date())

    @property
    def is_this_week(self) -> bool:
        st_local = self.local_start_time
        now = now_in_display_tz()
        today = now.date()
        end_win = today + timedelta(days=7)
        dates = self.local_dates
        if dates:
            return any(today <= d < end_win for d in dates)
        return today <= st_local.date() < end_win

    @property
    def is_declined(self) -> bool:
        if str(self.response_status or "").strip().lower() == "declined":
            return True
        tl = str(self.title or "").strip().lower()
        return tl.startswith("declined:")

    @property
    def has_valid_join_url(self) -> bool:
        return is_valid_meeting_join_url(self.join_url)

    @property
    def minutes_until_start(self) -> int:
        try:
            st = self.start_time
            if st.tzinfo is None:
                st = st.replace(tzinfo=timezone.utc)
            now_utc = datetime.now(timezone.utc)
            diff_sec = (st.astimezone(timezone.utc) - now_utc).total_seconds()
            if diff_sec <= 0:
                return int(diff_sec // 60)
            return int((diff_sec + 59) // 60)
        except Exception:
            return 0

    @property
    def is_happening_now(self) -> bool:
        try:
            if self.is_all_day:
                return False
            ls = self.local_start_time
            le = self.local_end_time
            now = now_in_display_tz()
            if ls.tzinfo is None:
                ls = ls.replace(tzinfo=now.tzinfo)
            if le.tzinfo is None:
                le = le.replace(tzinfo=now.tzinfo)
            return ls <= now <= le
        except Exception:
            return False

    @property
    def meeting_platform_label(self) -> str:
        labels = {
            MeetingPlatform.TEAMS.value: "Microsoft Teams",
            MeetingPlatform.MEET.value: "Google Meet",
            MeetingPlatform.ZOOM.value: "Zoom",
            MeetingPlatform.WEBEX.value: "Webex",
            MeetingPlatform.IN_PERSON.value: "In Person",
            MeetingPlatform.GENERIC.value: "Online Link" if self.join_url else "Calendar Event",
        }
        return labels.get((self.platform or "").lower(), "Calendar Event")

    @property
    def calendar_provider_label(self) -> str:
        labels = {
            CalendarProviderType.MS_GRAPH.value: "Outlook / M365",
            CalendarProviderType.GOOGLE.value: "Google Calendar",
            CalendarProviderType.ZOOM.value: "Zoom Account",
            CalendarProviderType.ICS.value: "ICS Feed",
            CalendarProviderType.LOCAL_MAPI.value: "Outlook Desktop",
            CalendarProviderType.MOCK.value: "Mock Calendar",
        }
        return labels.get((self.provider_type or "").lower(), self.provider_type or "Calendar")

    @property
    def formatted_time_range(self) -> str:
        try:
            if self.is_all_day:
                dates = self.local_dates
                if len(dates) > 1:
                    return f"All day ({dates[0].strftime('%b %d')} – {dates[-1].strftime('%b %d')})"
                return "All day"
            st_local = self.local_start_time
            et_local = self.local_end_time
            st_str = st_local.strftime("%I:%M %p").lstrip("0")
            et_str = et_local.strftime("%I:%M %p").lstrip("0")
            dur = self.duration_minutes
            dur_str = f"{dur}m" if dur < 60 else f"{dur // 60}h {dur % 60}m" if dur % 60 else f"{dur // 60}h"
            return f"{st_str} - {et_str} ({dur_str})"
        except Exception:
            return ""

    @property
    def display_tz_abbr(self) -> str:
        try:
            return get_tz_short_label(get_display_timezone_id(), ref_dt=self.local_start_time)
        except Exception:
            return ""

    @property
    def formatted_date(self) -> str:
        try:
            if self.is_today:
                return "Today"
            if self.is_tomorrow:
                return "Tomorrow"
            return self.local_start_time.strftime("%a, %b %d")
        except Exception:
            return ""

    def to_dict(self) -> Dict[str, Any]:
        return {
            "id": self.id,
            "title": self.title,
            "start_time": self.start_time.isoformat(),
            "end_time": self.end_time.isoformat(),
            "location": self.location,
            "join_url": self.join_url,
            "attendees": list(self.attendees),
            "attendees_detailed": list(self.attendees_detailed),
            "organizer": self.organizer,
            "is_online": self.is_online,
            "is_cancelled": self.is_cancelled,
            "is_all_day": self.is_all_day,
            "sensitivity": self.sensitivity,
            "platform": self.platform,
            "is_recurring": self.is_recurring,
            "provider_type": self.provider_type,
            "provider_account": self.provider_account,
            "source_event_ids": list(self.source_event_ids),
            "description": self.description,
            "account_id": self.account_id,
            "calendar_id": self.calendar_id,
            "calendar_name": self.calendar_name,
            "ical_uid": self.ical_uid,
            "series_master_id": self.series_master_id,
            "is_modified_occurrence": self.is_modified_occurrence,
            "timezone_name": self.timezone_name,
            "source_accounts": list(self.source_accounts),
            "source_providers": list(self.source_providers),
            "conference_id": self.conference_id,
            "response_status": self.response_status,
            "show_as": self.show_as,
        }

    @classmethod
    def from_dict(cls, data: Dict[str, Any]) -> "CalendarMeeting":
        st_raw = data.get("start_time")
        et_raw = data.get("end_time")
        st = st_raw if isinstance(st_raw, datetime) else datetime.fromisoformat(str(st_raw).replace("Z", "+00:00"))
        et = et_raw if isinstance(et_raw, datetime) else datetime.fromisoformat(str(et_raw).replace("Z", "+00:00"))
        return cls(
            id=str(data.get("id") or data.get("external_id") or ""),
            title=str(data.get("title") or "Untitled Meeting"),
            start_time=st,
            end_time=et,
            location=str(data.get("location") or ""),
            join_url=data.get("join_url") or None,
            attendees=list(data.get("attendees") or []),
            organizer=str(data.get("organizer") or ""),
            is_online=bool(data.get("is_online", False)),
            is_cancelled=bool(data.get("is_cancelled", False)),
            is_all_day=bool(data.get("is_all_day", False)),
            sensitivity=str(data.get("sensitivity") or "normal"),
            platform=str(data.get("platform") or MeetingPlatform.GENERIC.value),
            is_recurring=bool(data.get("is_recurring", False)),
            provider_type=str(data.get("provider_type") or CalendarProviderType.MS_GRAPH.value),
            provider_account=str(data.get("provider_account") or ""),
            source_event_ids=list(data.get("source_event_ids") or []),
            description=str(data.get("description") or ""),
            account_id=str(data.get("account_id") or ""),
            calendar_id=str(data.get("calendar_id") or ""),
            calendar_name=str(data.get("calendar_name") or ""),
            ical_uid=str(data.get("ical_uid") or ""),
            series_master_id=str(data.get("series_master_id") or ""),
            is_modified_occurrence=bool(data.get("is_modified_occurrence", False)),
            timezone_name=str(data.get("timezone_name") or ""),
            source_accounts=list(data.get("source_accounts") or []),
            source_providers=list(data.get("source_providers") or []),
            conference_id=str(data.get("conference_id") or ""),
            response_status=str(data.get("response_status") or ""),
            show_as=str(data.get("show_as") or ""),
            attendees_detailed=list(data.get("attendees_detailed") or []),
        )


def is_valid_meeting_join_url(url: Optional[str]) -> bool:
    """Return True if `url` is a plausible, non-empty http(s) meeting join link."""
    if not url or not isinstance(url, str):
        return False
    u = url.strip()
    if len(u) < 12 or " " in u:
        return False
    low = u.lower()
    if not low.startswith(("https://", "http://")):
        return False
    host_part = low.split("://", 1)[1].split("/", 1)[0].split("?", 1)[0]
    return "." in host_part and not host_part.startswith(".") and not host_part.endswith(".")


class BaseCalendarProvider(ABC):
    """Abstract calendar provider interface contract."""

    @abstractmethod
    def authenticate(self, interactive: bool = True) -> bool:
        """Authenticate or verify valid session token."""
        pass

    @abstractmethod
    def disconnect(self) -> bool:
        """Revoke tokens, clear cache, and transition to unauthenticated."""
        pass

    @abstractmethod
    def is_authenticated(self) -> bool:
        """Return True if session is authenticated and active."""
        pass

    @abstractmethod
    def get_upcoming_meetings(self, window_minutes: int = 60) -> List[CalendarMeeting]:
        """Fetch scheduled meetings within forward window."""
        pass

    @abstractmethod
    def get_provider_status(self) -> Dict[str, Any]:
        """Return provider type, health, last poll timestamp, and error state."""
        pass

    def get_upcoming_events(self, window_minutes: int = 60) -> List[CalendarMeeting]:
        """Alias for get_upcoming_meetings."""
        return self.get_upcoming_meetings(window_minutes=window_minutes)

    def list_calendars(self) -> List[Dict[str, Any]]:
        """List available calendars for the authenticated account."""
        return []

    def set_selected_calendars(self, calendar_ids: List[str]) -> None:
        """Select subset of calendars to synchronize."""
        return None

    def get_selected_calendars(self) -> List[str]:
        """Return selected calendar IDs (empty means primary/default)."""
        return []

    def get_account_info(self) -> Dict[str, Any]:
        """Return normalized metadata for this provider account."""
        return dict(self.get_provider_status())

    @property
    def provider_type(self) -> str:
        """Canonical provider identifier (e.g. ms_graph, google, zoom, ics, local_mapi)."""
        status_attr = getattr(self, "_status", None)
        if isinstance(status_attr, dict) and status_attr.get("provider_type"):
            return str(status_attr["provider_type"])
        try:
            st = self.get_provider_status() or {}
            if st.get("provider_type"):
                return str(st["provider_type"])
        except Exception:
            pass
        return "unknown"


def _coerce_utc_datetime(val: Any) -> Optional[datetime]:
    """Safely coerce a datetime or ISO-8601 string into an aware UTC datetime."""
    if val is None:
        return None
    if isinstance(val, datetime):
        if val.tzinfo is None:
            return val.replace(tzinfo=timezone.utc)
        return val.astimezone(timezone.utc)
    if isinstance(val, str) and val.strip():
        s = val.strip()
        if s.endswith("Z"):
            s = s[:-1] + "+00:00"
        try:
            dt = datetime.fromisoformat(s)
            if dt.tzinfo is None:
                return dt.replace(tzinfo=timezone.utc)
            return dt.astimezone(timezone.utc)
        except Exception:
            return None
    return None


def calendar_meeting_start_utc(meeting: Any) -> Optional[datetime]:
    if meeting is None:
        return None
    raw = meeting.get("start_time") if isinstance(meeting, dict) else getattr(meeting, "start_time", None)
    return _coerce_utc_datetime(raw)


def calendar_meeting_end_utc(meeting: Any) -> Optional[datetime]:
    if meeting is None:
        return None
    raw = meeting.get("end_time") if isinstance(meeting, dict) else getattr(meeting, "end_time", None)
    return _coerce_utc_datetime(raw)


def build_calendar_reminder_keys(meeting: Any) -> List[str]:
    """
    Build occurrence-unique, sync-resilient suppression keys for a calendar meeting.

    - Binds recurring events strictly to THIS occurrence's UTC start minute so dismissing
      today's standup never silences tomorrow's occurrence, while surviving 60s ICS syncs
      and multi-provider ID changes cleanly.
    """
    if meeting is None:
        return []
    if isinstance(meeting, dict):
        cid = str(meeting.get("id") or "").strip()
        uid = str(meeting.get("ical_uid") or "").strip()
        title = str(meeting.get("title") or "").strip()
    else:
        cid = str(getattr(meeting, "id", "") or "").strip()
        uid = str(getattr(meeting, "ical_uid", "") or "").strip()
        title = str(getattr(meeting, "title", "") or "").strip()

    st_utc = calendar_meeting_start_utc(meeting)
    start_min: Optional[int] = int(st_utc.timestamp() // 60) if st_utc is not None else None
    norm_title = " ".join(title.lower().split())

    keys: List[str] = []
    if start_min is not None:
        if cid:
            keys.append(f"cal_occ:{cid}:{start_min}")
        if uid:
            keys.append(f"cal_uid:{uid}:{start_min}")
        if norm_title:
            keys.append(f"cal_slot:{norm_title}:{start_min}")
    elif cid:
        keys.append(f"cal:{cid}")
    elif norm_title:
        keys.append(f"cal_title:{norm_title}")
    return keys
