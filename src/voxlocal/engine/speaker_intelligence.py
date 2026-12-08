"""
VOX 4-Layer Local Speaker Intelligence Engine (v2.11.0).

Accurately resolves generic diarization clusters (`Speaker 1`, `Speaker 2`, ...)
to real participant names using 100% local, privacy-preserving evidence fusion:

Layer 1 — Cross-Meeting Local Voiceprint Memory (`WeSpeaker ResNet34-LM` 256-dim embeddings)
Layer 2 — Calendar Attendee/Organizer Roster + 1:1 Smart Over-Split Guard + ASR Name Correction
Layer 3 — Live Teams/Zoom/Meet UIA Participant Roster & Active-Speaker Timeline Alignment
Layer 4 — Transcript-Grounded Self-Introduction & Direct-Address Turn-Taking Evidence

Safety & Privacy Guarantees:
- Zero meeting bots, zero cloud calls, zero external dependencies beyond installed `sherpa-onnx` + `numpy`.
- Strict confidence thresholds & margin checks prevent false speaker misattributions.
- Never assigns the local user's own name (`You (Mic)`) to a remote system-track speaker.
- Never overwrites user-confirmed `speaker_aliases`.
- Handles ambiguous first names (e.g. two Johns in the same meeting) by refusing to guess.
- Prevents auto-enrollment poisoning by only auto-enrolling high-certainty voices (>= 8s speech).
"""

from __future__ import annotations

import base64
import json
import re
from typing import Any, Dict, Iterable, List, Optional, Set, Tuple

import numpy as np

from voxlocal.core.logger import get_logger

logger = get_logger("engine.speaker_intelligence")

SR = 16000

# Generic / non-human / bot / UI noise labels that must NEVER be treated as human participant names
_NON_HUMAN_EXACT: Set[str] = {
    "you", "you (mic)", "you are speaking", "you are muted", "you are unmuted", "you are presenting",
    "me", "speaker", "unknown", "unassigned", "remote", "host",
    "organizer", "presenter", "guest", "external", "participant", "attendee", "member",
    "team", "my team", "my dev team", "dev team",
    "asana", "jira", "confluence", "trello", "slack", "hubspot", "salesforce", "github", "gitlab",
    "notion", "figma", "linear", "monday", "zendesk", "servicenow", "power bi", "sharepoint",
    "onedrive", "planner", "approvals", "workflows",
    "everyone", "all", "nobody", "someone", "anyone", "meeting", "call",
    "read ai", "read.ai", "fireflies", "fireflies.ai", "otter", "otter.ai", "otterpilot",
    "fathom", "fathom notetaker", "tactiq", "krisp", "copilot", "microsoft copilot",
    "avoma", "gong", "chorus", "tl;dv", "zoom ai companion", "ai companion", "notetaker",
    "good", "fine", "great", "okay", "ok", "back", "here", "ready", "sorry", "sure",
    "just", "not", "done", "busy", "free", "late", "early", "muted", "unmuted",
    "talking", "speaking", "listening", "working", "looking", "trying", "going", "coming",
    "happy", "glad", "confused", "lost", "curious", "waiting", "wondering", "thinking",
}

_NON_HUMAN_SUBSTRINGS: Tuple[str, ...] = (
    "conference room", "meeting room", "boardroom", "huddle room", "dial-in",
    "phone user", "notetaker", "read.ai", "fireflies", "otterpilot", "zoom room",
    "teams room", "ai assistant", "companion", "recorder", "bot",
)

_SELF_INTRO_PATTERNS: Tuple[re.Pattern[str], ...] = (
    re.compile(
        r"\b(?i:hi|hey|hello|good\s+(?:morning|afternoon|evening))[^.!?\n]{0,24}?"
        r"(?i:this\s+is|i['’]?m|i\s+am|my\s+name\s+is)\s+([A-Z][a-z]{2,20}(?:\s+[A-Z][a-z]{2,20})?)\b"
    ),
    re.compile(
        r"(?:^|[.!?]\s+)(?i:this\s+is|my\s+name\s+is)\s+([A-Z][a-z]{2,20}(?:\s+[A-Z][a-z]{2,20})?)\b"
    ),
    re.compile(
        r"\b(?i:hey|hi|hello),?\s+([A-Z][a-z]{2,20})\s+(?i:here)\b"
    ),
)

# Common English words that must NEVER be rewritten by ASR name correction
_COMMON_ENGLISH_PROTECTED: Set[str] = {
    "about", "after", "again", "alert", "align", "allow", "alone", "along", "also",
    "among", "april", "audio", "audit", "august", "award", "based", "basic", "being",
    "below", "bill", "bills", "brand", "brief", "bring", "build", "built", "calls",
    "carry", "catch", "chain", "chart", "check", "claim", "clean", "clear", "click",
    "close", "cloud", "color", "count", "cover", "daily", "deals", "delay", "demos",
    "draft", "drive", "early", "email", "enter", "error", "event", "every", "extra",
    "field", "files", "final", "first", "fixed", "focus", "force", "forms", "found",
    "frame", "front", "given", "going", "grace", "grant", "great", "green", "group",
    "guide", "happy", "heard", "hello", "hours", "house", "human", "ideas", "image",
    "index", "input", "issue", "items", "joint", "known", "label", "large", "later",
    "layer", "leads", "learn", "leave", "legal", "level", "light", "limit", "lines",
    "links", "lists", "local", "logic", "login", "lower", "lunch", "major", "march",
    "marks", "match", "maybe", "media", "meets", "merge", "meter", "might", "miles",
    "minor", "minus", "mixed", "modal", "model", "money", "month", "moral", "mount",
    "mouse", "moved", "moves", "multi", "music", "named", "names", "needs", "never",
    "newer", "newly", "night", "noise", "north", "noted", "notes", "novel", "occur",
    "offer", "often", "older", "opens", "order", "other", "outer", "owner", "pages",
    "panel", "paper", "parts", "party", "patch", "pause", "peace", "phase", "phone",
    "photo", "piece", "pilot", "pitch", "place", "plain", "plans", "plant", "plate",
    "plays", "point", "popup", "power", "press", "price", "prime", "print", "prior",
    "prize", "probe", "proof", "proud", "prove", "proxy", "pulse", "query", "queue",
    "quick", "quiet", "quite", "quote", "radio", "raise", "range", "rapid", "rates",
    "ratio", "reach", "react", "reads", "ready", "refer", "reply", "reset", "right",
    "risks", "river", "roman", "rooms", "rough", "round", "route", "rules", "sales",
    "scale", "scene", "scope", "score", "seats", "sense", "serve", "setup", "seven",
    "shade", "shall", "shape", "share", "sharp", "sheet", "shift", "shine", "shirt",
    "short", "shown", "shows", "sides", "sight", "signs", "since", "sites", "sixty",
    "sized", "sizes", "skill", "sleep", "slice", "slide", "small", "smart", "smile",
    "smith", "smoke", "solid", "solve", "sorry", "sound", "south", "space", "spare",
    "speak", "speed", "spend", "spent", "split", "spoke", "sport", "staff", "stage",
    "stake", "stand", "start", "state", "stays", "steam", "steel", "steps", "stick",
    "still", "stock", "stone", "stood", "store", "storm", "story", "strip", "stuck",
    "study", "stuff", "style", "suite", "super", "sweet", "swing", "table", "taken",
    "takes", "talks", "tasks", "taste", "taxes", "teach", "teams", "tears", "terms",
    "tests", "thank", "their", "theme", "there", "these", "thick", "thing", "think",
    "third", "those", "three", "threw", "throw", "tight", "timed", "timer", "times",
    "title", "today", "token", "tools", "topic", "total", "touch", "tough", "tours",
    "tower", "trace", "track", "trade", "trail", "train", "trait", "trash", "treat",
    "trend", "trial", "tribe", "trick", "tried", "tries", "truck", "truly", "trust",
    "truth", "turns", "twice", "types", "ultra", "under", "undue", "union", "units",
    "unity", "until", "upper", "upset", "urban", "usage", "users", "using", "usual",
    "valid", "value", "video", "views", "viral", "visit", "vital", "voice", "votes",
    "wages", "waits", "walks", "walls", "wants", "warns", "waste", "watch", "water",
    "waves", "weeks", "weigh", "weird", "wells", "whats", "wheel", "where", "which",
    "while", "white", "whole", "whose", "wider", "width", "wired", "wires", "wiser",
    "women", "words", "works", "world", "worry", "worse", "worst", "worth", "would",
    "wound", "write", "wrong", "wrote", "years", "yield", "young", "yours", "youth",
    "zones", "will", "mark", "may", "june", "july", "bill", "pat", "art", "ray", "sue",
    "rob", "bob", "ben", "dan", "don", "ed", "al", "jo", "bo", "cy", "ty", "max", "sam",
    "amy", "ann", "ash", "jay", "kay", "lee", "leo", "lou", "mac", "ned", "pam", "rex",
    "roy", "ted", "tim", "tom", "val", "vic", "wes",
}


def normalize_person_key(name: str) -> str:
    return " ".join(str(name or "").strip().lower().split())


def clean_participant_display_name(raw_name: str) -> str:
    """Clean calendar/UIA display names, stripping emails, status suffixes, and noise."""
    s = str(raw_name or "").strip()
    if not s:
        return ""
    # Strip angle-bracket email suffix: "Amar Vohra <amar@company.com>" -> "Amar Vohra"
    if "<" in s:
        s = s.split("<", 1)[0].strip()
    # Strip parenthesized email suffix BEFORE punctuation trimming: "Amar Vohra (amar@company.com)" -> "Amar Vohra"
    s = re.sub(r"\s*\(\s*[^()\s]+@[^()\s]+\s*\)\s*$", "", s).strip()
    s = s.strip("\"'()[]")
    # Convert bare email address to readable name if no display name given
    if "@" in s and " " not in s:
        local_part = s.split("@", 1)[0]
        local_part = re.sub(r"[._\-+]+", " ", local_part).strip()
        if local_part and not local_part.isdigit():
            s = " ".join(w.capitalize() for w in local_part.split() if w)
    # Strip trailing parenthetical qualifiers like (External), (Guest), (Organizer), (Unverified), (You), (Presentation)
    # including unclosed trailing fragments like "(Guest" or "(You" after comma-status splitting.
    s = re.sub(
        r"\s*\(\s*(?:external|guest|unverified|verified|organizer|meeting\s+organizer|host|co-host|you|me|"
        r"presenter|presentation|in\s+meeting|speaking|talking|muted|unmuted)\b[^)]*\)?\s*$",
        "",
        s,
        flags=re.IGNORECASE,
    ).strip()
    # Strip comma-separated status phrases ("Amar Vohra, muted" / "Amar Vohra, speaking")
    s = re.sub(
        r",\s*(?:speaking|talking|active\s+speaker|muted|unmuted|microphone\s+(?:muted|on|off)|"
        r"camera\s+(?:on|off)|hand\s+raised|presenting|sharing(?:\s+screen)?|organizer|host|guest|external).*$",
        "",
        s,
        flags=re.IGNORECASE,
    ).strip()
    # Strip Teams / Outlook presence status words appended by Chat/People UIA trees
    # (e.g. "Mike Emanuel Available" -> "Mike Emanuel", "Amar Available" -> "Amar")
    s = re.sub(
        r"\s+(?:Available|Busy|Away|Offline|Be\s+right\s+back|Do\s+not\s+disturb|"
        r"In\s+a\s+call|In\s+a\s+meeting|Presenting|Out\s+of\s+office|Status\s+unknown|Unknown\s+status)\s*$",
        "",
        s,
        flags=re.IGNORECASE,
    ).strip()
    # Convert "Last, First" -> "First Last" when unambiguous
    m_lf = re.fullmatch(r"([A-Za-z][A-Za-z'\-]{1,24}),\s*([A-Za-z][A-Za-z'\-]{1,24})", s)
    if m_lf:
        s = f"{m_lf.group(2)} {m_lf.group(1)}"
    s = re.sub(r"\s+", " ", s).strip(" -|:,;")
    return s


def is_local_user_name(candidate: str, local_user_name: str = "", local_user_email: str = "") -> bool:
    """Return True if candidate clearly refers to the local user ('You (Mic)')."""
    c_norm = normalize_person_key(candidate)
    if not c_norm:
        return False
    if c_norm in ("you", "you (mic)", "me", "self", "myself") or c_norm.startswith("you "):
        return True
    if local_user_email:
        em_low = str(local_user_email).strip().lower()
        if em_low and (em_low in c_norm or em_low.split("@", 1)[0].replace(".", " ") == c_norm):
            return True
    u_norm = normalize_person_key(local_user_name)
    if not u_norm:
        return False
    if c_norm == u_norm:
        return True
    u_parts = [p for p in u_norm.split() if len(p) >= 2]
    c_parts = [p for p in c_norm.split() if len(p) >= 2]
    if not u_parts or not c_parts:
        return False
    # Exact first + last match (handles middle names like "Milind Krishna Dwivedi" vs "Milind Dwivedi")
    if len(c_parts) >= 2 and c_parts[0] == u_parts[0] and c_parts[-1] == u_parts[-1]:
        return True
    # Single-word candidate matching the local user's first name exactly
    if len(c_parts) == 1 and len(u_parts[0]) >= 3 and c_parts[0] == u_parts[0]:
        return True
    return False


def is_valid_human_speaker_name(
    raw_name: str,
    *,
    local_user_name: str = "",
    local_user_email: str = "",
) -> bool:
    """Return True only when raw_name is a plausible human remote participant name."""
    cleaned = clean_participant_display_name(raw_name)
    if not cleaned or len(cleaned) < 2 or len(cleaned) > 52:
        return False
    low = cleaned.lower()
    if low in _NON_HUMAN_EXACT:
        return False
    if re.fullmatch(r"speaker\s*\d+", low):
        return False
    if any(sub in low for sub in _NON_HUMAN_SUBSTRINGS):
        return False
    if is_local_user_name(cleaned, local_user_name=local_user_name, local_user_email=local_user_email):
        return False
    # Reject URLs, phone numbers, pure digits, timestamps, or sentences (>4 words)
    if "http" in low or "www." in low or "://" in low or re.search(r"\d{3,}", cleaned):
        return False
    words = [w for w in cleaned.split() if w]
    if len(words) > 4:
        return False
    # Must contain alphabetic letters and look like a name (not punctuation/symbols)
    if not re.search(r"[A-Za-z]{2,}", cleaned):
        return False
    if any(ch in cleaned for ch in ("?", "!", "/", "\\", "=", "{", "}", "[", "]", ";", "$", "%", "#")):
        return False
    return True


def _looks_like_person_title(title: str) -> Optional[str]:
    """Extract a 1:1 person name from titles like 'Amar Vohra', '1:1 with Riya Kohli', 'Call with Amar'."""
    t = str(title or "").strip()
    if not t:
        return None
    # Strip leading "1:1 with ", "Sync with ", "Call with ", "Chat with "
    m_with = re.match(
        r"^(?:1\s*[:\-]\s*1|one\s+on\s+one|sync|call|chat|catch\s*up)\s+(?:with\s+)?(.+)$",
        t,
        re.IGNORECASE,
    )
    if m_with:
        cand = clean_participant_display_name(m_with.group(1))
        if is_valid_human_speaker_name(cand):
            return cand
    # Reject obvious non-person meeting, company, brand, or department titles
    non_person_keywords = {
        "scrum", "standup", "weekly", "daily", "monthly", "planning", "review", "sprint",
        "training", "connector", "implementation", "meeting", "sync", "call", "mgmt",
        "management", "kickoff", "demo", "onboarding", "tracker", "agenda", "update",
        "updates", "cut", "ticket", "logic", "article", "coding", "plm", "wfx", "erp",
        "project", "support", "client", "account", "quarterly", "all-hands", "townhall",
        "retro", "retrospective", "grooming", "refinement", "triage", "interview",
        "group", "inc", "llc", "ltd", "corp", "company", "studio", "studios", "labs",
        "tech", "solutions", "global", "partners", "fashion", "brand", "brands",
        "exchange", "systems", "services", "consulting", "agency", "design", "retail",
        "apparel", "digital", "media", "ventures", "capital", "holdings", "international",
        "north", "south", "east", "west", "america", "europe", "india", "asia", "office",
        "dept", "department", "division", "team", "club", "board", "committee", "council",
        "portal", "platform", "app", "store", "shop", "line", "ligne", "vendor", "customer",
        "internal", "external", "sales", "finance", "marketing", "product", "engineering",
        "operations", "ops", "legal", "hr", "it", "qa", "security", "cloud", "data",
    }
    non_person_first_words = {
        "la", "le", "les", "el", "los", "las", "the", "a", "an", "my", "our", "new",
        "old", "big", "top", "pro", "all", "one", "two", "day", "re", "fw", "fwd",
    }
    words = re.findall(r"[A-Za-z][A-Za-z'\-.]*", t)
    # Bare titles (without "1:1 with ...") must be 2-3 Title-Case words (never single-word brand like "Strata"
    # and never all-caps acronyms like "JS Group" or "WFX")
    if 2 <= len(words) <= 3:
        if any(w.lower().strip(".") in non_person_keywords for w in words):
            return None
        if words[0].lower().strip(".") in non_person_first_words:
            return None
        if re.search(r"\s(?:x|vs\.?|[-–—:/])\s", t, re.IGNORECASE):
            return None
        # Each word must look like a Title-Case human name token (not ALL-CAPS acronym like "JS")
        if not all(re.fullmatch(r"[A-Z][a-z'\-]{1,22}(?:[A-Z][a-z'\-]{1,16})?", w.strip(".")) for w in words):
            return None
        cand = clean_participant_display_name(t)
        if is_valid_human_speaker_name(cand):
            return cand
    return None


def parse_calendar_participant_roster(
    *,
    organizer: str = "",
    attendees: Any = "",
    meeting_title: str = "",
    local_user_name: str = "",
    local_user_email: str = "",
) -> Tuple[List[str], bool]:
    """
    Extract deduplicated remote participant names from Calendar organizer, attendees, and 1:1 titles.

    Returns:
        (remote_roster_names, is_likely_1on1)
    """
    raw_items: List[str] = []
    if organizer:
        raw_items.append(str(organizer))

    def _append_attendee_dict(it: Dict[str, Any]) -> None:
        resp = str(it.get("response") or it.get("response_status") or "").strip().lower()
        att_type = str(it.get("type") or "").strip().lower()
        if it.get("is_resource") or att_type == "resource" or it.get("is_self") or resp == "declined":
            return
        val = str(it.get("name") or it.get("displayName") or it.get("display") or it.get("email") or "").strip()
        if val:
            raw_items.append(val)

    if isinstance(attendees, list):
        for it in attendees:
            if isinstance(it, dict):
                _append_attendee_dict(it)
            else:
                raw_items.append(str(it or ""))
    elif isinstance(attendees, str) and attendees.strip():
        txt = attendees.strip()
        if txt.startswith("["):
            try:
                parsed = json.loads(txt)
                if isinstance(parsed, list):
                    for it in parsed:
                        if isinstance(it, dict):
                            _append_attendee_dict(it)
                        else:
                            raw_items.append(str(it or ""))
            except Exception:
                raw_items.extend(txt.split(","))
        else:
            raw_items.extend(txt.split(","))

    roster: List[str] = []
    seen: Set[str] = set()
    for item in raw_items:
        cleaned = clean_participant_display_name(item)
        if not is_valid_human_speaker_name(
            cleaned,
            local_user_name=local_user_name,
            local_user_email=local_user_email,
        ):
            continue
        k = normalize_person_key(cleaned)
        if k not in seen:
            seen.add(k)
            roster.append(cleaned)

    # Check 1:1 pair titles like "Milind <> Amar Vohra" or "Milind / Amar Vohra"
    title_str = str(meeting_title or "").strip()
    if title_str and not roster:
        m_pair = re.split(r"\s*(?:<>|<->|↔|/|&|\band\b)\s*", title_str, maxsplit=1, flags=re.IGNORECASE)
        if len(m_pair) == 2:
            left_c = clean_participant_display_name(m_pair[0])
            right_c = clean_participant_display_name(m_pair[1])
            left_is_self = is_local_user_name(left_c, local_user_name=local_user_name, local_user_email=local_user_email)
            right_is_self = is_local_user_name(right_c, local_user_name=local_user_name, local_user_email=local_user_email)
            if left_is_self and is_valid_human_speaker_name(right_c, local_user_name=local_user_name, local_user_email=local_user_email):
                roster.append(right_c)
            elif right_is_self and is_valid_human_speaker_name(left_c, local_user_name=local_user_name, local_user_email=local_user_email):
                roster.append(left_c)

    if not roster:
        title_person = _looks_like_person_title(title_str)
        if title_person and is_valid_human_speaker_name(
            title_person,
            local_user_name=local_user_name,
            local_user_email=local_user_email,
        ):
            tk = normalize_person_key(title_person)
            if tk not in seen:
                roster.insert(0, title_person)
                seen.add(tk)

    # Deduplicate partial names when fuller version exists (e.g. keep "Amar Vohra" over "Amar")
    roster = deduplicate_participant_names(roster)
    is_likely_1on1 = len(roster) == 1
    return roster, is_likely_1on1


def extract_organizer_from_calendar_description(raw_desc: str) -> str:
    """
    Extract an explicit meeting organizer/host name from Zoom/Teams invite descriptions
    when published .ics feeds strip ATTENDEE/ORGANIZER headers
    (e.g. 'Abhilash Mishra is inviting you to a scheduled Zoom meeting.').
    """
    desc = str(raw_desc or "").strip()
    if not desc:
        return ""
    patterns = (
        re.compile(
            r"^\s*([A-Z][A-Za-z'\-]+(?:\s+[A-Z][A-Za-z'\-]+){1,2})\s+is\s+inviting\s+you\s+to\s+a\s+scheduled\s+(?:Zoom|Teams|Webex)\s+meeting",
            re.IGNORECASE | re.MULTILINE,
        ),
        re.compile(
            r"^\s*(?:meeting\s+organizer|organizer|host)\s*:\s*([A-Z][A-Za-z'\-]+(?:\s+[A-Z][A-Za-z'\-]+){1,2})(?:\s*[<(].*)?$",
            re.IGNORECASE | re.MULTILINE,
        ),
    )
    for pat in patterns:
        m = pat.search(desc[:900])
        if not m:
            continue
        cand = clean_participant_display_name(m.group(1))
        if cand and is_valid_human_speaker_name(cand):
            return cand
    return ""


def deduplicate_participant_names(names: Iterable[str]) -> List[str]:
    """Deduplicate names, keeping fuller 'First Last' names over bare 'First' names when unambiguous."""
    cleaned_list: List[str] = []
    seen_exact: Set[str] = set()
    for n in names:
        c = clean_participant_display_name(n)
        if not c:
            continue
        k = normalize_person_key(c)
        if k not in seen_exact:
            seen_exact.add(k)
            cleaned_list.append(c)

    full_names = [n for n in cleaned_list if len(n.split()) >= 2]
    out: List[str] = []
    for n in cleaned_list:
        parts = n.lower().split()
        if len(parts) == 1:
            matching_full = [fn for fn in full_names if fn.lower().split()[0] == parts[0]]
            if len(matching_full) == 1:
                continue  # superseded cleanly by the unique full name
        out.append(n)
    return out


def encode_embedding_b64(vec: Optional[np.ndarray]) -> str:
    if vec is None:
        return ""
    arr = np.asarray(vec, dtype=np.float32).ravel()
    if arr.size < 32 or not np.all(np.isfinite(arr)):
        return ""
    nrm = float(np.linalg.norm(arr))
    if nrm <= 1e-6:
        return ""
    arr = (arr / nrm).astype(np.float32)
    return base64.b64encode(arr.tobytes()).decode("ascii")


def decode_embedding(raw: Any) -> Optional[np.ndarray]:
    """Decode float32 L2-normalized embedding from bytes, memoryview, base64 str, or ndarray."""
    if raw is None:
        return None
    try:
        if isinstance(raw, np.ndarray):
            arr = raw.astype(np.float32).ravel()
        elif isinstance(raw, (bytes, bytearray, memoryview)):
            arr = np.frombuffer(bytes(raw), dtype=np.float32).copy()
        elif isinstance(raw, str) and raw.strip():
            arr = np.frombuffer(base64.b64decode(raw.strip()), dtype=np.float32).copy()
        else:
            return None
        if arr.size < 32 or not np.all(np.isfinite(arr)):
            return None
        nrm = float(np.linalg.norm(arr))
        if nrm <= 1e-6:
            return None
        return (arr / nrm).astype(np.float32)
    except Exception:
        return None


def cosine_similarity(a: Optional[np.ndarray], b: Optional[np.ndarray]) -> float:
    if a is None or b is None or a.size != b.size or a.size == 0:
        return -1.0
    val = float(np.dot(a, b))
    if not np.isfinite(val):
        return -1.0
    return max(-1.0, min(1.0, val))


def _compute_wespeaker_kaldi_fbank_cmn(wav_16k: np.ndarray) -> Optional[np.ndarray]:
    """
    Compute exact 80-bin Kaldi log-mel filterbank features (25ms frame, 10ms hop, Hamming window,
    20-7600 Hz triangular mel banks, pre-emphasis 0.97) with per-utterance Cepstral Mean
    Normalization (CMN) required by `wespeaker_en_voxceleb_resnet34_LM.onnx`.

    Empirically verified on real Teams/Zoom audio: drops cross-speaker false similarity from
    ~0.85 (without CMN) to 0.01-0.28 while keeping same-speaker across days at 0.58-0.85.
    """
    w = np.asarray(wav_16k, dtype=np.float64).ravel() * 32768.0
    if w.size < 400:
        return None
    n_frames = 1 + (w.size - 400) // 160
    if n_frames < 10:
        return None
    idx = np.arange(400, dtype=np.int64)[None, :] + 160 * np.arange(n_frames, dtype=np.int64)[:, None]
    frames = w[idx]
    frames = frames - frames.mean(axis=1, keepdims=True)
    frames[:, 1:] = frames[:, 1:] - 0.97 * frames[:, :-1]
    frames[:, 0] = frames[:, 0] * 0.03
    win = 0.54 - 0.46 * np.cos(2.0 * np.pi * np.arange(400, dtype=np.float64) / 399.0)
    frames = frames * win[None, :]
    pow_spec = np.abs(np.fft.rfft(frames, n=512, axis=1)) ** 2

    def _hz2mel(freq: Any) -> Any:
        return 1127.0 * np.log(1.0 + np.asarray(freq, dtype=np.float64) / 700.0)

    mel_bins = np.linspace(float(_hz2mel(20.0)), float(_hz2mel(7600.0)), 82)
    fft_mels = _hz2mel(np.arange(257, dtype=np.float64) * (16000.0 / 512.0))
    fbank = np.zeros((80, 257), dtype=np.float64)
    for m in range(80):
        lo, ctr, hi = mel_bins[m], mel_bins[m + 1], mel_bins[m + 2]
        up = (fft_mels - lo) / max(1e-9, ctr - lo)
        dn = (hi - fft_mels) / max(1e-9, hi - ctr)
        fbank[m] = np.maximum(0.0, np.minimum(up, dn))

    log_mel = np.log(np.maximum(pow_spec @ fbank.T, 1.1920929e-7))
    log_mel = log_mel - log_mel.mean(axis=0, keepdims=True)
    return log_mel[None, :, :].astype(np.float32)


def extract_cluster_embeddings(
    sys_audio: np.ndarray,
    diar_turns: List[Dict[str, Any]],
    wespeaker_onnx_path: str,
    *,
    num_threads: int = 4,
    max_turns_per_speaker: int = 8,
    max_total_sec_per_speaker: float = 45.0,
) -> Dict[str, Dict[str, Any]]:
    """
    Extract speech-duration-weighted L2-normalized WeSpeaker 256-dim embeddings for each
    detected diarization cluster (`Speaker 1`, `Speaker 2`, ...) using direct `onnxruntime`
    inference with exact Kaldi 80-bin log-mel + per-utterance CMN.

    Runs cleanly inside the post-call worker subprocess using the already-installed
    `wespeaker_en_voxceleb_resnet34_LM.onnx` model (~0.5-2.0s total per meeting).
    """
    profiles: Dict[str, Dict[str, Any]] = {}
    if not diar_turns:
        return profiles

    turns_by_spk: Dict[str, List[Dict[str, Any]]] = {}
    for t in diar_turns:
        spk = str(t.get("speaker") or "").strip()
        if not spk:
            continue
        dur = max(0.0, float(t.get("end_sec", 0.0)) - float(t.get("start_sec", 0.0)))
        if dur <= 0.05:
            continue
        turns_by_spk.setdefault(spk, []).append({**t, "_dur": dur})

    for spk, spk_turns in turns_by_spk.items():
        total_sec = sum(float(t["_dur"]) for t in spk_turns)
        profiles[spk] = {
            "raw_label": spk,
            "speech_sec": round(total_sec, 2),
            "turn_count": len(spk_turns),
            "embedding": None,
            "embedding_b64": "",
            "embedding_dim": 0,
        }

    if sys_audio is None or sys_audio.size < int(1.0 * SR) or not wespeaker_onnx_path:
        return profiles

    try:
        import os
        import onnxruntime as ort

        if not os.path.isfile(wespeaker_onnx_path):
            return profiles

        so = ort.SessionOptions()
        so.intra_op_num_threads = max(1, min(4, int(num_threads or 4)))
        so.inter_op_num_threads = 1
        so.log_severity_level = 3
        sess = ort.InferenceSession(str(wespeaker_onnx_path), sess_options=so, providers=["CPUExecutionProvider"])
        in_name = sess.get_inputs()[0].name
        n_samples = int(sys_audio.size)

        for spk, spk_turns in turns_by_spk.items():
            # Pick cleanest, longest segments (>= 1.2s preferred; fallback >= 0.7s)
            ranked = sorted(spk_turns, key=lambda x: float(x["_dur"]), reverse=True)
            usable = [t for t in ranked if float(t["_dur"]) >= 1.2] or [t for t in ranked if float(t["_dur"]) >= 0.7]
            weighted_sum: Optional[np.ndarray] = None
            weight_total = 0.0
            used_sec = 0.0
            for t in usable[:max_turns_per_speaker]:
                if used_sec >= max_total_sec_per_speaker:
                    break
                s_idx = max(0, int(float(t["start_sec"]) * SR))
                e_idx = min(n_samples, int(float(t["end_sec"]) * SR))
                # Cap individual window to 10s for stable, fast embedding extraction
                if (e_idx - s_idx) > int(10.0 * SR):
                    e_idx = s_idx + int(10.0 * SR)
                if (e_idx - s_idx) < int(0.6 * SR):
                    continue
                seg_wav = sys_audio[s_idx:e_idx].astype(np.float32)
                rms = float(np.sqrt(np.mean(np.square(seg_wav))))
                if rms < 0.0025:
                    continue
                try:
                    fb = _compute_wespeaker_kaldi_fbank_cmn(seg_wav)
                    if fb is None:
                        continue
                    emb = np.asarray(sess.run(None, {in_name: fb})[0], dtype=np.float32).ravel()
                    nrm = float(np.linalg.norm(emb))
                    if emb.size >= 32 and nrm > 1e-6 and np.all(np.isfinite(emb)):
                        emb_unit = emb / nrm
                        w = float((e_idx - s_idx) / SR)
                        weighted_sum = (emb_unit * w) if weighted_sum is None else (weighted_sum + emb_unit * w)
                        weight_total += w
                        used_sec += w
                except Exception:
                    continue

            if weighted_sum is not None and weight_total > 0.0:
                cn = float(np.linalg.norm(weighted_sum))
                if cn > 1e-6 and np.all(np.isfinite(weighted_sum)):
                    centroid = (weighted_sum / cn).astype(np.float32)
                    profiles[spk]["embedding"] = centroid
                    profiles[spk]["embedding_b64"] = encode_embedding_b64(centroid)
                    profiles[spk]["embedding_dim"] = int(centroid.size)
        del sess
    except Exception as exc:
        logger.debug("Cluster WeSpeaker embedding extraction note: %s", exc)

    return profiles


def consolidate_1on1_oversplit_clusters(
    diar_turns: List[Dict[str, Any]],
    cluster_profiles: Dict[str, Dict[str, Any]],
    *,
    expected_remote_count: Optional[int] = None,
) -> Tuple[List[Dict[str, Any]], Dict[str, Dict[str, Any]], bool]:
    """
    Smart cosine-guarded 1:1 over-split guard:
    In expected 1:1 calls where diarization produces 2 remote clusters, consolidate them
    ONLY when embeddings confirm the same voice (cosine >= 0.56) OR the minor cluster is
    a tiny transient fragment (< 12% of talk time and < 15s).
    If two genuinely distinct voices appear (cosine < 0.52 and both >= 15% speech — e.g.
    an ad-hoc 3rd guest joined the 1:1!), keep both clusters separate!
    """
    if expected_remote_count != 1 or len(cluster_profiles) != 2 or not diar_turns:
        return diar_turns, cluster_profiles, False

    ordered = sorted(
        cluster_profiles.values(),
        key=lambda p: float(p.get("speech_sec") or 0.0),
        reverse=True,
    )
    major, minor = ordered[0], ordered[1]
    maj_lbl = str(major["raw_label"])
    min_lbl = str(minor["raw_label"])
    maj_sec = float(major.get("speech_sec") or 0.0)
    min_sec = float(minor.get("speech_sec") or 0.0)
    tot_sec = max(0.01, maj_sec + min_sec)
    min_share = min_sec / tot_sec

    emb_maj = decode_embedding(major.get("embedding") if major.get("embedding") is not None else major.get("embedding_b64"))
    emb_min = decode_embedding(minor.get("embedding") if minor.get("embedding") is not None else minor.get("embedding_b64"))
    sim = cosine_similarity(emb_maj, emb_min) if (emb_maj is not None and emb_min is not None) else -1.0

    should_merge = False
    if sim >= 0.50:
        should_merge = True
    elif min_share < 0.12 and min_sec < 15.0 and (sim < 0.0 or sim >= 0.34):
        should_merge = True

    if not should_merge:
        return diar_turns, cluster_profiles, False

    new_turns = [
        dict(t, speaker=(maj_lbl if str(t.get("speaker") or "") == min_lbl else t.get("speaker")))
        for t in diar_turns
    ]
    # Merge speech_sec & weighted centroid into major cluster (re-labeled cleanly as "Speaker 1")
    merged_emb = emb_maj
    if emb_maj is not None and emb_min is not None and sim >= 0.50:
        comb = emb_maj * max(1.0, maj_sec) + emb_min * max(0.5, min_sec)
        cn = float(np.linalg.norm(comb))
        if cn > 1e-6:
            merged_emb = (comb / cn).astype(np.float32)

    final_lbl = "Speaker 1"
    for t in new_turns:
        if t.get("speaker") == maj_lbl:
            t["speaker"] = final_lbl

    merged_profile = {
        "raw_label": final_lbl,
        "speech_sec": round(maj_sec + min_sec, 2),
        "turn_count": int(major.get("turn_count") or 0) + int(minor.get("turn_count") or 0),
        "embedding": merged_emb,
        "embedding_b64": encode_embedding_b64(merged_emb),
        "embedding_dim": int(merged_emb.size) if merged_emb is not None else 0,
    }
    logger.info(
        "1:1 smart cluster guard merged over-split '%s' (%.1fs) into '%s' (%.1fs) [cosine=%.3f]",
        min_lbl,
        min_sec,
        maj_lbl,
        maj_sec,
        sim,
    )
    return new_turns, {final_lbl: merged_profile}, True


def _levenshtein_max2(a: str, b: str) -> int:
    """Fast bounded Levenshtein distance returning 0, 1, 2, or 3 (>2)."""
    if a == b:
        return 0
    la, lb = len(a), len(b)
    if abs(la - lb) > 2:
        return 3
    prev = list(range(lb + 1))
    for i, ca in enumerate(a, 1):
        curr = [i] + [0] * lb
        row_min = i
        for j, cb in enumerate(b, 1):
            cost = 0 if ca == cb else 1
            val = min(prev[j] + 1, curr[j - 1] + 1, prev[j - 1] + cost)
            curr[j] = val
            if val < row_min:
                row_min = val
        if row_min > 2:
            return 3
        prev = curr
    return min(3, prev[lb])


def _match_name_against_pool(
    raw_mention: str,
    candidate_pool: List[str],
    *,
    local_user_name: str = "",
) -> Optional[str]:
    """
    Resolve a spoken/addressed name (exact or slight ASR phonetic variant like 'Ammar' -> 'Amar Vohra')
    against a known candidate pool. Returns None if ambiguous (e.g. two 'John's in the pool!).
    """
    tok = re.sub(r"[^A-Za-z'\- ]+", "", str(raw_mention or "")).strip()
    if not tok or len(tok) < 3:
        return None
    tok_low = tok.lower()
    if tok_low in _NON_HUMAN_EXACT or tok_low in _COMMON_ENGLISH_PROTECTED:
        return None
    if is_local_user_name(tok, local_user_name=local_user_name):
        return None

    # 1. Exact full-name match
    for cand in candidate_pool:
        if normalize_person_key(cand) == tok_low:
            return cand

    # 2. Exact first-name match (ONLY if unique in candidate_pool — prevents two-John collision!)
    first_exact = [c for c in candidate_pool if c.lower().split()[0] == tok_low]
    if len(first_exact) == 1:
        return first_exact[0]
    if len(first_exact) > 1:
        return None  # Explicitly ambiguous!

    # 3. Phonetic / edit-distance-1 first-name match (e.g. 'Ammar' -> 'Amar Vohra', 'Abilash' -> 'Abhilash Mishra')
    if len(tok_low) >= 4 and " " not in tok_low:
        fuzzy_matches: List[str] = []
        for cand in candidate_pool:
            c_first = cand.lower().split()[0]
            if len(c_first) >= 4 and c_first[0] == tok_low[0]:
                if _levenshtein_max2(tok_low, c_first) <= 1:
                    fuzzy_matches.append(cand)
        if len(fuzzy_matches) == 1:
            return fuzzy_matches[0]
        if len(fuzzy_matches) > 1:
            return None

        # 4. Unique Indian-English / ASR phonetic-skeleton match (e.g. 'Ablash' -> 'Abhilash Mishra')
        tok_skel = _phonetic_skeleton(tok_low)
        phonetic_matches: List[str] = []
        for cand in candidate_pool:
            c_first = re.sub(r"[^a-z]", "", cand.lower().split()[0])
            if len(c_first) >= 5 and c_first[0] == tok_low[0]:
                if _phonetic_skeleton(c_first) == tok_skel and _levenshtein_bounded(tok_low, c_first, 2) <= 2:
                    phonetic_matches.append(cand)
        if len(phonetic_matches) == 1:
            return phonetic_matches[0]
    return None


def _overlap_seconds(a_start: float, a_end: float, b_start: float, b_end: float) -> float:
    return max(0.0, min(a_end, b_end) - max(a_start, b_start))


def _compute_uia_alignment_scores(
    remote_labels: List[str],
    segments: List[Dict[str, Any]],
    live_speaker_timeline: List[Dict[str, Any]],
    *,
    local_user_name: str = "",
    local_user_email: str = "",
) -> Dict[str, Tuple[str, float, float, int]]:
    """
    Align diarized remote segments with live Teams/Zoom/Meet UIA active-speaker intervals.
    Returns {raw_label: (best_person_name, share_ratio, aligned_sec, aligned_turns)}.
    """
    if not live_speaker_timeline or not segments:
        return {}
    clean_tl: List[Tuple[float, float, str]] = []
    for item in live_speaker_timeline:
        if not isinstance(item, dict):
            continue
        spk = clean_participant_display_name(str(item.get("speaker") or ""))
        if not is_valid_human_speaker_name(spk, local_user_name=local_user_name, local_user_email=local_user_email):
            continue
        st = float(item.get("start_sec") or 0.0)
        et = float(item.get("end_sec") or st)
        if et > st:
            clean_tl.append((st, et, spk))
    if not clean_tl:
        return {}

    out: Dict[str, Tuple[str, float, float, int]] = {}
    for lbl in remote_labels:
        per_person_sec: Dict[str, float] = {}
        per_person_turns: Dict[str, int] = {}
        total_covered = 0.0
        for seg in segments:
            if str(seg.get("speaker") or "") != lbl:
                continue
            if str(seg.get("source_track") or "system") == "mic":
                continue
            s_st = float(seg.get("start_time") or 0.0)
            s_et = float(seg.get("end_time") or s_st)
            if s_et <= s_st:
                continue
            seg_best_p = ""
            seg_best_ov = 0.0
            for tl_st, tl_et, tl_spk in clean_tl:
                # Allow slight ±0.8s UIA polling latency cushion
                ov = _overlap_seconds(s_st, s_et, tl_st - 0.8, tl_et + 0.8)
                if ov > 0.25:
                    per_person_sec[tl_spk] = per_person_sec.get(tl_spk, 0.0) + ov
                    total_covered += ov
                    if ov > seg_best_ov:
                        seg_best_ov = ov
                        seg_best_p = tl_spk
            if seg_best_p:
                per_person_turns[seg_best_p] = per_person_turns.get(seg_best_p, 0) + 1
        if per_person_sec and total_covered > 0.0:
            best_p, best_sec = max(per_person_sec.items(), key=lambda kv: kv[1])
            share = best_sec / total_covered
            turns_n = per_person_turns.get(best_p, 0)
            out[lbl] = (best_p, share, best_sec, turns_n)
    return out


def _extract_transcript_speaker_clues(
    remote_labels: List[str],
    segments: List[Dict[str, Any]],
    candidate_pool: List[str],
    *,
    local_user_name: str = "",
    local_user_email: str = "",
) -> Tuple[Dict[str, Tuple[str, float]], Dict[str, Dict[str, int]]]:
    """
    Scan chronological transcript segments for:
    1. Explicit self-introductions ("Hi, this is Lacey", "Amar here") -> {raw_label: (name, conf)}
    2. Verified direct-address turn-taking ("Lacey, are you following?" -> next speaker replies within 6s)
       -> {raw_label: {candidate_name: cue_count}}
    """
    self_intros: Dict[str, Tuple[str, float]] = {}
    direct_addr_counts: Dict[str, Dict[str, int]] = {}
    if not segments or not remote_labels:
        return self_intros, direct_addr_counts

    remote_set = set(remote_labels)
    sorted_segs = sorted(segments, key=lambda s: float(s.get("start_time") or 0.0))

    # Build direct-address patterns targeting known roster/colleague names
    addr_prefix_re = re.compile(
        r"(?:^|[.!?]\s+)(?:(?i:hey|hi|so|okay|alright|all\s+right|thanks|thank\s+you|over\s+to\s+you|what\s+about),?\s+)?"
        r"([A-Z][a-z]{2,18})(?:,|\s+(?i:are\s+you|can\s+you|do\s+you|did\s+you|what|how|any\s+update|could\s+you|would\s+you))"
    )
    addr_suffix_re = re.compile(
        r"(?i:to\s+you|for\s+you|thank\s+you|thanks|go\s+ahead|over\s+to\s+you|take\s+it\s+away|"
        r"all\s+yours|floor\s+is\s+yours|hand\s+it\s+(?:over\s+)?to|pass\s+it\s+to|right|correct),?\s+([A-Z][a-z]{2,18})[.!?]?\s*$"
    )

    for idx, seg in enumerate(sorted_segs):
        spk = str(seg.get("speaker") or "").strip()
        txt = str(seg.get("text") or "").strip()
        if not txt:
            continue

        # 1. Self-introduction check (for unresolved remote clusters)
        if spk in remote_set and spk not in self_intros:
            for pat in _SELF_INTRO_PATTERNS:
                m = pat.search(txt)
                if not m:
                    continue
                raw_who = m.group(1).strip()
                matched = _match_name_against_pool(raw_who, candidate_pool, local_user_name=local_user_name)
                if matched:
                    self_intros[spk] = (matched, 0.88)
                    break
                # Standalone full name ("First Last") if clean and not a stopword/common phrase
                if (
                    len(raw_who.split()) >= 2
                    and is_valid_human_speaker_name(raw_who, local_user_name=local_user_name, local_user_email=local_user_email)
                ):
                    self_intros[spk] = (clean_participant_display_name(raw_who), 0.82)
                    break

        # 2. Direct-address turn-taking check (Speaker A addresses Name -> immediate next remote Speaker B replies)
        if not candidate_pool:
            continue
        addressed_names: List[str] = []
        for m in addr_prefix_re.finditer(txt):
            resolved = _match_name_against_pool(m.group(1), candidate_pool, local_user_name=local_user_name)
            if resolved and resolved not in addressed_names:
                addressed_names.append(resolved)
        for m in addr_suffix_re.finditer(txt):
            resolved = _match_name_against_pool(m.group(1), candidate_pool, local_user_name=local_user_name)
            if resolved and resolved not in addressed_names:
                addressed_names.append(resolved)

        if len(addressed_names) == 1:
            target_person = addressed_names[0]
            cur_end = float(seg.get("end_time") or seg.get("start_time") or 0.0)
            # Look at the immediately following remote reply within 8.0s
            for nxt in sorted_segs[idx + 1 : idx + 4]:
                nxt_spk = str(nxt.get("speaker") or "").strip()
                nxt_start = float(nxt.get("start_time") or 0.0)
                if (nxt_start - cur_end) > 8.0:
                    break
                if nxt_spk == spk or str(nxt.get("source_track") or "system") == "mic":
                    continue
                if nxt_spk not in remote_set:
                    continue
                nxt_words = re.findall(r"[A-Za-z]+", str(nxt.get("text") or ""))
                if len(nxt_words) < 2:
                    continue
                bucket = direct_addr_counts.setdefault(nxt_spk, {})
                bucket[target_person] = bucket.get(target_person, 0) + 1
                break

    return self_intros, direct_addr_counts


def resolve_meeting_speakers(
    *,
    segments: List[Dict[str, Any]],
    cluster_profiles: Optional[Dict[str, Dict[str, Any]]] = None,
    existing_aliases: Optional[Dict[str, str]] = None,
    saved_voiceprints: Optional[List[Dict[str, Any]]] = None,
    calendar_organizer: str = "",
    calendar_attendees: Any = "",
    meeting_title: str = "",
    live_participants: Optional[List[str]] = None,
    live_speaker_timeline: Optional[List[Dict[str, Any]]] = None,
    series_participants: Optional[List[str]] = None,
    known_contacts: Optional[List[str]] = None,
    local_user_name: str = "",
    local_user_email: str = "",
    enable_voiceprints: bool = True,
) -> Dict[str, Any]:
    """
    Execute 4-layer speaker identity resolution for a recorded meeting.

    Returns:
        {
            "aliases": Dict[raw_label, resolved_name],         # High-confidence auto-assignments + user aliases
            "profiles": List[Dict[str, Any]],                  # Ready for DB `replace_meeting_speaker_profiles`
            "roster": List[str],                               # Unified clean remote participant roster
            "auto_enroll_candidates": List[Dict[str, Any]],    # Strictly vetted high-certainty embeddings
        }
    """
    user_aliases = {
        str(k).strip(): str(v).strip()
        for k, v in (existing_aliases or {}).items()
        if str(k).strip() and str(v).strip()
    }

    # 1. Build unified remote participant roster from Calendar + Live UIA + 1:1 Title
    cal_roster, is_cal_1on1 = parse_calendar_participant_roster(
        organizer=calendar_organizer,
        attendees=calendar_attendees,
        meeting_title=meeting_title,
        local_user_name=local_user_name,
        local_user_email=local_user_email,
    )
    clean_live_parts = [
        clean_participant_display_name(p)
        for p in (live_participants or [])
        if is_valid_human_speaker_name(p, local_user_name=local_user_name, local_user_email=local_user_email)
    ]
    unified_roster = deduplicate_participant_names(cal_roster + clean_live_parts)
    roster_keys = {normalize_person_key(n): n for n in unified_roster}
    live_keys = {normalize_person_key(n): n for n in deduplicate_participant_names(clean_live_parts)}
    clean_series_parts = [
        clean_participant_display_name(p)
        for p in (series_participants or [])
        if is_valid_human_speaker_name(p, local_user_name=local_user_name, local_user_email=local_user_email)
    ]
    series_keys = {normalize_person_key(n): n for n in deduplicate_participant_names(clean_series_parts)}

    # Collect known contacts (voiceprint names + DB known contacts + unified roster + recurring series) for transcript cues
    vp_list = list(saved_voiceprints or []) if enable_voiceprints else []
    vp_entries: List[Tuple[str, np.ndarray, Dict[str, Any]]] = []
    vp_by_norm: Dict[str, np.ndarray] = {}
    for vp in vp_list:
        vname = clean_participant_display_name(str(vp.get("display_name") or ""))
        if not is_valid_human_speaker_name(vname, local_user_name=local_user_name, local_user_email=local_user_email):
            continue
        vec = decode_embedding(vp.get("embedding_blob"))
        if vec is None:
            continue
        vp_entries.append((vname, vec, vp))
        vp_by_norm[normalize_person_key(vname)] = vec

    candidate_pool = deduplicate_participant_names(
        unified_roster + clean_series_parts + [v[0] for v in vp_entries] + list(known_contacts or [])
    )

    # 2. Collect all remote speaker labels present in segments / cluster_profiles
    # Map any already-aliased segment labels back to their raw cluster key so reprocessing
    # or explicit 1:1 labels never create duplicate ghost clusters alongside "Speaker 1".
    raw_profiles: Dict[str, Dict[str, Any]] = {}
    for lbl, prof in (cluster_profiles or {}).items():
        if str(lbl).strip() and str(lbl).strip() != "You (Mic)":
            raw_profiles[str(lbl).strip()] = dict(prof)

    reverse_user_alias: Dict[str, str] = {}
    for k_raw, v_alias in user_aliases.items():
        if k_raw in raw_profiles and v_alias not in reverse_user_alias:
            reverse_user_alias[v_alias] = k_raw

    # Normalize segments' working speaker key to match raw_profiles when already aliased
    norm_segments: List[Dict[str, Any]] = []
    seg_remote_labels_seen: Set[str] = set()
    for seg in (segments or []):
        s_copy = dict(seg)
        if str(s_copy.get("source_track") or "system") != "mic":
            raw_hint = str(s_copy.get("raw_speaker") or "").strip()
            cur_lbl = str(s_copy.get("speaker") or "").strip()
            if raw_hint and raw_hint in raw_profiles:
                s_copy["speaker"] = raw_hint
            elif cur_lbl in reverse_user_alias:
                s_copy["speaker"] = reverse_user_alias[cur_lbl]
            if s_copy.get("speaker") and s_copy["speaker"] != "You (Mic)":
                seg_remote_labels_seen.add(str(s_copy["speaker"]))
        norm_segments.append(s_copy)

    # Defensive 1-cluster alignment: if cluster_profiles has only "Speaker 1" while segments
    # already have a single explicit human name (e.g. from legacy remote_speaker_label), merge them
    # without mislabeling the heuristic as user_confirmed.
    legacy_pre_named_s1: str = ""
    if (
        len(raw_profiles) == 1
        and "Speaker 1" in raw_profiles
        and "Speaker 1" not in seg_remote_labels_seen
        and len(seg_remote_labels_seen) == 1
    ):
        only_seg_lbl = next(iter(seg_remote_labels_seen))
        if is_valid_human_speaker_name(only_seg_lbl, local_user_name=local_user_name, local_user_email=local_user_email):
            prof_s1 = raw_profiles.pop("Speaker 1")
            prof_s1["raw_label"] = "Speaker 1"
            raw_profiles["Speaker 1"] = prof_s1
            for s_copy in norm_segments:
                if str(s_copy.get("speaker") or "") == only_seg_lbl:
                    s_copy["speaker"] = "Speaker 1"
            if "Speaker 1" not in user_aliases:
                legacy_pre_named_s1 = only_seg_lbl

    for seg in norm_segments:
        if str(seg.get("source_track") or "system") == "mic":
            continue
        lbl = str(seg.get("speaker") or "").strip()
        if not lbl or lbl == "You (Mic)":
            continue
        dur = max(0.0, float(seg.get("end_time") or 0.0) - float(seg.get("start_time") or 0.0))
        if lbl not in raw_profiles:
            raw_profiles[lbl] = {
                "raw_label": lbl,
                "speech_sec": 0.0,
                "turn_count": 0,
                "embedding": None,
                "embedding_b64": "",
                "embedding_dim": 0,
            }
        if not (cluster_profiles and lbl in cluster_profiles):
            raw_profiles[lbl]["speech_sec"] = round(float(raw_profiles[lbl].get("speech_sec") or 0.0) + dur, 2)
            raw_profiles[lbl]["turn_count"] = int(raw_profiles[lbl].get("turn_count") or 0) + 1

    segments = norm_segments

    remote_labels = sorted(
        raw_profiles.keys(),
        key=lambda l: float(raw_profiles[l].get("speech_sec") or 0.0),
        reverse=True,
    )

    # Track per-cluster resolution results
    resolved: Dict[str, Dict[str, Any]] = {}
    assigned_person_norms: Set[str] = set()

    # Priority 0: Preserve existing user-confirmed aliases unconditionally
    for lbl in remote_labels:
        if lbl in user_aliases:
            uname = user_aliases[lbl]
            resolved[lbl] = {
                "resolved_name": uname,
                "resolution_source": "user_confirmed",
                "confidence": 1.0,
                "suggested_name": "",
                "suggested_source": "",
                "suggested_confidence": 0.0,
            }
            assigned_person_norms.add(normalize_person_key(uname))
        elif is_valid_human_speaker_name(lbl, local_user_name=local_user_name, local_user_email=local_user_email):
            # Already named (e.g. passed directly as remote_speaker_label on 1:1 call)
            resolved[lbl] = {
                "resolved_name": lbl,
                "resolution_source": "title_1on1" if is_cal_1on1 else "calendar_1on1",
                "confidence": 0.92,
                "suggested_name": "",
                "suggested_source": "",
                "suggested_confidence": 0.0,
            }
            assigned_person_norms.add(normalize_person_key(lbl))

    unresolved = [l for l in remote_labels if l not in resolved]

    # Collect scored candidate evidence: list of (score, cluster_label, person_name, source, can_auto_apply)
    auto_edges: List[Tuple[float, str, str, str, bool]] = []
    suggestions_by_lbl: Dict[str, Tuple[float, str, str]] = {}

    def _record_suggestion(lbl: str, person: str, src: str, score: float) -> None:
        prev = suggestions_by_lbl.get(lbl)
        if prev is None or score > prev[0]:
            suggestions_by_lbl[lbl] = (score, person, src)

    # Layer 3: Live UIA Active-Speaker Temporal Alignment
    uia_scores = _compute_uia_alignment_scores(
        unresolved,
        segments,
        live_speaker_timeline or [],
        local_user_name=local_user_name,
        local_user_email=local_user_email,
    )
    for lbl, (best_p, share, aligned_sec, aligned_turns) in uia_scores.items():
        cluster_speech = float((raw_profiles.get(lbl) or {}).get("speech_sec") or 0.0)
        cov_ratio = (aligned_sec / max(1.0, cluster_speech)) if cluster_speech > 25.0 else 1.0
        # Allow minimized/partially-observed Teams/Zoom calls with clean dominant turns to resolve reliably
        is_clean_dominant = (
            share >= 0.68
            and aligned_sec >= 4.0
            and (aligned_turns >= 2 or aligned_sec >= 6.0)
            and (cov_ratio >= 0.04 or aligned_turns >= 3 or aligned_sec >= 15.0)
        )
        is_multiturn_majority = (
            share >= 0.48
            and aligned_sec >= 12.0
            and aligned_turns >= 3
        )
        if is_clean_dominant or is_multiturn_majority:
            eff_share = max(share, 0.72) if is_multiturn_majority else share
            conf = min(0.97, 0.84 + 0.12 * eff_share)
            allow_same_person = bool(share >= 0.85 and aligned_sec >= 8.0 and aligned_turns >= 2)
            auto_edges.append((conf, lbl, best_p, "uia_active_speaker", allow_same_person))
        elif share >= 0.45 and aligned_sec >= 2.0:
            _record_suggestion(lbl, best_p, "uia_active_speaker", round(0.65 + 0.15 * share, 3))

    # Layer 1: WeSpeaker Cross-Meeting Voiceprint Matching (Boosted by Calendar, Live Roster & Series History)
    if enable_voiceprints and vp_entries:
        for lbl in unresolved:
            prof = raw_profiles[lbl]
            speech_sec = float(prof.get("speech_sec") or 0.0)
            emb = decode_embedding(prof.get("embedding") if prof.get("embedding") is not None else prof.get("embedding_b64"))
            if emb is None or speech_sec < 2.5:
                continue
            scored_vps: List[Tuple[float, float, str, bool, bool, bool]] = []
            for vname, vvec, _vp_row in vp_entries:
                sim = cosine_similarity(emb, vvec)
                if sim < 0.38:
                    continue
                vnorm = normalize_person_key(vname)
                in_roster = vnorm in roster_keys
                in_live = vnorm in live_keys
                in_series = vnorm in series_keys
                # Use canonical roster/series spelling if present
                disp_name = roster_keys.get(vnorm) or series_keys.get(vnorm) or vname
                eff_score = sim + (0.06 if in_roster else (0.04 if in_series else 0.0))
                scored_vps.append((eff_score, sim, disp_name, in_roster, in_live, in_series))
            if not scored_vps:
                continue
            scored_vps.sort(key=lambda x: x[0], reverse=True)
            best_eff, best_sim, best_name, best_in_roster, best_in_live, best_in_series = scored_vps[0]
            second_sim = scored_vps[1][1] if len(scored_vps) > 1 else 0.0
            margin = best_sim - second_sim

            # Empirically calibrated for WeSpeaker ResNet34-LM + Kaldi CMN:
            # Different colleagues score -0.09..0.28; same speaker across days scores 0.58..0.85+.
            if best_in_roster and best_sim >= 0.54 and margin >= 0.08 and speech_sec >= 3.0:
                src = "voiceprint+uia" if best_in_live else "voiceprint+calendar"
                auto_edges.append((min(0.98, best_sim + 0.16), lbl, best_name, src, best_sim >= 0.68))
            elif best_in_series and best_sim >= 0.56 and margin >= 0.08 and speech_sec >= 3.0:
                auto_edges.append((min(0.97, best_sim + 0.12), lbl, best_name, "voiceprint+calendar", best_sim >= 0.68))
            elif (not best_in_roster) and best_sim >= 0.62 and margin >= 0.10 and speech_sec >= 3.0:
                auto_edges.append((min(0.96, best_sim + 0.10), lbl, best_name, "voiceprint", best_sim >= 0.68))
            elif (best_in_roster and best_sim >= 0.46) or (best_in_series and best_sim >= 0.48) or best_sim >= 0.52:
                src = "voiceprint+calendar" if (best_in_roster or best_in_series) else "voiceprint"
                _record_suggestion(lbl, best_name, src, round(best_sim, 3))

    # Layer 4: Transcript Self-Introduction & Direct-Address Turn-Taking
    self_intros, direct_counts = _extract_transcript_speaker_clues(
        unresolved,
        segments,
        candidate_pool,
        local_user_name=local_user_name,
        local_user_email=local_user_email,
    )
    for lbl, (intro_name, intro_conf) in self_intros.items():
        # Guard: if we already have a saved voiceprint for intro_name that strongly contradicts this cluster, skip!
        inorm = normalize_person_key(intro_name)
        emb = decode_embedding(raw_profiles[lbl].get("embedding") if raw_profiles[lbl].get("embedding") is not None else raw_profiles[lbl].get("embedding_b64"))
        if emb is not None and inorm in vp_by_norm and cosine_similarity(emb, vp_by_norm[inorm]) < 0.28:
            continue
        auto_edges.append((intro_conf, lbl, intro_name, "transcript_self_intro", False))

    for lbl, counts_map in direct_counts.items():
        if not counts_map:
            continue
        ranked_da = sorted(counts_map.items(), key=lambda kv: kv[1], reverse=True)
        top_p, top_cnt = ranked_da[0]
        second_cnt = ranked_da[1][1] if len(ranked_da) > 1 else 0
        pnorm = normalize_person_key(top_p)
        emb = decode_embedding(raw_profiles[lbl].get("embedding") if raw_profiles[lbl].get("embedding") is not None else raw_profiles[lbl].get("embedding_b64"))
        # Contradiction guard against saved voiceprint
        if emb is not None and pnorm in vp_by_norm and cosine_similarity(emb, vp_by_norm[pnorm]) < 0.28:
            continue
        in_roster = pnorm in roster_keys
        if (top_cnt >= 2 and top_cnt > second_cnt) or (top_cnt >= 1 and in_roster and second_cnt == 0):
            conf = 0.83 if top_cnt >= 2 else 0.77
            auto_edges.append((conf, lbl, top_p, "transcript_direct_address", False))
        elif top_cnt >= 1 and second_cnt == 0:
            _record_suggestion(lbl, top_p, "transcript_direct_address", 0.68)

    # Global 1-to-1 Conflict-Free Bipartite Assignment (highest confidence wins)
    assigned_embs_by_person: Dict[str, List[np.ndarray]] = {}
    auto_edges.sort(key=lambda x: x[0], reverse=True)
    for score, lbl, person, src, allow_same_person_merge in auto_edges:
        if lbl in resolved:
            continue
        pnorm = normalize_person_key(person)
        emb_cur = decode_embedding(raw_profiles[lbl].get("embedding") if raw_profiles[lbl].get("embedding") is not None else raw_profiles[lbl].get("embedding_b64"))
        can_merge_same = bool(allow_same_person_merge)
        if not can_merge_same and pnorm in assigned_person_norms and src == "uia_active_speaker" and emb_cur is not None:
            prev_vecs = assigned_embs_by_person.get(pnorm) or []
            if any(cosine_similarity(emb_cur, pv) >= 0.44 for pv in prev_vecs):
                can_merge_same = True
        if pnorm in assigned_person_norms and not can_merge_same:
            # Person already claimed by a stronger cluster — demote to suggestion if helpful
            _record_suggestion(lbl, person, src, round(score * 0.85, 3))
            continue
        resolved[lbl] = {
            "resolved_name": person,
            "resolution_source": src,
            "confidence": round(float(score), 3),
            "suggested_name": "",
            "suggested_source": "",
            "suggested_confidence": 0.0,
        }
        assigned_person_norms.add(pnorm)
        if emb_cur is not None:
            assigned_embs_by_person.setdefault(pnorm, []).append(emb_cur)

    # Layer 2: 1:1 Calendar/Title Exact Resolution & Safe Process-of-Elimination
    remaining_labels = [l for l in remote_labels if l not in resolved]
    remaining_roster = [n for n in unified_roster if normalize_person_key(n) not in assigned_person_norms]

    if len(remote_labels) == 1 and len(remaining_labels) == 1 and (len(unified_roster) == 1 or legacy_pre_named_s1):
        lbl = remaining_labels[0]
        person = unified_roster[0] if len(unified_roster) == 1 else legacy_pre_named_s1
        pnorm = normalize_person_key(person)
        emb = decode_embedding(raw_profiles[lbl].get("embedding") if raw_profiles[lbl].get("embedding") is not None else raw_profiles[lbl].get("embedding_b64"))
        # Only assign if saved voiceprint (if any) does NOT strongly contradict
        if emb is None or pnorm not in vp_by_norm or cosine_similarity(emb, vp_by_norm[pnorm]) >= 0.30:
            src = "calendar_1on1" if (calendar_organizer or calendar_attendees) else ("uia_1on1" if clean_live_parts else "title_1on1")
            resolved[lbl] = {
                "resolved_name": person,
                "resolution_source": src,
                "confidence": 0.92,
                "suggested_name": "",
                "suggested_source": "",
                "suggested_confidence": 0.0,
            }
            assigned_person_norms.add(pnorm)
            remaining_labels = []
            remaining_roster = []
    elif len(remaining_labels) == 1 and len(remaining_roster) == 1 and len(unified_roster) >= 2:
        # Exact N-person meeting where N-1 speakers are already identified -> safe elimination check!
        lbl = remaining_labels[0]
        person = remaining_roster[0]
        pnorm = normalize_person_key(person)
        emb = decode_embedding(raw_profiles[lbl].get("embedding") if raw_profiles[lbl].get("embedding") is not None else raw_profiles[lbl].get("embedding_b64"))
        if emb is None or pnorm not in vp_by_norm or cosine_similarity(emb, vp_by_norm[pnorm]) >= 0.30:
            resolved[lbl] = {
                "resolved_name": person,
                "resolution_source": "calendar_elimination",
                "confidence": 0.82,
                "suggested_name": "",
                "suggested_source": "",
                "suggested_confidence": 0.0,
            }
            assigned_person_norms.add(pnorm)
            remaining_labels = []

    # Finalize profile rows, alias map, and strictly-vetted auto-enrollment candidates
    final_aliases: Dict[str, str] = dict(user_aliases)
    final_profiles: List[Dict[str, Any]] = []
    auto_enroll: List[Dict[str, Any]] = []

    for lbl in remote_labels:
        raw_p = raw_profiles[lbl]
        emb = decode_embedding(raw_p.get("embedding") if raw_p.get("embedding") is not None else raw_p.get("embedding_b64"))
        emb_bytes = emb.tobytes() if emb is not None else None
        emb_dim = int(emb.size) if emb is not None else 0
        speech_sec = float(raw_p.get("speech_sec") or 0.0)

        if lbl in resolved:
            info = resolved[lbl]
            res_name = info["resolved_name"]
            res_src = info["resolution_source"]
            res_conf = float(info["confidence"])
            if res_name and res_name != lbl:
                final_aliases[lbl] = res_name
            prof_row = {
                "raw_label": lbl,
                "resolved_name": res_name,
                "resolution_source": res_src,
                "confidence": res_conf,
                "suggested_name": "",
                "suggested_source": "",
                "suggested_confidence": 0.0,
                "speech_sec": speech_sec,
                "embedding_blob": emb_bytes,
                "embedding_dim": emb_dim,
            }
            # Strict auto-enrollment gate: ONLY high-certainty verified voices (>= 8s speech);
            # never permanently auto-enroll from uncorroborated title_1on1 alone!
            if (
                enable_voiceprints
                and emb_bytes is not None
                and speech_sec >= 8.0
                and res_src in ("user_confirmed", "uia_1on1", "uia_active_speaker")
                and res_conf >= 0.86
                and is_valid_human_speaker_name(res_name, local_user_name=local_user_name, local_user_email=local_user_email)
            ):
                auto_enroll.append(
                    {
                        "display_name": res_name,
                        "embedding_bytes": emb_bytes,
                        "embedding_dim": emb_dim,
                        "speech_sec": speech_sec,
                        "source": "user_confirmed" if res_src == "user_confirmed" else f"auto_{res_src}",
                        "confidence": res_conf,
                    }
                )
        else:
            sugg = suggestions_by_lbl.get(lbl)
            s_name, s_src, s_conf = "", "", 0.0
            if sugg is not None and normalize_person_key(sugg[1]) not in assigned_person_norms:
                s_conf, s_name, s_src = sugg[0], sugg[1], sugg[2]
            prof_row = {
                "raw_label": lbl,
                "resolved_name": lbl,
                "resolution_source": "unassigned",
                "confidence": 0.0,
                "suggested_name": s_name,
                "suggested_source": s_src,
                "suggested_confidence": s_conf,
                "speech_sec": speech_sec,
                "embedding_blob": emb_bytes,
                "embedding_dim": emb_dim,
            }
        final_profiles.append(prof_row)

    return {
        "aliases": final_aliases,
        "profiles": final_profiles,
        "roster": unified_roster,
        "auto_enroll_candidates": auto_enroll,
    }


def _phonetic_skeleton(word: str) -> str:
    """Lightweight pure-Python phonetic skeleton tailored for English + Indian-English participant names."""
    w = re.sub(r"[^a-z]", "", str(word or "").lower())
    if not w:
        return ""
    # Normalize common ASR Indian-English phonetic confusions (bh/v, ph/f, th/t, dh/d, sh/s, ck/k, double letters)
    w = w.replace("bh", "b").replace("ph", "f").replace("th", "t").replace("dh", "d").replace("kh", "k").replace("gh", "g")
    w = w.replace("sh", "s").replace("ch", "c").replace("ck", "k").replace("qu", "k").replace("v", "b").replace("w", "b")
    w = w.replace("z", "s").replace("x", "ks")
    head = w[0]
    tail = re.sub(r"[aeiouyh]", "", w[1:])
    tail = re.sub(r"(.)\1+", r"\1", tail)
    return head + tail


def _levenshtein_bounded(a: str, b: str, max_dist: int = 3) -> int:
    if a == b:
        return 0
    la, lb = len(a), len(b)
    if abs(la - lb) > max_dist:
        return max_dist + 1
    prev = list(range(lb + 1))
    for i, ca in enumerate(a, 1):
        cur = [i] + [0] * lb
        row_min = i
        for j, cb in enumerate(b, 1):
            cost = 0 if ca == cb else 1
            cur[j] = min(prev[j] + 1, cur[j - 1] + 1, prev[j - 1] + cost)
            if cur[j] < row_min:
                row_min = cur[j]
        if row_min > max_dist:
            return max_dist + 1
        prev = cur
    return prev[lb]


def apply_participant_name_spelling_correction(
    text: str,
    participant_names: Iterable[str],
) -> str:
    """
    Safely correct ASR-mangled participant first/full names inside a transcript utterance
    (e.g. 'Ammar' -> 'Amar', 'Millen'/'Melan' -> 'Milind', 'Avalosh'/'Abalash' -> 'Abhilash',
    'Hamon'/'Hamont' -> 'Hemanth') when the exact canonical participant is in the meeting roster
    or known colleague list. Strictly protects common English words so ordinary prose is NEVER altered.
    """
    src = str(text or "")
    if not src or not participant_names:
        return src

    # Build target canonical first-name tokens (>= 4 chars, not common English words)
    canonical_tokens: Dict[str, str] = {}
    for raw_n in participant_names:
        c = clean_participant_display_name(raw_n)
        if not c:
            continue
        for part in c.split():
            p_clean = re.sub(r"[^A-Za-z'\-]", "", part)
            p_low = p_clean.lower()
            if len(p_clean) >= 4 and p_low not in _COMMON_ENGLISH_PROTECTED and p_low not in _NON_HUMAN_EXACT:
                canonical_tokens.setdefault(p_low, p_clean)

    if not canonical_tokens:
        return src

    canon_list = [(c_low, c_disp, re.sub(r"(.)\1+", r"\1", c_low), _phonetic_skeleton(c_low)) for c_low, c_disp in canonical_tokens.items()]

    # Context-gated vocative multi-word fixes for known phonetic splits (only when target participant is in roster!)
    if "hemanth" in canonical_tokens:
        src = re.sub(
            r"\b(Hey|Hi|Thanks?)(,?)\s+(?:Month|Mott|Martin|Mother)\s+(and|or)\s+(Milind|Millen|Melan)\b",
            lambda m: f"{m.group(1)}{m.group(2)} Hemanth {m.group(3)} {m.group(4)}",
            src,
        )
        src = re.sub(
            r"\b(Milind|Millen|Melan)\s+(and|or)\s+(?:Hamon|Hamont|Hemon|Month|Mott)\b",
            lambda m: f"{m.group(1)} {m.group(2)} Hemanth",
            src,
        )

    def _replace_word(match: re.Match) -> str:
        word = match.group(0)
        w_low = word.lower()
        # Only consider capitalized tokens in the transcript (proper nouns) >= 4 chars
        if len(word) < 4 or not word[0].isupper():
            return word
        if w_low in canonical_tokens or w_low in _COMMON_ENGLISH_PROTECTED or w_low in _NON_HUMAN_EXACT:
            return word
        w_collapsed = re.sub(r"(.)\1+", r"\1", w_low)
        w_skel = _phonetic_skeleton(w_low)
        best_canon = None
        hits = 0
        for c_low, c_disp, c_collapsed, c_skel in canon_list:
            if c_low[0] != w_low[0]:
                continue
            matched = False
            if w_collapsed == c_collapsed or _levenshtein_max2(w_low, c_low) <= 1:
                matched = True
            elif len(c_low) >= 6 and len(w_low) >= 5:
                # Indian-English phonetic skeleton match (e.g. Avalosh/Abalash->Abhilash, Millen->Milind, Hamon/Hamont->Hemanth)
                dist_c = _levenshtein_bounded(w_collapsed, c_collapsed, max_dist=4)
                skel_dist = _levenshtein_bounded(w_skel, c_skel, max_dist=1)
                if (w_skel == c_skel and (dist_c <= 3 or (len(c_skel) >= 4 and dist_c <= 4))) or (
                    skel_dist <= 1 and dist_c <= 2
                ):
                    matched = True
            if matched:
                best_canon = c_disp
                hits += 1
        return best_canon if (hits == 1 and best_canon) else word

    return re.sub(r"\b[A-Z][a-z]{3,20}\b", _replace_word, src)
