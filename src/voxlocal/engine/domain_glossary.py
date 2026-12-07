"""
VOX Context-Gated Domain Glossary & Conservative Transcript Reconstruction (v2.15.0).

Design principles:
1. Non-destructive: `raw_text` is NEVER mutated; every normalization produces `corrected_text`
   and appends structured audit entries to `processing_history`.
2. Zero false positives in everyday English:
   - Tier 1 handles unambiguous acronyms/compounds (WFX, PLM, ERP, BOM, SKU, Pantone, tech pack,
     lab dip, subcategory, lifecycle stage, colorway, eyewear, headwear) plus user dictionary
     and knowledge-base glossary entries.
   - Tier 2 handles homophones (`skew -> SKU`, `skies code -> size code`, `panto -> Pantone`,
     `tech back -> tech pack`, `lab diff/tip -> lab dip`, `eye frame/iframe -> eyewear frame`,
     `IVR lens -> eyewear lens`, `parallel accessories -> apparel accessories`, `waste -> waist`,
     `hex/rgb -> HEX/RGB`, `po/wo -> PO/WO`, `bon -> BOM`) ONLY when BOTH meeting-level domain
     confidence AND tight local collocation/negative-guard rules pass.
3. Conservative same-speaker sentence stitching & punctuation polish:
   - Only stitches adjacent same-speaker, same-track segments with short pause (<= 0.85s)
     when the first segment is syntactically incomplete or the second starts lowercase,
     always preserving full concatenated `raw_text` and exact start/end timestamps.
"""

from __future__ import annotations

import json
import re
from typing import Any, Dict, List, Optional, Sequence, Tuple

_BLOCKED_VOICE_COMMANDS = {
    "in caps",
    "all caps",
    "in a cats",
    "in cats",
    "all cats",
    "press enter",
    "new line",
    "delete that",
    "scratch that",
    "send it",
}

_DOMAIN_ANCHOR_PATTERNS: List[Tuple[str, re.Pattern[str]]] = [
    ("wfx", re.compile(r"\bwfx\b", re.I)),
    ("plm", re.compile(r"\bplm\b", re.I)),
    ("erp", re.compile(r"\berp\b", re.I)),
    ("bom", re.compile(r"\bboms?\b|\bbill\s+of\s+materials?\b", re.I)),
    ("sku", re.compile(r"\bskus?\b", re.I)),
    ("tech_pack", re.compile(r"\btech[\s-]*packs?\b", re.I)),
    ("lab_dip", re.compile(r"\blab[\s-]+dips?\b", re.I)),
    ("pantone", re.compile(r"\bpantones?\b", re.I)),
    ("swatch", re.compile(r"\bswatch(?:es)?\b", re.I)),
    ("color_card", re.compile(r"\bcolou?r\s+(?:card|library|palette|code|codes|way|ways)\b", re.I)),
    ("colorway", re.compile(r"\bcolou?rways?\b", re.I)),
    ("eyewear", re.compile(r"\beye[\s-]*wear\b|\bsunglass(?:es)?\b|\bframe\s+colou?r\b|\blens\s+colou?r\b", re.I)),
    ("headwear", re.compile(r"\bhead[\s-]*wear\b", re.I)),
    ("apparel", re.compile(r"\bapparel\b|\bgarments?\b|\bmerchandising\b|\bseasonality\b", re.I)),
    ("lifecycle_stage", re.compile(r"\blife[\s-]*cycle\s+stages?\b", re.I)),
    ("product_group", re.compile(r"\bproduct\s+groups?\b|\bsub[\s-]*categor(?:y|ies)\b", re.I)),
    ("article_code", re.compile(r"\barticle\s+codes?\b|\bstyle\s+codes?\b|\bsize\s+(?:code|codes|name|range|scale|chart)\b", re.I)),
    ("cut_ticket", re.compile(r"\bcut\s+tickets?\b|\bcost\s+sheets?\b|\bcarry[\s-]*overs?\b", re.I)),
    ("purchase_order", re.compile(r"\bpurchase\s+orders?\b|\bwork\s+orders?\b", re.I)),
    ("netsuite", re.compile(r"\bnetsuite\b|\bsandbox\b|\bconnector\b", re.I)),
]

_EYEWEAR_ANCHOR_RE = re.compile(
    r"\b(?:eye[\s-]*wear|sunglass(?:es)?|glasses|optical|frame\s+colou?r|lens\s+colou?r|"
    r"tortoise|polarized|temple|bridge|lenses)\b",
    re.I,
)

_SIZING_ANCHOR_RE = re.compile(
    r"\b(?:size\s+(?:code|codes|name|range|scale|chart)|sizing|inseam|waist|denim|jeans|"
    r"pants|trousers|garment|apparel|xs|xxl|2xl|3xl|4xl|5xl|numeric\s+size)\b",
    re.I,
)

_WFX_ANCHOR_RE = re.compile(r"\bwfx\b", re.I)

# Tier 1: Unambiguous capitalization & compound canonicalization (always safe)
_TIER1_RULES: List[Tuple[str, re.Pattern[str], Any]] = [
    ("t1_wfx", re.compile(r"(?<!\w)wfx(?!\w)", re.I), "WFX"),
    ("t1_plm", re.compile(r"(?<!\w)plm(?!\w)", re.I), "PLM"),
    ("t1_erp", re.compile(r"(?<!\w)erp(?!\w)", re.I), "ERP"),
    ("t1_bom", re.compile(r"(?<!\w)bom(s?)(?!\w)", re.I), lambda m: "BOMs" if m.group(1) else "BOM"),
    ("t1_sku", re.compile(r"(?<!\w)sku(s?)(?!\w)", re.I), lambda m: "SKUs" if m.group(1) else "SKU"),
    ("t1_pantone", re.compile(r"(?<!\w)pantone(s?)(?!\w)", re.I), lambda m: "Pantones" if m.group(1) else "Pantone"),
    ("t1_netsuite", re.compile(r"(?<!\w)net\s*suite(?!\w)", re.I), "NetSuite"),
    ("t1_techpack", re.compile(r"(?<!\w)tech[\s-]*pack(s?)(?!\w)", re.I), lambda m: f"tech pack{m.group(1).lower()}"),
    ("t1_labdip", re.compile(r"(?<!\w)lab[\s-]+dip(s?)(?!\w)", re.I), lambda m: f"lab dip{m.group(1).lower()}"),
    ("t1_eyewear", re.compile(r"(?<!\w)eye\s+wear(?!\w)", re.I), "eyewear"),
    ("t1_headwear", re.compile(r"(?<!\w)head\s+wear(?!\w)", re.I), "headwear"),
    ("t1_colorway", re.compile(r"(?<!\w)colou?r\s+way(s?)(?!\w)", re.I), lambda m: f"colorway{m.group(1).lower()}"),
    ("t1_subcategory", re.compile(r"(?<!\w)sub[\s-]+categor(y|ies)(?!\w)", re.I), lambda m: f"subcategor{m.group(1).lower()}"),
    ("t1_lifecycle_stage", re.compile(r"(?<!\w)life[\s-]+cycle\s+stage(s?)(?!\w)", re.I), lambda m: f"lifecycle stage{m.group(1).lower()}"),
]

# Tier 2: Strict context-gated homophone / domain-disambiguation rules.
# Each entry: (rule_id, pattern, repl_fn_or_str, pos_context_re, neg_context_re, domain_gate, window_chars)
# domain_gate: "domain" (domain_score >= 0.25), "eyewear", "sizing", "wfx", or "local_only"
_TIER2_RULES: List[Tuple[str, re.Pattern[str], Any, re.Pattern[str], Optional[re.Pattern[str]], str, int]] = [
    (
        "t2_skew_to_sku",
        re.compile(r"(?<!\w)skew(s?)(?!\w)", re.I),
        lambda m: "SKUs" if m.group(1) else "SKU",
        re.compile(
            r"\b(?:code|codes|number|numbers|logic|level|style|styles|colou?r|colou?rs|"
            r"size|sizes|product|products|item|items|article|variant|variants|matrix|"
            r"create|creating|generate|separate|unique|single|duplicate|combination|combinations|"
            r"wfx|plm|erp|bom|inventory|master|sheet|worksheet|spreadsheet|column|slashes|"
            r"xs|xl|xxl|naming|setup|structure|per)\b",
            re.I,
        ),
        re.compile(
            r"\b(?:skew(?:s)?\s+(?:the\s+)?(?:data|results|metrics|numbers|survey|average|"
            r"distribution|curve|report|stats|statistics|findings|perception|bias)|"
            r"skewed|skewing|statistical|histogram|bell\s+curve)\b",
            re.I,
        ),
        "domain",
        95,
    ),
    (
        "t2_skies_code_to_size_code",
        re.compile(r"(?<!\w)skies\s+code(s?)(?!\w)", re.I),
        lambda m: f"size code{m.group(1).lower()}",
        re.compile(r"\b(?:size|sizing|name|code|wfx|plm|style|article|range|scale|recommend|same|different)\b", re.I),
        None,
        "domain",
        90,
    ),
    (
        "t2_panto_to_pantone",
        re.compile(r"(?<!\w)(?:panto|pentone|pan[\s-]+tone)(s?)(?!\w)", re.I),
        lambda m: "Pantones" if m.group(1) else "Pantone",
        re.compile(
            r"\b(?:colou?r|colou?rs|code|codes|number|swatch|swatches|lab|dip|hex|rgb|"
            r"card|shade|reference|tcx|tpx|fabric|lens|frame|palette|library|standard|"
            r"spectrum|makers?|guidance|chip)\b",
            re.I,
        ),
        re.compile(r"\b(?:pantomime|theatre|theater|stage\s+show)\b", re.I),
        "domain",
        110,
    ),
    (
        "t2_tech_back_to_tech_pack",
        re.compile(r"(?<!\w)tech\s+back(s?)(?!\w)", re.I),
        lambda m: f"tech pack{m.group(1).lower()}",
        re.compile(
            r"\b(?:sheet|wfx|plm|spec|specs|factory|vendor|supplier|bom|style|garment|"
            r"measurement|measurements|send|sending|generate|export|page|pdf|build|create|"
            r"review|download|sample|production|design|colou?r|size|chip|swatch|library|rgb|hex)\b",
            re.I,
        ),
        re.compile(r"\b(?:bring\s+tech\s+back|get\s+tech\s+back)\b", re.I),
        "domain",
        120,
    ),
    (
        "t2_lab_diff_to_lab_dip",
        re.compile(r"(?<!\w)(?:lab\s+(?:diff|tip)|lap\s+dip)(s?)(?!\w)", re.I),
        lambda m: f"lab dip{m.group(1).lower()}",
        re.compile(
            r"\b(?:colou?r|colou?rs|swatch|shade|pantone|approve|approval|factory|mill|"
            r"vendor|dye|fabric|submit|submission|wfx|plm|standard)\b",
            re.I,
        ),
        None,
        "domain",
        95,
    ),
    (
        "t2_color_car_to_color_card",
        re.compile(r"(?<!\w)(colou?r)\s+car(s?)(?!\w)", re.I),
        lambda m: f"{m.group(1).lower()} card{m.group(2).lower()}",
        re.compile(
            r"\b(?:swatch|palette|pantone|wfx|plm|library|setup|code|frame|lens|style|"
            r"vendor|supplier|add|create|upload|sheet|excel|master|list|manage|option|"
            r"field|tab|section|system|separate|common|blank|blanks|pull)\b",
            re.I,
        ),
        re.compile(r"\b(?:drive|driving|vehicle|sedan|suv|dealership|garage|parking|paint\s+job)\b", re.I),
        "domain",
        100,
    ),
    (
        "t2_eye_frame_to_eyewear_frame",
        re.compile(r"(?<!\w)(?:eye\s*frame|iframe)(s?)(?!\w)", re.I),
        lambda m: f"eyewear frame{m.group(1).lower()}",
        re.compile(
            r"\b(?:lens|lenses|eyewear|sunglass(?:es)?|glasses|optical|colou?r|colou?rs|"
            r"swatch|black|smoke|tortoise|clear|pink|amber|temple|bridge|style|sku|wfx|repeated)\b",
            re.I,
        ),
        re.compile(r"\b(?:html|embed|embedded|widget|browser|dom|url|src|css|javascript|webpage)\b", re.I),
        "eyewear",
        110,
    ),
    (
        "t2_ivr_to_eyewear",
        re.compile(
            r"(?<!\w)(?:ivr|iv)\s+(lens(?:es)?|frames?|colou?rs?|styles?|categor(?:y|ies)|products?|groups?|skus?)(?!\w)",
            re.I,
        ),
        lambda m: f"eyewear {m.group(1).lower()}",
        re.compile(r"\b(?:lens|lenses|frame|frames|colou?r|colou?rs|eyewear|sunglass|glasses|combination|wfx|sku)\b", re.I),
        re.compile(r"\b(?:phone|telephony|call\s+center|voice\s+menu|dial|keypad|pbx)\b", re.I),
        "eyewear",
        90,
    ),
    (
        "t2_parallel_to_apparel",
        re.compile(
            r"(?<!\w)parallel\s+(accessories|brands?|lines?|categor(?:y|ies)|groups?|products?|items?|sizing|sizes|colou?rs?)(?!\w)",
            re.I,
        ),
        lambda m: f"apparel {m.group(1).lower()}",
        re.compile(r"\b(?:eyewear|headwear|blank|blanks|colou?r\s+card|wfx|plm|garment|style|footwear|men'?s|women'?s|label)\b", re.I),
        re.compile(r"\b(?:in\s+parallel|parallel\s+processing|parallel\s+tracks|run\s+in\s+parallel)\b", re.I),
        "domain",
        120,
    ),
    (
        "t2_waste_to_waist",
        re.compile(r"(?<!\w)waste(s?)(?!\w)", re.I),
        lambda m: f"waist{m.group(1).lower()}",
        re.compile(
            r"\b(?:size|sizes|sizing|inseam|length|pant|pants|trouser|trousers|denim|jeans|"
            r"short|shorts|fit|regular|long|tall|petite|hip|chest|measurement|measurements|"
            r"inch|inches|cm|numeric|w|w\d{2}|28|29|30|31|32|33|34|36|38|40|xs|xl|xxl)\b",
            re.I,
        ),
        re.compile(
            r"\b(?:waste\s+(?:of\s+)?(?:time|money|effort|resources|space|energy|water|budget)|"
            r"don'?t\s+waste|not\s+a\s+waste|zero\s+waste|reduce\s+waste|fabric\s+waste|"
            r"material\s+waste|plastic\s+waste|food\s+waste|landfill|recycle)\b",
            re.I,
        ),
        "sizing",
        130,
    ),
    (
        "t2_devfex_to_wfx",
        re.compile(r"(?<!\w)(?:dev\s*fex|double\s*u\s*f\s*x|w\s+f\s+x)(?!\w)", re.I),
        "WFX",
        re.compile(r"\b(?:system|plm|erp|color|size|style|sku|team|setup|implementation|connector|bom|wfx)\b", re.I),
        None,
        "wfx",
        100,
    ),
    (
        "t2_hex_upper",
        re.compile(r"(?<!\w)hex(?!\w)"),
        "HEX",
        re.compile(r"\b(?:colou?r|colou?rs|code|codes|rgb|pantone|swatch|palette|cmyk|library|chip|field)\b", re.I),
        re.compile(r"\b(?:css|stylesheet|html|javascript|unicode|memory|address|byte|bytes|binary|opcode|dump)\b", re.I),
        "domain",
        90,
    ),
    (
        "t2_rgb_upper",
        re.compile(r"(?<!\w)rgb(?!\w)"),
        "RGB",
        re.compile(r"\b(?:colou?r|colou?rs|code|codes|value|values|hex|pantone|swatch|palette|cmyk|library|spectrum|chip)\b", re.I),
        None,
        "local_only",
        90,
    ),
    (
        "t2_po_upper",
        re.compile(r"(?<!\w)po(s?)(?!\w)"),
        lambda m: "POs" if m.group(1) else "PO",
        re.compile(r"\b(?:purchase\s+order|order|orders|number|vendor|factory|supplier|create|issue|release|wfx|erp|netsuite|shipment|production)\b", re.I),
        None,
        "domain",
        75,
    ),
    (
        "t2_wo_upper",
        re.compile(r"(?<!\w)wo(s?)(?!\w)"),
        lambda m: "WOs" if m.group(1) else "WO",
        re.compile(r"\b(?:work\s+order|order|orders|number|factory|production|wfx|erp|cut\s+ticket)\b", re.I),
        None,
        "domain",
        75,
    ),
    (
        "t2_bon_to_bom",
        re.compile(r"(?<!\w)bon(?!\w)", re.I),
        "BOM",
        re.compile(r"\b(?:cut\s+ticket|cost|costing|sheet|factory|sorting|wfx|plm|component|material|trim|fabric|line\s+item|style)\b", re.I),
        re.compile(r"\b(?:bon\s+voyage|bon\s+appetit|bon\s+jour)\b", re.I),
        "domain",
        85,
    ),
]


def _match_case_replacement(orig: str, repl: str, at_sentence_start: bool) -> str:
    """Preserve uppercase sentence start when replacing lowercase phrases, keeping acronyms intact."""
    if not repl:
        return repl
    # Keep intentional acronyms / proper nouns as-is (WFX, SKU, Pantone, NetSuite, HEX, RGB, PO, WO, BOM)
    if any(ch.isupper() for ch in repl):
        return repl
    if at_sentence_start:
        return repl[0].upper() + repl[1:]
    return repl


def _is_sentence_start(text: str, pos: int) -> bool:
    before = text[:pos].rstrip()
    if not before:
        return True
    return before[-1] in ".?!\n"


def compute_domain_confidence(
    text_or_segments: Any,
    *,
    meeting_title: str = "",
    extra_terms: Optional[Sequence[str]] = None,
) -> Dict[str, Any]:
    """
    Compute meeting-level domain context profile from transcript text/segments + title.
    Used to gate Tier-2 homophone corrections so non-domain conversations are untouched.
    """
    parts: List[str] = []
    if meeting_title:
        parts.append(str(meeting_title))
    if isinstance(text_or_segments, str):
        parts.append(text_or_segments)
    elif isinstance(text_or_segments, (list, tuple)):
        for item in text_or_segments:
            if isinstance(item, dict):
                parts.append(str(item.get("raw_text") or item.get("text") or ""))
            else:
                parts.append(str(item or ""))
    if extra_terms:
        parts.extend(str(t) for t in extra_terms if t)

    blob = "\n".join(parts)
    if not blob.strip():
        return {
            "domain_score": 0.0,
            "eyewear_context": False,
            "apparel_sizing_context": False,
            "wfx_context": False,
            "matched_anchors": [],
            "total_hits": 0,
        }

    matched: List[str] = []
    total_hits = 0
    for name, rx in _DOMAIN_ANCHOR_PATTERNS:
        hits = rx.findall(blob)
        if hits:
            matched.append(name)
            total_hits += len(hits)

    # Strong confidence as soon as >=2 distinct anchors or >=4 total domain mentions exist
    distinct = len(matched)
    score = min(1.0, round((distinct * 0.16) + min(0.32, total_hits * 0.03), 3))
    if distinct == 1 and total_hits < 3:
        score = min(score, 0.20)

    return {
        "domain_score": score,
        "eyewear_context": bool(_EYEWEAR_ANCHOR_RE.search(blob)),
        "apparel_sizing_context": bool(_SIZING_ANCHOR_RE.search(blob)),
        "wfx_context": bool(_WFX_ANCHOR_RE.search(blob)),
        "matched_anchors": sorted(matched),
        "total_hits": total_hits,
    }


def _build_user_rules(
    vocabulary: Optional[List[Dict[str, Any]]] = None,
    glossary_items: Optional[List[Dict[str, Any]]] = None,
) -> List[Tuple[str, str, str]]:
    """Build deterministic (spoken_phrase, replacement, source_tag) tuples from DB vocab & knowledge items."""
    rules: List[Tuple[str, str, str]] = []
    seen_low: set[str] = set()

    for row in (vocabulary or []):
        is_act = row.get("is_active", 1)
        if is_act is not None and int(is_act) == 0:
            continue
        cat = str(row.get("category") or "").strip().lower()
        if "accent" in cat:
            continue
        sp = str(row.get("spoken_phrase") or "").strip()
        rep = str(row.get("replacement") or "").strip()
        if sp and rep and sp.lower() not in _BLOCKED_VOICE_COMMANDS and len(sp) >= 3 and sp.lower() not in seen_low:
            if sp != rep:
                rules.append((sp, rep, "user_vocabulary"))
                seen_low.add(sp.lower())

    for item in (glossary_items or []):
        itype = str(item.get("item_type") or "").lower()
        if itype not in ("glossary", "acronym", "entity", "participant"):
            continue
        canonical = str(item.get("title") or "").strip()
        if not canonical or len(canonical) < 2:
            continue
        meta_raw = item.get("metadata_json") or "{}"
        meta: Dict[str, Any] = {}
        if isinstance(meta_raw, dict):
            meta = meta_raw
        elif isinstance(meta_raw, str):
            try:
                meta = json.loads(meta_raw) if meta_raw.strip().startswith("{") else {}
            except Exception:
                meta = {}
        aliases = meta.get("aliases") or []
        if isinstance(aliases, str):
            aliases = [a.strip() for a in aliases.split(",") if a.strip()]
        for al in aliases:
            al_s = str(al).strip()
            if al_s and len(al_s) >= 2 and al_s.lower() != canonical.lower() and al_s.lower() not in seen_low:
                if al_s.lower() not in _BLOCKED_VOICE_COMMANDS:
                    rules.append((al_s, canonical, "knowledge_glossary"))
                    seen_low.add(al_s.lower())

        # Also enforce canonical casing for multi-char proper/mixed-case knowledge titles (e.g. "NetSuite", "Strata", "La Ligne")
        if (
            len(canonical) >= 4
            and any(c.isupper() for c in canonical)
            and canonical.lower() not in seen_low
            and canonical.lower() not in _BLOCKED_VOICE_COMMANDS
        ):
            rules.append((canonical.lower(), canonical, "knowledge_title_case"))
            seen_low.add(canonical.lower())

    rules.sort(key=lambda r: -len(r[0]))
    return rules


def apply_contextual_domain_glossary(
    raw_text: str,
    *,
    domain_profile: Optional[Dict[str, Any]] = None,
    vocabulary: Optional[List[Dict[str, Any]]] = None,
    glossary_items: Optional[List[Dict[str, Any]]] = None,
) -> Tuple[str, List[Dict[str, Any]]]:
    """
    Apply Tier-1 + context-gated Tier-2 glossary rules and user dictionary rules to `raw_text`.
    Returns `(corrected_text, changes)` without mutating the caller's `raw_text`.
    """
    original = str(raw_text or "").strip()
    if not original:
        return "", []

    prof = domain_profile if isinstance(domain_profile, dict) else compute_domain_confidence(original)
    domain_score = float(prof.get("domain_score") or 0.0)
    eyewear_ctx = bool(prof.get("eyewear_context"))
    sizing_ctx = bool(prof.get("apparel_sizing_context"))
    wfx_ctx = bool(prof.get("wfx_context"))

    text = original
    changes: List[Dict[str, Any]] = []

    # 1. User vocabulary & knowledge glossary (longest phrase first)
    for sp, rep, src_tag in _build_user_rules(vocabulary=vocabulary, glossary_items=glossary_items):
        pat = re.compile(rf"(?<!\w){re.escape(sp)}(?!\w)", re.IGNORECASE)

        def _user_sub(m: re.Match[str], _rep: str = rep, _src: str = src_tag) -> str:
            orig_tok = m.group(0)
            if orig_tok == _rep:
                return orig_tok
            changes.append({"stage": _src, "from": orig_tok, "to": _rep})
            return _rep

        text = pat.sub(_user_sub, text)

    # 2. Tier-1 unambiguous domain canonicalization
    for rule_id, rx, repl_spec in _TIER1_RULES:
        def _t1_sub(m: re.Match[str], _rid: str = rule_id, _spec: Any = repl_spec) -> str:
            orig_tok = m.group(0)
            raw_rep = _spec(m) if callable(_spec) else str(_spec)
            rep = _match_case_replacement(orig_tok, raw_rep, _is_sentence_start(m.string, m.start()))
            if rep != orig_tok:
                changes.append({"stage": "domain_glossary_t1", "rule": _rid, "from": orig_tok, "to": rep})
            return rep

        text = rx.sub(_t1_sub, text)

    # 3. Tier-2 strict context-gated homophone & domain disambiguation
    for rule_id, rx, repl_spec, pos_re, neg_re, gate, win_chars in _TIER2_RULES:
        if gate == "domain" and domain_score < 0.25:
            continue
        if gate == "eyewear" and not eyewear_ctx:
            continue
        if gate == "sizing" and not sizing_ctx:
            continue
        if gate == "wfx" and not (wfx_ctx or domain_score >= 0.35):
            continue

        def _t2_sub(
            m: re.Match[str],
            _rid: str = rule_id,
            _spec: Any = repl_spec,
            _pos: re.Pattern[str] = pos_re,
            _neg: Optional[re.Pattern[str]] = neg_re,
            _win: int = win_chars,
        ) -> str:
            src_str = m.string
            s0 = max(0, m.start() - _win)
            e0 = min(len(src_str), m.end() + _win)
            ctx_window = src_str[s0:e0]
            if _neg is not None and _neg.search(ctx_window):
                return m.group(0)
            if not _pos.search(ctx_window):
                return m.group(0)
            orig_tok = m.group(0)
            raw_rep = _spec(m) if callable(_spec) else str(_spec)
            rep = _match_case_replacement(orig_tok, raw_rep, _is_sentence_start(src_str, m.start()))
            if rep != orig_tok:
                changes.append({"stage": "domain_glossary_t2", "rule": _rid, "from": orig_tok, "to": rep})
            return rep

        text = rx.sub(_t2_sub, text)

    text = re.sub(r"\s+", " ", text).strip()
    return text, changes


_LOWERCASE_BRAND_PREFIXES = ("eBay", "iOS", "iPad", "iPhone", "macOS", "x86", "gRPC")
_DIRECT_QUESTION_START_RE = re.compile(
    r"^(?:who|what|when|where|why|how|can|could|would|will|should|do|does|did|is|are|was|were|have|has)\b",
    re.I,
)
_STANDALONE_I_RE = re.compile(r"(?<!\w)i(?=(?:\s|'m\b|'ll\b|'ve\b|'d\b|[,?.!;:]|$))")


def polish_segment_punctuation(text: str) -> Tuple[str, List[Dict[str, Any]]]:
    """
    Conservative local punctuation & capitalization polish for meeting transcript segments.
    Never invents or deletes words; only fixes sentence-initial capitalization, standalone `i`,
    and missing terminal punctuation.
    """
    s = re.sub(r"\s+", " ", str(text or "")).strip()
    if not s:
        return "", []
    orig = s

    # Capitalize first character unless intentional camel-brand prefix
    if s[0].islower() and not any(s.startswith(b) for b in _LOWERCASE_BRAND_PREFIXES):
        s = s[0].upper() + s[1:]

    # Capitalize standalone lowercase 'i' / "i'm" / "i'll" / "i've" / "i'd"
    s = _STANDALONE_I_RE.sub("I", s)

    # Capitalize first letter after terminal sentence punctuation (`. `, `? `, `! `)
    s = re.sub(r"([.?!]\s+)([a-z])", lambda m: m.group(1) + m.group(2).upper(), s)

    # Ensure terminal punctuation if segment ends on an alphanumeric character
    if s and s[-1].isalnum():
        # Check last clause after final `.`, `?`, `!`
        last_clause = re.split(r"[.?!]\s+", s)[-1].strip()
        wc = len(last_clause.split())
        if wc >= 4 and _DIRECT_QUESTION_START_RE.match(last_clause):
            s = s + "?"
        else:
            s = s + "."

    changes: List[Dict[str, Any]] = []
    if s != orig:
        changes.append({"stage": "punctuation_polish", "from_len": len(orig), "to_len": len(s)})
    return s, changes


def _load_history_list(seg: Dict[str, Any]) -> List[Dict[str, Any]]:
    raw = seg.get("processing_history")
    if isinstance(raw, list):
        return [dict(x) for x in raw if isinstance(x, dict)]
    raw_json = seg.get("processing_history_json")
    if isinstance(raw_json, str) and raw_json.strip().startswith("["):
        try:
            parsed = json.loads(raw_json)
            if isinstance(parsed, list):
                return [dict(x) for x in parsed if isinstance(x, dict)]
        except Exception:
            pass
    return []


def apply_glossary_and_reconstruct_segments(
    segments: List[Dict[str, Any]],
    *,
    vocabulary: Optional[List[Dict[str, Any]]] = None,
    glossary_items: Optional[List[Dict[str, Any]]] = None,
    meeting_title: str = "",
    enable_glossary: bool = True,
    enable_reconstruction: bool = True,
    max_gap_sec: float = 0.85,
    max_merged_chars: int = 450,
) -> Tuple[List[Dict[str, Any]], Dict[str, Any]]:
    """
    Meeting-level pass over post-diarization segments:
    1. Computes meeting-level domain confidence across all segments.
    2. Applies two-tier context-gated domain glossary while keeping `raw_text` strictly immutable.
    3. Conservatively stitches broken same-speaker fragments and polishes punctuation/casing.
    4. Writes `processing_history_json` with full per-segment audit traceability.
    """
    if not segments:
        return [], {"domain_profile": compute_domain_confidence(""), "glossary_edits": 0, "stitched_count": 0, "punctuation_edits": 0}

    prof = compute_domain_confidence(segments, meeting_title=meeting_title)
    glossary_edit_count = 0
    punct_edit_count = 0
    stitched_count = 0

    working: List[Dict[str, Any]] = []
    for raw_seg in sorted(segments, key=lambda s: (float(s.get("start_time") or 0.0), float(s.get("end_time") or 0.0))):
        seg = dict(raw_seg)
        hist = _load_history_list(seg)
        immutable_raw = str(seg.get("raw_text") or seg.get("text") or "").strip()
        cur_txt = str(seg.get("corrected_text") or seg.get("text") or immutable_raw).strip()

        if enable_glossary and cur_txt:
            g_txt, g_changes = apply_contextual_domain_glossary(
                cur_txt,
                domain_profile=prof,
                vocabulary=vocabulary,
                glossary_items=glossary_items,
            )
            if g_changes:
                glossary_edit_count += len(g_changes)
                hist.extend(g_changes)
                cur_txt = g_txt

        seg["raw_text"] = immutable_raw
        seg["text"] = cur_txt
        seg["corrected_text"] = cur_txt if cur_txt != immutable_raw else ""
        seg["_hist"] = hist
        working.append(seg)

    # Conservative same-speaker sentence reconstruction
    if enable_reconstruction and len(working) > 1:
        merged: List[Dict[str, Any]] = []
        for seg in working:
            if not merged:
                merged.append(seg)
                continue
            prev = merged[-1]
            same_spk = str(prev.get("speaker") or "") == str(seg.get("speaker") or "")
            same_trk = str(prev.get("source_track") or "") == str(seg.get("source_track") or "")
            gap = float(seg.get("start_time") or 0.0) - float(prev.get("end_time") or 0.0)
            prev_txt = str(prev.get("text") or "").strip()
            cur_txt = str(seg.get("text") or "").strip()
            combined_len = len(prev_txt) + 1 + len(cur_txt)

            prev_incomplete = bool(prev_txt) and (prev_txt[-1] not in ".?!")
            cur_continuation = bool(cur_txt) and (cur_txt[0].islower() or prev_txt.endswith((",", "-", "—", "...")))

            if (
                same_spk
                and same_trk
                and -0.05 <= gap <= max_gap_sec
                and combined_len <= max_merged_chars
                and (prev_incomplete or cur_continuation)
            ):
                prev["end_time"] = max(float(prev.get("end_time") or 0.0), float(seg.get("end_time") or 0.0))
                prev["raw_text"] = f"{prev.get('raw_text', '').strip()} {seg.get('raw_text', '').strip()}".strip()
                prev["text"] = f"{prev_txt} {cur_txt}".strip()
                prev["normalized_text"] = f"{str(prev.get('normalized_text') or prev.get('raw_text') or '').strip()} {str(seg.get('normalized_text') or seg.get('raw_text') or '').strip()}".strip()
                prev_hist = prev.get("_hist", [])
                prev_hist.extend(seg.get("_hist", []))
                prev_hist.append(
                    {
                        "stage": "sentence_stitch",
                        "merged_from_sec": round(float(seg.get("start_time") or 0.0), 2),
                        "gap_sec": round(gap, 3),
                    }
                )
                prev["_hist"] = prev_hist
                stitched_count += 1
            else:
                merged.append(seg)
        working = merged

    # Final conservative punctuation & casing polish + audit history serialization
    final_segments: List[Dict[str, Any]] = []
    for idx, seg in enumerate(working):
        hist = seg.pop("_hist", [])
        if enable_reconstruction:
            pol_txt, p_changes = polish_segment_punctuation(str(seg.get("text") or ""))
            if p_changes:
                punct_edit_count += len(p_changes)
                hist.extend(p_changes)
                seg["text"] = pol_txt
        raw_t = str(seg.get("raw_text") or "").strip()
        fin_t = str(seg.get("text") or raw_t).strip()
        seg["text"] = fin_t
        seg["corrected_text"] = fin_t if fin_t != raw_t else ""
        seg["segment_index"] = idx
        seg["processing_history"] = hist
        seg["processing_history_json"] = json.dumps(hist, ensure_ascii=False)
        final_segments.append(seg)

    stats = {
        "domain_profile": prof,
        "glossary_edits": glossary_edit_count,
        "stitched_count": stitched_count,
        "punctuation_edits": punct_edit_count,
    }
    return final_segments, stats
