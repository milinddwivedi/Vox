"""Comprehensive v2.6.2 Regression Suite:
- WASAPI-backed Call Detection (Windows 11 ConsentStore freeze immunity)
- Teams 'Meeting compact view' PiP exclusion (no hijack, no false back-to-back call split)
- Open Notes live call title resolution
- Call-Only Video Capture Privacy Guard, DWM shadow cropping, DPI partial-render trim,
  zero-exemption occlusion blocking, HD canvas normalization, multi-monitor negative coords,
  Teams/Zoom Web browser tab-switch isolation, detached pop-out PrintWindow isolation
- Real-Time Meeting-Mute Mic Privacy Guard (Teams, Zoom, Google Meet, Webex, Windows OS mute)
"""

from __future__ import annotations

import tempfile
import unittest
from pathlib import Path
from unittest.mock import MagicMock, patch

import numpy as np

from voxlocal.audio.call_detector import (
    CallDetector,
    _is_live_native_teams_window,
    classify,
    is_compact_or_pip_window,
    is_non_call_hub,
)
from voxlocal.audio.meeting_mute_guard import (
    MeetingMuteGuard,
    classify_uia_mic_button_state,
)
from voxlocal.audio.meeting_recorder import AudioInputMonitor, MeetingRecorder, _Track
from voxlocal.video.meeting_capture import (
    GenericCallWindowCaptureProvider,
    MeetingSourceDescriptor,
    MeetingVideoRecorder,
    TeamsDesktopCaptureProvider,
    VideoHealthMonitor,
    clamp_rect_to_virtual_screen,
    find_teams_sharing_session,
    is_compact_or_pip_overlay,
    is_window_occluded_by_foreign_app,
)


class TestV262CallDetectionAndCompactView(unittest.TestCase):
    def test_01_wasapi_teams_audio_confirms_foreground_call_with_empty_consent_store(self):
        """Even when Windows 11 ConsentStore is stale/empty, WASAPI active ms-teams.exe confirms live Teams call."""
        det = CallDetector()
        fake_wins = [(4524232, "Microsoft Teams", "JS Group x WFX - Weekly Meeting | Microsoft Teams", (0, 0, 1920, 1080))]

        with patch("voxlocal.audio.call_detector.list_all_meeting_windows", return_value=fake_wins):
            with patch("voxlocal.video.meeting_capture.get_window_pid_and_process_name", return_value=(33708, "ms-teams.exe")):
                # Simulate WASAPI returning ms-teams.exe (eRender or eCapture)
                cands = {"ms-teams.exe": classify("ms-teams.exe")}
                self.assertTrue(_is_live_native_teams_window("JS Group x WFX - Weekly Meeting | Microsoft Teams", 33708, cands))
                # First poll starts 1.0s debounce
                ev1 = det.update(["ms-teams.exe"], now=100.0)
                self.assertIsNone(ev1)
                # After >= 1.0s debounce -> confirmed!
                ev2 = det.update(["ms-teams.exe"], now=101.2)
                self.assertEqual(ev2, "started")
                self.assertIsNotNone(det.active_session)
                self.assertEqual(det.active_session.clean_title, "JS Group x WFX - Weekly Meeting")

    def test_02_compact_view_pip_excluded_and_never_splits_active_call(self):
        """Teams 'Meeting compact view' PiP must NEVER be treated as a call stage or cause a false back-to-back call split."""
        self.assertTrue(
            is_compact_or_pip_window(
                "Microsoft Teams",
                "Meeting compact view | JS Group x WFX - Weekly Meeting | Microsoft Teams",
                (1520, 740, 360, 210),
                0x00000008,
            )
        )
        self.assertTrue(is_non_call_hub("Microsoft Teams", "Meeting compact view | JS Group | Microsoft Teams"))

        det = CallDetector()
        with patch("voxlocal.video.meeting_capture.get_window_pid_and_process_name", return_value=(33708, "ms-teams.exe")):
            det.bind_active_meeting(hwnd=4524232, platform="Microsoft Teams", title="Meeting — Dec 04, 01:39", pid=33708)

        # Simulate user minimizing main Teams window (4524232 is iconic) and Teams showing compact view (1639584)
        compact_only = [(1639584, "Microsoft Teams", "Meeting compact view | JS Group x WFX - Weekly Meeting | Microsoft Teams", (1520, 740, 360, 210))]
        with patch("voxlocal.audio.call_detector.list_all_meeting_windows", return_value=compact_only):
            with patch("voxlocal.audio.call_detector.user32.IsWindow", return_value=True):
                with patch("voxlocal.audio.call_detector.user32.GetWindowTextLengthW", return_value=49):
                    def _fake_title(hwnd, buf, n):
                        buf.value = "JS Group x WFX - Weekly Meeting | Microsoft Teams"
                        return len(buf.value)
                    with patch("voxlocal.audio.call_detector.user32.GetWindowTextW", side_effect=_fake_title):
                        ev = det.update(["ms-teams.exe"], now=200.0)
                        ev2 = det.update(["ms-teams.exe"], now=205.0)
        self.assertIsNone(ev)
        self.assertIsNone(ev2)
        self.assertIsNotNone(det.active_session)
        self.assertEqual(det.active_session.window_hwnd, 4524232)

    def test_03_quit_and_rejoin_retriggers_started_cleanly(self):
        """Quitting a call and rejoining (even with same HWND) must cleanly fire a fresh 'started' event."""
        det = CallDetector()
        live_win = [(4524232, "Microsoft Teams", "JS Group x WFX - Weekly Meeting | Microsoft Teams", (0, 0, 1920, 1080))]

        with patch("voxlocal.video.meeting_capture.get_window_pid_and_process_name", return_value=(33708, "ms-teams.exe")):
            with patch("voxlocal.audio.call_detector.list_all_meeting_windows", return_value=live_win):
                det.update(["ms-teams.exe"], now=10.0)
                self.assertEqual(det.update(["ms-teams.exe"], now=11.5), "started")
                det.mark_decision(det.active_session.session_id, "dismissed")

            # User quits call: window closes, audio stops
            with patch("voxlocal.audio.call_detector.list_all_meeting_windows", return_value=[]):
                with patch("voxlocal.audio.call_detector.user32.IsWindow", return_value=False):
                    with patch("voxlocal.video.meeting_capture.find_teams_sharing_session", return_value=None):
                        with patch("voxlocal.video.meeting_capture.find_teams_call_monitor_window", return_value=None):
                            self.assertIsNone(det.update([], now=20.0))
                            self.assertEqual(det.update([], now=22.5), "ended")

            # User rejoins the call (even reusing same HWND)
            with patch("voxlocal.audio.call_detector.list_all_meeting_windows", return_value=live_win):
                self.assertIsNone(det.update(["ms-teams.exe"], now=30.0))
                self.assertEqual(det.update(["ms-teams.exe"], now=31.5), "started")


class TestV262CallOnlyVideoPrivacyAndDPI(unittest.TestCase):
    def test_04_teams_compact_view_never_passes_inspect_or_rebind(self):
        """TeamsDesktopCaptureProvider must reject compact view PiP and NEVER rebind minimized main stage to it."""
        prov = TeamsDesktopCaptureProvider()
        with patch("voxlocal.video.meeting_capture.user32.IsIconic", return_value=False):
            with patch("voxlocal.video.meeting_capture.user32.IsWindow", return_value=True):
                with patch("voxlocal.video.meeting_capture.user32.GetWindowLongW", return_value=0x00000008):
                    desc_compact = prov.inspect_window(
                        hwnd=1377440,
                        pid=33708,
                        process_name="ms-teams.exe",
                        class_name="TeamsWebView",
                        title="Meeting compact view | JS Group x WFX - Weekly Meeting | Microsoft Teams",
                        bounds=(1500, 700, 360, 210),
                    )
        self.assertIsNone(desc_compact)

        # Even if a synthetic compact descriptor were passed as a candidate while main stage is minimized, never rebind!
        main_desc = MeetingSourceDescriptor(
            provider_id="teams_desktop",
            platform_name="Microsoft Teams",
            hwnd=4524232,
            pid=33708,
            process_name="ms-teams.exe",
            class_name="TeamsWebView",
            window_title="JS Group x WFX - Weekly Meeting | Microsoft Teams",
            bounds=(0, 0, 1920, 1080),
            is_call_stage=True,
        )
        fake_compact_cand = MeetingSourceDescriptor(
            provider_id="teams_desktop",
            platform_name="Microsoft Teams",
            hwnd=1377440,
            pid=33708,
            process_name="ms-teams.exe",
            class_name="TeamsWebView",
            window_title="Meeting compact view | JS Group x WFX - Weekly Meeting | Microsoft Teams",
            bounds=(1500, 700, 360, 210),
            is_call_stage=True,
        )
        with patch("voxlocal.video.meeting_capture.user32.IsWindow", return_value=True):
            with patch("voxlocal.video.meeting_capture.user32.IsIconic", side_effect=lambda h: h == 4524232):
                with patch("voxlocal.video.meeting_capture.get_window_title", return_value="JS Group x WFX - Weekly Meeting | Microsoft Teams"):
                    with patch("voxlocal.video.meeting_capture.get_window_pid_and_process_name", return_value=(33708, "ms-teams.exe")):
                        with patch("voxlocal.video.meeting_capture.find_teams_sharing_session", return_value=None):
                            res = prov.validate_source(main_desc, candidate_windows=[main_desc, fake_compact_cand])
        self.assertFalse(res.is_valid)
        self.assertEqual(res.reason, "window_minimized")
        self.assertEqual(main_desc.hwnd, 4524232)  # Anchored on main stage!

    def test_05_find_teams_sharing_session_rejects_compact_view_and_tall_overlays(self):
        """Topmost Teams compact view / tall 320x180 overlay near top must NEVER trigger full-desktop capture."""
        def _fake_enum(cb):
            cb(7777, 0)

        with patch("voxlocal.video.meeting_capture.enum_desktop_windows", side_effect=_fake_enum):
            with patch("voxlocal.video.meeting_capture.user32.IsWindow", return_value=True):
                with patch("voxlocal.video.meeting_capture.user32.IsWindowVisible", return_value=True):
                    with patch("voxlocal.video.meeting_capture.get_window_title", return_value="Meeting compact view | JS Group | Microsoft Teams"):
                        with patch("voxlocal.video.meeting_capture.get_window_class_name", return_value="TeamsWebView"):
                            with patch("voxlocal.video.meeting_capture.get_window_pid_and_process_name", return_value=(33708, "ms-teams.exe")):
                                with patch("voxlocal.video.meeting_capture.user32.GetWindowLongW", return_value=0x00000008):
                                    with patch("voxlocal.video.meeting_capture.get_window_rect", return_value=(1500, 10, 360, 200)):
                                        self.assertIsNone(find_teams_sharing_session(pid=33708))

        # Titleless tall 360x180 PiP near top (aspect 2.0 < 3.0, h=180 > 88) must ALSO be rejected!
        with patch("voxlocal.video.meeting_capture.enum_desktop_windows", side_effect=_fake_enum):
            with patch("voxlocal.video.meeting_capture.user32.IsWindow", return_value=True):
                with patch("voxlocal.video.meeting_capture.user32.IsWindowVisible", return_value=True):
                    with patch("voxlocal.video.meeting_capture.get_window_title", return_value=""):
                        with patch("voxlocal.video.meeting_capture.get_window_class_name", return_value="TeamsWebView"):
                            with patch("voxlocal.video.meeting_capture.get_window_pid_and_process_name", return_value=(33708, "ms-teams.exe")):
                                with patch("voxlocal.video.meeting_capture.user32.GetWindowLongW", return_value=0x00000008):
                                    with patch("voxlocal.video.meeting_capture.get_window_rect", return_value=(1500, 10, 360, 180)):
                                        self.assertIsNone(find_teams_sharing_session(pid=33708))

    def test_06_popout_remote_presentation_uses_isolated_printwindow_never_desktop(self):
        """A detached 1920x1080 remote screen-share popout must set presentation_hwnd (PrintWindow), NOT presentation_bounds (GetDC(0))."""
        prov = TeamsDesktopCaptureProvider()
        desc = MeetingSourceDescriptor(
            provider_id="teams_desktop",
            platform_name="Microsoft Teams",
            hwnd=4524232,
            pid=33708,
            process_name="ms-teams.exe",
            class_name="TeamsWebView",
            window_title="JS Group | Microsoft Teams",
            bounds=(0, 0, 1920, 1080),
            is_call_stage=True,
        )
        popout = {
            "hwnd": 88888,
            "title": "Sangah Ryoo - Screen | Microsoft Teams",
            "bounds": (0, 0, 1920, 1080),
            "bar_rect": None,
            "pid": 33708,
            "is_popout": True,
            "capture_kind": "popout_window",
        }
        with patch("voxlocal.video.meeting_capture.user32.IsWindow", return_value=True):
            with patch("voxlocal.video.meeting_capture.user32.IsIconic", return_value=False):
                with patch("voxlocal.video.meeting_capture.get_window_title", return_value="JS Group | Microsoft Teams"):
                    with patch("voxlocal.video.meeting_capture.find_teams_sharing_session", return_value=popout):
                        res = prov.validate_source(desc)
        self.assertTrue(res.is_valid)
        self.assertEqual(res.reason, "teams_presentation_active")
        self.assertEqual(desc.presentation_hwnd, 88888)
        self.assertEqual(desc.presentation_bounds, (0, 0, 0, 0))

    def test_07_occlusion_guard_blocks_vox_notetaker_excel_and_desktop_with_zero_exemptions(self):
        """Even a single overlapping window (including voxlocal.exe or desktop '') must block GetDC(0) fallback."""
        with patch("voxlocal.video.meeting_capture.user32.GetForegroundWindow", return_value=99999):
            with patch("voxlocal.video.meeting_capture.user32.GetAncestor", return_value=99999):
                with patch("voxlocal.video.meeting_capture.get_window_pid_and_process_name", return_value=(12680, "voxlocal.exe")):
                    with patch("voxlocal.video.meeting_capture.get_window_rect", return_value=(900, 300, 600, 500)):
                        self.assertTrue(
                            is_window_occluded_by_foreign_app(4524232, (0, 0, 1920, 1080), target_pid=33708)
                        )

        # Verify _capture_isolated_window_bgr returns None (NEVER solid black frame_pw, NEVER GetDC(0)) when occluded
        desc = MeetingSourceDescriptor(
            provider_id="teams_desktop",
            platform_name="Microsoft Teams",
            hwnd=4524232,
            pid=33708,
            process_name="ms-teams.exe",
            class_name="TeamsWebView",
            window_title="JS Group | Microsoft Teams",
            bounds=(0, 0, 1920, 1080),
            is_call_stage=True,
        )
        rec = MeetingVideoRecorder(output_path="unused.mp4", source_descriptor=desc)
        black_pw = np.zeros((1080, 1920, 3), dtype=np.uint8)
        with patch.object(rec, "_capture_print_window", return_value=black_pw):
            with patch.object(rec, "_capture_window_bounded_screen") as mock_bounded:
                with patch("voxlocal.video.meeting_capture.user32.IsWindow", return_value=True):
                    with patch("voxlocal.video.meeting_capture.user32.IsWindowVisible", return_value=True):
                        with patch("voxlocal.video.meeting_capture.user32.IsIconic", return_value=False):
                            with patch("voxlocal.video.meeting_capture.get_window_rect", return_value=(0, 0, 1920, 1080)):
                                with patch("voxlocal.video.meeting_capture.get_dwm_visible_crop_offsets", return_value=(0, 0, 1920, 1080)):
                                    with patch("voxlocal.video.meeting_capture.is_window_occluded_by_foreign_app", return_value=True):
                                        out = rec._capture_isolated_window_bgr(4524232)
        self.assertIsNone(out)
        self.assertEqual(rec._last_capture_block_reason, "window_occluded")
        mock_bounded.assert_not_called()

    def test_08_hwnd_change_resets_window_bounded_mode_preference(self):
        """Switching HWND must reset _capture_mode_preference back to 'auto' so isolated PrintWindow is preferred."""
        desc = MeetingSourceDescriptor(
            provider_id="teams_desktop",
            platform_name="Microsoft Teams",
            hwnd=1111,
            pid=33708,
            process_name="ms-teams.exe",
            class_name="TeamsWebView",
            window_title="JS Group | Microsoft Teams",
            bounds=(0, 0, 1920, 1080),
            is_call_stage=True,
        )
        rec = MeetingVideoRecorder(output_path="unused.mp4", source_descriptor=desc)
        rec._last_captured_hwnd = 1111
        rec._capture_mode_preference = "window_bounded"

        good_pw = np.full((720, 1280, 3), 140, dtype=np.uint8)
        with patch.object(rec, "_capture_print_window", return_value=good_pw) as mock_pw:
            with patch.object(rec, "_capture_window_bounded_screen") as mock_bounded:
                with patch("voxlocal.video.meeting_capture.user32.IsWindow", return_value=True):
                    with patch("voxlocal.video.meeting_capture.user32.IsWindowVisible", return_value=True):
                        with patch("voxlocal.video.meeting_capture.user32.IsIconic", return_value=False):
                            with patch("voxlocal.video.meeting_capture.get_window_rect", return_value=(0, 0, 1280, 720)):
                                with patch("voxlocal.video.meeting_capture.get_dwm_visible_crop_offsets", return_value=(0, 0, 1280, 720)):
                                    with patch("voxlocal.video.meeting_capture.is_window_occluded_by_foreign_app", return_value=False):
                                        frame = rec._capture_isolated_window_bgr(2222)
        self.assertIsNotNone(frame)
        self.assertEqual(rec._capture_mode_preference, "auto")
        mock_pw.assert_called_once()
        mock_bounded.assert_not_called()

    def test_09_canvas_snaps_dwm_shadow_and_refuses_minimized_tiny_bounds(self):
        """Stream dimensions must snap 1906x1080 -> 1920x1080 and never lock to minimized 160x28 bounds."""
        with tempfile.TemporaryDirectory() as td:
            out_mp4 = Path(td) / "out.mp4"
            for bounds_in in ((0, 0, 1906, 1080), (-32000, -32000, 160, 28), (100, 100, 640, 480)):
                desc = MeetingSourceDescriptor(
                    provider_id="teams_desktop",
                    platform_name="Microsoft Teams",
                    hwnd=4524232,
                    pid=33708,
                    process_name="ms-teams.exe",
                    class_name="TeamsWebView",
                    window_title="JS Group | Microsoft Teams",
                    bounds=bounds_in,
                    is_call_stage=True,
                )
                rec = MeetingVideoRecorder(output_path=str(out_mp4), source_descriptor=desc, max_height=1080)
                with patch("voxlocal.video.meeting_capture.get_monitor_rect_for_hwnd", return_value=(0, 0, 1920, 1080)):
                    with patch.object(rec, "_capture_worker", return_value=None):
                        self.assertTrue(rec.start(str(out_mp4)))
                        rec.stop()
                self.assertEqual((rec._width, rec._height), (1920, 1080))

    def test_10_browser_teams_zoom_tab_switch_blocked_for_privacy(self):
        """GenericCallWindowCaptureProvider must pause video when Chrome/Edge switches away from Teams Web / Zoom Web."""
        prov = GenericCallWindowCaptureProvider()
        desc = MeetingSourceDescriptor(
            provider_id="generic_call",
            platform_name="Microsoft Teams (Browser)",
            hwnd=55555,
            pid=7000,
            process_name="chrome.exe",
            class_name="Chrome_WidgetWin_1",
            window_title="JS Group | Microsoft Teams - Google Chrome",
            bounds=(0, 0, 1920, 1080),
            is_call_stage=True,
        )
        with patch("voxlocal.video.meeting_capture.user32.IsWindow", return_value=True):
            with patch("voxlocal.video.meeting_capture.user32.IsIconic", return_value=False):
                with patch("voxlocal.video.meeting_capture.get_window_title", return_value="Inbox (42) - Gmail - Google Chrome"):
                    res = prov.validate_source(desc)
        self.assertFalse(res.is_valid)
        self.assertEqual(res.reason, "browser_tab_switched_away")

    def test_11_multi_monitor_negative_virtual_screen_clamping(self):
        """Multi-monitor setups with a left monitor at x=-1920 must clamp cleanly without zeroing out coordinates."""
        with patch("voxlocal.video.meeting_capture.get_virtual_screen_rect", return_value=(-1920, 0, 3840, 1080)):
            clamped = clamp_rect_to_virtual_screen(-1928, -8, 1936, 1096)
        self.assertEqual(clamped, (-1920, 0, 1928, 1080))


class TestV262MeetingMuteMicPrivacyGuard(unittest.TestCase):
    def test_12_uia_button_classification_across_platforms_and_ignores_non_self(self):
        """Verify exact Teams, Zoom, Google Meet, and Webex self-mic mute detection without false positives."""
        # Microsoft Teams
        self.assertTrue(classify_uia_mic_button_state(["Open audio options", "Unmute mic", "Share", "Leave"]))
        self.assertFalse(classify_uia_mic_button_state(["Open audio options", "Mute mic", "Share", "Leave"]))
        # Zoom
        self.assertTrue(classify_uia_mic_button_state(["Unmute my audio", "Mute all", "Share Screen"]))
        self.assertFalse(classify_uia_mic_button_state(["Mute my audio", "Participants", "Share Screen"]))
        # Google Meet
        self.assertTrue(classify_uia_mic_button_state(["Turn on microphone (ctrl + d)", "Turn off camera"]))
        self.assertFalse(classify_uia_mic_button_state(["Turn off microphone (ctrl + d)", "Turn off camera"]))
        # Webex
        self.assertTrue(classify_uia_mic_button_state(["Unmute me", "Share"]))
        self.assertFalse(classify_uia_mic_button_state(["Mute me", "Share"]))
        # Non-self / irrelevant controls must return None (fail-open)
        self.assertIsNone(classify_uia_mic_button_state(["Mute all", "Mute participants", "Mute notifications", "Open audio options"]))

    def test_13_mute_guard_holds_muted_state_while_minimized_and_fails_open_when_unbound(self):
        """Muting before minimizing Teams stays muted; unbound in-person recording fails open (unmuted)."""
        events = []
        guard = MeetingMuteGuard()
        guard._hwnd = 4524232
        guard._platform = "Microsoft Teams"
        guard._pid = 33708
        guard._on_mute_changed = lambda m, r: events.append((m, r))

        with patch("voxlocal.audio.meeting_mute_guard.is_windows_default_mic_muted", return_value=False):
            with patch("voxlocal.audio.meeting_mute_guard.query_window_mic_mute_state", return_value=True):
                muted, _ = guard.poll_once()
                self.assertTrue(muted)

            # Window minimized & UIA unavailable -> preserves muted privacy state
            with patch("voxlocal.audio.meeting_mute_guard.query_window_mic_mute_state", return_value=None):
                with patch("voxlocal.audio.meeting_mute_guard.user32.IsWindow", return_value=True):
                    with patch("voxlocal.audio.meeting_mute_guard.user32.IsIconic", return_value=True):
                        muted_min, _ = guard.poll_once()
                        self.assertTrue(muted_min)

            # User unmutes (via compact view or restored window) -> resumes immediately
            with patch("voxlocal.audio.meeting_mute_guard.query_window_mic_mute_state", return_value=False):
                muted_back, _ = guard.poll_once()
                self.assertFalse(muted_back)

        self.assertEqual([e[0] for e in events], [True, False])

        # Unbound meeting (hwnd=0) -> fails open (unmuted) unless OS hardware mic is muted
        guard._hwnd = 0
        with patch("voxlocal.audio.meeting_mute_guard.is_windows_default_mic_muted", return_value=False):
            self.assertFalse(guard.poll_once()[0])
        with patch("voxlocal.audio.meeting_mute_guard.is_windows_default_mic_muted", return_value=True):
            self.assertTrue(guard.poll_once()[0])

    def test_14_meeting_recorder_silences_mic_track_when_muted_and_suppresses_false_stall_warnings(self):
        """While meeting_mic_muted=True, loud mic audio is zeroed to exact-length silence; unmuting restores audio."""
        with tempfile.TemporaryDirectory() as td:
            rec = MeetingRecorder()
            rec._mic = _Track(Path(td) / "mic_track.wav")
            rec._mic_rs = MagicMock()
            rec._mic_rs.process.side_effect = lambda arr: arr.astype(np.float32) / 32768.0
            rec._mic_rs.flush.return_value = np.zeros(0, dtype=np.float32)

            # Loud 0.5s speech sample while muted in Teams
            loud_pcm = (np.sin(np.linspace(0, 40 * np.pi, 8000)) * 20000).astype(np.int16)
            rec.set_meeting_mic_muted(True, "microsoft_teams_muted")
            rec._mic_q.append(loud_pcm.copy())
            rec._drain_locked()

            muted_slice, _ = rec._mic.window(0, 8000)
            self.assertEqual(muted_slice.size, 8000)
            self.assertEqual(float(np.max(np.abs(muted_slice))), 0.0)
            self.assertEqual(rec._mic.level, 0.0)
            self.assertGreater(rec._meeting_mic_muted_sec, 0.45)

            # Verify silence stall warning is suppressed while intentionally muted
            mon = AudioInputMonitor()
            mon.configure_tracks(mic_enabled=True, system_enabled=True)
            mon.observe("mic", np.zeros(16000 * 14, dtype=np.float32))
            warns_muted = mon.heartbeat_tick(
                elapsed_sec=20.0, mic_active=True, sys_active=True, mic_suppressed=True
            )
            self.assertFalse(any("silent" in w.lower() for w in warns_muted))

            # Unmute -> loud speech is recorded normally again!
            rec.set_meeting_mic_muted(False, "microsoft_teams_unmuted")
            rec._mic_q.append(loud_pcm.copy())
            rec._drain_locked()
            unmuted_slice, _ = rec._mic.window(8000, 16000)
            self.assertEqual(unmuted_slice.size, 8000)
            self.assertGreater(float(np.max(np.abs(unmuted_slice))), 0.25)
            rec._mic.close()


if __name__ == "__main__":
    unittest.main()
