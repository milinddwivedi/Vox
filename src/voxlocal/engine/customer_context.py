"""
VOX Customer Context, Cross-Meeting Continuity, Participant Disambiguation & Query Validation Engine.

Provides 100% local, evidence-based intelligence across multi-customer meeting histories:
1. Customer / Account Graph: Groups recurring meetings per customer/account while strictly isolating
   external customer contexts from one another and separating internal multi-customer syncs.
2. Participant Disambiguation: Tracks real human participants and their customer associations across
   all meetings. Never guesses when multiple people share a first/partial name (e.g. Suzie Lee @ Avara
   vs Suzie Mills @ ABC vs Suzie Kelt @ Everlane) — asks concise clarification with 1-click options,
   and seamlessly resolves follow-up replies.
3. Question Relevance & Validation: Distinguishes genuine meeting questions from keyboard gibberish,
   unsupported external actions, or unrelated world-trivia queries without ever rejecting a topic that
   actually appears in the user's meetings.
4. Customer Continuity & Pre-Meeting Briefings: Synthesizes evidence-based customer history (past
   sessions, real participants, confirmed vs proposed/unresolved decisions, reconciled open commitments,
   risks/concerns, conflicting statements, and clearly-labeled suggested agenda items).
"""

from __future__ import annotations

import json
import re
from dataclasses import dataclass, field
from datetime import datetime
from typing import Any, Dict, List, Optional, Sequence, Set, Tuple

from voxlocal.storage.exporter import format_seconds_hms

# Generic/placeholder speaker labels that must NEVER be treated as real human participant identities
_GENERIC_SPEAKER_RE = re.compile(
    r"^(?:speaker\s*\d*|unknown(?:\s+speaker)?|participant\s*\d*|attendee\s*\d*|"
    r"you(?:\s*\(mic\))?|mic|system|remote|guest\s*\d*|host|unassigned|owner\s+needed|"
    r"team|all|everyone|none|null|n/a|meeting|decision|action\s+item.*|—|-)$",
    re.IGNORECASE,
)

# Common internal/own-company sync title cues (these may discuss MULTIPLE customers in one call)
_INTERNAL_SYNC_RE = re.compile(
    r"\b(?:acct\s*mgmt|account\s*management|daily\s*scrum|standup|stand-up|sprint\s*planning|"
    r"internal\s*(?:sync|meeting|call|review)|all\s*hands|team\s*sync|planning,\s*training|"
    r"staff\s*meeting|leadership\s*sync|weekly\s*internal|ops\s*sync|engineering\s*sync)\b",
    re.IGNORECASE,
)

# Dotted-initial or short-initial person names (e.g. "Rumjhum.R", "R. Kumar", "J. Smith", "Priya S.")
_DOTTED_PERSON_NAME_RE = re.compile(
    r"^(?:[A-Z][a-z]{2,}\s*\.\s*[A-Z]\.?|[A-Z]\.\s*(?:[A-Z]\.\s*)?[A-Z][a-z]{2,}|[A-Z][a-z]{2,}\s+[A-Z]\.)$"
)

# 1:1 / personal check-in tail cues when split via "-" or ":" (e.g. "Astha Dhiman - 1:1")
_PERSON_1ON1_TAIL_RE = re.compile(
    r"\b(?:1[:\-]1|1\s*on\s*1|one[- ]on[- ]one|catch[- ]?up|check[- ]?in|quick\s+(?:chat|sync|call)|connect)\b",
    re.IGNORECASE,
)

# Org/company tokens that indicate an organization rather than a person's name
_ORG_WORD_TOKENS: Set[str] = {
    "group", "inc", "corp", "co", "llc", "ltd", "labs", "brand", "brands", "studio",
    "ligne", "eyewear", "bikini", "apparel", "fashion", "tech", "systems", "retail",
    "solutions", "partners", "holdings", "ventures", "global", "industries", "media",
    "design", "designs", "collective", "supply", "goods", "wear", "clothing", "denim",
}


def _looks_like_person_title(text: str) -> bool:
    """Return True when a cleaned title strongly resembles a person name (e.g. 'Astha Dhiman', 'Rumjhum.R')."""
    s = str(text or "").strip()
    if not s:
        return False
    if _DOTTED_PERSON_NAME_RE.match(s):
        return True
    words = s.split()
    if len(words) == 2:
        if any(w.lower().strip(".,") in _ORG_WORD_TOKENS for w in words):
            return False
        if any(w.isupper() and len(w) >= 2 for w in words):
            return False
        if all(len(w) >= 2 and w[0].isupper() and w[1:].islower() and w.isalpha() for w in words):
            return True
    return False


# Generic meeting words stripped when extracting a Customer/Account name from a meeting title
_TITLE_NOISE_TAIL_RE = re.compile(
    r"\b(?:weekly|daily|bi-?weekly|monthly|quarterly|kickoff|kick-off|sync|meeting|call|session|"
    r"review|check-?in|checkin|follow-?up|followup|catch-?up|catchup|demo|onboarding|implementation|"
    r"planning|training|update|status|workshop|standup|scrum|discussion|alignment|intro|introduction|"
    r"q[1-4]|20\d{2}|cut\s+ticket|article\s+coding|logic|connector|ns\s+connector|support|escalation)\b.*$",
    re.IGNORECASE,
)

# Personal / free email domains excluded when inferring external customer organizations
_FREE_EMAIL_DOMAINS: Set[str] = {
    "gmail.com", "googlemail.com", "outlook.com", "hotmail.com", "live.com", "msn.com",
    "yahoo.com", "icloud.com", "me.com", "mac.com", "proton.me", "protonmail.com",
    "aol.com", "zoho.com", "yandex.com", "mail.com",
}

# Common vendor / host company suffixes stripped when splitting "Customer x Vendor" or "Customer - Vendor"
_DEFAULT_OWN_ORG_TOKENS: Set[str] = {"wfx", "vox", "voxlocal"}

# Continuity / rebriefing cues that expect customer context when asked in Overall scope
_CONTINUITY_PROMPTS_RE = re.compile(
    r"\b(?:what\s+did\s+we\s+discuss\s+last\s+time|"
    r"what\s+(?:is|are|remains?)\s+still\s+pending|"
    r"what\s+did\s+we\s+promise|"
    r"prepare\s+(?:me\s+)?for\s+(?:the\s+|my\s+)?(?:next\s+)?(?:[A-Za-z0-9&'.\-]+\s+){0,4}(?:meeting|call|sync)|"
    r"brief\s+me\s+(?:for|on|before)|"
    r"pre-?meeting\s+brief(?:ing)?|"
    r"rebrief|re-?brief|"
    r"catch\s+me\s+up\s+on|"
    r"where\s+did\s+we\s+leave\s+off|"
    r"what\s+do\s+we\s+owe|"
    r"pending\s+(?:with|for)\s+|"
    r"last\s+time\s+we\s+(?:met|spoke|talked))\b",
    re.IGNORECASE,
)

# Unanchored pronoun continuity queries ("what did we promise them?", "prepare me for the next meeting")
_UNANCHORED_CONTINUITY_RE = re.compile(
    r"^(?:what\s+did\s+we\s+(?:promise|agree\s+with|commit\s+to|tell|owe)\s+them|"
    r"what(?:'s|\s+is|\s+are)\s+still\s+pending\s+with\s+them|"
    r"what\s+did\s+we\s+discuss\s+last\s+time|"
    r"where\s+did\s+we\s+leave\s+off|"
    r"(?:please\s+)?prepare\s+me\s+for\s+(?:the\s+|my\s+)?next\s+(?:meeting|call|sync)|"
    r"(?:give\s+me\s+a\s+)?pre-?meeting\s+brief(?:ing)?|"
    r"brief\s+me\s+for\s+(?:the\s+|my\s+)?next\s+(?:meeting|call|sync))[\s?!.]*$",
    re.IGNORECASE,
)

# Obviously off-topic / general-world / unsupported live-action patterns
_OFFTOPIC_WORLD_PATTERNS: Tuple[Tuple[re.Pattern, str], ...] = (
    (
        re.compile(
            r"\b(?:weather\s+in|forecast\s+(?:for|in)|temperature\s+in|is\s+it\s+raining|will\s+it\s+rain)\b",
            re.IGNORECASE,
        ),
        "live weather forecasts",
    ),
    (
        re.compile(
            r"\b(?:capital\s+of|population\s+of|president\s+of|prime\s+minister\s+of|"
            r"who\s+won\s+the\s+(?:(?:\d{4}|last|latest|recent)\s+)?(?:world\s+cup|super\s+bowl|oscar|oscars|election|ipl|nba|champions\s+league|olympics|world\s+series)|"
            r"tallest\s+mountain|distance\s+to\s+the\s+(?:moon|sun|mars)|"
            r"speed\s+of\s+light|boiling\s+point|periodic\s+table)\b",
            re.IGNORECASE,
        ),
        "general world trivia",
    ),
    (
        re.compile(
            r"\b(?:recipe\s+for|how\s+to\s+cook|how\s+do\s+i\s+(?:cook|bake)|ingredients\s+for)\b",
            re.IGNORECASE,
        ),
        "cooking recipes",
    ),
    (
        re.compile(
            r"\b(?:tell\s+me\s+a\s+joke|write\s+(?:a\s+)?(?:poem|haiku|song|story|limerick)\s+about|"
            r"sing\s+me\s+a\s+song|play\s+(?:chess|tic\s*tac\s*toe|a\s+game))\b",
            re.IGNORECASE,
        ),
        "creative entertainment outside your meetings",
    ),
    (
        re.compile(
            r"\b(?:stock\s+price\s+of|bitcoin\s+price|crypto\s+price|exchange\s+rate\s+for|"
            r"live\s+score|sports\s+score|latest\s+news\s+about)\b",
            re.IGNORECASE,
        ),
        "live internet data or market prices",
    ),
    (
        re.compile(
            r"^(?:book|reserve|order|buy|purchase)\s+(?:a\s+|an\s+|me\s+a\s+)?(?:flight|hotel|uber|cab|taxi|pizza|food|ticket)\b",
            re.IGNORECASE,
        ),
        "booking or purchasing external services",
    ),
    (
        re.compile(
            r"^(?:calculate|compute|solve|what\s+is)\s+\d[\d\s+\-*/^().%×÷]+\??$",
            re.IGNORECASE,
        ),
        "standalone math calculations unrelated to meeting figures",
    ),
)

# Unsupported direct execution requests (distinguish "send an email right now" vs "draft a follow-up email")
_UNSUPPORTED_EXEC_RE = re.compile(
    r"^(?:please\s+)?(?:actually\s+)?(?:send|dispatch|deliver|transmit)\s+(?:an?\s+|the\s+|this\s+)?"
    r"(?:email|mail|slack\s+message|teams\s+message|text|sms|whatsapp)\s+to\b",
    re.IGNORECASE,
)

# Common short valid words / meeting words so we NEVER misclassify valid short queries as gibberish
_VALID_SHORT_WORDS: Set[str] = {
    "hi", "hey", "ok", "yes", "no", "who", "why", "how", "what", "when", "where", "which",
    "all", "any", "sum", "recap", "risks", "tasks", "notes", "email", "brief", "help",
    "next", "last", "open", "done", "due", "own", "said", "call", "calls", "sync", "plan",
    "cost", "price", "sku", "bom", "plm", "wfx", "mcp", "sql", "api", "pdf", "csv", "soc2",
    "qa", "ui", "ux", "id", "it", "is", "are", "was", "did", "can", "you", "me", "my", "our",
    "we", "us", "they", "them", "this", "that", "one", "two", "three", "first", "second", "third",
    "more", "less", "list", "show", "tell", "give", "find", "check", "draft", "write", "compare",
    "status", "update", "owners", "owner", "items", "action", "actions", "agenda", "topics",
    "client", "clients", "vendor", "account", "meeting", "meetings", "decision", "decisions",
    "pending", "blocked", "blocker", "blockers", "promise", "promised", "commit", "commits",
    "summary", "timeline", "deadline", "deadlines", "changes", "issues", "problem", "problems",
    "prepare", "briefing", "follow", "followup", "customer", "customers", "speakers", "speaker",
}

_DISAMBIG_SPEAKER_QUERY_RE = re.compile(
    r"\b(?:what\s+did\s+|who\s+is\s+|did\s+|has\s+|was\s+|is\s+|from\s+|by\s+|for\s+|with\s+|about\s+|"
    r"assigned\s+to\s+|owned\s+by\s+|actions?\s+for\s+|tasks?\s+for\s+|commits?\s+(?:from|by)\s+|"
    r"updates?\s+from\s+|say|said|spoke|mention|mentioned|promise|promised|agree|agreed|commit|committed)\b",
    re.IGNORECASE,
)


def is_real_person_name(name: str) -> bool:
    """Return True only when `name` looks like an actual human name rather than 'Speaker 1' or a team."""
    clean = str(name or "").strip()
    if not clean or len(clean) < 2 or len(clean) > 60:
        return False
    if _GENERIC_SPEAKER_RE.match(clean):
        return False
    low = clean.lower()
    if any(low.endswith(suf) for suf in (" team", " group", " dept", " department", " inc", " llc", " corp", " ltd")):
        return False
    if re.search(r"\d{2,}", clean):
        return False
    # Reject generic role-only labels
    if low in {
        "customer", "client", "vendor", "admin", "manager", "developer", "engineer",
        "sales", "support", "merchandising", "design", "operations", "product", "finance",
        "leadership", "management", "everyone", "somebody", "someone", "speaker",
    }:
        return False
    return bool(re.search(r"[A-Za-z]{2,}", clean))


def _normalize_key(text: str) -> str:
    return re.sub(r"[^a-z0-9]+", " ", str(text or "").lower()).strip()


def _format_short_date(raw_dt: str) -> str:
    s = str(raw_dt or "").strip()
    if not s:
        return ""
    for fmt, n in (("%Y-%m-%d %H:%M:%S", 19), ("%Y-%m-%dT%H:%M:%S", 19), ("%Y-%m-%d", 10)):
        try:
            dt = datetime.strptime(s[:n], fmt)
            return f"{dt.strftime('%b')} {dt.day}"
        except Exception:
            continue
    return s[:10]


def _extract_domain_org(email: str, own_domains: Set[str]) -> str:
    s = str(email or "").strip().lower()
    m = re.search(r"@([a-z0-9.\-]+\.[a-z]{2,})", s)
    if not m:
        return ""
    dom = m.group(1)
    if dom in _FREE_EMAIL_DOMAINS or dom in own_domains:
        return ""
    root = dom.split(".")[0]
    if len(root) < 2 or root in _DEFAULT_OWN_ORG_TOKENS:
        return ""
    if len(root) <= 3:
        return root.upper()
    return root.replace("-", " ").title()


def _parse_attendee_names_and_domains(raw_val: Any) -> Tuple[List[str], List[str]]:
    """Extract (human_names, emails) from calendar_attendees / calendar_organizer / live_participants_json."""
    names: List[str] = []
    emails: List[str] = []
    if not raw_val:
        return names, emails

    items: List[Any] = []
    if isinstance(raw_val, list):
        items = raw_val
    elif isinstance(raw_val, str):
        txt = raw_val.strip()
        if not txt:
            return names, emails
        if txt.startswith("[") or txt.startswith("{"):
            try:
                parsed = json.loads(txt)
                items = parsed if isinstance(parsed, list) else [parsed]
            except Exception:
                items = [p.strip() for p in re.split(r"[,;\n]+", txt) if p.strip()]
        else:
            items = [p.strip() for p in re.split(r"[,;\n]+", txt) if p.strip()]

    for it in items:
        if isinstance(it, dict):
            nm = str(it.get("name") or it.get("display_name") or it.get("displayName") or "").strip()
            em = str(it.get("email") or it.get("address") or "").strip()
            if em and "@" in em:
                emails.append(em)
            if nm and is_real_person_name(nm):
                names.append(nm)
            elif em and "@" in em:
                local_part = em.split("@", 1)[0]
                guess = " ".join(p.capitalize() for p in re.split(r"[._\-]+", local_part) if len(p) >= 2 and p.isalpha())
                if is_real_person_name(guess):
                    names.append(guess)
        elif isinstance(it, str):
            s = it.strip()
            if not s:
                continue
            m_em = re.search(r"([A-Za-z0-9._%+\-]+@[A-Za-z0-9.\-]+\.[A-Za-z]{2,})", s)
            if m_em:
                emails.append(m_em.group(1))
            nm = re.sub(r"<[^>]+>", "", s).strip(" \"'()")
            nm = re.sub(r"\([^)]*\)", "", nm).strip()
            if "@" not in nm and is_real_person_name(nm):
                names.append(nm)
    return list(dict.fromkeys(names)), list(dict.fromkeys(emails))


def infer_customer_from_meeting(
    meeting: Dict[str, Any],
    *,
    own_org_tokens: Optional[Set[str]] = None,
    own_domains: Optional[Set[str]] = None,
) -> Tuple[str, str, str]:
    """
    Infer `(customer_key, display_name, kind)` for a meeting.
    `kind` is one of: `"customer"`, `"internal"`, `"person_1on1"`.
    """
    own_toks = {t.lower() for t in (own_org_tokens or _DEFAULT_OWN_ORG_TOKENS)}
    own_doms = {d.lower() for d in (own_domains or set())}
    title = str(meeting.get("title") or "").strip()

    # 1. Explicit internal multi-customer / operational sync detection
    if _INTERNAL_SYNC_RE.search(title):
        return "internal_syncs", "Internal & Account Management", "internal"

    # 2. Title patterns: "Customer x WFX - Weekly Meeting", "Customer - WFX Meeting", "Customer / WFX"
    if title:
        # Pattern A: "<Client> x <OwnOrg> ..." or "<Client> <> <OwnOrg>"
        m_x = re.match(r"^\s*([A-Za-z0-9&'. ]{2,42}?)\s+(?:x|×|<>|vs\.?|with|/)\s+([A-Za-z0-9&'. ]{2,32})", title, re.IGNORECASE)
        if m_x:
            left = m_x.group(1).strip(" -:|")
            right = m_x.group(2).strip(" -:|")
            left_l, right_l = left.lower(), right.lower()
            cand = right if left_l in own_toks else left
            cand = _TITLE_NOISE_TAIL_RE.sub("", cand).strip(" -:|")
            if cand and len(cand) >= 2 and cand.lower() not in own_toks:
                return _normalize_key(cand), cand, "customer"

        # Pattern B: "<Client> - <Topic / Meeting>" or "<Client>: <Topic>"
        parts = re.split(r"\s+[-–—:|]\s+", title, maxsplit=1)
        if len(parts) == 2:
            head = parts[0].strip(" -:|")
            tail = parts[1].strip()
            head_clean = _TITLE_NOISE_TAIL_RE.sub("", head).strip(" -:|")
            if head_clean and len(head_clean) >= 2 and head_clean.lower() not in own_toks:
                if not _INTERNAL_SYNC_RE.search(head_clean):
                    if _looks_like_person_title(head_clean) and (
                        _DOTTED_PERSON_NAME_RE.match(head_clean) or _PERSON_1ON1_TAIL_RE.search(tail)
                    ):
                        return _normalize_key(head_clean), head_clean, "person_1on1"
                    return _normalize_key(head_clean), head_clean, "customer"
            # If head was own org ("WFX - Strata Sync"), check tail
            if head.lower() in own_toks and tail:
                tail_clean = _TITLE_NOISE_TAIL_RE.sub("", tail).strip(" -:|")
                if tail_clean and len(tail_clean) >= 2 and tail_clean.lower() not in own_toks:
                    if _looks_like_person_title(tail_clean) and _DOTTED_PERSON_NAME_RE.match(tail_clean):
                        return _normalize_key(tail_clean), tail_clean, "person_1on1"
                    return _normalize_key(tail_clean), tail_clean, "customer"

        # Pattern C: Strip trailing meeting noise ("Strata Weekly Sync" -> "Strata")
        stripped = _TITLE_NOISE_TAIL_RE.sub("", title).strip(" -–—:|")
        if stripped and len(stripped) >= 2 and stripped.lower() not in own_toks:
            # Dotted/initial person names like "Rumjhum.R", "J. Smith", "Priya S." -> 1:1 person call
            if _DOTTED_PERSON_NAME_RE.match(stripped):
                return _normalize_key(stripped), stripped, "person_1on1"
            # Distinguish 1:1 person call ("Amar Vohra", "Astha Dhiman") vs organization ("JS Group", "Strata")
            words = stripped.split()
            looks_org = (
                (len(words) == 1 and "." not in stripped)
                or any(w.lower().strip(".,") in _ORG_WORD_TOKENS for w in words)
                or any(w.isupper() and len(w) >= 2 for w in words)
            )
            if looks_org:
                return _normalize_key(stripped), stripped, "customer"
            if _looks_like_person_title(stripped):
                return _normalize_key(stripped), stripped, "person_1on1"
            return _normalize_key(stripped), stripped, "customer"

    # 3. External calendar attendee email domain fallback
    _, emails_att = _parse_attendee_names_and_domains(meeting.get("calendar_attendees"))
    _, emails_org = _parse_attendee_names_and_domains(meeting.get("calendar_organizer"))
    for em in emails_att + emails_org:
        org = _extract_domain_org(em, own_doms)
        if org:
            return _normalize_key(org), org, "customer"

    return "general", "General Meetings", "internal"


@dataclass
class CustomerWorkspace:
    key: str
    display_name: str
    kind: str  # "customer" | "person_1on1" | "internal"
    meeting_ids: List[int] = field(default_factory=list)
    meetings: List[Dict[str, Any]] = field(default_factory=list)
    participants: List[str] = field(default_factory=list)
    open_actions_count: int = 0
    decisions_count: int = 0
    risks_count: int = 0
    total_duration_sec: float = 0.0
    last_meeting_date: str = ""
    aliases: Set[str] = field(default_factory=set)


@dataclass
class ParticipantRecord:
    canonical_name: str
    first_name: str
    last_name: str
    customer_keys: List[str] = field(default_factory=list)
    customer_names: List[str] = field(default_factory=list)
    meeting_ids: List[int] = field(default_factory=list)
    meeting_titles: List[str] = field(default_factory=list)
    latest_date: str = ""


def _collect_meeting_real_participants(db: Any, meeting: Dict[str, Any]) -> List[str]:
    """Collect deduplicated real human participant names for one meeting (filtering out 'Speaker N')."""
    mid = meeting.get("id")
    raw_names: List[str] = []

    # 1. Resolved speaker aliases
    alias_map: Dict[str, str] = {}
    if mid is not None and db is not None and hasattr(db, "get_speaker_aliases"):
        try:
            alias_map = db.get_speaker_aliases(int(mid)) or {}
            for disp in alias_map.values():
                if is_real_person_name(disp):
                    raw_names.append(str(disp).strip())
        except Exception:
            pass

    # 2. Calendar attendees, organizer, and live participants
    for fld in ("calendar_attendees", "calendar_organizer", "live_participants_json"):
        nms, _ = _parse_attendee_names_and_domains(meeting.get(fld))
        raw_names.extend(nms)

    # 3. Transcript speakers (resolved via aliases)
    if mid is not None and db is not None and hasattr(db, "get_meeting_speakers"):
        try:
            for sp in (db.get_meeting_speakers(int(mid)) or []):
                raw_s = str(sp.get("speaker") if isinstance(sp, dict) else sp).strip()
                resolved = alias_map.get(raw_s, raw_s)
                if is_real_person_name(resolved):
                    raw_names.append(resolved)
        except Exception:
            pass
    elif mid is not None and db is not None and hasattr(db, "get_meeting_segments"):
        try:
            seen_s: Set[str] = set()
            for seg in (db.get_meeting_segments(int(mid)) or []):
                raw_s = str(seg.get("speaker") or "").strip()
                resolved = alias_map.get(raw_s, raw_s)
                if resolved not in seen_s:
                    seen_s.add(resolved)
                    if is_real_person_name(resolved):
                        raw_names.append(resolved)
        except Exception:
            pass

    # 4. Decision speakers, action item owners, & verified participant knowledge items
    if mid is not None and db is not None:
        if hasattr(db, "list_decisions"):
            try:
                for d in (db.list_decisions(meeting_id=int(mid), limit=30) or []):
                    sp = str(d.get("speaker") or "").strip()
                    sp = alias_map.get(sp, sp)
                    if is_real_person_name(sp):
                        raw_names.append(sp)
            except Exception:
                pass
        if hasattr(db, "list_action_items"):
            try:
                for a in (db.list_action_items(meeting_id=int(mid), limit=40) or []):
                    ow = str(a.get("owner") or "").strip()
                    ow = alias_map.get(ow, ow)
                    if is_real_person_name(ow):
                        raw_names.append(ow)
            except Exception:
                pass
        if hasattr(db, "list_knowledge_items"):
            try:
                for ki in (db.list_knowledge_items(item_type="participant", meeting_id=int(mid), limit=25) or []):
                    raw_t = str(ki.get("title") or "").strip()
                    # Skip status phrases like "Amarat's Leave Status" or "Angie's Status"
                    if "'s " in raw_t or "’s " in raw_t or any(w in raw_t.lower() for w in ("status", "leave", "pto", "ooo", "vacation")):
                        continue
                    clean_t = re.sub(r"\s*\([^)]*\)\s*", " ", raw_t).strip(" -:|,.")
                    if clean_t and len(clean_t.split()) <= 3 and is_real_person_name(clean_t):
                        raw_names.append(clean_t)
            except Exception:
                pass

    # Deduplicate preserving fuller names when first name is already present ("Suzie" + "Suzie Lee" -> "Suzie Lee")
    dedup: List[str] = []
    seen_low: Set[str] = set()
    for nm in sorted(raw_names, key=lambda x: (-len(x.split()), -len(x), x.lower())):
        low = nm.lower()
        if low in seen_low:
            continue
        # If this is a single first name and a fuller name with the same first name is already in this meeting, skip bare duplicate
        if len(nm.split()) == 1 and any(ex.lower().startswith(low + " ") for ex in dedup):
            continue
        seen_low.add(low)
        dedup.append(nm)
    return dedup


def build_customer_workspace_index(
    db: Any,
    meetings: Optional[Sequence[Dict[str, Any]]] = None,
    meeting_ids: Optional[Sequence[int]] = None,
    own_org_tokens: Optional[Set[str]] = None,
) -> Dict[str, CustomerWorkspace]:
    """
    Build a dictionary of `{customer_key: CustomerWorkspace}` grouping meetings strictly by
    customer / account while separating internal multi-customer syncs.
    """
    if meetings is None:
        if db is None or not hasattr(db, "list_meetings"):
            return {}
        raw_m = db.list_meetings(limit=400) or []
        meetings = [m for m in raw_m if isinstance(m, dict)]
    if meeting_ids is not None:
        allowed = {int(x) for x in meeting_ids}
        meetings = [m for m in meetings if m.get("id") is not None and int(m["id"]) in allowed]

    workspaces: Dict[str, CustomerWorkspace] = {}
    for m in meetings:
        mid = m.get("id")
        if mid is None:
            continue
        mid_i = int(mid)
        ckey, cname, ckind = infer_customer_from_meeting(m, own_org_tokens=own_org_tokens)
        ws = workspaces.get(ckey)
        if ws is None:
            ws = CustomerWorkspace(key=ckey, display_name=cname, kind=ckind)
            ws.aliases.add(ckey)
            ws.aliases.add(cname.lower())
            workspaces[ckey] = ws
        else:
            # Prefer "customer" kind if one meeting had "X - WFX Meeting" and another had "X"
            if ckind == "customer" and ws.kind != "customer":
                ws.kind = "customer"
            # Prefer clean concise display name with proper casing
            if len(cname) < len(ws.display_name) and ckey in cname.lower():
                ws.display_name = cname

        ws.meeting_ids.append(mid_i)
        ws.meetings.append(m)
        ws.total_duration_sec += float(m.get("duration_sec") or 0.0)
        dt_str = str(m.get("created_at") or m.get("started_at") or "")
        if dt_str and (not ws.last_meeting_date or dt_str > ws.last_meeting_date):
            ws.last_meeting_date = dt_str

        # Collect real participants per customer workspace
        p_names = _collect_meeting_real_participants(db, m)
        for pn in p_names:
            if pn not in ws.participants:
                ws.participants.append(pn)

        # Aggregate counts strictly inside this customer's meetings
        if db is not None:
            if hasattr(db, "list_action_items"):
                try:
                    acts = db.list_action_items(meeting_id=mid_i, limit=100) or []
                    ws.open_actions_count += sum(
                        1 for a in acts
                        if str(a.get("status") or "pending").lower() in ("pending", "blocked", "reopened", "open")
                    )
                except Exception:
                    pass
            if hasattr(db, "list_decisions"):
                try:
                    ws.decisions_count += len(db.list_decisions(meeting_id=mid_i, limit=100) or [])
                except Exception:
                    pass
            if hasattr(db, "list_risks_and_blockers"):
                try:
                    ws.risks_count += len(db.list_risks_and_blockers(mid_i) or [])
                except Exception:
                    pass

    # Merge any workspace whose key is a strict prefix/word-match of another customer if same base account
    # (e.g. "strata eyewear" vs "strata") — keep strict so distinct customers never merge!
    for ws in workspaces.values():
        ws.meetings.sort(key=lambda x: str(x.get("created_at") or x.get("started_at") or ""), reverse=True)
        ws.meeting_ids = [int(m["id"]) for m in ws.meetings if m.get("id") is not None]
    return workspaces


def build_participant_directory(
    db: Any,
    meetings: Sequence[Dict[str, Any]],
    customer_index: Optional[Dict[str, CustomerWorkspace]] = None,
) -> List[ParticipantRecord]:
    """
    Build a cross-meeting participant directory mapping every real human participant to their
    customer/account associations and meeting IDs.

    Crucially keeps distinct people with the same first name separate:
    - Suzie Lee (Avara) != Suzie Mills (ABC) != Suzie Kelt (Everlane)
    - Even bare "Suzie" in Avara vs bare "Suzie" in ABC are kept as separate customer-scoped entries!
    """
    if customer_index is None:
        customer_index = build_customer_workspace_index(db, meetings=meetings)

    mid_to_customer: Dict[int, Tuple[str, str]] = {}
    for ckey, ws in customer_index.items():
        for mid in ws.meeting_ids:
            mid_to_customer[mid] = (ckey, ws.display_name)

    # First pass: collect (name, mid, title, dt, ckey, cname)
    appearances: List[Tuple[str, int, str, str, str, str]] = []
    for m in meetings:
        mid = m.get("id")
        if mid is None:
            continue
        mid_i = int(mid)
        m_title = str(m.get("title") or "Untitled Meeting").strip()
        m_dt = str(m.get("created_at") or m.get("started_at") or "")
        ckey, cname = mid_to_customer.get(mid_i, ("general", "General Meetings"))
        for pn in _collect_meeting_real_participants(db, m):
            appearances.append((pn, mid_i, m_title, m_dt, ckey, cname))

    # Group full names globally ("Suzie Lee" across multiple calls = 1 person),
    # while mononymous names ("Suzie") merge into a matching full name ONLY inside the SAME customer!
    by_full_key: Dict[str, ParticipantRecord] = {}
    full_by_first_and_cust: Dict[Tuple[str, str], str] = {}

    # Pass 1: multi-word full names
    for pn, mid_i, m_title, m_dt, ckey, cname in appearances:
        parts = pn.split()
        if len(parts) < 2:
            continue
        fkey = _normalize_key(pn)
        first = parts[0].lower()
        last = parts[-1].lower()
        rec = by_full_key.get(fkey)
        if rec is None:
            rec = ParticipantRecord(canonical_name=pn, first_name=first, last_name=last)
            by_full_key[fkey] = rec
        if ckey not in rec.customer_keys:
            rec.customer_keys.append(ckey)
            rec.customer_names.append(cname)
        if mid_i not in rec.meeting_ids:
            rec.meeting_ids.append(mid_i)
            rec.meeting_titles.append(m_title)
        if m_dt and (not rec.latest_date or m_dt > rec.latest_date):
            rec.latest_date = m_dt
        full_by_first_and_cust[(first, ckey)] = fkey

    # Pass 2: single-word first names (attach to same-customer full name if unique, else keep customer-scoped!)
    for pn, mid_i, m_title, m_dt, ckey, cname in appearances:
        parts = pn.split()
        if len(parts) != 1:
            continue
        first = parts[0].lower()
        existing_full = full_by_first_and_cust.get((first, ckey))
        if existing_full and existing_full in by_full_key:
            rec = by_full_key[existing_full]
        else:
            # Customer-scoped mononymous key so "Suzie @ Avara" and "Suzie @ ABC" NEVER collide!
            mkey = f"{first}::{ckey}"
            rec = by_full_key.get(mkey)
            if rec is None:
                rec = ParticipantRecord(canonical_name=pn, first_name=first, last_name="")
                by_full_key[mkey] = rec
        if ckey not in rec.customer_keys:
            rec.customer_keys.append(ckey)
            rec.customer_names.append(cname)
        if mid_i not in rec.meeting_ids:
            rec.meeting_ids.append(mid_i)
            rec.meeting_titles.append(m_title)
        if m_dt and (not rec.latest_date or m_dt > rec.latest_date):
            rec.latest_date = m_dt

    records = list(by_full_key.values())
    records.sort(key=lambda r: (-len(r.meeting_ids), r.canonical_name.lower()))
    return records


def match_customer_in_text(
    text: str,
    customer_index: Dict[str, CustomerWorkspace],
) -> List[CustomerWorkspace]:
    """Return matching CustomerWorkspace(s) explicitly referenced in `text`, longest/strongest match first."""
    q_low = str(text or "").strip().lower()
    if not q_low or not customer_index:
        return []
    matches: List[Tuple[int, CustomerWorkspace]] = []
    for ckey, ws in customer_index.items():
        if ckey in ("internal_syncs", "general"):
            continue
        c_low = ws.display_name.lower().strip()
        if len(c_low) < 2:
            continue
        if re.search(rf"(?<!\w){re.escape(c_low)}(?!\w)", q_low):
            matches.append((len(c_low) + 10, ws))
            continue
        # Handle multi-word customer name when user writes distinct first word ("La Ligne" or "Strata")
        c_words = [w for w in re.findall(r"[a-z0-9]+", c_low) if len(w) >= 4]
        if len(c_words) >= 2 and all(re.search(rf"(?<!\w){re.escape(w)}(?!\w)", q_low) for w in c_words):
            matches.append((sum(len(w) for w in c_words) + 5, ws))
    matches.sort(key=lambda x: (-x[0], -len(x[1].meeting_ids)))
    # Deduplicate
    seen: Set[str] = set()
    out: List[CustomerWorkspace] = []
    for _, ws in matches:
        if ws.key not in seen:
            seen.add(ws.key)
            out.append(ws)
    return out


def _extract_active_customer_from_history(
    conversation_history: Optional[Sequence[Any]],
    customer_index: Dict[str, CustomerWorkspace],
) -> Optional[CustomerWorkspace]:
    """Check the last 3 conversation turns for an already-established active customer."""
    if not conversation_history or not customer_index:
        return None
    for entry in reversed(list(conversation_history)[-3:]):
        if isinstance(entry, dict):
            txt = f"{entry.get('question') or entry.get('q') or ''} {entry.get('answer') or entry.get('a') or ''}"
        elif isinstance(entry, (tuple, list)) and entry:
            txt = " ".join(str(x or "") for x in entry[:2])
        else:
            continue
        matched = match_customer_in_text(txt, customer_index)
        if len(matched) == 1:
            return matched[0]
    return None


def resolve_disambiguation_followup(
    question: str,
    conversation_history: Optional[Sequence[Any]],
    customer_index: Dict[str, CustomerWorkspace],
    participants: Sequence[ParticipantRecord],
) -> Optional[Tuple[str, Optional[CustomerWorkspace], Optional[ParticipantRecord]]]:
    """
    If the previous assistant turn asked a disambiguation question (e.g. 'Which Suzie did you mean?
    1. Suzie Lee (Avara) ...') and the user replies briefly ('Suzie Lee', 'Avara', '1', 'the first one'),
    reconstruct the resolved query + exact CustomerWorkspace / ParticipantRecord!
    """
    if not conversation_history:
        return None
    last = list(conversation_history)[-1]
    if isinstance(last, dict):
        prev_q = str(last.get("question") or last.get("q") or "").strip()
        prev_a = str(last.get("answer") or last.get("a") or "").strip()
    elif isinstance(last, (tuple, list)) and len(last) >= 2:
        prev_q = str(last[0] or "").strip()
        prev_a = str(last[1] or "").strip()
    else:
        return None

    # Only trigger when the immediately preceding assistant response was a clarification prompt
    clarification_markers = (
        "which ", "could you clarify", "multiple people named", "which customer",
        "which account", "reply with the name", "reply with the customer",
    )
    if not any(mk in prev_a.lower() for mk in clarification_markers):
        return None

    q = str(question or "").strip()
    q_low = q.lower()
    if len(q.split()) > 8:
        return None

    # Parse numbered options from prev_a ("1. **Suzie Lee** — Avara" or "- **Avara**")
    numbered_opts: List[str] = []
    for ln in prev_a.splitlines():
        m_opt = re.match(r"^\s*(?:\d+\.|-|\*)\s+\*\*([^*]+)\*\*(.*)$", ln.strip())
        if m_opt:
            numbered_opts.append(f"{m_opt.group(1).strip()} {m_opt.group(2).strip()}".strip())

    # Ordinal reply ("1", "2", "the first one", "second")
    ord_map = {"1": 0, "first": 0, "the first": 0, "the first one": 0, "2": 1, "second": 1, "the second": 1, "the second one": 1, "3": 2, "third": 2, "the third": 2, "the third one": 2, "4": 3, "fourth": 3}
    chosen_opt_text = ""
    if q_low.strip(".!? ") in ord_map:
        idx = ord_map[q_low.strip(".!? ")]
        if 0 <= idx < len(numbered_opts):
            chosen_opt_text = numbered_opts[idx]

    probe = chosen_opt_text or q
    probe_low = probe.lower()

    # Check exact participant match first
    matched_person: Optional[ParticipantRecord] = None
    for p in participants:
        if p.canonical_name.lower() in probe_low:
            matched_person = p
            break
        if p.last_name and re.search(rf"(?<!\w){re.escape(p.last_name)}(?!\w)", probe_low):
            matched_person = p
            break

    matched_custs = match_customer_in_text(probe, customer_index)
    matched_cust = matched_custs[0] if matched_custs else None

    if matched_person is None and matched_cust is not None:
        # Check if a participant mentioned in prev_q belongs to this customer
        for p in participants:
            if matched_cust.key in p.customer_keys and re.search(rf"(?<!\w){re.escape(p.first_name)}(?!\w)", prev_q.lower()):
                matched_person = p
                break

    if matched_person is not None and matched_cust is None and matched_person.customer_keys:
        matched_cust = customer_index.get(matched_person.customer_keys[0])

    if matched_person is not None:
        c_label = matched_cust.display_name if matched_cust else (matched_person.customer_names[0] if matched_person.customer_names else "")
        resolved_q = f"{prev_q} (specifically {matched_person.canonical_name}" + (f" from {c_label}" if c_label else "") + ")"
        return resolved_q, matched_cust, matched_person

    if matched_cust is not None:
        resolved_q = f"{prev_q} (specifically for {matched_cust.display_name})"
        return resolved_q, matched_cust, None

    return None


def check_participant_or_customer_disambiguation(
    question: str,
    *,
    db: Any,
    meetings: Sequence[Dict[str, Any]],
    customer_index: Dict[str, CustomerWorkspace],
    participants: Sequence[ParticipantRecord],
    scoped_meeting: Optional[Dict[str, Any]] = None,
    conversation_history: Optional[Sequence[Any]] = None,
) -> Optional[Dict[str, Any]]:
    """
    Detect genuinely ambiguous participant or customer references and return a structured
    clarification response + clickable suggestion chips instead of guessing!

    Returns `None` when unambiguous (either only 1 match, customer/full name specified,
    single-meeting scope narrows it, or prior turn context resolves it).
    """
    q = str(question or "").strip()
    q_low = q.lower()
    if not q or not meetings:
        return None

    # 1. Explicit customer already mentioned in this question -> narrow participant candidates to that customer!
    explicit_customers = match_customer_in_text(q, customer_index)
    history_customer = None if explicit_customers else _extract_active_customer_from_history(conversation_history, customer_index)
    active_cust_keys: Optional[Set[str]] = None
    if explicit_customers:
        active_cust_keys = {ws.key for ws in explicit_customers}
    elif scoped_meeting is not None and scoped_meeting.get("id") is not None:
        # Single-meeting scope: check only participants inside that meeting
        smid = int(scoped_meeting["id"])
        cand_pool = [p for p in participants if smid in p.meeting_ids]
    else:
        cand_pool = list(participants)

    if scoped_meeting is None:
        if active_cust_keys:
            cand_pool = [p for p in participants if any(ck in active_cust_keys for ck in p.customer_keys)]
        elif history_customer is not None:
            # Only apply history customer if the question does NOT mention a person from outside that customer
            hist_pool = [p for p in participants if history_customer.key in p.customer_keys]
            if hist_pool:
                cand_pool = hist_pool
            else:
                cand_pool = list(participants)

    # 2. Participant Disambiguation (e.g. "What did Suzie say?" when Suzie Lee/Avara, Suzie Mills/ABC, Suzie Kelt/Everlane exist)
    q_tokens = set(re.findall(r"[a-z]{2,}", q_low))
    # Group matching participants by first name mentioned in the question
    first_name_groups: Dict[str, List[ParticipantRecord]] = {}
    for p in cand_pool:
        if len(p.first_name) < 3:
            continue
        if p.first_name in q_tokens:
            # Skip if this token is actually a customer name itself (e.g. "Amar Vohra" 1:1 with single match)
            first_name_groups.setdefault(p.first_name, []).append(p)

    for fname, group in first_name_groups.items():
        # Filter out if user explicitly typed a matching full name or last name ("Suzie Lee")
        exact_full = [
            p for p in group
            if p.canonical_name.lower() in q_low
            or (p.last_name and len(p.last_name) >= 2 and re.search(rf"(?<!\w){re.escape(p.last_name)}(?!\w)", q_low))
        ]
        if len(exact_full) == 1:
            continue  # Unambiguously identified!
        target_group = exact_full if len(exact_full) >= 2 else group
        # Deduplicate distinct identities
        distinct_people: List[ParticipantRecord] = []
        seen_sig: Set[Tuple[str, str]] = set()
        for p in target_group:
            cust_lbl = p.customer_names[0] if p.customer_names else "General"
            sig = (p.canonical_name.lower(), cust_lbl.lower())
            if sig not in seen_sig:
                seen_sig.add(sig)
                distinct_people.append(p)

        if len(distinct_people) >= 2:
            # Build crisp, trustworthy Google-style clarification card
            disp_fname = distinct_people[0].canonical_name.split()[0]
            lines = [
                f"I found **{len(distinct_people)} people named {disp_fname}** across different customers in your meetings. "
                f"Which one do you mean so I don't mix up their discussions?\n"
            ]
            suggestions: List[str] = []
            for idx, p in enumerate(distinct_people[:5], 1):
                cust_str = ", ".join(p.customer_names[:2]) if p.customer_names else "General Meetings"
                dt_short = _format_short_date(p.latest_date)
                m_cnt = len(p.meeting_ids)
                meta = f"{m_cnt} meeting{'s' if m_cnt != 1 else ''}" + (f", last {dt_short}" if dt_short else "")
                lines.append(f"{idx}. **{p.canonical_name}** — {cust_str} *({meta})*")
                # Build direct 1-click follow-up chip that cleanly answers the original question for that exact person!
                if p.last_name:
                    suggestions.append(f"{p.canonical_name} ({cust_str})")
                else:
                    suggestions.append(f"{p.canonical_name} from {cust_str}")
            lines.append("\nReply with the name or customer (or tap an option below), and I'll pull the exact details.")
            return {
                "answer": "\n".join(lines),
                "suggestions": suggestions[:4],
                "intent": "clarification",
                "disambiguation_type": "participant",
                "candidates": [
                    {
                        "name": p.canonical_name,
                        "customers": list(p.customer_names),
                        "meeting_ids": list(p.meeting_ids),
                    }
                    for p in distinct_people[:5]
                ],
            }

    # 3. Unanchored cross-meeting continuity prompt ("What did we promise them?", "Prepare me for the next meeting")
    if scoped_meeting is None and not explicit_customers and history_customer is None:
        if _UNANCHORED_CONTINUITY_RE.match(q):
            named_customers = [
                ws for ws in customer_index.values()
                if ws.kind in ("customer", "person_1on1") and ws.meeting_ids
            ]
            named_customers.sort(key=lambda w: (w.last_meeting_date or "", len(w.meeting_ids)), reverse=True)
            if len(named_customers) >= 2:
                lines = [
                    "You have active meeting histories with multiple customers/contacts. "
                    "**Which customer or account would you like me to focus on?**\n"
                ]
                suggestions = []
                for idx, ws in enumerate(named_customers[:5], 1):
                    dt_short = _format_short_date(ws.last_meeting_date)
                    m_cnt = len(ws.meeting_ids)
                    act_bit = f" · {ws.open_actions_count} open" if ws.open_actions_count else ""
                    lines.append(
                        f"{idx}. **{ws.display_name}** — {m_cnt} meeting{'s' if m_cnt != 1 else ''}"
                        + (f" (last {dt_short})" if dt_short else "")
                        + act_bit
                    )
                    if "prepare" in q_low or "brief" in q_low:
                        suggestions.append(f"Prepare me for the next {ws.display_name} meeting")
                    elif "promise" in q_low or "pending" in q_low:
                        suggestions.append(f"What is still pending with {ws.display_name}?")
                    else:
                        suggestions.append(f"What did we discuss last time with {ws.display_name}?")
                lines.append("\nPick an account below (or name one) so I keep customer histories strictly separated.")
                return {
                    "answer": "\n".join(lines),
                    "suggestions": suggestions[:4],
                    "intent": "clarification",
                    "disambiguation_type": "customer",
                    "candidates": [
                        {"customer": ws.display_name, "meeting_ids": list(ws.meeting_ids)}
                        for ws in named_customers[:5]
                    ],
                }

    return None


def _looks_like_gibberish(text: str, known_corpus_tokens: Set[str]) -> bool:
    """Detect keyboard mashing, pure punctuation/numbers, or unintelligible nonsense strings."""
    s = str(text or "").strip()
    if not s:
        return True
    # Pure punctuation / symbols / emojis / numbers without letters
    if not re.search(r"[A-Za-z]", s):
        return True

    words = re.findall(r"[A-Za-z0-9']+", s.lower())
    if not words:
        return True

    # If ANY token matches a known word in the user's meetings/customers/participants or common vocabulary, NOT gibberish!
    if any(w in known_corpus_tokens or w in _VALID_SHORT_WORDS for w in words):
        return False

    # Check common keyboard-mash substrings or repeated characters ("asdfgh", "qqqqq", "zzzzz", "hjkl;")
    alpha_only = re.sub(r"[^a-z]", "", s.lower())
    if len(alpha_only) <= 2:
        return True
    if re.search(r"(.)\1{3,}", alpha_only):
        return True
    kb_rows = ("qwertyuiop", "asdfghjkl", "zxcvbnm", "poiuytrewq", "lkjhgfdsa", "mnbvcxz")
    if len(words) <= 2:
        for w in words:
            if len(w) >= 4 and any(w[:4] in row or w[-4:] in row for row in kb_rows):
                return True

    # Check consonant-only / impossible vowel ratio on every token when query has <= 3 words
    vowels = set("aeiouy")
    nonsense_words = 0
    for w in words:
        letters = re.sub(r"[^a-z]", "", w)
        if not letters:
            nonsense_words += 1
            continue
        v_cnt = sum(1 for c in letters if c in vowels)
        # 5+ letters with 0 vowels ("xkcdz", "bcdfg", "qwrty") or 6+ consecutive consonants
        if (len(letters) >= 4 and v_cnt == 0) or re.search(r"[bcdfghjklmnpqrstvwxz]{5,}", letters):
            nonsense_words += 1
        # Repeated syllable mash ("blablabla", "lalala", "hahaha", "blahblah")
        elif re.fullmatch(r"([a-z]{2,4})\1{2,}", letters):
            nonsense_words += 1
        # Very low unique-character entropy on long token ("ababababab")
        elif len(letters) >= 7 and len(set(letters)) <= 3:
            nonsense_words += 1

    if nonsense_words == len(words):
        return True

    # Single random ungrounded word with no question structure and not in meetings (e.g. "banana", "xyzzy")
    if len(words) == 1 and len(alpha_only) >= 4:
        # Check if it has a very low vowel/consonant balance or looks random
        v_ratio = sum(1 for c in alpha_only if c in vowels) / max(1, len(alpha_only))
        if v_ratio < 0.16 or v_ratio > 0.85:
            return True

    return False


def _collect_known_corpus_tokens(
    meetings: Sequence[Dict[str, Any]],
    customer_index: Optional[Dict[str, CustomerWorkspace]] = None,
    participants: Optional[Sequence[ParticipantRecord]] = None,
) -> Set[str]:
    """Build a fast lowercase vocabulary set from titles, topics, summaries, customers, and participants."""
    toks: Set[str] = set()
    for m in (meetings or [])[:80]:
        blob = " ".join(
            str(m.get(f) or "")
            for f in ("title", "topics", "brief_summary", "summary", "source_platform")
        ).lower()
        for w in re.findall(r"[a-z0-9]{2,}", blob):
            toks.add(w)
    for ws in (customer_index or {}).values():
        for w in re.findall(r"[a-z0-9]{2,}", ws.display_name.lower()):
            toks.add(w)
    for p in (participants or []):
        for w in re.findall(r"[a-z0-9]{2,}", p.canonical_name.lower()):
            toks.add(w)
    return toks


def validate_user_question(
    question: str,
    *,
    meetings: Sequence[Dict[str, Any]],
    customer_index: Optional[Dict[str, CustomerWorkspace]] = None,
    participants: Optional[Sequence[ParticipantRecord]] = None,
    scoped_meeting: Optional[Dict[str, Any]] = None,
    conversation_history: Optional[Sequence[Any]] = None,
) -> Optional[Dict[str, Any]]:
    """
    Validate whether the user's input is a meaningful, supported meeting-intelligence question.
    Returns a polite, honest response dict if the input is gibberish, off-topic trivia, or an
    unsupported live external action — and `None` when the query should proceed normally!
    """
    q = str(question or "").strip()
    if not q:
        return None

    # Never reject valid short follow-ups if user is replying to a disambiguation prompt or prior chat
    if conversation_history and len(q.split()) <= 4 and re.search(r"[A-Za-z0-9]", q):
        # Allow ordinal replies ("1", "2", "first") when replying to clarification
        last = list(conversation_history)[-1]
        prev_a = str(last.get("answer") or last.get("a") or "") if isinstance(last, dict) else (str(last[1]) if isinstance(last, (tuple, list)) and len(last) >= 2 else "")
        if any(mk in prev_a.lower() for mk in ("which ", "could you clarify", "reply with")):
            return None

    known_toks = _collect_known_corpus_tokens(meetings, customer_index, participants)
    scope_desc = (
        f"**{scoped_meeting.get('title') or 'this meeting'}**"
        if scoped_meeting is not None
        else "your recorded meetings"
    )
    default_sugg = (
        ["Summarize key decisions", "List open action items", "What risks remain open?"]
        if scoped_meeting is not None
        else ["Catch me up on recent calls", "What is still pending across customers?", "Key decisions & blockers"]
    )

    # 1. Gibberish / keyboard mash / punctuation-only
    if _looks_like_gibberish(q, known_toks):
        return {
            "answer": (
                "That doesn't look like a question I can match against your meeting notes.\n\n"
                f"Try asking about specific discussions, decisions, open commitments, or customer updates across {scope_desc}."
            ),
            "suggestions": default_sugg,
            "intent": "invalid_input",
            "validation_reason": "gibberish",
        }

    # 2. Unsupported live external action ("Send an email to Mike right now")
    if _UNSUPPORTED_EXEC_RE.match(q):
        return {
            "answer": (
                "I run 100% locally on your meeting records, so I can't send emails or messages directly from VOX.\n\n"
                "However, I **can draft a ready-to-send follow-up email** or Slack update grounded in your meeting decisions and action items—just ask!"
            ),
            "suggestions": ["Draft a follow-up email", "List open action items & owners", "Summarize key decisions"],
            "intent": "unsupported_action",
            "validation_reason": "external_action",
        }

    # 3. Clearly off-topic general-world trivia / weather / recipes / entertainment
    #    SAFETY GUARD: Only reject if none of the user's meetings actually mention the query's specific subject!
    for pat, domain_desc in _OFFTOPIC_WORLD_PATTERNS:
        if pat.search(q):
            # Check whether the query mentions a known customer/meeting/participant -> if so, allow through!
            if customer_index and match_customer_in_text(q, customer_index):
                return None
            if any(w in q.lower() for w in ("meeting", "call", "transcript", "discussed", "notes", "speaker", "recording")):
                return None
            return {
                "answer": (
                    f"I'm VOX Meeting Intelligence—I'm focused strictly on {scope_desc} and don't handle {domain_desc}.\n\n"
                    "Ask me anything about your past meetings, customer history, decisions, commitments, or upcoming call preparation."
                ),
                "suggestions": default_sugg,
                "intent": "off_topic",
                "validation_reason": domain_desc,
            }

    return None


def is_continuity_or_briefing_query(question: str) -> bool:
    """Return True if the user is asking for cross-meeting continuity, promises, pending items, or next-meeting prep."""
    return bool(_CONTINUITY_PROMPTS_RE.search(str(question or "")))


def is_verified_decision_evolution(decision: Dict[str, Any]) -> bool:
    """
    Return True ONLY when a decision's `superseded`/`reversed` status is backed by genuine evidence
    (a verified `supersedes_id` link or explicit `rejected` status), preventing false LLM single-meeting
    schema hallucinations from painting fake red REVERSED badges everywhere.
    """
    evo = str(decision.get("evolution_relationship") or "new").strip().lower()
    if evo not in ("superseded", "reversed", "modified"):
        return False
    if decision.get("supersedes_id") is not None:
        return True
    status = str(decision.get("status") or "").strip().lower()
    if evo == "reversed" and status == "rejected":
        return True
    # Only allow standalone reversed/superseded if evidence quote explicitly references reversing a prior decision
    ev = str(decision.get("evidence_quote") or "").lower()
    dec = str(decision.get("decision") or "").lower()
    explicit_rev_cues = (
        "reversed our", "reversing our", "reversing the", "cancelled our earlier",
        "canceled our earlier", "instead of our previous", "replacing our previous",
        "changed our previous decision", "no longer going with", "scrapped the previous",
        "rolled back", "supersedes",
    )
    if any(c in ev or c in dec for c in explicit_rev_cues):
        return True
    return False


def build_customer_continuity_briefing(
    db: Any,
    customer_or_topic: str,
    *,
    customer_index: Optional[Dict[str, CustomerWorkspace]] = None,
    all_meetings: Optional[Sequence[Dict[str, Any]]] = None,
    reconcile_actions: bool = True,
) -> Dict[str, Any]:
    """
    Generate an evidence-based, customer-isolated Continuity & Pre-Meeting Briefing covering:
    - Past sessions timeline for this customer (strictly isolated from other customers)
    - Key participants (real human names only)
    - Prior decisions (confirmed vs proposed/unresolved, plus any cross-meeting changes)
    - Pending commitments & promises (cross-meeting reconciled so completed work isn't falsely repeated)
    - Unresolved issues, risks & customer concerns
    - Internal sync mentions (strictly separated with clear provenance so external vs internal never blur)
    - Suggested follow-up agenda items (clearly labeled as recommendations grounded in open facts)
    """
    query = str(customer_or_topic or "").strip()
    if all_meetings is None:
        all_meetings = list(db.list_meetings(limit=250) or []) if db and hasattr(db, "list_meetings") else []
    if customer_index is None:
        customer_index = build_customer_workspace_index(db, meetings=all_meetings)

    # 1. Resolve target customer workspace cleanly (strict isolation!)
    matched_ws_list = match_customer_in_text(query, customer_index) if query else []
    target_ws: Optional[CustomerWorkspace] = matched_ws_list[0] if matched_ws_list else None
    matched_meetings: List[Dict[str, Any]] = []
    internal_mention_meetings: List[Dict[str, Any]] = []

    if target_ws is not None:
        matched_meetings = list(target_ws.meetings)
        focus_label = target_ws.display_name
        # Check internal multi-customer syncs separately for mentions of this customer (never mixed with other clients!)
        c_low = target_ws.display_name.lower()
        for m in all_meetings:
            mid = m.get("id")
            if mid in target_ws.meeting_ids:
                continue
            ckey, _, ckind = infer_customer_from_meeting(m)
            if ckind != "internal":
                continue
            hay = " ".join(
                str(m.get(f) or "") for f in ("title", "brief_summary", "detailed_summary", "summary", "topics")
            ).lower()
            if re.search(rf"(?<!\w){re.escape(c_low)}(?!\w)", hay):
                internal_mention_meetings.append(m)
    elif query:
        focus_label = query
        q_toks = [w.lower() for w in re.findall(r"[A-Za-z0-9]{3,}", query)]
        scored: List[Tuple[int, Dict[str, Any]]] = []
        for m in all_meetings:
            t_l = str(m.get("title") or "").lower()
            top_l = str(m.get("topics") or "").lower()
            sum_l = f"{m.get('brief_summary') or ''} {m.get('summary') or ''}".lower()
            sc = 0
            for tok in q_toks:
                if re.search(rf"(?<!\w){re.escape(tok)}(?!\w)", t_l):
                    sc += 10
                elif re.search(rf"(?<!\w){re.escape(tok)}(?!\w)", top_l):
                    sc += 5
                elif re.search(rf"(?<!\w){re.escape(tok)}(?!\w)", sum_l):
                    sc += 2
            if sc > 0:
                scored.append((sc, m))
        scored.sort(key=lambda x: (-x[0], str(x[1].get("created_at") or "")), reverse=False)
        # Re-sort descending by score then newest date
        scored.sort(key=lambda x: (x[0], str(x[1].get("created_at") or "")), reverse=True)
        matched_meetings = [m for _, m in scored[:8]]
    else:
        focus_label = "Recent Meetings"
        matched_meetings = list(all_meetings[:6])

    matched_meetings.sort(key=lambda x: str(x.get("created_at") or x.get("started_at") or ""), reverse=True)
    mids = [int(m["id"]) for m in matched_meetings if m.get("id") is not None]

    # 2. Gather real participants, decisions, open actions, risks, and open questions strictly from matched_meetings
    participants: List[str] = []
    decisions: List[Dict[str, Any]] = []
    open_actions: List[Dict[str, Any]] = []
    risks: List[Dict[str, Any]] = []
    open_questions: List[Dict[str, Any]] = []
    incomplete_warnings: List[str] = []

    for m in matched_meetings:
        mid = int(m["id"])
        m_title = str(m.get("title") or "Untitled Meeting").strip()
        m_date = _format_short_date(str(m.get("created_at") or m.get("started_at") or ""))
        dur_sec = float(m.get("duration_sec") or 0.0)
        if dur_sec < 30.0 or str(m.get("status") or "").lower() in ("interrupted", "incomplete"):
            incomplete_warnings.append(f"**{m_title}** ({m_date}) has a short or incomplete recording ({format_seconds_hms(dur_sec)}).")

        for pn in _collect_meeting_real_participants(db, m):
            if pn not in participants:
                participants.append(pn)

        if db is not None and hasattr(db, "list_decisions"):
            for d in (db.list_decisions(meeting_id=mid, limit=30) or []):
                row = dict(d)
                row["meeting_title"] = str(row.get("meeting_title") or m_title).strip()
                row["meeting_date"] = _format_short_date(str(row.get("meeting_date") or row.get("created_at") or "")) or m_date
                row["_meeting_iso_date"] = str(m.get("created_at") or m.get("started_at") or "")
                decisions.append(row)

        if db is not None and hasattr(db, "list_action_items"):
            for a in (db.list_action_items(meeting_id=mid, limit=40) or []):
                st = str(a.get("status") or "pending").lower()
                if st in ("completed", "cancelled"):
                    continue
                row = dict(a)
                row["meeting_title"] = str(row.get("meeting_title") or m_title).strip()
                row["meeting_date"] = _format_short_date(str(row.get("meeting_date") or row.get("created_at") or "")) or m_date
                open_actions.append(row)

        if db is not None and hasattr(db, "list_risks_and_blockers"):
            for r in (db.list_risks_and_blockers(mid) or []):
                row = dict(r)
                row["meeting_title"] = str(row.get("meeting_title") or m_title).strip()
                row["meeting_date"] = _format_short_date(str(row.get("meeting_date") or row.get("created_at") or "")) or m_date
                risks.append(row)

        raw_oqs = m.get("open_questions_json")
        if isinstance(raw_oqs, str) and raw_oqs.strip().startswith("["):
            try:
                for q_item in json.loads(raw_oqs):
                    if isinstance(q_item, dict) and str(q_item.get("question") or "").strip():
                        row = dict(q_item)
                        row["meeting_title"] = m_title
                        row["meeting_date"] = m_date
                        open_questions.append(row)
            except Exception:
                pass

    # 3. Cross-meeting action reconciliation (avoid reporting items completed in a newer meeting of THIS customer!)
    if reconcile_actions and open_actions and len(matched_meetings) >= 2:
        completion_cues = ("completed", "done", "finished", "resolved", "delivered", "deployed", "shipped", "closed")
        reconciled: List[Dict[str, Any]] = []
        for act in open_actions:
            desc = str(act.get("description") or "").strip()
            act_mid = act.get("meeting_id")
            act_m = next((m for m in matched_meetings if m.get("id") == act_mid), None)
            act_dt = str((act_m or {}).get("created_at") or "")
            act_words = [w.lower() for w in re.findall(r"[A-Za-z0-9]{4,}", desc)]
            done_later = False
            for newer in matched_meetings:
                if newer.get("id") == act_mid:
                    continue
                n_dt = str(newer.get("created_at") or "")
                if act_dt and n_dt and n_dt <= act_dt:
                    continue
                n_blob = f"{newer.get('brief_summary') or ''} {newer.get('detailed_summary') or ''} {newer.get('summary') or ''}".lower()
                if act_words and any(c in n_blob for c in completion_cues):
                    hits = sum(1 for w in act_words if w in n_blob)
                    if hits >= max(2, int(len(act_words) * 0.5)):
                        done_later = True
                        break
                if db is not None and hasattr(db, "list_action_items"):
                    for comp in (db.list_action_items(meeting_id=int(newer["id"]), status="completed", limit=30) or []):
                        c_desc = str(comp.get("description") or "").lower()
                        if act_words and sum(1 for w in act_words if w in c_desc) >= max(2, int(len(act_words) * 0.6)):
                            done_later = True
                            break
                if done_later:
                    break
            if not done_later:
                reconciled.append(act)
        open_actions = reconciled

    # 4. Detect genuine decision evolution/conflicts across this customer's chronological sessions
    decision_changes: List[str] = []
    if len(matched_meetings) >= 2 and len(decisions) >= 2:
        chron = sorted(
            decisions,
            key=lambda d: (str(d.get("_meeting_iso_date") or ""), int(d.get("meeting_id") or 0), int(d.get("id") or 0)),
        )
        for i in range(len(chron)):
            for j in range(i + 1, len(chron)):
                d1, d2 = chron[i], chron[j]
                if d1.get("meeting_id") == d2.get("meeting_id"):
                    continue
                is_linked = d2.get("supersedes_id") is not None and d2.get("supersedes_id") == d1.get("id")
                t1 = str(d1.get("decision") or "").lower()
                t2 = str(d2.get("decision") or "").lower()
                w1 = {w for w in re.findall(r"[a-z0-9]{4,}", t1) if w not in _VALID_SHORT_WORDS}
                w2 = {w for w in re.findall(r"[a-z0-9]{4,}", t2) if w not in _VALID_SHORT_WORDS}
                shared = w1 & w2
                rev_cues = ("instead", "switch", "replace", "remove", "no longer", "not ", "against", "drop", "change", "cancel")
                if is_linked or (len(shared) >= 2 and t1 != t2 and (any(c in t2 for c in rev_cues) or str(d2.get("status") or "").lower() == "rejected")):
                    decision_changes.append(
                        f"**{d1.get('meeting_title')} ({d1.get('meeting_date')}):** {d1.get('decision')}  \n"
                        f"→ **Updated in {d2.get('meeting_title')} ({d2.get('meeting_date')}):** {d2.get('decision')}"
                    )

    # 5. Build clean, evidence-grounded Markdown briefing (explicitly distinguishing Confirmed Facts vs Suggestions)
    lines: List[str] = [f"### Continuity Briefing — {focus_label}\n"]
    if not matched_meetings:
        lines.append(
            f"I didn't find any recorded meetings matching **{focus_label}** in your local library.\n\n"
            "Check the spelling or select a customer workspace from the filter above."
        )
        return {
            "topic": focus_label,
            "customer_key": target_ws.key if target_ws else "",
            "relevant_meetings": [],
            "participants": [],
            "key_decisions": [],
            "prior_decisions": [],
            "open_action_items": [],
            "risks": [],
            "open_questions": [],
            "decision_changes": [],
            "briefing_markdown": "\n".join(lines),
        }

    # Section 1: Past Sessions & Key Participants
    lines.append(f"#### Past Sessions ({len(matched_meetings)})")
    for m in matched_meetings[:8]:
        mt = str(m.get("title") or "Untitled Meeting").strip()
        md = _format_short_date(str(m.get("created_at") or m.get("started_at") or ""))
        dur = format_seconds_hms(float(m.get("duration_sec") or 0.0))
        brief_1 = str(m.get("brief_summary") or m.get("summary") or "").strip().splitlines()
        raw_s = brief_1[0].strip() if (brief_1 and brief_1[0].strip()) else ""
        if len(raw_s) > 165:
            raw_s = raw_s[:165].rsplit(" ", 1)[0].rstrip(" ,;:-") + "…"
        snippet = f" — {raw_s}" if raw_s else ""
        lines.append(f"- **{mt}** *({md} · {dur})*{snippet}")
    lines.append("")

    if participants:
        lines.append(f"**Key Participants Identified:** {', '.join(participants[:10])}\n")
    else:
        lines.append("**Key Participants Identified:** *Unnamed in recordings (assign speaker names in a meeting to improve attribution).*\n")

    # Section 2: Confirmed Decisions & Evolving Direction
    lines.append("#### Prior Decisions & Agreements *(Confirmed Facts)*")
    if decisions:
        for d in decisions[:10]:
            st = str(d.get("status") or "confirmed").strip().capitalize()
            m_ref = f"*{d.get('meeting_title')} ({d.get('meeting_date')})*"
            lines.append(f"- **[{st}]** {str(d.get('decision') or '').strip()} · {m_ref}")
    else:
        lines.append("- *No formal decisions were logged across these meetings.*")
    lines.append("")

    if decision_changes:
        lines.append("#### Changing / Conflicting Decisions Detected")
        for chg in decision_changes[:4]:
            lines.append(f"- {chg}")
        lines.append("")

    # Section 3: Pending Commitments & Promises Made
    lines.append("#### Pending Commitments & Open Actions *(Evidence-Based)*")
    if open_actions:
        for a in open_actions[:12]:
            own = str(a.get("owner") or "").strip() or "Owner unassigned"
            due = str(a.get("due_date") or "").strip()
            due_s = f" · **Due:** {due}" if due and due.lower() not in ("pending", "none", "tbd", "—") else ""
            m_ref = f"*{a.get('meeting_title')} ({a.get('meeting_date')})*"
            lines.append(f"- [ ] **{own}:** {str(a.get('description') or '').strip()}{due_s} · {m_ref}")
    else:
        lines.append("- *No unresolved commitments are currently open.*")
    lines.append("")

    # Section 4: Unresolved Issues, Risks & Open Questions
    if risks or open_questions:
        lines.append("#### Unresolved Issues, Risks & Customer Concerns")
        for r in risks[:6]:
            sev = str(r.get("impact") or r.get("severity") or "Medium").strip()
            desc = str(r.get("description") or r.get("risk") or "").strip()
            if desc:
                lines.append(f"- **[{sev} Risk]** {desc} · *{r.get('meeting_title')} ({r.get('meeting_date')})*")
        for oq in open_questions[:6]:
            qtxt = str(oq.get("question") or "").strip()
            if qtxt:
                lines.append(f"- **[Open Question]** {qtxt} · *{oq.get('meeting_title')} ({oq.get('meeting_date')})*")
        lines.append("")

    # Section 5: Internal Sync Mentions (strictly isolated provenance!)
    if internal_mention_meetings:
        lines.append("#### Also Referenced in Internal Syncs *(Separate from External Call Context)*")
        for im in internal_mention_meetings[:3]:
            im_t = str(im.get("title") or "Internal Sync").strip()
            im_d = _format_short_date(str(im.get("created_at") or ""))
            lines.append(f"- **{im_t}** *({im_d})* — mentioned **{focus_label}** internally; verify before sharing externally.")
        lines.append("")

    # Section 6: Suggested Follow-Up Agenda (clearly labeled as recommendations!)
    lines.append("#### Suggested Agenda for Next Meeting *(Recommended Follow-Ups)*")
    agenda_pts: List[str] = []
    if open_actions:
        top_a = open_actions[0]
        own_a = str(top_a.get("owner") or "the team").strip()
        agenda_pts.append(
            f"**Close Open Commitments:** Confirm status on \"{str(top_a.get('description') or '')[:95]}\" ({own_a})"
            + (f" and {len(open_actions) - 1} other open item{'s' if len(open_actions) - 1 != 1 else ''}." if len(open_actions) > 1 else ".")
        )
    proposed_or_unres = [d for d in decisions if str(d.get("status") or "").lower() in ("proposed", "unresolved", "pending_confirmation")]
    if proposed_or_unres:
        agenda_pts.append(
            f"**Finalize Unresolved / Proposed Decisions:** Confirm sign-off on \"{str(proposed_or_unres[0].get('decision') or '')[:95]}\"."
        )
    if risks:
        agenda_pts.append(
            f"**Address Active Risk / Concern:** Review mitigation for \"{str(risks[0].get('description') or risks[0].get('risk') or '')[:95]}\"."
        )
    if open_questions:
        agenda_pts.append(
            f"**Resolve Open Question:** Clarify \"{str(open_questions[0].get('question') or '')[:95]}\"."
        )
    if not agenda_pts:
        agenda_pts.append(f"**Progress Check & Next Milestones:** Review outcomes since {matched_meetings[0].get('title', focus_label)} and confirm upcoming owners and dates.")
    for idx_a, pt in enumerate(agenda_pts[:4], 1):
        lines.append(f"{idx_a}. {pt}")

    if incomplete_warnings:
        lines.append("\n#### Data Completeness Note")
        for w in incomplete_warnings[:3]:
            lines.append(f"- {w}")

    return {
        "topic": focus_label,
        "customer_key": target_ws.key if target_ws else "",
        "relevant_meetings": matched_meetings,
        "internal_mentions": internal_mention_meetings,
        "participants": participants,
        "key_decisions": decisions,
        "prior_decisions": decisions,
        "open_action_items": open_actions,
        "risks": risks,
        "open_questions": open_questions,
        "decision_changes": decision_changes,
        "incomplete_warnings": incomplete_warnings,
        "briefing_markdown": "\n".join(lines).strip(),
    }
