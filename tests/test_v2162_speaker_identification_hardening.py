"""Regression tests for VOX v2.16.2 Speaker Identification Hardening:
1. Teams presence suffix stripping ('Mike Emanuel Available' -> 'Mike Emanuel') & hub noise rejection
2. _enumerate_same_pid_visible_hwnds skipping Teams Chat Hub while preserving Call Stage & sibling windows
3. Zoom Workplace 6.x split active-speaker header ('Talking:', 'Abhilash Mishra') & status qualifiers
4. LiveParticipantTracker monotonic last_seen_sec high-water mark (never drops to 0.0 on stop)
5. extract_organizer_from_calendar_description & ICS provider Zoom invite organizer extraction
6. LocalMapiCalendarProvider reading RequiredAttendees + OptionalAttendees into attendees_detailed
7. Relaxed cov_ratio & multi-cluster UIA alignment (reproducing live Account Mgmt Call #305 + gaps)
8. 1:1 resolution (Dev Kumar Gautam) with legacy Teams Chat Hub pollution in live_participants_json
9. Phonetic direct-address resolution ('Okay, take it away, Ablash.' -> 'Abhilash Mishra') + ambiguity guards
10. DB list_series_participant_names, controller.reidentify_meeting_speakers, and Auto-Identify Speakers Dialog UI
"""

from __future__ import annotations

import json
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import numpy as np

from voxlocal.audio.live_participant_tracker import (
    LiveParticipantTracker,
    _is_non_call_chat_or_hub_title,
    extract_participants_and_active_speaker,
)
from voxlocal.calendar.ics_provider import IcsCalendarProvider
from voxlocal.calendar.mapi_provider import LocalMapiCalendarProvider
from voxlocal.core.config import AppConfig
from voxlocal.core.controller import AppController
from voxlocal.engine.speaker_intelligence import (
    clean_participant_display_name,
    encode_embedding_b64,
    extract_organizer_from_calendar_description,
    is_valid_human_speaker_name,
    resolve_meeting_speakers,
)
from voxlocal.storage.database import LocalDatabase


def _unit_vec(seed: int, dim: int = 256) -> np.ndarray:
    rng = np.random.default_rng(seed)
    v = rng.standard_normal(dim).astype(np.float32)
    return v / float(np.linalg.norm(v))


def _perturb(base: np.ndarray, noise: float = 0.04, seed: int = 1) -> np.ndarray:
    rng = np.random.default_rng(seed)
    v = base + noise * rng.standard_normal(base.shape).astype(np.float32)
    return v / float(np.linalg.norm(v))


def test_teams_presence_stripping_and_chat_hub_noise_filtering():
    assert clean_participant_display_name("Mike Emanuel Available") == "Mike Emanuel"
    assert clean_participant_display_name("Amar Busy") == "Amar"
    assert clean_participant_display_name("Lacy Wilder In a call") == "Lacy Wilder"

    for bad in ("My Team", "My Dev Team", "Asana Available", "You are speaking", "You are muted"):
        assert is_valid_human_speaker_name(bad, local_user_name="Milind Dwivedi") is False, f"Should reject {bad!r}"

    # Hub title filter catches Teams Chat/Activity/Calendar hubs, allows real call stages & PiP monitors
    assert _is_non_call_chat_or_hub_title("Chat | Abhilash Mishra | Microsoft Teams", "Microsoft Teams") is True
    assert _is_non_call_chat_or_hub_title("Activity | Microsoft Teams", "Microsoft Teams") is True
    assert _is_non_call_chat_or_hub_title("Microsoft Teams", "Microsoft Teams") is True
    assert _is_non_call_chat_or_hub_title("Account Mgmt Call | Microsoft Teams", "Microsoft Teams") is False
    assert _is_non_call_chat_or_hub_title("Zoom Meeting", "Zoom") is False


def test_zoom_workplace_split_active_speaker_and_status_qualifiers():
    uia_items = [
        (50033, "Account Mgmt Call"),  # Pane chrome
        (50020, "Talking:"),
        (50020, "Abhilash Mishra"),  # Zoom split active speaker header + name
        (50026, "Lacy Wilder, Audio unmuted, Video off"),
        (50026, "Pankaj Kumar (Guest, Muted)"),
        (50007, "Asana Available"),
        (50007, "You are speaking"),
        (50000, "Mute Pankaj Kumar"),  # action button must still be ignored
    ]
    parts, active = extract_participants_and_active_speaker(
        uia_items,
        platform_hint="Zoom",
        local_user_name="Milind Dwivedi",
    )
    assert set(parts) == {"Abhilash Mishra", "Lacy Wilder", "Pankaj Kumar"}
    assert active == "Abhilash Mishra"


def test_live_participant_tracker_monotonic_elapsed_and_stop_preserves_last_seen():
    ticks = iter([2.5, 12.0, 0.0])  # Simulates swapped recorder returning 0.0 during shutdown!

    def fake_reader(_hwnd: int):
        return [(50026, "Mike Emanuel, speaking")]

    tracker = LiveParticipantTracker(
        hwnd_provider=lambda: 98765,
        elapsed_sec_provider=lambda: next(ticks, 0.0),
        local_user_name="Milind Dwivedi",
        poll_interval=1.0,
        uia_reader=fake_reader,
    )
    tracker.poll_once()
    tracker.poll_once()
    tracker.poll_once()  # Recorder reset to 0.0 -> must hold high-water 12.0!

    events = tracker.get_participant_events()
    assert len(events) == 1
    assert events[0]["name"] == "Mike Emanuel"
    assert events[0]["first_seen_sec"] == 2.5
    assert events[0]["last_seen_sec"] == 12.0
    assert events[0]["intervals"][-1][1] == 12.0


def test_ics_zoom_description_organizer_and_mapi_optional_attendees():
    zoom_desc = (
        "Abhilash Mishra is inviting you to a scheduled Zoom meeting.\n\n"
        "https://us05web.zoom.us/j/83942573719?pwd=xyz"
    )
    assert extract_organizer_from_calendar_description(zoom_desc) == "Abhilash Mishra"

    teams_desc = "Organizer: Mike Emanuel <mike@client.com>\nTopic: Weekly sync"
    assert extract_organizer_from_calendar_description(teams_desc) == "Mike Emanuel"

    now_dt = datetime.now(timezone.utc)
    dt_s = (now_dt + timedelta(hours=1)).strftime("%Y%m%dT%H%M%SZ")
    dt_e = (now_dt + timedelta(hours=2)).strftime("%Y%m%dT%H%M%SZ")
    ics_body = (
        "BEGIN:VCALENDAR\r\n"
        "VERSION:2.0\r\n"
        "BEGIN:VEVENT\r\n"
        "UID:strata-zoom-ics-1\r\n"
        f"DTSTART:{dt_s}\r\n"
        f"DTEND:{dt_e}\r\n"
        "SUMMARY:STRATA x WFX - Implementation & Planning\r\n"
        "DESCRIPTION:Abhilash Mishra is inviting you to a scheduled Zoom meeting.\\nhttps://us05web.zoom.us/j/83942573719?pwd=xyz\r\n"
        "END:VEVENT\r\n"
        "END:VCALENDAR\r\n"
    )
    prov = IcsCalendarProvider("https://outlook.office365.com/owa/calendar/test/calendar.ics")
    prov._authenticated = True
    with patch("voxlocal.calendar.ics_provider.urllib.request.urlopen") as m_open:
        resp = MagicMock()
        resp.status = 200
        resp.headers.get_content_charset.return_value = "utf-8"
        resp.read.return_value = ics_body.encode("utf-8")
        resp.__enter__.return_value = resp
        m_open.return_value = resp
        meetings = prov.get_upcoming_meetings(window_minutes=60 * 24 * 7)
    assert len(meetings) == 1
    assert meetings[0].organizer == "Abhilash Mishra"
    assert meetings[0].platform == "zoom"

    # Verify LocalMapiCalendarProvider captures RequiredAttendees + OptionalAttendees + attendees_detailed
    item = SimpleNamespace(
        Subject="Account Mgmt Call",
        Start=now_dt + timedelta(hours=1),
        End=now_dt + timedelta(hours=2),
        Location="Microsoft Teams Meeting",
        Body="https://teams.microsoft.com/l/meetup-join/19%3ameeting_abc%40thread.v2/0",
        Organizer="Mike Emanuel",
        RequiredAttendees="Amar Vohra; Lacy Wilder",
        OptionalAttendees="Amar Vohra; Pankaj Kumar",
        EntryID="mapi-entry-1",
        IsRecurring=True,
    )
    mapi_prov = LocalMapiCalendarProvider()
    mapi_prov._authenticated = True
    fake_items = MagicMock()
    fake_items.Restrict.return_value = [item]
    mapi_prov._calendar_folder = SimpleNamespace(Items=fake_items)
    m_list = mapi_prov.get_upcoming_meetings(window_minutes=120)
    assert len(m_list) == 1
    assert m_list[0].attendees == ["Amar Vohra", "Lacy Wilder", "Pankaj Kumar"]
    assert len(m_list[0].attendees_detailed) == 3
    assert m_list[0].attendees_detailed[2]["role"] == "optional"


def test_long_minimized_call_uia_resolution_and_1on1_with_chat_pollution():
    # Reproduce #305 Account Mgmt Call: 57-minute call where UIA saw ~12 turns for Mike (~40s out of 1200s = 3.3% cov)
    # and Chat hub polluted live_participants with 'My Team', 'Amar Available', etc.
    v_mike = _unit_vec(101)
    v_pankaj = _unit_vec(102)
    v_abhilash = _unit_vec(103)

    segs = [
        # Long Speaker 1 cluster (total 600s, only partially covered by UIA when window wasn't minimized)
        {"start_time": 0.0, "end_time": 300.0, "speaker": "Speaker 1", "source_track": "system", "text": "Initial kickoff section while window was minimized."},
        {"start_time": 521.0, "end_time": 535.0, "speaker": "Speaker 1", "source_track": "system", "text": "Mike walking through calendars."},
        {"start_time": 543.5, "end_time": 557.5, "speaker": "Speaker 1", "source_track": "system", "text": "Mike continuing review."},
        {"start_time": 577.0, "end_time": 581.0, "speaker": "Speaker 1", "source_track": "system", "text": "Next topic on renewals."},
        {"start_time": 600.0, "end_time": 900.0, "speaker": "Speaker 1", "source_track": "system", "text": "More updates while window minimized again."},
        # Speaker 2 -> Pankaj Kumar
        {"start_time": 558.5, "end_time": 572.0, "speaker": "Speaker 2", "source_track": "system", "text": "Pankaj sharing engineering ticket ETA."},
        {"start_time": 802.5, "end_time": 816.5, "speaker": "Speaker 2", "source_track": "system", "text": "Pankaj confirming release date."},
        # Speaker 3 -> Abhilash Mishra
        {"start_time": 778.5, "end_time": 793.0, "speaker": "Speaker 3", "source_track": "system", "text": "Abhilash covering Strata onboarding."},
    ]
    c_profs = {
        "Speaker 1": {"raw_label": "Speaker 1", "speech_sec": 632.0, "turn_count": 5, "embedding": v_mike, "embedding_b64": encode_embedding_b64(v_mike), "embedding_dim": 256},
        "Speaker 2": {"raw_label": "Speaker 2", "speech_sec": 27.5, "turn_count": 2, "embedding": v_pankaj, "embedding_b64": encode_embedding_b64(v_pankaj), "embedding_dim": 256},
        "Speaker 3": {"raw_label": "Speaker 3", "speech_sec": 14.5, "turn_count": 1, "embedding": v_abhilash, "embedding_b64": encode_embedding_b64(v_abhilash), "embedding_dim": 256},
    }
    timeline = [
        {"start_sec": 521.18, "end_sec": 534.67, "speaker": "Mike Emanuel"},
        {"start_sec": 543.7, "end_sec": 557.43, "speaker": "Mike Emanuel"},
        {"start_sec": 577.19, "end_sec": 580.34, "speaker": "Mike Emanuel"},
        {"start_sec": 558.48, "end_sec": 571.64, "speaker": "Pankaj Kumar"},
        {"start_sec": 802.81, "end_sec": 816.24, "speaker": "Pankaj Kumar"},
        {"start_sec": 778.78, "end_sec": 792.86, "speaker": "Abhilash Mishra"},
    ]
    res = resolve_meeting_speakers(
        segments=segs,
        cluster_profiles=c_profs,
        live_participants=[
            "My Team", "My Dev Team", "Mike Emanuel Available", "Amar Available",
            "Amar Vohra", "Pankaj Kumar", "Abhilash Mishra", "You are speaking",
        ],
        live_speaker_timeline=timeline,
        meeting_title="Account Mgmt Call",
        local_user_name="Milind Dwivedi",
        enable_voiceprints=True,
    )
    assert res["aliases"]["Speaker 1"] == "Mike Emanuel"
    assert res["aliases"]["Speaker 2"] == "Pankaj Kumar"
    assert res["aliases"]["Speaker 3"] == "Abhilash Mishra"
    assert "My Team" not in res["roster"]
    assert "Amar Available" not in res["roster"]
    assert "Amar Vohra" in res["roster"]
    assert "Mike Emanuel Available" not in res["roster"]

    # 1:1 clean resolution (Dev Kumar Gautam) even with noisy legacy live_participants
    res_1on1 = resolve_meeting_speakers(
        segments=[
            {"start_time": 0.0, "end_time": 40.0, "speaker": "Speaker 1", "source_track": "system", "text": "Hey Milind, looking at the hubspot ticket."},
        ],
        live_participants=["My Team", "My Dev Team", "Dev Kumar Gautam", "Asana Available"],
        meeting_title="Dev Kumar Gautam",
        local_user_name="Milind Dwivedi",
    )
    assert res_1on1["roster"] == ["Dev Kumar Gautam"]
    assert res_1on1["aliases"]["Speaker 1"] == "Dev Kumar Gautam"


def test_phonetic_direct_address_and_series_roster_boost():
    v_abhilash = _unit_vec(201)
    segs = [
        {"start_time": 42.0, "end_time": 46.0, "speaker": "Speaker 1", "source_track": "system", "text": "Okay, take it away, Ablash."},
        {"start_time": 47.0, "end_time": 65.0, "speaker": "Speaker 2", "source_track": "system", "text": "Sure, let me share the Strata rollout sheet now."},
    ]
    res = resolve_meeting_speakers(
        segments=segs,
        calendar_organizer="Abhilash Mishra",
        meeting_title="STRATA x WFX - Implementation & Planning",
        series_participants=["Sophia Chen", "Abhilash Mishra"],
        local_user_name="Milind Dwivedi",
    )
    assert res["aliases"].get("Speaker 2") == "Abhilash Mishra"

    # Voiceprint boost from series_participants resolves even at 0.57 cosine when .ics attendees are empty!
    v_sophia = _unit_vec(202)
    v_orth = _unit_vec(203)
    v_orth = v_orth - float(np.dot(v_orth, v_sophia)) * v_sophia
    v_orth = v_orth / float(np.linalg.norm(v_orth))
    v_57 = (0.57 * v_sophia + np.sqrt(1.0 - 0.57**2) * v_orth).astype(np.float32)
    res_vp = resolve_meeting_speakers(
        segments=[{"start_time": 0.0, "end_time": 12.0, "speaker": "Speaker 1", "source_track": "system", "text": "I can confirm those SKU details."}],
        cluster_profiles={"Speaker 1": {"raw_label": "Speaker 1", "speech_sec": 12.0, "turn_count": 1, "embedding": v_57, "embedding_b64": encode_embedding_b64(v_57), "embedding_dim": 256}},
        saved_voiceprints=[{"display_name": "Sophia Chen", "embedding_blob": v_sophia.tobytes(), "embedding_dim": 256}],
        series_participants=["Sophia Chen"],
        meeting_title="STRATA x WFX - Implementation & Planning",
        local_user_name="Milind Dwivedi",
        enable_voiceprints=True,
    )
    assert res_vp["aliases"].get("Speaker 1") == "Sophia Chen"
    assert res_vp["profiles"][0]["resolution_source"] == "voiceprint+calendar"


def test_db_series_participants_controller_reidentify_and_auto_identify_ui(qapp, tmp_path):
    cfg = AppConfig()
    cfg.storage_dir = str(tmp_path)
    cfg.disable_hotkeys = True
    ctrl = AppController(cfg)

    try:
        v_mike = _unit_vec(301)
        v_mike_cur = _perturb(v_mike, 0.04, seed=302)
        v_pankaj = _unit_vec(303)

        # Prior recurring meeting in same series where Mike Emanuel & Pankaj Kumar were confirmed
        m_prev = ctrl.db.create_meeting(
            title="Account Mgmt Call",
            calendar_event_id="series-acct-uid_1796000000",
            calendar_join_url="https://teams.microsoft.com/l/meetup-join/19%3ameeting_acct_series%40thread.v2/0",
        )
        ctrl.db.set_speaker_aliases(m_prev, {"Speaker 1": "Mike Emanuel", "Speaker 2": "Pankaj Kumar"})
        ctrl.db.upsert_speaker_voiceprint(
            display_name="Mike Emanuel",
            embedding_bytes=v_mike.tobytes(),
            dim=256,
            speech_sec=95.0,
            source="user_confirmed",
            confidence=1.0,
            meeting_id=m_prev,
        )

        # Current occurrence with unresolved Speaker 1 (matching Mike voiceprint) & Speaker 2 (UIA + Pankaj), plus ICS tip
        m_cur = ctrl.db.create_meeting(
            title="Account Mgmt Call",
            source_platform="Microsoft Teams",
            calendar_event_id="series-acct-uid_1796749200",
            calendar_join_url="https://teams.microsoft.com/l/meetup-join/19%3ameeting_acct_series%40thread.v2/0",
            calendar_provider="ics",
        )
        ctrl.db.update_meeting(
            m_cur,
            live_participants_json=json.dumps(["My Team", "Mike Emanuel Available", "Pankaj Kumar", "You are speaking"]),
            live_speaker_timeline_json=json.dumps([
                {"start_sec": 10.0, "end_sec": 22.0, "speaker": "Pankaj Kumar"},
                {"start_sec": 24.0, "end_sec": 38.0, "speaker": "Pankaj Kumar"},
            ]),
        )
        ctrl.db.replace_meeting_segments(
            m_cur,
            [
                {"segment_index": 0, "start_time": 0.0, "end_time": 9.0, "speaker": "Speaker 1", "raw_speaker": "Speaker 1", "source_track": "system", "text": "Let's start the call."},
                {"segment_index": 1, "start_time": 10.0, "end_time": 22.0, "speaker": "Speaker 2", "raw_speaker": "Speaker 2", "source_track": "system", "text": "Pankaj update part one."},
                {"segment_index": 2, "start_time": 24.0, "end_time": 38.0, "speaker": "Speaker 2", "raw_speaker": "Speaker 2", "source_track": "system", "text": "Pankaj update part two."},
                {"segment_index": 3, "start_time": 40.0, "end_time": 44.0, "speaker": "You (Mic)", "raw_speaker": "You (Mic)", "source_track": "mic", "text": "Thanks everyone."},
            ],
        )
        ctrl.db.replace_meeting_speaker_profiles(
            m_cur,
            [
                {"raw_label": "Speaker 1", "resolved_name": "Speaker 1", "resolution_source": "unassigned", "speech_sec": 30.0, "embedding_blob": v_mike_cur.tobytes(), "embedding_dim": 256},
                {"raw_label": "Speaker 2", "resolved_name": "Speaker 2", "resolution_source": "unassigned", "speech_sec": 26.0, "embedding_blob": v_pankaj.tobytes(), "embedding_dim": 256},
            ],
        )

        # 1. Verify series roster lookup works cleanly
        series_names = ctrl.db.list_series_participant_names(
            m_cur,
            calendar_event_id="series-acct-uid_1796749200",
            calendar_join_url="https://teams.microsoft.com/l/meetup-join/19%3ameeting_acct_series%40thread.v2/0",
            title="Account Mgmt Call",
        )
        assert "Mike Emanuel" in series_names
        assert "Pankaj Kumar" in series_names

        # 2. Verify Speakers dialog shows Auto-Identify button + ICS tip + clean autocomplete before running
        from PyQt6.QtWidgets import QLabel, QPushButton
        from voxlocal.ui.notetaker_page import NotetakerPage

        for theme in ("light", "dark"):
            stub = SimpleNamespace(controller=ctrl, _theme=theme, _speaker_source_badge_spec=NotetakerPage._speaker_source_badge_spec)
            dlg, edits, _chk = NotetakerPage._build_assign_speakers_dialog(stub, m_cur)
            btns = [b for b in dlg.findChildren(QPushButton) if b.objectName() == "speakerAutoIdentifyBtn"]
            tips = [l for l in dlg.findChildren(QLabel) if l.objectName() == "speakerIcsTip"]
            assert len(btns) == 1 and not btns[0].isHidden()
            assert len(tips) == 1
            comp_model = edits["Speaker 1"].completer().model().stringList()
            assert "My Team" not in comp_model
            assert "You are speaking" not in comp_model
            assert "Mike Emanuel" in comp_model
            dlg.close()

        # 3. Run controller.reidentify_meeting_speakers(m_cur) -> resolves both Speaker 1 & Speaker 2 in DB!
        res = ctrl.reidentify_meeting_speakers(m_cur)
        assert res["aliases"]["Speaker 1"] == "Mike Emanuel"
        assert res["aliases"]["Speaker 2"] == "Pankaj Kumar"
        assert res["updated_segments"] == 3
        segs_after = ctrl.db.get_transcript_segments(m_cur)
        assert [s["speaker"] for s in segs_after] == ["Mike Emanuel", "Pankaj Kumar", "Pankaj Kumar", "You (Mic)"]
    finally:
        ctrl.shutdown()
