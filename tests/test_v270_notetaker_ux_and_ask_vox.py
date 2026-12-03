"""Comprehensive regression tests for VOX v2.7.0 Notetaker & Ask VOX 2026 UX upgrades."""

from __future__ import annotations

import os
import re
from pathlib import Path
from typing import Any, Dict, List, Optional

import pytest
from PyQt6.QtCore import QObject, pyqtSignal

from voxlocal.engine.llm_engine import LocalLLMEngine
from voxlocal.engine.meeting_intelligence import MeetingIntelligenceEngine
from voxlocal.storage.database import LocalDatabase
from voxlocal.ui.ask_vox_panel import AskChatMessage, AskMessageState, VoxAskPanel
from voxlocal.ui.meeting_ui_helpers import (
    VoxFlatComboBox,
    VoxInfoTooltipButton,
    format_short_human_date,
    humanize_meeting_id_references,
    humanize_processing_stage_message,
)
from voxlocal.ui.notetaker_page import NotetakerPage, VoxMeetingListDelegate
from voxlocal.ui.overall_intelligence_view import VoxOverallIntelligenceView


def _seed_sample_db(tmp_path: Path) -> tuple[LocalDatabase, List[int]]:
    db = LocalDatabase(tmp_path / "v270_test.db")
    m1 = db.create_meeting(
        title="Lali Cut Ticket & Article Coding",
        source_platform="Zoom",
        capture_mode="both",
    )
    db.update_meeting(
        m1,
        status="completed",
        duration_sec=2472.0,
        created_at="2026-12-03 14:30:00",
        started_at="2026-12-03 14:30:00",
        brief_summary="Reviewed Cut Ticket CAD size, Supplier Reference mapping, and Article heading retention.",
        summary="Cut Ticket needs Supplier Reference value under unchanged Article heading.",
        topics="Cut Ticket, Article Coding, PLM Color Code",
        post_call_engine_summary="Cohere Transcribe 2B (CPU INT8) · 3 speakers",
    )
    db.replace_meeting_segments(
        m1,
        [
            {"start_time": 12.0, "end_time": 26.0, "speaker": "You (Mic)", "text": "Keep Article as the heading and show Supplier Reference Number as the value."},
            {"start_time": 28.0, "end_time": 45.0, "speaker": "Priya", "text": "Agreed, we will remove internal PLM code 1160 and check portrait orientation."},
        ],
    )
    db.add_action_item(
        meeting_id=m1,
        description="Update Cut Ticket template to display Supplier Reference Number under Article heading",
        owner="WFX Product Team",
        due_date="2026-12-08",
        status="pending",
        timestamp_sec=14.0,
    )
    db.add_decision(
        meeting_id=m1,
        decision="Retain Article as column heading while displaying Supplier Reference Number",
        rationale="Matches customer factory floor conventions",
        timestamp_sec=15.0,
        status="confirmed",
        category="Product",
        speaker="You (Mic)",
    )

    m2 = db.create_meeting(
        title="JS Group Sync",
        source_platform="Microsoft Teams",
        capture_mode="both",
    )
    db.update_meeting(
        m2,
        status="completed",
        duration_sec=1820.0,
        created_at="2026-12-02 11:00:00",
        started_at="2026-12-02 11:00:00",
        brief_summary="Aligned on onboarding rollout timeline and QA milestones for JS Group.",
        topics="Onboarding, QA Milestones",
    )
    db.replace_meeting_segments(
        m2,
        [
            {"start_time": 5.0, "end_time": 19.0, "speaker": "You (Mic)", "text": "Let us finalize the UAT checklist by Friday."},
            {"start_time": 22.0, "end_time": 34.0, "speaker": "Rahul", "text": "Sure, I will share the updated test matrix tomorrow."},
        ],
    )
    db.add_action_item(
        meeting_id=m2,
        description="Share updated UAT test matrix",
        owner="Rahul",
        due_date="2026-12-04",
        status="pending",
        timestamp_sec=24.0,
    )

    m3 = db.create_meeting(
        title="Weekly WFX Design Review",
        source_platform="Google Meet",
        capture_mode="both",
    )
    db.update_meeting(
        m3,
        status="completed",
        duration_sec=960.0,
        created_at="2026-12-01 16:00:00",
        started_at="2026-12-01 16:00:00",
        brief_summary="Reviewed Material 3 typography and desktop navigation polish.",
        topics="Material 3, Navigation",
    )
    return db, [m1, m2, m3]


class _DummyConfig:
    notetaker_library_compact = False
    notetaker_library_collapsed = False
    notetaker_ask_rail_open = True
    notetaker_split_mode = "off"
    notetaker_library_width = 285
    notetaker_auto_start_banner_dismissed = True
    auto_record_calls = True
    prompt_on_call = False
    storage_dir = "data"
    timezone = "local"

    def save(self) -> None:
        pass


class _DummyController(QObject):
    meeting_saved_and_transcribed = pyqtSignal(int)
    meeting_state_changed = pyqtSignal(str, str)
    meeting_processing_progress = pyqtSignal(int, str, str, int, int)
    meeting_tick = pyqtSignal(float, float, float, bool, bool)
    ask_vox_status_changed = pyqtSignal(int, str)
    ask_vox_token_streamed = pyqtSignal(int, str)
    ask_vox_citations_ready = pyqtSignal(int, list)
    ask_vox_stream_finished = pyqtSignal(int, dict)
    ask_vox_stream_cancelled = pyqtSignal(int)
    knowledge_updated = pyqtSignal()
    open_notetaker_drawer_requested = pyqtSignal()

    def __init__(self, db: LocalDatabase) -> None:
        super().__init__()
        self.db = db
        self.config = _DummyConfig()
        self.theme = "light"
        self.meeting_state = "idle"
        self.is_meeting_recording = False
        self._active_meeting_id: Optional[int] = None
        self._active_meeting_title: str = ""
        self._finalizing_jobs: set[int] = set()
        self._shutting_down = False
        self.intelligence = MeetingIntelligenceEngine(db, llm_engine=None)
        self.active_processing_info: Dict[str, Any] = {
            "meeting_id": None,
            "meeting_title": "",
            "stage_num": 0,
            "stage_total": 5,
            "raw_message": "",
            "started_ts": 0.0,
            "queued_count": 0,
            "active": False,
        }

    def can_use_ask_vox_feature(self):
        return True, "ok", ""

    def stop_ask_vox_stream(self) -> None:
        pass

    def stop_meeting_recording(self) -> None:
        pass

    def start_meeting_recording(self, title: str = "") -> None:
        pass

    def query_meeting_memory(self, question: str, meeting_id: Optional[int] = None, **kwargs: Any) -> Dict[str, Any]:
        return self.intelligence.query(
            question,
            meeting_id=meeting_id,
            meeting_ids=kwargs.get("meeting_ids"),
            local_user_name="Milind Krishna Dwivedi",
        )


# ------------------------------------------------------------------
# 1. Helper & Text Humanization Guarantees
# ------------------------------------------------------------------
def test_humanize_processing_stage_strips_model_jargon() -> None:
    s1 = humanize_processing_stage_message(
        "Stage 2/5: Running neural speaker diarization (PyAnnote + WeSpeaker)...", 2, 5
    )
    assert "PyAnnote" not in s1 and "WeSpeaker" not in s1
    assert "speaker" in s1.lower()

    s2 = humanize_processing_stage_message(
        "Stage 2/5: Transcribing full English meeting audio (Cohere Transcribe 2B INT8)...", 2, 5
    )
    assert "Cohere" not in s2 and "INT8" not in s2
    assert "transcrib" in s2.lower()

    s4 = humanize_processing_stage_message(
        "Stage 4/5: Extracting meeting insights & verifying evidence (Qwen3.5-4B)...", 4, 5
    )
    assert "Qwen" not in s4
    assert "summary" in s4.lower() or "action" in s4.lower()


def test_humanize_meeting_id_references_replaces_db_keys() -> None:
    raw = "Regarding Meeting #300, #299, or #297, here are the notes."
    tmap = {300: "Lali Cut Ticket & Article Coding", 299: "JS Group Sync", 297: "Weekly WFX Design Review"}
    out = humanize_meeting_id_references(raw, tmap)
    assert "#300" not in out
    assert "#299" not in out
    assert "#297" not in out
    assert "Lali Cut Ticket & Article Coding" in out
    assert "JS Group Sync" in out
    assert "Weekly WFX Design Review" in out


def test_format_short_human_date() -> None:
    assert format_short_human_date("2026-12-03 14:30:00", include_year=False) == "Dec 3"
    assert format_short_human_date("2026-12-03 14:30:00", include_year=True) == "Dec 3, 2026"


# ------------------------------------------------------------------
# 2. Warm Conversational Ask VOX & Zero DB ID Leaks
# ------------------------------------------------------------------
def test_ask_vox_warm_greeting_uses_first_name_and_real_titles_zero_ids(tmp_path: Path) -> None:
    db, mids = _seed_sample_db(tmp_path)
    eng = MeetingIntelligenceEngine(db, llm_engine=None)

    res = eng.query("hi", meeting_ids=mids, local_user_name="Milind Krishna Dwivedi")
    ans = res["answer"]
    assert "Milind" in ans
    assert "Milind Krishna Dwivedi" not in ans
    assert "does not contain a request" not in ans.lower()
    assert not re.search(r"Meeting\s*#\d+|#\d{2,}", ans), f"Leaked raw DB ID in greeting reply: {ans}"
    assert "Lali Cut Ticket & Article Coding" in ans
    assert "JS Group Sync" in ans
    assert res.get("suggestions"), "Expected helpful clickable follow-up suggestions"

    # Verify streaming path also gives warm instant greeting without lecturing
    streamed: List[str] = []
    sres = eng.query_stream(
        "hello!",
        meeting_ids=mids,
        on_token=streamed.append,
        local_user_name="Milind Krishna Dwivedi",
    )
    assert "Milind" in sres["answer"]
    assert "".join(streamed) == sres["answer"]
    assert not re.search(r"Meeting\s*#\d+", sres["answer"])


def test_structured_context_and_llm_prompt_never_expose_meeting_hash_ids(tmp_path: Path) -> None:
    db, mids = _seed_sample_db(tmp_path)
    eng = MeetingIntelligenceEngine(db, llm_engine=None)

    all_m = db.list_meetings(limit=20)
    ctx = eng._build_structured_context_for_scope(
        target_meeting_id=None,
        scoped_meeting=None,
        all_meetings=all_m,
        allowed_ids=set(mids),
        local_user_name="Milind Krishna Dwivedi",
    )
    assert not re.search(r"Meeting\s*#\d+", ctx), f"DB ID leaked into LLM structured context:\n{ctx}"
    assert "Lali Cut Ticket & Article Coding" in ctx

    # Grounding verifier must scrub any stray Meeting #ID produced by an LLM
    tmap = {mids[0]: "Lali Cut Ticket & Article Coding", mids[1]: "JS Group Sync"}
    scrubbed, _meta = eng._verify_ask_answer_grounding(
        f"In Meeting #{mids[0]} and #{mids[1]}, the team agreed on the layout.",
        [],
        "summary",
        meeting_title_map=tmap,
    )
    assert f"#{mids[0]}" not in scrubbed
    assert f"#{mids[1]}" not in scrubbed
    assert "Lali Cut Ticket & Article Coding" in scrubbed
    assert "JS Group Sync" in scrubbed

    # LLM prompt builder uses warm first name and explicitly forbids raw Meeting #IDs
    msgs = LocalLLMEngine._build_ask_messages(
        question="What did we decide?",
        citations=[{"meeting_title": "Lali Cut Ticket", "created_at": "2026-12-03 14:30:00", "speaker": "You (Mic)", "text": "Keep Article heading."}],
        local_user_name="Milind Krishna Dwivedi",
    )
    sys_prompt = msgs[0]["content"]
    assert "Milind" in sys_prompt
    assert "NEVER EXPOSE DATABASE IDs" in sys_prompt


# ------------------------------------------------------------------
# 3. Per-Meeting vs. Global Processing Differentiation in NotetakerPage
# ------------------------------------------------------------------
def test_per_meeting_processing_differentiation_and_navigation(qtbot, tmp_path: Path) -> None:
    db, mids = _seed_sample_db(tmp_path)
    m1, m2, _ = mids
    ctrl = _DummyController(db)
    page = NotetakerPage(ctrl)
    qtbot.addWidget(page)
    page.resize(1380, 820)
    page.show()

    # Select Meeting 1 and emit Stage 2/5 progress for Meeting 1
    page.select_meeting(m1)
    ctrl.active_processing_info = {
        "meeting_id": m1,
        "meeting_title": "Lali Cut Ticket & Article Coding",
        "stage_num": 2,
        "stage_total": 5,
        "raw_message": "Stage 2/5: Running neural speaker diarization (PyAnnote + WeSpeaker)...",
        "started_ts": 0.0,
        "queued_count": 0,
        "active": True,
    }
    page._on_meeting_processing_progress(
        m1,
        "Lali Cut Ticket & Article Coding",
        "Stage 2/5: Running neural speaker diarization (PyAnnote + WeSpeaker)...",
        2,
        5,
    )

    # 1. Global recording banner MUST stay hidden (not a vague global top bar!)
    assert not page.rec_banner.isVisible()
    # 2. In-meeting processing bar inside action_card MUST be visible for owning Meeting 1
    assert page.meeting_proc_bar.isVisible()
    assert "PyAnnote" not in page.lbl_proc_stage.text()
    assert "Step 2 of 5" in page.lbl_proc_stage.text()
    # 3. Top clickable background pill MUST be hidden while already viewing Meeting 1
    assert not page.btn_bg_processing_pill.isVisible()
    # 4. Start Notetaker stays usable (not locked as 'Finalizing...')
    assert page.btn_start_adhoc.text() == "Start Notetaker"

    # 5. Left library row for Meeting 1 MUST carry 'Step 2/5' tonal status pill; Meeting 2 MUST NOT
    pills_by_id: Dict[int, str] = {}
    for i in range(page.meetings_list.count()):
        it = page.meetings_list.item(i)
        mid_row = int(it.data(0x0100))  # Qt.ItemDataRole.UserRole
        meta = it.data(VoxMeetingListDelegate.ROLE_META) or {}
        pills_by_id[mid_row] = str(meta.get("status_pill") or "")
    assert pills_by_id.get(m1) == "Step 2/5"
    assert pills_by_id.get(m2) == ""

    # 6. Switch to Meeting 2 -> inline strip hides, top background pill appears naming Meeting 1 (with && escaped)!
    page.select_meeting(m2)
    assert not page.meeting_proc_bar.isVisible()
    assert page.btn_bg_processing_pill.isVisible()
    assert "Lali Cut Ticket" in page.btn_bg_processing_pill.text()
    assert "&&" in page.btn_bg_processing_pill.text()
    assert "2/5" in page.btn_bg_processing_pill.text()
    # Left library selection MUST sync to Meeting 2
    cur_item = page.meetings_list.currentItem()
    assert cur_item is not None and int(cur_item.data(0x0100)) == m2

    # 7. Clicking the top background pill jumps straight back to Meeting 1 and syncs left list selection!
    page.btn_bg_processing_pill.click()
    assert page._selected_meeting_id == m1
    cur_item_after = page.meetings_list.currentItem()
    assert cur_item_after is not None and int(cur_item_after.data(0x0100)) == m1
    assert page.meeting_proc_bar.isVisible()
    assert not page.btn_bg_processing_pill.isVisible()

    # 8. Switching to Overall Intelligence shows the background pill again
    page.set_workspace_context("overall")
    assert page.btn_bg_processing_pill.isVisible()
    assert "Lali Cut Ticket" in page.btn_bg_processing_pill.text()

    # 9. Processing finishes -> both indicators clear cleanly
    ctrl.active_processing_info["active"] = False
    ctrl.active_processing_info["meeting_id"] = None
    ctrl.active_processing_info["stage_num"] = 0
    page._on_meeting_processing_progress(m1, "Lali Cut Ticket & Article Coding", "Ready", 0, 5)
    assert not page.btn_bg_processing_pill.isVisible()
    assert not page.meeting_proc_bar.isVisible()

    page.teardown()


# ------------------------------------------------------------------
# 4. Overall Meeting Intelligence & Ask VOX 2026 UI Polish
# ------------------------------------------------------------------
def test_overall_intelligence_info_icon_flat_combos_and_clickable_kpis(qtbot, tmp_path: Path) -> None:
    db, _ = _seed_sample_db(tmp_path)
    ov = VoxOverallIntelligenceView(db=db, theme="light")
    qtbot.addWidget(ov)
    ov.resize(920, 720)
    ov.show()
    ov.refresh_data()

    # Permanent subtitle is hidden; hover/click (i) icon sits beside the title
    assert isinstance(ov.btn_info, VoxInfoTooltipButton)
    assert ov.btn_info.isVisible()
    assert "Cross-meeting discovery" in ov.btn_info.toolTip()
    assert not ov.lbl_subtitle.isVisible()

    # All 5 dropdowns are Material 3 VoxFlatComboBox (zero Win95 bevels)
    for cb in (ov.combo_date, ov.combo_folder, ov.combo_platform, ov.combo_cmp_a, ov.combo_cmp_b):
        assert isinstance(cb, VoxFlatComboBox)

    # Reset button auto-hides when no filters are active, shows when a filter is set
    assert not ov.btn_reset_filters.isVisible()
    ov.combo_date.setCurrentIndex(1)  # Today
    assert ov.btn_reset_filters.isVisible()
    ov.reset_filters()
    assert not ov.btn_reset_filters.isVisible()

    # Clicking KPI cards jumps cleanly to matching subviews
    ov._kpi_cards["actions"][0].clicked.emit()
    assert ov.stack.currentIndex() == 1
    ov._kpi_cards["decisions"][0].clicked.emit()
    assert ov.stack.currentIndex() == 2
    ov._kpi_cards["knowledge"][0].clicked.emit()
    assert ov.stack.currentIndex() == 3


def test_ask_vox_panel_flat_combo_info_badge_and_followup_chips(qtbot, tmp_path: Path) -> None:
    db, mids = _seed_sample_db(tmp_path)
    ctrl = _DummyController(db)
    page = NotetakerPage(ctrl)
    qtbot.addWidget(page)
    page.resize(1360, 820)
    page.show()

    panel: VoxAskPanel = page.ask_panel
    assert isinstance(panel.combo_scope, VoxFlatComboBox)
    assert isinstance(panel.btn_info, VoxInfoTooltipButton)
    assert panel.btn_info.isVisible()

    # Switch scope to Last 3 Meetings -> redundant clipped 'Scoped to last 3 mee' is GONE,
    # while tooltip lists actual human meeting titles!
    idx_l3 = panel.combo_scope.findData("last_3")
    assert idx_l3 >= 0
    panel.combo_scope.setCurrentIndex(idx_l3)
    assert panel.lbl_scope_context.text() == ""
    assert not panel.lbl_scope_context.isVisible()
    assert "Lali Cut Ticket & Article Coding" in panel.combo_scope.toolTip()

    # Verify follow-up chips appear on finalized assistant reply and emit click
    msg = AskChatMessage(
        role="assistant",
        content="Hey Milind! Here are your recent meetings.",
        state=AskMessageState.COMPLETED,
        suggestions=["Summarize my last 3 meetings", "List my open action items"],
    )
    w = panel.conversation_view.append_message(msg, animate=False, scroll=True)
    assert len(w._followup_btns) == 2
    assert w._followup_btns[0].text() == "Summarize my last 3 meetings"

    clicked_prompts: List[str] = []
    panel.conversation_view.follow_up_clicked.connect(clicked_prompts.append)
    w._followup_btns[0].click()
    assert clicked_prompts == ["Summarize my last 3 meetings"]

    # Clearing messages must immediately detach/hide old widgets (zero ghost overlap on empty state!)
    panel.conversation_view.clear_messages()
    assert w.parent() is None
    assert not w.isVisible()
    assert panel.conversation_view.empty_state.isVisible()

    page.teardown()
