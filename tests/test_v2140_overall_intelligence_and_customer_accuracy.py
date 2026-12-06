"""VOX v2.14.0 Overall Meeting Intelligence — Multi-Customer Accuracy, Disambiguation, Continuity & M3 UX Suite."""

from __future__ import annotations

import json
import sys
import tempfile
from pathlib import Path
from typing import Any, Dict, List

import pytest
from PyQt6.QtCore import QObject, pyqtSignal
from PyQt6.QtWidgets import QApplication

ROOT_DIR = Path(__file__).resolve().parents[1]
SRC_DIR = ROOT_DIR / "src"
if str(SRC_DIR) not in sys.path:
    sys.path.insert(0, str(SRC_DIR))

from voxlocal.core.config import AppConfig
from voxlocal.engine.customer_context import (
    build_customer_continuity_briefing,
    build_customer_workspace_index,
    build_participant_directory,
    is_verified_decision_evolution,
)
from voxlocal.engine.meeting_intelligence import MeetingIntelligenceEngine
from voxlocal.storage.database import LocalDatabase
from voxlocal.ui.notetaker_page import NotetakerPage
from voxlocal.ui.overall_intelligence_view import VoxOverallIntelligenceView


def _ensure_qapp() -> QApplication:
    return QApplication.instance() or QApplication([])


def _seed_multi_customer_dataset(db: LocalDatabase) -> Dict[str, Any]:
    """
    Seed a realistic multi-customer, recurring-meeting dataset featuring:
    - 3 distinct Suzies across 3 distinct customers:
        * Suzie Lee  — Avara (2 recurring calls across 2 weeks + decision change + completed carry-over task)
        * Suzie Mills — ABC  (1 call with separate ERP pricing discussion)
        * Suzie Kelt — Everlane (1 call with separate denim fabric code discussion)
    - Mononymous duplicate 'Alex' in BOTH Avara and ABC (no last name)
    - Internal multi-customer sync mentioning Avara & Everlane
    - Unverified LLM-hallucinated 'reversed' decision (supersedes_id=None) vs genuinely verified reversal
    """
    # 1. Avara — Week 1 Call
    m_avara_1 = db.create_meeting("Avara x WFX - Kickoff", source_platform="Zoom")
    db.update_meeting(
        m_avara_1,
        created_at="2026-11-18 10:00:00",
        duration_sec=1800.0,
        status="completed",
        topics="BOM Templates, Sample Tracking",
        brief_summary="Aligned with Avara on initial BOM export templates and quarterly sample tracking milestones.",
        calendar_attendees=json.dumps([{"name": "Suzie Lee", "email": "suzie.lee@avara.com"}]),
        open_questions_json=json.dumps([{"question": "Will Avara approve the Phase 2 sandbox migration date?", "category": "Timeline", "asked_by": "Suzie Lee"}]),
    )
    db.replace_meeting_segments(
        m_avara_1,
        [
            {"segment_index": 0, "speaker": "Suzie Lee", "start_time": 15.0, "end_time": 28.0, "text": "For Avara, we need BOM template export in landscape format with supplier pricing columns."},
            {"segment_index": 1, "speaker": "Alex", "start_time": 35.0, "end_time": 48.0, "text": "We will send the legacy SKU spreadsheet by Friday."},
            {"segment_index": 2, "speaker": "Speaker 1", "start_time": 55.0, "end_time": 66.0, "text": "Understood, WFX team will configure the Avara BOM export template."},
        ],
    )
    d_avara_1 = db.add_decision(
        m_avara_1,
        decision="Use landscape format for Avara BOM template exports",
        category="Product",
        status="confirmed",
        speaker="Suzie Lee",
        rationale="Fits supplier pricing columns on one page.",
        evidence_quote="we need BOM template export in landscape format",
        timestamp_sec=15.0,
        evolution_relationship="new",
    )
    db.add_action_item(
        m_avara_1,
        description="Send Avara legacy SKU spreadsheet",
        owner="Alex",
        due_date="2026-11-20",
        priority="High",
        status="pending",
        timestamp_sec=35.0,
    )
    db.add_action_item(
        m_avara_1,
        description="Configure Avara BOM template export with supplier pricing",
        owner="WFX Team",
        due_date="2026-12-10",
        priority="High",
        status="pending",
        timestamp_sec=55.0,
    )

    # 2. Avara — Week 2 Call (reconciles legacy SKU spreadsheet + updates format decision!)
    m_avara_2 = db.create_meeting("Avara - Weekly Implementation Sync", source_platform="Zoom")
    db.update_meeting(
        m_avara_2,
        created_at="2026-11-26 10:00:00",
        duration_sec=2100.0,
        status="completed",
        topics="BOM Templates, Cut Ticket Layout",
        brief_summary="Avara legacy SKU spreadsheet was completed and delivered. Switched Avara BOM template exports from landscape to portrait layout.",
        calendar_attendees=json.dumps([{"name": "Suzie Lee", "email": "suzie.lee@avara.com"}]),
    )
    db.replace_meeting_segments(
        m_avara_2,
        [
            {"segment_index": 0, "speaker": "Suzie Lee", "start_time": 20.0, "end_time": 34.0, "text": "Thanks, the legacy SKU spreadsheet is completed. Let's switch Avara BOM template exports to portrait instead of landscape."},
            {"segment_index": 1, "speaker": "Milind Krishna Dwivedi", "start_time": 42.0, "end_time": 55.0, "text": "Got it, we promise to deliver the updated Avara portrait BOM template before next Tuesday."},
        ],
    )
    db.add_decision(
        m_avara_2,
        decision="Switch Avara BOM template exports to portrait layout instead of landscape",
        category="Product",
        status="confirmed",
        speaker="Suzie Lee",
        rationale="Merchandisers prefer portrait view on tablets.",
        evidence_quote="switch Avara BOM template exports to portrait instead of landscape",
        timestamp_sec=20.0,
        evolution_relationship="superseded",
        supersedes_id=d_avara_1,
    )
    db.add_action_item(
        m_avara_2,
        description="Deliver updated Avara portrait BOM template",
        owner="Milind Krishna Dwivedi",
        due_date="2026-12-08",
        priority="High",
        status="pending",
        timestamp_sec=42.0,
    )

    # 3. ABC — Separate Customer with Suzie Mills + Alex
    m_abc = db.create_meeting("ABC x WFX - ERP Pricing Review", source_platform="Microsoft Teams")
    db.update_meeting(
        m_abc,
        created_at="2026-11-28 14:00:00",
        duration_sec=1500.0,
        status="completed",
        topics="ERP Pricing, Discount Tiers",
        brief_summary="Reviewed ABC ERP pricing structure and 18% enterprise volume discount request.",
        calendar_attendees=json.dumps([{"name": "Suzie Mills", "email": "suzie.mills@abc-corp.com"}]),
    )
    db.replace_meeting_segments(
        m_abc,
        [
            {"segment_index": 0, "speaker": "Suzie Mills", "start_time": 12.0, "end_time": 25.0, "text": "ABC requires an 18% enterprise volume discount on the ERP pricing tier before signing."},
            {"segment_index": 1, "speaker": "Alex", "start_time": 30.0, "end_time": 44.0, "text": "I will share the ABC SOC2 security questionnaire next Monday."},
        ],
    )
    # Deliberately store an UNVERIFIED LLM-hallucinated evolution_relationship='reversed' with supersedes_id=None
    db.add_decision(
        m_abc,
        decision="Review ABC 18% enterprise ERP pricing tier with finance",
        category="Budget",
        status="proposed",
        speaker="Suzie Mills",
        rationale="Finance sign-off required for discounts above 15%.",
        evidence_quote="ABC requires an 18% enterprise volume discount",
        timestamp_sec=12.0,
        evolution_relationship="reversed",
        supersedes_id=None,
    )
    db.add_action_item(
        m_abc,
        description="Share ABC SOC2 security questionnaire",
        owner="Alex",
        due_date="2026-12-07",
        priority="Medium",
        status="pending",
        timestamp_sec=30.0,
    )

    # 4. Everlane — Third Customer with Suzie Kelt
    m_everlane = db.create_meeting("Everlane - Article Coding Workshop", source_platform="Zoom")
    db.update_meeting(
        m_everlane,
        created_at="2026-12-01 11:00:00",
        duration_sec=1400.0,
        status="completed",
        topics="Article Coding, Denim Carryovers",
        brief_summary="Everlane reviewed removing fabric codes from denim carryover article coding.",
        calendar_attendees=json.dumps([{"name": "Suzie Kelt", "email": "suzie.kelt@everlane.com"}]),
    )
    db.replace_meeting_segments(
        m_everlane,
        [
            {"segment_index": 0, "speaker": "Suzie Kelt", "start_time": 18.0, "end_time": 32.0, "text": "At Everlane we should avoid embedding fabric codes in denim carryover article numbers."},
        ],
    )
    db.add_decision(
        m_everlane,
        decision="Exclude fabric codes from Everlane denim carryover article numbers",
        category="Technical",
        status="confirmed",
        speaker="Suzie Kelt",
        rationale="Prevents duplicate SKU codes across carryover seasons.",
        evidence_quote="avoid embedding fabric codes in denim carryover article numbers",
        timestamp_sec=18.0,
        evolution_relationship="new",
    )

    # 5. Internal Multi-Customer Sync (mentions Avara internally — must stay clearly separated!)
    m_internal = db.create_meeting("Acct Mgmt - Planning, Training, NS Connector", source_platform="Microsoft Teams")
    db.update_meeting(
        m_internal,
        created_at="2026-12-03 16:00:00",
        duration_sec=2400.0,
        status="completed",
        topics="Sandbox Refresh, Multi-Account Planning",
        brief_summary="Internal account management sync covering Avara sandbox backup and Everlane training schedule.",
    )
    db.replace_meeting_segments(
        m_internal,
        [
            {"segment_index": 0, "speaker": "Mike Carr", "start_time": 40.0, "end_time": 55.0, "text": "Internally let's verify Avara's sandbox backup before Friday's deployment."},
        ],
    )

    return {
        "avara_1": m_avara_1,
        "avara_2": m_avara_2,
        "abc": m_abc,
        "everlane": m_everlane,
        "internal": m_internal,
    }


def test_participant_disambiguation_three_suzies_and_followup_resolution() -> None:
    with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as td:
        db = LocalDatabase(Path(td) / "disambig.db")
        try:
            _seed_multi_customer_dataset(db)
            engine = MeetingIntelligenceEngine(db=db, llm_engine=None)

            # 1. Ambiguous query: "What did Suzie say?" -> MUST ask clarification with all 3 Suzies & customers!
            res_ambig = engine.query("What did Suzie say?")
            assert res_ambig["intent"] == "clarification"
            ans = res_ambig["answer"]
            assert "Suzie Lee" in ans and "Avara" in ans
            assert "Suzie Mills" in ans and "ABC" in ans
            assert "Suzie Kelt" in ans and "Everlane" in ans
            assert len(res_ambig["suggestions"]) >= 3

            # 2. Verify query_stream() enforces the EXACT same disambiguation!
            streamed_tokens: List[str] = []
            res_stream = engine.query_stream("What did Suzie say?", on_token=streamed_tokens.append)
            assert res_stream["intent"] == "clarification"
            assert "Suzie Lee" in "".join(streamed_tokens)
            assert "Suzie Mills" in "".join(streamed_tokens)

            # 3. Follow-up reply clarifying "Suzie Lee" -> strictly scoped to Avara ONLY (zero ABC/Everlane bleed!)
            history = [{"question": "What did Suzie say?", "answer": ans}]
            res_resolved = engine.query("Suzie Lee", conversation_history=history)
            assert res_resolved["intent"] != "clarification"
            assert "Avara" in res_resolved["effective_scope_label"]
            combined_out = res_resolved["answer"] + " " + " ".join(c.get("text", "") for c in res_resolved["citations"])
            assert "portrait" in combined_out.lower() or "bom" in combined_out.lower()
            assert "18%" not in combined_out
            assert "denim" not in combined_out.lower()

            # 4. Direct unambiguous full name or customer qualifier -> answers directly without asking!
            res_direct = engine.query("What did Suzie Mills say?")
            assert res_direct["intent"] != "clarification"
            assert "ABC" in res_direct["effective_scope_label"]
            direct_blob = res_direct["answer"] + " " + " ".join(c.get("text", "") for c in res_direct["citations"])
            assert "18%" in direct_blob or "erp pricing" in direct_blob.lower()
            assert "portrait" not in direct_blob.lower()

            # 5. Mononymous duplicate ("Alex" in Avara vs "Alex" in ABC with NO last name) -> ALSO disambiguates!
            res_alex = engine.query("What did Alex commit to?")
            assert res_alex["intent"] == "clarification"
            assert "Avara" in res_alex["answer"] and "ABC" in res_alex["answer"]
        finally:
            db.close()


def test_customer_context_isolation_continuity_briefing_and_unanchored_prompt() -> None:
    with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as td:
        db = LocalDatabase(Path(td) / "continuity.db")
        try:
            ids = _seed_multi_customer_dataset(db)
            engine = MeetingIntelligenceEngine(db=db, llm_engine=None)

            # 1. Customer workspaces cleanly group Avara's 2 calls, ABC's 1 call, Everlane's 1 call, and Internal sync
            ws_map = build_customer_workspace_index(db)
            assert "avara" in ws_map
            assert set(ws_map["avara"].meeting_ids) == {ids["avara_1"], ids["avara_2"]}
            assert "abc" in ws_map and ws_map["abc"].meeting_ids == [ids["abc"]]
            assert "everlane" in ws_map and ws_map["everlane"].meeting_ids == [ids["everlane"]]
            assert "internal_syncs" in ws_map and ws_map["internal_syncs"].meeting_ids == [ids["internal"]]
            # Real participants only — 'Speaker 1' MUST NOT appear!
            assert "Speaker 1" not in ws_map["avara"].participants
            assert "Suzie Lee" in ws_map["avara"].participants

            # 2. Unanchored continuity prompt across multiple accounts -> asks which customer instead of blending!
            res_unanch = engine.query("Prepare me for the next meeting")
            assert res_unanch["intent"] == "clarification"
            assert "Avara" in res_unanch["answer"]
            assert "ABC" in res_unanch["answer"]

            # 3. Customer-specific Continuity Briefing ("Prepare me for the next Avara meeting")
            res_brief = engine.query("Prepare me for the next Avara meeting")
            assert res_brief["intent"] != "clarification"
            md = res_brief["answer"]
            assert "Avara" in md
            assert "Suzie Lee" in md
            assert "portrait" in md.lower()
            # Completed Week-1 task ('legacy SKU spreadsheet') should be reconciled out of open items!
            assert "Send Avara legacy SKU spreadsheet" not in md
            # Current open Avara commitment MUST be present!
            assert "portrait BOM template" in md
            # Decision evolution/change detected between Week 1 landscape and Week 2 portrait!
            assert "Changing / Conflicting Decisions Detected" in md
            # Strictly isolated: zero ABC 18% ERP discount or Everlane denim leak!
            assert "18%" not in md
            assert "denim" not in md.lower()
            # Internal mention is clearly separated under its own provenance section!
            assert "Internal Syncs" in md

            # 4. Pronoun follow-up after discussing Avara stays strictly inside Avara!
            hist = [{"question": "Prepare me for the next Avara meeting", "answer": md}]
            res_follow = engine.query("What did we promise them?", conversation_history=hist)
            assert res_follow["intent"] != "clarification"
            assert "Avara" in res_follow["effective_scope_label"]
            assert "18%" not in res_follow["answer"]
        finally:
            db.close()


def test_nonsense_gibberish_offtopic_and_unsupported_action_validation() -> None:
    with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as td:
        db = LocalDatabase(Path(td) / "validate.db")
        try:
            _seed_multi_customer_dataset(db)
            engine = MeetingIntelligenceEngine(db=db, llm_engine=None)

            # 1. Gibberish / keyboard mash / punctuation-only
            for bad_q in ("asdfghjkl", "qqqqqqq", "???", "zxcvbnm", "123456"):
                res = engine.query(bad_q)
                assert res["intent"] == "invalid_input", f"Expected invalid_input for {bad_q!r}, got {res}"
                assert len(res["citations"]) == 0

            # 2. Clearly off-topic world trivia / weather / recipes / entertainment
            for off_q in (
                "What is the weather in Tokyo?",
                "Write a poem about cats",
                "What is the capital of France?",
                "Recipe for butter chicken",
                "Who won the 2022 World Cup?",
            ):
                res = engine.query(off_q)
                assert res["intent"] == "off_topic", f"Expected off_topic for {off_q!r}, got {res}"
                assert len(res["citations"]) == 0

            # 3. Unsupported live external action ("Send an email to Suzie right now")
            res_exec = engine.query("Send an email to Suzie right now")
            assert res_exec["intent"] == "unsupported_action"
            assert "draft" in res_exec["answer"].lower()

            # 4. Safety check: drafting an email IS supported and must NOT be blocked!
            res_draft = engine.query("Draft a follow-up email for Avara")
            assert res_draft["intent"] not in ("off_topic", "invalid_input", "unsupported_action")
        finally:
            db.close()


def test_false_reversed_decision_guard_and_compare_precision() -> None:
    # Unverified single-meeting LLM noise (supersedes_id=None, status='proposed') -> MUST NOT show REVERSED!
    assert is_verified_decision_evolution({
        "evolution_relationship": "reversed",
        "supersedes_id": None,
        "status": "proposed",
        "decision": "Review ABC 18% enterprise ERP pricing tier with finance",
        "evidence_quote": "ABC requires an 18% enterprise volume discount",
    }) is False

    # Genuinely linked cross-meeting supersedes_id -> VERIFIED!
    assert is_verified_decision_evolution({
        "evolution_relationship": "superseded",
        "supersedes_id": 42,
        "status": "confirmed",
        "decision": "Switch to portrait layout",
    }) is True

    # Explicitly rejected decision -> VERIFIED!
    assert is_verified_decision_evolution({
        "evolution_relationship": "reversed",
        "supersedes_id": None,
        "status": "rejected",
        "decision": "Drop legacy color format",
    }) is True


def test_overall_intelligence_hides_left_sidebar_dropdown_width_and_zero_false_reversed() -> None:
    app = _ensure_qapp()

    class _DummyCtrl(QObject):
        theme_changed = pyqtSignal(str)
        meeting_saved_and_transcribed = pyqtSignal(int)
        meeting_state_changed = pyqtSignal(str, str)
        meeting_tick = pyqtSignal(float, object)
        calendar_upcoming_changed = pyqtSignal(list)
        dictation_interim_updated = pyqtSignal(str, str)
        dictation_completed = pyqtSignal(str, str, str)
        knowledge_updated = pyqtSignal()
        open_notetaker_drawer_requested = pyqtSignal()
        ask_vox_status_changed = pyqtSignal(int, str)
        ask_vox_token_streamed = pyqtSignal(int, str)
        ask_vox_citations_ready = pyqtSignal(int, list)
        ask_vox_stream_finished = pyqtSignal(int, dict)
        ask_vox_stream_cancelled = pyqtSignal(int)

        def __init__(self, db_inst: LocalDatabase, td_dir: str) -> None:
            super().__init__()
            self.db = db_inst
            self.theme = "light"
            self.config = AppConfig(storage_dir=td_dir, notetaker_auto_start_banner_dismissed=True)
            self.intelligence = MeetingIntelligenceEngine(db=db_inst, llm_engine=None)
            self.meeting_state = "idle"
            self.is_meeting_recording = False
            self.active_meeting_id = None

        def get_upcoming_meetings(self):
            return []

        def save_config(self):
            pass

        def stop_meeting_recording(self):
            pass

        def start_meeting_recording(self, *a, **k):
            pass

    with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as td:
        db = LocalDatabase(Path(td) / "ui_overall.db")
        ids = _seed_multi_customer_dataset(db)
        db.create_folder("Architecture & Design")
        db.create_folder("Customer Support")
        ctrl = _DummyCtrl(db, td)
        page = NotetakerPage(ctrl)
        try:
            page.resize(1400, 860)
            page.show()
            app.processEvents()

            # 1. On This Meeting, single-meeting left library panel IS visible
            assert page.lib_card.isVisible() is True

            # 2. Switch to Overall Intelligence -> left single-meeting panel auto-hides, Ask VOX opens in 2-pane workspace!
            page.set_workspace_context("overall")
            for _ in range(4):
                app.processEvents()
            assert page.lib_card.isVisible() is False
            assert page.ask_panel.isVisible() is True

            # 3. Folder combo strips redundant 'Folder: ' prefix and widens popup cleanly!
            ov = page.overall_view
            folder_items = [ov.combo_folder.itemText(i) for i in range(ov.combo_folder.count())]
            assert "Architecture & Design" in folder_items
            assert all(not it.startswith("Folder: ") for it in folder_items)
            ov.combo_folder.showPopup()
            app.processEvents()
            assert ov.combo_folder.view().minimumWidth() >= 150
            ov.combo_folder.hidePopup()

            # 4. Decisions tab has ZERO false REVERSED text for ABC's unverified decision!
            ov.set_subview("decisions")
            app.processEvents()
            assert "REVERSED" not in ov.decisions_browser.toPlainText()
            assert "SUPERSEDED" in ov.decisions_browser.toPlainText()  # Avara's genuine supersedes_id link IS shown!

            # 5. Customer filter strictly isolates Overall Intelligence + Ask VOX scope to Avara!
            ov.focus_customer("avara")
            app.processEvents()
            assert set(ov._filtered_ids or []) == {ids["avara_1"], ids["avara_2"]}
            assert ov.get_active_customer_name() == "Avara"
            assert "Avara" in page.ask_panel.lbl_scope_context.text()

            # 6. Switching back to This Meeting restores left single-meeting library cleanly!
            page.set_workspace_context("meeting")
            app.processEvents()
            assert page.lib_card.isVisible() is True
        finally:
            page.close()
            app.processEvents()
            db.close()


def test_refined_customer_vs_1on1_vs_internal_grouping_and_dropdown_headers() -> None:
    """Verify dotted person names (Rumjhum.R), 1:1 calls (Astha Dhiman), Customer Accounts, and grouped dropdown headers."""
    from PyQt6.QtCore import Qt
    from voxlocal.engine.customer_context import infer_customer_from_meeting
    from voxlocal.ui.overall_intelligence_view import VoxOverallIntelligenceView

    # 1. Classification precision across real-world meeting titles
    assert infer_customer_from_meeting({"title": "Rumjhum.R"})[2] == "person_1on1"
    assert infer_customer_from_meeting({"title": "Astha Dhiman"})[2] == "person_1on1"
    assert infer_customer_from_meeting({"title": "Amar Vohra"})[2] == "person_1on1"
    assert infer_customer_from_meeting({"title": "J. Smith"})[2] == "person_1on1"
    assert infer_customer_from_meeting({"title": "Astha Dhiman - 1:1"})[2] == "person_1on1"

    assert infer_customer_from_meeting({"title": "Strata - WFX Meeting"}) == ("strata", "Strata", "customer")
    assert infer_customer_from_meeting({"title": "Strata"}) == ("strata", "Strata", "customer")
    assert infer_customer_from_meeting({"title": "JS Group x WFX - Weekly Meeting"}) == ("js group", "JS Group", "customer")
    assert infer_customer_from_meeting({"title": "JS Group"}) == ("js group", "JS Group", "customer")
    assert infer_customer_from_meeting({"title": "La Ligne - Cut Ticket and Article Coding Logic"}) == ("la ligne", "La Ligne", "customer")

    assert infer_customer_from_meeting({"title": "Daily Scrum - PLM North America"})[0] == "internal_syncs"
    assert infer_customer_from_meeting({"title": "Acct Mgmt - Planning, Training, NS Connector"})[0] == "internal_syncs"
    assert infer_customer_from_meeting({"title": "Meeting 2026-11-17 15:35"})[0] == "general"

    # 2. UI grouped dropdown & non-selectable section headers
    app = _ensure_qapp()
    with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as td:
        db = LocalDatabase(Path(td) / "grouped.db")
        try:
            for title in (
                "Strata - WFX Meeting",
                "JS Group x WFX - Weekly Meeting",
                "Rumjhum.R",
                "Astha Dhiman",
                "Daily Scrum - PLM North America",
                "Meeting 2026-11-17 15:35",
            ):
                mid = db.create_meeting(title=title, source_platform="Microsoft Teams")
                db.update_meeting(mid, status="completed", duration_sec=900.0)

            ov = VoxOverallIntelligenceView(db=db, theme="light")
            ov.resize(1100, 760)
            ov.show()
            ov.refresh_data()
            app.processEvents()

            cb = ov.combo_customer
            assert cb.itemText(0) == "All Contexts"
            texts = [cb.itemText(i) for i in range(cb.count())]
            assert "CUSTOMER ACCOUNTS" in texts
            assert "1:1 & PEOPLE" in texts
            assert "INTERNAL & GENERAL" in texts
            # Order: Customer Accounts before 1:1 & People before Internal & General
            assert texts.index("CUSTOMER ACCOUNTS") < texts.index("1:1 & PEOPLE") < texts.index("INTERNAL & GENERAL")
            # Section headers MUST be disabled / non-selectable!
            model = cb.model()
            for i, txt in enumerate(texts):
                if txt in ("CUSTOMER ACCOUNTS", "1:1 & PEOPLE", "INTERNAL & GENERAL"):
                    assert cb.itemData(i) == "__section_header__"
                    flags = model.item(i).flags()
                    assert not (flags & Qt.ItemFlag.ItemIsSelectable)
                    assert not (flags & Qt.ItemFlag.ItemIsEnabled)

            # Focusing Rumjhum.R strictly scopes to Rumjhum.R's meeting
            ov.focus_customer("rumjhum r")
            app.processEvents()
            assert ov.get_active_customer_name() == "Rumjhum.R"
            assert len(ov._filtered_meetings) == 1
            assert ov._filtered_meetings[0]["title"] == "Rumjhum.R"

            # Resetting back to None restores all 6 meetings
            ov.focus_customer(None)
            app.processEvents()
            assert len(ov._filtered_meetings) == 6
            ov.close()
            app.processEvents()
        finally:
            db.close()
