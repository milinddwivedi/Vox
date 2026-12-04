"""
VOX Calendar <-> Recorded Meeting Interconnection Engine.

Provides deterministic, sensible linking between Calendar events (ICS / Outlook / Google / Zoom)
and locally recorded VOX Meetings (summaries, transcripts, decisions, action items):
1. Exact calendar_event_id match (highest priority)
2. Normalized join URL match within +/- 3 hours of scheduled start (recurring-series safe!)
3. Time-window + meaningful title token overlap match (for auto-detected calls recorded before ICS sync)
4. Prior-series history lookup so upcoming recurring meetings surface past Summaries, Transcripts & Actions.
"""

from __future__ import annotations

import re
from datetime import datetime, timedelta, timezone
from typing import Any, Dict, Iterable, List, Optional, Set, Tuple

from voxlocal.calendar.base import CalendarMeeting
from voxlocal.calendar.unified_engine import normalize_meeting_join_id

_STOP_WORDS: Set[str] = {
    "a", "an", "and", "at", "by", "call", "catchup", "chat", "check", "checkin",
    "daily", "discussion", "for", "from", "in", "meeting", "meet", "monthly",
    "of", "on", "or", "re", "review", "session", "standup", "sync", "teams",
    "the", "to", "update", "weekly", "with", "zoom",
}

_TOKEN_RE = re.compile(r"[a-z0-9]+")


def _title_tokens(title: str) -> Set[str]:
    raw = _TOKEN_RE.findall((title or "").lower())
    meaningful = {w for w in raw if len(w) >= 2 and w not in _STOP_WORDS}
    if meaningful:
        return meaningful
    return {w for w in raw if len(w) >= 2}


def _title_similarity(title_a: str, title_b: str) -> float:
    ta = _title_tokens(title_a)
    tb = _title_tokens(title_b)
    if not ta or not tb:
        return 0.0
    inter = ta & tb
    if not inter:
        return 0.0
    jaccard = len(inter) / float(len(ta | tb))
    containment = len(inter) / float(min(len(ta), len(tb)))
    return max(jaccard, containment * 0.85)


def _parse_meeting_dt(raw: Any) -> Optional[datetime]:
    if isinstance(raw, datetime):
        return raw if raw.tzinfo is not None else raw.replace(tzinfo=datetime.now().astimezone().tzinfo or timezone.utc)
    s = str(raw or "").strip()
    if not s:
        return None
    try:
        dt = datetime.fromisoformat(s.replace("Z", "+00:00"))
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=datetime.now().astimezone().tzinfo or timezone.utc)
        return dt
    except Exception:
        pass
    for fmt in ("%Y-%m-%d %H:%M:%S", "%Y-%m-%d %H:%M", "%Y-%m-%d"):
        try:
            dt = datetime.strptime(s[:len(fmt) + 2].strip(), fmt)
            return dt.replace(tzinfo=datetime.now().astimezone().tzinfo or timezone.utc)
        except Exception:
            continue
    return None


def _clean_brief_excerpt(summary_raw: str, max_len: int = 180) -> str:
    lines: List[str] = []
    for raw_ln in str(summary_raw or "").splitlines():
        ln = raw_ln.strip()
        if not ln or set(ln) <= {"=", "-", "*", "#"}:
            continue
        if ln.startswith("#"):
            ln = ln.lstrip("# ").strip()
            # Skip generic top header lines like "Executive Summary"
            if ln.lower() in {"executive summary", "summary", "meeting summary", "brief summary", "overview"}:
                continue
        ln = re.sub(r"\*\*(.+?)\*\*", r"\1", ln)
        if ln:
            lines.append(ln)
        if len(" ".join(lines)) >= max_len:
            break
    joined = " ".join(lines).strip()
    if len(joined) > max_len:
        return joined[:max_len].rstrip() + "..."
    return joined


def _build_recording_info(
    m_row: Dict[str, Any],
    *,
    match_reason: str,
    decisions_count: int = 0,
    open_actions_count: int = 0,
) -> Dict[str, Any]:
    summary_raw = str(m_row.get("brief_summary") or m_row.get("summary") or "").strip()
    transcript_raw = str(m_row.get("transcript") or m_row.get("raw_transcript") or "").strip()
    return {
        "meeting_id": int(m_row["id"]),
        "title": str(m_row.get("title") or "Untitled Meeting").strip(),
        "status": str(m_row.get("status") or "completed").strip().lower(),
        "created_at": str(m_row.get("created_at") or m_row.get("started_at") or ""),
        "duration_sec": float(m_row.get("duration_sec") or 0.0),
        "platform": str(m_row.get("source_platform") or m_row.get("platform") or "").strip(),
        "has_summary": bool(summary_raw),
        "has_transcript": bool(transcript_raw),
        "brief_excerpt": _clean_brief_excerpt(summary_raw, max_len=190),
        "decisions_count": int(decisions_count),
        "open_actions_count": int(open_actions_count),
        "match_reason": match_reason,
    }


def _collect_meeting_counts(db: Any, meeting_ids: Iterable[int]) -> Tuple[Dict[int, int], Dict[int, int]]:
    dec_counts: Dict[int, int] = {}
    act_counts: Dict[int, int] = {}
    if db is None:
        return dec_counts, act_counts
    for mid in meeting_ids:
        if hasattr(db, "list_decisions"):
            try:
                dec_counts[mid] = len(db.list_decisions(meeting_id=mid) or [])
            except Exception:
                dec_counts[mid] = 0
        if hasattr(db, "list_action_items"):
            try:
                acts = db.list_action_items(meeting_id=mid) or []
                act_counts[mid] = sum(
                    1 for a in acts if str(a.get("status") or "").strip().lower() not in ("completed", "done", "closed")
                )
            except Exception:
                act_counts[mid] = 0
    return dec_counts, act_counts


def match_calendar_events_to_recordings(
    cal_events: List[CalendarMeeting],
    db: Any,
    *,
    user_id: Optional[str] = None,
) -> Dict[str, Dict[str, Any]]:
    """
    Build a rich mapping of `cal_event.id -> recording_info` linking scheduled calendar events
    to locally recorded VOX meetings via exact ID, join URL + same-day window, or time + title match.
    """
    if not cal_events or db is None or not hasattr(db, "list_meetings"):
        return {}
    try:
        db_meetings = list(db.list_meetings(limit=250) or [])
    except Exception:
        return {}
    if not db_meetings:
        return {}

    # Pre-index recorded meetings
    by_cal_id: Dict[str, Dict[str, Any]] = {}
    parsed_records: List[Tuple[Dict[str, Any], Optional[datetime], str]] = []
    for row in db_meetings:
        if not isinstance(row, dict) or not row.get("id"):
            continue
        cid = str(row.get("calendar_event_id") or "").strip()
        if cid and cid not in by_cal_id:
            by_cal_id[cid] = row
        dt = _parse_meeting_dt(row.get("started_at") or row.get("created_at"))
        jnorm = normalize_meeting_join_id(str(row.get("calendar_join_url") or ""))
        parsed_records.append((row, dt, jnorm))

    matched_raw: Dict[str, Tuple[Dict[str, Any], str]] = {}
    used_mids: Set[int] = set()

    # Pass 1: Exact calendar_event_id match (highest confidence)
    for ev in cal_events:
        cand_ids = [ev.id] + list(ev.source_event_ids or [])
        for cid in cand_ids:
            if cid and cid in by_cal_id:
                row = by_cal_id[cid]
                matched_raw[ev.id] = (row, "calendar_id")
                used_mids.add(int(row["id"]))
                break

    # Pass 2: Normalized join URL + +/- 3 hours (safe for recurring meetings!)
    for ev in cal_events:
        if ev.id in matched_raw or ev.is_all_day:
            continue
        ev_join = normalize_meeting_join_id(ev.join_url)
        if not ev_join:
            continue
        ev_start_ts = ev.local_start_time.timestamp()
        best_row: Optional[Dict[str, Any]] = None
        best_delta = 10801.0
        for row, rec_dt, rec_join in parsed_records:
            mid = int(row["id"])
            if mid in used_mids or not rec_join or rec_join != ev_join or rec_dt is None:
                continue
            delta = abs(rec_dt.timestamp() - ev_start_ts)
            if delta <= 10800.0 and delta < best_delta:
                best_delta = delta
                best_row = row
        if best_row is not None:
            matched_raw[ev.id] = (best_row, "join_url")
            used_mids.add(int(best_row["id"]))

    # Pass 3: Scheduled time-window + title token overlap (for calls recorded before ICS connect)
    for ev in cal_events:
        if ev.id in matched_raw or ev.is_all_day:
            continue
        ev_start_ts = ev.local_start_time.timestamp()
        ev_end_ts = ev.local_end_time.timestamp()
        best_row = None
        best_score = 0.0
        for row, rec_dt, _rec_join in parsed_records:
            mid = int(row["id"])
            if mid in used_mids or rec_dt is None:
                continue
            rec_ts = rec_dt.timestamp()
            # Must fall within [start - 45m, end + 45m]
            if rec_ts < (ev_start_ts - 2700.0) or rec_ts > (ev_end_ts + 2700.0):
                continue
            sim = _title_similarity(ev.title, str(row.get("title") or ""))
            if sim >= 0.45 and sim > best_score:
                best_score = sim
                best_row = row
        if best_row is not None:
            matched_raw[ev.id] = (best_row, "time_and_title")
            used_mids.add(int(best_row["id"]))

    matched_mids = [int(r["id"]) for r, _ in matched_raw.values()]
    dec_counts, act_counts = _collect_meeting_counts(db, matched_mids)

    result: Dict[str, Dict[str, Any]] = {}
    for ev_id, (row, reason) in matched_raw.items():
        mid = int(row["id"])
        result[ev_id] = _build_recording_info(
            row,
            match_reason=reason,
            decisions_count=dec_counts.get(mid, 0),
            open_actions_count=act_counts.get(mid, 0),
        )
    return result


def find_series_history_for_event(
    cal_event: CalendarMeeting,
    db: Any,
    *,
    exclude_meeting_id: Optional[int] = None,
    limit: int = 4,
) -> List[Dict[str, Any]]:
    """
    Find prior recorded VOX meetings belonging to the same recurring series or topic
    so upcoming calendar events surface linked past Summaries, Transcripts & open actions.
    """
    if cal_event is None or db is None or not hasattr(db, "list_meetings"):
        return []
    try:
        db_meetings = list(db.list_meetings(limit=200) or [])
    except Exception:
        return []
    if not db_meetings:
        return []

    ev_join = normalize_meeting_join_id(cal_event.join_url)
    ev_title = cal_event.title or ""
    candidates: List[Tuple[float, Dict[str, Any]]] = []

    for row in db_meetings:
        if not isinstance(row, dict) or not row.get("id"):
            continue
        mid = int(row["id"])
        if exclude_meeting_id and mid == int(exclude_meeting_id):
            continue
        rec_join = normalize_meeting_join_id(str(row.get("calendar_join_url") or ""))
        sim = _title_similarity(ev_title, str(row.get("title") or ""))
        score = 0.0
        if ev_join and rec_join and ev_join == rec_join:
            score = 1.0
        elif sim >= 0.55:
            score = sim
        if score > 0.0:
            candidates.append((score, row))

    candidates.sort(
        key=lambda pair: (pair[0], str(pair[1].get("created_at") or pair[1].get("started_at") or "")),
        reverse=True,
    )
    top_rows = [row for _s, row in candidates[:limit]]
    dec_counts, act_counts = _collect_meeting_counts(db, [int(r["id"]) for r in top_rows])
    return [
        _build_recording_info(
            row,
            match_reason="series_history",
            decisions_count=dec_counts.get(int(row["id"]), 0),
            open_actions_count=act_counts.get(int(row["id"]), 0),
        )
        for row in top_rows
    ]
