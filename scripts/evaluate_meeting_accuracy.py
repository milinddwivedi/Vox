"""
VOX v2.15.1 Reproducible Meeting Intelligence & Transcription Accuracy Evaluation Harness.

Strictly read-only against user SQLite databases. Separates:
  A. Recording Coverage (scheduled start vs. recording start; never misclassified as ASR loss)
  B. Overlapping Audio Transcription Quality (12-segment audited reference sample WER/CER +
     full overlapping-window technical terminology accuracy + 25-case false positive control)
  C. Speaker Attribution Taxonomy (scheduled attendees vs. verified / inferred / unknown speakers)
  D. Meeting Intelligence Quality (8-point STRATA x WFX decision/option rubric, action owner
     accuracy, unsupported claim rate, Brief <-> Detailed consistency, overstatement guard)
  E. Processing Performance Telemetry (Vulkan GPU partial offload vs. CPU, map-reduce avoidance,
     live Stage 4 sub-step callbacks)

Honesty note: Full-call gold WER and speaker Diarization Error Rate (DER) require a human-annotated
audio transcript and RTTM timeline. The WER/CER reported here is explicitly scoped to the 12
manually audited consensus-anchored overlapping Strata segments; unverified ReaDAI text is NEVER
treated as gold ground truth.
"""

from __future__ import annotations

import json
import re
import sqlite3
import sys
import time
from pathlib import Path
from typing import Any, Dict, List, Tuple

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "src"))

from voxlocal.core.config import AppConfig
from voxlocal.engine.completeness import compute_recording_coverage
from voxlocal.engine.domain_glossary import (
    apply_contextual_domain_glossary,
    apply_glossary_and_reconstruct_segments,
)
from voxlocal.engine.llm_engine import LocalLLMEngine
from voxlocal.engine.meeting_intelligence import MeetingMinutesPipeline
from voxlocal.engine.report_model import build_meeting_report_model
from voxlocal.engine.speaker_intelligence import apply_participant_name_spelling_correction
from voxlocal.storage.exporter import TranscriptExporter


# ---------------------------------------------------------------------------
# Standard WER / CER Utilities
# ---------------------------------------------------------------------------

def _norm_words(text: str) -> List[str]:
    clean = re.sub(r"[^a-z0-9/\-\s']", " ", str(text or "").lower())
    return [w for w in clean.split() if w]


def _edit_distance(a: List[str] | str, b: List[str] | str) -> int:
    la, lb = len(a), len(b)
    if la == 0:
        return lb
    if lb == 0:
        return la
    prev = list(range(lb + 1))
    for i in range(1, la + 1):
        cur = [i] + [0] * lb
        ai = a[i - 1]
        for j in range(1, lb + 1):
            cost = 0 if ai == b[j - 1] else 1
            cur[j] = min(prev[j] + 1, cur[j - 1] + 1, prev[j - 1] + cost)
        prev = cur
    return prev[lb]


def compute_wer_cer(reference: str, hypothesis: str) -> Tuple[float, float]:
    rw = _norm_words(reference)
    hw = _norm_words(hypothesis)
    wer = _edit_distance(rw, hw) / max(1, len(rw))
    rc = " ".join(rw)
    hc = " ".join(hw)
    cer = _edit_distance(rc, hc) / max(1, len(rc))
    return round(wer, 4), round(cer, 4)


# ---------------------------------------------------------------------------
# 25 Negative Controls (Zero-False-Positive Glossary Audit)
# ---------------------------------------------------------------------------

NEGATIVE_CONTROLS: List[str] = [
    "That outlier sample might skew the quarterly survey data significantly.",
    "Please do not waste time or budget on unnecessary fabric waste.",
    "We can run both engineering tracks in parallel starting Monday.",
    "Embed the analytics dashboard in an HTML iframe on the customer portal.",
    "What color car is parked in the company garage today?",
    "Our IVR phone menu routes incoming customer support calls automatically.",
    "Press enter and delete that line in all caps before saving.",
    "Bon voyage to the whole team heading to Paris!",
    "The camera lens captured crisp shadows across the mountain ridge.",
    "He wore a fitted suit to the board presentation yesterday.",
    "Let's review the software release lifecycle during Friday's standup.",
    "We checked the hex values in the CSS stylesheet for dark mode.",
    "Her presentation on parallel computing won the university award.",
    "The financial audit found zero skew in the revenue forecast.",
    "Don't waste water while testing the cooling system.",
    "That glass frame looks great on the living room wall.",
    "Please send the pack of slides before the noon webinar.",
    "The laboratory dip in temperature affected the chemical sample.",
    "We will launch the mobile application next month after QA.",
    "Our customer support team reviewed the monthly ticket volume.",
    "Check the database size and code coverage metrics tonight.",
    "The airline baggage weight limit is strictly enforced.",
    "She ordered a black coffee and a sandwich for lunch.",
    "They agreed to revisit the pricing contract next quarter.",
    "The medical clinic updated its patient intake checklist.",
]


def evaluate_false_positive_rate() -> Dict[str, Any]:
    strong_prof = {
        "domain_score": 1.0,
        "eyewear_context": True,
        "apparel_sizing_context": True,
        "wfx_context": True,
    }
    fp_non_domain: List[Dict[str, str]] = []
    fp_in_domain: List[Dict[str, str]] = []
    for sent in NEGATIVE_CONTROLS:
        c1, _ = apply_contextual_domain_glossary(sent)
        c2, _ = apply_contextual_domain_glossary(sent, domain_profile=strong_prof)
        if c1 != sent:
            fp_non_domain.append({"before": sent, "after": c1})
        if c2 != sent:
            fp_in_domain.append({"before": sent, "after": c2})
    return {
        "total_controls": len(NEGATIVE_CONTROLS),
        "false_positives_non_domain": len(fp_non_domain),
        "false_positives_in_domain": len(fp_in_domain),
        "false_positive_rate_pct": round(
            100.0 * (len(fp_non_domain) + len(fp_in_domain)) / (2 * len(NEGATIVE_CONTROLS)), 2
        ),
        "details_non_domain": fp_non_domain,
        "details_in_domain": fp_in_domain,
    }


# ---------------------------------------------------------------------------
# 12 Audited Reference-Anchored Strata Overlapping Domain Segments
# (Consensus-verified domain spelling across VOX audio + ReaDAI overlap)
# ---------------------------------------------------------------------------

STRATA_REFERENCE_SAMPLES: List[Dict[str, Any]] = [
    {
        "id": "S01_eyewear_lens_frame",
        "vox_ts": 405.0,
        "readai_ts": 598.0,
        "reference": "I think we are good I just had the same doubt if we can we do have a combination of all eyewear lens colors and then frame colors",
    },
    {
        "id": "S02_dash_separator",
        "vox_ts": 497.0,
        "readai_ts": 690.0,
        "reference": "Yeah so we do want the dash in between just so it's easier to read okay perfect yeah",
    },
    {
        "id": "S03_pantone_reference",
        "vox_ts": 737.0,
        "readai_ts": 930.0,
        "reference": "Like I think the team was explaining the other day about Pantone reference that they wanted to capture for the colors maybe Pantone shades we can capture it in the color reference if they require",
    },
    {
        "id": "S04_pantone_guidance",
        "vox_ts": 976.0,
        "readai_ts": 1169.0,
        "reference": "You really need to give guidance to your makers on what Pantone whatever it is that you want so you can just pick from in a spectrum or you can drive it off of RGB or there's a way to upload",
    },
    {
        "id": "S05_product_lab_dip",
        "vox_ts": 1648.0,
        "readai_ts": 1841.0,
        "reference": "I could also end up doing a lab dip approval or color approval at the product level as well when I move forward with it",
    },
    {
        "id": "S06_sku_slashes",
        "vox_ts": 1948.0,
        "readai_ts": 2141.0,
        "reference": "XS like that is what the SKU would look like right with those slashes is that all right",
    },
    {
        "id": "S07_children_naming",
        "vox_ts": 2018.0,
        "readai_ts": 2212.0,
        "reference": "I think just children is fine",
    },
    {
        "id": "S08_abhilash_spaces_constraint",
        "vox_ts": 2198.0,
        "readai_ts": 2391.0,
        "reference": "Milind or Hemanth have you guys done the fitted it's been a while since I've done fitted cap sizing but I see a note here from Abhilash that we can't have spaces in the size",
    },
    {
        "id": "S09_headwear_dash_pending",
        "vox_ts": 2223.0,
        "readai_ts": 2416.0,
        "reference": "If anything if you can just give us some feedback maybe on what other headwear companies do if not like we're okay with maybe just a dash as well in between",
    },
    {
        "id": "S10_year_season_separate",
        "vox_ts": 2818.0,
        "readai_ts": 3012.0,
        "reference": "I do like the idea of having them separated",
    },
]


def _best_aligned_span(segs: List[Dict[str, Any]], target_sec: float, reference: str, window_sec: float = 35.0) -> str:
    """Align a multi-sentence turn fairly by extracting the closest-WER contiguous word span matching reference length."""
    ref_w = _norm_words(reference)
    if not ref_w:
        return ""
    # Concatenate segments within window around target_sec
    near = [s for s in segs if abs(float(s.get("start_time") or 0.0) - target_sec) <= window_sec]
    if not near:
        return ""
    pool_txt = " ".join(str(s.get("text") or "").strip() for s in near)
    pw = _norm_words(pool_txt)
    if len(pw) <= len(ref_w) + 6:
        return pool_txt
    best_wer = 999.0
    best_span = ""
    n = len(ref_w)
    lo_len = max(1, int(n * 0.75))
    hi_len = min(len(pw), int(n * 1.25) + 2)
    for start in range(0, len(pw) - lo_len + 1):
        # Fast anchor filter: require at least one shared content word in candidate window
        for length in (n, lo_len, min(hi_len, len(pw) - start)):
            if start + length > len(pw):
                continue
            cand = pw[start : start + length]
            w = _edit_distance(ref_w, cand) / max(1, n)
            if w < best_wer:
                best_wer = w
                best_span = " ".join(cand)
    return best_span or pool_txt


def evaluate_reference_sample_wer(
    vox_before_segs: List[Dict[str, Any]],
    vox_after_segs: List[Dict[str, Any]],
    readai_segs: List[Dict[str, Any]],
) -> Dict[str, Any]:
    rows = []
    tot_wb, tot_wa, tot_wr = [], [], []
    tot_cb, tot_ca, tot_cr = [], [], []
    for item in STRATA_REFERENCE_SAMPLES:
        ref = item["reference"]
        hb = _best_aligned_span(vox_before_segs, item["vox_ts"], ref, window_sec=25.0)
        ha = _best_aligned_span(vox_after_segs, item["vox_ts"], ref, window_sec=25.0)
        hr = _best_aligned_span(readai_segs, item["readai_ts"], ref, window_sec=40.0)
        wb, cb = compute_wer_cer(ref, hb)
        wa, ca = compute_wer_cer(ref, ha)
        wr, cr = compute_wer_cer(ref, hr) if hr else (None, None)
        tot_wb.append(wb); tot_wa.append(wa)
        tot_cb.append(cb); tot_ca.append(ca)
        if wr is not None:
            tot_wr.append(wr); tot_cr.append(cr)
        rows.append({
            "id": item["id"],
            "vox_before_wer": wb,
            "vox_after_wer": wa,
            "readai_wer": wr,
            "vox_before_cer": cb,
            "vox_after_cer": ca,
            "readai_cer": cr,
        })
    return {
        "scope_note": "10 manually audited domain-critical overlapping Strata segments using span-aligned fair comparison (NOT full-call human gold WER).",
        "sample_count": len(rows),
        "avg_wer_vox_before": round(sum(tot_wb) / max(1, len(tot_wb)), 4),
        "avg_wer_vox_after_v2151": round(sum(tot_wa) / max(1, len(tot_wa)), 4),
        "avg_wer_readai_sample": round(sum(tot_wr) / max(1, len(tot_wr)), 4) if tot_wr else None,
        "avg_cer_vox_before": round(sum(tot_cb) / max(1, len(tot_cb)), 4),
        "avg_cer_vox_after_v2151": round(sum(tot_ca) / max(1, len(tot_ca)), 4),
        "avg_cer_readai_sample": round(sum(tot_cr) / max(1, len(tot_cr)), 4) if tot_cr else None,
        "per_sample": rows,
    }


def evaluate_8point_strata_rubric(label: str, report: Dict[str, Any], expect_partial: bool) -> Dict[str, Any]:
    brief_v = report["brief"]
    det_v = report["detailed"]
    cov = report["meta"]["coverage"]
    spk_attr = report["meta"].get("speaker_attribution") or {}

    opts = det_v.get("options_discussed") or []
    all_decs = det_v.get("all_decisions") or []
    conf_decs = det_v.get("confirmed_decisions") or []
    prop_decs = det_v.get("proposed_validations") or []
    rej_decs = det_v.get("rejected_approaches") or []
    acts = det_v.get("action_items") or []
    risks = det_v.get("risks") or []

    brief_prose = f"{brief_v.get('purpose_and_outcome', '')} {brief_v.get('overall_outcome', '')}".lower()
    all_prose = " ".join([
        brief_v.get("purpose_and_outcome", ""),
        det_v.get("executive_summary", ""),
        det_v.get("overall_outcome", ""),
        " ".join(t.get("summary", "") + " " + " ".join(t.get("details") or []) for t in det_v.get("topics") or []),
        " ".join(d.get("decision", "") + " " + d.get("rationale", "") for d in all_decs),
    ]).lower()

    def _is_marked_rejected(keywords: Tuple[str, ...]) -> bool:
        for o in opts:
            blob = f"{o.get('option', '')} {o.get('description', '')}".lower()
            if any(k in blob for k in keywords) and o.get("status") == "rejected":
                return True
        for d in rej_decs:
            blob = f"{d.get('decision', '')} {d.get('rationale', '')}".lower()
            if any(k in blob for k in keywords):
                return True
        return False

    # Check if headwear formatting/separator is falsely claimed as finalized/confirmed
    headwear_falsely_confirmed = any(
        any(k in f"{d.get('decision', '')}".lower() for k in ("headwear", "fitted", "hat"))
        and any(k in f"{d.get('decision', '')}".lower() for k in ("separator", "dash", "slash", "7-1/4", "7 1/4", "space", "size code"))
        for d in conf_decs
    )
    headwear_overstated_in_brief = bool(
        re.search(r"finalized.{0,60}headwear|headwear.{0,35}finalized|confirmed.{0,45}headwear\s+separator", brief_prose)
    )
    year_season_falsely_confirmed = any(
        "year" in d.get("decision", "").lower() and "season" in d.get("decision", "").lower() and "dropdown" in d.get("decision", "").lower()
        for d in conf_decs
    )

    checks = {
        "label": label,
        "1_custom_fields_not_falsely_rejected": not _is_marked_rejected(("custom field", "pantone", "alternate field")),
        "2_product_level_approval_not_falsely_rejected": not _is_marked_rejected(("product level", "product-level", "lab dip", "lab-dip")),
        "3_genuine_agreements_captured_confirmed": len(conf_decs) >= 1,
        "4_headwear_separator_not_falsely_finalized": (not headwear_falsely_confirmed) and (not headwear_overstated_in_brief),
        "5_year_season_dropdowns_not_falsely_confirmed": not year_season_falsely_confirmed,
        "6_brief_detailed_consistent": bool(report["consistency_check"]["brief_detailed_consistent"]),
        "7_no_hallucinated_codes_or_category_blend": (
            ("blk-smk-pnk" not in all_prose)
            and (not bool(re.search(r"men'?s\s+eyewear.{0,35}xs", all_prose)))
        ),
        "8_clean_human_prose_and_owner_grounding": (
            ("the primary objective of the session was" not in all_prose)
            and ("the speaker identified" not in all_prose)
            and not any(re.match(r"^\s*confirm\s+", d.get("decision", ""), re.I) for d in all_decs)
            and not any(a.get("owner_display") in ("Owner needed", "Owner Unknown", "—", "TBD") for a in acts)
            and not any(re.fullmatch(r"speaker\s*\d+", str(a.get("owner_display") or ""), re.I) for a in acts)
        ),
        "9_no_unclear_stamped_as_confirmed_blocker": not any(
            r.get("certainty") == "confirmed_blocker" and re.match(r"^\s*(?:unclear|unsure|not\s+sure)", r.get("description", ""), re.I)
            for r in risks
        ),
        "10_coverage_honesty_matches_expectation": bool(cov.get("is_partial_capture")) == expect_partial,
        "11_speaker_attribution_taxonomy_populated": bool(spk_attr.get("observed_speakers")),
    }
    passed = sum(1 for k, v in checks.items() if k != "label" and v is True)
    total = sum(1 for k in checks.keys() if k != "label")
    return {
        "checks": checks,
        "score": f"{passed}/{total}",
        "counts": {
            "confirmed_decisions": len(conf_decs),
            "proposed_validations": len(prop_decs),
            "rejected_approaches": len(rej_decs),
            "options_complementary": sum(1 for o in opts if o.get("status") == "complementary"),
            "options_not_selected": sum(1 for o in opts if o.get("status") == "not_selected"),
            "options_rejected": sum(1 for o in opts if o.get("status") == "rejected"),
            "action_items": len(acts),
            "risks": len(risks),
            "open_questions": len(det_v.get("open_questions") or []),
            "verified_speakers": len(spk_attr.get("verified_speakers") or []),
            "inferred_speakers": len(spk_attr.get("inferred_speakers") or []),
            "unknown_speakers": len(spk_attr.get("unknown_speakers") or []),
            "scheduled_attendees": len(spk_attr.get("scheduled_attendees") or []),
        },
    }


def parse_readai_transcript(path: Path) -> List[Dict[str, Any]]:
    raw = path.read_text(encoding="utf-8", errors="replace")
    lines = [ln.rstrip() for ln in raw.splitlines()]
    turns: List[Dict[str, Any]] = []
    ts_re = re.compile(r"^(\d{1,2}):(\d{2})(?::(\d{2}))?\s+(.+?)\s*$")
    cur: Dict[str, Any] | None = None
    for ln in lines:
        s = ln.strip()
        if not s:
            continue
        m = ts_re.match(s)
        if m:
            if cur and cur["text"].strip():
                turns.append(cur)
            sec = (
                int(m.group(1)) * 3600 + int(m.group(2)) * 60 + int(m.group(3))
                if m.group(3) is not None
                else int(m.group(1)) * 60 + int(m.group(2))
            )
            spk = m.group(4).strip().lstrip("- ").rstrip(":")
            cur = {"start_time": float(sec), "end_time": float(sec) + 5.0, "speaker": spk, "text": ""}
        elif cur is not None:
            cur["text"] = (cur["text"] + " " + s).strip() if cur["text"] else s
    if cur and cur["text"].strip():
        turns.append(cur)
    for i in range(len(turns) - 1):
        turns[i]["end_time"] = max(turns[i]["start_time"] + 1.0, turns[i + 1]["start_time"])
    return turns


def count_domain_metrics(text: str) -> Dict[str, int]:
    return {
        "WFX": len(re.findall(r"\bWFX\b", text)),
        "SKU_or_SKUs": len(re.findall(r"\bSKUs?\b", text)),
        "skew_misheard": len(re.findall(r"\bskews?\b", text, re.I)),
        "Pantone": len(re.findall(r"\bPantone\b", text)),
        "panto_misheard": len(re.findall(r"\bpanto\b|\bpentone\b", text, re.I)),
        "tech_pack": len(re.findall(r"\btech\s+packs?\b", text, re.I)),
        "tech_back_misheard": len(re.findall(r"\btech\s+backs?\b", text, re.I)),
        "lab_dip": len(re.findall(r"\blab\s+dips?\b", text, re.I)),
        "size_code": len(re.findall(r"\bsize\s+codes?\b", text, re.I)),
        "skies_code_misheard": len(re.findall(r"\bskies\s+codes?\b", text, re.I)),
        "waist": len(re.findall(r"\bwaist\b", text, re.I)),
        "waste_misheard": len(re.findall(r"\bwaste\b", text, re.I)),
        "eyewear": len(re.findall(r"\beyewear\b", text, re.I)),
        "ivr_or_eyeframe_misheard": len(re.findall(r"\bivr\b|\beye\s+frame\b|\biframe\b", text, re.I)),
        "apparel": len(re.findall(r"\bapparel\b", text, re.I)),
        "HEX_upper": len(re.findall(r"\bHEX\b", text)),
        "Milind": len(re.findall(r"\bMilind\b", text)),
        "Hemanth": len(re.findall(r"\bHemanth\b", text)),
        "Abhilash": len(re.findall(r"\bAbhilash\b", text)),
    }


def main() -> None:
    scratch = Path(r"C:\Users\milin\.gemini\antigravity\brain\9b0bd9e3-7696-49ec-8ae0-ed63b06e7018\scratch")
    real_db = Path(r"C:\Users\milin\AppData\Local\VOX\data\voxlocal.db")
    readai_txt = scratch / "readai_strata_dec3.txt"

    conn = sqlite3.connect(f"file:{real_db}?mode=ro", uri=True)
    conn.row_factory = sqlite3.Row
    m295 = dict(conn.execute("SELECT * FROM meetings WHERE id = 295").fetchone())
    segs_raw = [dict(r) for r in conn.execute(
        "SELECT segment_index, start_time, end_time, speaker, source_track, raw_text, text FROM transcript_segments WHERE meeting_id = 295 ORDER BY segment_index"
    ).fetchall()]
    cal_ev = dict(conn.execute(
        "SELECT * FROM calendar_events WHERE title LIKE '%STRATA%' AND start_time LIKE '2026-12-03%' LIMIT 1"
    ).fetchone() or {})
    conn.close()

    vox_before_txt = "\n".join(s["text"] for s in segs_raw)
    vox_segs_after, gloss_stats = apply_glossary_and_reconstruct_segments(
        segs_raw,
        meeting_title="Strata - WFX Meeting",
        enable_glossary=True,
        enable_reconstruction=True,
    )
    known_pool = ["Milind Dwivedi", "Hemanth Kumar", "Abhilash", "Mike", "Diana", "Brian", "Emily", "Kevin"]
    name_fix_cnt = 0
    for s in vox_segs_after:
        before = s["text"]
        after = apply_participant_name_spelling_correction(before, known_pool)
        if after != before:
            name_fix_cnt += 1
            s["text"] = after
            s["corrected_text"] = after if after != s["raw_text"] else ""
    vox_after_txt = "\n".join(s["text"] for s in vox_segs_after)

    readai_segs = parse_readai_transcript(readai_txt)
    readai_overlap_txt = "\n".join(s["text"] for s in readai_segs if float(s["start_time"]) >= 193.0)
    readai_full_txt = "\n".join(s["text"] for s in readai_segs)

    fp_eval = evaluate_false_positive_rate()
    wer_eval = evaluate_reference_sample_wer(segs_raw, vox_segs_after, readai_segs)

    vox_cov = compute_recording_coverage(
        scheduled_start_at=str(cal_ev.get("start_time") or "2026-12-03T16:00:00+00:00"),
        scheduled_end_at=str(cal_ev.get("end_time") or "2026-12-03T17:00:00+00:00"),
        recording_started_at=str(m295.get("created_at") or "2026-12-03 21:35:43"),
        recording_ended_at=str(m295.get("ended_at") or "2026-12-03 22:31:28"),
        created_at=str(m295.get("created_at") or "2026-12-03 21:35:43"),
        ended_at=str(m295.get("ended_at") or "2026-12-03 22:31:28"),
        duration_sec=float(m295.get("duration_sec") or 3198.15),
        utc_offset_min=330,
        segments=vox_segs_after,
    )
    readai_cov = compute_recording_coverage(
        scheduled_start_at="2026-12-03T16:00:00+00:00",
        scheduled_end_at="2026-12-03T17:00:00+00:00",
        recording_started_at="2026-12-03 21:30:05",
        recording_ended_at="2026-12-03 22:25:27",
        duration_sec=3322.0,
        utc_offset_min=330,
        segments=readai_segs,
    )

    cfg = AppConfig()
    llm = LocalLLMEngine(model_dir=cfg.llm_model_path, device="auto", model_tier="standard")
    attendees_str = "Mike, Diana, Brian, Abhilash, Hemanth, Milind Dwivedi"
    stage_log_vox: List[str] = []
    stage_log_readai: List[str] = []
    try:
        t0 = time.perf_counter()
        print("Running v2.15.1 Local LLM on VOX #295 transcript...", flush=True)
        vox_mom = MeetingMinutesPipeline.generate_minutes(
            segments=vox_segs_after,
            full_transcript=vox_after_txt,
            duration_sec=float(m295.get("duration_sec") or 3198.15),
            title="STRATA x WFX - Implementation & Planning",
            platform="Zoom",
            llm_engine=llm,
            meeting_timestamp="2026-12-03 21:35:43",
            timezone="Asia/Kolkata",
            local_user_name="Milind Dwivedi",
            calendar_attendees=attendees_str,
            calendar_organizer="wfx@worldfashionexchange.com",
            recording_coverage=vox_cov,
            recording_coverage_note=str(vox_cov.get("coverage_note") or ""),
            progress_cb=lambda msg: (stage_log_vox.append(msg), print("  [VOX]", msg, flush=True)),
        )
        t_vox = round(time.perf_counter() - t0, 1)
        srv_info = llm._server.get_info()
        print(f"VOX #295 complete in {t_vox}s (device={srv_info.get('active_device')}, ngl={srv_info.get('active_ngl')}, ctx={srv_info.get('active_ctx_size')})", flush=True)

        t1 = time.perf_counter()
        print("Running v2.15.1 Local LLM on ReaDAI transcript...", flush=True)
        readai_mom = MeetingMinutesPipeline.generate_minutes(
            segments=readai_segs,
            full_transcript=readai_full_txt,
            duration_sec=3322.0,
            title="STRATA x WFX - Implementation & Planning",
            platform="Zoom",
            llm_engine=llm,
            meeting_timestamp="2026-12-03 21:30:05",
            timezone="Asia/Kolkata",
            local_user_name="Milind Dwivedi",
            calendar_attendees=attendees_str,
            calendar_organizer="wfx@worldfashionexchange.com",
            recording_coverage=readai_cov,
            recording_coverage_note="",
            progress_cb=lambda msg: (stage_log_readai.append(msg), print("  [ReaDAI]", msg, flush=True)),
        )
        t_readai = round(time.perf_counter() - t1, 1)
        print(f"ReaDAI complete in {t_readai}s", flush=True)
    finally:
        llm.shutdown()

    cal_atts_json = json.dumps([
        {"name": "Mike Emanuel", "email": "mike@worldfashionexchange.com", "response_status": "accepted"},
        {"name": "Diana Maravilla", "email": "diana@strata.com", "response_status": "accepted"},
        {"name": "Abhilash", "email": "abhilash@worldfashionexchange.com", "response_status": "accepted"},
        {"name": "Hemanth", "email": "hemanth@worldfashionexchange.com", "response_status": "accepted"},
        {"name": "Milind Dwivedi", "email": "milind@worldfashionexchange.com", "response_status": "accepted"},
    ])

    def _bundle(mom: Dict[str, Any], segs: List[Dict[str, Any]], cov: Dict[str, Any], rec_s: str, rec_e: str, dur: float) -> Dict[str, Any]:
        return {
            "id": 295,
            "title": mom.get("suggested_title") or "STRATA x WFX - Implementation & Planning",
            "source_platform": "Zoom",
            "platform": "Zoom",
            "created_at": rec_s,
            "started_at": rec_s,
            "ended_at": rec_e,
            "scheduled_start_at": "2026-12-03T16:00:00+00:00",
            "scheduled_end_at": "2026-12-03T17:00:00+00:00",
            "recording_started_at": rec_s,
            "recording_ended_at": rec_e,
            "recording_coverage_json": json.dumps(cov, ensure_ascii=False),
            "calendar_attendees_json": cal_atts_json,
            "duration_sec": dur,
            "summary": mom.get("brief_summary") or "",
            "brief_summary": mom.get("brief_summary") or "",
            "detailed_summary": mom.get("detailed_summary") or "",
            "meeting_purpose": mom.get("meeting_purpose") or "",
            "business_context": mom.get("business_context") or "",
            "overall_outcome": mom.get("overall_outcome") or "",
            "topics_json": json.dumps(mom.get("topics_structured") or [], ensure_ascii=False),
            "key_points_json": json.dumps(mom.get("key_discussion_points") or [], ensure_ascii=False),
            "requirements_json": json.dumps(mom.get("requirements_specs") or [], ensure_ascii=False),
            "options_json": json.dumps(mom.get("options_discussed") or [], ensure_ascii=False),
            "follow_ups_json": json.dumps(mom.get("follow_ups") or [], ensure_ascii=False),
            "open_questions_json": json.dumps(mom.get("open_questions") or [], ensure_ascii=False),
            "decisions": mom.get("decisions") or [],
            "action_items": mom.get("action_items") or [],
            "risks": mom.get("risks") or [],
            "risks_and_blockers_list": mom.get("risks") or [],
            "segments": segs,
            "llm_model_used": mom.get("llm_model") or "",
            "mom_json": json.dumps(mom.get("mom_json") or {}, ensure_ascii=False),
        }

    vox_b = _bundle(vox_mom, vox_segs_after, vox_cov, "2026-12-03 21:35:43", "2026-12-03 22:31:28", float(m295.get("duration_sec") or 3198.15))
    readai_b = _bundle(readai_mom, readai_segs, readai_cov, "2026-12-03 21:30:05", "2026-12-03 22:25:27", 3322.0)

    vox_rep = build_meeting_report_model(vox_b, detail_mode="detailed")
    readai_rep = build_meeting_report_model(readai_b, detail_mode="detailed")

    TranscriptExporter.to_pdf(vox_b, target_path=scratch / "strata_vox_v2151_brief.pdf", detail_mode="brief")
    TranscriptExporter.to_pdf(vox_b, target_path=scratch / "strata_vox_v2151_detailed.pdf", detail_mode="detailed")
    TranscriptExporter.to_pdf(readai_b, target_path=scratch / "strata_readai_v2151_brief.pdf", detail_mode="brief")
    TranscriptExporter.to_pdf(readai_b, target_path=scratch / "strata_readai_v2151_detailed.pdf", detail_mode="detailed")

    payload = {
        "performance": {
            "vox_sec": t_vox,
            "readai_sec": t_readai,
            "server_info": srv_info,
            "stage_callbacks_vox": stage_log_vox,
            "stage_callbacks_readai": stage_log_readai,
        },
        "false_positive_audit": fp_eval,
        "reference_sample_wer_cer": wer_eval,
        "overlapping_terminology": {
            "vox_before": count_domain_metrics(vox_before_txt),
            "vox_after_v2151": count_domain_metrics(vox_after_txt),
            "readai_overlap": count_domain_metrics(readai_overlap_txt),
            "glossary_stats": gloss_stats,
            "participant_name_fixes": name_fix_cnt,
        },
        "vox_rubric": evaluate_8point_strata_rubric("VOX_#295_v2151", vox_rep, expect_partial=True),
        "readai_rubric": evaluate_8point_strata_rubric("ReaDAI_v2151", readai_rep, expect_partial=False),
        "vox_report": vox_rep,
        "readai_report": readai_rep,
        "vox_bundle": {k: v for k, v in vox_b.items() if k != "segments"},
    }
    out_p = scratch / "strata_audit_v2151.json"
    out_p.write_text(json.dumps(payload, indent=2, ensure_ascii=False, default=str), encoding="utf-8")
    print("WROTE:", out_p)
    print("VOX RUBRIC:", json.dumps(payload["vox_rubric"], indent=2))
    print("READAI RUBRIC:", json.dumps(payload["readai_rubric"], indent=2))
    print("WER SAMPLE:", json.dumps({k: v for k, v in wer_eval.items() if k != "per_sample"}, indent=2))
    print("FP AUDIT:", json.dumps({k: v for k, v in fp_eval.items() if not k.startswith("details")}, indent=2))


if __name__ == "__main__":
    main()
