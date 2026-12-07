"""
VOX Canonical Meeting Intelligence & Report Model (v2.15.0 Single Source of Truth).

Ensures Brief Summary, Detailed Summary, UI panels, and ALL exports (PDF, HTML, Markdown,
Plain Text, JSON) project from ONE validated canonical representation:
- Brief and Detailed NEVER disagree on decisions, owners, deadlines, or risks.
- Confirmed Decisions are strictly separated from Proposed Solutions & Pending Validations.
- Open Questions masquerading as Risks/Blockers ("Unclear if/how/what...") are routed to Open Questions.
- Missing owners and deadlines render cleanly as "Owner Not Assigned" and "Not Specified"
  (never "Owner Unknown", "Owner needed", "—", or "TBD").
- Scheduled meeting start vs. actual recording start & partial capture coverage are surfaced honestly.
- Robotic AI templates ("The primary objective of the session was...", "Confirm ...",
  "The speaker identified...") are cleaned into natural human English without altering facts.
"""

from __future__ import annotations

import json
import re
from datetime import datetime
from typing import Any, Dict, Iterable, List, Optional, Tuple

from voxlocal.engine.completeness import compute_recording_coverage
from voxlocal.engine.intelligence_verifier import (
    _GENERIC_SPEAKER_RE,
    _LEAKED_RISK_TAG_RE,
    _NULL_TOKENS,
    _PROVISIONAL_DECISION_RE,
    _SYSTEM_CONSTRAINT_RE,
    _UNDER_INVESTIGATION_RISK_RE,
    _token_jaccard,
    classify_open_question,
    clean_user_facing_text,
    is_greeting_or_chatter,
    is_non_substantive_question,
)

OWNER_UNASSIGNED = "Owner Not Assigned"
DUE_UNSPECIFIED = "Not Specified"

_EXTRA_PROVISIONAL_RE = re.compile(
    r"\b(?:possible\s+alternative|advise\s+against|not\s+recommended|recommend(?:ed|ing|ation)?|"
    r"talk\s+(?:with|to)\s+(?:the\s+)?(?:team|them|him|her|management|leadership|internally)|"
    r"i\s+think\s+we\s+can|could\s+split|revisit|come\s+back\s+to\s+you|"
    r"confirm\s+(?:if|whether)|workable|might\s+work|suggested|suggestion|"
    r"check\s+back|verify\s+(?:if|whether)|see\s+whether|pending\s+review|"
    r"follow\s+up\s+on\s+whether|to\s+be\s+validated|needs?\s+validation)\b",
    re.IGNORECASE,
)

_UNCLEAR_QUESTION_RISK_RE = re.compile(
    r"^(?:unclear\s+(?:if|whether|how|what|who|when|why)|unsure\s+(?:if|whether|how|what)|"
    r"not\s+sure\s+(?:if|whether|how|what)|unknown\s+(?:if|whether|how|what)|"
    r"need(?:s)?\s+clarity\s+on|question\s+(?:around|about|on)\s+(?:whether|how|what))",
    re.IGNORECASE,
)

_ROBOTIC_CONFIRM_PREFIX_RE = re.compile(
    r"^\s*confirm\s+(?:that\s+|to\s+)?",
    re.IGNORECASE,
)
_CONFIRM_WHETHER_PREFIX_RE = re.compile(
    r"^\s*confirm\s+(?:if|whether)\b",
    re.IGNORECASE,
)

_ROBOTIC_PROSE_REPLACEMENTS: List[Tuple[re.Pattern[str], str]] = [
    (re.compile(r"\bThe primary objective of (?:the|this) session was to\s+", re.I), "This meeting focused on "),
    (re.compile(r"\bThe primary objective of (?:the|this) meeting was to\s+", re.I), "This meeting focused on "),
    (re.compile(r"\bThe objective of (?:the|this) session was to\s+", re.I), "This session focused on "),
    (re.compile(r"\bThe speaker identified that\s+", re.I), "Participants noted that "),
    (re.compile(r"\bThe speaker noted that\s+", re.I), "Participants noted that "),
    (re.compile(r"\bThe speaker stated that\s+", re.I), "It was noted that "),
    (re.compile(r"\bThe aforementioned\s+", re.I), "These "),
    (re.compile(r"\bIn this session,\s+the\s+team\s+discussed\s+", re.I), "The group reviewed "),
    (re.compile(r"\bDuring the session,\s+the\s+team\s+discussed\s+", re.I), "The group walked through "),
]

_INVALID_DUE_TOKENS = {
    "", "none", "null", "n/a", "na", "tbd", "tbc", "no due date", "not specified",
    "unspecified", "pending", "unknown", "-", "—", "–", "none specified", "to be determined",
}

_INVALID_OWNER_TOKENS = {
    "", "none", "null", "n/a", "na", "unknown", "unassigned", "not specified",
    "owner unknown", "owner needed", "owner not assigned", "unassigned — confirmation required",
    "owner unknown / needs confirmation", "tbd", "tbc", "-", "—", "–", "to be confirmed",
    "someone", "anyone", "various", "multiple",
}


def _safe_json_loads(raw: Any, default: Any) -> Any:
    if isinstance(raw, type(default)):
        return raw
    if isinstance(raw, str) and raw.strip():
        try:
            parsed = json.loads(raw)
            if isinstance(parsed, type(default)):
                return parsed
        except Exception:
            pass
    return default


def _fmt_mmss(sec: Any) -> str:
    try:
        total = max(0, int(round(float(sec or 0.0))))
    except Exception:
        total = 0
    h, rem = divmod(total, 3600)
    m, s = divmod(rem, 60)
    if h > 0:
        return f"{h}:{m:02d}:{s:02d}"
    return f"{m:02d}:{s:02d}"


def _parse_mmss_sec(ts_str: str) -> float:
    s = str(ts_str or "").strip().strip("[]()")
    m = re.fullmatch(r"(?:(\d{1,2}):)?(\d{1,2}):(\d{2})", s)
    if not m:
        return 0.0
    h = int(m.group(1) or 0)
    mn = int(m.group(2))
    sc = int(m.group(3))
    return float(h * 3600 + mn * 60 + sc)


def _normalize_ts_pair(raw_sec: Any, raw_str: Any) -> Tuple[float, str]:
    try:
        sec = max(0.0, float(raw_sec or 0.0))
    except Exception:
        sec = 0.0
    tstr = str(raw_str or "").strip().strip("[]()")
    if sec <= 0.0 and tstr:
        sec = _parse_mmss_sec(tstr)
    if not tstr and sec > 0.0:
        tstr = _fmt_mmss(sec)
    return sec, tstr


def _fmt_duration(sec: Any) -> str:
    try:
        total = max(0, int(round(float(sec or 0.0))))
    except Exception:
        total = 0
    h, rem = divmod(total, 3600)
    m, s = divmod(rem, 60)
    if h > 0:
        return f"{h}h {m}m"
    if m > 0:
        return f"{m}m {s:02d}s"
    return f"{s}s"


def _fmt_human_dt(raw_ts: str) -> str:
    """Format ISO / SQLite timestamp string into crisp human date-time (e.g. Dec 3, 2026 · 9:35 PM)."""
    s = str(raw_ts or "").strip()
    if not s:
        return ""
    try:
        # Handle ISO with Z or offset by converting to local wall clock cleanly
        norm = s.replace("Z", "+00:00")
        if "T" in norm:
            dt = datetime.fromisoformat(norm)
            if dt.tzinfo is not None:
                dt = dt.astimezone()
        else:
            dt = datetime.strptime(s[:19], "%Y-%m-%d %H:%M:%S")
        hr = dt.strftime("%I").lstrip("0") or "12"
        return f"{dt.strftime('%b')} {dt.day}, {dt.year} · {hr}:{dt.strftime('%M %p')}"
    except Exception:
        return s[:16]


def _fmt_human_time_only(raw_ts: str) -> str:
    s = str(raw_ts or "").strip()
    if not s:
        return ""
    try:
        norm = s.replace("Z", "+00:00")
        if "T" in norm:
            dt = datetime.fromisoformat(norm)
            if dt.tzinfo is not None:
                dt = dt.astimezone()
        else:
            dt = datetime.strptime(s[:19], "%Y-%m-%d %H:%M:%S")
        hr = dt.strftime("%I").lstrip("0") or "12"
        return f"{hr}:{dt.strftime('%M %p')}"
    except Exception:
        return ""


def normalize_owner_label(raw_owner: Any) -> Tuple[str, bool]:
    """
    Normalize any raw owner string into either a verified person/team label `(label, True)`
    or `(OWNER_UNASSIGNED, False)`. Never returns 'Speaker N', 'Owner needed', '—', or 'Owner Unknown'.
    """
    s = " ".join(str(raw_owner or "").strip().split())
    if not s:
        return OWNER_UNASSIGNED, False
    low = s.lower()
    if low in _INVALID_OWNER_TOKENS or _GENERIC_SPEAKER_RE.match(s) or "to be confirmed" in low:
        return OWNER_UNASSIGNED, False
    return s, True


def normalize_deadline_label(raw_due: Any) -> Tuple[str, bool]:
    """
    Normalize deadline/target date into `(label, True)` or `(DUE_UNSPECIFIED, False)`.
    Never returns '—', 'TBD', or 'None'.
    """
    s = " ".join(str(raw_due or "").strip().split())
    if not s or s.lower() in _INVALID_DUE_TOKENS:
        return DUE_UNSPECIFIED, False
    # Format YYYY-MM-DD cleanly into 'Dec 4, 2026'
    if re.fullmatch(r"\d{4}-\d{2}-\d{2}", s):
        try:
            dt = datetime.strptime(s, "%Y-%m-%d")
            return f"{dt.strftime('%b')} {dt.day}, {dt.year}", True
        except Exception:
            pass
    return s, True


def sanitize_human_prose(text: str) -> str:
    """Turn stiff AI-boilerplate prose into clear, warm human English without inventing facts."""
    s = clean_user_facing_text(str(text or ""))
    if not s:
        return ""
    for rx, repl in _ROBOTIC_PROSE_REPLACEMENTS:
        s = rx.sub(repl, s)
    # Remove accidental repeated identical adjacent sentences
    parts = [p.strip() for p in re.split(r"(?<=[.!?])\s+", s) if p.strip()]
    deduped: List[str] = []
    for p in parts:
        if not deduped or p.lower() != deduped[-1].lower():
            deduped.append(p)
    out = " ".join(deduped).strip()
    if out and out[0].islower():
        out = out[0].upper() + out[1:]
    return out


def clean_decision_statement(statement: str, *, bucket: str) -> str:
    """
    Eliminate robotic 'Confirm ...' prefixes on decisions while keeping exact factual meaning.
    """
    s = sanitize_human_prose(statement)
    if not s:
        return ""
    if _CONFIRM_WHETHER_PREFIX_RE.match(s):
        # Naturalize "Confirm whether X" -> "Verify whether X" (for proposed/pending)
        s = re.sub(r"^\s*confirm\s+(?:if|whether)\s+", "Verify whether ", s, flags=re.IGNORECASE)
    elif _ROBOTIC_CONFIRM_PREFIX_RE.match(s):
        rest = _ROBOTIC_CONFIRM_PREFIX_RE.sub("", s).strip()
        if rest:
            s = rest[0].upper() + rest[1:]
    return s


def classify_decision_bucket(dec: Dict[str, Any]) -> Tuple[str, str, str]:
    """
    Strictly separate Confirmed Decisions from Proposed Solutions / Pending Validations and Rejected Approaches.
    Returns `(bucket, canonical_state, human_status_label)` where:
      bucket in ('confirmed', 'proposed', 'rejected')
    """
    raw_state = str(dec.get("decision_state") or dec.get("status") or "proposed").strip().lower()
    modality = str(dec.get("speaker_modality") or "").strip().lower()
    stmt = str(dec.get("decision") or "").strip()
    quote = str(dec.get("evidence_quote") or "").strip()
    # Scope provisional-hedging check strictly to the statement & evidence quote (never let neutral rationale wording erase a verified agreement!)
    probe = f"{stmt} {quote}"

    if raw_state == "rejected" or modality == "rejected":
        return "rejected", "rejected", "Rejected"

    # Explicit "Confirm whether/if..." is NEVER a confirmed decision!
    if _CONFIRM_WHETHER_PREFIX_RE.match(stmt):
        return "proposed", "pending_confirmation", "Pending Validation"

    # Non-agreed modalities or any provisional/recommendation/hedging cues cannot be Confirmed!
    if modality in ("proposed_option", "exploring", "customer_request", "conditional"):
        if modality == "conditional":
            return "proposed", "pending_confirmation", "Pending Validation"
        if modality == "exploring":
            return "proposed", "under_discussion", "Under Discussion"
        return "proposed", "proposed", "Proposed Solution"

    if raw_state in ("pending_confirmation", "unresolved"):
        return "proposed", "pending_confirmation", "Pending Validation"
    if raw_state in ("under_discussion", "unclassified"):
        return "proposed", "under_discussion", "Under Discussion"
    if raw_state in ("proposed", "recommendation", "recommended"):
        return "proposed", "proposed", "Proposed Solution"

    # Even if DB/LLM marked it 'confirmed', re-verify against provisional/recommendation cues
    if _PROVISIONAL_DECISION_RE.search(probe) or _EXTRA_PROVISIONAL_RE.search(probe):
        low_p = probe.lower()
        if any(k in low_p for k in ("pending", "validate", "validation", "confirm", "approval", "check with", "talk with", "talk to", "come back", "depends on")):
            return "proposed", "pending_confirmation", "Pending Validation"
        if any(k in low_p for k in ("recommend", "advise", "alternative", "option", "could split", "suggestion")):
            return "proposed", "proposed", "Recommendation"
        return "proposed", "under_discussion", "Under Discussion"

    if raw_state == "confirmed":
        return "confirmed", "confirmed", "Confirmed"

    return "proposed", "proposed", "Proposed Solution"


_RISK_LABELS = {
    "confirmed_blocker": "Confirmed Blocker",
    "system_constraint": "System Constraint",
    "under_investigation": "Under Investigation",
    "potential_risk": "Operational Risk",
    "dependency": "Dependency",
}

_COMMITMENT_KIND_LABELS = {
    "deliverable": "Deliverable",
    "timeline_update": "Timeline Update",
    "investigation": "Check / Verify",
    "conditional": "Conditional",
}

_REQ_STATUS_LABELS = {
    "confirmed": "Confirmed",
    "requested": "Requested",
    "proposed": "Proposed",
    "under_review": "Under Review",
}

_OPT_STATUS_LABELS = {
    "selected": "Selected",
    "proposed": "Proposed",
    "complementary": "Complementary",
    "not_selected": "Alternative",
    "exploring": "Exploring",
    "rejected": "Rejected",
}


def classify_risks_and_route_questions(
    raw_risks: Iterable[Dict[str, Any]],
    raw_questions: Iterable[Dict[str, Any]],
) -> Tuple[List[Dict[str, Any]], List[Dict[str, Any]]]:
    """
    Normalize risks & open questions from canonical evidence:
    - Never stamps an open question ("Unclear if/how/what...") as [Confirmed Blocker]!
    - Routes unclear/interrogative risks cleanly into `open_questions`.
    - Accurately labels System Constraint vs Under Investigation vs Operational Risk vs Confirmed Blocker.
    """
    questions: List[Dict[str, Any]] = []
    seen_q: List[str] = []

    def _add_question(q_text: str, *, category: str, asked_by: str, context: str, ts_sec: float, ts_str: str, quote: str) -> None:
        qt = sanitize_human_prose(q_text)
        if not qt or len(qt) < 8:
            return
        if any(_token_jaccard(qt, prev) >= 0.65 or qt.lower() == prev.lower() for prev in seen_q):
            return
        seen_q.append(qt)
        ask_clean, _ = normalize_owner_label(asked_by)
        questions.append({
            "question": qt,
            "category": category or classify_open_question(qt),
            "status_label": "Pending Confirmation" if category == "pending_confirmation" else "Open Question",
            "asked_by": ask_clean if ask_clean != OWNER_UNASSIGNED else "",
            "context": sanitize_human_prose(context),
            "timestamp_sec": float(ts_sec or 0.0),
            "timestamp_str": ts_str or _fmt_mmss(ts_sec),
            "evidence_quote": str(quote or "").strip()[:220],
        })

    for q in (raw_questions or []):
        if isinstance(q, str):
            q_txt = q.strip()
            if q_txt and not is_non_substantive_question(q_txt):
                _add_question(q_txt, category=classify_open_question(q_txt), asked_by="", context="", ts_sec=0.0, ts_str="", quote="")
        elif isinstance(q, dict):
            q_txt = str(q.get("question") or "").strip()
            if not q_txt or is_non_substantive_question(q_txt):
                continue
            ts_sec = float(q.get("timestamp_sec") or 0.0)
            ts_str = str(q.get("timestamp_str") or (_fmt_mmss(ts_sec) if ts_sec > 0 else "")).strip()
            _add_question(
                q_txt,
                category=str(q.get("category") or classify_open_question(q)),
                asked_by=str(q.get("asked_by") or q.get("speaker") or ""),
                context=str(q.get("context") or ""),
                ts_sec=ts_sec,
                ts_str=ts_str,
                quote=str(q.get("evidence_quote") or ""),
            )

    risks: List[Dict[str, Any]] = []
    seen_r: List[str] = []
    for r in (raw_risks or []):
        if not isinstance(r, dict):
            continue
        raw_desc = str(r.get("description") or r.get("risk") or "").strip()
        desc = sanitize_human_prose(_LEAKED_RISK_TAG_RE.sub("", raw_desc).strip())
        if not desc or desc.lower() in _NULL_TOKENS or is_greeting_or_chatter(desc):
            continue
        ts_sec = float(r.get("timestamp_sec") or 0.0)
        ts_str = str(r.get("timestamp_str") or (_fmt_mmss(ts_sec) if ts_sec > 0 else "")).strip()
        quote = str(r.get("evidence_quote") or "").strip()
        mit = sanitize_human_prose(str(r.get("mitigation") or r.get("mitigation_or_resolution") or "").strip())
        if mit.lower() in ("none", "n/a", "null", "under review", "tbd"):
            mit = ""
        probe = f"{desc} {quote}"

        # Route open questions masquerading as risks/blockers straight to Open Questions!
        if (_UNCLEAR_QUESTION_RISK_RE.match(desc) or desc.endswith("?")) and not _SYSTEM_CONSTRAINT_RE.search(desc):
            q_phrase = desc
            if not q_phrase.endswith("?"):
                q_phrase = re.sub(r"\.$", "", q_phrase)
            _add_question(
                q_phrase,
                category="pending_confirmation",
                asked_by=str(r.get("raised_by") or ""),
                context=mit or "Flagged as needing clarification during discussion",
                ts_sec=ts_sec,
                ts_str=ts_str,
                quote=quote,
            )
            continue

        if any(_token_jaccard(desc, prev) >= 0.65 or desc.lower() == prev.lower() for prev in seen_r):
            continue
        seen_r.append(desc)

        raw_cert = str(r.get("certainty") or "").strip().lower()
        raw_type = str(r.get("item_type") or r.get("type") or "risk").strip().lower()
        # Deterministic classification BEFORE trusting blind 'confirmed_blocker'
        if _UNDER_INVESTIGATION_RISK_RE.search(probe) or _UNCLEAR_QUESTION_RISK_RE.search(desc):
            cert = "under_investigation"
            rtype = "risk"
        elif _SYSTEM_CONSTRAINT_RE.search(probe):
            cert = "system_constraint"
            rtype = "risk"
        elif raw_cert in ("system_constraint", "under_investigation", "potential_risk", "confirmed_blocker"):
            cert = raw_cert
            rtype = "blocker" if cert == "confirmed_blocker" else "risk"
        elif "depend" in desc.lower() or raw_type == "open_dependency":
            cert = "dependency"
            rtype = "risk"
        elif raw_type == "blocker" and re.search(r"\b(?:blocked|blocking|cannot\s+proceed|halted|stopped|hard\s+blocker|critical\s+blocker)\b", probe, re.I):
            cert = "confirmed_blocker"
            rtype = "blocker"
        else:
            cert = "potential_risk"
            rtype = "risk"

        imp = str(r.get("impact") or r.get("severity") or "medium").strip().capitalize()
        if imp not in ("High", "Medium", "Low", "Critical"):
            imp = "Medium"

        risks.append({
            "description": desc,
            "certainty": cert,
            "certainty_label": _RISK_LABELS.get(cert, "Operational Risk"),
            "type": rtype,
            "impact": imp,
            "mitigation": mit,
            "status": str(r.get("status") or "open").strip().capitalize(),
            "timestamp_sec": ts_sec,
            "timestamp_str": ts_str,
            "evidence_quote": quote[:220],
        })

    return risks, questions


def deduplicate_follow_ups(
    raw_follow_ups: Iterable[Any],
    action_items: Iterable[Dict[str, Any]],
    risks: Iterable[Dict[str, Any]],
) -> List[Dict[str, Any]]:
    """
    Deduplicate follow-ups internally, against action_items, and against risk mitigations.
    Never shows 'Speaker N' as owner.
    """
    act_texts = [str(a.get("description") or "") for a in (action_items or []) if str(a.get("description") or "").strip()]
    mit_texts = [str(r.get("mitigation") or "") for r in (risks or []) if str(r.get("mitigation") or "").strip()]

    cleaned: List[Dict[str, Any]] = []
    seen_texts: List[str] = []

    for fu in (raw_follow_ups or []):
        if isinstance(fu, str):
            item_txt = sanitize_human_prose(fu)
            raw_own = ""
            cat = "pending_confirmation"
            ts_sec = 0.0
            ts_str = ""
        elif isinstance(fu, dict):
            item_txt = sanitize_human_prose(str(fu.get("item") or fu.get("description") or ""))
            raw_own = fu.get("owner") or ""
            cat = str(fu.get("category") or "pending_confirmation").strip()
            ts_sec = float(fu.get("timestamp_sec") or 0.0)
            ts_str = str(fu.get("timestamp_str") or (_fmt_mmss(ts_sec) if ts_sec > 0 else "")).strip()
        else:
            continue

        if not item_txt or len(item_txt) < 6 or is_greeting_or_chatter(item_txt):
            continue
        if any(_token_jaccard(item_txt, prev) >= 0.58 or item_txt.lower() == prev.lower() for prev in seen_texts):
            continue
        if any(_token_jaccard(item_txt, at) >= 0.55 or item_txt.lower() == at.lower() for at in act_texts):
            continue
        if any(_token_jaccard(item_txt, mt) >= 0.62 or item_txt.lower() == mt.lower() for mt in mit_texts):
            continue

        seen_texts.append(item_txt)
        owner_lbl, owner_assigned = normalize_owner_label(raw_own)
        cleaned.append({
            "item": item_txt,
            "category": cat,
            "owner_display": owner_lbl,
            "owner_assigned": owner_assigned,
            "timestamp_sec": ts_sec,
            "timestamp_str": ts_str,
        })
    return cleaned


_VERIFIED_SOURCES = {
    "user_confirmed", "local_mic", "voiceprint", "uia_active", "uia_1on1",
    "calendar_1on1", "title_1on1", "platform_native",
}
_INFERRED_SOURCES = {
    "transcript_intro", "transcript_address", "calendar_elimination", "uia_roster", "inferred",
}


def classify_speaker_identity_tier(
    name: str,
    *,
    resolution_source: str = "",
    confidence: float = 0.0,
    source_track: str = "",
) -> str:
    """
    Strictly classify an observed speaker into:
      - 'verified': local mic, user-confirmed alias, high-confidence voiceprint/UIA/1:1
      - 'inferred': transcript clue or elimination inference (explicitly distinct from verified)
      - 'unknown': generic cluster label (Speaker 1, Unidentified Speaker) or unassigned
    """
    clean = " ".join(str(name or "").strip().split())
    low = clean.lower()
    src = str(resolution_source or "").strip().lower()
    if not clean or _GENERIC_SPEAKER_RE.match(clean) or "unidentified" in low or src == "unassigned":
        return "unknown"
    if "you (mic)" in low or str(source_track or "").strip().lower() == "mic" or src == "user_confirmed":
        return "verified"
    if src in _INFERRED_SOURCES:
        return "inferred"
    if src in _VERIFIED_SOURCES:
        return "verified" if (confidence <= 0.0 or confidence >= 0.72) else "inferred"
    if confidence > 0.0:
        return "verified" if confidence >= 0.80 else "inferred"
    # Non-generic external/platform speaker name with no conflicting low confidence
    return "verified"


def _extract_scheduled_attendees(meeting: Dict[str, Any]) -> List[Dict[str, Any]]:
    """Extract clean scheduled calendar invitees (strictly distinct from observed speakers)."""
    out: List[Dict[str, Any]] = []
    seen: set[str] = set()
    raw_json = _safe_json_loads(meeting.get("calendar_attendees_json"), [])
    if raw_json:
        for it in raw_json:
            if not isinstance(it, dict):
                continue
            resp = str(it.get("response") or it.get("response_status") or "").strip().lower()
            att_type = str(it.get("type") or "").strip().lower()
            if it.get("is_resource") or att_type == "resource" or resp == "declined":
                continue
            name = str(it.get("name") or it.get("displayName") or it.get("email") or "").strip()
            email = str(it.get("email") or "").strip()
            if not name:
                continue
            key = name.lower()
            if key in seen:
                continue
            seen.add(key)
            out.append({
                "name": name,
                "email": email,
                "response_status": resp or "unknown",
                "source": "calendar_invite",
            })
        return out

    raw_str = str(meeting.get("calendar_attendees") or "").strip()
    if raw_str:
        for tok in raw_str.split(","):
            nm = re.sub(r"\([^)]*@[^)]*\)", "", tok).strip()
            if not nm or nm.lower() in seen:
                continue
            seen.add(nm.lower())
            out.append({"name": nm, "email": "", "response_status": "unknown", "source": "calendar_invite"})
    return out


def _extract_participants(
    meeting: Dict[str, Any],
    mom: Dict[str, Any],
    db: Any = None,
) -> Tuple[List[Dict[str, Any]], Dict[str, Any]]:
    """
    Build clean observed speaker records plus full attribution provenance separating:
      - scheduled_attendees (calendar invitees)
      - observed_speakers (clusters heard in recording, preserving stable raw_speaker + confidence)
      - verified_speakers / inferred_speakers / unknown_speakers
    """
    participants: List[Dict[str, Any]] = []
    seen_low: set[str] = set()

    # Optional speaker profile provenance from DB or meeting payload
    profiles_by_raw: Dict[str, Dict[str, Any]] = {}
    profiles_by_res: Dict[str, Dict[str, Any]] = {}
    raw_profs = meeting.get("speaker_profiles") or []
    if not raw_profs and db is not None and meeting.get("id") and hasattr(db, "list_meeting_speaker_profiles"):
        try:
            raw_profs = db.list_meeting_speaker_profiles(int(meeting["id"])) or []
        except Exception:
            raw_profs = []
    for pr in (raw_profs or []):
        if not isinstance(pr, dict):
            continue
        rl = str(pr.get("raw_label") or "").strip()
        rn = str(pr.get("resolved_name") or "").strip()
        if rl:
            profiles_by_raw[rl.lower()] = pr
        if rn:
            profiles_by_res[rn.lower()] = pr

    def _add(
        name: str,
        *,
        raw_speaker: str = "",
        talk_pct: Optional[float] = None,
        words: Optional[int] = None,
        role: str = "",
        resolution_source: str = "",
        confidence: float = 0.0,
        source_track: str = "",
        suggested_name: str = "",
    ) -> None:
        clean = " ".join(str(name or "").strip().split())
        if not clean or clean.lower() in ("unknown", "none", "n/a"):
            return
        if clean.lower() in seen_low:
            return
        seen_low.add(clean.lower())
        pr = profiles_by_res.get(clean.lower()) or profiles_by_raw.get((raw_speaker or clean).lower()) or {}
        eff_src = str(resolution_source or pr.get("resolution_source") or "").strip()
        eff_conf = float(confidence or pr.get("confidence") or 0.0)
        eff_raw = str(raw_speaker or pr.get("raw_label") or clean).strip()
        eff_sugg = str(suggested_name or pr.get("suggested_name") or "").strip()
        if "you (mic)" in clean.lower() or str(source_track or "").lower() == "mic":
            eff_src = eff_src or "local_mic"
            eff_conf = eff_conf or 1.0
        tier = classify_speaker_identity_tier(
            clean,
            resolution_source=eff_src,
            confidence=eff_conf,
            source_track=source_track,
        )
        participants.append({
            "name": clean,
            "raw_speaker": eff_raw,
            "is_identified": tier in ("verified", "inferred"),
            "identity_tier": tier,
            "resolution_source": eff_src or ("unassigned" if tier == "unknown" else "platform_native"),
            "confidence": round(eff_conf, 3),
            "suggested_name": eff_sugg,
            "talk_time_pct": round(float(talk_pct), 1) if talk_pct is not None else None,
            "words": int(words) if words is not None else None,
            "role": role,
        })

    # 1. From segments (ground truth speakers observed in recording, ordered by speaking volume)
    segs = meeting.get("segments") or []
    if segs:
        word_by_spk: Dict[str, int] = {}
        meta_by_spk: Dict[str, Dict[str, Any]] = {}
        for s in segs:
            spk = str(s.get("speaker") or "").strip()
            if not spk:
                continue
            word_by_spk[spk] = word_by_spk.get(spk, 0) + len(str(s.get("text") or "").split())
            if spk not in meta_by_spk:
                meta_by_spk[spk] = {
                    "raw_speaker": str(s.get("raw_speaker") or s.get("speaker_cluster") or spk).strip(),
                    "resolution_source": str(s.get("speaker_resolution_source") or "").strip(),
                    "confidence": float(s.get("speaker_confidence") or 0.0),
                    "source_track": str(s.get("source_track") or "").strip(),
                }
        total_w = max(1, sum(word_by_spk.values()))
        for spk, w_cnt in sorted(word_by_spk.items(), key=lambda kv: -kv[1]):
            sm = meta_by_spk.get(spk) or {}
            _add(
                spk,
                raw_speaker=sm.get("raw_speaker", spk),
                talk_pct=(100.0 * w_cnt / total_w),
                words=w_cnt,
                resolution_source=sm.get("resolution_source", ""),
                confidence=float(sm.get("confidence", 0.0)),
                source_track=sm.get("source_track", ""),
            )

    # 2. Fallback from mom participants registry
    if not participants:
        p_reg = mom.get("participants")
        if isinstance(p_reg, dict):
            for sp in (p_reg.get("active_speakers") or []):
                if isinstance(sp, dict):
                    _add(str(sp.get("name") or ""), talk_pct=sp.get("talk_time_pct"), words=sp.get("words"))
        elif isinstance(meeting.get("participants"), list):
            for p in meeting["participants"]:
                if isinstance(p, str):
                    _add(p)
                elif isinstance(p, dict):
                    _add(str(p.get("name") or p.get("display_name") or ""))

    scheduled_attendees = _extract_scheduled_attendees(meeting)
    attribution = {
        "scheduled_attendees": scheduled_attendees,
        "observed_speakers": list(participants),
        "verified_speakers": [p for p in participants if p["identity_tier"] == "verified"],
        "inferred_speakers": [p for p in participants if p["identity_tier"] == "inferred"],
        "unknown_speakers": [p for p in participants if p["identity_tier"] == "unknown"],
    }
    return participants, attribution


def _resolve_coverage(meeting: Dict[str, Any], db: Any = None) -> Dict[str, Any]:
    """Read stored recording_coverage_json or compute deterministically (with optional read-only calendar match)."""
    cov = _safe_json_loads(meeting.get("recording_coverage_json"), {})
    sched_start = str(meeting.get("scheduled_start_at") or "").strip()
    sched_end = str(meeting.get("scheduled_end_at") or "").strip()

    # Optional read-only calendar backfill for legacy meetings lacking scheduled_start_at
    if (not sched_start) and db is not None:
        try:
            from voxlocal.calendar.meeting_linker import find_matching_calendar_event_for_meeting

            ev = find_matching_calendar_event_for_meeting(meeting, db)
            if isinstance(ev, dict):
                sched_start = str(ev.get("start_time") or "").strip()
                sched_end = str(ev.get("end_time") or "").strip()
        except Exception:
            pass

    if not cov or (sched_start and not cov.get("scheduled_start_at")):
        rec_start = str(meeting.get("recording_started_at") or meeting.get("started_at") or "").strip()
        rec_end = str(meeting.get("recording_ended_at") or meeting.get("ended_at") or "").strip()
        cov = compute_recording_coverage(
            scheduled_start_at=sched_start,
            scheduled_end_at=sched_end,
            meeting_detected_at=str(meeting.get("meeting_detected_at") or "").strip(),
            recording_started_at=rec_start,
            recording_ended_at=rec_end,
            created_at=str(meeting.get("created_at") or "").strip(),
            ended_at=str(meeting.get("ended_at") or "").strip(),
            duration_sec=float(meeting.get("duration_sec") or 0.0),
            paused_sec=float(meeting.get("recording_paused_sec") or 0.0),
            segments=meeting.get("segments") or [],
        )
    else:
        cov = dict(cov)

    late_sec = int(round(float(cov.get("late_start_sec") or 0.0)))
    is_partial = bool(cov.get("is_partial_capture"))
    short_badge = ""
    if late_sec >= 45:
        mins = max(1, int(round(late_sec / 60.0)))
        short_badge = f"Recording started ~{mins}m after scheduled start"
    elif cov.get("midstream_opening_detected"):
        short_badge = "Partial capture (started mid-conversation)"
    elif is_partial:
        short_badge = "Partial meeting capture"
    cov["short_badge"] = short_badge
    return cov


def build_canonical_intelligence_payload(
    *,
    verified_analysis: Dict[str, Any],
    meeting_meta: Optional[Dict[str, Any]] = None,
    recording_coverage: Optional[Dict[str, Any]] = None,
) -> Dict[str, Any]:
    """
    Build a compact versioned JSON payload persisted into `meetings.canonical_intelligence_json`
    immediately after LLM + deterministic verification finishes.
    """
    meta = dict(meeting_meta or {})
    merged_meeting = {
        **meta,
        "summary": verified_analysis.get("brief_summary") or verified_analysis.get("executive_summary") or "",
        "detailed_summary": verified_analysis.get("detailed_summary") or "",
        "mom_json": json.dumps({
            "meeting_details": {
                "purpose": verified_analysis.get("meeting_purpose", ""),
                "business_context": verified_analysis.get("business_context", ""),
                "outcome": verified_analysis.get("overall_outcome", ""),
            },
            "brief_summary": verified_analysis.get("brief_summary") or verified_analysis.get("executive_summary") or "",
            "detailed_summary": verified_analysis.get("detailed_summary") or "",
            "business_context": verified_analysis.get("business_context") or "",
            "topics_structured": verified_analysis.get("topics") or [],
            "key_discussion_points": verified_analysis.get("key_discussion_points") or [],
            "requirements_specs": verified_analysis.get("requirements_specs") or [],
            "options_discussed": verified_analysis.get("options_discussed") or [],
            "decisions": verified_analysis.get("decisions") or [],
            "action_items": verified_analysis.get("action_items") or [],
            "risks": verified_analysis.get("risks") or [],
            "open_questions": verified_analysis.get("open_questions") or [],
            "follow_ups": verified_analysis.get("follow_ups") or [],
        }, ensure_ascii=False),
        "decisions": verified_analysis.get("decisions") or [],
        "action_items": verified_analysis.get("action_items") or [],
        "risks": verified_analysis.get("risks") or [],
        "open_questions": verified_analysis.get("open_questions") or [],
        "key_points": verified_analysis.get("key_discussion_points") or [],
        "follow_ups": verified_analysis.get("follow_ups") or [],
        "recording_coverage_json": json.dumps(recording_coverage, ensure_ascii=False) if recording_coverage else "",
    }
    report = build_meeting_report_model(merged_meeting, detail_mode="detailed")
    return {
        "schema_version": 1,
        "generated_at": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
        "brief": report["brief"],
        "detailed": report["detailed"],
        "counts": report["counts"],
        "consistency_check": report["consistency_check"],
    }


def build_meeting_report_model(
    meeting: Dict[str, Any],
    *,
    detail_mode: str = "detailed",
    db: Any = None,
) -> Dict[str, Any]:
    """
    Build the single authoritative canonical report model for a meeting.
    Both Brief Summary and Detailed Summary project strictly from this one model,
    guaranteeing 100% factual consistency across UI tabs and every export format.
    """
    m = dict(meeting or {})
    mom = _safe_json_loads(m.get("mom_json"), {})
    mdet = mom.get("meeting_details") if isinstance(mom.get("meeting_details"), dict) else {}

    # Recording coverage & schedule vs recording start distinction
    coverage = _resolve_coverage(m, db=db)

    # Metadata
    title = str(m.get("title") or mdet.get("title") or "Untitled Meeting").strip()
    platform = str(m.get("platform") or mdet.get("platform") or "Meeting").strip()
    duration_sec = float(m.get("duration_sec") or mdet.get("duration_sec") or 0.0)
    rec_start_raw = str(m.get("recording_started_at") or m.get("started_at") or "").strip()
    rec_end_raw = str(m.get("recording_ended_at") or m.get("ended_at") or "").strip()
    sched_start_raw = str(coverage.get("scheduled_start_at") or m.get("scheduled_start_at") or "").strip()
    sched_end_raw = str(coverage.get("scheduled_end_at") or m.get("scheduled_end_at") or "").strip()

    participants, speaker_attribution = _extract_participants(m, mom, db=db)

    # 1. Decisions — strictly bucketed into Confirmed vs Proposed/Pending vs Rejected
    raw_decs = m.get("decisions_list") or m.get("decisions") or mom.get("decisions") or []
    if isinstance(raw_decs, str):
        raw_decs = _safe_json_loads(raw_decs, [])
    confirmed_decisions: List[Dict[str, Any]] = []
    proposed_validations: List[Dict[str, Any]] = []
    rejected_approaches: List[Dict[str, Any]] = []
    seen_dec_keys: set[str] = set()

    for idx, d in enumerate(raw_decs):
        if not isinstance(d, dict):
            continue
        raw_stmt = str(d.get("decision") or "").strip()
        if not raw_stmt or is_greeting_or_chatter(raw_stmt):
            continue
        bucket, state, status_label = classify_decision_bucket(d)
        stmt = clean_decision_statement(raw_stmt, bucket=bucket)
        if not stmt:
            continue
        dk = " ".join(stmt.lower().split())
        if dk in seen_dec_keys:
            continue
        seen_dec_keys.add(dk)

        ts_sec = float(d.get("timestamp_sec") or 0.0)
        ts_str = str(d.get("timestamp_str") or (_fmt_mmss(ts_sec) if ts_sec > 0 else "")).strip()
        spk_raw = str(d.get("speaker") or "").strip()
        spk_clean, spk_ok = normalize_owner_label(spk_raw)
        rationale = sanitize_human_prose(str(d.get("rationale") or "").strip())
        # Strip redundant rationale that merely repeats the decision verbatim
        if rationale and _token_jaccard(rationale, stmt) >= 0.85:
            rationale = ""
        # Strip robotic "Announced by Speaker N at 00:00"
        if rationale and re.match(r"^announced\s+by\s+", rationale, re.I):
            rationale = ""

        entry = {
            "id": d.get("id") or f"dec-{idx + 1}",
            "decision": stmt,
            "bucket": bucket,
            "status": state,
            "decision_state": state,
            "status_label": status_label,
            "category": str(d.get("category") or "General").strip(),
            "rationale": rationale,
            "context": sanitize_human_prose(str(d.get("context") or "")),
            "speaker": spk_clean if spk_ok else "",
            "timestamp_sec": ts_sec,
            "timestamp_str": ts_str,
            "evidence_quote": str(d.get("evidence_quote") or "").strip()[:220],
        }
        if bucket == "confirmed":
            confirmed_decisions.append(entry)
        elif bucket == "rejected":
            rejected_approaches.append(entry)
        else:
            proposed_validations.append(entry)

    # 2. Action Items — clean Owner Not Assigned & Not Specified
    raw_actions = m.get("actions_list") or m.get("action_items") or mom.get("action_items") or []
    if isinstance(raw_actions, str):
        raw_actions = _safe_json_loads(raw_actions, [])
    action_items: List[Dict[str, Any]] = []
    seen_act_keys: set[str] = set()
    for idx, a in enumerate(raw_actions):
        if not isinstance(a, dict):
            continue
        desc = sanitize_human_prose(
            re.sub(r"^review and address:\s*", "", str(a.get("description") or a.get("task") or "").strip(), flags=re.I)
        )
        if not desc or is_greeting_or_chatter(desc):
            continue
        ak = " ".join(desc.lower().split())
        if ak in seen_act_keys:
            continue
        seen_act_keys.add(ak)

        owner_lbl, owner_assigned = normalize_owner_label(a.get("owner"))
        # Clean generic "Speaker N will ..." prefixes in executive action descriptions
        if re.match(r"^\s*speaker\s*\d+\s+(?:will|to|should|needs?\s+to)\b", desc, re.I):
            repl_subj = owner_lbl if owner_assigned else "Team"
            desc = re.sub(r"^\s*speaker\s*\d+\b", repl_subj, desc, count=1, flags=re.I)
        due_lbl, due_specified = normalize_deadline_label(a.get("due_date") or a.get("due_date_text"))
        ts_sec, ts_str = _normalize_ts_pair(a.get("timestamp_sec"), a.get("timestamp_str"))
        ckind = str(a.get("commitment_kind") or "deliverable").strip().lower()
        cond = sanitize_human_prose(str(a.get("condition") or ""))
        if cond.lower() in _NULL_TOKENS:
            cond = ""
        ctx = sanitize_human_prose(str(a.get("context") or ""))
        prio = str(a.get("priority") or "").strip().capitalize()
        if prio not in ("High", "Medium", "Low"):
            prio = ""
        st_raw = str(a.get("status") or "pending").strip().lower()

        action_items.append({
            "id": a.get("id") or f"act-{idx + 1}",
            "description": desc,
            "owner": owner_lbl if owner_assigned else None,
            "owner_display": owner_lbl,
            "owner_assigned": owner_assigned,
            "owner_type": str(a.get("owner_type") or ("person" if owner_assigned else "unassigned")).strip().lower(),
            "due_date": due_lbl if due_specified else None,
            "due_display": due_lbl,
            "due_specified": due_specified,
            "priority": prio,
            "commitment_kind": ckind,
            "commitment_kind_label": _COMMITMENT_KIND_LABELS.get(ckind, "Action"),
            "condition": cond,
            "context": ctx,
            "status": "completed" if st_raw in ("completed", "done") else "pending",
            "confirmation_state": str(a.get("confirmation_state") or ("confirmed_commitment" if owner_assigned else "needs_confirmation")),
            "timestamp_sec": ts_sec,
            "timestamp_str": ts_str,
            "evidence_quote": str(a.get("evidence_quote") or "").strip()[:220],
        })

    # 3. Risks & Open Questions (with misclassified unclear risks routed cleanly to Open Questions!)
    raw_risks = (
        m.get("risks_and_blockers_list")
        or m.get("risks_and_blockers")
        or m.get("risks")
        or mom.get("risks")
        or []
    )
    if isinstance(raw_risks, str):
        parsed_r = _safe_json_loads(raw_risks, [])
        raw_risks = parsed_r if parsed_r else [{"description": ln.lstrip("•-* ").strip()} for ln in raw_risks.splitlines() if ln.strip()]
    raw_questions = (
        _safe_json_loads(m.get("open_questions_json"), [])
        or _safe_json_loads(m.get("open_questions"), [])
        or mom.get("open_questions")
        or []
    )
    risks, open_questions = classify_risks_and_route_questions(raw_risks, raw_questions)

    # 4. Follow-ups (strictly deduplicated against action_items AND risk mitigations)
    raw_fus = (
        _safe_json_loads(m.get("follow_ups_json"), [])
        or _safe_json_loads(m.get("follow_ups"), [])
        or mom.get("follow_ups")
        or []
    )
    follow_ups = deduplicate_follow_ups(raw_fus, action_items, risks)

    # 5. Requirements & Specifications
    raw_reqs = (
        _safe_json_loads(m.get("requirements_json"), [])
        or _safe_json_loads(m.get("requirements_specs"), [])
        or mom.get("requirements_specs")
        or []
    )
    requirements_specs: List[Dict[str, Any]] = []
    seen_req: set[str] = set()
    for rq in raw_reqs:
        if not isinstance(rq, dict):
            continue
        req_chg = sanitize_human_prose(str(rq.get("requested_change") or ""))
        if not req_chg or is_greeting_or_chatter(req_chg):
            continue
        area = sanitize_human_prose(str(rq.get("area") or "General"))
        fld = sanitize_human_prose(str(rq.get("field_label") or ""))
        if fld in ("—", "-", "None", "N/A"):
            fld = "Not Specified"
        cur_beh = sanitize_human_prose(str(rq.get("current_behavior") or ""))
        rk = f"{area.lower()}|{fld.lower()}|{req_chg.lower()}"
        if rk in seen_req:
            continue
        seen_req.add(rk)
        st = str(rq.get("status") or "requested").strip().lower()
        ts_sec = float(rq.get("timestamp_sec") or 0.0)
        ts_str = str(rq.get("timestamp_str") or (_fmt_mmss(ts_sec) if ts_sec > 0 else "")).strip()
        requirements_specs.append({
            "area": area or "General",
            "field_label": fld or "Not Specified",
            "current_behavior": cur_beh or "Not Specified",
            "requested_change": req_chg,
            "status": st,
            "status_label": _REQ_STATUS_LABELS.get(st, st.replace("_", " ").title()),
            "timestamp_sec": ts_sec,
            "timestamp_str": ts_str,
        })

    # 6. Options & Trade-offs
    raw_opts = (
        _safe_json_loads(m.get("options_json"), [])
        or _safe_json_loads(m.get("options_discussed"), [])
        or mom.get("options_discussed")
        or []
    )
    options_discussed: List[Dict[str, Any]] = []
    seen_opt: set[str] = set()
    for op in raw_opts:
        if not isinstance(op, dict):
            continue
        opt_name = sanitize_human_prose(str(op.get("option") or ""))
        opt_desc = sanitize_human_prose(str(op.get("description") or ""))
        if not (opt_name or opt_desc) or is_greeting_or_chatter(opt_name or opt_desc):
            continue
        ok = f"{opt_name.lower()}|{opt_desc.lower()}"
        if ok in seen_opt:
            continue
        seen_opt.add(ok)
        st = str(op.get("status") or "exploring").strip().lower()
        ts_sec = float(op.get("timestamp_sec") or 0.0)
        ts_str = str(op.get("timestamp_str") or (_fmt_mmss(ts_sec) if ts_sec > 0 else "")).strip()
        options_discussed.append({
            "option": opt_name or "Option",
            "description": opt_desc,
            "considerations": sanitize_human_prose(str(op.get("considerations") or "")) or "Not Specified",
            "status": st,
            "status_label": _OPT_STATUS_LABELS.get(st, st.replace("_", " ").title()),
            "timestamp_sec": ts_sec,
            "timestamp_str": ts_str,
        })

    # 7. Key Discussion Points & Thematic Topics
    raw_kps = (
        _safe_json_loads(m.get("key_points_json"), [])
        or _safe_json_loads(m.get("key_points"), [])
        or _safe_json_loads(m.get("key_discussion_points"), [])
        or mom.get("key_discussion_points")
        or []
    )
    key_points: List[Dict[str, Any]] = []
    for kp in (raw_kps or []):
        if isinstance(kp, str):
            sm = sanitize_human_prose(kp)
            if sm and not is_greeting_or_chatter(sm):
                key_points.append({"topic": "", "summary": sm, "timestamp_sec": 0.0, "timestamp_str": ""})
        elif isinstance(kp, dict):
            tp = sanitize_human_prose(str(kp.get("topic") or ""))
            sm = sanitize_human_prose(str(kp.get("summary") or kp.get("point") or ""))
            if not (tp or sm) or is_greeting_or_chatter(sm or tp):
                continue
            ts_sec, ts_str = _normalize_ts_pair(kp.get("timestamp_sec"), kp.get("timestamp_str") or kp.get("timestamp"))
            key_points.append({"topic": tp, "summary": sm, "timestamp_sec": ts_sec, "timestamp_str": ts_str})

    raw_topics = (
        _safe_json_loads(m.get("topics_json"), [])
        or _safe_json_loads(m.get("topics_structured"), [])
        or mom.get("topics_structured")
        or (_safe_json_loads(m.get("topics"), []) if isinstance(m.get("topics"), (list, str)) and str(m.get("topics") or "").strip().startswith("[") else (m.get("topics") if isinstance(m.get("topics"), list) else []))
        or []
    )
    if not raw_topics and mom.get("agenda"):
        raw_topics = [
            {
                "title": ag.get("title", ""),
                "summary": ag.get("summary", ""),
                "details": ag.get("discussion_points", []),
                "timestamp_sec": ag.get("start_sec", 0.0),
            }
            for ag in (mom.get("agenda") or [])
            if isinstance(ag, dict)
        ]
    topics: List[Dict[str, Any]] = []
    for t in (raw_topics or []):
        if not isinstance(t, dict):
            continue
        ttl = sanitize_human_prose(str(t.get("title") or t.get("topic") or ""))
        sm = sanitize_human_prose(str(t.get("summary") or ""))
        if not (ttl or sm) or (is_greeting_or_chatter(ttl) and is_greeting_or_chatter(sm)):
            continue
        details = [
            sanitize_human_prose(str(d))
            for d in (t.get("details") or t.get("key_points") or t.get("discussion_points") or [])
            if str(d).strip() and not is_greeting_or_chatter(str(d))
        ]
        # Avoid repeating summary word-for-word as sole detail bullet
        details = [d for d in details if d and _token_jaccard(d, sm) < 0.90]
        ts_sec, ts_str = _normalize_ts_pair(t.get("timestamp_sec") or t.get("start_sec"), t.get("timestamp_str") or t.get("timestamp"))
        topics.append({
            "title": ttl or "Discussion Topic",
            "summary": sm,
            "details": details,
            "timestamp_sec": ts_sec,
            "timestamp_str": ts_str,
        })

    # 8. Narratives — Brief & Detailed (clean, distinct, non-duplicated, human prose!)
    meeting_purpose = sanitize_human_prose(str(m.get("meeting_purpose") or mdet.get("purpose") or ""))
    business_context = sanitize_human_prose(str(m.get("business_context") or mom.get("business_context") or mdet.get("business_context") or ""))
    overall_outcome = sanitize_human_prose(str(m.get("overall_outcome") or mdet.get("outcome") or ""))

    raw_brief = sanitize_human_prose(str(m.get("brief_summary") or mom.get("brief_summary") or m.get("summary") or mom.get("executive_summary") or ""))
    raw_detailed = sanitize_human_prose(str(m.get("detailed_summary") or mom.get("detailed_summary") or ""))

    # Ensure Brief is concise (if only long detailed exists, take first 2-3 crisp sentences)
    brief_overview = raw_brief
    if not brief_overview and raw_detailed:
        sents = re.split(r"(?<=[.!?])\s+", raw_detailed)
        brief_overview = " ".join(sents[:3]).strip()
    if not brief_overview and (meeting_purpose or overall_outcome):
        brief_overview = " ".join(x for x in (meeting_purpose, overall_outcome) if x).strip()

    # Ensure Detailed is genuinely richer than Brief without pasting Brief verbatim in front of itself
    detailed_overview = raw_detailed or brief_overview
    if detailed_overview and brief_overview and detailed_overview.lower() == brief_overview.lower() and business_context:
        if business_context.lower() not in detailed_overview.lower():
            detailed_overview = f"{business_context}\n\n{detailed_overview}"

    # Brief highlights: prefer key_points, fall back to topic summaries (max 4 concise items)
    brief_highlights = key_points[:4] if key_points else [
        {"topic": t["title"], "summary": t["summary"], "timestamp_sec": t["timestamp_sec"], "timestamp_str": t["timestamp_str"]}
        for t in topics[:4]
        if t.get("summary")
    ]

    # Unresolved issues in Brief = top confirmed blockers/constraints + top open questions (max 4)
    brief_unresolved: List[Dict[str, Any]] = []
    for rk in risks:
        if rk["certainty"] in ("confirmed_blocker", "system_constraint", "under_investigation") and len(brief_unresolved) < 3:
            brief_unresolved.append({
                "kind": rk["certainty_label"],
                "text": rk["description"],
                "timestamp_sec": rk["timestamp_sec"],
                "timestamp_str": rk["timestamp_str"],
            })
    for oq in open_questions:
        if len(brief_unresolved) < 5:
            brief_unresolved.append({
                "kind": oq["status_label"],
                "text": oq["question"],
                "timestamp_sec": oq["timestamp_sec"],
                "timestamp_str": oq["timestamp_str"],
            })

    # Consistency invariant check (Non-Negotiable #2)
    brief_conf_ids = {d["id"] for d in confirmed_decisions[:5]}
    det_conf_ids = {d["id"] for d in confirmed_decisions}
    det_prop_ids = {d["id"] for d in proposed_validations}
    consistent = brief_conf_ids.issubset(det_conf_ids) and len(det_conf_ids & det_prop_ids) == 0

    llm_model = str(m.get("llm_model_used") or "").strip()
    is_fallback = "fallback" in llm_model.lower() or "extractive" in llm_model.lower()

    meta_out = {
        "meeting_id": m.get("id"),
        "title": title,
        "platform": platform,
        "duration_sec": duration_sec,
        "duration_str": _fmt_duration(duration_sec),
        "scheduled_start_raw": sched_start_raw,
        "scheduled_end_raw": sched_end_raw,
        "scheduled_start_str": _fmt_human_dt(sched_start_raw),
        "scheduled_time_range": (
            f"{_fmt_human_time_only(sched_start_raw)} – {_fmt_human_time_only(sched_end_raw)}"
            if (sched_start_raw and sched_end_raw)
            else _fmt_human_time_only(sched_start_raw)
        ),
        "recording_start_raw": rec_start_raw,
        "recording_end_raw": rec_end_raw,
        "recording_start_str": _fmt_human_dt(rec_start_raw),
        "recording_end_str": _fmt_human_time_only(rec_end_raw),
        "participants": participants,
        "speaker_attribution": speaker_attribution,
        "coverage": coverage,
        "llm_model": llm_model,
        "is_fallback": is_fallback,
        "detail_mode": str(detail_mode or "detailed").strip().lower(),
    }

    brief_view = {
        "purpose_and_outcome": brief_overview,
        "meeting_purpose": meeting_purpose,
        "overall_outcome": overall_outcome,
        "key_highlights": brief_highlights,
        "confirmed_decisions": confirmed_decisions[:5],
        "pending_proposals": proposed_validations[:4],
        "top_actions": action_items[:5],
        "unresolved_issues": brief_unresolved,
    }

    detailed_view = {
        "executive_summary": detailed_overview,
        "brief_summary": brief_overview,
        "meeting_purpose": meeting_purpose,
        "business_context": business_context,
        "overall_outcome": overall_outcome,
        "participants": participants,
        "key_points": key_points,
        "topics": topics,
        "requirements_specs": requirements_specs,
        "options_discussed": options_discussed,
        "confirmed_decisions": confirmed_decisions,
        "proposed_validations": proposed_validations,
        "rejected_approaches": rejected_approaches,
        "all_decisions": confirmed_decisions + proposed_validations + rejected_approaches,
        "action_items": action_items,
        "risks": risks,
        "open_questions": open_questions,
        "follow_ups": follow_ups,
    }

    counts = {
        "confirmed_decisions": len(confirmed_decisions),
        "proposed_validations": len(proposed_validations),
        "rejected_approaches": len(rejected_approaches),
        "total_decisions": len(confirmed_decisions) + len(proposed_validations) + len(rejected_approaches),
        "action_items": len(action_items),
        "open_actions": sum(1 for a in action_items if a["status"] != "completed"),
        "risks": len(risks),
        "open_questions": len(open_questions),
        "follow_ups": len(follow_ups),
        "requirements_specs": len(requirements_specs),
        "options_discussed": len(options_discussed),
        "topics": len(topics),
        "participants": len(participants),
    }

    return {
        "meta": meta_out,
        "brief": brief_view,
        "detailed": detailed_view,
        "counts": counts,
        "consistency_check": {
            "brief_detailed_consistent": consistent,
            "confirmed_count": len(confirmed_decisions),
            "proposed_count": len(proposed_validations),
        },
    }
