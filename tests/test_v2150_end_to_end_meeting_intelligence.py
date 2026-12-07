"""
VOX v2.15.0 End-to-End Meeting Intelligence, Recording Coverage, Domain Glossary,
Single-Source-of-Truth Summary & Material Design 3 UI/Export Regression Suite.
"""

from __future__ import annotations

import json
import re
import sys
from pathlib import Path

import numpy as np
import pytest

ROOT_DIR = Path(__file__).resolve().parent.parent
SRC_DIR = ROOT_DIR / "src"
if str(SRC_DIR) not in sys.path:
    sys.path.insert(0, str(SRC_DIR))


# ---------------------------------------------------------------------------
# Part 1: Recording Start vs. Meeting Start & Honest Coverage
# ---------------------------------------------------------------------------

def test_01_recording_coverage_distinguishes_scheduled_vs_actual_start_and_midstream() -> None:
    from voxlocal.engine.completeness import compute_recording_coverage

    # Regression case modeled on STRATA x WFX Dec 3 (scheduled 9:30 PM IST, recorded 9:35:43 PM IST)
    late_segs = [
        {
            "start_time": 0.0,
            "end_time": 11.4,
            "speaker": "Speaker 1",
            "text": "I have to go. I'm so sorry about this. If you have any questions, please reach out to me.",
        },
        {"start_time": 12.0, "end_time": 24.0, "speaker": "Speaker 2", "text": "Thanks Mike, let's jump into the color card."},
    ]
    cov_late = compute_recording_coverage(
        scheduled_start_at="2026-12-03T16:00:00+00:00",
        scheduled_end_at="2026-12-03T17:00:00+00:00",
        recording_started_at="2026-12-03 21:35:43",
        recording_ended_at="2026-12-03 22:31:28",
        duration_sec=3198.15,
        utc_offset_min=330,
        segments=late_segs,
    )
    assert cov_late["is_partial_capture"] is True
    assert cov_late["late_start_sec"] >= 300
    assert cov_late["midstream_opening_detected"] is True
    assert "captured" in cov_late["coverage_note"].lower()

    # Normal on-time recording with full opening
    normal_segs = [
        {"start_time": 0.5, "end_time": 5.0, "speaker": "Speaker 1", "text": "Good morning everyone, thanks for joining today."},
        {"start_time": 6.0, "end_time": 18.0, "speaker": "Speaker 2", "text": "Let's walk through the agenda for Q1."},
    ]
    cov_full = compute_recording_coverage(
        scheduled_start_at="2026-12-03T16:00:00+00:00",
        scheduled_end_at="2026-12-03T17:00:00+00:00",
        recording_started_at="2026-12-03 21:30:05",
        recording_ended_at="2026-12-03 22:29:50",
        duration_sec=3585.0,
        utc_offset_min=330,
        segments=normal_segs,
    )
    assert cov_full["is_partial_capture"] is False
    assert cov_full["late_start_sec"] < 45


def test_02_database_v2150_columns_aliases_and_retroactive_calendar_link(tmp_path: Path) -> None:
    from voxlocal.calendar.meeting_linker import find_matching_calendar_event_for_meeting
    from voxlocal.storage.database import LocalDatabase

    db = LocalDatabase(tmp_path / "test_v2150.db")
    db.upsert_calendar_events([
        {
            "id": "zoom-strata-dec3",
            "account_id": "ics:default",
            "title": "STRATA x WFX - Implementation & Planning",
            "start_time": "2026-12-03T16:00:00+00:00",
            "end_time": "2026-12-03T17:00:00+00:00",
            "platform": "Zoom",
            "organizer": "wfx@worldfashionexchange.com",
            "attendees": "Mike, Diana, Brian",
            "attendees_json": json.dumps([
                {"name": "Smith, Diana", "email": "diana@strata.com", "response_status": "accepted", "type": "required"},
                {"name": "Boardroom A", "email": "room@strata.com", "response_status": "accepted", "type": "resource"},
            ]),
        }
    ])

    mid = db.create_meeting(
        title="Strata - WFX Meeting",
        source_platform="Zoom",
        scheduled_start_at="2026-12-03T16:00:00+00:00",
        recording_started_at="2026-12-03 21:35:43",
    )
    db.update_meeting(mid, canonical_intelligence_json=json.dumps({"schema_version": 1}))
    m = db.get_meeting(mid)
    assert m["scheduled_start_at"] == "2026-12-03T16:00:00+00:00"
    assert m["recording_started_at"] == "2026-12-03 21:35:43"
    assert json.loads(m["canonical_intelligence_json"])["schema_version"] == 1

    # Batch speaker alias persistence
    db.set_speaker_aliases(mid, {"Speaker 1": "Mike", "Speaker 2": "Diana"})
    aliases = db.get_speaker_aliases(mid)
    assert aliases["Speaker 1"] == "Mike"
    assert aliases["Speaker 2"] == "Diana"

    # Retroactive calendar matcher finds Strata Zoom event for a meeting lacking scheduled_start_at
    matched = find_matching_calendar_event_for_meeting(
        {"title": "Strata - WFX Meeting", "created_at": "2026-12-03 21:35:43", "source_platform": "Zoom", "utc_offset_min": 330},
        db,
    )
    assert matched is not None
    assert "STRATA" in matched["title"]


# ---------------------------------------------------------------------------
# Part 2: Structured Calendar Roster, LiveParticipantTracker & Phonetic Names
# ---------------------------------------------------------------------------

def test_03_structured_calendar_roster_and_phonetic_name_correction() -> None:
    from voxlocal.engine.speaker_intelligence import (
        apply_participant_name_spelling_correction,
        clean_participant_display_name,
        parse_calendar_participant_roster,
    )

    assert clean_participant_display_name("Diana Smith (diana@strata.com)") == "Diana Smith"

    structured = json.dumps([
        {"name": "Smith, Diana", "email": "diana@strata.com", "response_status": "accepted", "type": "required"},
        {"name": "Milind Dwivedi", "email": "milind@wfx.com", "response_status": "accepted", "type": "required"},
        {"name": "Declined User", "email": "no@strata.com", "response_status": "declined", "type": "required"},
        {"name": "Conf Room 3", "email": "room3@strata.com", "response_status": "accepted", "type": "resource"},
    ])
    roster, is_1on1 = parse_calendar_participant_roster(
        attendees=structured,
        local_user_name="Milind Dwivedi",
        local_user_email="milind@wfx.com",
    )
    # "Smith, Diana" kept intact (NOT split into "Smith" and "Diana"), self/declined/resource excluded
    assert len(roster) == 1
    assert "Diana" in roster[0]
    assert is_1on1 is True

    # Indian-English phonetic name spelling correction with zero everyday-word false positives
    pool = ["Milind Dwivedi", "Abhilash", "Hemanth Kumar", "Diana"]
    assert apply_participant_name_spelling_correction("Hey Millen, can you check with Avalosh?", pool) == "Hey Milind, can you check with Abhilash?"
    assert apply_participant_name_spelling_correction("Hey Month and Millen, let's check this.", pool) == "Hey Hemanth and Milind, let's check this."
    # Everyday English "next month" MUST stay untouched
    assert apply_participant_name_spelling_correction("We will launch this next month.", pool) == "We will launch this next month."


def test_04_live_participant_tracker_pause_and_presence_events() -> None:
    from voxlocal.audio.live_participant_tracker import LiveParticipantTracker

    elapsed = [10.0]
    paused = [False]
    polls = [
        [(50007, "Mike (Speaking)"), (50007, "Diana Smith")],
        [(50007, "Mike (Speaking)")],
    ]
    poll_idx = [0]

    def _fake_uia(_hwnd: int):
        idx = min(poll_idx[0], len(polls) - 1)
        poll_idx[0] += 1
        return polls[idx]

    tr = LiveParticipantTracker(
        hwnd_provider=lambda: 12345,
        elapsed_sec_provider=lambda: elapsed[0],
        is_paused_provider=lambda: paused[0],
        platform_hint="Zoom",
        local_user_name="Milind Dwivedi",
        uia_reader=_fake_uia,
    )
    # First poll at t=10s (unpaused)
    found1, spk1 = tr.poll_once()
    assert "Mike" in found1 and "Diana Smith" in found1
    assert spk1 == "Mike"

    # Paused poll must be skipped completely!
    paused[0] = True
    elapsed[0] = 25.0
    found_paused, spk_paused = tr.poll_once()
    assert found_paused == [] and spk_paused is None

    # Resumed poll at t=45s
    paused[0] = False
    elapsed[0] = 45.0
    tr.poll_once()
    events = tr.get_participant_events()
    by_name = {e["name"]: e for e in events}
    assert "Mike" in by_name and by_name["Mike"]["first_seen_sec"] == 10.0 and by_name["Mike"]["last_seen_sec"] == 45.0
    assert "Diana Smith" in by_name and by_name["Diana Smith"]["first_seen_sec"] == 10.0 and by_name["Diana Smith"]["last_seen_sec"] == 10.0


# ---------------------------------------------------------------------------
# Part 3: Context-Gated Domain Glossary, Diarization Chunking & Bleed Guard
# ---------------------------------------------------------------------------

def test_05_domain_glossary_precision_and_zero_false_positives() -> None:
    from voxlocal.engine.domain_glossary import (
        apply_contextual_domain_glossary,
        apply_glossary_and_reconstruct_segments,
    )

    # 1. Negative controls (BOTH non-domain and in-domain must produce ZERO false positives!)
    strong_prof = {"domain_score": 1.0, "eyewear_context": True, "apparel_sizing_context": True, "wfx_context": True}
    negatives = [
        "That sample might skew the data significantly.",
        "Please don't waste time or money on fabric waste.",
        "We can run both tracks in parallel.",
        "Embed the dashboard in an HTML iframe on the webpage.",
        "What color car is parked in the garage?",
        "Our IVR phone menu routes support calls.",
        "Press enter and delete that line in all caps.",
        "Bon voyage to the whole team!",
    ]
    for s in negatives:
        c1, _ = apply_contextual_domain_glossary(s)
        c2, _ = apply_contextual_domain_glossary(s, domain_profile=strong_prof)
        assert c1 == s, f"False positive (non-domain): {s!r} -> {c1!r}"
        assert c2 == s, f"False positive (in-domain): {s!r} -> {c2!r}"

    # 2. Positive domain hits + immutable raw_text + processing_history audit
    segs = [
        {
            "start_time": 10.0,
            "end_time": 16.0,
            "speaker": "Speaker 1",
            "source_track": "system",
            "raw_text": "We use wfx for eyewear and apparel color cards",
            "text": "We use wfx for eyewear and apparel color cards",
        },
        {
            "start_time": 16.4,
            "end_time": 21.0,
            "speaker": "Speaker 1",
            "source_track": "system",
            "raw_text": "so the skies code and skew logic match the tech back and Panto hex chip",
            "text": "so the skies code and skew logic match the tech back and Panto hex chip",
        },
        {
            "start_time": 25.0,
            "end_time": 32.0,
            "speaker": "Speaker 2",
            "source_track": "system",
            "raw_text": "Eye frame color and IVR lens colors plus parallel accessories and 30 waste numeric size.",
            "text": "Eye frame color and IVR lens colors plus parallel accessories and 30 waste numeric size.",
        },
    ]
    out, stats = apply_glossary_and_reconstruct_segments(segs, meeting_title="Strata - WFX Meeting")
    # Adjacent incomplete same-speaker segment (0.4s gap) stitched cleanly!
    assert len(out) == 2
    assert stats["stitched_count"] == 1
    assert "WFX" in out[0]["text"]
    assert "size code" in out[0]["text"]
    assert "SKU logic" in out[0]["text"]
    assert "tech pack" in out[0]["text"]
    assert "Pantone" in out[0]["text"]
    assert "HEX" in out[0]["text"]
    assert out[0]["text"].endswith(".")
    # Immutable raw_text preserved verbatim!
    assert "skies code" in out[0]["raw_text"]
    assert "skew logic" in out[0]["raw_text"]
    assert len(json.loads(out[0]["processing_history_json"])) >= 4

    assert "Eyewear frame color" in out[1]["text"]
    assert "eyewear lens colors" in out[1]["text"]
    assert "apparel accessories" in out[1]["text"]
    assert "30 waist" in out[1]["text"]


def test_06_turn_guided_chunking_cosine_diarization_bleed_and_hallucination_guards(tmp_path: Path) -> None:
    from voxlocal.core.vocabulary_manager import VocabularyManager
    from voxlocal.engine.meeting_asr_pipeline import (
        SR,
        align_vad_chunks_with_diarization,
        consolidate_diarization_turns,
        suppress_mic_echo_bleed,
    )
    from voxlocal.engine.transcriber import is_hallucination
    from voxlocal.storage.database import LocalDatabase

    # 1. Turn-guided chunking splits fused two-speaker chunk at speaker boundary
    audio = np.full(int(12.0 * SR), 0.05, dtype=np.float32)
    vad = [{"start_sample": 0, "end_sample": int(11.0 * SR), "start_sec": 0.0, "end_sec": 11.0, "rms": 0.05}]
    diar = [
        {"start_sec": 0.0, "end_sec": 6.0, "speaker": "Speaker 1"},
        {"start_sec": 6.2, "end_sec": 11.0, "speaker": "Speaker 2"},
    ]
    split = align_vad_chunks_with_diarization(audio, vad, diar)
    assert len(split) == 2
    assert split[0]["end_sec"] <= 6.25
    assert split[1]["start_sec"] >= 5.95

    # 2. Cosine-guarded consolidation preserves genuinely distinct brief speaker (2.5s)
    turns = [
        {"start_sec": 0.0, "end_sec": 2.5, "speaker": "Speaker 1"},  # brief distinct handover voice
        {"start_sec": 3.0, "end_sec": 25.0, "speaker": "Speaker 2"},
    ]
    embs_distinct = {
        "Speaker 1": np.array([1.0, 0.0, 0.0], dtype=np.float32),
        "Speaker 2": np.array([0.0, 1.0, 0.0], dtype=np.float32),
    }
    cons_keep, st_keep = consolidate_diarization_turns(turns, min_cluster_sec=5.0, cluster_embeddings=embs_distinct)
    assert st_keep["num_clusters_final"] == 2
    assert st_keep["preserved_brief_speakers"] == 1

    embs_same = {
        "Speaker 1": np.array([1.0, 0.05, 0.0], dtype=np.float32),
        "Speaker 2": np.array([0.99, 0.06, 0.0], dtype=np.float32),
    }
    cons_merge, st_merge = consolidate_diarization_turns(turns, min_cluster_sec=5.0, cluster_embeddings=embs_same)
    assert st_merge["num_clusters_final"] == 1

    # 3. Short faint mic bleed drowned by loud remote speech is suppressed, genuine mic speech is kept
    t_arr = np.linspace(0, 3.0, int(3.0 * SR), dtype=np.float32)
    sys_a = 0.12 * np.sin(2 * np.pi * 220 * t_arr)
    mic_bleed = 0.008 * np.sin(2 * np.pi * 220 * t_arr + 1.2)  # phase-shifted faint bleed (sys_rms > 3.5x mic_rms)
    mic_chunks = [{"start_sample": int(0.5 * SR), "end_sample": int(1.8 * SR), "start_sec": 0.5, "end_sec": 1.8, "rms": 0.0056}]
    kept_b, b_stats = suppress_mic_echo_bleed(mic_bleed, sys_a, mic_chunks)
    assert len(kept_b) == 0 and b_stats["mic_chunks_suppressed_bleed"] == 1

    mic_real = 0.09 * np.sin(2 * np.pi * 340 * t_arr)
    kept_r, _ = suppress_mic_echo_bleed(mic_real, np.zeros_like(sys_a), [{"start_sample": int(0.5 * SR), "end_sample": int(1.8 * SR), "start_sec": 0.5, "end_sec": 1.8, "rms": 0.06}])
    assert len(kept_r) == 1

    # 4. Natural 2-word stutter preserved; 3x hallucination loop rejected
    assert is_hallucination("I mean I mean let's check the WFX sheet", duration_sec=3.0) is False
    assert is_hallucination("thank you so much thank you so much thank you so much", duration_sec=3.0) is True

    # 5. VocabularyManager.harvest_from_context does NOT pollute SQLite custom_vocabulary
    db = LocalDatabase(tmp_path / "vocab.db")
    vm = VocabularyManager(db=db)
    before_count = len(db.list_vocabulary(active_only=False))
    harvested = vm.harvest_from_context(window_title="Random Browser Tab - Chrome", attendees=["Diana Smith"])
    assert "Diana Smith" in harvested
    assert len(db.list_vocabulary(active_only=False)) == before_count


# ---------------------------------------------------------------------------
# Parts 4 & 5: Single-Source-of-Truth Intelligence, Decision & Risk Accuracy
# ---------------------------------------------------------------------------

def test_07_single_source_of_truth_decisions_risks_owners_and_team_hints() -> None:
    from voxlocal.engine.intelligence_verifier import extract_team_hints, verify_and_normalize_intelligence
    from voxlocal.engine.report_model import DUE_UNSPECIFIED, OWNER_UNASSIGNED, build_meeting_report_model

    # Hyphenated title splits organizations cleanly ("Strata - WFX Meeting" -> ["Strata", "WFX"])
    hints = extract_team_hints(title="Strata - WFX Meeting", segments=[{"text": "WFX color card setup"}])
    assert "Strata" in hints["known_orgs"]
    assert "WFX" in hints["known_orgs"]

    segs = [
        {"start_time": 120.0, "end_time": 135.0, "speaker": "Mike", "text": "We agreed to combine frame and lens colors into one eyewear color code because WFX prevents duplicate color codes on a style."},
        {"start_time": 340.0, "end_time": 360.0, "speaker": "Mike", "text": "A possible alternative is we could split headwear into its own color card, let me check if WFX allows that."},
        {"start_time": 620.0, "end_time": 635.0, "speaker": "Diana", "text": "I'll talk with the team and come back to you on whether seasonality should use Year plus Season."},
    ]
    raw_intel = {
        "brief_summary": "The primary objective of the session was to align on eyewear color coding.",
        "detailed_summary": "The speaker identified that WFX prevents duplicate color codes on a single style. Frame and lens colors will be combined.",
        "decisions": [
            {
                "decision": "Confirm combining frame and lens colors into a single eyewear color code",
                "status": "confirmed",
                "speaker_modality": "explicitly_agreed",
                "rationale": "WFX prevents duplicate color codes on the same style.",
                "timestamp_str": "02:00",
                "evidence_quote": "combine frame and lens colors into one eyewear color code",
            },
            {
                "decision": "Confirm whether headwear can be split into a separate color card",
                "status": "confirmed",
                "speaker_modality": "explicitly_agreed",
                "rationale": "Possible alternative; Mike will check with WFX.",
                "timestamp_str": "05:40",
                "evidence_quote": "possible alternative is we could split headwear",
            },
        ],
        "action_items": [
            {"description": "Check if WFX allows splitting headwear color cards", "owner": "Mike", "due_date_text": None, "timestamp_str": "05:40", "evidence_quote": "let me check if WFX allows that"},
            {"description": "Review seasonality values internally", "owner": "Speaker 3", "due_date_text": "TBD", "timestamp_str": "10:20", "evidence_quote": "talk with the team"},
            {"description": "Confirm final export template naming", "owner": None, "due_date_text": "—", "timestamp_str": "10:20", "evidence_quote": "needs to be resolved"},
        ],
        "risks": [
            {"description": "WFX prevents repeating the same color code within a single product style.", "type": "blocker", "certainty": "", "impact": "high", "mitigation": "Combine frame and lens colors.", "timestamp_str": "02:00", "evidence_quote": "prevents duplicate color codes"},
            {"description": "Unclear how seasonality and lifecycle stages will map across divisions.", "type": "blocker", "certainty": "confirmed_blocker", "impact": "medium", "mitigation": "", "timestamp_str": "10:20", "evidence_quote": "seasonality"},
        ],
        "open_questions": [],
        "follow_ups": [
            {"item": "Check if WFX allows splitting headwear color cards", "owner": "Speaker 1", "timestamp_str": "05:40"},
            {"item": "Combine frame and lens colors.", "owner": "Speaker 2", "timestamp_str": "02:00"},
            {"item": "Schedule next training walkthrough for Merchandising", "owner": "Speaker 4", "timestamp_str": "10:20"},
        ],
    }

    verified, _rep = verify_and_normalize_intelligence(raw_intel, segs, title="Strata - WFX Meeting")
    # 1. Robotic "Confirm " stripped; "Confirm whether..." downgraded from confirmed!
    assert not verified["decisions"][0]["decision"].lower().startswith("confirm ")
    assert verified["decisions"][0]["status"] == "confirmed"
    assert verified["decisions"][1]["status"] != "confirmed"
    # 2. Unclear risk routed to open_questions, NOT confirmed_blocker; WFX constraint labeled system_constraint!
    assert any("Unclear how seasonality" in q["question"] for q in verified["open_questions"])
    assert all(r["certainty"] != "confirmed_blocker" for r in verified["risks"])
    assert any(r["certainty"] == "system_constraint" for r in verified["risks"])
    # 3. Follow-ups deduplicated against action_items & risk mitigation, Speaker N stripped!
    assert len(verified["follow_ups"]) == 1
    assert verified["follow_ups"][0]["owner"] is None

    # Build single canonical report model & verify Brief <-> Detailed consistency
    report = build_meeting_report_model({
        "title": "Strata - WFX Meeting",
        "source_platform": "Zoom",
        "duration_sec": 3198.0,
        "scheduled_start_at": "2026-12-03T16:00:00+00:00",
        "recording_started_at": "2026-12-03 21:35:43",
        "brief_summary": verified["brief_summary"],
        "detailed_summary": verified["detailed_summary"],
        "decisions": verified["decisions"],
        "action_items": verified["action_items"],
        "risks": verified["risks"],
        "open_questions": verified["open_questions"],
        "follow_ups": verified["follow_ups"],
        "segments": segs,
    })
    assert report["consistency_check"]["brief_detailed_consistent"] is True
    assert len(report["detailed"]["confirmed_decisions"]) == 1
    assert len(report["detailed"]["proposed_validations"]) == 1
    assert report["brief"]["confirmed_decisions"][0]["id"] == report["detailed"]["confirmed_decisions"][0]["id"]
    # Robotic prose cleaned
    assert "The primary objective of the session was" not in report["brief"]["purpose_and_outcome"]
    assert "The speaker identified" not in report["detailed"]["executive_summary"]
    # Clean Owner Not Assigned & Not Specified
    unassigned_acts = [a for a in report["detailed"]["action_items"] if not a["owner_assigned"]]
    assert unassigned_acts and unassigned_acts[0]["owner_display"] == OWNER_UNASSIGNED
    assert all(a["due_display"] == DUE_UNSPECIFIED for a in report["detailed"]["action_items"])


# ---------------------------------------------------------------------------
# Parts 6 & 7: Material Design 3 UI, Dark Mode Parity & Unified Exports
# ---------------------------------------------------------------------------

def test_08_material3_summary_ui_dark_mode_and_unified_exports(qtbot, tmp_path: Path) -> None:
    from voxlocal.storage.exporter import TranscriptExporter
    from voxlocal.ui.meeting_studio import VoxSummaryDeliverablesTab

    meeting = {
        "id": 99,
        "title": "STRATA x WFX - Implementation & Planning",
        "source_platform": "Zoom",
        "created_at": "2026-12-03 21:35:43",
        "started_at": "2026-12-03 21:35:43",
        "ended_at": "2026-12-03 22:31:28",
        "scheduled_start_at": "2026-12-03T16:00:00+00:00",
        "scheduled_end_at": "2026-12-03T17:00:00+00:00",
        "recording_started_at": "2026-12-03 21:35:43",
        "recording_coverage_json": json.dumps({
            "is_partial_capture": True,
            "late_start_sec": 343,
            "coverage_note": "Recording started ~6 minutes after scheduled start and covers the captured 53m 18s portion.",
        }),
        "duration_sec": 3198.0,
        "brief_summary": "Aligned on **combined eyewear frame+lens color codes** to work within WFX constraints.",
        "detailed_summary": "Because WFX does not allow repeating a color code on a style, the team aligned on combining frame and lens colors for eyewear.",
        "topics_json": json.dumps([
            {"title": "Eyewear Color Coding", "summary": "Handling frame + lens combinations in WFX.", "details": ["Combine frame and lens into one color code."], "timestamp_str": "03:00"}
        ]),
        "requirements_json": json.dumps([
            {"area": "Eyewear Color Card", "field_label": "Color Code", "current_behavior": "Single code", "requested_change": "Combine frame + lens color", "status": "confirmed", "timestamp_str": "03:00"}
        ]),
        "options_json": json.dumps([
            {"option": "Separate Headwear Card", "description": "Split headwear from apparel blanks.", "considerations": "Requires verifying WFX category rules.", "status": "exploring", "timestamp_str": "08:30"}
        ]),
        "decisions": [
            {"id": 1, "decision": "Combine frame and lens colors into one eyewear color code", "status": "confirmed", "decision_state": "confirmed", "rationale": "WFX prevents duplicate color codes.", "timestamp_sec": 180.0},
            {"id": 2, "decision": "Split headwear into a separate color card", "status": "proposed", "decision_state": "pending_confirmation", "rationale": "Mike will check WFX capability.", "timestamp_sec": 510.0},
        ],
        "action_items": [
            {"id": 1, "description": "Check WFX headwear color card options", "owner": "Mike", "due_date": None, "status": "pending"},
            {"id": 2, "description": "Finalize seasonality list", "owner": None, "due_date": None, "status": "pending"},
        ],
        "risks": [
            {"description": "WFX prevents duplicate color codes on one style.", "certainty": "system_constraint", "impact": "high", "mitigation": "Use combined frame+lens code."},
            {"description": "Unclear how lifecycle stages apply to eyewear.", "type": "blocker", "certainty": "confirmed_blocker", "impact": "medium"},
        ],
        "open_questions": [],
        "follow_ups": [],
        "segments": [
            {"start_time": 0.0, "end_time": 5.0, "speaker": "Mike", "text": "Let's walk through eyewear colors."},
            {"start_time": 6.0, "end_time": 12.0, "speaker": "Diana", "text": "Sounds good."},
        ],
    }

    tab = VoxSummaryDeliverablesTab(theme="dark")
    qtbot.addWidget(tab)
    tab.resize(980, 900)
    tab.load_meeting_data(meeting)

    # Coverage banner & eyebrow visible, single clean Copy menu (redundant copy buttons hidden)
    assert tab.coverage_banner.isVisibleTo(tab)
    assert "Recording Coverage Notice" in tab.lbl_coverage_notice.text()
    assert tab.lbl_doc_eyebrow.text() == "BRIEF SUMMARY"
    assert tab.btn_copy_overall.isHidden()
    assert tab.btn_doc_copy_all.isHidden()

    # Dark Mode parity includes requirements_browser and options_browser
    tab.detail_mode_control.set_current("detailed", emit=True)
    assert tab.lbl_doc_eyebrow.text() == "DETAILED SUMMARY"
    assert "background: transparent" in tab.requirements_browser.styleSheet()
    assert "background: transparent" in tab.options_browser.styleSheet()
    assert "<table" in tab.requirements_browser.toHtml().lower()
    assert "<table" in tab.options_browser.toHtml().lower()
    assert "**" not in tab.summary_browser.toPlainText()
    # Unclear risk routed into Open Questions, NOT Confirmed Blocker!
    assert "Confirmed Blocker" not in tab.risks_browser.toPlainText()
    assert "Unclear how lifecycle stages" in tab.questions_browser.toPlainText()

    # Exports (PDF Brief, PDF Detailed, HTML, MD, TXT) share canonical truth & M3 rendering
    for mode in ("brief", "detailed"):
        pdf_p = tmp_path / f"strata_{mode}.pdf"
        TranscriptExporter.export_to_file(meeting, pdf_p, "pdf", detail_mode=mode)
        assert pdf_p.exists() and pdf_p.read_bytes().startswith(b"%PDF-")

    html_out = TranscriptExporter.to_html(meeting, detail_mode="detailed")
    assert "Recording Coverage Notice" in html_out
    assert "Owner Not Assigned" in html_out
    assert "Not Specified" in html_out
    assert "prefers-color-scheme: dark" in html_out
    assert "Owner needed" not in html_out

    md_out = TranscriptExporter.to_markdown(meeting, detail_mode="detailed")
    assert "Recording Coverage Notice" in md_out
    assert "Owner Not Assigned" in md_out
    assert "Microphone:" not in md_out  # No raw hardware clutter in executive markdown

    txt_out = TranscriptExporter.to_txt(meeting, detail_mode="brief")
    assert "Recording Coverage Notice" in txt_out
    assert "Owner Not Assigned" in txt_out


def test_09_complementary_options_explicit_rejection_guard_and_genuine_agreements() -> None:
    from voxlocal.engine.intelligence_verifier import verify_and_normalize_intelligence
    from voxlocal.engine.report_model import build_meeting_report_model

    segs = [
        {"start_time": 441.0, "end_time": 465.0, "speaker": "Speaker 1", "text": "We know we can have a custom field on the color area where we could add the lens color and other custom fields on colors."},
        {"start_time": 497.0, "end_time": 506.0, "speaker": "Speaker 6", "text": "Yeah, so we do want the dash in between just so it's easier to read. Okay, perfect. Yeah."},
        {"start_time": 1648.0, "end_time": 1662.0, "speaker": "Speaker 1", "text": "I could also end up doing a lab dip approval or color approval at the product level as well when I move forward with it."},
        {"start_time": 2018.0, "end_time": 2024.0, "speaker": "Speaker 6", "text": "I think just children is fine."},
        {"start_time": 2025.0, "end_time": 2028.0, "speaker": "Speaker 1", "text": "Okay great."},
        {"start_time": 2251.0, "end_time": 2265.0, "speaker": "Speaker 1", "text": "I will check and see how other headwear companies do it. Let's leave that flag for right now."},
        {"start_time": 2838.0, "end_time": 2852.0, "speaker": "Speaker 1", "text": "We really advise against putting the season code in any of your style numbers."},
    ]
    raw_llm = {
        "options_discussed": [
            {
                "option": "Custom Color Fields",
                "description": "Use custom fields on the color area for Pantone or lens metadata",
                "considerations": "Available in WFX for additional searching and attributes",
                "status": "rejected",  # WRONG LLM stamp — MUST become complementary!
                "timestamp_str": "07:21",
                "evidence_quote": "We know we can have a custom field on the color area",
            },
            {
                "option": "Product-Level Lab-Dip Approval",
                "description": "Log lab-dip approval at product level alongside fabric-level approval",
                "considerations": "Complementary workflow step when moving to finished goods",
                "status": "rejected",  # WRONG LLM stamp — MUST become complementary!
                "timestamp_str": "27:28",
                "evidence_quote": "I could also end up doing a lab dip approval or color approval at the product level as well",
            },
            {
                "option": "Embed Season Code in Style Number",
                "description": "Include season code inside style number",
                "considerations": "Advised against by WFX",
                "status": "rejected",  # TRUE explicit rejection — MUST stay rejected!
                "timestamp_str": "47:18",
                "evidence_quote": "We really advise against putting the season code in any of your style numbers.",
            },
        ],
        "decisions": [
            {
                "decision": "Use a dash separator between combined eyewear frame and lens colors",
                "status": "confirmed",
                "speaker_modality": "explicitly_agreed",
                "rationale": "Recommended for readability",  # Neutral rationale word must NOT erase confirmed!
                "timestamp_str": "08:17",
                "evidence_quote": "Yeah, so we do want the dash in between just so it's easier to read. Okay, perfect.",
            },
            {
                "decision": "Label the children's wear size card simply as Children",
                "status": "confirmed",
                "speaker_modality": "explicitly_agreed",
                "rationale": "Shortens size card naming",
                "timestamp_str": "33:38",
                "evidence_quote": "I think just children is fine.",
            },
            {
                "decision": "Use a dash separator for fitted headwear sizes",
                "status": "confirmed",  # Over-stamped — MUST downgrade to pending_confirmation!
                "speaker_modality": "explicitly_agreed",
                "rationale": "Pending review of other headwear customers",
                "timestamp_str": "37:31",
                "evidence_quote": "I will check and see how other headwear companies do it. Let's leave that flag for right now.",
            },
        ],
        "action_items": [],
        "risks": [],
        "open_questions": [],
        "follow_ups": [],
    }
    verified, _ = verify_and_normalize_intelligence(raw_llm, segs, title="Strata - WFX Meeting")
    opts_by_name = {o["option"]: o["status"] for o in verified["options_discussed"]}
    assert opts_by_name["Custom Color Fields"] == "complementary"
    assert opts_by_name["Product-Level Lab-Dip Approval"] == "complementary"
    assert opts_by_name["Embed Season Code in Style Number"] == "rejected"

    rep = build_meeting_report_model({"title": "Strata - WFX Meeting", **verified, "segments": segs}, detail_mode="detailed")
    conf_texts = [d["decision"] for d in rep["detailed"]["confirmed_decisions"]]
    prop_texts = [d["decision"] for d in rep["detailed"]["proposed_validations"]]
    assert any("dash separator between combined eyewear" in x.lower() for x in conf_texts)
    assert any("children" in x.lower() for x in conf_texts)
    assert any("fitted headwear" in x.lower() for x in prop_texts)
    assert not any("fitted headwear" in x.lower() for x in conf_texts)


def test_10_speaker_attribution_provenance_taxonomy_and_vulkan_wddm_offload(tmp_path: Path) -> None:
    from unittest.mock import MagicMock, patch
    from voxlocal.engine.llama_server_engine import LlamaServerManager
    from voxlocal.engine.report_model import build_meeting_report_model

    meeting = {
        "id": 99,
        "title": "STRATA x WFX",
        "calendar_attendees_json": json.dumps([
            {"name": "Mike Emanuel", "email": "mike@wfx.com", "response_status": "accepted"},
            {"name": "Diana Maravilla", "email": "diana@strata.com", "response_status": "accepted"},
            {"name": "Boardroom 2", "email": "room@strata.com", "type": "resource"},
            {"name": "Absent User", "email": "no@strata.com", "response_status": "declined"},
        ]),
        "segments": [
            {"start_time": 0.0, "end_time": 10.0, "speaker": "You (Mic)", "raw_speaker": "You (Mic)", "source_track": "mic", "text": "Hello everyone."},
            {"start_time": 12.0, "end_time": 25.0, "speaker": "Diana Maravilla", "raw_speaker": "Speaker 2", "speaker_resolution_source": "transcript_intro", "speaker_confidence": 0.74, "text": "Hi, this is Diana."},
            {"start_time": 26.0, "end_time": 45.0, "speaker": "Speaker 1", "raw_speaker": "Speaker 1", "speaker_resolution_source": "unassigned", "speaker_confidence": 0.0, "text": "Let's review the color cards."},
        ],
    }
    rep = build_meeting_report_model(meeting, detail_mode="detailed")
    attr = rep["meta"]["speaker_attribution"]
    # Scheduled attendees exclude resource & declined and stay separate from observed speakers
    assert [a["name"] for a in attr["scheduled_attendees"]] == ["Mike Emanuel", "Diana Maravilla"]
    assert [p["name"] for p in attr["verified_speakers"]] == ["You (Mic)"]
    assert [p["name"] for p in attr["inferred_speakers"]] == ["Diana Maravilla"]
    assert attr["inferred_speakers"][0]["raw_speaker"] == "Speaker 2"
    assert [p["name"] for p in attr["unknown_speakers"]] == ["Speaker 1"]

    # Vulkan WDDM conservative partial offload (1350 MB nvidia-smi + 3555 MiB Vulkan budget -> Vulkan ngl 10..16!)
    fake_gguf = tmp_path / "Qwen3.5-4B-Q4_K_M.gguf"
    fake_gguf.write_bytes(b"GGUF" + b"\x00" * 512)
    fake_vk = tmp_path / "llama-server.exe"
    fake_vk.write_bytes(b"MZ")
    mgr = LlamaServerManager(model_path=fake_gguf, device="auto")
    launched = []

    def _fake_launch(bp, var):
        launched.append((var, mgr._pending_ngl, mgr._pending_ctx))
        mgr._active_device = "vulkan_gpu" if var == "vulkan" else "cpu"
        fp = MagicMock()
        fp.poll.return_value = None
        mgr._proc = fp
        return True, "ok"

    try:
        with patch.object(mgr, "_get_free_vram_mb", return_value=1350), \
             patch.object(mgr, "_probe_vulkan_device_free_mb", return_value=("NVIDIA GeForce GTX 1650", 4149, 3555)), \
             patch.object(mgr, "_get_memory_mb", return_value=(32694, 12000)), \
             patch("voxlocal.engine.llama_server_engine.resolve_llama_server_bin", return_value=(fake_vk, "vulkan")), \
             patch.object(mgr, "_launch_variant", side_effect=_fake_launch):
            assert mgr.ensure_started() is True
            assert launched and launched[0][0] == "vulkan"
            assert 10 <= launched[0][1] <= 16
    finally:
        mgr._proc = None
