"""
VOX v2.2 Typed Schemas & Deterministic Evidence Verification Stage.

Separates two orthogonal concerns:
1. Structural compliance via strict JSON Schemas for llama.cpp constrained decoding.
2. Semantic accuracy & grounding verification against actual transcript segments:
   - Aligns every claim's timestamp to the best matching transcript segment.
   - Filters non-substantive Open Questions (greetings, intros/context statements,
     conversational repairs, and questions already answered in-meeting).
   - Guards Action Item owners (explicit single-owner commitments vs 'Owner needed';
     never infers organizer/last speaker; resolves spoke & calendar deadlines).
   - Guards Decision status fidelity (proposed / pending_confirmation vs confirmed).
   - Enforces atomic Risks & Blockers without leaked 'RISKImpact:' labels.
"""

from __future__ import annotations

import re
from datetime import datetime, timedelta
from typing import Any, Dict, Iterable, List, Optional, Tuple


_STOPWORDS = {
    "a", "an", "and", "are", "as", "at", "be", "been", "by", "can", "could", "did",
    "do", "does", "for", "from", "had", "has", "have", "he", "her", "here", "hi",
    "him", "his", "how", "i", "if", "in", "into", "is", "it", "its", "just", "let",
    "may", "me", "might", "more", "must", "my", "no", "not", "now", "of", "on", "or",
    "our", "out", "please", "shall", "she", "should", "so", "some", "that", "the",
    "their", "them", "then", "there", "these", "they", "this", "those", "to", "too",
    "up", "us", "was", "we", "were", "what", "when", "where", "which", "who", "why",
    "will", "with", "would", "you", "your",
}

_NULL_TOKENS = {
    "", "none", "null", "n/a", "na", "unknown", "unassigned", "not specified",
    "owner unknown", "owner needed", "tbd", "no due date", "to be confirmed",
}

_GREETING_OR_REPAIR_RE = re.compile(
    r"^(?:hi|hello|hey|good\s+(?:morning|afternoon|evening)|how\s+are\s+you|"
    r"how\s+is\s+it\s+going|are\s+you\s+doing|sorry[,\s]+can\s+you\s+repeat|"
    r"can\s+you\s+repeat|pardon|come\s+again|did\s+you\s+say|can\s+you\s+hear\s+me|"
    r"am\s+i\s+audible|thank\s+you|thanks|bye)\b",
    re.IGNORECASE,
)

_PENDING_CONFIRMATION_RE = re.compile(
    r"\b(?:need\s+\w+\s+to\s+confirm|needs?\s+(?:to\s+be\s+)?confirm(?:ed|ation)|"
    r"pending\s+(?:confirmation|approval|finance|customer|review|list|sign[- ]?off)|"
    r"until\s+.+\s+is\s+confirmed|whether\s+.+\s+is\s+required|"
    r"subject\s+to\s+(?:sample\s+)?validation|owner\s+to\s+be\s+confirmed|"
    r"unresolved|still\s+need|must\s+be\s+resolved\s+before)\b",
    re.IGNORECASE,
)

_CONTEXT_STATEMENT_RE = re.compile(
    r"^(?:for\s+context|today'?s\s+meeting\s+is\s+about|we\s+are\s+currently|"
    r"note\s+that|fyi|just\s+to\s+clarify|as\s+background)\b",
    re.IGNORECASE,
)

_PROVISIONAL_DECISION_RE = re.compile(
    r"\b(?:propose|proposed|tentative|for\s+the\s+pilot|validate\s+(?:that\s+)?with|"
    r"subject\s+to|pending\s+validation|pending\s+confirmation|pending\s+approval|"
    r"until\s+.+\s+is\s+confirmed|before\s+changing\s+anything|draft|"
    r"thinking\s+(?:of|about)|considering|explore|exploring|option(?:s)?\s+(?:is|are|would|to)|"
    r"could\s+we|maybe\s+we|might\s+(?:be|want|need|switch|use|try|work)|"
    r"check\s+with|discuss\s+(?:this\s+)?with|get\s+back\s+(?:to\s+you|on\s+that)|"
    r"depends\s+on|if\s+we\s+decide|whether\s+to|look\s+into|looking\s+into|"
    r"evaluate|evaluating|see\s+if\s+(?:we\s+can|it\s+is|that\s+works)|"
    r"check\s+if\s+(?:we\s+can|it\s+is|that)|not\s+(?:yet\s+)?final(?:ized)?|"
    r"still\s+open|to\s+be\s+decided|yet\s+to\s+decide|we\s+could\s+(?:try|switch|use|explore|split)|"
    r"possible\s+alternative|advise\s+against|not\s+recommended|recommend(?:ed|ing|ation)?|"
    r"talk\s+(?:with|to)\s+(?:the\s+)?(?:team|them|management|leadership|internally)|"
    r"i\s+think\s+we\s+can|revisit|come\s+back\s+to\s+you|confirm\s+(?:if|whether)|"
    r"workable|suggestion|suggested)\b",
    re.IGNORECASE,
)

_TIMELINE_UPDATE_RE = re.compile(
    r"\b(?:timeline|eta|estimate|estimated\s+date|delivery\s+date\s+update|"
    r"share\s+(?:the\s+|a\s+)?timeline|confirm\s+(?:the\s+|a\s+)?timeline|"
    r"provide\s+(?:the\s+|a\s+)?timeline|give\s+(?:you\s+)?(?:a\s+|the\s+)?timeline|"
    r"get\s+back\s+(?:to\s+you\s+)?(?:with\s+(?:a\s+|the\s+)?(?:timeline|date|update|estimate))|"
    r"let\s+you\s+know\s+(?:when|how\s+long|the\s+timeline))\b",
    re.IGNORECASE,
)

_INVESTIGATION_ACTION_RE = re.compile(
    r"\b(?:investigate|check\s+(?:if|whether|with)|explore|verify\s+(?:if|whether)|"
    r"confirm\s+(?:if|whether)|look\s+into|find\s+out|test\s+(?:if|whether)|"
    r"see\s+if|evaluate|assess\s+(?:if|whether|feasibility)|review\s+feasibility)\b",
    re.IGNORECASE,
)

_CONDITIONAL_ACTION_RE = re.compile(
    r"\b(?:if\s+(?:we|they|you|the\s+customer)\s+(?:decide|confirm|approve|go\s+with|want)|"
    r"once\s+(?:approved|confirmed|finalized|decided)|"
    r"after\s+(?:confirming|approval|finalizing|deciding)|"
    r"pending\s+(?:approval|confirmation|decision|sign[- ]?off)|"
    r"depending\s+on|subject\s+to)\b",
    re.IGNORECASE,
)

_UNDER_INVESTIGATION_RISK_RE = re.compile(
    r"\b(?:investigate|check\s+(?:if|whether)|see\s+if|explore\s+(?:if|whether)|"
    r"verify\s+(?:if|whether)|confirm\s+(?:if|whether)|not\s+sure\s+(?:if|whether|how|what)|"
    r"need(?:s)?\s+to\s+(?:check|verify|investigate|confirm)|under\s+investigation|"
    r"needs?\s+investigation|to\s+be\s+checked|unclear\s+(?:if|whether|how|what|who|when|why)|"
    r"unsure\s+(?:if|whether|how|what)|unknown\s+(?:if|whether|how|what)|need(?:s)?\s+clarity\s+on)\b",
    re.IGNORECASE,
)

_SYSTEM_CONSTRAINT_RE = re.compile(
    r"\b(?:cannot|can'?t|does\s+not\s+(?:support|allow)|doesn'?t\s+(?:support|allow)|not\s+supported|"
    r"won'?t\s+allow|will\s+not\s+allow|prevents?|disallows?|duplicate|cannot\s+repeat|"
    r"character\s+limit|max(?:imum)?\s+(?:length|characters)|fixed\s+format|"
    r"auto[- ]?generated|not\s+editable|read[- ]?only|hardcoded|restrict(?:s|ed|ion)?|"
    r"system\s+limitation|platform\s+limitation|technical\s+limitation|"
    r"limitation\s+in|constraint|cannot\s+be\s+(?:changed|edited|modified|duplicated))\b",
    re.IGNORECASE,
)

_UNCLEAR_RISK_TO_QUESTION_RE = re.compile(
    r"^(?:unclear\s+(?:if|whether|how|what|who|when|why)|unsure\s+(?:if|whether|how|what)|"
    r"not\s+sure\s+(?:if|whether|how|what)|unknown\s+(?:if|whether|how|what)|"
    r"need(?:s)?\s+clarity\s+on)",
    re.IGNORECASE,
)

_EXPLICIT_REJECTION_RE = re.compile(
    r"\b(?:reject(?:ed|ing)?|won'?t\s+(?:use|do|adopt|work|go\s+with)|"
    r"will\s+not\s+(?:use|do|adopt|work)|don'?t\s+want|do\s+not\s+want|"
    r"rule(?:d)?\s+out|not\s+using|not\s+doing|not\s+adopting|not\s+going\s+with|"
    r"advise\s+against|against\s+(?:putting|using|adding)|drop(?:ped|ping)?|"
    r"discard(?:ed)?|never\s+use|exclude|remove\s+it|can'?t\s+do\s+that|no\s+longer\s+us(?:e|ing))\b",
    re.IGNORECASE,
)

_COMPLEMENTARY_CAPABILITY_RE = re.compile(
    r"\b(?:as\s+well|also\s+(?:end\s+up|do|use|have|allow|support|work)|"
    r"can\s+also|could\s+also|in\s+conjunction|both\s+(?:levels|options|ways)?|"
    r"totally\s+fine|useful|available|alternate\s+fields?|coming\s+up|"
    r"alongside|complementary|in\s+addition|custom\s+fields?\s+(?:on|for|that\s+you\s+want)|"
    r"lab\s+dip\s+approval|product\s+level\s+as\s+well)\b",
    re.IGNORECASE,
)

_DEFERRAL_PUSHBACK_RE = re.compile(
    r"\b(?:talk\s+(?:with|to)\s+(?:the\s+)?(?:team|them|management|internally)|"
    r"check\s+(?:with|how|if|whether)|come\s+back\s+to\s+you|get\s+back\s+to\s+you|"
    r"depends\s+on|possible\s+alternative|reversing\s+myself|leave\s+that\s+flag|"
    r"pending\s+(?:validation|approval|review|confirmation)|still\s+open|"
    r"not\s+(?:yet\s+)?final(?:ized)?|to\s+be\s+(?:decided|validated|confirmed))\b",
    re.IGNORECASE,
)

_GENERIC_SPEAKER_RE = re.compile(r"^(?:speaker\s*\d+|participant\s*\d+|unknown\s*speaker)$", re.IGNORECASE)

_PUBLIC_EMAIL_DOMAINS = {
    "gmail.com", "googlemail.com", "outlook.com", "hotmail.com", "live.com",
    "yahoo.com", "icloud.com", "me.com", "proton.me", "protonmail.com", "aol.com",
}

_LEAKED_RISK_TAG_RE = re.compile(
    r"(?:^\s*(?:RISK|BLOCKER)\s*:\s*|RISK\s*Impact\s*:\s*\w+|BLOCKER\s*Impact\s*:\s*\w+|^\s*Impact\s*:\s*(?:HIGH|MEDIUM|LOW|CRITICAL)\s*)",
    re.IGNORECASE,
)

_EXPLICIT_SELF_COMMIT_RE = re.compile(
    r"\b(?:i'?ll|i\s+will|let\s+me|i\s+can\s+prepare|i\s+can\s+share|i\s+am\s+going\s+to|i'?m\s+going\s+to)\b",
    re.IGNORECASE,
)

_COLLECTIVE_OR_PASSIVE_RE = re.compile(
    r"\b(?:needs?\s+to\s+be\s+resolved|must\s+be\s+resolved|to\s+be\s+confirmed|"
    r"owner\s+to\s+be\s+confirmed|would\s+need\s+.+\s+to\s+be\s+configured)\b",
    re.IGNORECASE,
)

_TEAM_MENTION_PATTERNS = [
    (re.compile(r"\b(?:wfx|world\s+fashion\s+exchange)\s*(?:team|side|dev|engineering|support|implementation)?\b", re.IGNORECASE), "WFX Team"),
    (re.compile(r"\b(?:merchandis(?:ing|er)\s+team|merchandisers)\b", re.IGNORECASE), "Merchandising Team"),
    (re.compile(r"\b(?:implementation\s+team)\b", re.IGNORECASE), "Implementation Team"),
    (re.compile(r"\b(?:technical\s+team|tech\s+team|dev(?:elopment)?\s+team|engineering\s+team)\b", re.IGNORECASE), "Technical Team"),
    (re.compile(r"\b(?:product\s+team)\b", re.IGNORECASE), "Product Team"),
    (re.compile(r"\b(?:finance\s+team)\b", re.IGNORECASE), "Finance Team"),
    (re.compile(r"\b(?:wholesale\s+team)\b", re.IGNORECASE), "Wholesale Team"),
    (re.compile(r"\b(?:design\s+team)\b", re.IGNORECASE), "Design Team"),
    (re.compile(r"\b(?:customer\s+team|client\s+team|their\s+team|your\s+team)\b", re.IGNORECASE), "Customer Team"),
    (re.compile(r"\b(?:internal\s+team|our\s+team|our\s+side)\b", re.IGNORECASE), "Internal Team"),
]


def extract_team_hints(
    segments: Optional[List[Dict[str, Any]]] = None,
    calendar_attendees: str = "",
    calendar_organizer: str = "",
    local_user_name: str = "",
    title: str = "",
) -> Dict[str, Any]:
    """
    Derive grounded team/organization hints from calendar attendee email domains,
    meeting title (e.g. 'Strata x WFX'), and transcript mentions.
    Never invents names — returns only observed organizations/teams.
    """
    domains: List[str] = []
    emails = re.findall(r"[A-Za-z0-9._%+-]+@([A-Za-z0-9.-]+\.[A-Za-z]{2,})", f"{calendar_organizer} {calendar_attendees}")
    for dom in emails:
        dlow = dom.lower().strip()
        if dlow in _PUBLIC_EMAIL_DOMAINS:
            continue
        org = dlow.split(".")[0].strip()
        if org and len(org) >= 2:
            pretty = org.upper() if len(org) <= 4 else org.capitalize()
            if pretty not in domains:
                domains.append(pretty)

    title_orgs: List[str] = []
    m_pair = re.search(
        r"\b([A-Za-z][A-Za-z0-9&]{1,18})\s*(?:x|<>|/|vs\.?|&|[-–—])\s*([A-Za-z][A-Za-z0-9&]{1,18})\b",
        str(title or ""),
        re.IGNORECASE,
    )
    if m_pair:
        _non_org_words = {
            "zoom", "teams", "meet", "call", "sync", "meeting", "implementation",
            "planning", "review", "weekly", "daily", "monthly", "standup", "scrum",
            "training", "onboarding", "internal", "external", "acct", "mgmt",
            "cut", "ticket", "article", "coding", "logic", "notes", "session",
        }
        for grp in (m_pair.group(1), m_pair.group(2)):
            g_clean = grp.strip()
            if g_clean.lower() not in _non_org_words:
                pretty = g_clean.upper() if len(g_clean) <= 4 else g_clean.capitalize()
                if pretty not in title_orgs:
                    title_orgs.append(pretty)

    transcript_teams: List[str] = []
    full_blob = " ".join(str(s.get("text") or "") for s in (segments or []))
    for pat, label in _TEAM_MENTION_PATTERNS:
        if pat.search(full_blob) and label not in transcript_teams:
            transcript_teams.append(label)

    known_orgs: List[str] = []
    for org in domains + title_orgs:
        if org not in known_orgs:
            known_orgs.append(org)

    # Identify local org vs external org if organizer domain matches
    local_org = ""
    org_emails = re.findall(r"[A-Za-z0-9._%+-]+@([A-Za-z0-9.-]+\.[A-Za-z]{2,})", str(calendar_organizer or ""))
    if org_emails:
        od = org_emails[0].lower()
        if od not in _PUBLIC_EMAIL_DOMAINS:
            o0 = od.split(".")[0]
            local_org = o0.upper() if len(o0) <= 4 else o0.capitalize()
    if not local_org and "WFX Team" in transcript_teams:
        local_org = "WFX"

    external_orgs = [o for o in known_orgs if o.lower() != local_org.lower()]
    return {
        "local_org": local_org,
        "external_orgs": external_orgs,
        "known_orgs": known_orgs,
        "transcript_teams": transcript_teams,
    }


# ---------------------------------------------------------------------------
# Strict JSON Schemas for llama.cpp grammar-constrained decoding (v2.6.0)
# ---------------------------------------------------------------------------

MAP_CHUNK_SCHEMA: Dict[str, Any] = {
    "type": "object",
    "properties": {
        "topic_heading": {"type": "string"},
        "business_context": {"type": "string"},
        "key_facts": {"type": "array", "items": {"type": "string"}},
        "requirements_specs": {
            "type": "array",
            "items": {
                "type": "object",
                "properties": {
                    "area": {"type": "string"},
                    "field_label": {"type": "string"},
                    "current_behavior": {"type": "string"},
                    "requested_change": {"type": "string"},
                    "status": {
                        "type": "string",
                        "enum": ["confirmed", "requested", "proposed", "under_review"],
                    },
                    "timestamp_str": {"type": "string", "pattern": "^[0-9]{2,3}:[0-9]{2}$"},
                    "evidence_quote": {"type": "string"},
                },
                "required": [
                    "area",
                    "field_label",
                    "current_behavior",
                    "requested_change",
                    "status",
                    "timestamp_str",
                    "evidence_quote",
                ],
                "additionalProperties": False,
            },
        },
        "options_discussed": {
            "type": "array",
            "items": {
                "type": "object",
                "properties": {
                    "option": {"type": "string"},
                    "description": {"type": "string"},
                    "considerations": {"type": "string"},
                    "status": {
                        "type": "string",
                        "enum": ["proposed", "exploring", "selected", "complementary", "not_selected", "rejected"],
                    },
                    "timestamp_str": {"type": "string", "pattern": "^[0-9]{2,3}:[0-9]{2}$"},
                    "evidence_quote": {"type": "string"},
                },
                "required": [
                    "option",
                    "description",
                    "considerations",
                    "status",
                    "timestamp_str",
                    "evidence_quote",
                ],
                "additionalProperties": False,
            },
        },
        "decisions_or_proposals": {
            "type": "array",
            "items": {
                "type": "object",
                "properties": {
                    "evidence_quote": {"type": "string"},
                    "timestamp_str": {"type": "string", "pattern": "^[0-9]{2,3}:[0-9]{2}$"},
                    "speaker": {"type": "string"},
                    "speaker_modality": {
                        "type": "string",
                        "enum": [
                            "explicitly_agreed",
                            "customer_request",
                            "proposed_option",
                            "exploring",
                            "conditional",
                            "rejected",
                        ],
                    },
                    "statement": {"type": "string"},
                    "status": {
                        "type": "string",
                        "enum": ["confirmed", "proposed", "under_discussion", "pending_confirmation", "rejected"],
                    },
                },
                "required": ["evidence_quote", "timestamp_str", "speaker", "speaker_modality", "statement", "status"],
                "additionalProperties": False,
            },
        },
        "commitments": {
            "type": "array",
            "items": {
                "type": "object",
                "properties": {
                    "evidence_quote": {"type": "string"},
                    "timestamp_str": {"type": "string", "pattern": "^[0-9]{2,3}:[0-9]{2}$"},
                    "commitment_kind": {
                        "type": "string",
                        "enum": ["deliverable", "timeline_update", "investigation", "conditional"],
                    },
                    "condition": {"type": ["string", "null"]},
                    "description": {"type": "string"},
                    "owner": {"type": ["string", "null"]},
                    "owner_type": {"type": "string", "enum": ["person", "team", "unassigned"]},
                    "due_date_text": {"type": ["string", "null"]},
                },
                "required": [
                    "evidence_quote",
                    "timestamp_str",
                    "commitment_kind",
                    "condition",
                    "description",
                    "owner",
                    "owner_type",
                    "due_date_text",
                ],
                "additionalProperties": False,
            },
        },
        "risks_and_constraints": {
            "type": "array",
            "items": {
                "type": "object",
                "properties": {
                    "description": {"type": "string"},
                    "certainty": {
                        "type": "string",
                        "enum": ["confirmed_blocker", "system_constraint", "potential_risk", "under_investigation"],
                    },
                    "impact": {"type": "string", "enum": ["high", "medium", "low"]},
                    "mitigation": {"type": "string"},
                    "timestamp_str": {"type": "string", "pattern": "^[0-9]{2,3}:[0-9]{2}$"},
                    "evidence_quote": {"type": "string"},
                },
                "required": ["description", "certainty", "impact", "mitigation", "timestamp_str", "evidence_quote"],
                "additionalProperties": False,
            },
        },
        "open_questions": {
            "type": "array",
            "items": {
                "type": "object",
                "properties": {
                    "question": {"type": "string"},
                    "asked_by": {"type": "string"},
                    "timestamp_str": {"type": "string", "pattern": "^[0-9]{2,3}:[0-9]{2}$"},
                    "evidence_quote": {"type": "string"},
                },
                "required": ["question", "asked_by", "timestamp_str", "evidence_quote"],
                "additionalProperties": False,
            },
        },
    },
    "required": [
        "topic_heading",
        "business_context",
        "key_facts",
        "requirements_specs",
        "options_discussed",
        "decisions_or_proposals",
        "commitments",
        "risks_and_constraints",
        "open_questions",
    ],
    "additionalProperties": False,
}

CALL1A_SUMMARY_SCHEMA: Dict[str, Any] = {
    "type": "object",
    "properties": {
        "suggested_title": {"type": "string"},
        "meeting_purpose": {"type": "string"},
        "business_context": {"type": "string"},
        "overall_outcome": {"type": "string"},
        "brief_summary": {"type": "string"},
        "detailed_summary": {"type": "string"},
        "key_discussion_points": {
            "type": "array",
            "items": {
                "type": "object",
                "properties": {
                    "topic": {"type": "string"},
                    "summary": {"type": "string"},
                    "timestamp_str": {"type": "string", "pattern": "^[0-9]{2,3}:[0-9]{2}$"},
                    "speakers": {"type": "array", "items": {"type": "string"}},
                },
                "required": ["topic", "summary", "timestamp_str", "speakers"],
                "additionalProperties": False,
            },
        },
        "topics": {
            "type": "array",
            "items": {
                "type": "object",
                "properties": {
                    "title": {"type": "string"},
                    "summary": {"type": "string"},
                    "details": {"type": "array", "items": {"type": "string"}},
                    "participants": {"type": "array", "items": {"type": "string"}},
                    "timestamp_str": {"type": "string", "pattern": "^[0-9]{2,3}:[0-9]{2}$"},
                },
                "required": ["title", "summary", "details", "participants", "timestamp_str"],
                "additionalProperties": False,
            },
        },
    },
    "required": [
        "suggested_title",
        "meeting_purpose",
        "business_context",
        "overall_outcome",
        "brief_summary",
        "detailed_summary",
        "key_discussion_points",
        "topics",
    ],
    "additionalProperties": False,
}

CALL1B_RISKS_QUESTIONS_SCHEMA: Dict[str, Any] = {
    "type": "object",
    "properties": {
        "requirements_specs": {
            "type": "array",
            "items": {
                "type": "object",
                "properties": {
                    "area": {"type": "string"},
                    "field_label": {"type": "string"},
                    "current_behavior": {"type": "string"},
                    "requested_change": {"type": "string"},
                    "status": {
                        "type": "string",
                        "enum": ["confirmed", "requested", "proposed", "under_review"],
                    },
                    "timestamp_str": {"type": "string", "pattern": "^[0-9]{2,3}:[0-9]{2}$"},
                    "evidence_quote": {"type": "string"},
                },
                "required": [
                    "area",
                    "field_label",
                    "current_behavior",
                    "requested_change",
                    "status",
                    "timestamp_str",
                    "evidence_quote",
                ],
                "additionalProperties": False,
            },
        },
        "options_discussed": {
            "type": "array",
            "items": {
                "type": "object",
                "properties": {
                    "option": {"type": "string"},
                    "description": {"type": "string"},
                    "considerations": {"type": "string"},
                    "status": {
                        "type": "string",
                        "enum": ["proposed", "exploring", "selected", "complementary", "not_selected", "rejected"],
                    },
                    "timestamp_str": {"type": "string", "pattern": "^[0-9]{2,3}:[0-9]{2}$"},
                    "evidence_quote": {"type": "string"},
                },
                "required": [
                    "option",
                    "description",
                    "considerations",
                    "status",
                    "timestamp_str",
                    "evidence_quote",
                ],
                "additionalProperties": False,
            },
        },
        "risks": {
            "type": "array",
            "items": {
                "type": "object",
                "properties": {
                    "evidence_quote": {"type": "string"},
                    "timestamp_str": {"type": "string", "pattern": "^[0-9]{2,3}:[0-9]{2}$"},
                    "certainty": {
                        "type": "string",
                        "enum": ["confirmed_blocker", "system_constraint", "potential_risk", "under_investigation"],
                    },
                    "type": {"type": "string", "enum": ["risk", "blocker"]},
                    "description": {"type": "string"},
                    "impact": {"type": "string", "enum": ["high", "medium", "low"]},
                    "mitigation": {"type": "string"},
                    "status": {"type": "string", "enum": ["open", "mitigated", "monitoring"]},
                },
                "required": [
                    "evidence_quote",
                    "timestamp_str",
                    "certainty",
                    "type",
                    "description",
                    "impact",
                    "mitigation",
                    "status",
                ],
                "additionalProperties": False,
            },
        },
        "open_questions": {
            "type": "array",
            "items": {
                "type": "object",
                "properties": {
                    "question": {"type": "string"},
                    "category": {
                        "type": "string",
                        "enum": ["unanswered_question", "pending_confirmation", "information_requested"],
                    },
                    "asked_by": {"type": "string"},
                    "context": {"type": "string"},
                    "timestamp_str": {"type": "string", "pattern": "^[0-9]{2,3}:[0-9]{2}$"},
                    "evidence_quote": {"type": "string"},
                },
                "required": ["question", "category", "asked_by", "context", "timestamp_str", "evidence_quote"],
                "additionalProperties": False,
            },
        },
        "follow_ups": {
            "type": "array",
            "items": {
                "type": "object",
                "properties": {
                    "item": {"type": "string"},
                    "category": {
                        "type": "string",
                        "enum": [
                            "pending_confirmation",
                            "question",
                            "future_discussion",
                            "dependency",
                            "promised_followup",
                        ],
                    },
                    "owner": {"type": ["string", "null"]},
                    "timestamp_str": {"type": "string", "pattern": "^[0-9]{2,3}:[0-9]{2}$"},
                    "evidence_quote": {"type": "string"},
                },
                "required": ["item", "category", "owner", "timestamp_str", "evidence_quote"],
                "additionalProperties": False,
            },
        },
    },
    "required": ["requirements_specs", "options_discussed", "risks", "open_questions", "follow_ups"],
    "additionalProperties": False,
}

CALL2_DECISIONS_ACTIONS_SCHEMA: Dict[str, Any] = {
    "type": "object",
    "properties": {
        "decisions": {
            "type": "array",
            "items": {
                "type": "object",
                "properties": {
                    "evidence_quote": {"type": "string"},
                    "timestamp_str": {"type": "string", "pattern": "^[0-9]{2,3}:[0-9]{2}$"},
                    "speaker": {"type": "string"},
                    "speaker_modality": {
                        "type": "string",
                        "enum": [
                            "explicitly_agreed",
                            "customer_request",
                            "proposed_option",
                            "exploring",
                            "conditional",
                            "rejected",
                        ],
                    },
                    "rationale": {"type": "string"},
                    "decision": {"type": "string"},
                    "status": {
                        "type": "string",
                        "enum": [
                            "confirmed",
                            "proposed",
                            "under_discussion",
                            "rejected",
                            "pending_confirmation",
                        ],
                    },
                    "category": {
                        "type": "string",
                        "enum": ["Strategic", "Technical", "Product", "Budget", "Process", "General"],
                    },
                    "evolution_relationship": {
                        "type": "string",
                        "enum": ["new", "repeated", "superseded", "reversed"],
                    },
                    "participants": {"type": "array", "items": {"type": "string"}},
                    "context": {"type": "string"},
                },
                "required": [
                    "evidence_quote",
                    "timestamp_str",
                    "speaker",
                    "speaker_modality",
                    "rationale",
                    "decision",
                    "status",
                    "category",
                    "evolution_relationship",
                    "participants",
                    "context",
                ],
                "additionalProperties": False,
            },
        },
        "action_items": {
            "type": "array",
            "items": {
                "type": "object",
                "properties": {
                    "evidence_quote": {"type": "string"},
                    "timestamp_str": {"type": "string", "pattern": "^[0-9]{2,3}:[0-9]{2}$"},
                    "commitment_kind": {
                        "type": "string",
                        "enum": ["deliverable", "timeline_update", "investigation", "conditional"],
                    },
                    "condition": {"type": ["string", "null"]},
                    "description": {"type": "string"},
                    "owner": {"type": ["string", "null"]},
                    "owner_type": {
                        "type": "string",
                        "enum": ["person", "team", "unassigned"],
                    },
                    "due_date_text": {"type": ["string", "null"]},
                    "priority": {"type": ["string", "null"], "enum": ["High", "Medium", "Low", None]},
                    "confirmation_state": {
                        "type": "string",
                        "enum": ["confirmed_commitment", "suggested_action", "needs_confirmation"],
                    },
                    "related_topic": {"type": "string"},
                    "context": {"type": "string"},
                },
                "required": [
                    "evidence_quote",
                    "timestamp_str",
                    "commitment_kind",
                    "condition",
                    "description",
                    "owner",
                    "owner_type",
                    "due_date_text",
                    "priority",
                    "confirmation_state",
                    "related_topic",
                    "context",
                ],
                "additionalProperties": False,
            },
        },
    },
    "required": ["decisions", "action_items"],
    "additionalProperties": False,
}

CALL3_KNOWLEDGE_SCHEMA: Dict[str, Any] = {
    "type": "object",
    "properties": {
        "knowledge_items": {
            "type": "array",
            "items": {
                "type": "object",
                "properties": {
                    "item_type": {
                        "type": "string",
                        "enum": ["entity", "acronym", "glossary", "participant", "project", "fact", "decision", "open_issue"],
                    },
                    "subcategory": {
                        "type": "string",
                        "enum": [
                            "person",
                            "company",
                            "project",
                            "system",
                            "acronym",
                            "terminology",
                            "process",
                            "workflow",
                            "decision",
                            "policy",
                            "fact",
                            "context",
                        ],
                    },
                    "canonical_key": {"type": "string"},
                    "title": {"type": "string"},
                    "entity_name": {"type": "string"},
                    "content": {"type": "string"},
                    "aliases": {"type": "array", "items": {"type": "string"}},
                    "speaker": {"type": "string"},
                    "timestamp_str": {"type": "string", "pattern": "^[0-9]{2,3}:[0-9]{2}$"},
                    "evidence_quote": {"type": "string"},
                },
                "required": [
                    "item_type",
                    "subcategory",
                    "canonical_key",
                    "title",
                    "entity_name",
                    "content",
                    "aliases",
                    "speaker",
                    "timestamp_str",
                    "evidence_quote",
                ],
                "additionalProperties": False,
            },
        }
    },
    "required": ["knowledge_items"],
    "additionalProperties": False,
}


# ---------------------------------------------------------------------------
# Evidence & Semantic Verification Helpers
# ---------------------------------------------------------------------------

def _fmt_mmss(sec: float) -> str:
    mm, ss = divmod(max(0, int(round(float(sec or 0.0)))), 60)
    return f"{mm:02d}:{ss:02d}"


def _parse_mmss_to_sec(ts_str: str) -> Optional[float]:
    m = re.match(r"^\s*(\d{1,3}):(\d{2})(?::(\d{2}))?\s*$", str(ts_str or ""))
    if not m:
        return None
    if m.group(3) is not None:
        return float(int(m.group(1)) * 3600 + int(m.group(2)) * 60 + int(m.group(3)))
    return float(int(m.group(1)) * 60 + int(m.group(2)))


def _content_tokens(text: str) -> List[str]:
    words = re.findall(r"[a-z0-9]+", str(text or "").lower())
    return [w for w in words if len(w) > 2 and w not in _STOPWORDS]


def _match_segment(
    segments: List[Dict[str, Any]],
    quote_or_text: str,
    ts_str: str = "",
) -> Tuple[int, float, str, str]:
    """Return (seg_idx, start_sec, speaker, seg_text) for best matching segment."""
    if not segments:
        return -1, 0.0, "", ""

    target_sec = _parse_mmss_to_sec(ts_str)
    q_clean = re.sub(r"^(?:You\s*\(Mic\)|Speaker\s*\d+|[\w.\s]+):\s*", "", str(quote_or_text or ""), flags=re.IGNORECASE).strip()
    q_low = q_clean.lower()
    q_tokens = set(_content_tokens(q_clean))

    best_idx = -1
    best_score = 0.0
    for i, s in enumerate(segments):
        s_txt = str(s.get("text") or "").strip()
        s_low = s_txt.lower()
        s_sec = float(s.get("start_time") or s.get("start") or 0.0)
        score = 0.0
        lex_hit = False
        if q_low and len(q_low) >= 8 and q_low in s_low:
            score += 20.0
            lex_hit = True
        elif q_tokens:
            s_tokens = set(_content_tokens(s_txt))
            overlap = len(q_tokens & s_tokens)
            if overlap > 0:
                score += overlap * 2.5
                lex_hit = True
        # Only award timestamp proximity bonus when lexical overlap exists (or query has no content tokens),
        # preventing ungrounded claims from snapping solely on timestamp proximity.
        if target_sec is not None and (lex_hit or not q_tokens):
            diff = abs(s_sec - target_sec)
            if diff <= 3.0:
                score += 6.0
            elif diff <= 12.0:
                score += 2.0
        if score > best_score:
            best_score = score
            best_idx = i

    if best_idx < 0:
        return -1, 0.0, "", ""
    chosen = segments[best_idx]
    return (
        best_idx,
        float(chosen.get("start_time") or chosen.get("start") or 0.0),
        str(chosen.get("speaker") or "Speaker").strip(),
        str(chosen.get("text") or "").strip(),
    )


def resolve_deadline_expression(
    expression: Optional[str],
    meeting_timestamp: Optional[str] = None,
    timezone: Optional[str] = None,
) -> Dict[str, Any]:
    """Resolve both spoken relative deadlines and explicit calendar dates ('4th of December')."""
    clean_expr = str(expression or "").strip()
    if not clean_expr or clean_expr.lower() in _NULL_TOKENS:
        return {
            "original_expression": "",
            "original_text": "",
            "resolved_date": None,
            "meeting_timestamp": meeting_timestamp,
            "reference_timestamp": meeting_timestamp,
            "timezone_used": timezone,
            "timezone": timezone,
            "resolution_status": "unresolved",
            "confidence": 0.0,
            "uncertainty_reason": "Empty temporal expression",
        }

    anchor_dt: Optional[datetime] = None
    if meeting_timestamp:
        for fmt in ("%Y-%m-%d %H:%M:%S", "%Y-%m-%d %H:%M", "%Y-%m-%d", "%Y-%m-%dT%H:%M:%S", "%Y-%m-%dT%H:%M:%SZ"):
            try:
                anchor_dt = datetime.strptime(str(meeting_timestamp).strip()[:19], fmt)
                break
            except Exception:
                continue

    months = {
        "jan": 1, "january": 1, "feb": 2, "february": 2, "mar": 3, "march": 3,
        "apr": 4, "april": 4, "may": 5, "jun": 6, "june": 6,
        "jul": 7, "july": 7, "aug": 8, "august": 8, "sep": 9, "sept": 9, "september": 9,
        "oct": 10, "october": 10, "nov": 11, "november": 11, "dec": 12, "december": 12,
    }
    low = clean_expr.lower()

    # Check explicit calendar date like "4th of December", "December 4", "4 Dec 2026"
    m_dmy = re.search(
        r"\b(\d{1,2})(?:st|nd|rd|th)?\s+(?:of\s+)?(january|jan|february|feb|march|mar|april|apr|may|june|jun|july|jul|august|aug|september|sept|sep|october|oct|november|nov|december|dec)(?:[,\s]+(\d{4}))?\b",
        low,
    )
    m_mdy = re.search(
        r"\b(january|jan|february|feb|march|mar|april|apr|may|june|jun|july|jul|august|aug|september|sept|sep|october|oct|november|nov|december|dec)\s+(\d{1,2})(?:st|nd|rd|th)?(?:[,\s]+(\d{4}))?\b",
        low,
    )
    if m_dmy or m_mdy:
        if m_dmy:
            day_i = int(m_dmy.group(1))
            mon_i = months[m_dmy.group(2)]
            yr_str = m_dmy.group(3)
        else:
            mon_i = months[m_mdy.group(1)]
            day_i = int(m_mdy.group(2))
            yr_str = m_mdy.group(3)
        year_i = int(yr_str) if yr_str else (anchor_dt.year if anchor_dt else None)
        if year_i is not None:
            try:
                cand_dt = datetime(year_i, mon_i, day_i)
                if not yr_str and anchor_dt and (anchor_dt.date() - cand_dt.date()).days > 180:
                    cand_dt = datetime(year_i + 1, mon_i, day_i)
                iso = cand_dt.strftime("%Y-%m-%d")
                return {
                    "original_expression": clean_expr,
                    "original_text": clean_expr,
                    "resolved_date": iso,
                    "meeting_timestamp": meeting_timestamp,
                    "reference_timestamp": meeting_timestamp,
                    "timezone_used": timezone,
                    "timezone": timezone,
                    "resolution_status": "deterministic",
                    "confidence": 1.0,
                    "uncertainty_reason": None,
                }
            except Exception:
                pass

    from voxlocal.engine.meeting_intelligence import resolve_relative_due_date

    # Handle "next week Thursday" -> "+7 days" past anchor or next week's Thursday
    if anchor_dt is not None and re.search(r"\bnext\s+week\b", low):
        weekdays = {
            "monday": 0, "tuesday": 1, "wednesday": 2, "thursday": 3,
            "friday": 4, "saturday": 5, "sunday": 6,
        }
        for dname, dnum in weekdays.items():
            if re.search(rf"\b{dname}\b", low):
                cur_wd = anchor_dt.weekday()
                days_to_next_mon = 7 - cur_wd
                target = anchor_dt + timedelta(days=days_to_next_mon + dnum)
                return {
                    "original_expression": clean_expr,
                    "original_text": clean_expr,
                    "resolved_date": target.strftime("%Y-%m-%d"),
                    "meeting_timestamp": meeting_timestamp,
                    "reference_timestamp": meeting_timestamp,
                    "timezone_used": timezone,
                    "timezone": timezone,
                    "resolution_status": "deterministic",
                    "confidence": 1.0,
                    "uncertainty_reason": None,
                }

    return resolve_relative_due_date(clean_expr, meeting_timestamp=meeting_timestamp, timezone=timezone)


_SNIPPET_NOISE_RE = re.compile(
    r"^\s*(?:\[\d{1,2}:\d{2}(?::\d{2})?\]|\[\d+\])\s*",
)
_RAISED_BY_PREFIX_RE = re.compile(
    r"^\s*\(Raised by [^)]+\)\s*",
    re.IGNORECASE,
)


_LEADING_CHATTER_SENTENCE_RE = re.compile(
    r"^(?:"
    r"(?:hi|hello|hey)(?:\s+[A-Z][a-z]+)?[.!?\s]+|"
    r"good\s+(?:morning|afternoon|evening)(?:\s+[A-Z][a-z]+)?[.!?\s]+|"
    r"how\s+are\s+you(?:\s+doing(?:\s+today)?)?[.!?\s]+|"
    r"i'?m\s+(?:good|doing\s+well|fine)[.!?\s]+|"
    r"thank\s+you(?:\s+for\s+asking)?[.!?\s]+|"
    r"let'?s\s+get\s+started[.!?\s]+|"
    r"before\s+we\s+close,?\s+let'?s\s+review(?:\s+the\s+\w+)?(?:\s+as\s+well)?[.!?\s]+|"
    r"yeah,?\s+we\s+can[.!?\s]+|"
    r"shall\s+we\s+proceed(?:\s+with\s+this)?[.?,\s]+|"
    r"right,\s*uh,?\s*uh,?\s*yeah[.!?\s]+|"
    r"i\s+have\s+one\s+question(?:\s+about\s+[^.?!]+)?[.!?\s]+"
    r")+",
    re.IGNORECASE,
)


def is_greeting_or_chatter(text: str) -> bool:
    """True when text is pure greeting, small talk, farewell, or conversational filler."""
    s = str(text or "").strip()
    if not s:
        return True
    s_clean = re.sub(r"^(?:You\s*\(Mic\)|Speaker\s*\d+)\s*:\s*", "", s, flags=re.IGNORECASE).strip()
    s_clean = _RAISED_BY_PREFIX_RE.sub("", s_clean).strip()
    if _GREETING_OR_REPAIR_RE.match(s_clean):
        if len(s_clean.split()) <= 18:
            return True
    if _CONTEXT_STATEMENT_RE.match(s_clean) and "?" not in s_clean and len(s_clean.split()) <= 28:
        return True
    if re.search(
        r"\b(?:how are you doing today|i'?m good\.?\s*how are you|good morning\b|have a good holiday|happy holiday)\b",
        s_clean,
        re.IGNORECASE,
    ) and len(s_clean.split()) <= 24:
        return True
    stripped_lead = _LEADING_CHATTER_SENTENCE_RE.sub("", s_clean).strip()
    if not stripped_lead:
        return True
    return False


def clean_user_facing_text(text: str) -> str:
    """Strip internal evidence tags, [MM:SS] citations, RISKImpact labels, and conversational lead-in filler."""
    s = str(text or "").strip()
    if not s:
        return ""
    s = _RAISED_BY_PREFIX_RE.sub("", s)
    s = _LEAKED_RISK_TAG_RE.sub("", s)
    s = re.sub(r"\s*\[(?:\d{1,2}:\d{2}(?::\d{2})?|\d+)\]\s*", " ", s)
    s = re.sub(r"\s*-\s*Source:\s*.*$", "", s, flags=re.IGNORECASE)
    s = _LEADING_CHATTER_SENTENCE_RE.sub("", s).strip()
    s = re.sub(r"\(\s*\)", "", s)
    s = re.sub(r"[ \t]{2,}", " ", s).strip(" -|·")
    return s


def is_noisy_topic_fragment(
    title: str,
    summary: str = "",
    bullets: Optional[Iterable[str]] = None,
) -> bool:
    """
    Detect legacy extractive transcript-chunk topics such as:
    'Amar. morning amar. today?', 'Proceed this?', 'Yeah, can.', or truncated small-talk dumps.
    """
    t = str(title or "").strip()
    sm = str(summary or "").strip()
    if is_greeting_or_chatter(t):
        return True
    t_words = re.findall(r"[A-Za-z0-9']+", t.lower())
    if t_words and len(t_words) <= 4:
        if any(w in {"yeah", "yes", "no", "ok", "okay", "morning", "proceed", "today"} for w in t_words) and t.endswith(("?", ".")):
            return True
        # Repeated identical name/word fragment like "Amar. morning amar. today?"
        if len(set(t_words)) < len(t_words) and any(p in t for p in (".", "?")):
            return True
    if sm:
        sm_low = sm.lower()
        if any(tok in sm_low for tok in ("how are you doing today", "thank you for asking", "i'm doing well")):
            return True
        # Truncated mid-word extractive excerpt ("...We need t...", "...by tod...")
        if re.search(r"\b[a-z]{1,4}\.\.\.$", sm_low):
            return True
    return False


def is_non_substantive_question(text: str, next_texts: Optional[Iterable[str]] = None) -> bool:
    """
    True when text is a greeting, background statement, conversational repair,
    or small-talk question that must NEVER appear under Open Questions.
    """
    s = str(text or "").strip()
    if not s:
        return True
    if _PENDING_CONFIRMATION_RE.search(s):
        return False

    # Strip leading "Name:" prefixes and bracketed citations/speaker tags
    s_clean = re.sub(r"^(?:You\s*\(Mic\)|Speaker\s*\d+)\s*:\s*", "", s, flags=re.IGNORECASE).strip()
    s_clean = _RAISED_BY_PREFIX_RE.sub("", s_clean).strip()
    if is_greeting_or_chatter(s_clean):
        if "?" not in s_clean or len(s_clean.split()) <= 16 or not any(
            kw in s_clean.lower() for kw in ("confirm", "approve", "finance", "deadline", "sku", "file", "structure", "library")
        ):
            return True

    # Multi-sentence background paragraph ending with casual opener check ("For context... have you reviewed...")
    if _CONTEXT_STATEMENT_RE.match(s_clean) and not _PENDING_CONFIRMATION_RE.search(s_clean):
        if len(s_clean.split()) > 16 or "?" not in s_clean:
            return True

    # Purely declarative text with no question mark and no open-confirmation cue
    if "?" not in s_clean and not _PENDING_CONFIRMATION_RE.search(s_clean):
        return True

    # Conversational agenda transitions ("Shall we proceed with this?", "So can you explain what we found here?", "Okay?")
    if re.search(
        r"^(?:shall we proceed|should we proceed|so\s+can\s+you\s+explain\s+what\s+we\s+found|okay\??|right\??|you know\??|is that clear\??)",
        s_clean,
        re.IGNORECASE,
    ) and not _PENDING_CONFIRMATION_RE.search(s_clean):
        return True

    # If it's a direct turn question clearly answered affirmatively right after
    # (e.g. "Should I standardize NAV to NVY?" -> "Yes, you should..."), suppress it;
    # do NOT let bare 1-2 word backchannels ("Yeah", "Okay") suppress real unanswered questions!
    if next_texts:
        joined_next = " ".join(str(t or "").strip().lower() for t in list(next_texts)[:2]).strip()
        next_wc = len(joined_next.split())
        has_explicit_resolution = bool(
            re.search(
                r"\b(?:you\s+should\s+go\s+ahead|yes,?\s+(?:we|you)\s+(?:should|can|will|do|are|have)|"
                r"that'?s\s+confirmed|confirmed|already\s+done|no\s+need|correct,?\s+(?:go\s+ahead|we|it|that))\b",
                joined_next,
            )
        )
        has_substantive_yes = next_wc >= 4 and bool(re.search(r"^(?:yes|correct|confirmed)\b", joined_next))
        if (has_explicit_resolution or has_substantive_yes) and not _PENDING_CONFIRMATION_RE.search(s_clean):
            return True

    return False


def classify_open_question(item: Any) -> str:
    if isinstance(item, dict):
        txt = str(item.get("question") or "").lower()
        raw_cat = str(item.get("category") or "").strip().lower()
    else:
        txt = str(item or "").lower()
        raw_cat = ""
    if _PENDING_CONFIRMATION_RE.search(txt) or raw_cat == "pending_confirmation":
        return "pending_confirmation"
    if any(k in txt for k in ("explain", "share", "provide", "send", "what did we find", "missing")) or raw_cat == "information_requested":
        return "information_requested"
    if raw_cat in ("unanswered_question", "pending_confirmation", "information_requested"):
        return raw_cat
    return "unanswered_question"


def _token_jaccard(a: str, b: str) -> float:
    ta = set(_content_tokens(a))
    tb = set(_content_tokens(b))
    if not ta or not tb:
        return 0.0
    return len(ta & tb) / float(len(ta | tb))


def _resolve_grounded_team_owner(
    *,
    owner_s: str,
    owner_type_hint: str,
    desc: str,
    seg_spk: str,
    seg_txt: str,
    window_blob: str,
    team_hints: Dict[str, Any],
    has_local_mic_turns: bool,
) -> Tuple[str, str]:
    """
    Resolve grounded team-level ownership without inventing ungrounded assignees.
    Returns (owner_label, owner_type) where owner_type in ('person', 'team', 'unassigned').
    """
    local_org = str(team_hints.get("local_org") or "").strip()
    ext_orgs = list(team_hints.get("external_orgs") or [])
    ext_org = str(ext_orgs[0]).strip() if ext_orgs else ""
    transcript_teams = list(team_hints.get("transcript_teams") or [])
    is_mic = has_local_mic_turns and ("you (mic)" in seg_spk.lower())

    # Never assign generic Speaker N as an action owner — check if team-level grounding exists instead
    if owner_s and _GENERIC_SPEAKER_RE.match(owner_s):
        owner_s = ""

    # If LLM explicitly emitted a grounded team name, normalize and keep it
    if owner_s:
        low_own = owner_s.lower()
        is_team_label = (
            owner_type_hint == "team"
            or any(k in low_own for k in ("team", "department", "group", "engineering", "support", "merchandising", "customer", "client", "vendor", "wfx"))
        )
        if is_team_label:
            return owner_s, "team"
        return owner_s, "person"

    # Passive / unattributed phrasing must remain unassigned (preserves strict truthfulness)
    if _COLLECTIVE_OR_PASSIVE_RE.search(seg_txt) and not any(
        re.search(pat_s, f"{desc} {window_blob}", re.IGNORECASE)
        for pat_s in (r"\bwfx\b", r"\bmerchandis", r"\bcustomer\s+team\b", r"\bimplementation\s+team\b", r"\btech(?:nical)?\s+team\b", r"\bdev(?:elopment)?\s+team\b")
    ):
        return "", "unassigned"

    # Check explicit functional/org team cues in the local evidence window + description
    probe_text = f"{desc}\n{window_blob}"
    for pat, label in _TEAM_MENTION_PATTERNS:
        if pat.search(probe_text):
            if label == "Internal Team" and local_org:
                return f"{local_org} Team", "team"
            if label == "Customer Team" and ext_org:
                return f"{ext_org} Team", "team"
            if label == "Internal Team" and not local_org:
                continue
            return label, "team"

    # Check explicit org names mentioned in the evidence window (only when calendar/title grounded)
    for org in [o for o in ([local_org] + ext_orgs) if o]:
        if re.search(rf"\b{re.escape(org)}\b", probe_text, re.IGNORECASE):
            return f"{org} Team", "team"

    # Collective 'we' commitment with known calendar/org side distinction (never on single-person 'I will' by remote speaker)
    if re.search(r"\b(?:we'?ll|we\s+will|we\s+can|we\s+need\s+to\s+(?:check|investigate|discuss|confirm|share|update|provide))\b", seg_txt, re.IGNORECASE):
        if is_mic and local_org:
            return f"{local_org} Team", "team"
        if (not is_mic) and ext_org and re.search(r"\b(?:internally|our\s+side|with\s+our|merchandising|management|design)\b", seg_txt, re.IGNORECASE):
            return f"{ext_org} Team", "team"
        if (not is_mic) and local_org and "wfx" in seg_txt.lower():
            return f"{local_org} Team", "team"
        if "WFX Team" in transcript_teams and is_mic:
            return "WFX Team", "team"

    return "", "unassigned"


def verify_and_normalize_intelligence(
    data: Dict[str, Any],
    segments: List[Dict[str, Any]],
    *,
    meeting_timestamp: Optional[str] = None,
    timezone: Optional[str] = None,
    local_user_name: str = "",
    calendar_attendees: str = "",
    calendar_organizer: str = "",
    title: str = "",
) -> Tuple[Dict[str, Any], Dict[str, Any]]:
    """
    Validate & verify extracted intelligence against real transcript evidence.
    Returns (cleaned_data, audit_report).
    """
    out = dict(data or {})
    segs = list(segments or [])
    report: Dict[str, Any] = {
        "verified_claims": 0,
        "dropped_open_questions": 0,
        "owner_downgrades": 0,
        "owner_self_resolved": 0,
        "owner_team_resolved": 0,
        "decision_downgrades": 0,
        "deadline_guards": 0,
        "risk_certainty_adjustments": 0,
        "followups_deduped": 0,
        "timestamp_snaps": 0,
        "risks_cleaned": 0,
    }

    self_owner_label = str(local_user_name or "").strip()
    if not self_owner_label or self_owner_label.lower() in ("guest", "guest user", "user"):
        self_owner_label = "You (Mic)"

    team_hints = extract_team_hints(
        segments=segs,
        calendar_attendees=calendar_attendees,
        calendar_organizer=calendar_organizer,
        local_user_name=local_user_name,
        title=title or str(out.get("suggested_title") or ""),
    )

    # 1. Verify Open Questions
    raw_oqs = list(out.get("open_questions") or [])
    clean_oqs: List[Dict[str, Any]] = []
    seen_oq: set[str] = set()
    for q in raw_oqs:
        if not isinstance(q, dict):
            continue
        q_txt = str(q.get("question") or "").strip()
        if not q_txt or len(q_txt) < 6:
            report["dropped_open_questions"] += 1
            continue
        ev_q = str(q.get("evidence_quote") or q_txt).strip()
        seg_idx, seg_sec, seg_spk, seg_txt = _match_segment(segs, ev_q, str(q.get("timestamp_str") or ""))
        next_txts = [
            str(segs[j].get("text") or "")
            for j in range(max(0, seg_idx + 1), min(len(segs), seg_idx + 3))
        ] if seg_idx >= 0 else []
        if is_non_substantive_question(q_txt, next_txts):
            report["dropped_open_questions"] += 1
            continue
        norm_k = " ".join(q_txt.lower().split())
        if norm_k in seen_oq:
            continue
        seen_oq.add(norm_k)
        ts_clean = _fmt_mmss(seg_sec) if segs else str(q.get("timestamp_str") or "00:00")
        if ts_clean != str(q.get("timestamp_str") or ""):
            report["timestamp_snaps"] += 1
        cat = classify_open_question(q)
        clean_oqs.append({
            "question": q_txt,
            "category": cat,
            "asked_by": str(q.get("asked_by") or seg_spk or "").strip(),
            "context": str(q.get("context") or "").strip() or (f"Raised at {ts_clean}" if ts_clean else ""),
            "timestamp_str": ts_clean,
            "timestamp_sec": seg_sec,
            "evidence_quote": str(q.get("evidence_quote") or seg_txt or "").strip()[:220],
            "status": "Pending Confirmation" if cat == "pending_confirmation" else "Open",
        })
        report["verified_claims"] += 1
    out["open_questions"] = clean_oqs

    # 2. Verify & Clean Risks / Blockers (atomic records + certainty classification)
    raw_risks = list(out.get("risks") or [])
    clean_risks: List[Dict[str, Any]] = []
    seen_risk: set[str] = set()
    valid_certainties = ("confirmed_blocker", "system_constraint", "potential_risk", "under_investigation")
    for r in raw_risks:
        if not isinstance(r, dict):
            continue
        raw_desc = str(r.get("description") or r.get("risk") or "").strip()
        cleaned_desc = _LEAKED_RISK_TAG_RE.sub("", raw_desc).strip()
        cleaned_desc = re.sub(r"\s{2,}", " ", cleaned_desc)
        if not cleaned_desc or cleaned_desc.lower() in _NULL_TOKENS:
            continue
        if cleaned_desc != raw_desc:
            report["risks_cleaned"] += 1
        norm_r = " ".join(cleaned_desc.lower().split())
        if norm_r in seen_risk:
            continue
        seen_risk.add(norm_r)
        ev_r = str(r.get("evidence_quote") or cleaned_desc).strip()
        _, seg_sec, seg_spk, seg_txt = _match_segment(segs, ev_r, str(r.get("timestamp_str") or ""))
        ts_clean = _fmt_mmss(seg_sec) if segs else str(r.get("timestamp_str") or "00:00")
        if ts_clean != str(r.get("timestamp_str") or ""):
            report["timestamp_snaps"] += 1
        rtype = str(r.get("type") or r.get("item_type") or "risk").strip().lower()
        if rtype not in ("risk", "blocker"):
            rtype = "blocker" if "block" in cleaned_desc.lower() else "risk"

        # Route open questions masquerading as risks/blockers straight into open_questions!
        if (_UNCLEAR_RISK_TO_QUESTION_RE.match(cleaned_desc) or cleaned_desc.endswith("?")) and not _SYSTEM_CONSTRAINT_RE.search(cleaned_desc):
            norm_rq_q = " ".join(cleaned_desc.lower().split())
            if norm_rq_q not in seen_oq:
                seen_oq.add(norm_rq_q)
                clean_oqs.append({
                    "question": cleaned_desc,
                    "category": "pending_confirmation",
                    "asked_by": seg_spk,
                    "context": str(r.get("mitigation") or "").strip() or (f"Raised at {ts_clean}" if ts_clean else ""),
                    "timestamp_str": ts_clean,
                    "timestamp_sec": seg_sec,
                    "evidence_quote": str(r.get("evidence_quote") or seg_txt or "").strip()[:220],
                    "status": "Pending Confirmation",
                })
                report["risk_certainty_adjustments"] += 1
            continue

        # Risk certainty verification (prevent unverified investigations or system constraints from becoming confirmed blockers)
        raw_cert = str(r.get("certainty") or "").strip().lower()
        risk_probe = f"{cleaned_desc} {ev_r} {seg_txt}"
        if _UNDER_INVESTIGATION_RISK_RE.search(risk_probe):
            certainty = "under_investigation"
            if rtype == "blocker":
                rtype = "risk"
                report["risk_certainty_adjustments"] += 1
            elif raw_cert != "under_investigation":
                report["risk_certainty_adjustments"] += 1
        elif _SYSTEM_CONSTRAINT_RE.search(risk_probe):
            certainty = "system_constraint"
            if rtype == "blocker":
                rtype = "risk"
                report["risk_certainty_adjustments"] += 1
            elif raw_cert != "system_constraint":
                report["risk_certainty_adjustments"] += 1
        elif raw_cert in valid_certainties:
            certainty = raw_cert
            if certainty == "under_investigation" and rtype == "blocker":
                rtype = "risk"
                report["risk_certainty_adjustments"] += 1
        elif rtype == "blocker":
            certainty = "confirmed_blocker"
        else:
            certainty = "potential_risk"

        impact = str(r.get("impact") or r.get("severity") or "medium").strip().lower()
        if impact not in ("high", "medium", "low", "critical"):
            impact = "medium"
        mit = str(r.get("mitigation") or "").strip()
        if mit.lower() in ("none", "n/a", "null", "under review"):
            mit = ""
        rstatus = str(r.get("status") or "open").strip().lower()
        if rstatus not in ("open", "mitigated", "monitoring", "identified", "active", "resolved"):
            rstatus = "open"
        clean_risks.append({
            "type": rtype,
            "item_type": rtype,
            "certainty": certainty,
            "risk": cleaned_desc,
            "description": cleaned_desc,
            "impact": impact,
            "severity": impact,
            "mitigation": mit,
            "status": rstatus,
            "raised_by": seg_spk,
            "timestamp_str": ts_clean,
            "timestamp_sec": seg_sec,
            "evidence_quote": str(r.get("evidence_quote") or seg_txt or "").strip()[:240],
        })
        report["verified_claims"] += 1
    out["risks"] = clean_risks

    # 2B. Verify Requirements / Spec Changes (preserves Field Label vs Displayed Value distinction)
    raw_reqs = list(out.get("requirements_specs") or [])
    clean_reqs: List[Dict[str, Any]] = []
    seen_req: set[str] = set()
    valid_req_statuses = ("confirmed", "requested", "proposed", "under_review")
    for rq in raw_reqs:
        if not isinstance(rq, dict):
            continue
        area = clean_user_facing_text(str(rq.get("area") or "").strip())
        field_lbl = clean_user_facing_text(str(rq.get("field_label") or "").strip())
        cur_beh = clean_user_facing_text(str(rq.get("current_behavior") or "").strip())
        req_chg = clean_user_facing_text(str(rq.get("requested_change") or "").strip())
        if not req_chg or is_greeting_or_chatter(req_chg):
            continue
        norm_rq = " ".join(f"{area} {field_lbl} {req_chg}".lower().split())
        if norm_rq in seen_req:
            continue
        seen_req.add(norm_rq)
        ev_rq = str(rq.get("evidence_quote") or req_chg).strip()
        _, seg_sec, seg_spk, seg_txt = _match_segment(segs, ev_rq, str(rq.get("timestamp_str") or ""))
        ts_clean = _fmt_mmss(seg_sec) if segs else str(rq.get("timestamp_str") or "00:00")
        rq_stat = str(rq.get("status") or "requested").strip().lower()
        if rq_stat not in valid_req_statuses:
            rq_stat = "requested"
        if rq_stat == "confirmed" and _PROVISIONAL_DECISION_RE.search(f"{req_chg} {ev_rq} {seg_txt}"):
            rq_stat = "proposed"
        clean_reqs.append({
            "area": area or "General",
            "field_label": field_lbl or "—",
            "current_behavior": cur_beh,
            "requested_change": req_chg,
            "status": rq_stat,
            "timestamp_str": ts_clean,
            "timestamp_sec": seg_sec,
            "evidence_quote": str(rq.get("evidence_quote") or seg_txt or "").strip()[:220],
        })
        report["verified_claims"] += 1
    out["requirements_specs"] = clean_reqs

    # 2C. Verify Options & Trade-offs (strict explicit-rejection guard: never falsely reject valid/complementary capabilities!)
    raw_opts = list(out.get("options_discussed") or [])
    clean_opts: List[Dict[str, Any]] = []
    seen_opt: set[str] = set()
    valid_opt_statuses = ("proposed", "exploring", "selected", "complementary", "not_selected", "rejected")
    for op in raw_opts:
        if not isinstance(op, dict):
            continue
        opt_name = clean_user_facing_text(str(op.get("option") or "").strip())
        opt_desc = clean_user_facing_text(str(op.get("description") or "").strip())
        opt_cons = clean_user_facing_text(str(op.get("considerations") or "").strip())
        if not (opt_name or opt_desc) or is_greeting_or_chatter(opt_name or opt_desc):
            continue
        norm_op = " ".join(f"{opt_name} {opt_desc}".lower().split())
        if norm_op in seen_opt:
            continue
        seen_opt.add(norm_op)
        ev_op = str(op.get("evidence_quote") or opt_desc or opt_name).strip()
        op_idx, seg_sec, _, seg_txt = _match_segment(segs, ev_op, str(op.get("timestamp_str") or ""))
        ts_clean = _fmt_mmss(seg_sec) if segs else str(op.get("timestamp_str") or "00:00")
        op_stat = str(op.get("status") or "exploring").strip().lower()
        if op_stat not in valid_opt_statuses:
            op_stat = "exploring"
        op_win_parts = [opt_name, opt_desc, opt_cons, ev_op, seg_txt]
        if op_idx >= 0 and (op_idx + 1) < len(segs):
            if abs(float(segs[op_idx + 1].get("start_time") or seg_sec) - float(segs[op_idx].get("end_time") or seg_sec)) <= 15.0:
                op_win_parts.append(str(segs[op_idx + 1].get("text") or ""))
        op_probe = " ".join(p for p in op_win_parts if p)
        if op_stat == "selected" and _PROVISIONAL_DECISION_RE.search(f"{opt_desc} {ev_op} {seg_txt}"):
            op_stat = "exploring"
        elif op_stat == "rejected":
            # NEVER stamp an approach/capability as Rejected without explicit rejection evidence!
            has_explicit_rej = bool(_EXPLICIT_REJECTION_RE.search(f"{ev_op} {seg_txt}"))
            has_complementary = bool(_COMPLEMENTARY_CAPABILITY_RE.search(op_probe))
            if not has_explicit_rej:
                op_stat = "complementary" if has_complementary else "not_selected"
                report["decision_downgrades"] += 1
            elif has_complementary and not _EXPLICIT_REJECTION_RE.search(seg_txt):
                op_stat = "complementary"
                report["decision_downgrades"] += 1
        clean_opts.append({
            "option": opt_name or "Option",
            "description": opt_desc,
            "considerations": opt_cons,
            "status": op_stat,
            "timestamp_str": ts_clean,
            "timestamp_sec": seg_sec,
            "evidence_quote": str(op.get("evidence_quote") or seg_txt or "").strip()[:220],
        })
        report["verified_claims"] += 1
    out["options_discussed"] = clean_opts

    # 3. Verify Action Items (strict owner attribution, team grounding, commitment kind & deadline guard)
    raw_actions = list(out.get("action_items") or [])
    clean_actions: List[Dict[str, Any]] = []
    seen_act: set[str] = set()
    valid_ckinds = ("deliverable", "timeline_update", "investigation", "conditional")
    for a in raw_actions:
        if not isinstance(a, dict):
            continue
        desc = re.sub(r"^review and address:\s*", "", str(a.get("description") or "").strip(), flags=re.IGNORECASE).strip()
        if not desc:
            continue
        norm_a = " ".join(desc.lower().split())
        if norm_a in seen_act:
            continue
        seen_act.add(norm_a)

        ev_a = str(a.get("evidence_quote") or desc).strip()
        seg_idx, seg_sec, seg_spk, seg_txt = _match_segment(segs, ev_a, str(a.get("timestamp_str") or ""))
        ts_clean = _fmt_mmss(seg_sec) if segs else str(a.get("timestamp_str") or "00:00")
        if ts_clean != str(a.get("timestamp_str") or ""):
            report["timestamp_snaps"] += 1

        window_txts = [
            f"{segs[j].get('speaker', '')}: {segs[j].get('text', '')}"
            for j in range(max(0, seg_idx - 1), min(len(segs), seg_idx + 2))
        ] if seg_idx >= 0 else [ev_a]
        window_blob = "\n".join(window_txts)

        raw_owner = a.get("owner")
        owner_s = str(raw_owner).strip() if raw_owner is not None else ""
        if owner_s.lower() in _NULL_TOKENS or "to be confirmed" in owner_s.lower():
            owner_s = ""

        # Normalize You (Mic) -> explicit local user name if self committed or directly accepted
        if owner_s.lower() in ("you", "you (mic)", "me", "speaker 0"):
            owner_s = self_owner_label

        has_local_mic_turns = any(
            ("you (mic)" in str(s.get("speaker") or "").lower())
            or (str(s.get("source_track") or "").lower() == "mic")
            for s in segs
        )

        # Owner verification guard against evidence
        owner_type_hint = str(a.get("owner_type") or "").strip().lower()
        explicit_team_owner = bool(
            owner_s
            and (
                owner_type_hint == "team"
                or any(k in owner_s.lower() for k in ("team", "department", "merchandising", "wfx", "customer", "client"))
            )
        )
        if owner_s and not explicit_team_owner:
            # Passive/collective language without a clear first-person commitment should NOT keep a guessed person owner
            if _COLLECTIVE_OR_PASSIVE_RE.search(seg_txt) and not _EXPLICIT_SELF_COMMIT_RE.search(window_blob):
                owner_s = ""
                report["owner_downgrades"] += 1
            elif owner_s.lower() == self_owner_label.lower():
                is_mic_turn = has_local_mic_turns and (
                    ("you (mic)" in seg_spk.lower())
                    or any("you (mic):" in ln.lower() and bool(_EXPLICIT_SELF_COMMIT_RE.search(ln)) for ln in window_txts)
                )
                has_self = has_local_mic_turns and bool(_EXPLICIT_SELF_COMMIT_RE.search(window_blob)) and is_mic_turn
                has_direct_req = (
                    has_local_mic_turns
                    and bool(re.search(r"\b(?:want you to|you should|you can share)\b", window_blob, re.IGNORECASE))
                    and ("you (mic)" in window_blob.lower())
                )
                has_named_assign = bool(
                    re.search(rf"\b{re.escape(self_owner_label.lower())}\s+(?:will|shall|needs?\s+to|to)\b", window_blob, re.IGNORECASE)
                )
                if not (has_self or has_direct_req or has_named_assign):
                    owner_s = ""
                    report["owner_downgrades"] += 1
                else:
                    report["owner_self_resolved"] += 1
            else:
                # Reject hallucinated 3rd-party person owners absent from speakers, calendar roster, and transcript text
                owner_parts = [p for p in re.findall(r"[a-z]{2,}", owner_s.lower()) if p not in ("mr", "ms", "dr")]
                grounded_haystack = (
                    f"{' '.join(str(s.get('speaker') or '') for s in segs)} "
                    f"{calendar_attendees} {calendar_organizer} "
                    f"{' '.join(str(s.get('text') or '') for s in segs)}"
                ).lower()
                if owner_parts and not any(
                    re.search(rf"\b{re.escape(part)}\b", grounded_haystack) for part in owner_parts
                ):
                    owner_s = ""
                    report["owner_downgrades"] += 1
        elif (not owner_s) and has_local_mic_turns and _EXPLICIT_SELF_COMMIT_RE.search(seg_txt) and "you (mic)" in seg_spk.lower() and "we'll" not in seg_txt.lower():
            owner_s = self_owner_label
            report["owner_self_resolved"] += 1

        # Grounded team-level fallback (replaces generic Speaker N or team-attributed 'we' without violating muted-user/passive guards)
        prev_owner = owner_s
        owner_s, owner_type = _resolve_grounded_team_owner(
            owner_s=owner_s,
            owner_type_hint=owner_type_hint,
            desc=desc,
            seg_spk=seg_spk,
            seg_txt=seg_txt,
            window_blob=window_blob,
            team_hints=team_hints,
            has_local_mic_turns=has_local_mic_turns,
        )
        if owner_type == "team" and not prev_owner:
            report["owner_team_resolved"] += 1

        # Commitment kind & condition classification
        raw_ckind = str(a.get("commitment_kind") or "").strip().lower()
        cond_val = str(a.get("condition") or "").strip()
        if cond_val.lower() in _NULL_TOKENS:
            cond_val = ""

        ev_plus_seg = f"{ev_a} {seg_txt}"
        if raw_ckind in valid_ckinds:
            commitment_kind = raw_ckind
        elif _TIMELINE_UPDATE_RE.search(desc):
            commitment_kind = "timeline_update"
        elif _CONDITIONAL_ACTION_RE.search(f"{desc} {ev_plus_seg}"):
            commitment_kind = "conditional"
        elif _INVESTIGATION_ACTION_RE.search(desc):
            commitment_kind = "investigation"
        else:
            commitment_kind = "deliverable"

        if commitment_kind == "deliverable" and _TIMELINE_UPDATE_RE.search(desc):
            commitment_kind = "timeline_update"
        elif commitment_kind == "deliverable" and _CONDITIONAL_ACTION_RE.search(desc):
            commitment_kind = "conditional"
        elif commitment_kind == "deliverable" and _INVESTIGATION_ACTION_RE.search(desc):
            commitment_kind = "investigation"

        if commitment_kind == "conditional" and not cond_val:
            m_cond = _CONDITIONAL_ACTION_RE.search(f"{desc} {ev_plus_seg}")
            if m_cond:
                cond_val = m_cond.group(0).strip()

        raw_due = a.get("due_date_text") or a.get("due_date")
        due_s = str(raw_due).strip() if raw_due is not None else ""
        if due_s.lower() in _NULL_TOKENS:
            due_s = ""

        # Timeline-vs-Delivery Deadline Guard:
        # If the task is a build/change deliverable (not a timeline update), but the evidence quote
        # ONLY talks about providing a timeline/estimate by that date, do NOT attach the timeline-update
        # date as the delivery deadline of the engineering/build task!
        ctx_str = str(a.get("context") or "").strip()
        if (
            due_s
            and commitment_kind == "deliverable"
            and not _TIMELINE_UPDATE_RE.search(desc)
            and _TIMELINE_UPDATE_RE.search(ev_plus_seg)
            and not re.search(r"\b(?:deliver|complete|deploy|finish|release|ship|go\s+live|launch)\s+by\b", ev_plus_seg, re.IGNORECASE)
        ):
            due_res_note = resolve_deadline_expression(due_s, meeting_timestamp=meeting_timestamp, timezone=timezone)
            ref_dt = due_res_note.get("resolved_date") or due_s
            note_add = f"Timeline update targeted for {ref_dt}; final delivery date TBD."
            ctx_str = f"{ctx_str} ({note_add})".strip() if ctx_str else note_add
            due_s = ""
            report["deadline_guards"] += 1

        due_res = resolve_deadline_expression(due_s, meeting_timestamp=meeting_timestamp, timezone=timezone) if due_s else {}
        if due_res.get("resolution_status") == "ambiguous":
            resolved_due = None
        else:
            resolved_due = due_res.get("resolved_date") or (due_s if due_s else None)

        raw_prio = a.get("priority")
        prio_s = str(raw_prio).strip().capitalize() if raw_prio is not None else ""
        priority = prio_s if prio_s in ("High", "Medium", "Low") else None

        ctype = str(a.get("confirmation_state") or a.get("commitment_type") or "").strip().lower()
        if not owner_s:
            ctype = "needs_confirmation"
        elif commitment_kind == "conditional":
            ctype = "needs_confirmation"
        elif ctype not in ("confirmed_commitment", "suggested_action", "needs_confirmation"):
            ctype = "confirmed_commitment"

        clean_actions.append({
            "description": desc,
            "owner": owner_s if owner_s else None,
            "owner_type": owner_type,
            "commitment_kind": commitment_kind,
            "condition": cond_val or None,
            "due_date": resolved_due,
            "due_date_text": due_s or None,
            "due_date_resolution": due_res if due_res else "",
            "priority": priority,
            "commitment_type": ctype,
            "confirmation_state": ctype,
            "related_topic": str(a.get("related_topic") or "").strip(),
            "context": ctx_str,
            "timestamp_str": ts_clean,
            "timestamp_sec": seg_sec,
            "evidence_quote": str(a.get("evidence_quote") or seg_txt or "").strip()[:220],
            "speaker": seg_spk,
        })
        report["verified_claims"] += 1
    out["action_items"] = clean_actions

    # 4. Verify Decisions (Chain-of-Fields speaker_modality + expanded provisional hedging guard)
    raw_decs = list(out.get("decisions") or [])
    clean_decs: List[Dict[str, Any]] = []
    seen_dec: set[str] = set()
    valid_cats = ("Strategic", "Technical", "Product", "Budget", "Process", "General")
    valid_states = ("confirmed", "proposed", "under_discussion", "rejected", "pending_confirmation")
    for d in raw_decs:
        if not isinstance(d, dict):
            continue
        dec_txt = str(d.get("decision") or "").strip()
        if not dec_txt:
            continue
        norm_d = " ".join(dec_txt.lower().split())
        if norm_d in seen_dec or norm_d in seen_act:
            continue
        seen_dec.add(norm_d)

        ev_d = str(d.get("evidence_quote") or dec_txt).strip()
        seg_idx, seg_sec, seg_spk, seg_txt = _match_segment(segs, ev_d, str(d.get("timestamp_str") or ""))
        ts_clean = _fmt_mmss(seg_sec) if segs else str(d.get("timestamp_str") or "00:00")
        if ts_clean != str(d.get("timestamp_str") or ""):
            report["timestamp_snaps"] += 1

        # Scope hedging check to the matched segment (+ immediate reply within 12s, never unrelated segments minutes away)
        dec_window_parts = [dec_txt, ev_d]
        if seg_idx >= 0:
            dec_window_parts.append(seg_txt)
            cur_end = float(segs[seg_idx].get("end_time") or seg_sec)
            if (seg_idx + 1) < len(segs):
                nxt_start = float(segs[seg_idx + 1].get("start_time") or seg_sec)
                if abs(nxt_start - cur_end) <= 12.0:
                    dec_window_parts.append(str(segs[seg_idx + 1].get("text") or ""))
        full_dec_probe = " ".join(p for p in dec_window_parts if p)

        stat = str(d.get("status") or "proposed").strip().lower()
        if stat not in valid_states:
            stat = "proposed"
        modality = str(d.get("speaker_modality") or "").strip().lower()

        # Robotic "Confirm if/whether..." is ALWAYS pending_confirmation, never confirmed!
        if re.match(r"^\s*confirm\s+(?:if|whether)\b", dec_txt, re.IGNORECASE):
            if stat == "confirmed":
                stat = "pending_confirmation"
                report["decision_downgrades"] += 1
            dec_txt = re.sub(r"^\s*confirm\s+(?:if|whether)\s+", "Verify whether ", dec_txt, flags=re.IGNORECASE)
        elif re.match(r"^\s*confirm\s+(?:that\s+|to\s+)?", dec_txt, re.IGNORECASE):
            rest_d = re.sub(r"^\s*confirm\s+(?:that\s+|to\s+)?", "", dec_txt, flags=re.IGNORECASE).strip()
            if rest_d:
                dec_txt = rest_d[0].upper() + rest_d[1:]

        # Chain-of-Fields modality enforcement: non-agreed modalities cannot remain 'confirmed'
        # AND rejected decisions require explicit rejection evidence in the transcript!
        if stat == "rejected" and segs and not _EXPLICIT_REJECTION_RE.search(f"{ev_d} {seg_txt}"):
            stat = "under_discussion" if _COMPLEMENTARY_CAPABILITY_RE.search(full_dec_probe) else "proposed"
            if modality == "rejected":
                modality = "proposed_option"
            report["decision_downgrades"] += 1
        elif stat == "confirmed" and modality in ("proposed_option", "exploring", "customer_request", "conditional"):
            if modality == "conditional":
                stat = "pending_confirmation"
            elif modality == "exploring":
                stat = "under_discussion"
            else:
                stat = "proposed"
            report["decision_downgrades"] += 1
        elif stat == "confirmed":
            # Distinguish genuine deferral/hedging from natural affirmative phrasing like "Yeah, we do want..." or "I think just children is fine — okay great"
            has_deferral = bool(_DEFERRAL_PUSHBACK_RE.search(full_dec_probe))
            has_provisional = bool(_PROVISIONAL_DECISION_RE.search(f"{dec_txt} {ev_d} {seg_txt}"))
            if has_deferral or has_provisional:
                low_p = full_dec_probe.lower()
                if any(k in low_p for k in ("until", "confirm", "validate", "approval", "depends on", "if we decide", "check with", "talk with", "talk to", "come back", "leave that flag", "pending")):
                    stat = "pending_confirmation"
                elif any(k in low_p for k in ("explore", "exploring", "thinking of", "considering", "look into", "evaluate", "revisit")):
                    stat = "under_discussion"
                else:
                    stat = "proposed"
                report["decision_downgrades"] += 1

        cat = str(d.get("category") or "General").strip().capitalize()
        if cat not in valid_cats:
            cat = "General"
        evo = str(d.get("evolution_relationship") or "new").strip().lower()
        if evo not in ("new", "repeated", "superseded", "reversed"):
            evo = "new"
        spk = str(d.get("speaker") or seg_spk or "").strip()
        if spk.lower() in ("you", "you (mic)") and self_owner_label != "You (Mic)":
            spk = self_owner_label
        # Never falsely attribute a remote system-track decision to the local user
        if seg_spk and "you (mic)" not in seg_spk.lower() and spk.lower() in (self_owner_label.lower(), "you (mic)", "you"):
            spk = "" if _GENERIC_SPEAKER_RE.match(seg_spk) else seg_spk

        clean_decs.append({
            "decision": dec_txt,
            "status": stat,
            "decision_state": stat,
            "speaker_modality": modality or ("explicitly_agreed" if stat == "confirmed" else "proposed_option"),
            "category": cat,
            "evolution_relationship": evo,
            "speaker": spk or seg_spk,
            "participants": list(d.get("participants") or ([spk] if spk else [])),
            "context": str(d.get("context") or "").strip(),
            "rationale": str(d.get("rationale") or "").strip(),
            "timestamp_str": ts_clean,
            "timestamp_sec": seg_sec,
            "evidence_quote": str(d.get("evidence_quote") or seg_txt or "").strip()[:220],
        })
        report["verified_claims"] += 1
    out["decisions"] = clean_decs

    # 5. Snap timestamps for follow_ups & cross-deduplicate internally, against action_items, and against risk mitigations
    clean_fus: List[Dict[str, Any]] = []
    seen_fu_texts: List[str] = []
    act_descs = [a["description"] for a in clean_actions]
    risk_mits = [r["mitigation"] for r in clean_risks if r.get("mitigation")]
    for f in list(out.get("follow_ups") or []):
        if not isinstance(f, dict) or not str(f.get("item") or "").strip():
            continue
        item_txt = str(f.get("item")).strip()
        norm_fu = " ".join(item_txt.lower().split())
        if any(norm_fu == " ".join(prev.lower().split()) or _token_jaccard(item_txt, prev) >= 0.60 for prev in seen_fu_texts):
            report["followups_deduped"] += 1
            continue
        # Suppress duplicate follow-ups that already appear verbatim or near-identically in action_items or risk mitigations
        if any(
            norm_fu == " ".join(ad.lower().split()) or _token_jaccard(item_txt, ad) >= 0.58
            for ad in act_descs
        ) or any(
            norm_fu == " ".join(rm.lower().split()) or _token_jaccard(item_txt, rm) >= 0.62
            for rm in risk_mits
        ):
            report["followups_deduped"] += 1
            continue
        seen_fu_texts.append(item_txt)
        raw_own = f.get("owner")
        own_s = str(raw_own).strip() if raw_own is not None else ""
        if own_s.lower() in _NULL_TOKENS or _GENERIC_SPEAKER_RE.match(own_s):
            own_s = ""
        elif own_s.lower() in ("you", "you (mic)"):
            own_s = self_owner_label
        _, seg_sec, _, seg_txt = _match_segment(segs, str(f.get("evidence_quote") or item_txt), str(f.get("timestamp_str") or ""))
        clean_fus.append({
            "item": item_txt,
            "category": str(f.get("category") or "pending_confirmation").strip(),
            "owner": own_s if own_s else None,
            "timestamp_str": _fmt_mmss(seg_sec) if segs else str(f.get("timestamp_str") or "00:00"),
            "timestamp_sec": seg_sec,
            "evidence_quote": str(f.get("evidence_quote") or seg_txt or "").strip()[:200],
        })
    out["follow_ups"] = clean_fus

    # 6. Sanitize Key Discussion Points, Topics & Executive/Detailed Summaries (zero greetings/timestamps in prose)
    for sum_k in ("suggested_title", "brief_summary", "detailed_summary", "executive_summary", "meeting_purpose", "business_context", "overall_outcome"):
        if sum_k in out and isinstance(out[sum_k], str) and out[sum_k].strip():
            out[sum_k] = clean_user_facing_text(out[sum_k])

    clean_kps: List[Dict[str, Any]] = []
    for kp in list(out.get("key_discussion_points") or []):
        if not isinstance(kp, dict):
            continue
        top = clean_user_facing_text(str(kp.get("topic") or ""))
        sm = clean_user_facing_text(str(kp.get("summary") or ""))
        if not (top or sm) or is_greeting_or_chatter(sm or top):
            continue
        clean_kps.append({**kp, "topic": top, "summary": sm})
    if "key_discussion_points" in out:
        out["key_discussion_points"] = clean_kps

    clean_topics: List[Dict[str, Any]] = []
    for top in list(out.get("topics") or []):
        if not isinstance(top, dict):
            continue
        ttl = clean_user_facing_text(str(top.get("title") or ""))
        sm = clean_user_facing_text(str(top.get("summary") or ""))
        if not (ttl or sm) or (is_greeting_or_chatter(ttl) and is_greeting_or_chatter(sm)):
            continue
        details = [
            clean_user_facing_text(str(d))
            for d in (top.get("details") or [])
            if str(d).strip() and not is_greeting_or_chatter(str(d))
        ]
        clean_topics.append({**top, "title": ttl or "Discussion Topic", "summary": sm, "details": details})
    if "topics" in out:
        out["topics"] = clean_topics

    out["team_hints"] = team_hints
    out["verification_report"] = report
    return out, report
