"""Comprehensive End-to-End Test Suite for VOX v2.11.0 4-Layer Local Speaker Intelligence.

Covers:
1. Real WeSpeaker ResNet34-LM ONNX 256-dim embedding extraction & self/cross-voice verification
2. Calendar organizer/attendee roster parsing + 1:1 title heuristics + strict brand/company rejection
3. Cosine-guarded 1:1 over-split consolidation (merges over-split, preserves genuine ad-hoc 3rd guest)
4. Safe ASR participant name spelling correction (protects common English words & brands)
5. Pure-ctypes Live Teams/Zoom/Meet/Webex UIA parser & LiveParticipantTracker lifecycle/minimization
6. Transcript self-intro + direct-address turn-taking + two-John ambiguity & voiceprint contradiction guards
7. Full 4-layer fusion (Voiceprints + Calendar/1:1 + Live UIA + Transcript) + privacy opt-out
8. SQLite schema, running-average voiceprints, meeting_speaker_profiles cascade & rename enrollment
9. Material 3 UI verification (Speakers dialog dict-bug fix, badges, 1-click chips, Settings Voiceprint Manager)
"""

from __future__ import annotations

import json
import os
import sys
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock

import numpy as np

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT / "src") not in sys.path:
    sys.path.insert(0, str(ROOT / "src"))

from voxlocal.audio.live_participant_tracker import (
    LiveParticipantTracker,
    extract_participants_and_active_speaker,
)
from voxlocal.core.config import AppConfig
from voxlocal.engine.speaker_intelligence import (
    SR,
    apply_participant_name_spelling_correction,
    consolidate_1on1_oversplit_clusters,
    cosine_similarity,
    decode_embedding,
    encode_embedding_b64,
    extract_cluster_embeddings,
    is_valid_human_speaker_name,
    parse_calendar_participant_roster,
    resolve_meeting_speakers,
)
from voxlocal.storage.database import LocalDatabase


def _unit_vec(seed: int, dim: int = 256) -> np.ndarray:
    rng = np.random.default_rng(seed)
    v = rng.standard_normal(dim).astype(np.float32)
    return (v / np.linalg.norm(v)).astype(np.float32)


def _perturbed_unit_vec(base: np.ndarray, noise_scale: float, seed: int) -> np.ndarray:
    rng = np.random.default_rng(seed)
    v = base + rng.standard_normal(base.shape).astype(np.float32) * noise_scale
    return (v / np.linalg.norm(v)).astype(np.float32)


def _synth_formant_voice(duration_sec: float, f0: float, formants: tuple[float, float, float], seed: int) -> np.ndarray:
    """Synthesize deterministic pitched vocal-like harmonic waveform for real WeSpeaker ONNX testing."""
    rng = np.random.default_rng(seed)
    n = int(duration_sec * SR)
    t = np.arange(n, dtype=np.float32) / float(SR)
    # Slow prosody pitch modulation + syllable amplitude envelope
    pitch_mod = f0 * (1.0 + 0.06 * np.sin(2.0 * np.pi * 2.1 * t))
    phase = 2.0 * np.pi * np.cumsum(pitch_mod) / float(SR)
    sig = np.zeros(n, dtype=np.float32)
    for k, fk in enumerate(formants, start=1):
        amp = 0.45 / k
        sig += amp * np.sin(2.0 * np.pi * fk * t + 0.3 * np.sin(phase))
    sig += 0.25 * np.sin(phase) + 0.15 * np.sin(2.0 * phase)
    env = 0.55 + 0.45 * np.sin(2.0 * np.pi * 3.8 * t)
    sig = sig * env + rng.normal(0.0, 0.008, size=n).astype(np.float32)
    sig = sig / max(1e-6, float(np.max(np.abs(sig)))) * 0.35
    return sig.astype(np.float32)


def _find_installed_wespeaker_onnx() -> Path | None:
    candidates = [
        Path(os.environ.get("LOCALAPPDATA", "")) / "VOX" / "models" / "meeting_diarization" / "sherpa-diarization" / "wespeaker_en_voxceleb_resnet34_LM.onnx",
        ROOT / "data" / "models" / "meeting_diarization" / "sherpa-diarization" / "wespeaker_en_voxceleb_resnet34_LM.onnx",
    ]
    for p in candidates:
        if p.is_file():
            return p
    return None


class TestLayer1WeSpeakerEmbeddings(unittest.TestCase):
    def test_real_wespeaker_onnx_extraction_and_discrimination(self) -> None:
        onnx_path = _find_installed_wespeaker_onnx()
        if onnx_path is None:
            self.skipTest("WeSpeaker ResNet34-LM ONNX model not installed locally")

        # Voice A (male-like lower F0 + formants) across 2 separate turns, Voice B (higher F0 + formants)
        v_a1 = _synth_formant_voice(3.0, 115.0, (500.0, 1450.0, 2500.0), seed=11)
        v_b1 = _synth_formant_voice(3.0, 235.0, (750.0, 2250.0, 3200.0), seed=22)
        v_a2 = _synth_formant_voice(3.0, 118.0, (510.0, 1470.0, 2520.0), seed=33)
        silence = np.zeros(int(0.5 * SR), dtype=np.float32)
        audio = np.concatenate([v_a1, silence, v_b1, silence, v_a2])

        turns = [
            {"start_sec": 0.0, "end_sec": 3.0, "speaker": "Speaker 1"},
            {"start_sec": 3.5, "end_sec": 6.5, "speaker": "Speaker 2"},
            {"start_sec": 7.0, "end_sec": 10.0, "speaker": "Speaker 3"},
        ]
        profiles = extract_cluster_embeddings(audio, turns, str(onnx_path), num_threads=2)
        self.assertEqual(set(profiles.keys()), {"Speaker 1", "Speaker 2", "Speaker 3"})
        e1 = decode_embedding(profiles["Speaker 1"]["embedding_b64"])
        e2 = decode_embedding(profiles["Speaker 2"]["embedding_b64"])
        e3 = decode_embedding(profiles["Speaker 3"]["embedding_b64"])
        self.assertIsNotNone(e1)
        self.assertIsNotNone(e2)
        self.assertIsNotNone(e3)
        self.assertEqual(e1.size, 256)
        self.assertAlmostEqual(float(np.linalg.norm(e1)), 1.0, places=4)
        sim_same = cosine_similarity(e1, e3)
        sim_diff = cosine_similarity(e1, e2)
        self.assertGreater(sim_same, 0.70, f"Same synthetic voice similarity too low: {sim_same}")
        self.assertGreater(sim_same, sim_diff + 0.15, f"Expected same ({sim_same}) >> diff ({sim_diff})")

    def test_short_or_silent_audio_never_crashes(self) -> None:
        onnx_path = _find_installed_wespeaker_onnx()
        silent = np.zeros(int(2.0 * SR), dtype=np.float32)
        turns = [{"start_sec": 0.0, "end_sec": 2.0, "speaker": "Speaker 1"}]
        profs = extract_cluster_embeddings(silent, turns, str(onnx_path or "missing.onnx"))
        self.assertIn("Speaker 1", profs)
        self.assertEqual(profs["Speaker 1"]["embedding_b64"], "")
        self.assertEqual(profs["Speaker 1"]["embedding_dim"], 0)


class TestLayer2CalendarClusteringAndSpelling(unittest.TestCase):
    def test_calendar_roster_excludes_local_user_and_bots(self) -> None:
        roster, is_1on1 = parse_calendar_participant_roster(
            organizer="Milind Dwivedi <milind.dwivedi@worldfashionexchange.com>",
            attendees="Amar Vohra <amar@worldfashionexchange.com>, Read.ai Notetaker, Fireflies.ai, Milind Dwivedi",
            meeting_title="Weekly Sync",
            local_user_name="Milind Dwivedi",
            local_user_email="milind.dwivedi@worldfashionexchange.com",
        )
        self.assertEqual(roster, ["Amar Vohra"])
        self.assertTrue(is_1on1)

    def test_published_ics_blank_attendees_1on1_titles_vs_company_brands(self) -> None:
        # True 1:1 human titles MUST resolve
        for title, expected in [
            ("Amar Vohra", ["Amar Vohra"]),
            ("Riya Kohli", ["Riya Kohli"]),
            ("Astha Dhiman", ["Astha Dhiman"]),
            ("1:1 with Riya Kohli", ["Riya Kohli"]),
            ("Sync with Amar", ["Amar"]),
            ("Milind <> Abhilash Mishra", ["Abhilash Mishra"]),
            ("April Chen", ["April Chen"]),
            ("June Patel", ["June Patel"]),
        ]:
            roster, is_1on1 = parse_calendar_participant_roster(
                organizer="",
                attendees="",
                meeting_title=title,
                local_user_name="Milind Dwivedi",
            )
            self.assertEqual(roster, expected, f"Failed 1:1 title parse for {title!r}")
            self.assertTrue(is_1on1, f"Expected 1:1 for {title!r}")

        # Company/Brand/Project/Group titles MUST NEVER be mistaken for a human name!
        for non_person_title in [
            "JS Group",
            "Strata",
            "La Ligne",
            "JS Group x WFX - Weekly Meeting",
            "Acct Mgmt - Planning, Training, NS Connector",
            "Daily Scrum - PLM North America",
            "Strata - WFX Meeting",
            "La Ligne - Cut Ticket and Article Coding Logic",
            "Skims",
            "Everlane",
        ]:
            roster, is_1on1 = parse_calendar_participant_roster(
                organizer="",
                attendees="",
                meeting_title=non_person_title,
                local_user_name="Milind Dwivedi",
            )
            self.assertEqual(roster, [], f"Brand/meeting title mistakenly treated as person: {non_person_title!r} -> {roster}")
            self.assertFalse(is_1on1)

    def test_1on1_oversplit_merges_same_voice_but_preserves_adhoc_third_guest(self) -> None:
        v_amar = _unit_vec(101)
        v_amar_noisy = _perturbed_unit_vec(v_amar, 0.04, seed=102)  # cosine ~ 0.78
        v_guest = _unit_vec(202)  # orthogonal cosine ~ 0.0

        # Case 1: Same voice over-split in expected 1:1 -> MUST merge into Speaker 1
        turns = [
            {"start_sec": 0.0, "end_sec": 25.0, "speaker": "Speaker 1"},
            {"start_sec": 26.0, "end_sec": 45.0, "speaker": "Speaker 2"},
        ]
        profs = {
            "Speaker 1": {"raw_label": "Speaker 1", "speech_sec": 25.0, "turn_count": 1, "embedding": v_amar, "embedding_b64": encode_embedding_b64(v_amar), "embedding_dim": 256},
            "Speaker 2": {"raw_label": "Speaker 2", "speech_sec": 19.0, "turn_count": 1, "embedding": v_amar_noisy, "embedding_b64": encode_embedding_b64(v_amar_noisy), "embedding_dim": 256},
        }
        new_turns, new_profs, merged = consolidate_1on1_oversplit_clusters(turns, profs, expected_remote_count=1)
        self.assertTrue(merged)
        self.assertEqual(list(new_profs.keys()), ["Speaker 1"])
        self.assertTrue(all(t["speaker"] == "Speaker 1" for t in new_turns))
        self.assertAlmostEqual(new_profs["Speaker 1"]["speech_sec"], 44.0, places=1)

        # Case 2: Genuine ad-hoc 3rd guest joined 1:1 (distinct voice, both >= 25%) -> MUST NOT merge!
        profs_guest = {
            "Speaker 1": {"raw_label": "Speaker 1", "speech_sec": 30.0, "turn_count": 3, "embedding": v_amar, "embedding_b64": encode_embedding_b64(v_amar), "embedding_dim": 256},
            "Speaker 2": {"raw_label": "Speaker 2", "speech_sec": 25.0, "turn_count": 3, "embedding": v_guest, "embedding_b64": encode_embedding_b64(v_guest), "embedding_dim": 256},
        }
        kept_turns, kept_profs, merged2 = consolidate_1on1_oversplit_clusters(turns, profs_guest, expected_remote_count=1)
        self.assertFalse(merged2)
        self.assertEqual(len(kept_profs), 2)

        # Case 3: Tiny 4-second cough/glitch micro-cluster (< 12% and < 15s) -> merges cleanly
        profs_tiny = {
            "Speaker 1": {"raw_label": "Speaker 1", "speech_sec": 60.0, "turn_count": 6, "embedding": v_amar, "embedding_b64": encode_embedding_b64(v_amar), "embedding_dim": 256},
            "Speaker 2": {"raw_label": "Speaker 2", "speech_sec": 3.5, "turn_count": 1, "embedding": None, "embedding_b64": "", "embedding_dim": 0},
        }
        _, tiny_profs, merged3 = consolidate_1on1_oversplit_clusters(turns, profs_tiny, expected_remote_count=1)
        self.assertTrue(merged3)
        self.assertEqual(len(tiny_profs), 1)

    def test_asr_participant_name_spelling_correction_safe(self) -> None:
        roster = ["Amar Vohra", "Abhilash Mishra", "Milind Dwivedi", "Lacey Smith"]
        src = "Ammar's deck was reviewed with Abilash, Lacy, and Millind. Later in March we will check Skims and Strata."
        fixed = apply_participant_name_spelling_correction(src, roster)
        self.assertIn("Amar's deck", fixed)
        self.assertIn("Abhilash", fixed)
        self.assertIn("Lacey", fixed)
        self.assertIn("Milind", fixed)
        # Protected English words & brands MUST remain untouched
        self.assertIn("Later in March", fixed)
        self.assertIn("Skims and Strata", fixed)


class TestLayer3LiveUIAParticipantTracker(unittest.TestCase):
    def test_cross_platform_uia_parsing_and_filtering(self) -> None:
        uia_labels = [
            # Teams New & Classic
            (50007, "Amar Vohra (External), Organizer, Muted"),
            (50026, "Abhilash Mishra, unmuted, speaking"),
            (50007, "Milind Dwivedi (You), Speaking"),  # local user MUST be ignored
            (50007, "Read.ai Notetaker, Speaking"),  # bot MUST be ignored
            (50000, "Mute Amar Vohra"),  # UI action button MUST be ignored
            (50007, "Meeting chat"),  # UI chrome MUST be ignored
            (50007, "Daily Scrum"),  # meeting name chrome MUST be ignored
            # Zoom & Webex & Meet
            (50020, "Talking: Mike Emanuel"),
            (50026, "Lacey Smith (Guest, Muted)"),
            (50007, "April Chen (Presentation)"),
        ]
        parts, active = extract_participants_and_active_speaker(
            uia_labels,
            local_user_name="Milind Dwivedi",
            local_user_email="milind.dwivedi@worldfashionexchange.com",
        )
        self.assertIn("Amar Vohra", parts)
        self.assertIn("Abhilash Mishra", parts)
        self.assertIn("Mike Emanuel", parts)
        self.assertIn("Lacey Smith", parts)
        self.assertIn("April Chen", parts)
        self.assertNotIn("Milind Dwivedi", parts)
        self.assertNotIn("Read.ai Notetaker", parts)
        self.assertNotIn("Meeting chat", parts)
        self.assertNotIn("Daily Scrum", parts)

        # Single clear active speaker test (Teams)
        _, active_t = extract_participants_and_active_speaker(
            [(50026, "Abhilash Mishra, unmuted, speaking"), (50007, "Amar Vohra, muted")],
            local_user_name="Milind Dwivedi",
        )
        self.assertEqual(active_t, "Abhilash Mishra")

        # Single clear active speaker test (Zoom)
        _, active_z = extract_participants_and_active_speaker(
            [(50020, "Talking: Mike Emanuel"), (50007, "Lacey Smith (Guest, Muted)")],
            local_user_name="Milind Dwivedi",
        )
        self.assertEqual(active_z, "Mike Emanuel")

    def test_tracker_merges_intervals_and_preserves_roster_when_minimized(self) -> None:
        polls = [
            [(50026, "Mike Emanuel, speaking"), (50007, "Lacey Smith, muted")],
            [(50026, "Mike Emanuel, speaking"), (50007, "Lacey Smith, muted")],
            [],  # Window minimized -> empty poll!
            [(50026, "Lacey Smith, speaking"), (50007, "Mike Emanuel, muted")],
        ]
        idx = {"i": 0}

        def fake_reader(_hwnd: int):
            i = idx["i"]
            idx["i"] += 1
            return polls[i] if i < len(polls) else []

        tracker = LiveParticipantTracker(
            hwnd_provider=lambda: 12345,
            local_user_name="Milind Dwivedi",
            poll_interval=2.0,
            uia_reader=fake_reader,
        )
        tracker.poll_once(elapsed_sec=2.0)
        tracker.poll_once(elapsed_sec=4.0)
        tracker.poll_once(elapsed_sec=6.0)
        tracker.poll_once(elapsed_sec=10.0)

        parts, timeline = tracker.snapshot()
        self.assertEqual(set(parts), {"Mike Emanuel", "Lacey Smith"})
        # First two Mike polls merged into 1 contiguous interval + 1 Lacey interval
        self.assertEqual(len(timeline), 2)
        self.assertEqual(timeline[0]["speaker"], "Mike Emanuel")
        self.assertLess(timeline[0]["start_sec"], timeline[0]["end_sec"])
        self.assertEqual(timeline[1]["speaker"], "Lacey Smith")


class TestLayer4AndFusionResolver(unittest.TestCase):
    def test_cross_meeting_voiceprint_on_published_ics_empty_attendees(self) -> None:
        v_amar = _unit_vec(301)
        v_mike = _unit_vec(302)
        v_amar_new = _perturbed_unit_vec(v_amar, 0.03, seed=303)  # cosine ~ 0.85

        # Group meeting from published Outlook .ics (organizer="", attendees="")
        segs = [
            {"start_time": 0.0, "end_time": 12.0, "speaker": "Speaker 1", "source_track": "system", "text": "Let us review the NetSuite sandbox refresh."},
            {"start_time": 13.0, "end_time": 26.0, "speaker": "Speaker 2", "source_track": "system", "text": "Sure, I will reconfigure the chapters today."},
            {"start_time": 27.0, "end_time": 34.0, "speaker": "You (Mic)", "source_track": "mic", "text": "Sounds great, thanks."},
        ]
        c_profs = {
            "Speaker 1": {"raw_label": "Speaker 1", "speech_sec": 12.0, "turn_count": 1, "embedding": v_mike, "embedding_b64": encode_embedding_b64(v_mike), "embedding_dim": 256},
            "Speaker 2": {"raw_label": "Speaker 2", "speech_sec": 13.0, "turn_count": 1, "embedding": v_amar_new, "embedding_b64": encode_embedding_b64(v_amar_new), "embedding_dim": 256},
        }
        saved_vps = [
            {"display_name": "Amar Vohra", "embedding_blob": v_amar.tobytes(), "embedding_dim": 256},
        ]
        res = resolve_meeting_speakers(
            segments=segs,
            cluster_profiles=c_profs,
            saved_voiceprints=saved_vps,
            calendar_organizer="",
            calendar_attendees="",
            meeting_title="Acct Mgmt - Planning, Training, NS Connector",
            local_user_name="Milind Dwivedi",
            enable_voiceprints=True,
        )
        self.assertEqual(res["aliases"].get("Speaker 2"), "Amar Vohra")
        self.assertNotIn("Speaker 1", res["aliases"])

        # Privacy opt-out MUST NOT use saved voiceprints or auto-enroll
        res_off = resolve_meeting_speakers(
            segments=segs,
            cluster_profiles=c_profs,
            saved_voiceprints=saved_vps,
            meeting_title="Acct Mgmt - Planning, Training, NS Connector",
            local_user_name="Milind Dwivedi",
            enable_voiceprints=False,
        )
        self.assertEqual(res_off["aliases"], {})
        self.assertEqual(res_off["auto_enroll_candidates"], [])

    def test_uia_timeline_identifies_new_speakers_and_auto_enrolls(self) -> None:
        v_mike = _unit_vec(401)
        v_lacey = _unit_vec(402)
        segs = [
            {"start_time": 1.0, "end_time": 6.0, "speaker": "Speaker 1", "source_track": "system", "text": "Welcome to the call everyone."},
            {"start_time": 7.0, "end_time": 13.0, "speaker": "Speaker 2", "source_track": "system", "text": "Thanks Mike, I have the Skims update ready."},
            {"start_time": 14.0, "end_time": 20.0, "speaker": "Speaker 1", "source_track": "system", "text": "Great, go ahead and walk us through."},
            {"start_time": 21.0, "end_time": 28.0, "speaker": "Speaker 2", "source_track": "system", "text": "Here are the three open action items for this week."},
        ]
        c_profs = {
            "Speaker 1": {"raw_label": "Speaker 1", "speech_sec": 11.0, "turn_count": 2, "embedding": v_mike, "embedding_b64": encode_embedding_b64(v_mike), "embedding_dim": 256},
            "Speaker 2": {"raw_label": "Speaker 2", "speech_sec": 13.0, "turn_count": 2, "embedding": v_lacey, "embedding_b64": encode_embedding_b64(v_lacey), "embedding_dim": 256},
        }
        tl = [
            {"start_sec": 1.0, "end_sec": 6.0, "speaker": "Mike Emanuel"},
            {"start_sec": 7.0, "end_sec": 13.0, "speaker": "Lacey Smith"},
            {"start_sec": 14.0, "end_sec": 20.0, "speaker": "Mike Emanuel"},
            {"start_sec": 21.0, "end_sec": 28.0, "speaker": "Lacey Smith"},
        ]
        res = resolve_meeting_speakers(
            segments=segs,
            cluster_profiles=c_profs,
            live_participants=["Mike Emanuel", "Lacey Smith"],
            live_speaker_timeline=tl,
            meeting_title="Acct Mgmt Call",
            local_user_name="Milind Dwivedi",
            enable_voiceprints=True,
        )
        self.assertEqual(res["aliases"].get("Speaker 1"), "Mike Emanuel")
        self.assertEqual(res["aliases"].get("Speaker 2"), "Lacey Smith")
        enrolled_names = {c["display_name"] for c in res["auto_enroll_candidates"]}
        self.assertEqual(enrolled_names, {"Mike Emanuel", "Lacey Smith"})

    def test_transcript_self_intro_direct_address_two_john_and_contradiction_guards(self) -> None:
        v_amar = _unit_vec(501)
        v_other = _unit_vec(502)

        # 1. Self-intro + Direct-address turn-taking
        segs = [
            {"start_time": 0.0, "end_time": 4.0, "speaker": "Speaker 1", "source_track": "system", "text": "Hi everyone, this is Lacey joining from New York."},
            {"start_time": 5.0, "end_time": 8.0, "speaker": "You (Mic)", "source_track": "mic", "text": "Hey Abhilash, can you share the PLM rollout status?"},
            {"start_time": 9.0, "end_time": 15.0, "speaker": "Speaker 2", "source_track": "system", "text": "Yes, we completed the connector testing yesterday."},
        ]
        res = resolve_meeting_speakers(
            segments=segs,
            calendar_attendees="Lacey Smith, Abhilash Mishra",
            meeting_title="STRATA x WFX - Implementation & Planning",
            local_user_name="Milind Dwivedi",
        )
        self.assertEqual(res["aliases"].get("Speaker 1"), "Lacey Smith")
        self.assertEqual(res["aliases"].get("Speaker 2"), "Abhilash Mishra")

        # 2. Two-John ambiguity guard: MUST refuse to guess when two Johns are in roster!
        segs_2j = [
            {"start_time": 0.0, "end_time": 4.0, "speaker": "You (Mic)", "source_track": "mic", "text": "Hey John, are you sharing your screen?"},
            {"start_time": 5.0, "end_time": 10.0, "speaker": "Speaker 1", "source_track": "system", "text": "Yes, pulling up the slides right now."},
            {"start_time": 12.0, "end_time": 18.0, "speaker": "Speaker 2", "source_track": "system", "text": "Looks good on my side too."},
        ]
        res_2j = resolve_meeting_speakers(
            segments=segs_2j,
            calendar_attendees="John Smith, John Doe",
            meeting_title="Product Review",
            local_user_name="Milind Dwivedi",
        )
        self.assertNotIn("Speaker 1", res_2j["aliases"])

        # 3. Voiceprint contradiction guard: if voiceprint of Amar strongly contradicts Speaker 2, refuse false attribution!
        segs_contra = [
            {"start_time": 0.0, "end_time": 4.0, "speaker": "You (Mic)", "source_track": "mic", "text": "Hey Amar, can you confirm the deadline?"},
            {"start_time": 5.0, "end_time": 10.0, "speaker": "Speaker 1", "source_track": "system", "text": "Sure, I can jump in and answer that for him."},
        ]
        c_profs_contra = {
            "Speaker 1": {"raw_label": "Speaker 1", "speech_sec": 12.0, "turn_count": 2, "embedding": v_other, "embedding_b64": encode_embedding_b64(v_other), "embedding_dim": 256},
        }
        res_contra = resolve_meeting_speakers(
            segments=segs_contra,
            cluster_profiles=c_profs_contra,
            saved_voiceprints=[{"display_name": "Amar Vohra", "embedding_blob": v_amar.tobytes(), "embedding_dim": 256}],
            calendar_attendees="Amar Vohra, Mike Emanuel",
            meeting_title="Weekly Review",
            local_user_name="Milind Dwivedi",
        )
        self.assertNotEqual(res_contra["aliases"].get("Speaker 1"), "Amar Vohra")

    def test_process_of_elimination_and_medium_confidence_suggestion(self) -> None:
        v_amar = _unit_vec(601)
        v_amar_close = _perturbed_unit_vec(v_amar, 0.03, seed=602)
        v_mike = _unit_vec(603)

        # 3-person meeting (You + Amar + Mike): Amar matches voiceprint -> Mike resolved by elimination!
        segs = [
            {"start_time": 0.0, "end_time": 10.0, "speaker": "Speaker 1", "source_track": "system", "text": "First update here."},
            {"start_time": 11.0, "end_time": 21.0, "speaker": "Speaker 2", "source_track": "system", "text": "Second update here."},
        ]
        c_profs = {
            "Speaker 1": {"raw_label": "Speaker 1", "speech_sec": 10.0, "turn_count": 1, "embedding": v_amar_close, "embedding_b64": encode_embedding_b64(v_amar_close), "embedding_dim": 256},
            "Speaker 2": {"raw_label": "Speaker 2", "speech_sec": 10.0, "turn_count": 1, "embedding": v_mike, "embedding_b64": encode_embedding_b64(v_mike), "embedding_dim": 256},
        }
        res = resolve_meeting_speakers(
            segments=segs,
            cluster_profiles=c_profs,
            saved_voiceprints=[{"display_name": "Amar Vohra", "embedding_blob": v_amar.tobytes(), "embedding_dim": 256}],
            calendar_attendees="Amar Vohra, Mike Emanuel",
            meeting_title="Weekly Review",
            local_user_name="Milind Dwivedi",
        )
        self.assertEqual(res["aliases"].get("Speaker 1"), "Amar Vohra")
        self.assertEqual(res["aliases"].get("Speaker 2"), "Mike Emanuel")

        # Medium-confidence similarity (~0.49) -> unassigned + suggested_name populated!
        # Construct exact vector with cosine = 0.49 to v_amar
        orth = v_mike - float(np.dot(v_mike, v_amar)) * v_amar
        orth = orth / np.linalg.norm(orth)
        v_med = (0.49 * v_amar + np.sqrt(1.0 - 0.49**2) * orth).astype(np.float32)
        res_med = resolve_meeting_speakers(
            segments=[{"start_time": 0.0, "end_time": 10.0, "speaker": "Speaker 1", "source_track": "system", "text": "Hello."}],
            cluster_profiles={"Speaker 1": {"raw_label": "Speaker 1", "speech_sec": 10.0, "turn_count": 1, "embedding": v_med, "embedding_b64": encode_embedding_b64(v_med), "embedding_dim": 256}},
            saved_voiceprints=[{"display_name": "Amar Vohra", "embedding_blob": v_amar.tobytes(), "embedding_dim": 256}],
            calendar_attendees="Amar Vohra, Mike Emanuel",
            meeting_title="Weekly Review",
            local_user_name="Milind Dwivedi",
        )
        self.assertNotIn("Speaker 1", res_med["aliases"])
        self.assertEqual(res_med["profiles"][0]["resolution_source"], "unassigned")
        self.assertEqual(res_med["profiles"][0]["suggested_name"], "Amar Vohra")


    def test_reprocess_preserves_user_aliases_with_no_ghost_profiles(self) -> None:
        v_amar = _unit_vec(651)
        v_mike = _unit_vec(652)
        # During reprocessing, meeting_asr_pipeline already applied user alias "Speaker 1" -> "Amar Vohra"
        # on segments while cluster_profiles retains raw_label "Speaker 1" + "Speaker 2"
        segs = [
            {"start_time": 0.0, "end_time": 12.0, "speaker": "Amar Vohra", "raw_speaker": "Speaker 1", "source_track": "system", "text": "Hello from Amar."},
            {"start_time": 13.0, "end_time": 24.0, "speaker": "Speaker 2", "raw_speaker": "Speaker 2", "source_track": "system", "text": "Hello from Mike."},
        ]
        c_profs = {
            "Speaker 1": {"raw_label": "Speaker 1", "speech_sec": 12.0, "turn_count": 1, "embedding": v_amar, "embedding_b64": encode_embedding_b64(v_amar), "embedding_dim": 256},
            "Speaker 2": {"raw_label": "Speaker 2", "speech_sec": 11.0, "turn_count": 1, "embedding": v_mike, "embedding_b64": encode_embedding_b64(v_mike), "embedding_dim": 256},
        }
        res = resolve_meeting_speakers(
            segments=segs,
            cluster_profiles=c_profs,
            existing_aliases={"Speaker 1": "Amar Vohra"},
            calendar_attendees="Amar Vohra, Mike Emanuel",
            meeting_title="Weekly Review",
            local_user_name="Milind Dwivedi",
        )
        # Exactly 2 profiles (NO ghost duplicate "Amar Vohra" profile alongside "Speaker 1")!
        self.assertEqual(len(res["profiles"]), 2)
        by_raw = {p["raw_label"]: p for p in res["profiles"]}
        self.assertEqual(by_raw["Speaker 1"]["resolved_name"], "Amar Vohra")
        self.assertEqual(by_raw["Speaker 1"]["resolution_source"], "user_confirmed")
        self.assertEqual(by_raw["Speaker 2"]["resolved_name"], "Mike Emanuel")


class TestDatabaseAndRenameVoiceprintLearning(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.db_path = Path(self._tmp.name) / "test_vox.db"
        self.db = LocalDatabase(self.db_path)

    def tearDown(self) -> None:
        self.db.close()
        self._tmp.cleanup()

    def test_voiceprint_upsert_blend_profiles_cascade_and_privacy_delete(self) -> None:
        mid = self.db.create_meeting(title="Weekly Review", capture_mode="dual", source_platform="Microsoft Teams")
        v1 = _unit_vec(701)
        v2 = _perturbed_unit_vec(v1, 0.03, seed=702)

        vp_id = self.db.upsert_speaker_voiceprint(
            display_name="Amar Vohra",
            embedding_bytes=v1.tobytes(),
            embedding_dim=256,
            speech_sec=35.0,
            source="user_confirmed",
            confidence=1.0,
            meeting_id=mid,
        )
        self.assertGreater(vp_id, 0)

        # Second upsert with auto source must blend embedding, increment count, and NEVER downgrade user_confirmed
        self.db.upsert_speaker_voiceprint(
            display_name="Amar Vohra",
            embedding_bytes=v2.tobytes(),
            embedding_dim=256,
            speech_sec=20.0,
            source="auto_uia",
            confidence=0.90,
            meeting_id=mid,
        )
        vps = self.db.list_speaker_voiceprints()
        self.assertEqual(len(vps), 1)
        self.assertEqual(vps[0]["sample_count"], 2)
        self.assertEqual(vps[0]["source"], "user_confirmed")
        self.assertAlmostEqual(vps[0]["total_speech_sec"], 55.0, places=1)
        blended = decode_embedding(vps[0]["embedding_blob"])
        self.assertIsNotNone(blended)
        self.assertGreater(cosine_similarity(blended, v1), 0.90)

        # Save meeting_speaker_profiles & verify cascade delete removes profiles while keeping voiceprint
        self.db.replace_meeting_speaker_profiles(
            mid,
            [
                {
                    "raw_label": "Speaker 1",
                    "resolved_name": "Amar Vohra",
                    "resolution_source": "voiceprint",
                    "confidence": 0.91,
                    "speech_sec": 35.0,
                    "embedding_blob": v1.tobytes(),
                    "embedding_dim": 256,
                }
            ],
        )
        profs = self.db.get_meeting_speaker_profiles(mid)
        self.assertEqual(len(profs), 1)
        self.assertEqual(profs[0]["resolved_name"], "Amar Vohra")

        self.db.delete_meeting(mid)
        self.assertEqual(self.db.get_meeting_speaker_profiles(mid), [])
        self.assertEqual(len(self.db.list_speaker_voiceprints()), 1)

        # Privacy delete & clear
        self.assertTrue(self.db.delete_speaker_voiceprint(vp_id))
        self.assertEqual(self.db.list_speaker_voiceprints(), [])

    def test_controller_rename_speaker_learns_voiceprint_and_respects_checkbox(self) -> None:
        from voxlocal.core.controller import AppController

        mid = self.db.create_meeting(title="Product Sync", capture_mode="dual", source_platform="Microsoft Teams")
        self.db.replace_meeting_segments(
            mid,
            [
                {"segment_index": 0, "start_time": 0.0, "end_time": 12.0, "speaker": "Speaker 1", "text": "Hello from speaker one.", "source_track": "system"},
                {"segment_index": 1, "start_time": 13.0, "end_time": 25.0, "speaker": "Speaker 2", "text": "Hello from speaker two.", "source_track": "system"},
            ],
        )
        v1 = _unit_vec(801)
        v2 = _unit_vec(802)
        self.db.replace_meeting_speaker_profiles(
            mid,
            [
                {"raw_label": "Speaker 1", "resolved_name": "Speaker 1", "resolution_source": "unassigned", "confidence": 0.0, "speech_sec": 12.0, "embedding_blob": v1.tobytes(), "embedding_dim": 256},
                {"raw_label": "Speaker 2", "resolved_name": "Speaker 2", "resolution_source": "unassigned", "confidence": 0.0, "speech_sec": 12.0, "embedding_blob": v2.tobytes(), "embedding_dim": 256},
            ],
        )

        # Lightweight controller harness invoking the real rename_meeting_speaker_and_reindex method
        ctrl = SimpleNamespace(
            db=self.db,
            config=AppConfig(),
            knowledge_store=MagicMock(),
            knowledge_updated=MagicMock(),
            _shutting_down=True,  # skip async bg thread in unit test
            _safe_emit=lambda *_a, **_kw: None,
            _resolve_local_user_name=lambda: "Milind Dwivedi",
        )
        # 1. Rename Speaker 1 -> "Riya Kohli" with remember_voice=True -> MUST enroll voiceprint!
        updated1 = AppController.rename_meeting_speaker_and_reindex(ctrl, mid, "Speaker 1", "Riya Kohli", remember_voice=True)
        self.assertEqual(updated1, 1)
        vps = self.db.list_speaker_voiceprints()
        self.assertEqual([v["display_name"] for v in vps], ["Riya Kohli"])
        self.assertEqual(vps[0]["source"], "user_confirmed")
        aliases = self.db.get_speaker_aliases(mid)
        self.assertEqual(aliases.get("Speaker 1"), "Riya Kohli")

        # 2. Rename Speaker 2 -> "Mike Emanuel" with remember_voice=False -> MUST NOT enroll voiceprint!
        updated2 = AppController.rename_meeting_speaker_and_reindex(ctrl, mid, "Speaker 2", "Mike Emanuel", remember_voice=False)
        self.assertEqual(updated2, 1)
        vps2 = self.db.list_speaker_voiceprints()
        self.assertEqual([v["display_name"] for v in vps2], ["Riya Kohli"])


class TestMaterial3SpeakerAndSettingsUI(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
        from PyQt6.QtWidgets import QApplication

        cls._app = QApplication.instance() or QApplication([])

    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.db = LocalDatabase(Path(self._tmp.name) / "ui_test.db")
        self.cfg = AppConfig()
        self.shot_dir = Path(
            r"C:\Users\milin\.gemini\antigravity\brain\9b0bd9e3-7696-49ec-8ae0-ed63b06e7018\ui_screenshots"
        )
        self.shot_dir.mkdir(parents=True, exist_ok=True)

    def tearDown(self) -> None:
        self.db.close()
        self._tmp.cleanup()

    def test_speakers_dialog_fixes_dict_bug_renders_badges_and_suggestion_chip(self) -> None:
        from PyQt6.QtWidgets import QLabel, QPushButton
        from voxlocal.ui.notetaker_page import NotetakerPage

        mid = self.db.create_meeting(
            title="Acct Mgmt - Planning, Training, NS Connector",
            capture_mode="dual",
            source_platform="Microsoft Teams",
            calendar_attendees="Amar Vohra, Mike Emanuel, Lacey Smith",
        )
        self.db.replace_meeting_segments(
            mid,
            [
                {"segment_index": 0, "start_time": 0.0, "end_time": 15.0, "speaker": "Amar Vohra", "text": "Let us review NetSuite.", "source_track": "system"},
                {"segment_index": 1, "start_time": 16.0, "end_time": 34.0, "speaker": "Speaker 2", "text": "I have the Everlane updates.", "source_track": "system"},
                {"segment_index": 2, "start_time": 35.0, "end_time": 42.0, "speaker": "You (Mic)", "text": "Sounds great.", "source_track": "mic"},
            ],
        )
        self.db.replace_meeting_speaker_profiles(
            mid,
            [
                {
                    "raw_label": "Speaker 1",
                    "resolved_name": "Amar Vohra",
                    "resolution_source": "voiceprint+calendar",
                    "confidence": 0.93,
                    "speech_sec": 82.0,
                    "embedding_blob": _unit_vec(901).tobytes(),
                    "embedding_dim": 256,
                },
                {
                    "raw_label": "Speaker 2",
                    "resolved_name": "Speaker 2",
                    "resolution_source": "unassigned",
                    "confidence": 0.0,
                    "suggested_name": "Lacey Smith",
                    "suggested_source": "voiceprint",
                    "suggested_confidence": 0.58,
                    "speech_sec": 47.0,
                    "embedding_blob": _unit_vec(902).tobytes(),
                    "embedding_dim": 256,
                },
            ],
        )

        # Build lightweight NotetakerPage stub binding the real _build_assign_speakers_dialog method
        for theme in ("light", "dark"):
            stub = SimpleNamespace(
                controller=SimpleNamespace(db=self.db, config=self.cfg),
                _theme=theme,
                _speaker_source_badge_spec=NotetakerPage._speaker_source_badge_spec,
            )
            built = NotetakerPage._build_assign_speakers_dialog(stub, mid)
            self.assertIsNotNone(built)
            dlg, edits, chk_remember = built
            # Verify dict-string bug is 100% GONE
            self.assertEqual(set(edits.keys()), {"Amar Vohra", "Speaker 2", "You (Mic)"})
            for k, ed in edits.items():
                self.assertNotIn("{'speaker'", k)
                self.assertNotIn("{'speaker'", ed.text())
            self.assertTrue(chk_remember.isChecked())

            # Verify suggestion chip exists and fills Speaker 2 edit on click
            sugg_btns = [b for b in dlg.findChildren(QPushButton) if 'Use "Lacey Smith"' in b.text()]
            self.assertEqual(len(sugg_btns), 1)
            # Capture visual screenshot before clicking
            dlg.show()
            self._app.processEvents()
            dlg.grab().save(str(self.shot_dir / f"v2110_speakers_dialog_{theme}.png"))

            sugg_btns[0].click()
            self.assertEqual(edits["Speaker 2"].text(), "Lacey Smith")

            # Verify provenance badges rendered cleanly
            all_lbls = [l.text() for l in dlg.findChildren(QLabel)]
            self.assertIn("Voiceprint", all_lbls)
            self.assertIn("Needs name", all_lbls)
            self.assertIn("Local Mic", all_lbls)
            dlg.close()

    def test_settings_voiceprints_manager_dialog_delete_and_screenshots(self) -> None:
        from PyQt6.QtWidgets import QPushButton
        from voxlocal.ui.settings_dialog import SettingsWorkspaceWidget

        self.db.upsert_speaker_voiceprint(
            display_name="Amar Vohra",
            embedding_bytes=_unit_vec(910).tobytes(),
            embedding_dim=256,
            speech_sec=142.0,
            source="user_confirmed",
            confidence=1.0,
        )
        self.db.upsert_speaker_voiceprint(
            display_name="Abhilash Mishra",
            embedding_bytes=_unit_vec(911).tobytes(),
            embedding_dim=256,
            speech_sec=68.0,
            source="auto_uia_active_speaker",
            confidence=0.92,
        )

        for theme in ("light", "dark"):
            stub = SimpleNamespace(
                controller=SimpleNamespace(
                    db=self.db,
                    config=self.cfg,
                    get_speaker_voiceprints=lambda: self.db.list_speaker_voiceprints(limit=200),
                    delete_speaker_voiceprint=lambda vid: self.db.delete_speaker_voiceprint(vid),
                    clear_speaker_voiceprints=lambda: self.db.clear_all_speaker_voiceprints(),
                ),
                _theme=theme,
                btn_manage_voiceprints=QPushButton("Manage Voiceprints (0)"),
                _refresh_voiceprint_count=lambda: None,
            )
            dlg = SettingsWorkspaceWidget._build_voiceprints_dialog(stub)
            dlg.show()
            self._app.processEvents()
            dlg.grab().save(str(self.shot_dir / f"v2110_voiceprints_manager_{theme}.png"))

            del_btns = [b for b in dlg.findChildren(QPushButton) if b.text() == "Delete"]
            self.assertEqual(len(del_btns), 2)
            if theme == "dark":
                # Delete one voiceprint and verify DB & UI update immediately
                del_btns[0].click()
                self._app.processEvents()
                self.assertEqual(len(self.db.list_speaker_voiceprints()), 1)
            dlg.close()


if __name__ == "__main__":
    unittest.main(verbosity=2)
