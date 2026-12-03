"""
VOX v2.6.0 Verification Suite:
- Phase 1: Lossless Map-Reduce windowing, Chain-of-Fields modality/hedging guards,
  Timeline-vs-Deliverable deadline guard, Risk certainty classification,
  Field-label vs displayed-value requirements_specs & options_discussed,
  Calendar/transcript grounded team-level ownership, Follow-up deduplication.
- Phase 2: ReportLab PDF engine (brief, detailed, internal_notes), Confirmed vs
  Proposals UI grouping, adaptive Requirements/Options cards, Export menu.
- Phase 3: 16 GB Enterprise 9B (Qwen3.5-9B-Q4_K_M) hardware-adaptive tiering,
  safe RAM fallback to Standard 4B, manifest integrity & Settings UI wiring.
"""

from __future__ import annotations

import json
import sqlite3
import tempfile
from pathlib import Path
from types import SimpleNamespace

import pytest

from voxlocal.core.config import AppConfig
from voxlocal.engine.intelligence_verifier import (
    CALL1A_SUMMARY_SCHEMA,
    CALL1B_RISKS_QUESTIONS_SCHEMA,
    CALL2_DECISIONS_ACTIONS_SCHEMA,
    MAP_CHUNK_SCHEMA,
    extract_team_hints,
    verify_and_normalize_intelligence,
)
from voxlocal.engine.llama_server_engine import LlamaServerManager
from voxlocal.engine.llm_engine import (
    LocalLLMEngine,
    _build_transcript_windows,
    _format_map_digest,
)
from voxlocal.engine.meeting_model_manager import MEETING_ARTIFACTS, MeetingModelManager
from voxlocal.engine.model_manifest import (
    get_model_entries,
    get_required_model_ids,
    load_model_manifest,
)
from voxlocal.storage.database import LocalDatabase
from voxlocal.storage.exporter import TranscriptExporter


# ---------------------------------------------------------------------------
# Phase 1: Lossless Map-Reduce, Chain-of-Fields & Verification Layer
# ---------------------------------------------------------------------------

def test_01_lossless_sliding_window_preserves_100pct_middle_turns() -> None:
    """Every single middle segment must appear in at least one Map window with boundary overlap."""
    segs = [
        {
            "start_time": float(i * 15),
            "end_time": float(i * 15 + 14),
            "speaker": f"Speaker {(i % 3) + 1}",
            "text": f"UniqueTurnMarker_{i:03d} " + ("discussion detail word " * 30),
        }
        for i in range(60)
    ]
    windows = _build_transcript_windows(segs, window_words=1000, overlap_segments=2)
    assert len(windows) >= 4
    joined = "\n".join(w["text"] for w in windows)
    for i in range(60):
        assert f"UniqueTurnMarker_{i:03d}" in joined, f"Middle segment {i} was dropped!"
    # Verify 2-segment overlap between adjacent windows
    assert "UniqueTurnMarker_" in windows[0]["text"]
    last_in_w0 = windows[0]["text"].splitlines()[-1].split()[1]
    assert last_in_w0 in windows[1]["text"]


def test_02_chain_of_fields_schema_order_and_hedging_downgrades() -> None:
    """Decisions emit evidence_quote & speaker_modality BEFORE status, and everyday hedging downgrades confirmed."""
    dec_keys = list(CALL2_DECISIONS_ACTIONS_SCHEMA["properties"]["decisions"]["items"]["properties"].keys())
    assert dec_keys.index("evidence_quote") < dec_keys.index("speaker_modality") < dec_keys.index("status")
    act_keys = list(CALL2_DECISIONS_ACTIONS_SCHEMA["properties"]["action_items"]["items"]["properties"].keys())
    assert act_keys.index("evidence_quote") < act_keys.index("commitment_kind") < act_keys.index("due_date_text")
    assert "requirements_specs" in CALL1B_RISKS_QUESTIONS_SCHEMA["properties"]
    assert "options_discussed" in CALL1B_RISKS_QUESTIONS_SCHEMA["properties"]
    assert "business_context" in CALL1A_SUMMARY_SCHEMA["properties"]
    assert "requirements_specs" in MAP_CHUNK_SCHEMA["properties"]

    segs = [
        {"start_time": 120.0, "speaker": "Speaker 2", "text": "Could we explore switching the cut ticket layout to portrait orientation to give more space?"},
        {"start_time": 240.0, "speaker": "Speaker 1", "text": "Keep the heading as Article, do not rename it, just display the Supplier Reference Number underneath."},
        {"start_time": 420.0, "speaker": "You (Mic)", "text": "We will check with our WFX technical team and share the timeline by tomorrow."},
        {"start_time": 540.0, "speaker": "Speaker 3", "text": "We need to investigate whether advanced export supports custom style attribute codes."},
        {"start_time": 660.0, "speaker": "Speaker 2", "text": "If we decide on Option 2, we will discuss internally with our merchandising team first."},
    ]
    raw = {
        "brief_summary": "Reviewed cut ticket enhancements and article coding options.",
        "detailed_summary": "Detailed review of cut ticket layout and article coding options.",
        "business_context": "External merchandisers and wholesale teams must interpret style codes outside WFX.",
        "decisions": [
            {
                "evidence_quote": "Could we explore switching the cut ticket layout to portrait orientation",
                "timestamp_str": "02:00",
                "speaker": "Speaker 2",
                "speaker_modality": "exploring",
                "rationale": "More vertical space for CAD sketch and trims",
                "decision": "Switch cut ticket layout from landscape to portrait orientation",
                "status": "confirmed",  # Must be downgraded!
                "category": "Product",
                "evolution_relationship": "new",
                "participants": ["Speaker 2"],
                "context": "Cut Ticket layout",
            },
            {
                "evidence_quote": "Keep the heading as Article, do not rename it, just display the Supplier Reference Number",
                "timestamp_str": "04:00",
                "speaker": "Speaker 1",
                "speaker_modality": "explicitly_agreed",
                "rationale": "Familiar label for factory teams",
                "decision": "Retain 'Article' as column heading while displaying Supplier Reference Number as value",
                "status": "confirmed",
                "category": "Technical",
                "evolution_relationship": "new",
                "participants": ["Speaker 1"],
                "context": "Cut Ticket fields",
            },
        ],
        "action_items": [
            {
                "evidence_quote": "We will check with our WFX technical team and share the timeline by tomorrow.",
                "timestamp_str": "07:00",
                "commitment_kind": "timeline_update",
                "condition": None,
                "description": "Share implementation timeline for cut ticket enhancements",
                "owner": "Speaker 4",  # Generic Speaker 4 must be replaced by grounded WFX Team!
                "owner_type": "person",
                "due_date_text": "tomorrow",
                "priority": "High",
                "confirmation_state": "confirmed_commitment",
                "related_topic": "Cut Ticket",
                "context": "",
            },
            {
                "evidence_quote": "We will check with our WFX technical team and share the timeline by tomorrow.",
                "timestamp_str": "07:00",
                "commitment_kind": "deliverable",
                "condition": None,
                "description": "Implement cut ticket report layout changes",
                "owner": "WFX Team",
                "owner_type": "team",
                "due_date_text": "tomorrow",  # Must NOT attach timeline-update date as build delivery deadline!
                "priority": "Medium",
                "confirmation_state": "confirmed_commitment",
                "related_topic": "Cut Ticket",
                "context": "",
            },
            {
                "evidence_quote": "If we decide on Option 2, we will discuss internally with our merchandising team first.",
                "timestamp_str": "11:00",
                "commitment_kind": "conditional",
                "condition": "If Option 2 is selected",
                "description": "Align on coding format internally with merchandising",
                "owner": None,
                "owner_type": "unassigned",
                "due_date_text": None,
                "priority": "Medium",
                "confirmation_state": "needs_confirmation",
                "related_topic": "Article Coding",
                "context": "",
            },
        ],
        "requirements_specs": [
            {
                "area": "Cut Ticket",
                "field_label": "Article (heading unchanged)",
                "current_behavior": "Displays internal material article code",
                "requested_change": "Display Supplier Reference Number while keeping heading as 'Article'",
                "status": "confirmed",
                "timestamp_str": "04:00",
                "evidence_quote": "Keep the heading as Article, do not rename it, just display the Supplier Reference Number",
            }
        ],
        "options_discussed": [
            {
                "option": "Portrait Orientation",
                "description": "Switch cut ticket from landscape to portrait layout",
                "considerations": "Provides more vertical room for larger CAD sketch and trim spacing",
                "status": "selected",  # Should be downgraded to exploring due to "explore" hedging!
                "timestamp_str": "02:00",
                "evidence_quote": "Could we explore switching the cut ticket layout to portrait orientation",
            }
        ],
        "risks": [
            {
                "evidence_quote": "We need to investigate whether advanced export supports custom style attribute codes.",
                "timestamp_str": "09:00",
                "certainty": "confirmed_blocker",  # Must downgrade to under_investigation & risk!
                "type": "blocker",
                "description": "Need to investigate whether advanced export supports custom style attribute codes",
                "impact": "medium",
                "mitigation": "Check advanced export configuration",
                "status": "open",
            }
        ],
        "follow_ups": [
            {
                "item": "Share implementation timeline for cut ticket enhancements",  # Duplicate of action item -> dedup!
                "category": "promised_followup",
                "owner": None,
                "timestamp_str": "07:00",
                "evidence_quote": "share the timeline by tomorrow",
            },
            {
                "item": "Review Joni pants multi-fabrication reporting examples on next call",
                "category": "future_discussion",
                "owner": None,
                "timestamp_str": "11:00",
                "evidence_quote": "discuss internally",
            },
        ],
        "open_questions": [
            {
                "question": "Will the customer choose structured manual article coding or system-generated codes with custom attributes?",
                "category": "pending_confirmation",
                "asked_by": "Speaker 2",
                "context": "Article coding decision",
                "timestamp_str": "11:00",
                "evidence_quote": "If we decide on Option 2",
            }
        ],
    }

    verified, rep = verify_and_normalize_intelligence(
        raw,
        segs,
        meeting_timestamp="2026-12-02 10:30:00",
        local_user_name="Milind",
        calendar_attendees="milind@wfx.com, buyer@strata.com",
        calendar_organizer="milind@wfx.com",
        title="STRATA x WFX - Implementation & Planning",
    )

    # 1. Portrait orientation downgraded from confirmed -> under_discussion / proposed
    assert verified["decisions"][0]["status"] in ("under_discussion", "proposed")
    assert verified["decisions"][1]["status"] == "confirmed"
    assert rep["decision_downgrades"] >= 1

    # 2. Timeline update keeps Dec 3; build deliverable drops false Dec 3 delivery deadline!
    act_timeline = verified["action_items"][0]
    act_build = verified["action_items"][1]
    act_cond = verified["action_items"][2]
    assert act_timeline["commitment_kind"] == "timeline_update"
    assert act_timeline["due_date"] == "2026-12-03"
    assert act_timeline["owner"] == "WFX Team"
    assert act_timeline["owner_type"] == "team"
    assert act_build["due_date"] is None
    assert "2026-12-03" in act_build["context"]
    assert rep["deadline_guards"] >= 1
    assert act_cond["commitment_kind"] == "conditional"
    assert act_cond["owner"] == "Merchandising Team"
    assert act_cond["owner_type"] == "team"

    # 3. Under-investigation item downgraded from confirmed_blocker/blocker -> under_investigation/risk
    assert verified["risks"][0]["certainty"] == "under_investigation"
    assert verified["risks"][0]["item_type"] == "risk"
    assert rep["risk_certainty_adjustments"] >= 1

    # 4. Requirements & options verified (and hedged option downgraded from selected -> exploring)
    assert len(verified["requirements_specs"]) == 1
    assert "Article" in verified["requirements_specs"][0]["field_label"]
    assert verified["options_discussed"][0]["status"] == "exploring"

    # 5. Duplicate follow-up stripped while unique follow-up remains
    assert rep["followups_deduped"] == 1
    assert len(verified["follow_ups"]) == 1
    assert "Joni pants" in verified["follow_ups"][0]["item"]


def test_03_extract_team_hints_from_calendar_and_title() -> None:
    hints = extract_team_hints(
        segments=[{"text": "Our WFX team will check with the merchandising team."}],
        calendar_attendees="milind@wfx.com, alice@strataapparel.com, bob@gmail.com",
        calendar_organizer="milind@wfx.com",
        title="STRATA x WFX Sync",
    )
    assert hints["local_org"] == "WFX"
    assert any("Strata" in o for o in hints["external_orgs"])
    assert "Gmail" not in hints["known_orgs"]
    assert "Merchandising Team" in hints["transcript_teams"]


def test_04_database_v260_additive_columns_and_roundtrip(tmp_path: Path) -> None:
    db = LocalDatabase(tmp_path / "test_v260.db")
    try:
        mid = db.create_meeting(title="STRATA x WFX Cut Ticket Review")
        db.update_meeting(
            mid,
            business_context="External teams must read article codes in Excel.",
            requirements_json=json.dumps([{"area": "Cut Ticket", "field_label": "Article", "requested_change": "Show Supplier Ref"}]),
            options_json=json.dumps([{"option": "Portrait", "status": "exploring"}]),
        )
        aid = db.add_action_item(
            meeting_id=mid,
            description="Share implementation timeline",
            owner="WFX Team",
            owner_type="team",
            commitment_kind="timeline_update",
            condition_text="",
            due_date="2026-12-03",
        )
        rid = db.add_risk_or_blocker(
            meeting_id=mid,
            item_type="risk",
            title="Advanced export support unknown",
            description="Investigate whether advanced export supports custom style attributes",
            certainty="under_investigation",
        )
        assert aid > 0 and rid > 0
        m = db.get_meeting(mid)
        assert m is not None
        assert m["business_context"] == "External teams must read article codes in Excel."
        assert "Supplier Ref" in m["requirements_json"]
        assert "Portrait" in m["options_json"]
        acts = db.list_action_items(meeting_id=mid)
        assert acts[0]["owner_type"] == "team"
        assert acts[0]["commitment_kind"] == "timeline_update"
        risks = db.list_risks_and_blockers(meeting_id=mid)
        assert risks[0]["certainty"] == "under_investigation"
    finally:
        db.close()


# ---------------------------------------------------------------------------
# Phase 2: Publication-Grade ReportLab PDF Engine & Studio UI
# ---------------------------------------------------------------------------

def _rich_v260_meeting() -> dict:
    return {
        "id": 290,
        "title": "STRATA x WFX — Cut Ticket & Article Coding Review",
        "created_at": "2026-12-02 10:30:00",
        "duration_sec": 2400.0,
        "source_platform": "Zoom",
        "timezone": "Asia/Kolkata",
        "participants": ["Milind (WFX)", "Customer Lead", "Merchandising Manager"],
        "meeting_purpose": "Align on Cut Ticket layout enhancements and Article/Style coding options.",
        "business_context": "External merchandisers and wholesale partners rely on exported sheets outside WFX.",
        "overall_outcome": "Cut ticket requirements captured; WFX team to share timeline by Dec 3 while customer evaluates coding options.",
        "brief_summary": "Aligned on Cut Ticket field requirements and reviewed two Article Coding options for external readability.",
        "detailed_summary": (
            "The team reviewed specific Cut Ticket layout adjustments including retaining 'Article' as the column heading "
            "while displaying the Supplier Reference Number as its value, increasing trim font size, and reducing spacing from 10 to 8.\n\n"
            "For Article Coding, the customer explained that external merchandisers and wholesale partners must interpret division, "
            "season/year, core vs seasonal status, and multiple fabrications (such as Joni pants) directly in exported spreadsheets."
        ),
        "key_points_json": json.dumps([
            {"topic": "Cut Ticket Heading", "summary": "Retain 'Article' as heading while displaying Supplier Reference Number."},
            {"topic": "Article Coding", "summary": "External usability outside WFX requires clear attributes or structured codes."},
        ]),
        "topics_json": json.dumps([
            {
                "title": "Cut Ticket Layout & Field Enhancements",
                "summary": "Improve factory readability without losing familiar field labels.",
                "details": ["Reduce spacing setting from 10 to 8", "Remove internal PLM color code 1160", "Explore portrait orientation"],
                "timestamp_str": "03:15",
            }
        ]),
        "requirements_json": json.dumps([
            {
                "area": "Cut Ticket",
                "field_label": "Article (heading unchanged)",
                "current_behavior": "Displays internal material article code",
                "requested_change": "Display Supplier Reference Number while retaining 'Article' heading",
                "status": "confirmed",
                "timestamp_str": "04:00",
            }
        ]),
        "options_json": json.dumps([
            {
                "option": "Portrait Orientation",
                "description": "Switch cut ticket layout from landscape to portrait",
                "considerations": "More room for CAD sketch and trims; requires template check",
                "status": "exploring",
                "timestamp_str": "02:00",
            }
        ]),
        "decisions": [
            {
                "id": 1,
                "decision": "Retain 'Article' as column heading while displaying Supplier Reference Number",
                "status": "confirmed",
                "decision_state": "confirmed",
                "category": "Technical",
                "rationale": "Preserves factory familiarity while showing supplier reference",
                "timestamp_sec": 240.0,
            },
            {
                "id": 2,
                "decision": "Explore switching Cut Ticket from landscape to portrait orientation",
                "status": "unresolved",
                "decision_state": "under_discussion",
                "category": "Product",
                "rationale": "Provides additional vertical space for CAD sketch",
                "timestamp_sec": 120.0,
            },
        ],
        "action_items": [
            {
                "id": 1,
                "description": "Share implementation timeline for Cut Ticket enhancements",
                "owner": "WFX Team",
                "owner_type": "team",
                "commitment_kind": "timeline_update",
                "due_date": "2026-12-03",
                "priority": "High",
                "status": "pending",
                "timestamp_sec": 420.0,
            },
            {
                "id": 2,
                "description": "Review structured coding vs attribute fields internally",
                "owner": "Merchandising Team",
                "owner_type": "team",
                "commitment_kind": "conditional",
                "condition": "Before finalizing Article Coding structure",
                "due_date": None,
                "priority": "Medium",
                "status": "pending",
                "timestamp_sec": 660.0,
            },
        ],
        "risks_and_blockers_list": [
            {
                "item_type": "risk",
                "certainty": "under_investigation",
                "description": "Confirm whether advanced export supports custom style attribute fields",
                "impact": "Medium",
                "mitigation": "WFX technical team to test export capability",
            },
            {
                "item_type": "risk",
                "certainty": "system_constraint",
                "description": "Auto-generated article codes have fixed system formatting rules",
                "impact": "High",
                "mitigation": "Evaluate custom attributes or structured prefix options",
            },
        ],
        "open_questions_json": json.dumps([
            {"question": "Will the team adopt structured manual coding or system-generated codes with custom attributes?"}
        ]),
    }


def test_05_reportlab_pdf_all_three_modes_brief_detailed_internal_notes(tmp_path: Path) -> None:
    import reportlab  # noqa: F401
    m = _rich_v260_meeting()
    for mode in ("brief", "detailed", "internal_notes"):
        out_pdf = tmp_path / f"meeting_{mode}.pdf"
        res = TranscriptExporter.to_pdf(m, target_path=out_pdf, detail_mode=mode, include_transcript=False)
        assert res == out_pdf
        raw = out_pdf.read_bytes()
        assert raw.startswith(b"%PDF-")
        assert len(raw) > 3500
        # Verify ReportLab producer marker (confirming ReportLab Platypus engine ran, not Qt fallback)
        assert b"ReportLab" in raw

    # Also verify HTML parity separates Confirmed Decisions vs Proposals & includes Requirements/Options
    det_html = TranscriptExporter.to_pdf_html(m, detail_mode="detailed")
    assert "Confirmed Decisions" in det_html
    assert "Proposals &amp; Pending Decisions" in det_html
    assert "Requested Changes &amp; Specifications" in det_html
    assert "Options &amp; Trade-Offs Evaluated" in det_html
    assert "Under Investigation" in det_html
    assert "System Constraint" in det_html


def test_06_studio_ui_adaptive_cards_and_internal_notes_export(qtbot, tmp_path: Path) -> None:
    from voxlocal.ui.meeting_studio import VoxSummaryDeliverablesTab

    m = _rich_v260_meeting()
    tab = VoxSummaryDeliverablesTab(theme="light")
    qtbot.addWidget(tab)
    tab.load_meeting_data(m)

    # Brief mode keeps requirements & options hidden
    assert tab._detail_mode == "brief"
    assert tab.card_requirements.isHidden()
    assert tab.card_options.isHidden()

    # Detailed mode reveals adaptive Requirements & Options cards
    tab._on_detail_mode_changed("detailed")
    assert not tab.card_requirements.isHidden()
    assert not tab.card_options.isHidden()
    assert "Article" in tab.requirements_browser.toPlainText()
    assert "Portrait Orientation" in tab.options_browser.toPlainText()
    assert "Under Investigation" in tab.risks_browser.toPlainText()

    # Internal Notes PDF export path works end-to-end
    out_internal = tmp_path / "memo_internal.pdf"
    exported = tab.export_meeting_to_path("pdf_internal", out_internal)
    assert exported.exists() and exported.read_bytes().startswith(b"%PDF-")


# ---------------------------------------------------------------------------
# Phase 3: 16 GB Enterprise 9B Hardware-Adaptive Model Tiering
# ---------------------------------------------------------------------------

def test_07_manifest_has_optional_enterprise_9b_without_breaking_required_models() -> None:
    load_model_manifest.cache_clear()
    entries = get_model_entries()
    assert "meeting_llm_enterprise" in entries
    ent = entries["meeting_llm_enterprise"]
    assert ent["required"] is False
    assert ent["hardware_compatibility"]["min_ram_gb"] == 14.0
    assert ent["files"][0]["rel_path"] == "Qwen3.5-9B-Q4_K_M.gguf"
    assert len(ent["files"][0]["sha256"]) == 64
    assert "/resolve/main/" not in ent["files"][0]["url"]

    # Required model list stays strictly backward-compatible for both 8 GB and 16 GB laptops
    req_16 = get_required_model_ids(ram_total_gb=16.0)
    req_8 = get_required_model_ids(ram_total_gb=8.0)
    assert "meeting_llm" in req_16 and "meeting_llm_enterprise" not in req_16
    assert "meeting_llm" in req_8 and "meeting_llm_enterprise" not in req_8

    assert "meeting_llm_enterprise" in MEETING_ARTIFACTS
    assert MEETING_ARTIFACTS["meeting_llm_enterprise"]["optional"] is True


def test_08_hardware_adaptive_tier_selection_16gb_vs_8gb_ram(tmp_path: Path, monkeypatch) -> None:
    llm_dir = tmp_path / "meeting_llm"
    llm_dir.mkdir(parents=True)
    f4b = llm_dir / LocalLLMEngine.DEFAULT_MODEL
    f9b = llm_dir / LocalLLMEngine.ENTERPRISE_MODEL
    # Simulate valid-sized sparse placeholders (> min thresholds via fake stat or mock)
    f4b.write_bytes(b"4B")
    f9b.write_bytes(b"9B")

    orig_stat = Path.stat

    def fake_stat(self, *args, **kwargs):
        st = orig_stat(self, *args, **kwargs)
        if self.name == LocalLLMEngine.DEFAULT_MODEL:
            return SimpleNamespace(st_size=2_740_937_888, st_mode=st.st_mode)
        if self.name == LocalLLMEngine.ENTERPRISE_MODEL:
            return SimpleNamespace(st_size=5_680_522_464, st_mode=st.st_mode)
        return st

    monkeypatch.setattr(Path, "stat", fake_stat)

    # Case A: 16 GB Enterprise laptop with 9 GB free RAM -> auto selects Enterprise 9B!
    monkeypatch.setattr(LlamaServerManager, "_get_memory_mb", staticmethod(lambda: (16384, 9200)))
    eng = LocalLLMEngine(model_dir=llm_dir, model_tier="auto")
    assert eng.model_path.name == LocalLLMEngine.ENTERPRISE_MODEL

    # Case B: Same 16 GB laptop under heavy RAM pressure (3.5 GB avail) -> auto safely falls back to 4B!
    monkeypatch.setattr(LlamaServerManager, "_get_memory_mb", staticmethod(lambda: (16384, 3500)))
    eng.set_model_tier("auto")
    assert eng.model_path.name == LocalLLMEngine.DEFAULT_MODEL

    # Case C: Rare 8 GB enterprise laptop -> auto strictly selects Standard 4B!
    monkeypatch.setattr(LlamaServerManager, "_get_memory_mb", staticmethod(lambda: (8192, 5400)))
    eng.set_model_tier("auto")
    assert eng.model_path.name == LocalLLMEngine.DEFAULT_MODEL

    # Case D: User explicitly pins Standard 4B on 16 GB laptop -> respects standard_4b
    monkeypatch.setattr(LlamaServerManager, "_get_memory_mb", staticmethod(lambda: (16384, 10000)))
    eng.set_model_tier("standard_4b")
    assert eng.model_path.name == LocalLLMEngine.DEFAULT_MODEL

    # Case E: AppConfig persists llm_model_tier default cleanly
    cfg = AppConfig(storage_dir=str(tmp_path / "data"), models_dir=str(tmp_path))
    assert cfg.llm_model_tier == "auto"


def test_09_map_digest_formats_all_structured_sections() -> None:
    digest = _format_map_digest([
        {
            "_start_ts": "00:00",
            "_end_ts": "12:00",
            "topic_heading": "Cut Ticket Layout",
            "business_context": "Factories struggle reading small trim fonts.",
            "key_facts": ["Trim font size should increase"],
            "requirements_specs": [{
                "area": "Cut Ticket",
                "field_label": "Article",
                "current_behavior": "Internal code",
                "requested_change": "Supplier ref number",
                "status": "confirmed",
                "timestamp_str": "04:00",
                "evidence_quote": "Keep Article heading",
            }],
            "options_discussed": [],
            "decisions_or_proposals": [],
            "commitments": [],
            "risks_and_constraints": [],
            "open_questions": [],
        }
    ])
    assert "WINDOW 1 (00:00–12:00)" in digest
    assert "Cut Ticket Layout" in digest
    assert "Supplier ref number" in digest


def test_10_summary_browsers_zero_blank_scroll_gap_on_hidden_load_and_mode_switch(qtbot) -> None:
    """Loading rich meeting data before show() and switching Brief <-> Detailed must never produce blank scroll gaps."""
    from PyQt6.QtWidgets import QApplication
    from voxlocal.ui.meeting_studio import VoxSummaryDeliverablesTab

    m = _rich_v260_meeting()
    # Add rich multi-bullet takeaways, topics, and questions to stress wrapping
    m["key_points_json"] = json.dumps([
        {"topic": f"Takeaway Topic {i}", "summary": f"Detailed business requirement explanation number {i} covering external merchandising workflows and factory cut ticket readability."}
        for i in range(1, 7)
    ])
    m["topics_json"] = json.dumps([
        {
            "title": f"Discussion Topic {i}",
            "summary": f"Synthesis for topic {i} explaining system limitations and customer needs.",
            "details": [f"Bullet detail {j} for topic {i} with concrete field specifications." for j in range(1, 5)],
            "timestamp_str": f"0{i}:15",
        }
        for i in range(1, 5)
    ])
    m["open_questions_json"] = json.dumps([
        {"question": f"Open unresolved confirmation question {i} regarding article coding and export workflow?"}
        for i in range(1, 5)
    ])

    tab = VoxSummaryDeliverablesTab(theme="light")
    qtbot.addWidget(tab)
    # Critical order: load data BEFORE resize/show (reproduces real NotetakerPage startup!)
    tab.load_meeting_data(m)
    tab.resize(780, 720)
    tab.show()
    for _ in range(5):
        QApplication.processEvents()

    def _assert_no_blank_gaps() -> None:
        for br in (
            tab.summary_browser,
            tab.takeaways_browser,
            tab.topics_browser,
            tab.requirements_browser,
            tab.options_browser,
            tab.followups_browser,
            tab.risks_browser,
            tab.questions_browser,
        ):
            if not br.isVisible():
                continue
            vp_w = br.viewport().width()
            assert vp_w >= 200
            probe_doc = br.document().clone()
            probe_doc.setTextWidth(float(vp_w))
            true_h = int(probe_doc.size().height()) + 12
            # Must stay tightly fitted to true wrapped height (never 1000s of px blank space!)
            assert br.height() <= max(true_h + 28, 72), (
                f"Blank vertical gap detected: br.height()={br.height()} vs true_h={true_h} at vp_w={vp_w}"
            )
            assert br.height() >= min(true_h - 4, 38)

    _assert_no_blank_gaps()
    tab._on_detail_mode_changed("detailed")
    for _ in range(5):
        QApplication.processEvents()
    _assert_no_blank_gaps()
    tab.resize(1120, 760)
    for _ in range(5):
        QApplication.processEvents()
    _assert_no_blank_gaps()
    tab._on_detail_mode_changed("brief")
    for _ in range(5):
        QApplication.processEvents()
    _assert_no_blank_gaps()

