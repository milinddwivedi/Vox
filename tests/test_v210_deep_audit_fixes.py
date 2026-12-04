"""
Regression tests for VOX v2.10.0 Deep System Audit fixes across all 6 subsystem tracks.

Verifies genuine root-cause fixes for:
- Track 1: Core, Dictation, Hotkeys, Audio DSP & Win32
- Track 2: Call Detection, Screen/Meeting Capture, Mute Guard & Annotation
- Track 3: ASR, Streaming Transcriber, Diarization & Verifier
- Track 4: Local LLM, Meeting Intelligence, RAG, Knowledge Store & MCP Security
- Track 5: SQLite Transactions, Exporters, Auth/DPAPI/Ed25519 Security, ICS Sync & Packaging
- Track 6: UI Timers, Threading, Scratchpad, Calendar Scroll Stability & Keyboard Access
"""

from __future__ import annotations

import base64
from datetime import datetime, timedelta, timezone
import json
import os
from pathlib import Path
import sqlite3
import tempfile
import unittest

import numpy as np
import pytest


# ---------------------------------------------------------------------------
# Track 1: Core, Dictation, Hotkeys, Audio & Vocabulary
# ---------------------------------------------------------------------------
def test_track1_hotkey_unknown_token_rejected():
    from voxlocal.win32.hotkeys import parse_hotkey_string

    assert parse_hotkey_string("ctrl+supermagicinvalidkey") == set()
    valid = parse_hotkey_string("ctrl+win")
    assert valid and len(valid) == 2


def test_track1_audio_nan_inf_sanitization():
    from voxlocal.audio.devices import normalize_speech_audio

    bad = np.array([0.1, np.nan, np.inf, -np.inf, -0.2], dtype=np.float32)
    out = normalize_speech_audio(bad)
    assert np.all(np.isfinite(out))


def test_track1_dictation_processor_preserves_hawaii_and_escapes_html():
    from voxlocal.engine.dictation_processor import DictationProcessor

    proc = DictationProcessor()
    out = proc.process_text("Welcome to Hawaii and <script>alert(1)</script>")
    assert "Hawaii" in out.formatted_text
    assert "<script>" not in out.annotated_html
    assert "&lt;script&gt;" in out.annotated_html


def test_track1_vocabulary_word_boundary_and_backslash_safe():
    from voxlocal.core.vocabulary_manager import VocabularyManager

    vm = VocabularyManager(db=None)
    vm.add_term("c plus plus", r"C++\1")
    res = vm.normalize_text("We use c plus plus daily.")
    assert r"C++\1" in res


# ---------------------------------------------------------------------------
# Track 2: Call Detection, Mute Guard & Capture Safety
# ---------------------------------------------------------------------------
def test_track2_mute_guard_does_not_false_mute_participant_unmute():
    from voxlocal.audio.meeting_mute_guard import _MUTED_BUTTON_PATTERNS, _UNMUTED_BUTTON_PATTERNS

    # "Unmute John Smith" is a remote participant control, NOT self mic mute
    assert not any(p.search("Unmute John Smith") for p in _MUTED_BUTTON_PATTERNS)
    assert not any(p.search("Mute John Smith") for p in _UNMUTED_BUTTON_PATTERNS)
    # Self controls still classify accurately
    assert any(p.search("Unmute") for p in _MUTED_BUTTON_PATTERNS)
    assert any(p.search("Mute microphone") for p in _UNMUTED_BUTTON_PATTERNS)


def test_track2_browser_tab_capture_bridge_slug_and_no_deadlock():
    from voxlocal.video.meeting_capture import LocalBrowserTabCaptureBridge
    import io
    from PIL import Image

    buf = io.BytesIO()
    Image.new("RGB", (16, 16), (10, 20, 30)).save(buf, format="JPEG")
    b64_img = base64.b64encode(buf.getvalue()).decode("ascii")
    bridge = LocalBrowserTabCaptureBridge()
    bridge.ingest_encoded_frame(
        1,
        b64_img,
        width=16,
        height=16,
        title="Sprint Sync",
        url="https://meet.google.com/abc-defg-hij",
    )
    assert bridge._active_tabs[1]["meeting_slug"] == "abc-defg-hij"
    frame = bridge.get_latest_frame(meeting_slug="abc-defg-hij")
    assert frame is not None
    bridge.stop()


# ---------------------------------------------------------------------------
# Track 3: ASR, Diarization & Cosine Guard
# ---------------------------------------------------------------------------
def test_track3_speaker_cosine_distance_guards_nan_and_shape():
    from voxlocal.engine.transcriber import speaker_cosine_distance

    a = np.array([1.0, 0.0, np.nan], dtype=np.float32)
    b = np.array([1.0, 0.0, 0.0], dtype=np.float32)
    assert speaker_cosine_distance(a, b) == 1.0
    assert speaker_cosine_distance(np.array([1.0, 0.0]), np.array([1.0, 0.0, 0.0])) == 1.0


def test_track3_meeting_glossary_handles_regex_backrefs():
    from voxlocal.engine.meeting_asr_pipeline import apply_meeting_glossary

    _raw, norm_txt = apply_meeting_glossary(
        "Check wfx today",
        vocabulary=[{"spoken_phrase": "wfx", "replacement": r"WFX\1_Release"}],
    )
    assert r"WFX\1_Release" in norm_txt


# ---------------------------------------------------------------------------
# Track 4: Local LLM, Intelligence, Verifier & MCP Fail-Closed Security
# ---------------------------------------------------------------------------
def test_track4_strip_think_blocks_handles_unclosed_and_multiline():
    from voxlocal.engine.llama_server_engine import _strip_think_blocks

    assert _strip_think_blocks("<think>secret chain\nof thought</think>Final answer.") == "Final answer."
    assert _strip_think_blocks("Prefix <think>unclosed reasoning...") == "Prefix"


def test_track4_meeting_minutes_pipeline_has_db_attr_and_hhmmss_match():
    from voxlocal.engine.meeting_intelligence import MeetingMinutesPipeline

    pipe = MeetingMinutesPipeline()
    assert pipe.db is None
    ev = [
        {"start": 10.0, "speaker": "Alice", "text": "Intro"},
        {"start": 3920.0, "speaker": "Bob", "text": "Late decision"},
    ]
    ts, spk = MeetingMinutesPipeline._match_timestamp(ev, time_str="01:05:20")
    assert ts == 3920.0 and spk == "Bob"


def test_track4_verifier_match_segment_returns_neg1_and_ambiguous_due_is_none():
    from voxlocal.engine.intelligence_verifier import _match_segment
    from voxlocal.engine.meeting_intelligence import resolve_relative_due_date

    segs = [{"start": 5.0, "speaker": "Alice", "text": "Deploy the Postgres migration"}]
    idx, _ts, _spk, _qt = _match_segment(segs, "completely unrelated unicorn phrase")
    assert idx == -1
    rel = resolve_relative_due_date("in a couple of weeks", meeting_timestamp="2026-12-04 10:00:00")
    assert rel["resolution_status"] == "ambiguous"
    assert rel["resolved_date"] is None


def test_track4_mcp_server_fails_closed_without_bearer_token(tmp_path):
    from voxlocal.extensions.mcp_server import VoxMcpServer
    from voxlocal.storage.database import LocalDatabase

    db = LocalDatabase(str(tmp_path / "mcp.db"))
    try:
        srv = VoxMcpServer(db)
        # Missing auth_header must fail closed with -32001
        res_no_auth = srv.handle_jsonrpc({"jsonrpc": "2.0", "id": 1, "method": "tools/list"})
        assert res_no_auth["error"]["code"] == -32001
        # Wrong token fails closed
        res_bad = srv.handle_jsonrpc(
            {"jsonrpc": "2.0", "id": 2, "method": "tools/list"},
            auth_header="Bearer wrong-token",
        )
        assert res_bad["error"]["code"] == -32001
        # Valid session token succeeds
        res_ok = srv.handle_jsonrpc(
            {"jsonrpc": "2.0", "id": 3, "method": "tools/list"},
            auth_header=f"Bearer {srv.session_token}",
        )
        assert "result" in res_ok and len(res_ok["result"]["tools"]) == 4
    finally:
        db.close()


# ---------------------------------------------------------------------------
# Track 5: SQLite Transactions, Exporter, Auth/DPAPI/Ed25519 & ICS
# ---------------------------------------------------------------------------
def test_track5_db_nested_read_does_not_rollback_outer_write(tmp_path):
    from voxlocal.storage.database import LocalDatabase

    db = LocalDatabase(str(tmp_path / "nest.db"))
    try:
        with db._connect() as conn:
            conn.execute("INSERT INTO app_meta (key, value) VALUES ('nest_test', 'alive')")
            # Nested read on the same thread must NOT roll back the uncommitted outer write!
            with db._read_connect() as rconn:
                rconn.execute("SELECT 1").fetchone()
            conn.commit()
        with db._read_connect() as rconn:
            row = rconn.execute("SELECT value FROM app_meta WHERE key='nest_test'").fetchone()
            assert row is not None and row[0] == "alive"
    finally:
        db.close()


def test_track5_db_delete_superseded_decision_and_clear_meetings(tmp_path):
    from voxlocal.storage.database import LocalDatabase

    db = LocalDatabase(str(tmp_path / "fk.db"))
    try:
        mid = db.create_meeting(title="FK Stress Test")
        d1 = db.add_decision(mid, "Initial decision", status="confirmed")
        d2 = db.add_decision(mid, "Revised decision", status="confirmed")
        with db._connect() as conn:
            conn.execute("UPDATE decisions SET supersedes_id = ? WHERE id = ?", (d1, d2))
            conn.commit()
        # Deleting d1 must cleanly NULL out d2.supersedes_id instead of FK error
        assert db.delete_decision(d1) is True
        # Re-link another superseded pair and wipe all meetings cleanly
        d3 = db.add_decision(mid, "Third decision", status="confirmed")
        with db._connect() as conn:
            conn.execute("UPDATE decisions SET supersedes_id = ? WHERE id = ?", (d2, d3))
            conn.commit()
        removed = db.clear_data_categories(["meetings"])
        assert removed["meetings"] == 1
        assert db.list_meetings() == []
    finally:
        db.close()


def test_track5_exporter_json_malformed_and_pdf_escapes_prio(tmp_path):
    from voxlocal.storage.exporter import TranscriptExporter

    meeting = {
        "id": 1,
        "title": "Export Safety & <Tags>",
        "created_at": "2026-12-04 10:00:00",
        "topics_json": "[broken json",
        "key_points_json": "[also broken",
        "summary": "Executive summary text.",
        "action_items": [
            {"description": "Verify <XML> escaping", "owner": "Alice", "due_date": "Fri", "priority": "P0 <Urgent & High>"}
        ],
    }
    js_out = TranscriptExporter.to_json(meeting)
    parsed = json.loads(js_out)
    assert parsed["topics"] == []
    pdf_path = tmp_path / "safe_export.pdf"
    out_path = TranscriptExporter.to_pdf(meeting, target_path=pdf_path)
    assert out_path.is_file() and out_path.stat().st_size > 500


def test_track5_dpapi_refuses_forged_base64_on_windows():
    from voxlocal.calendar.auth_service import dpapi_decrypt, dpapi_encrypt

    secret = b'{"is_pro": true}'
    sealed = dpapi_encrypt(secret)
    assert dpapi_decrypt(sealed) == secret
    if os.name == "nt":
        forged_b64 = base64.b64encode(secret)
        assert dpapi_decrypt(forged_b64) == b""


def test_track5_ed25519_rejects_invalid_off_curve_point():
    from voxlocal.core.ed25519_rfc8032 import _decodepoint, q

    # y = q (out of field range) must raise ValueError
    with pytest.raises(ValueError):
        _decodepoint(q.to_bytes(32, "little"))
    # Non-canonical negative zero (y=1, sign bit=1) must raise ValueError
    bad_zero = bytearray(32)
    bad_zero[0] = 1
    bad_zero[31] = 0x80
    with pytest.raises(ValueError):
        _decodepoint(bytes(bad_zero))


def test_track5_desktop_auth_payload_without_avatar_no_unbound_local(tmp_path):
    from voxlocal.auth.desktop_auth import DesktopAuthBroker

    broker = DesktopAuthBroker(vault_path=tmp_path / "auth.vault")
    try:
        ok, msg, prof = broker.complete_login_from_payload({
            "user_id": "u_test_1",
            "email": "user@example.com",
            "name": "Test User",
            "access_token": "header.payload.sig",
        })
        assert ok is True, msg
        assert prof is not None and prof.email == "user@example.com"
    finally:
        broker.stop_background_sync_listener()


def test_track5_ics_quoted_tzid_colon_and_date_until():
    from voxlocal.calendar.ics_provider import parse_ics_events

    ics = "\r\n".join([
        "BEGIN:VCALENDAR",
        "VERSION:2.0",
        "X-WR-CALNAME:Test",
        "BEGIN:VEVENT",
        "UID:quoted-tz-1",
        "SUMMARY:IST Standup",
        'DTSTART;TZID="(UTC+05:30) Chennai, Kolkata, Mumbai, New Delhi":20261204T100000',
        'DTEND;TZID="(UTC+05:30) Chennai, Kolkata, Mumbai, New Delhi":20261204T103000',
        "RRULE:FREQ=DAILY;UNTIL=20261206",
        "END:VEVENT",
        "END:VCALENDAR",
    ])
    start = datetime(2026, 12, 3, 0, 0, tzinfo=timezone.utc)
    end = datetime(2026, 12, 10, 0, 0, tzinfo=timezone.utc)
    _name, events = parse_ics_events(ics, start, end)
    # Dec 4, Dec 5, Dec 6 inclusive (UNTIL=20261206 covers full Dec 6 day)
    assert len(events) == 3
    # 10:00 IST == 04:30 UTC
    assert events[0].start_time.astimezone(timezone.utc).hour == 4
    assert events[0].start_time.astimezone(timezone.utc).minute == 30


# ---------------------------------------------------------------------------
# Track 6: UI Components & Accessibility
# ---------------------------------------------------------------------------
def test_track6_button_enter_release_without_press_does_not_click():
    from PyQt6.QtCore import Qt
    from PyQt6.QtGui import QKeyEvent
    from PyQt6.QtWidgets import QApplication, QPushButton
    import voxlocal.ui.components  # noqa: F401 - installs accessible key handlers

    app = QApplication.instance() or QApplication([])
    btn = QPushButton("OK")
    clicks = []
    btn.clicked.connect(lambda: clicks.append(1))
    # Stray KeyRelease (e.g. from closing a modal dialog) must NOT trigger click()
    rel = QKeyEvent(QKeyEvent.Type.KeyRelease, Qt.Key.Key_Return, Qt.KeyboardModifier.NoModifier)
    btn.keyReleaseEvent(rel)
    assert clicks == []
    # Proper Press + Release on this button DOES click
    prs = QKeyEvent(QKeyEvent.Type.KeyPress, Qt.Key.Key_Return, Qt.KeyboardModifier.NoModifier)
    btn.keyPressEvent(prs)
    btn.keyReleaseEvent(rel)
    assert clicks == [1]
    btn.deleteLater()
    app.processEvents()
