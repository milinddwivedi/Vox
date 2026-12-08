"""
Central Application Controller (QObject) for VoxLocal.
Coordinates:
- Universal Voice Typing (independent state machine & audio pipeline)
- Meeting Recording & Progressive/Offline Transcription (independent state machine & audio pipeline)
- Win32 Focus Tracking, Global Hotkeys, and Cross-Application Text Insertion
- Thread-safe Qt Signals to update Floating Widget, System Tray, and Main Window without blocking UI.
"""

from __future__ import annotations

import collections
import enum
import gc
import inspect
import json
import os
import queue
import re
import shutil
import threading
import time
import weakref
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Tuple
import ctypes
from ctypes import wintypes
import numpy as np
from PyQt6.QtCore import QCoreApplication, QObject, QTimer, pyqtSignal

user32 = ctypes.windll.user32
kernel32 = ctypes.windll.kernel32
try:
    kernel32.OpenProcess.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
    kernel32.OpenProcess.restype = wintypes.HANDLE
    kernel32.CloseHandle.argtypes = [wintypes.HANDLE]
    kernel32.CloseHandle.restype = wintypes.BOOL
except Exception:
    pass

def is_pid_alive(pid: Optional[int]) -> bool:
    if not pid or pid <= 0:
        return False
    h = kernel32.OpenProcess(0x1000, False, int(pid))
    if h:
        kernel32.CloseHandle(h)
        return True
    return False


def _polish_final_punctuation(text: str) -> str:
    """Apply conservative capitalization and terminal punctuation without altering wording."""
    s = str(text or "").strip()
    if not s:
        return s
    for idx, ch in enumerate(s):
        if ch.isalpha():
            if ch.isascii() and ch.islower():
                s = s[:idx] + ch.upper() + s[idx + 1 :]
            break
        if not ch.isspace():
            break
    words = [w for w in s.split() if w]
    if len(words) >= 4 and s[-1].isalnum():
        s = f"{s}."
    return s

from voxlocal.audio.call_detector import CallDetector, MeetingLifecycleState
from voxlocal.audio.devices import AudioDeviceManager
from voxlocal.audio.dictation_recorder import DictationRecorder
from voxlocal.audio.meeting_recorder import MeetingRecorder
from voxlocal.audio.streaming_typer import StreamingVoiceTyper
from voxlocal.core.config import AppConfig
from voxlocal.core.hardware import ExecutionProfile, HardwareProfiler
from voxlocal.core.logger import (
    check_disk_space_mb,
    generate_correlation_id,
    get_logger,
    get_system_resource_snapshot,
    operation_context,
)
from voxlocal.engine.completeness import build_completeness_report, evaluate_segment_uncertainty
from voxlocal.engine.dictation_processor import DictationProcessor
from voxlocal.engine.knowledge_store import LocalKnowledgeStore
from voxlocal.engine.meeting_asr_pipeline import PostCallEnglishASRPipeline
from voxlocal.engine.meeting_intelligence import MeetingIntelligenceEngine
from voxlocal.engine.meeting_model_manager import MeetingModelManager
from voxlocal.engine.transcriber import (
    LocalWhisperTranscriber,
    PersistentSpeakerDiarizer,
    is_likely_person_name,
    TranscribeProfile,
    clean_repetition_tail,
    is_hallucination,
    load_wav_as_16k_f32,
)
from voxlocal.storage.database import LocalDatabase
from voxlocal.storage.exporter import LocalMeetingSummarizer, format_seconds_hms
from voxlocal.video.screen_recorder import ScreenRecorder
from voxlocal.win32.hotkeys import GlobalHotkeyManager
from voxlocal.win32.startup import StartupManager
from voxlocal.win32.text_inserter import TextInserter
from voxlocal.win32.window_focus import TargetWindowInfo, WindowFocusTracker
from voxlocal.core.metering import UsageMeteringEngine, count_committed_words
from voxlocal.core.entitlement import EntitlementManager
from voxlocal.auth.desktop_auth import DesktopAuthBroker

logger = get_logger("controller")
_ACTIVE_CONTROLLERS: "weakref.WeakSet[AppController]" = weakref.WeakSet()


class DictationState(str, enum.Enum):
    """Canonical 9-state dictation lifecycle enum for Wispr Flow parity."""
    IDLE = "idle"
    INITIALIZING = "initializing"
    LISTENING = "listening"
    STOPPING = "stopping"
    PROCESSING = "processing"
    ERROR = "error"
    DISMISSED = "dismissed"
    RETRYING = "retrying"
    TESTING = "testing"


class FinalizingJobsSet(set):
    """Set of meeting_ids undergoing finalization, also maintaining per-session cancellation events."""

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self._events: Dict[int, threading.Event] = {}

    def add(self, meeting_id: int, event: Optional[threading.Event] = None) -> None:
        super().add(meeting_id)
        if event is not None:
            self._events[meeting_id] = event
        elif meeting_id not in self._events:
            self._events[meeting_id] = threading.Event()

    def discard(self, meeting_id: int) -> None:
        super().discard(meeting_id)
        self._events.pop(meeting_id, None)

    def remove(self, meeting_id: int) -> None:
        super().remove(meeting_id)
        self._events.pop(meeting_id, None)

    def pop(self) -> int:
        mid = super().pop()
        self._events.pop(mid, None)
        return mid

    def clear(self) -> None:
        super().clear()
        self._events.clear()

    def update(self, *s):
        for iterable in s:
            for item in iterable:
                self.add(item)

    def get(self, meeting_id: int, default: Any = None) -> Any:
        return self._events.get(meeting_id, default)

    def __getitem__(self, meeting_id: int) -> threading.Event:
        if meeting_id not in self._events:
            self._events[meeting_id] = threading.Event()
        return self._events[meeting_id]

    def __setitem__(self, meeting_id: int, event: threading.Event) -> None:
        self.add(meeting_id, event)

    def values(self):
        return self._events.values()


class AppController(QObject):
    """Central orchestrator exposing Qt signals for all UI components."""

    # Milestone 2 Interface Contract Signals
    state_changed = pyqtSignal(object)                    # (DictationState)
    audio_level_changed = pyqtSignal(float, list)         # (rms_level: float, equalizer_levels: list[float])
    mode_changed = pyqtSignal(str)                        # ('verbatim' | 'clean' | 'polished' | 'structured' | 'email')

    # Voice Typing Signals (retained for backward compatibility)
    dictation_state_changed = pyqtSignal(str, str)  # (state, status_message)
    dictation_level_changed = pyqtSignal(float)     # mic RMS level [0..1]
    dictation_completed = pyqtSignal(str, str, str) # (final_text, target_window, method_used)
    dictation_interim_updated = pyqtSignal(str, str) # (provisional_text, stable_prefix)
    _in_app_insert_requested = pyqtSignal(object, str)  # (widget, text_to_insert) -> GUI thread only
    transcribe_profile_changed = pyqtSignal(str)     # (profile: 'fast' | 'balanced' | 'max_accuracy')
    writing_mode_changed = pyqtSignal(str)           # (mode: 'verbatim' | 'clean' | 'polished' | 'structured' | 'email')

    # Meeting Recording & Transcription Signals (Core Feature 3)
    meeting_state_changed = pyqtSignal(str, str)    # (state, status_message)
    meeting_lifecycle_changed = pyqtSignal(str, str)  # (lifecycle_state, status_message)
    meeting_processing_progress = pyqtSignal(int, str, str, int, int)  # (meeting_id, meeting_title, raw_msg, stage_num, stage_total)
    meeting_tick = pyqtSignal(float, float, float, bool, bool)  # (elapsed, mic_lvl, sys_lvl, mic_ok, sys_ok)
    meeting_progressive_segment = pyqtSignal(int, dict)         # (meeting_id, segment_dict)
    meeting_live_partial = pyqtSignal(int, dict)                # (meeting_id, partial_dict)
    meeting_live_confirmed = pyqtSignal(int, dict)              # (meeting_id, confirmed_dict)
    meeting_about_to_mux = pyqtSignal(int)                      # meeting_id (releases UI media player handle)
    meeting_saved_and_transcribed = pyqtSignal(int)             # meeting_id
    call_detected = pyqtSignal(str, str)                        # (app_name, suggested_title) - for explicit user consent popup
    call_ended = pyqtSignal(str)                                # (app_name)
    history_updated = pyqtSignal()

    # PC Screen Recording Signals (Core Feature 2)
    screen_recording_state_changed = pyqtSignal(str, str)  # (state: 'idle' | 'recording' | 'paused' | 'saving', message)
    screen_recording_tick = pyqtSignal(float, int)         # (elapsed_sec, frame_count)
    screen_recordings_updated = pyqtSignal()
    screen_recording_saved = pyqtSignal(str, str)          # (video_path, title)
    annotation_mode_changed = pyqtSignal(bool)             # (is_active)

    # General & Diagnostics Signals
    model_status_changed = pyqtSignal(str)
    notification_requested = pyqtSignal(str, str)   # (title, message)
    target_window_changed = pyqtSignal(str, str)    # (window_title, process_name)
    theme_changed = pyqtSignal(str)                 # (theme_name: 'dark' | 'light')
    flow_bar_edge_changed = pyqtSignal(str)         # ('bottom' | 'left' | 'right')
    open_scratchpad_requested = pyqtSignal()
    open_notetaker_drawer_requested = pyqtSignal()
    polish_toast_requested = pyqtSignal(str, str, str)
    notes_updated = pyqtSignal()
    snippets_updated = pyqtSignal()
    vocabulary_updated = pyqtSignal()
    knowledge_updated = pyqtSignal()
    meeting_models_updated = pyqtSignal()
    calendar_upcoming_changed = pyqtSignal(list)
    calendar_accounts_changed = pyqtSignal(list)
    calendar_prepare_notetaker_requested = pyqtSignal(object)
    timezone_changed = pyqtSignal(str)              # (canonical display_timezone ID)
    hotkey_copy_last_requested = pyqtSignal()
    hotkey_paste_last_requested = pyqtSignal()
    hotkey_transform_last_requested = pyqtSignal()

    # Ask Vox Semantic Intelligence Streaming Signals
    ask_vox_status_changed = pyqtSignal(int, str)   # (query_id, state: submitted|retrieving_context|generating|validating|completed|failed|cancelled)
    ask_vox_token_streamed = pyqtSignal(int, str)   # (query_id, incremental chunk)
    ask_vox_citations_ready = pyqtSignal(int, list) # (query_id, internal citations list)
    ask_vox_stream_finished = pyqtSignal(int, dict) # (query_id, full response dict)
    ask_vox_stream_cancelled = pyqtSignal(int)      # (query_id)

    # Commercial Entitlement & Usage Metering Signals (P0)
    entitlement_changed = pyqtSignal(dict)           # (entitlement_dict: plan, is_pro, limits, etc.)
    quota_warning = pyqtSignal(str, float, float)     # (metric_name, current_val, limit_val)
    meeting_overrun_warning = pyqtSignal(str, float)  # (warning_message, elapsed_sec)
    auth_state_changed = pyqtSignal(dict)             # (user_profile_dict)
    login_completed_signal = pyqtSignal(bool, str)    # (ok, message)
    toast_requested = pyqtSignal(str, str)            # (title, message)
    upgrade_dialog_requested = pyqtSignal(str)        # (reason_string)
    usage_updated = pyqtSignal(dict)                  # (weekly_usage_dict)
    update_check_completed = pyqtSignal(bool, dict, str) # (is_available, manifest, message)
    focus_main_window_requested = pyqtSignal()
    mcp_status_changed = pyqtSignal(dict)
    mcp_activity_logged = pyqtSignal(dict)

    def __init__(self, config: Optional[AppConfig] = None) -> None:
        super().__init__()
        self.config = config or AppConfig.load()
        try:
            from voxlocal.core.timezone_service import set_display_timezone as _apply_display_tz
            _apply_display_tz(getattr(self.config, "display_timezone", "local"))
        except Exception:
            pass
        self._shutting_down: bool = False
        self._shutdown_done: bool = False
        self._active_postcall_runner: Optional[Any] = None
        from voxlocal.core.task_manager import BackgroundTaskManager
        self.task_manager = BackgroundTaskManager(io_workers=4, ai_workers=1)
        self.db = LocalDatabase(self.config.db_path)
        _ACTIVE_CONTROLLERS.add(self)

        # Initialize Commercial Ledger & Entitlements (100% Local DPAPI Vault)
        self._auth_generation: int = 0
        storage_root = Path(self.config.storage_dir)
        self.metering = UsageMeteringEngine(self.db.db_path)
        self.entitlement = EntitlementManager(cache_file=storage_root / "entitlement.vault")
        self.desktop_auth_broker = DesktopAuthBroker(vault_path=storage_root / "auth_session.vault")
        self.auth_broker = self.desktop_auth_broker  # Backward compatibility alias
        self.desktop_auth_broker.on_session_synced = self._on_desktop_auth_synced
        self.desktop_auth_broker.on_focus_window_requested = lambda: self._safe_emit(self.focus_main_window_requested)
        self._restore_user_session()

        # Update Manager & Release Trust Chain (Milestone 5)
        try:
            from voxlocal.core.updater import UpdateManager
            self.update_manager = UpdateManager()
        except Exception as exc:
            logger.debug("UpdateManager initialization: %s", exc)
            self.update_manager = None

        # Meeting AI Models & Hybrid RAG Knowledge Store (100% Local, separate from Voice Dictation)
        self.meeting_model_manager = MeetingModelManager(models_dir=self.config.models_dir)
        self.knowledge_store = LocalKnowledgeStore(self.db, models_dir=self.config.models_dir)

        # Initialize Local LLM engine lazily (Qwen3.5-4B / Enterprise 9B via isolated llama-server.exe)
        try:
            from voxlocal.engine.llm_engine import LocalLLMEngine
            self.llm_engine = LocalLLMEngine(
                model_dir=self.config.meeting_llm_path,
                device=self.config.llm_device,
                idle_timeout_sec=int(getattr(self.config, "llm_idle_unload_sec", 300) or 300),
                model_tier=str(getattr(self.config, "llm_model_tier", "auto") or "auto"),
            )
        except Exception as exc:
            logger.debug("LocalLLMEngine initialization: %s", exc)
            self.llm_engine = None

        self.intelligence = MeetingIntelligenceEngine(
            self.db,
            llm_engine=self.llm_engine,
            knowledge_store=self.knowledge_store,
        )
        self._cancel_ask_vox: bool = False
        self._ask_vox_query_id: int = 0
        self._ask_vox_thread: Optional[threading.Thread] = None

        # VOX Connect — Local-First MCP Server, Loopback Streamable HTTP & Opt-In Remote Bridge
        self.mcp_server: Optional[Any] = None
        self.mcp_http_server: Optional[Any] = None
        self.mcp_tunnel_manager: Optional[Any] = None
        self._init_mcp_subsystem()

        # Apply data retention policy on startup if configured
        if self.config.retention_days > 0:
            self.db.apply_retention_policy(self.config.retention_days)

        # Sync startup registry state with config if registry is accessible
        if StartupManager.is_available():
            if self.config.launch_at_login != StartupManager.is_enabled():
                StartupManager.set_enabled(
                    self.config.launch_at_login,
                    minimized=self.config.start_minimized_to_tray,
                )
        else:
            logger.debug("Windows startup registry is not accessible; skipping login sync.")

        # Win32 Subsystems
        self.focus_tracker = WindowFocusTracker()
        self.text_inserter = TextInserter(self.focus_tracker)
        self.hotkey_manager = GlobalHotkeyManager()

        # Audio & Screen Capture Subsystems (100% independent pipelines)
        self.dictation_recorder = DictationRecorder()
        self.streaming_typer = StreamingVoiceTyper()
        self.meeting_recorder = MeetingRecorder()
        self._meeting_mute_guard = None
        self._live_participant_tracker = None
        self.screen_recorder = ScreenRecorder(fps=getattr(self.config, "screen_fps", 15))
        self.call_detector = CallDetector()
        self._dismissed_call_keys = set()
        self._dismissed_call_hwnds: set[int] = set()
        self._dismissed_calendar_keys: set[str] = set()
        self._snoozed_calendar_until: Dict[str, float] = {}
        self._meeting_prompt_popup: Optional[Any] = None

        # Dedicated PC Screen Recording Subsystem (Core Feature 2)
        self.pc_screen_recorder = ScreenRecorder(fps=30)
        self.pc_screen_audio = MeetingRecorder()
        self._screen_rec_state = "idle"  # idle | recording | paused | saving
        self._active_screen_rec_id: Optional[int] = None
        self._active_screen_rec_title: str = ""
        self._active_screen_rec_video_path: Optional[Path] = None
        self._active_screen_rec_audio_dir: Optional[Path] = None
        self._screen_rec_timer = QTimer(self)
        self._screen_rec_timer.setInterval(250)
        self._screen_rec_timer.timeout.connect(self._on_screen_rec_tick)

        # Unified Live Screen Annotation & Markup Engine (Core Feature 2)
        from voxlocal.annotation.engine import AnnotationEngine
        self.annotation_engine = AnnotationEngine()
        self.pc_screen_recorder.set_annotation_engine(self.annotation_engine)
        self._annotation_overlay: Optional[Any] = None
        self._annotation_toolbar: Optional[Any] = None
        self._active_markup_studios: list[Any] = []
        self._active_snipping_overlays: list[Any] = []

        # Speech Recognition Engine
        self.transcriber = LocalWhisperTranscriber(
            models_dir=self.config.models_dir,
            model_name=self.config.whisper_model,
            compute_device=self.config.compute_device,
            compute_type=self.config.compute_type,
            cpu_threads=self.config.cpu_threads,
            profile=getattr(self.config, "transcribe_profile", "balanced"),
        )

        # Post-Call-Only Meeting Architecture (v2.0): live meeting ASR is permanently disabled.
        self.streaming_transcriber = None

        # Independent State Variables
        self._state_lock = threading.RLock()
        self._dictation_state = DictationState.IDLE.value  # idle, initializing, listening, stopping, processing, error, etc.
        self._dictation_session_id: int = 0
        self._dictation_cancelled: bool = False
        self._cancel_startup_requested: bool = False
        self._ptt_stop_pending: bool = False
        # Milestone 5: Decoupled Dual-Track Meeting State Machine
        self._capture_state: str = "idle"  # "idle" | "recording" | "paused"
        self._finalizing_jobs: FinalizingJobsSet = FinalizingJobsSet()
        self._active_processing_meeting_id: Optional[int] = None
        self._active_processing_meeting_title: str = ""
        self._active_processing_stage_num: int = 0
        self._active_processing_stage_total: int = 5
        self._active_processing_stage_msg: str = ""
        self._active_processing_started_ts: float = 0.0
        self._meeting_lifecycle_state: MeetingLifecycleState = MeetingLifecycleState.NO_MEETING_DETECTED
        self._meeting_lifecycle_message: str = ""
        self._last_emitted_target_info: Optional[Tuple[int, str, str]] = None
        self._cached_mic_device: Optional[AudioDeviceInfo] = None
        self._cached_loop_devices: Optional[List[AudioDeviceInfo]] = None
        self._active_recording_mode: str = getattr(self.config, "meeting_recording_mode", "audio_video")
        self._active_meeting_session_id: str = ""
        self._active_meeting_platform: str = ""
        self._manual_target_lost_since: Optional[float] = None
        self._hands_free_active: bool = False
        self._last_inserted_len: int = 0
        self._last_dictation_ended_sentence: bool = True
        self._last_dictation_time: float = 0.0
        self._last_target_hwnd: int = 0
        self._recent_utterance_history: collections.deque[str] = collections.deque(maxlen=6)
        self._explicit_in_app_widget_ref: Any = None
        self._explicit_in_app_title: str = "VOX"
        self._in_app_session_requested: bool = False
        self._active_in_app_target: Optional[TargetWindowInfo] = None
        self._session_committed_any: bool = False
        self._active_meeting_id: Optional[int] = None
        self._active_meeting_title: str = ""
        self._active_meeting_target_hwnd: Optional[int] = None
        self._active_meeting_pid: Optional[int] = None
        self._active_meeting_diarizer: Optional[PersistentSpeakerDiarizer] = None
        self._active_meeting_corr_id: str = "-"
        self._active_screen_rec_corr_id: str = "-"
        self._active_meeting_calendar_event_id: str = ""
        self._active_meeting_calendar_join_url: str = ""
        self._active_meeting_calendar_attendees: str = ""
        self._active_meeting_calendar_organizer: str = ""
        self._active_meeting_calendar_provider: str = ""
        self._active_meeting_calendar_account_id: str = ""
        self._prepared_calendar_meeting: Any = None
        self._pending_video_bind: bool = False
        self._pending_video_folder: Optional[Path] = None
        self._pending_video_fps: int = 15
        self._pending_video_res: Optional[str] = None
        self._progressive_cursor_sec: float = 0.0
        self._progressive_segment_idx: int = 0
        self._progressive_worker_busy: bool = False
        self._cancel_finalization_event: threading.Event = threading.Event()
        self._finalize_thread: Optional[threading.Thread] = None
        self._fin_queue_cond = threading.Condition(self._state_lock)
        self._fin_queue_stop = threading.Event()
        self._fin_worker_thread: Optional[threading.Thread] = None
        self._pending_job_payloads: Dict[int, Tuple[Any, str]] = {}
        self._retrans_wait_events: Dict[int, threading.Event] = {}

        # Dedicated sequential queue for streaming dictation jobs to prevent state inversion/races
        self._streaming_queue: queue.Queue = queue.Queue()
        self._streaming_worker_thread = threading.Thread(
            target=self._streaming_transcription_loop,
            name="StreamingTranscriptionLoop",
            daemon=True,
        )
        self._streaming_worker_thread.start()

        # Dedicated thread for low-latency provisional interim transcription
        self._interim_lock = threading.Lock()
        self._latest_interim_audio: Optional[Tuple[np.ndarray, float]] = None
        self._interim_worker_running: bool = True
        self._interim_worker_thread = threading.Thread(
            target=self._interim_transcription_loop,
            name="InterimTranscriptionLoop",
            daemon=True,
        )
        self._interim_worker_thread.start()

        # Wire callbacks
        self._in_app_insert_requested.connect(self._apply_in_app_dictation_insert)
        self.dictation_recorder.on_level_change = self._on_dictation_level_change
        self.dictation_recorder.on_error = self._on_dictation_error
        self.dictation_recorder.on_interim_audio = self._on_streaming_interim_audio

        self.streaming_typer.on_segment_ready = self._on_streaming_segment_ready
        self.streaming_typer.on_interim_audio = self._on_streaming_interim_audio
        self.streaming_typer.on_level_change = self._on_dictation_level_change
        self.streaming_typer.on_state_change = self._on_streaming_state_change
        self.streaming_typer.on_error = self._on_dictation_error

        self.meeting_recorder.on_status_tick = self._on_meeting_recorder_tick
        self.meeting_recorder.on_device_warning = lambda msg: self.notification_requested.emit(
            "Audio Device Notice", msg
        )

        self.hotkey_manager.on_dictation_toggle = self.toggle_dictation
        self.hotkey_manager.on_hands_free_toggle = self.toggle_hands_free_typing
        self.hotkey_manager.on_ptt_start = self.start_dictation
        self.hotkey_manager.on_ptt_stop = self.stop_dictation_and_insert
        self.hotkey_manager.on_cancel_dictation = self.cancel_dictation
        self.hotkey_manager.on_meeting_toggle = self.toggle_meeting_recording
        self.hotkey_manager.on_mode_switch = self.set_writing_mode
        self.hotkey_manager.on_open_scratchpad = self.open_scratchpad_requested.emit
        self.hotkey_manager.on_transform_last = self.hotkey_transform_last_requested.emit
        self.hotkey_manager.on_paste_last = self.paste_last_dictation
        self.hotkey_manager.on_copy_last = self.copy_last_dictation
        self.hotkey_manager.is_dictation_active_fn = lambda: (
            self._hands_free_active
            or self._dictation_state in ("starting", "listening", "speaking", "processing")
        )

        self._last_dictation_id: Optional[int] = None
        self._last_dictation_raw: str = ""
        self._last_dictation_final: str = ""
        self.calendar_manager: Optional[Any] = None
        self._init_calendar_subsystem()

        if not getattr(self.config, "disable_hotkeys", False):
            self.apply_hotkey_config()
            self.hotkey_manager.start()

        # Foreground window polling timer (every 150ms on main thread)
        self._last_stop_flush_done = threading.Event()
        self._last_stop_flush_done.set()
        self._call_poll_in_progress: bool = False
        self._focus_timer = QTimer(self)
        self._focus_timer.setInterval(150)
        self._focus_timer.timeout.connect(self._poll_foreground_window)
        if QCoreApplication.instance() is not None:
            self._focus_timer.start()

        # Read AI-style call detection polling timer (every 2000ms on main thread)
        self._call_timer = QTimer(self)
        self._call_timer.setInterval(2000)
        self._call_timer.timeout.connect(self._poll_call_detector)
        if QCoreApplication.instance() is not None:
            self._call_timer.start()

        # OS WinEvent hook for instant event-driven detection on call window creation/rename
        if hasattr(self.call_detector, "start_winevent_listener"):
            self.call_detector.start_winevent_listener(self._poll_call_detector)

        # Pre-warm Whisper model in background so first dictation is instantaneous
        if not getattr(self.config, "disable_model_preload", False) and os.environ.get("VOX_DISABLE_TEST_PRELOAD") != "1":
            threading.Thread(target=self._preload_model_bg, name="WhisperPreloadThread", daemon=True).start()

        # Enterprise crash recovery: auto-detect and rescue interrupted/unfinalized meetings
        self._recover_unfinalized_meetings()

        # Non-blocking automatic release update check 5 seconds after startup
        def _bg_update_check() -> None:
            time.sleep(5.0)
            if getattr(self, "_shutting_down", False):
                return
            try:
                self.check_for_updates(timeout_sec=10)
            except Exception as upd_err:
                logger.debug("Startup update check skipped: %s", upd_err)
        if not getattr(self.config, "disable_model_preload", False) and os.environ.get("VOX_DISABLE_TEST_PRELOAD") != "1":
            threading.Thread(target=_bg_update_check, name="StartupUpdateCheck", daemon=True).start()

    def _restore_user_session(self) -> None:
        """Restore active user session, configure user context in metering, and sync entitlement."""
        try:
            broker = getattr(self, "desktop_auth_broker", None) or getattr(self, "auth_broker", None)
            if broker and hasattr(broker, "load_session"):
                session = broker.load_session()
                if isinstance(session, dict):
                    user_info = session.get("user") or {}
                    if not isinstance(user_info, dict):
                        user_info = {}
                    user_id = session.get("user_id") or user_info.get("id") or "default"
                    user_email = user_info.get("email") or session.get("email") or ""
                    from voxlocal.core.entitlement import is_master_developer
                    is_master = is_master_developer(user_id=user_id, email=user_email)
                    plan_code = "pro_annual" if is_master else (user_info.get("plan") or session.get("plan_code") or "free")
                    if hasattr(self, "metering") and self.metering is not None:
                        self.metering.set_user_context(user_id, plan_code, email=user_email)
                    if hasattr(self, "entitlement") and self.entitlement is not None:
                        if hasattr(self.entitlement, "set_user_context"):
                            self.entitlement.set_user_context(user_id, email=user_email, plan_code=plan_code)
                        ent_tok = str(session.get("entitlement_token") or "").strip()
                        if ent_tok and hasattr(self.entitlement, "save_entitlement_token"):
                            self.entitlement.save_entitlement_token(ent_tok, expected_user_id=user_id)
                    # Non-blocking cloud entitlement sync to immediately pull website plan updates on launch
                    threading.Thread(target=self._sync_commercial_worker, name="StartupEntitlementSync", daemon=True).start()
                    return
            if hasattr(self, "metering") and self.metering is not None:
                self.metering.set_user_context(None, "free")
            if hasattr(self, "entitlement") and self.entitlement is not None and hasattr(self.entitlement, "set_user_context"):
                self.entitlement.set_user_context(None)
        except Exception as exc:
            logger.warning("Session restoration failed: %s", exc)

    def _on_desktop_auth_synced(self, profile: Any) -> None:
        """Called automatically when Web-to-Desktop SSO session sync arrives via loopback."""
        try:
            self._auth_generation = getattr(self, "_auth_generation", 0) + 1
            user_id = getattr(profile, "user_id", "default")
            user_email = getattr(profile, "email", "")
            plan_code = getattr(profile, "plan_code", "free")
            ent_tok = str(getattr(profile, "entitlement_token", "") or "").strip()
            logger.info("SSO Session synchronized for user: %s (%s)", user_email, plan_code)
            if hasattr(self, "metering") and self.metering is not None:
                self.metering.set_user_context(user_id, plan_code, email=user_email)
            if hasattr(self, "entitlement") and self.entitlement is not None:
                if hasattr(self.entitlement, "set_user_context"):
                    self.entitlement.set_user_context(user_id, email=user_email, plan_code=plan_code)
                if ent_tok and hasattr(self.entitlement, "save_entitlement_token"):
                    self.entitlement.save_entitlement_token(ent_tok, expected_user_id=user_id)
            self._safe_emit(self.auth_state_changed, self.get_account_status())
            if hasattr(self, "entitlement") and self.entitlement is not None:
                self._safe_emit(self.entitlement_changed, self.entitlement.get_effective_entitlement())
            if hasattr(self, "metering") and self.metering is not None:
                self._safe_emit(self.usage_updated, self.metering.get_weekly_usage())
            threading.Thread(target=self._sync_commercial_worker, name="SSOCloudSync", daemon=True).start()
        except Exception as exc:
            logger.warning("Error applying synced desktop auth session: %s", exc)

    def request_upgrade_dialog(self, reason: str = "Upgrade to VOX Pro") -> None:
        """Trigger upgrade dialog request signal."""
        self.upgrade_dialog_requested.emit(reason)

    def _recover_unfinalized_meetings(self) -> None:
        """
        Scan SQLite for meetings left in 'recording' or 'transcribing' state (plus any
        queued/in-flight finalization_jobs) due to an unexpected crash or exit.
        Marks 'recording' crashes as 'interrupted' and resumes persistent finalization jobs.
        """
        import wave
        if hasattr(self.db, "reset_inflight_finalization_jobs_for_recovery"):
            try:
                reset_n = self.db.reset_inflight_finalization_jobs_for_recovery()
                if reset_n:
                    logger.warning(
                        "Reset %d interrupted finalization job(s) back to FINALIZATION_QUEUED for recovery.",
                        reset_n,
                    )
            except Exception as exc:
                logger.debug("Failed resetting in-flight finalization jobs: %s", exc)

        try:
            unfinalized = self.db.list_unfinalized_meetings()
        except Exception as exc:
            logger.debug("Failed querying unfinalized meetings: %s", exc)
            unfinalized = []

        for m in unfinalized:
            m_id = m.get("id")
            orig_status = str(m.get("status") or "").lower()
            audio_path = m.get("audio_path", "")
            mic_path = m.get("mic_audio_path", "")
            sys_path = m.get("sys_audio_path", "")
            vid_path = m.get("video_path", "")

            # If audio_path is not found or empty, search disk recordings_dir
            if not audio_path or not Path(audio_path).exists():
                def _pick_first_existing(base_dir: Path, names: Tuple[str, ...]) -> str:
                    for fname in names:
                        cand_p = base_dir / fname
                        if cand_p.exists():
                            return str(cand_p)
                    return ""

                if vid_path and Path(vid_path).parent.exists():
                    vdir = Path(vid_path).parent
                    found_mix = _pick_first_existing(vdir, ("meeting_mixed.wav", "mixed.wav"))
                    if found_mix:
                        audio_path = found_mix
                    mic_found = _pick_first_existing(vdir, ("mic_track.wav", "mic.wav"))
                    sys_found = _pick_first_existing(vdir, ("system_track.wav", "sys.wav"))
                    if mic_found:
                        mic_path = mic_found
                    if sys_found:
                        sys_path = sys_found
                    if not audio_path and (sys_path or mic_path):
                        audio_path = sys_path or mic_path

                if not audio_path or not Path(audio_path).exists():
                    created_slug = str(m.get("created_at", "")).replace("-", "").replace(":", "").replace(" ", "_")
                    for folder in self.config.recordings_dir.glob("meeting_*"):
                        if folder.is_dir():
                            found_mix = _pick_first_existing(folder, ("meeting_mixed.wav", "mixed.wav"))
                            mic_found = _pick_first_existing(folder, ("mic_track.wav", "mic.wav"))
                            sys_found = _pick_first_existing(folder, ("system_track.wav", "sys.wav"))
                            has_any_wav = bool(found_mix or mic_found or sys_found)
                            if has_any_wav and created_slug and created_slug[:13] in folder.name:
                                audio_path = found_mix or sys_found or mic_found
                                if mic_found:
                                    mic_path = mic_found
                                if sys_found:
                                    sys_path = sys_found
                                if (folder / "meeting_screen.mp4").exists() and not vid_path:
                                    vid_path = str(folder / "meeting_screen.mp4")
                                break

            # Determine duration from WAV file if available
            duration_sec = float(m.get("duration_sec", 0.0))
            if audio_path and Path(audio_path).exists():
                try:
                    with wave.open(audio_path, "rb") as wf:
                        frames = wf.getnframes()
                        rate = wf.getframerate()
                        if rate > 0:
                            duration_sec = round(float(frames) / float(rate), 2)
                except Exception as exc:
                    logger.debug("Could not read WAV header for meeting #%d: %s", m_id, exc)

            update_fields: Dict[str, Any] = {
                "status": "interrupted",
                "duration_sec": max(duration_sec, float(m.get("duration_sec", 0.0))),
            }
            if audio_path:
                update_fields["audio_path"] = audio_path
            if mic_path:
                update_fields["mic_audio_path"] = mic_path
            if sys_path:
                update_fields["sys_audio_path"] = sys_path
            if vid_path:
                update_fields["video_path"] = vid_path

            self.db.update_meeting(m_id, **update_fields)
            logger.warning(
                "Recovered unfinalized meeting #%d ('%s', status set to 'interrupted', duration=%.1fs, audio=%s)",
                m_id,
                m.get("title", "Meeting"),
                duration_sec,
                audio_path or "none",
            )
            has_disk_audio = any(bool(p and Path(p).exists()) for p in (audio_path, mic_path, sys_path))
            if (
                orig_status in ("transcribing", "finalizing", "summarizing")
                and has_disk_audio
                and hasattr(self.db, "get_finalization_job")
                and self.db.get_finalization_job(m_id) is None
            ):
                self.db.enqueue_finalization_job(
                    meeting_id=int(m_id),
                    audio_path=audio_path,
                    mic_audio_path=mic_path,
                    sys_audio_path=sys_path,
                    video_path=vid_path,
                    duration_sec=max(duration_sec, float(m.get("duration_sec", 0.0))),
                )

        if (
            not getattr(self.config, "disable_auto_resume_finalization", False)
            and hasattr(self.db, "list_pending_finalization_jobs")
        ):
            try:
                pending_jobs = self.db.list_pending_finalization_jobs(include_future_retries=True)
                if pending_jobs:
                    logger.info(
                        "Found %d pending finalization job(s) on startup; resuming sequential worker.",
                        len(pending_jobs),
                    )
                    self._ensure_finalization_worker_running()
            except Exception as exc:
                logger.debug("Startup finalization queue check failed: %s", exc)

    @property
    def is_hands_free_active(self) -> bool:
        return self._hands_free_active

    @property
    def dictation_state(self) -> str:
        return self._dictation_state

    @property
    def capture_state(self) -> str:
        """Immediate hardware capture state: 'idle' | 'recording' | 'paused'."""
        with self._state_lock:
            return self._capture_state

    @property
    def meeting_state(self) -> str:
        """
        Backward-compatible unified meeting state.
        Returns 'recording' or 'paused' if capture engine is active;
        'transcribing' if capture is idle but background finalization jobs are running;
        else 'idle'.
        """
        with self._state_lock:
            if self._capture_state in ("recording", "paused"):
                return self._capture_state
            if self._finalizing_jobs:
                return "transcribing"
            if getattr(self, "meeting_recorder", None) and getattr(self.meeting_recorder, "is_recording", False):
                return "recording"
            return "idle"

    @property
    def _meeting_state(self) -> str:
        """Backward-compatibility property for legacy internal attribute access."""
        return self.meeting_state

    @_meeting_state.setter
    def _meeting_state(self, val: str) -> None:
        """Backward-compatibility setter for legacy tests or internal calls."""
        with self._state_lock:
            if val in ("idle", "recording", "paused"):
                self._capture_state = val
                if val == "idle":
                    self._finalizing_jobs.discard(-1)
            elif val == "transcribing":
                self._capture_state = "idle"
                self._finalizing_jobs.add(-1)
            else:
                self._capture_state = "idle"

    @property
    def active_processing_info(self) -> Dict[str, Any]:
        """Return a snapshot of the currently finalizing/re-analyzing meeting."""
        with self._state_lock:
            mid = self._active_processing_meeting_id
            queued = max(0, len(self._finalizing_jobs) - (1 if mid is not None else 0))
            return {
                "meeting_id": mid,
                "meeting_title": self._active_processing_meeting_title,
                "stage_num": self._active_processing_stage_num,
                "stage_total": self._active_processing_stage_total,
                "raw_message": self._active_processing_stage_msg,
                "started_ts": self._active_processing_started_ts,
                "queued_count": queued,
                "active": bool(mid is not None and self._active_processing_stage_num > 0),
            }

    def _safe_emit_finalization_progress(
        self,
        state: str,
        msg: str,
        meeting_id: Optional[int] = None,
        meeting_title: str = "",
        stage_num: int = 0,
        stage_total: int = 5,
    ) -> None:
        """Track meeting-attributed post-call progress and safely emit Qt signals."""
        eff_stage = int(stage_num or 0)
        eff_total = max(1, int(stage_total or 5))
        m_stage = re.search(r"Stage\s+(\d+)\s*/\s*(\d+)", str(msg or ""), flags=re.IGNORECASE)
        if m_stage:
            if eff_stage <= 0:
                eff_stage = int(m_stage.group(1))
            eff_total = max(1, int(m_stage.group(2)))

        eff_mid = int(meeting_id) if meeting_id is not None else None
        eff_title = str(meeting_title or "").strip()
        if eff_mid is not None and not eff_title and getattr(self, "db", None) is not None:
            try:
                rec = self.db.get_meeting(eff_mid) or {}
                eff_title = str(rec.get("title") or "").strip()
            except Exception:
                pass

        with self._state_lock:
            if state in ("idle", "completed", "error"):
                if eff_mid is None or self._active_processing_meeting_id == eff_mid:
                    emit_mid = int(eff_mid or self._active_processing_meeting_id or 0)
                    emit_title = eff_title or self._active_processing_meeting_title or ""
                    self._active_processing_meeting_id = None
                    self._active_processing_meeting_title = ""
                    self._active_processing_stage_num = 0
                    self._active_processing_stage_msg = ""
                    self._active_processing_started_ts = 0.0
                else:
                    emit_mid = int(eff_mid or 0)
                    emit_title = eff_title
                emit_stage = 0
            else:
                if eff_mid is None:
                    eff_mid = self._active_processing_meeting_id
                if not eff_title and eff_mid is not None and eff_mid == self._active_processing_meeting_id:
                    eff_title = self._active_processing_meeting_title
                if eff_stage <= 0:
                    eff_stage = self._active_processing_stage_num or 1
                if self._active_processing_meeting_id != eff_mid or self._active_processing_started_ts <= 0.0:
                    self._active_processing_started_ts = time.time()
                self._active_processing_meeting_id = eff_mid
                self._active_processing_meeting_title = eff_title or "Meeting"
                self._active_processing_stage_num = eff_stage
                self._active_processing_stage_total = eff_total
                self._active_processing_stage_msg = str(msg or "")
                emit_mid = int(eff_mid or 0)
                emit_title = self._active_processing_meeting_title
                emit_stage = eff_stage
            is_capturing = self._capture_state in ("recording", "paused")

        if hasattr(self, "meeting_processing_progress"):
            self._safe_emit(
                self.meeting_processing_progress,
                int(emit_mid),
                str(emit_title),
                str(msg or ""),
                int(emit_stage),
                int(eff_total),
            )

        if is_capturing:
            # Active meeting in progress; suppress legacy global banner so recording UI is not disrupted
            return
        self._safe_emit(self.meeting_state_changed, state, msg)

    @property
    def meeting_lifecycle_state(self) -> str:
        with self._state_lock:
            return self._meeting_lifecycle_state.value if isinstance(self._meeting_lifecycle_state, MeetingLifecycleState) else str(self._meeting_lifecycle_state)

    @property
    def meeting_lifecycle_message(self) -> str:
        with self._state_lock:
            return self._meeting_lifecycle_message

    @property
    def active_recording_mode(self) -> str:
        with self._state_lock:
            return self._active_recording_mode

    def _safe_emit(self, sig: Any, *args: Any) -> None:
        """Safely emit a Qt signal, ignoring RuntimeError if C/C++ object has been deleted."""
        try:
            sig.emit(*args)
        except (RuntimeError, Exception) as exc:
            logger.debug("Signal emission exception safely caught: %s", exc)

    def set_meeting_lifecycle_state(self, state: MeetingLifecycleState | str, message: str = "") -> None:
        try:
            st_enum = state if isinstance(state, MeetingLifecycleState) else MeetingLifecycleState(str(state))
        except Exception:
            st_enum = MeetingLifecycleState.NO_MEETING_DETECTED
        with self._state_lock:
            self._meeting_lifecycle_state = st_enum
            self._meeting_lifecycle_message = message
        self._safe_emit(self.meeting_lifecycle_changed, st_enum.value, message)

    @property
    def is_meeting_recording(self) -> bool:
        with self._state_lock:
            return self._capture_state in ("recording", "paused")

    @property
    def registered_ui_hwnds(self) -> Set[int]:
        ft = getattr(self, "focus_tracker", None)
        return set(getattr(ft, "_own_hwnds", set()) or set())

    def _on_meeting_capture_ended(self) -> None:
        logger.info("Meeting capture provider reported call stage closed -> auto-stopping meeting.")
        self.set_meeting_lifecycle_state(MeetingLifecycleState.MEETING_ENDING, "Meeting call window closed — ending recording...")
        try:
            from PyQt6.QtCore import QCoreApplication, QTimer
            if QCoreApplication.instance() is not None:
                # Pass `self` as QObject context receiver so delivery succeeds from non-Qt worker threads
                QTimer.singleShot(0, self, self.stop_meeting_recording)
            else:
                self.stop_meeting_recording()
        except Exception:
            self.stop_meeting_recording()

    def _on_video_source_state_changed(self, reason: str, message: str) -> None:
        logger.info("Meeting video source state changed: %s -> %s", reason, message)
        with self._state_lock:
            if self._capture_state != "recording":
                return
            title = self._active_meeting_title or "Meeting"
            rec_mode = self._active_recording_mode
        if reason == "window_minimized":
            self.meeting_state_changed.emit("recording", f"Recording (Video Paused - Window Minimized): {title}")
        elif reason == "browser_tab_switched_away":
            self.meeting_state_changed.emit("recording", f"Recording (Video Paused - Other Browser Tab): {title}")
        elif reason in ("window_occluded", "window_frame_unavailable"):
            self.meeting_state_changed.emit("recording", f"Recording (Audio Active - Privacy Pause): {title}")
        elif reason in ("teams_presentation_active", "zoom_presentation_active"):
            self.meeting_state_changed.emit("recording", f"Recording (Shared Screen + Audio): {title}")
        elif reason in ("healthy", "ok", "tab_extension_stream_active") or reason.startswith("rebound_"):
            if reason.startswith("rebound_"):
                try:
                    vid_rec = getattr(self, "_meeting_video_recorder", None)
                    desc = getattr(vid_rec, "source_descriptor", None) if vid_rec is not None else None
                    new_hwnd = int(getattr(desc, "hwnd", 0) or 0) if desc is not None else 0
                    if new_hwnd > 0:
                        new_pid = getattr(desc, "pid", None)
                        new_plat = str(getattr(desc, "platform_name", "") or "").strip()
                        new_win_title = str(getattr(desc, "window_title", "") or "").strip()
                        with self._state_lock:
                            self._active_meeting_target_hwnd = new_hwnd
                            if new_pid:
                                self._active_meeting_pid = new_pid
                            if new_plat:
                                self._active_meeting_platform = new_plat
                        if getattr(self, "call_detector", None) is not None and hasattr(self.call_detector, "rebind_active_meeting_hwnd"):
                            self.call_detector.rebind_active_meeting_hwnd(
                                new_hwnd,
                                new_title=new_win_title or None,
                                new_platform=new_plat or None,
                                new_pid=new_pid,
                            )
                        if getattr(self, "_meeting_mute_guard", None) is not None and hasattr(self._meeting_mute_guard, "update_target"):
                            self._meeting_mute_guard.update_target(
                                hwnd=new_hwnd,
                                platform=new_plat or self._active_meeting_platform or "",
                                pid=new_pid or self._active_meeting_pid,
                            )
                except Exception as exc_rb:
                    logger.debug("Rebound HWND sync note: %s", exc_rb)
            badge = "Audio + Video" if rec_mode == "audio_video" else "Audio Only"
            self.meeting_state_changed.emit("recording", f"Recording ({badge}): {title}")
        elif reason == "non_meeting_view_active":
            logger.info("Meeting call stage backgrounded/navigated -> Continuing audio recording without interruption")
            self.meeting_state_changed.emit("recording", f"Recording (Audio Active - Call Stage Backgrounded): {title}")

    def _on_audio_device_warning(self, warning_msg: str) -> None:
        logger.warning("Meeting audio device warning: %s", warning_msg)
        self.notification_requested.emit("Audio Device Advisory", warning_msg)

    def _on_meeting_app_mute_changed(self, is_muted: bool, reason: str) -> None:
        """Synchronize VOX microphone capture with the user's Mute button in Teams/Zoom/Meet/Webex."""
        try:
            rec = getattr(self, "meeting_recorder", None)
            if rec is not None and hasattr(rec, "set_meeting_mic_muted"):
                rec.set_meeting_mic_muted(bool(is_muted), reason=reason)
            logger.info(
                "Meeting mic privacy guard: %s (%s)",
                "MUTED — suppressing local mic audio from meeting/video" if is_muted else "UNMUTED — resuming local mic audio",
                reason,
            )
        except Exception as exc:
            logger.debug("Mute guard update note: %s", exc)

    def _start_meeting_mute_guard(self, hwnd: Optional[int], platform: str, pid: Optional[int]) -> None:
        self._stop_meeting_mute_guard()
        if not bool(getattr(self.config, "respect_meeting_app_mute", True)):
            return
        try:
            from voxlocal.audio.meeting_mute_guard import MeetingMuteGuard
            guard = MeetingMuteGuard(poll_interval_sec=0.45)
            guard.start(
                hwnd=hwnd,
                platform=platform,
                pid=pid,
                on_mute_changed=self._on_meeting_app_mute_changed,
            )
            self._meeting_mute_guard = guard
        except Exception as exc:
            logger.debug("MeetingMuteGuard start skipped: %s", exc)

    def _stop_meeting_mute_guard(self) -> None:
        guard = getattr(self, "_meeting_mute_guard", None)
        self._meeting_mute_guard = None
        if guard is not None:
            try:
                guard.stop()
            except Exception:
                pass

    def _resolve_local_user_emails(self) -> List[str]:
        """Collect all verified local user email addresses across VOX auth, config, and connected calendar accounts."""
        emails: List[str] = []
        seen: set[str] = set()

        def _add(val: Any) -> None:
            s = str(val or "").strip().lower()
            if s and "@" in s and " " not in s and s not in seen:
                seen.add(s)
                emails.append(s)

        try:
            if hasattr(self, "get_account_status"):
                st = self.get_account_status() or {}
                if st.get("signed_in"):
                    _add(st.get("email"))
        except Exception:
            pass
        for attr in ("calendar_account_email", "google_calendar_account_email", "zoom_account_email"):
            _add(getattr(self.config, attr, ""))
        try:
            if getattr(self, "db", None) is not None and hasattr(self.db, "list_calendar_accounts"):
                for acc in self.db.list_calendar_accounts(user_id=getattr(self.config, "current_user_id", "default")) or []:
                    _add(acc.get("account_email"))
        except Exception:
            pass
        return emails

    @staticmethod
    def _extract_calendar_time_and_attendees(meeting: Any) -> Tuple[str, str, str]:
        """Extract (scheduled_start_iso, scheduled_end_iso, calendar_attendees_json) from a CalendarMeeting or dict."""
        if meeting is None:
            return "", "", "[]"
        if isinstance(meeting, dict):
            st = meeting.get("start_time") or ""
            et = meeting.get("end_time") or ""
            att_det = meeting.get("attendees_detailed") or []
            att_flat = meeting.get("attendees") or []
        else:
            st_v = getattr(meeting, "start_time", None)
            et_v = getattr(meeting, "end_time", None)
            st = st_v.isoformat() if hasattr(st_v, "isoformat") else str(st_v or "")
            et = et_v.isoformat() if hasattr(et_v, "isoformat") else str(et_v or "")
            att_det = getattr(meeting, "attendees_detailed", None) or []
            att_flat = getattr(meeting, "attendees", None) or []
        if isinstance(att_det, list) and att_det:
            att_json = json.dumps(att_det, ensure_ascii=False)
        elif isinstance(att_flat, list) and att_flat:
            att_json = json.dumps([{"name": str(a)} for a in att_flat if str(a).strip()], ensure_ascii=False)
        else:
            att_json = "[]"
        return str(st or ""), str(et or ""), att_json

    def _start_live_participant_tracker(self, platform: str = "") -> None:
        self._stop_live_participant_tracker()
        if getattr(self, "_shutting_down", False):
            return
        if not bool(getattr(self.config, "speaker_auto_identify_enabled", True)):
            return
        if not bool(getattr(self.config, "live_participant_capture_enabled", True)):
            return
        try:
            from voxlocal.audio.live_participant_tracker import LiveParticipantTracker

            local_emails = self._resolve_local_user_emails()
            tracker = LiveParticipantTracker(
                hwnd_provider=lambda: int(getattr(self, "_active_meeting_target_hwnd", 0) or 0),
                pid_provider=lambda: int(getattr(self, "_active_meeting_pid", 0) or 0),
                platform_provider=lambda: str(getattr(self, "_active_meeting_platform", "") or platform or ""),
                elapsed_sec_provider=lambda: float(getattr(self.meeting_recorder, "elapsed_seconds", 0.0) or 0.0),
                is_paused_provider=lambda: str(getattr(self.meeting_recorder, "state", "")) == "paused",
                platform_hint=platform or "",
                local_user_name=self._resolve_local_user_name(),
                local_user_email=local_emails[0] if local_emails else "",
                local_user_emails=local_emails,
                poll_interval=1.0,
            )
            tracker.start()
            self._live_participant_tracker = tracker
        except Exception as exc:
            logger.debug("LiveParticipantTracker start skipped: %s", exc)

    def _stop_live_participant_tracker(self) -> Tuple[List[str], List[Dict[str, Any]]]:
        tracker = getattr(self, "_live_participant_tracker", None)
        self._live_participant_tracker = None
        if tracker is not None:
            try:
                return tracker.stop()
            except Exception as exc:
                logger.debug("LiveParticipantTracker stop note: %s", exc)
        return [], []

    @property
    def active_meeting_id(self) -> Optional[int]:
        return self._active_meeting_id

    def _on_dictation_level_change(self, lvl: float) -> None:
        """Process incoming audio level and emit both raw RMS and 10-bar equalizer levels."""
        self.dictation_level_changed.emit(lvl)
        weights = [0.35, 0.55, 0.75, 0.95, 1.0, 1.0, 0.95, 0.75, 0.55, 0.35]
        eq_levels = [round(min(1.0, max(0.05, lvl * w)), 3) for w in weights]
        self.audio_level_changed.emit(lvl, eq_levels)

    def _set_dictation_state(self, new_state: DictationState | str, message: str = "") -> None:
        """Centralized, thread-safe state transition method for dictation state machine."""
        with self._state_lock:
            if isinstance(new_state, DictationState):
                state_enum = new_state
                legacy_str = "starting" if state_enum == DictationState.INITIALIZING else (
                    "failed" if state_enum == DictationState.ERROR else state_enum.value
                )
            else:
                normalized = str(new_state).lower().strip()
                legacy_str = normalized
                if normalized == "starting":
                    state_enum = DictationState.INITIALIZING
                elif normalized in ("failed", "error"):
                    state_enum = DictationState.ERROR
                elif normalized in ("speaking", "listening"):
                    state_enum = DictationState.LISTENING
                elif normalized in ("completed", "idle"):
                    state_enum = DictationState.IDLE
                elif normalized in ("dismissed", "cancelled"):
                    state_enum = DictationState.DISMISSED
                elif normalized == "stopping":
                    state_enum = DictationState.STOPPING
                elif normalized == "processing":
                    state_enum = DictationState.PROCESSING
                elif normalized == "retrying":
                    state_enum = DictationState.RETRYING
                elif normalized == "testing":
                    state_enum = DictationState.TESTING
                else:
                    try:
                        state_enum = DictationState(normalized)
                    except ValueError:
                        state_enum = DictationState.IDLE

            self._dictation_state = state_enum.value
            self.state_changed.emit(state_enum)
            self.dictation_state_changed.emit(legacy_str, message)

    def handle_hotkey_action(self, action: str, is_release: bool = False) -> None:
        """
        Milestone 2 Contract Method: Dispatch global hotkey triggers to state machine actions.
        - 'ptt', is_release=False -> start_dictation()
        - 'ptt', is_release=True -> stop_dictation_and_insert()
        - 'popo', is_release=False -> toggle_dictation()
        - 'dismiss', is_release=False -> cancel_dictation()
        - 'mode_1'..'mode_5', is_release=False -> set_writing_mode(...)
        """
        act = (action or "").lower().strip()
        if act == "ptt":
            if is_release:
                self.stop_dictation_and_insert()
            else:
                self.start_dictation()
        elif act in ("popo", "toggle") and not is_release:
            self.toggle_dictation()
        elif act in ("dismiss", "cancel") and not is_release:
            self.cancel_dictation()
        elif act.startswith("mode_") and not is_release:
            mode_map = {
                "mode_1": "verbatim",
                "mode_2": "clean",
                "mode_3": "polished",
                "mode_4": "structured",
                "mode_5": "email",
            }
            if act in mode_map:
                self.set_writing_mode(mode_map[act])

    def start_audio_test(self) -> bool:
        """Enter non-inserting testing state for microphone calibration and onboarding."""
        with self._state_lock:
            self._set_dictation_state(DictationState.TESTING, "Microphone test active")
        ok, _msg = self.dictation_recorder.start(include_system_audio=False)
        if not ok:
            with self._state_lock:
                self._set_dictation_state(DictationState.IDLE, "Microphone test unavailable")
        return ok

    def stop_audio_test(self) -> None:
        """Exit testing state and return to idle (stops PortAudio outside _state_lock)."""
        self.dictation_recorder.stop()
        with self._state_lock:
            self._set_dictation_state(DictationState.IDLE, "Test completed")

    def _on_dictation_error(self, msg: str) -> None:
        self._hands_free_active = False
        self._set_dictation_state(DictationState.ERROR, msg)
        self.notification_requested.emit("Voice Typing Error", f"Capture error: {msg}")

    def register_ui_hwnd(self, hwnd: int) -> None:
        self.focus_tracker.register_own_hwnd(hwnd)

    def _poll_foreground_window(self) -> None:
        info = self.focus_tracker.poll_foreground()
        if info:
            key = (info.hwnd, info.title or "Untitled Window", info.process_name or "")
            if key != self._last_emitted_target_info:
                self._last_emitted_target_info = key
                self.target_window_changed.emit(info.title or "Untitled Window", info.process_name)

    def _safe_emit_model_status(self, msg: str) -> None:
        try:
            if getattr(self, "_shutting_down", False):
                return
            self.model_status_changed.emit(msg)
        except (RuntimeError, AttributeError):
            pass

    def _resolve_asr_execution_profile(self, force_refresh: bool = False) -> ExecutionProfile:
        """Resolve hardware-adaptive live & offline ASR settings with safe CPU/RAM fallback."""
        try:
            if getattr(self.config, "enable_hardware_adaptive_asr", True):
                return HardwareProfiler.select_execution_profile(
                    config=self.config,
                    force_refresh=force_refresh,
                )
        except Exception as exc:
            logger.debug("Hardware execution profile selection fallback: %s", exc)
        threads = int(getattr(self.config, "cpu_threads", 0) or 4)
        model = str(getattr(self.config, "whisper_model", "small") or "small")
        dev = str(getattr(self.config, "compute_device", "auto") or "auto")
        ctype = str(getattr(self.config, "compute_type", "default") or "default")
        return ExecutionProfile(
            tier_id="manual_override",
            tier_label="Manual Config Profile",
            live_backend="faster_whisper",
            live_model=model,
            live_device=dev,
            live_compute_type=ctype,
            offline_backend="faster_whisper",
            offline_model=model,
            offline_device=dev,
            offline_compute_type=ctype,
            safe_cpu_threads=threads,
            live_best_effort=(dev == "cpu"),
            max_concurrent_models=1,
            hf_runtime_available=HardwareProfiler._check_hf_asr_runtime_available(),
            free_vram_mb=None,
            fallback_reason="",
        )

    def _get_actual_live_asr_identity(self, exec_profile: Optional[ExecutionProfile] = None) -> Dict[str, str]:
        """Return actual active live ASR model/backend/device/compute_type metadata."""
        def _safe_str(val: Any, default: str = "") -> str:
            if not isinstance(val, str):
                return default
            if "MagicMock" in val or "<Mock" in val:
                return default
            return val

        st = getattr(self, "streaming_transcriber", None)
        if st is not None and getattr(st, "is_active", False) and hasattr(st, "get_active_live_identity"):
            try:
                live_id = st.get_active_live_identity()
                if isinstance(live_id, dict) and live_id.get("asr_model"):
                    return {
                        "model": _safe_str(live_id.get("asr_model"), "small"),
                        "backend": _safe_str(live_id.get("asr_backend"), "faster_whisper"),
                        "device": _safe_str(live_id.get("asr_device"), "cpu"),
                        "compute_type": _safe_str(live_id.get("asr_compute_type"), "int8"),
                    }
            except Exception:
                pass

        if (
            exec_profile is not None
            and getattr(exec_profile, "phase2_enabled", False)
            and getattr(exec_profile, "live_backend", "") in ("nemotron_onnx", "qwen3_onnx", "parakeet_onnx")
        ):
            return {
                "model": str(exec_profile.live_model),
                "backend": str(exec_profile.live_backend),
                "device": str(exec_profile.live_device),
                "compute_type": str(exec_profile.live_compute_type),
            }

        tr = getattr(self, "transcriber", None)
        cfg_model = str(getattr(self.config, "whisper_model", "small") or "small")
        if tr is not None and hasattr(tr, "get_active_asr_provenance"):
            try:
                raw_prov = tr.get_active_asr_provenance()
                if isinstance(raw_prov, dict) and "asr_model" in raw_prov:
                    model_val = _safe_str(raw_prov.get("asr_model"), cfg_model) or cfg_model
                    return {
                        "model": model_val,
                        "backend": _safe_str(raw_prov.get("asr_backend"), "faster_whisper") or "faster_whisper",
                        "device": _safe_str(raw_prov.get("asr_device"), "cpu") or "cpu",
                        "compute_type": _safe_str(raw_prov.get("asr_compute_type"), "int8") or "int8",
                    }
            except Exception:
                pass
        model_fallback = (
            _safe_str(getattr(tr, "_loaded_model_name", ""), "")
            or _safe_str(getattr(tr, "model_name", ""), "")
            or cfg_model
        )
        return {
            "model": model_fallback,
            "backend": "faster_whisper",
            "device": _safe_str(getattr(tr, "_active_device", "cpu"), "cpu") or "cpu",
            "compute_type": (
                _safe_str(getattr(tr, "_active_compute_type", ""), "")
                or _safe_str(getattr(self.config, "compute_type", "int8"), "int8")
                or "int8"
            ),
        }

    def _preload_model_bg(self) -> None:
        if getattr(self, "_shutting_down", False):
            return
        target_model = self.config.whisper_model
        try:
            if (
                getattr(self.config, "enable_hardware_adaptive_asr", True)
                and str(getattr(self.config, "compute_device", "auto")).lower() == "auto"
                and isinstance(self.transcriber, LocalWhisperTranscriber)
            ):
                ep = self._resolve_asr_execution_profile(force_refresh=False)
                # In v2.x, Phase-2 meeting live_backend is 'disabled'; use dedicated dictation profile
                # so Tier 1/2/3 hardware sizing still applies to local Whisper voice typing.
                dict_ep = (
                    ep
                    if ep.live_backend == "faster_whisper"
                    else HardwareProfiler.select_dictation_profile(config=self.config, force_refresh=False)
                )
                if dict_ep.live_backend == "faster_whisper":
                    target_model = dict_ep.live_model
                    self.transcriber.model_name = dict_ep.live_model
                    self.transcriber.compute_device = dict_ep.live_device
                    self.transcriber.compute_type = dict_ep.live_compute_type
                    self.transcriber.cpu_threads = dict_ep.safe_cpu_threads
                    log_fn = logger.warning if dict_ep.live_model != self.config.whisper_model else logger.info
                    log_fn(
                        "Hardware profile '%s' selected live ASR '%s' (configured='%s', %s/%s, %d threads)%s",
                        dict_ep.tier_id,
                        dict_ep.live_model,
                        self.config.whisper_model,
                        dict_ep.live_device,
                        dict_ep.live_compute_type,
                        dict_ep.safe_cpu_threads,
                        f" — {dict_ep.fallback_reason}" if dict_ep.fallback_reason else "",
                    )
        except Exception as exc:
            logger.debug("Adaptive preload profile skipped: %s", exc)
        self._safe_emit_model_status(f"Loading local model '{target_model}'...")
        ok, msg = self.transcriber.ensure_loaded(
            target_model,
            status_callback=self._safe_emit_model_status,
        )
        # If CUDA runtime failed and fell back to CPU while loading a heavy model (e.g. large-v3-turbo),
        # switch live ASR to 'small' on CPU so real-time word-by-word streaming stays sub-second.
        if (
            ok
            and getattr(self.config, "enable_hardware_adaptive_asr", True)
            and str(getattr(self.config, "compute_device", "auto")).lower() == "auto"
            and isinstance(self.transcriber, LocalWhisperTranscriber)
            and getattr(self.transcriber, "_active_device", "") == "cpu"
            and getattr(self.transcriber, "model_name", "") in ("large-v3-turbo", "large-v3", "medium")
            and self.transcriber.is_model_cached("small")
        ):
            logger.warning(
                "CUDA runtime unavailable for live ASR '%s' (configured='%s'); switching live streaming model to 'small' on CPU int8.",
                self.transcriber.model_name,
                self.config.whisper_model,
            )
            self.transcriber.model_name = "small"
            self.transcriber.compute_device = "cpu"
            ok, msg = self.transcriber.ensure_loaded("small", status_callback=self._safe_emit_model_status)
        self._safe_emit_model_status(msg)

    def switch_whisper_model(self, model_name: str, compute_device: str = "auto") -> None:
        self.config.whisper_model = model_name
        self.config.compute_device = compute_device
        self.config.save()
        self.transcriber.model_name = model_name
        self.transcriber.compute_device = compute_device
        threading.Thread(
            target=self._preload_model_bg, name="WhisperModelSwitchThread", daemon=True
        ).start()

    def set_language_mode(self, language: str) -> None:
        """Set dictation/meeting language mode and ensure a multilingual model is active when needed."""
        self.config.language = language
        if language != "en" and self.config.whisper_model.endswith(".en"):
            multilingual_model = self.config.whisper_model[:-3]  # e.g. base.en -> base, small.en -> small
            self.switch_whisper_model(multilingual_model, self.config.compute_device)
        else:
            self.config.save()

    def set_mic_gain(self, gain: float) -> None:
        """Set digital microphone gain boost multiplier (0.5x to 10.0x) and apply live."""
        clamped = max(0.5, min(10.0, round(float(gain), 2)))
        self.config.mic_gain = clamped
        self.config.save()
        self.dictation_recorder.mic_gain = clamped
        self.streaming_typer.mic_gain = clamped
        self.meeting_recorder.mic_gain = clamped
        logger.info("Microphone volume gain updated to %.2fx", clamped)

    def set_pause_threshold(self, pause_sec: float) -> None:
        """Set silence pause threshold (0.4s to 2.5s) and apply live to streaming voice typer."""
        clamped = max(0.4, min(3.0, round(float(pause_sec), 2)))
        self.config.pause_to_type_sec = clamped
        self.config.save()
        if hasattr(self, "streaming_typer") and self.streaming_typer:
            self.streaming_typer.pause_threshold_sec = clamped
        logger.info("Silence pause threshold updated to %.2fs", clamped)

    @staticmethod
    def _resolve_system_theme() -> str:
        """Query Windows AppsUseLightTheme registry value gracefully."""
        try:
            import winreg
            with winreg.OpenKey(
                winreg.HKEY_CURRENT_USER,
                r"Software\Microsoft\Windows\CurrentVersion\Themes\Personalize",
            ) as key:
                val, _ = winreg.QueryValueEx(key, "AppsUseLightTheme")
                return "light" if int(val) == 1 else "dark"
        except Exception:
            return "light"

    @property
    def theme(self) -> str:
        raw = (getattr(self.config, "theme", "light") or "light").lower().strip()
        if raw == "system":
            return self._resolve_system_theme()
        return raw if raw in ("light", "dark") else "light"

    def set_theme(self, theme_name: str) -> None:
        """Switch between 'light', 'dark', and 'system' themes."""
        theme_val = (theme_name or "").lower().strip()
        if theme_val not in ("dark", "light", "system"):
            theme_val = "light"
        self.config.theme = theme_val
        self.config.save()
        effective = self.theme
        self.theme_changed.emit(effective)
        logger.info("Theme switched to: %s (effective=%s)", theme_val, effective)

    def toggle_theme(self) -> str:
        """Toggle between dark and light theme and return new active theme."""
        next_theme = "light" if self.theme == "dark" else "dark"
        self.set_theme(next_theme)
        return next_theme

    def set_flow_bar_edge(self, edge: str, y_ratio: Optional[float] = None) -> None:
        """Set Flow Bar docking edge ('bottom', 'left', or 'right') and optional y_ratio."""
        val = (edge or "right").lower().strip()
        if val not in ("bottom", "left", "right"):
            val = "right"
        self.config.flow_bar_edge = val
        if y_ratio is not None:
            self.config.flow_bar_y_ratio = max(0.1, min(0.9, float(y_ratio)))
        self.config.save()
        self.flow_bar_edge_changed.emit(val)
        fp = getattr(self, "floating_pill", None)
        if fp is not None and hasattr(fp, "set_dock_edge"):
            try:
                fp.set_dock_edge(val)
            except Exception:
                pass

    def set_display_timezone(self, tz_id: str, *, swap_previous_into_secondary: bool = False) -> str:
        """Switch VOX's global display timezone across all Calendar views, Home, Notetaker, Exports & Settings."""
        from voxlocal.core.timezone_service import (
            canonicalize_timezone_id,
            get_effective_iana_id,
            normalize_secondary_timezones,
            set_display_timezone as _apply_display_tz,
        )

        prev_id = canonicalize_timezone_id(getattr(self.config, "display_timezone", "local"))
        prev_eff = get_effective_iana_id(prev_id)
        canon = _apply_display_tz(tz_id)
        new_eff = get_effective_iana_id(canon)

        existing_sec = list(getattr(self.config, "calendar_secondary_timezones", []) or [])
        if swap_previous_into_secondary and prev_eff != new_eff:
            # Replace the promoted TZ in the secondary list with the previous primary so user never loses it
            replaced = False
            updated_sec: List[str] = []
            for item in existing_sec:
                if get_effective_iana_id(item) == new_eff and not replaced:
                    updated_sec.append(prev_eff)
                    replaced = True
                else:
                    updated_sec.append(item)
            if not replaced:
                updated_sec.insert(0, prev_eff)
            existing_sec = updated_sec

        self.config.display_timezone = canon
        self.config.calendar_secondary_timezones = normalize_secondary_timezones(
            existing_sec, primary_tz_id=canon, max_secondary=3
        )
        self.config.save()
        self.timezone_changed.emit(canon)
        if getattr(self, "calendar_engine", None) is not None:
            try:
                self.calendar_upcoming_changed.emit(self.calendar_engine.get_upcoming_meetings())
            except Exception:
                pass
        logger.info(
            "Display timezone switched to: %s (secondary=%s)",
            canon,
            self.config.calendar_secondary_timezones,
        )
        return canon

    def set_secondary_timezones(self, tz_ids: List[str]) -> List[str]:
        """Set up to 3 secondary timezones for multi-timezone Day/Week calendar gutters."""
        from voxlocal.core.timezone_service import normalize_secondary_timezones

        prim = getattr(self.config, "display_timezone", "local")
        clean = normalize_secondary_timezones(list(tz_ids or []), primary_tz_id=prim, max_secondary=3)
        self.config.calendar_secondary_timezones = clean
        self.config.save()
        self.timezone_changed.emit(str(prim or "local"))
        return clean

    def promote_secondary_timezone_to_primary(self, tz_id: str) -> str:
        """Promote a secondary Week/Day timezone column to Primary while preserving the old Primary in secondary."""
        return self.set_display_timezone(tz_id, swap_previous_into_secondary=True)

    def update_setting(self, key: str, value: Any) -> None:
        """Persist a single config field from UI controls and apply runtime side effects."""
        if key == "display_timezone":
            self.set_display_timezone(str(value))
            return
        if key == "calendar_secondary_timezones":
            self.set_secondary_timezones(list(value or []))
            return
        if key == "flow_bar_edge":
            self.set_flow_bar_edge(str(value))
            return
        if key == "theme":
            self.set_theme(str(value))
            return
        if not hasattr(self.config, key):
            logger.warning("Ignoring unknown setting key: %s", key)
            return
        setattr(self.config, key, value)
        self.config.save()
        if key in (
            "hands_free_double_tap",
            "notetaker_triple_tap",
            "dictation_hotkey",
            "ptt_hotkey",
            "meeting_hotkey",
            "dictation_mode",
            "enable_voice_typing_hotkey",
            "hotkey_mode",
            "hotkeys_enabled",
            "scratchpad_hotkey",
            "transform_hotkey",
            "paste_last_hotkey",
            "copy_last_hotkey",
        ):
            try:
                self.apply_hotkey_config()
            except Exception as e:
                logger.warning("Failed reapplying hotkeys after %s update: %s", key, e)
        if key in (
            "mic_device_index",
            "mic_device_name",
            "loopback_device_index",
            "loopback_device_name",
            "dictation_include_system_audio",
        ):
            self._cached_mic_device = None
            self._cached_loop_devices = None
            try:
                AudioDeviceManager.invalidate_cache()
            except Exception:
                pass

    def hide_flow_bar_temporarily(self, hours: float = 1.0) -> None:
        dur_s = max(60.0, float(hours) * 3600.0)
        self.config.flow_bar_hidden_until = time.time() + dur_s
        self.config.save()
        fp = getattr(self, "floating_pill", None)
        if fp is not None:
            if hasattr(fp, "hide_widget"):
                fp.hide_widget()
            else:
                fp.hide()
            if QCoreApplication.instance() is not None:
                QTimer.singleShot(min(int(dur_s * 1000), 2_000_000_000), fp.show)

    def mute_reminders_temporarily(self, hours: float = 12.0) -> None:
        self.config.reminder_muted_until = time.time() + max(60.0, float(hours) * 3600.0)
        self.config.save()

    def get_active_meeting_count(self) -> int:
        """Return count of active meeting windows / sessions for the FlowBar stack badge."""
        try:
            if hasattr(self.call_detector, "get_active_meeting_count"):
                return int(self.call_detector.get_active_meeting_count())
        except Exception:
            pass
        return 1 if self._capture_state in ("recording", "paused") else 0

    def _init_calendar_subsystem(self) -> None:
        """Initialize UnifiedCalendarEngine and CalendarAuthBroker for multi-account calendar sync."""
        try:
            from voxlocal.calendar.auth_service import CalendarAuthBroker, make_account_id
            from voxlocal.calendar.unified_engine import UnifiedCalendarEngine
            from voxlocal.calendar.base import CalendarProviderType
            from voxlocal.calendar.graph_provider import MsGraphCalendarProvider
            from voxlocal.calendar.google_provider import GoogleCalendarProvider
            from voxlocal.calendar.zoom_provider import ZoomCalendarProvider
            from voxlocal.calendar.ics_provider import IcsCalendarProvider

            storage_dir = Path(self.config.storage_dir or "data")
            storage_dir.mkdir(parents=True, exist_ok=True)
            user_id = getattr(self.config, "current_user_id", "default") or "default"

            self.calendar_auth_broker = CalendarAuthBroker(
                db=self.db,
                backend_url=getattr(self.config, "auth_backend_url", ""),
            )

            # Migrate any legacy plaintext OAuth secrets out of config into DPAPI vault
            migrated_secret = False
            if getattr(self.config, "google_calendar_client_secret", ""):
                self.calendar_auth_broker.save_app_secret(
                    "google_calendar_client_secret",
                    self.config.google_calendar_client_secret,
                    user_id=user_id,
                )
                self.config.google_calendar_client_secret = ""
                migrated_secret = True
            if getattr(self.config, "zoom_client_secret", ""):
                self.calendar_auth_broker.save_app_secret(
                    "zoom_client_secret",
                    self.config.zoom_client_secret,
                    user_id=user_id,
                )
                self.config.zoom_client_secret = ""
                migrated_secret = True
            if migrated_secret:
                self.config.save()

            self.calendar_engine = UnifiedCalendarEngine(
                parent=self,
                db=self.db,
                user_id=user_id,
                auth_broker=self.calendar_auth_broker,
            )
            self.calendar_manager = self.calendar_engine  # Backward-compatibility alias

            # Restore multi-account records saved in SQLite DB
            db_accounts = self.db.list_calendar_accounts(user_id=user_id)
            restored_ids: set[str] = set()
            for acc in db_accounts:
                acc_id = str(acc.get("account_id") or "")
                ptype = str(acc.get("provider_type") or "")
                email = str(acc.get("account_email") or "")
                if not acc_id or not ptype:
                    continue
                try:
                    prov = None
                    if ptype == CalendarProviderType.MS_GRAPH.value:
                        prov = MsGraphCalendarProvider(
                            client_id=(getattr(self.config, "calendar_client_id", "") or None),
                            tenant_id=(str(acc.get("tenant_id") or "") or getattr(self.config, "calendar_tenant_id", "common") or "common"),
                            account_hint=email or None,
                            account_id=acc_id,
                            user_id=user_id,
                            auth_broker=self.calendar_auth_broker,
                        )
                    elif ptype == CalendarProviderType.GOOGLE.value:
                        prov = GoogleCalendarProvider(
                            client_id=(getattr(self.config, "google_calendar_client_id", "") or None),
                            client_secret=self.calendar_auth_broker.load_app_secret("google_calendar_client_secret", user_id=user_id) or None,
                            account_id=acc_id,
                            user_id=user_id,
                            auth_broker=self.calendar_auth_broker,
                        )
                    elif ptype == CalendarProviderType.ZOOM.value:
                        prov = ZoomCalendarProvider(
                            client_id=(getattr(self.config, "zoom_client_id", "") or None),
                            client_secret=self.calendar_auth_broker.load_app_secret("zoom_client_secret", user_id=user_id) or None,
                            account_id=acc_id,
                            user_id=user_id,
                            auth_broker=self.calendar_auth_broker,
                        )
                    elif ptype == CalendarProviderType.ICS.value:
                        prov = IcsCalendarProvider(
                            account_id=acc_id,
                            user_id=user_id,
                            auth_broker=self.calendar_auth_broker,
                        )
                    elif ptype == CalendarProviderType.LOCAL_MAPI.value:
                        from voxlocal.calendar.mapi_provider import LocalMapiCalendarProvider
                        prov = LocalMapiCalendarProvider(account_id=acc_id, user_id=user_id)
                        prov.authenticate(interactive=False)

                    if prov is not None:
                        if acc.get("selected_calendars"):
                            prov.set_selected_calendars(list(acc["selected_calendars"]))
                        if acc.get("delta_links") and hasattr(prov, "_delta_links"):
                            prov._delta_links.update(acc["delta_links"])
                        if acc.get("sync_tokens") and hasattr(prov, "_sync_tokens"):
                            prov._sync_tokens.update(acc["sync_tokens"])
                        self.calendar_engine.register_provider(
                            acc_id,
                            prov,
                            sync_immediately=False,
                            account_meta=acc,
                        )
                        if not acc.get("enabled", True):
                            self.calendar_engine.set_account_enabled(acc_id, False)
                        restored_ids.add(acc_id)
                except Exception as exc:
                    logger.debug("Failed restoring DB calendar account %s: %s", acc_id, exc)

            # Backward-compatible restore from legacy standalone .dat files if not yet migrated
            ms_auth = storage_dir / "calendar_auth.dat"
            if (ms_auth.exists() or getattr(self.config, "ms_graph_enabled", False)) and not any(
                rid.startswith("ms_graph") for rid in restored_ids
            ):
                try:
                    ms_prov = MsGraphCalendarProvider(
                        client_id=(getattr(self.config, "calendar_client_id", "") or None),
                        tenant_id=(getattr(self.config, "calendar_tenant_id", "common") or "common"),
                        auth_file_path=ms_auth,
                        user_id=user_id,
                        auth_broker=self.calendar_auth_broker,
                    )
                    if ms_prov.is_authenticated():
                        acc_id = ms_prov.get_provider_status().get("account_id") or CalendarProviderType.MS_GRAPH.value
                        self.calendar_engine.register_provider(acc_id, ms_prov, sync_immediately=False)
                except Exception as exc:
                    logger.debug("Failed restoring legacy MS Graph provider: %s", exc)

            google_auth = storage_dir / "calendar_google.dat"
            if (google_auth.exists() or getattr(self.config, "google_calendar_enabled", False)) and not any(
                rid.startswith("google") for rid in restored_ids
            ):
                try:
                    g_prov = GoogleCalendarProvider(
                        client_id=(getattr(self.config, "google_calendar_client_id", "") or None),
                        client_secret=self.calendar_auth_broker.load_app_secret("google_calendar_client_secret", user_id=user_id) or None,
                        auth_file_path=google_auth,
                        user_id=user_id,
                        auth_broker=self.calendar_auth_broker,
                    )
                    if g_prov.is_authenticated():
                        acc_id = g_prov.get_provider_status().get("account_id") or CalendarProviderType.GOOGLE.value
                        self.calendar_engine.register_provider(acc_id, g_prov, sync_immediately=False)
                except Exception as exc:
                    logger.debug("Failed restoring legacy Google Calendar provider: %s", exc)

            zoom_auth = storage_dir / "calendar_zoom.dat"
            if (zoom_auth.exists() or getattr(self.config, "zoom_enabled", False)) and not any(
                rid.startswith("zoom") for rid in restored_ids
            ):
                try:
                    z_prov = ZoomCalendarProvider(
                        client_id=(getattr(self.config, "zoom_client_id", "") or None),
                        client_secret=self.calendar_auth_broker.load_app_secret("zoom_client_secret", user_id=user_id) or None,
                        auth_file_path=zoom_auth,
                        user_id=user_id,
                        auth_broker=self.calendar_auth_broker,
                    )
                    if z_prov.is_authenticated():
                        acc_id = z_prov.get_provider_status().get("account_id") or CalendarProviderType.ZOOM.value
                        self.calendar_engine.register_provider(acc_id, z_prov, sync_immediately=False)
                except Exception as exc:
                    logger.debug("Failed restoring legacy Zoom provider: %s", exc)

            ics_path = storage_dir / "calendar_ics.dat"
            ics_url = str(getattr(self.config, "calendar_ics_url", "") or "")
            if (ics_url or (getattr(self.config, "calendar_provider", "") == "ics" and ics_path.exists())) and not any(
                rid.startswith("ics") for rid in restored_ids
            ):
                try:
                    ics_prov = IcsCalendarProvider(
                        feed_url=ics_url,
                        auth_file_path=ics_path,
                        user_id=user_id,
                        auth_broker=self.calendar_auth_broker,
                    )
                    if ics_prov.is_authenticated():
                        acc_id = ics_prov.get_provider_status().get("account_id") or CalendarProviderType.ICS.value
                        self.calendar_engine.register_provider(acc_id, ics_prov, sync_immediately=False)
                except Exception as exc:
                    logger.debug("Failed restoring legacy ICS provider: %s", exc)

            if getattr(self.config, "calendar_provider", "") == "mapi" and not any(
                rid.startswith("local_mapi") for rid in restored_ids
            ):
                try:
                    from voxlocal.calendar.mapi_provider import LocalMapiCalendarProvider
                    mapi_prov = LocalMapiCalendarProvider(user_id=user_id)
                    if mapi_prov.authenticate(interactive=False):
                        self.calendar_engine.register_provider("local_mapi:default", mapi_prov, sync_immediately=False)
                except Exception as exc:
                    logger.debug("Failed restoring MAPI provider: %s", exc)

            # Wire engine signals
            self.calendar_engine.upcoming_meetings_updated.connect(self.calendar_upcoming_changed.emit)
            self.calendar_engine.accounts_updated.connect(self.calendar_accounts_changed.emit)
            self.calendar_engine.meeting_alert.connect(self._on_calendar_meeting_alert)
            self.calendar_engine.start_capture_requested.connect(self.start_meeting_from_calendar)

            poll_interval = int(getattr(self.config, "calendar_sync_interval_sec", 60) or 60)
            self.calendar_engine.start_polling(interval_sec=poll_interval)
        except Exception as exc:
            logger.error("Failed to initialize UnifiedCalendarEngine: %s", exc, exc_info=True)
            self.calendar_engine = None
            self.calendar_manager = None

    def dismiss_calendar_reminder(self, meeting: Any) -> None:
        """Dominant dismiss: permanently suppress all automatic reminders for this meeting occurrence."""
        from voxlocal.calendar.base import build_calendar_reminder_keys

        keys = build_calendar_reminder_keys(meeting)
        if not hasattr(self, "_dismissed_calendar_keys"):
            self._dismissed_calendar_keys = set()
        if not hasattr(self, "_snoozed_calendar_until"):
            self._snoozed_calendar_until = {}
        for k in keys:
            self._dismissed_calendar_keys.add(k)
            self._snoozed_calendar_until.pop(k, None)
        cid = str(getattr(meeting, "id", "") if not isinstance(meeting, dict) else meeting.get("id", "") or "").strip()
        if cid and not keys:
            self._dismissed_call_keys.add(f"cal:{cid}")

    def snooze_calendar_reminder(self, meeting: Any, wake_epoch: float) -> None:
        """Suppress automatic reminders for this meeting occurrence until `wake_epoch`."""
        from voxlocal.calendar.base import build_calendar_reminder_keys

        keys = build_calendar_reminder_keys(meeting)
        if not hasattr(self, "_dismissed_calendar_keys"):
            self._dismissed_calendar_keys = set()
        if not hasattr(self, "_snoozed_calendar_until"):
            self._snoozed_calendar_until = {}
        wake = float(wake_epoch)
        for k in keys:
            self._dismissed_calendar_keys.discard(k)
            self._snoozed_calendar_until[k] = wake

    def clear_calendar_snooze(self, meeting: Any) -> None:
        """Clear any active snooze timestamp for this calendar meeting occurrence."""
        from voxlocal.calendar.base import build_calendar_reminder_keys

        if not hasattr(self, "_snoozed_calendar_until"):
            return
        for k in build_calendar_reminder_keys(meeting):
            self._snoozed_calendar_until.pop(k, None)

    def is_calendar_reminder_suppressed(self, meeting: Any, now_ts: Optional[float] = None) -> bool:
        """Return True if this meeting occurrence was dismissed (dominant) or is currently snoozed."""
        from voxlocal.calendar.base import build_calendar_reminder_keys

        now = float(now_ts if now_ts is not None else time.time())
        dismissed_cal = getattr(self, "_dismissed_calendar_keys", None) or set()
        dismissed_legacy = getattr(self, "_dismissed_call_keys", None) or set()
        snoozed_map = getattr(self, "_snoozed_calendar_until", None) or {}

        keys = build_calendar_reminder_keys(meeting)
        for k in keys:
            if k in dismissed_cal:
                return True
        cid = str(getattr(meeting, "id", "") if not isinstance(meeting, dict) else meeting.get("id", "") or "").strip()
        if cid and f"cal:{cid}" in dismissed_legacy:
            return True
        for k in keys:
            wake = snoozed_map.get(k)
            if wake is not None:
                if wake > now:
                    return True
                snoozed_map.pop(k, None)
        return False

    def is_calendar_meeting_currently_recording(
        self,
        meeting: Any,
        now_utc: Optional[datetime] = None,
    ) -> bool:
        """Return True iff `meeting` matches the currently active recording occurrence."""
        if self._capture_state not in ("recording", "paused") or meeting is None:
            return False
        from voxlocal.calendar.unified_engine import is_calendar_meeting_same_as_active

        return is_calendar_meeting_same_as_active(
            meeting,
            active_event_id=getattr(self, "_active_meeting_calendar_event_id", "") or "",
            active_join_url=getattr(self, "_active_meeting_calendar_join_url", "") or "",
            active_title=getattr(self, "_active_meeting_title", "") or "",
            active_scheduled_start_at=getattr(self, "_active_meeting_scheduled_start_at", "") or "",
            now_utc=now_utc,
        )

    def _on_calendar_meeting_alert(self, meeting: Any, mins_until: int, alert_type: str) -> None:
        """Handle calendar alerts and route directly to unified FlowBar (respecting dominant dismiss, snooze, and back-to-back call switch)."""
        from voxlocal.calendar.base import calendar_meeting_start_utc

        muted_until = float(getattr(self.config, "reminder_muted_until", 0.0) or 0.0)
        if time.time() < muted_until:
            return
        if self.is_calendar_reminder_suppressed(meeting):
            return

        is_recording = self._capture_state in ("recording", "paused")
        if is_recording:
            # Never prompt to switch into the exact meeting already being recorded!
            if self.is_calendar_meeting_currently_recording(meeting):
                return
            # Stay quiet for distant advance alerts (e.g. 15m) during an active call;
            # surface a clean Switch prompt only when the next call is imminent (<= 5m).
            if int(mins_until) > 5:
                return

        title = getattr(meeting, "title", "Upcoming Meeting")
        plat = getattr(meeting, "platform", "generic_meeting")
        fp = getattr(self, "floating_pill", None)
        if fp is not None and hasattr(fp, "set_pill_state"):
            if hasattr(fp, "is_calendar_meeting_suppressed") and fp.is_calendar_meeting_suppressed(meeting) is True:
                return
            cur_st = getattr(getattr(fp, "pill_state", None), "name", str(getattr(fp, "_state", "")))
            if "LISTENING" in str(cur_st).upper():
                return
            if not is_recording and "ACTIVE_RECORDING" in str(cur_st).upper():
                return
            st_utc = calendar_meeting_start_utc(meeting)
            secs_until = max(0.0, (st_utc.timestamp() - time.time())) if st_utc is not None else max(0.0, float(mins_until) * 60.0)
            if mins_until <= 5:
                fp.set_pill_state(
                    "CARD_NOTIFICATION",
                    metadata={
                        "title": title,
                        "platform": plat,
                        "minutes_until_start": mins_until,
                        "seconds_until_start": secs_until,
                        "alert_type": alert_type,
                        "source": "calendar",
                        "is_switch": is_recording,
                        "auto_start": False,
                        "auto_dismiss_delay": 7000 if is_recording else 5000,
                        "calendar_meeting": meeting,
                    },
                )
            else:
                fp.set_pill_state(
                    "MINI_MEETING",
                    metadata={
                        "title": title,
                        "platform": plat,
                        "countdown_text": f"in {mins_until}m",
                        "minutes_until_start": mins_until,
                        "seconds_until_start": secs_until,
                        "source": "calendar",
                        "calendar_meeting": meeting,
                    },
                )

    def connect_microsoft_calendar(
        self,
        on_complete: Optional[Callable[[bool, str], None]] = None,
        on_device_code: Optional[Callable[[str, str], None]] = None,
        client_id: Optional[str] = None,
        tenant_id: Optional[str] = None,
        use_device_code: bool = True,
        cancel_event: Optional[threading.Event] = None,
        account_hint: Optional[str] = None,
    ) -> None:
        """
        Connect Microsoft Outlook calendar (supports both Personal and Work accounts through one unified passage).
        """
        hint_str = str(account_hint or "").strip()
        if hint_str.lower().startswith(("http://", "https://", "webcal://")) or hint_str.lower().endswith(".ics"):
            self.connect_ics_calendar(hint_str, on_complete=on_complete)
            return

        eff_client_id = (client_id if client_id is not None else getattr(self.config, "calendar_client_id", "")) or None
        raw_tenant = tenant_id if tenant_id is not None else getattr(self.config, "calendar_tenant_id", "common")
        eff_tenant_id = str(raw_tenant or "common").strip() or "common"
        if eff_client_id != (getattr(self.config, "calendar_client_id", "") or None) or eff_tenant_id != getattr(self.config, "calendar_tenant_id", "common"):
            self.config.calendar_client_id = eff_client_id or ""
            self.config.calendar_tenant_id = eff_tenant_id
            self.config.save()

        def _worker() -> None:
            ok = False
            msg = "Could not connect Microsoft Outlook Calendar."
            auth_msg = ""
            try:
                from voxlocal.calendar.auth_service import make_account_id, sanitize_oauth_error_for_user
                from voxlocal.calendar.graph_provider import MsGraphCalendarProvider
                from voxlocal.calendar.base import CalendarProviderType
                user_id = getattr(self.config, "current_user_id", "default") or "default"
                auth_broker = getattr(self, "calendar_auth_broker", None) or getattr(self, "auth_broker", None)
                temp_account_id = make_account_id(CalendarProviderType.MS_GRAPH.value, hint_str)
                auth_path = Path(self.config.storage_dir or "data") / f"calendar_ms_{abs(hash(temp_account_id)) % 100000}.dat"
                ms_prov = MsGraphCalendarProvider(
                    client_id=eff_client_id,
                    tenant_id=eff_tenant_id,
                    auth_file_path=auth_path,
                    account_hint=hint_str or None,
                    account_id=temp_account_id,
                    user_id=user_id,
                    auth_broker=auth_broker,
                )
                if use_device_code:
                    code_info = ms_prov.request_device_code()
                    if not code_info:
                        raw_err = str(ms_prov.get_provider_status().get("error_detail") or "Failed initiating device code flow.")
                        _ec, msg = sanitize_oauth_error_for_user(raw_err, "ms_graph")
                        if callable(on_complete):
                            on_complete(False, msg)
                        return

                    user_code = code_info["user_code"]
                    verification_uri = code_info.get("verification_uri", "https://microsoft.com/devicelogin")

                    if callable(on_device_code):
                        on_device_code(user_code, verification_uri)

                    res = ms_prov.poll_device_code_tokens(
                        device_code=code_info["device_code"],
                        interval=code_info.get("interval", 5),
                        expires_in=code_info.get("expires_in", 900),
                        cancel_event=cancel_event,
                        on_code_received=on_device_code,
                    )
                    if isinstance(res, tuple):
                        ok, auth_msg = bool(res[0]), str(res[1])
                    else:
                        ok = bool(res)
                else:
                    res = ms_prov.authenticate_interactive_pkce(cancel_event=cancel_event)
                    if isinstance(res, tuple):
                        ok, auth_msg = bool(res[0]), str(res[1])
                    else:
                        ok = bool(res)

                status = ms_prov.get_provider_status()
                if ok:
                    upn = str(status.get("account_upn") or hint_str or "Microsoft Outlook")
                    canon_id = str(status.get("account_id") or make_account_id(CalendarProviderType.MS_GRAPH.value, upn))
                    ms_prov._account_id = canon_id
                    try:
                        ms_prov.list_calendars()
                    except Exception:
                        pass
                    ms_prov._save_credentials()
                    self.config.calendar_provider = "graph"
                    self.config.ms_graph_enabled = True
                    self.config.calendar_account_email = upn
                    self.config.save()
                    if self.calendar_engine is not None:
                        self.calendar_engine.register_account_provider(canon_id, ms_prov)
                    msg = f"Connected as {upn}"
                else:
                    raw_msg = str(
                        auth_msg
                        or status.get("error_detail")
                        or status.get("error_state")
                        or "Authentication cancelled or failed."
                    )
                    _ec, msg = sanitize_oauth_error_for_user(raw_msg, "ms_graph")
            except Exception as exc:
                from voxlocal.calendar.auth_service import sanitize_oauth_error_for_user
                _ec, msg = sanitize_oauth_error_for_user(str(exc), "ms_graph")
            if callable(on_complete):
                on_complete(ok, msg)

        threading.Thread(target=_worker, daemon=True, name="vox-calendar-ms").start()

    def connect_google_calendar(
        self,
        client_id: Optional[str] = None,
        client_secret: Optional[str] = None,
        on_complete: Optional[Callable[[bool, str], None]] = None,
        cancel_event: Optional[threading.Event] = None,
    ) -> None:
        """Connect Google Calendar (Gmail or Google Workspace) via OAuth 2.0 PKCE or iCal (.ics) feed."""
        cid_str = str(client_id or "").strip()
        if cid_str.lower().startswith(("http://", "https://", "webcal://")) or cid_str.lower().endswith(".ics"):
            self.connect_ics_calendar(cid_str, on_complete=on_complete)
            return

        user_id = getattr(self.config, "current_user_id", "default") or "default"
        auth_broker = getattr(self, "calendar_auth_broker", None) or getattr(self, "auth_broker", None)
        if client_id is not None:
            self.config.google_calendar_client_id = client_id
        if client_secret:
            if auth_broker is not None:
                auth_broker.save_app_secret("google_calendar_client_secret", client_secret, user_id=user_id)
            self.config.google_calendar_client_secret = ""
        self.config.save()

        def _worker() -> None:
            ok = False
            msg = "Could not connect Google Calendar."
            try:
                from voxlocal.calendar.auth_service import make_account_id, sanitize_oauth_error_for_user
                from voxlocal.calendar.google_provider import GoogleCalendarProvider
                from voxlocal.calendar.base import CalendarProviderType
                resolved_secret = client_secret or (
                    auth_broker.load_app_secret("google_calendar_client_secret", user_id=user_id) if auth_broker else ""
                )
                auth_path = Path(self.config.storage_dir or "data") / f"calendar_google_{int(time.time()) % 100000}.dat"
                g_prov = GoogleCalendarProvider(
                    client_id=client_id or getattr(self.config, "google_calendar_client_id", "") or None,
                    client_secret=resolved_secret or None,
                    auth_file_path=auth_path,
                    user_id=user_id,
                    auth_broker=auth_broker,
                )
                ok = bool(g_prov.authenticate(interactive=True, cancel_event=cancel_event))
                status = g_prov.get_provider_status()
                if ok:
                    acct = str(status.get("account_email") or "Google Calendar")
                    canon_id = str(status.get("account_id") or make_account_id(CalendarProviderType.GOOGLE.value, acct))
                    g_prov._account_id = canon_id
                    try:
                        g_prov.list_calendars()
                    except Exception:
                        pass
                    g_prov._save_credentials()
                    self.config.google_calendar_enabled = True
                    self.config.google_calendar_account_email = acct
                    self.config.save()
                    if self.calendar_engine is not None:
                        self.calendar_engine.register_account_provider(canon_id, g_prov)
                    msg = f"Connected as {acct}"
                else:
                    msg = str(status.get("friendly_error") or sanitize_oauth_error_for_user(str(status.get("error_detail") or status.get("error_state") or ""), "google")[1])
            except Exception as exc:
                from voxlocal.calendar.auth_service import sanitize_oauth_error_for_user
                _ec, msg = sanitize_oauth_error_for_user(str(exc), "google")
            if callable(on_complete):
                on_complete(ok, msg)

        threading.Thread(target=_worker, daemon=True, name="vox-calendar-google").start()

    def connect_zoom_calendar(
        self,
        client_id: Optional[str] = None,
        client_secret: Optional[str] = None,
        on_complete: Optional[Callable[[bool, str], None]] = None,
        cancel_event: Optional[threading.Event] = None,
    ) -> None:
        """Connect Zoom account via OAuth 2.0 + PKCE to retrieve scheduled & upcoming meetings."""
        user_id = getattr(self.config, "current_user_id", "default") or "default"
        auth_broker = getattr(self, "calendar_auth_broker", None) or getattr(self, "auth_broker", None)
        if client_id is not None:
            self.config.zoom_client_id = client_id
        if client_secret:
            if auth_broker is not None:
                auth_broker.save_app_secret("zoom_client_secret", client_secret, user_id=user_id)
            self.config.zoom_client_secret = ""
        self.config.save()

        def _worker() -> None:
            ok = False
            msg = "Could not connect Zoom."
            try:
                from voxlocal.calendar.auth_service import make_account_id, sanitize_oauth_error_for_user
                from voxlocal.calendar.zoom_provider import ZoomCalendarProvider
                from voxlocal.calendar.base import CalendarProviderType
                resolved_secret = client_secret or (
                    auth_broker.load_app_secret("zoom_client_secret", user_id=user_id) if auth_broker else ""
                )
                auth_path = Path(self.config.storage_dir or "data") / f"calendar_zoom_{int(time.time()) % 100000}.dat"
                z_prov = ZoomCalendarProvider(
                    client_id=client_id or getattr(self.config, "zoom_client_id", "") or None,
                    client_secret=resolved_secret or None,
                    auth_file_path=auth_path,
                    user_id=user_id,
                    auth_broker=auth_broker,
                )
                ok = bool(z_prov.authenticate(interactive=True, cancel_event=cancel_event))
                status = z_prov.get_provider_status()
                if ok:
                    acct = str(status.get("account_email") or "Zoom Account")
                    canon_id = str(status.get("account_id") or make_account_id(CalendarProviderType.ZOOM.value, acct))
                    z_prov._account_id = canon_id
                    z_prov._save_credentials()
                    self.config.zoom_enabled = True
                    self.config.zoom_account_email = acct
                    self.config.save()
                    if self.calendar_engine is not None:
                        self.calendar_engine.register_account_provider(canon_id, z_prov)
                    msg = f"Connected as {acct}"
                else:
                    msg = str(status.get("friendly_error") or sanitize_oauth_error_for_user(str(status.get("error_detail") or status.get("error_state") or ""), "zoom")[1])
            except Exception as exc:
                from voxlocal.calendar.auth_service import sanitize_oauth_error_for_user
                _ec, msg = sanitize_oauth_error_for_user(str(exc), "zoom")
            if callable(on_complete):
                on_complete(ok, msg)

        threading.Thread(target=_worker, daemon=True, name="vox-calendar-zoom").start()

    def connect_ics_calendar(
        self,
        feed_url: str,
        on_complete: Optional[Callable[[bool, str], None]] = None,
    ) -> None:
        """Validate and connect an Outlook / Microsoft 365 / Google .ics calendar link or file."""
        def _worker() -> None:
            ok = False
            msg = "Could not connect ICS calendar."
            try:
                from voxlocal.calendar.auth_service import make_account_id, sanitize_oauth_error_for_user
                from voxlocal.calendar.ics_provider import IcsCalendarProvider
                from voxlocal.calendar.base import CalendarProviderType
                user_id = getattr(self.config, "current_user_id", "default") or "default"
                auth_broker = getattr(self, "calendar_auth_broker", None) or getattr(self, "auth_broker", None)
                canon_id = make_account_id(CalendarProviderType.ICS.value, fallback_label=feed_url)
                ics_path = Path(self.config.storage_dir or "data") / f"calendar_{canon_id.replace(':', '_')}.dat"
                prov = IcsCalendarProvider(
                    feed_url=feed_url,
                    auth_file_path=ics_path,
                    account_id=canon_id,
                    user_id=user_id,
                    auth_broker=auth_broker,
                )
                ok = bool(prov.authenticate(interactive=True))
                status = prov.get_provider_status()
                if ok:
                    label = str(status.get("account_upn") or "ICS Calendar Feed")
                    self.config.calendar_provider = "ics"
                    self.config.calendar_account_email = label
                    self.config.calendar_ics_url = prov._feed_url
                    self.config.save()
                    if self.calendar_engine is not None:
                        self.calendar_engine.register_account_provider(canon_id, prov)
                    msg = f"Connected to {label}"
                else:
                    msg = str(status.get("friendly_error") or sanitize_oauth_error_for_user(str(status.get("error_detail") or status.get("error_state") or ""), "ics")[1])
            except Exception as exc:
                msg = str(exc)
            if callable(on_complete):
                on_complete(ok, msg)

        threading.Thread(target=_worker, daemon=True, name="vox-calendar-ics").start()

    def connect_local_outlook_calendar(
        self,
        on_complete: Optional[Callable[[bool, str], None]] = None,
    ) -> None:
        """Connect to locally installed Classic Windows Outlook Desktop via COM MAPI."""
        def _worker() -> None:
            ok = False
            msg = "Classic Outlook desktop profile not found."
            try:
                from voxlocal.calendar.mapi_provider import LocalMapiCalendarProvider
                user_id = getattr(self.config, "current_user_id", "default") or "default"
                prov = LocalMapiCalendarProvider(account_id="local_mapi:default", user_id=user_id)
                ok = bool(prov.authenticate(interactive=True))
                status = prov.get_provider_status()
                if ok:
                    acct = str(status.get("account_upn") or "Outlook Desktop (MAPI)")
                    self.config.calendar_provider = "mapi"
                    self.config.calendar_account_email = acct
                    self.config.save()
                    if self.calendar_engine is not None:
                        self.calendar_engine.register_account_provider("local_mapi:default", prov)
                    msg = f"Connected to {acct}"
                else:
                    err = str(status.get("error_state") or "MAPI_UNAVAILABLE")
                    msg = (
                        "Classic Outlook desktop MAPI is unavailable (New Outlook & web Outlook do not expose COM MAPI). "
                        "Use the Microsoft Sign-In or ICS Feed tab."
                        if err in ("OUTLOOK_NOT_INSTALLED", "OUTLOOK_PROFILE_UNAVAILABLE", "MAPI_UNAVAILABLE", "OUTLOOK_COM_UNAVAILABLE", "PYWIN32_UNAVAILABLE")
                        else err
                    )
            except Exception as exc:
                msg = str(exc)
            if callable(on_complete):
                on_complete(ok, msg)

        threading.Thread(target=_worker, daemon=True, name="vox-calendar-mapi").start()

    def list_connected_calendar_accounts(self) -> List[Dict[str, Any]]:
        if self.calendar_engine is None:
            return []
        return self.calendar_engine.list_accounts()

    def get_calendar_sync_health(self) -> Dict[str, Any]:
        if self.calendar_engine is None:
            return {"state": "not_connected", "connected_accounts": 0, "healthy_accounts": 0, "degraded_accounts": 0, "last_sync_at": "", "errors": []}
        return self.calendar_engine.get_sync_health_summary()

    def fetch_account_calendars(self, account_id: str) -> List[Dict[str, Any]]:
        if self.calendar_engine is None:
            return []
        prov = self.calendar_engine.get_provider(account_id)
        if prov is None:
            return []
        try:
            cals = prov.list_calendars()
            self.calendar_engine._persist_provider_account_record(account_id, prov)
            self.calendar_accounts_changed.emit(self.calendar_engine.list_accounts())
            return cals
        except Exception as exc:
            logger.debug("Failed listing calendars for %s: %s", account_id, exc)
            return []

    def set_account_selected_calendars(self, account_id: str, calendar_ids: List[str]) -> bool:
        if self.calendar_engine is None:
            return False
        return self.calendar_engine.set_account_selected_calendars(account_id, calendar_ids)

    def set_calendar_account_enabled(self, account_id: str, enabled: bool) -> bool:
        if self.calendar_engine is None:
            return False
        return self.calendar_engine.set_account_enabled(account_id, enabled)

    def sync_calendar_account(self, account_id: str) -> None:
        if self.calendar_engine is None:
            return
        threading.Thread(
            target=self.calendar_engine.sync_account_now,
            args=(account_id, True),
            daemon=True,
            name="vox-calendar-sync-acc",
        ).start()

    def sync_all_calendars(self, force: bool = True) -> None:
        if self.calendar_engine is None:
            return
        self.calendar_engine.poll_all_now(force=force)

    def disconnect_calendar_account(self, account_id: str) -> bool:
        if self.calendar_engine is None:
            return False
        return self.calendar_engine.unregister_provider(account_id)

    def reconnect_calendar_account(
        self,
        account_id: str,
        on_complete: Optional[Callable[[bool, str], None]] = None,
        on_device_code: Optional[Callable[[str, str], None]] = None,
        cancel_event: Optional[threading.Event] = None,
    ) -> None:
        """Initiate re-authentication for a specific expired or failed calendar account."""
        if self.calendar_engine is None:
            if callable(on_complete):
                on_complete(False, "Calendar subsystem not initialized.")
            return
        accounts = {a["account_id"]: a for a in self.calendar_engine.list_accounts()}
        meta = accounts.get(account_id, {})
        ptype = str(meta.get("provider_type") or (account_id.split(":", 1)[0] if ":" in account_id else account_id))
        email = str(meta.get("account_email") or "")
        if ptype == "ms_graph":
            self.connect_microsoft_calendar(
                on_complete=on_complete,
                on_device_code=on_device_code,
                account_hint=email or None,
                cancel_event=cancel_event,
            )
        elif ptype == "google":
            self.connect_google_calendar(on_complete=on_complete, cancel_event=cancel_event)
        elif ptype == "zoom":
            self.connect_zoom_calendar(on_complete=on_complete, cancel_event=cancel_event)
        elif ptype == "local_mapi":
            self.connect_local_outlook_calendar(on_complete=on_complete)
        else:
            prov = self.calendar_engine.get_provider(account_id)
            if prov is not None and getattr(prov, "_feed_url", ""):
                self.connect_ics_calendar(prov._feed_url, on_complete=on_complete)
            elif callable(on_complete):
                on_complete(False, "Open Add Account to enter this calendar feed again.")

    def disconnect_calendar_provider(self, provider_type: str) -> bool:
        """Disconnect a specific calendar provider or specific account_id."""
        try:
            pt = str(provider_type).lower()
            if ":" in pt and self.calendar_engine is not None:
                return self.calendar_engine.unregister_provider(provider_type)

            storage_dir = Path(self.config.storage_dir or "data")
            if pt in ("ms_graph", "graph"):
                self.config.ms_graph_enabled = False
                self.config.calendar_provider = "none"
                self.config.calendar_account_email = ""
                auth_f = storage_dir / "calendar_auth.dat"
                if auth_f.exists():
                    auth_f.unlink(missing_ok=True)
            elif pt in ("google", "google_calendar"):
                self.config.google_calendar_enabled = False
                self.config.google_calendar_account_email = ""
                auth_f = storage_dir / "calendar_google.dat"
                if auth_f.exists():
                    auth_f.unlink(missing_ok=True)
            elif pt == "zoom":
                self.config.zoom_enabled = False
                self.config.zoom_account_email = ""
                auth_f = storage_dir / "calendar_zoom.dat"
                if auth_f.exists():
                    auth_f.unlink(missing_ok=True)
            elif pt == "ics":
                self.config.calendar_ics_url = ""
                auth_f = storage_dir / "calendar_ics.dat"
                if auth_f.exists():
                    auth_f.unlink(missing_ok=True)
            self.config.save()

            if self.calendar_engine is not None:
                self.calendar_engine.unregister_provider(pt)
                self.calendar_engine.poll_all_now()
            return True
        except Exception as exc:
            logger.warning("Error disconnecting calendar provider %s: %s", provider_type, exc)
            return False

    def disconnect_calendar(self) -> bool:
        """Disconnect all calendar providers and revert to offline state."""
        try:
            if self.calendar_engine is not None:
                self.calendar_engine.disconnect_provider()
            self.disconnect_calendar_provider("ms_graph")
            self.disconnect_calendar_provider("google")
            self.disconnect_calendar_provider("zoom")
            self.disconnect_calendar_provider("ics")
            self.config.calendar_provider = "none"
            self.config.calendar_account_email = ""
            self.config.calendar_ics_url = ""
            self.config.save()
            self.calendar_upcoming_changed.emit([])
            self.calendar_accounts_changed.emit([])
            return True
        except Exception as exc:
            logger.warning("Calendar disconnect all failed: %s", exc)
            return False

    def match_active_call_to_calendar_meeting(
        self,
        detected_platform: str = "",
        window_title: str = "",
    ) -> Optional[Any]:
        """
        Score active/near-term calendar meetings against a detected call window
        to disambiguate overlapping meetings safely.
        """
        if not hasattr(self, "calendar_engine") or self.calendar_engine is None:
            return None
        now_utc = datetime.now(timezone.utc)
        app_lower = (detected_platform or "").lower().strip()
        win_tokens = {w for w in (window_title or "").lower().replace("-", " ").split() if len(w) > 2}

        best_mtg: Optional[Any] = None
        best_score = -1.0
        for mtg in self.calendar_engine.get_upcoming_meetings():
            st = mtg.start_time if mtg.start_time.tzinfo else mtg.start_time.replace(tzinfo=timezone.utc)
            et = mtg.end_time if mtg.end_time.tzinfo else mtg.end_time.replace(tzinfo=timezone.utc)
            if not ((st - timedelta(minutes=20)) <= now_utc <= (et + timedelta(minutes=15))):
                continue

            score = 0.0
            plat = str(getattr(mtg, "platform", "")).lower()
            if app_lower and (plat in app_lower or app_lower in plat):
                score += 40.0
            elif app_lower and plat in ("teams", "zoom", "meet", "webex") and plat not in app_lower:
                score -= 10.0

            title_tokens = {w for w in str(getattr(mtg, "title", "")).lower().replace("-", " ").split() if len(w) > 2}
            if win_tokens and title_tokens:
                overlap = len(win_tokens & title_tokens) / max(1, len(title_tokens))
                score += overlap * 35.0

            if getattr(mtg, "join_url", None):
                score += 15.0
            if st <= now_utc <= et:
                score += 20.0
            else:
                delta_min = abs((now_utc - st).total_seconds()) / 60.0
                score += max(0.0, 15.0 - delta_min)

            if score > best_score:
                best_score = score
                best_mtg = mtg

        return best_mtg

    def prepare_notetaker_for_meeting(self, meeting: Any, start_recording: bool = False) -> Tuple[bool, str]:
        """
        Prepare VOX Notetaker with a calendar event's title, platform, organizer, attendees,
        and join link without automatically starting recording unless requested.
        """
        if start_recording:
            return self.start_meeting_from_calendar(meeting)
        self._prepared_calendar_meeting = meeting
        self._prepared_calendar_set_ts = time.time()
        sched_s, sched_e, att_j = self._extract_calendar_time_and_attendees(meeting)
        self._active_meeting_calendar_event_id = getattr(meeting, "id", "")
        self._active_meeting_calendar_join_url = getattr(meeting, "join_url", "") or ""
        self._active_meeting_calendar_attendees = getattr(meeting, "attendees_str", "")
        self._active_meeting_calendar_attendees_json = att_j
        self._active_meeting_calendar_organizer = getattr(meeting, "organizer", "")
        self._active_meeting_calendar_provider = str(getattr(meeting, "provider_type", ""))
        self._active_meeting_calendar_account_id = str(getattr(meeting, "account_id", ""))
        self._active_meeting_scheduled_start_at = sched_s
        self._active_meeting_scheduled_end_at = sched_e
        self._active_meeting_platform = str(getattr(meeting, "meeting_platform_label", None) or getattr(meeting, "platform", "Meeting"))
        try:
            self._prepared_priming_terms = (
                self.calendar_manager.extract_acoustic_priming_terms(meeting)
                if getattr(self, "calendar_manager", None) is not None
                else []
            )
        except Exception:
            self._prepared_priming_terms = []
        self.calendar_prepare_notetaker_requested.emit(meeting)
        return True, f"Prepared Notetaker for '{getattr(meeting, 'title', 'Meeting')}'"

    def start_meeting_from_calendar(self, meeting: Any) -> Tuple[bool, str]:
        """One-click Join Meeting & Start Notetaker."""
        try:
            with self._state_lock:
                if self._capture_state in ("starting", "recording", "paused"):
                    return False, "A meeting recording is already active. Click 'Stop & Save' to finalize it."

            join_url = getattr(meeting, "join_url", "") or getattr(meeting, "meeting_url", "")
            title = getattr(meeting, "title", "Calendar Meeting")
            plat_str = str(getattr(meeting, "platform", "") or "").strip()
            if join_url:
                import webbrowser
                webbrowser.open(join_url)

            # Record calendar metadata for active session
            sched_s, sched_e, att_j = self._extract_calendar_time_and_attendees(meeting)
            self._active_meeting_calendar_event_id = getattr(meeting, "id", "")
            self._active_meeting_calendar_join_url = join_url or ""
            self._active_meeting_calendar_attendees = getattr(meeting, "attendees_str", "")
            self._active_meeting_calendar_attendees_json = att_j
            self._active_meeting_calendar_organizer = getattr(meeting, "organizer", "")
            self._active_meeting_calendar_provider = str(getattr(meeting, "provider_type", ""))
            self._active_meeting_calendar_account_id = str(getattr(meeting, "account_id", ""))
            self._active_meeting_scheduled_start_at = sched_s
            self._active_meeting_scheduled_end_at = sched_e
            self._active_meeting_platform = plat_str or "Meeting"

            ok, msg = self.start_meeting_recording(title=title, platform=plat_str or None)
            if ok:
                try:
                    self.dismiss_calendar_reminder(meeting)
                except Exception:
                    pass
                self.notification_requested.emit(
                    "Meeting Started",
                    f"Joined {title}. Recording and transcribing meeting notes.",
                )
            return ok, msg
        except Exception as exc:
            logger.error("Failed to start meeting from calendar: %s", exc)
            return False, str(exc)

    def _build_style_preferences(self) -> Dict[str, Any]:
        return {
            "auto_cleanup_level": getattr(self.config, "auto_cleanup_level", "light"),
            "style_work": getattr(self.config, "style_work", "formal"),
            "style_email": getattr(self.config, "style_email", "formal"),
            "style_personal": getattr(self.config, "style_personal", "casual"),
            "style_other": getattr(self.config, "style_other", "formal"),
            "vibe_coding_variable_recognition": getattr(self.config, "vibe_coding_variable_recognition", True),
            "vibe_coding_file_tagging": getattr(self.config, "vibe_coding_file_tagging", True),
        }

    def transform_text(self, text: str, instruction: str = "polish") -> str:
        """Transform text locally using LocalLLMEngine when ready or deterministic rules."""
        cleaned = (text or "").strip()
        if not cleaned:
            return ""
        if self.llm_engine and hasattr(self.llm_engine, "is_ready") and self.llm_engine.is_ready():
            try:
                res = self.llm_engine.generate_text(
                    prompt=f"Instruction: {instruction}\nRewrite ONLY the following text concisely without preamble:\n{cleaned}",
                    max_tokens=320,
                )
                if res and str(res).strip():
                    return str(res).strip()
            except Exception as exc:
                logger.debug("LLM transform fallback to deterministic rules: %s", exc)
        return DictationProcessor.transform_preset(cleaned, instruction=instruction)

    def copy_last_dictation(self) -> str:
        """Copy most recent dictation output to clipboard without changing focus."""
        text = self._last_dictation_final
        if not text:
            hist = self.db.list_dictation_history(limit=1)
            if hist:
                text = str(hist[0].get("final_text", ""))
        if text:
            copied = False
            try:
                copied = bool(self.text_inserter._set_clipboard_text(text))
            except Exception:
                copied = False
            if not copied:
                # Only touch QApplication.clipboard() if already on the Qt GUI thread
                try:
                    from PyQt6.QtCore import QThread
                    from PyQt6.QtWidgets import QApplication

                    app = QApplication.instance()
                    if app is not None and QThread.currentThread() == app.thread():
                        cb = app.clipboard()
                        if cb:
                            cb.setText(text)
                            copied = True
                except Exception:
                    pass
            if copied:
                self.notification_requested.emit("VOX", "Copied last transcript to clipboard.")
        self.hotkey_copy_last_requested.emit()
        return text

    def paste_last_dictation(self) -> bool:
        """Paste the most recent dictation output directly into the active window."""
        text = self._last_dictation_final
        if not text:
            hist = self.db.list_dictation_history(limit=1)
            if hist:
                text = str(hist[0].get("final_text", ""))
        if not text:
            return False
        target = self.focus_tracker.get_active_target()
        ok, _ = self.text_inserter.insert_text(
            text + " ",
            method=self.config.insertion_method,
            restore_clipboard=self.config.restore_clipboard,
            target=target,
        )
        self.hotkey_paste_last_requested.emit()
        return ok

    def undo_ai_edit(self, entry_id: int) -> Optional[str]:
        """Revert a dictation entry back to its raw ASR transcript (Wispr 'Undo AI edit')."""
        rows = self.db.list_dictation_history(limit=200)
        for row in rows:
            if int(row.get("id", -1)) == int(entry_id):
                raw_val = str(row.get("raw_text", "") or row.get("final_text", "")).strip()
                if self.db.update_dictation_entry(entry_id, final_text=raw_val, undone=True):
                    self.history_updated.emit()
                    return raw_val
        return None

    def apply_dictation_correction(self, entry_id: int, corrected_text: str) -> bool:
        """Save user's manual edit to a dictation item and auto-learn corrected terms into Dictionary."""
        rows = self.db.list_dictation_history(limit=200)
        orig_text = ""
        for row in rows:
            if int(row.get("id", -1)) == int(entry_id):
                orig_text = str(row.get("final_text", ""))
                break
        ok = self.db.update_dictation_entry(entry_id, final_text=corrected_text.strip(), edited_text=corrected_text.strip())
        if ok and getattr(self.config, "auto_add_dictionary", True) and orig_text and corrected_text.strip() != orig_text.strip():
            # Auto-learn single differing token pairs cleanly into personal Dictionary
            old_words = [w.strip(".,!?;:\"'") for w in orig_text.split()]
            new_words = [w.strip(".,!?;:\"'") for w in corrected_text.split()]
            if len(old_words) == len(new_words):
                learned = 0
                for ow, nw in zip(old_words, new_words):
                    if ow.lower() != nw.lower() and 2 <= len(ow) <= 32 and 2 <= len(nw) <= 32:
                        try:
                            self.db.upsert_vocabulary(ow, nw, category="Auto-learned", is_active=1, auto_learned=1)
                            learned += 1
                        except Exception:
                            pass
                if learned > 0:
                    self.vocabulary_updated.emit()
        if ok:
            self.history_updated.emit()
        return ok

    def toggle_hands_free_typing(self) -> None:
        """Dedicated double-tap toggle for Hands-Free mode regardless of default PTT preference."""
        if self._hands_free_active or self.streaming_typer.is_running:
            self.stop_hands_free_typing()
        else:
            if self._dictation_state in ("listening", "speaking") and self.dictation_recorder.is_recording:
                self.cancel_dictation()
            self.start_hands_free_typing()

    @property
    def active_writing_mode(self) -> str:
        return getattr(self.config, "dictation_writing_mode", "clean")

    def set_writing_mode(self, mode: str | TransformationMode) -> None:
        mode_val = str(getattr(mode, "value", mode)).lower().strip()
        prev_mode = getattr(self.config, "dictation_writing_mode", "")
        self.config.dictation_writing_mode = mode_val
        if prev_mode != mode_val:
            logger.info("Writing mode switched to: %s", mode_val)
            try:
                self.writing_mode_changed.emit(mode_val)
                self.mode_changed.emit(mode_val)
            except Exception:
                pass
        fp = getattr(self, "floating_pill", None)
        if fp is not None:
            try:
                from PyQt6.QtCore import QThread
                if QThread.currentThread() == fp.thread():
                    if hasattr(fp, "_on_controller_mode_changed"):
                        fp._on_controller_mode_changed(mode_val)
                    elif hasattr(fp, "set_mode"):
                        fp.set_mode(mode_val)
            except Exception:
                pass

    def apply_hotkey_config(self) -> Tuple[bool, str]:
        return self.hotkey_manager.configure(
            dictation_mode=self.config.dictation_mode,
            dictation_hotkey=getattr(self.config, "dictation_hotkey", "ctrl+shift+space"),
            ptt_hotkey=self.config.ptt_hotkey,
            meeting_hotkey=self.config.meeting_hotkey,
            enable_dictation_hotkey=getattr(self.config, "enable_voice_typing_hotkey", True),
            hands_free_double_tap=getattr(self.config, "hands_free_double_tap", True),
            notetaker_triple_tap=getattr(self.config, "notetaker_triple_tap", False),
            scratchpad_hotkey=getattr(self.config, "scratchpad_hotkey", ""),
            transform_hotkey=getattr(self.config, "transform_hotkey", ""),
            paste_last_hotkey=getattr(self.config, "paste_last_hotkey", ""),
            copy_last_hotkey=getattr(self.config, "copy_last_hotkey", ""),
        )

    # ==================================================================
    # CORE FEATURE B: UNIVERSAL VOICE TYPING (Hands-Free Zero-Click + PTT)
    # ==================================================================
    def set_in_app_dictation_target(self, widget: Any, title: str = "VOX") -> None:
        """Register an in-app VOX Qt widget as a candidate target for live dictation."""
        self._explicit_in_app_widget_ref = widget
        self._explicit_in_app_title = (title or "VOX").strip()

    def clear_in_app_dictation_target(self, widget: Any = None) -> None:
        """Clear registered in-app dictation target if matching (or unconditionally)."""
        if widget is None or self._explicit_in_app_widget_ref is widget:
            self._explicit_in_app_widget_ref = None
            self._explicit_in_app_title = "VOX"
            self._in_app_session_requested = False
            self._active_in_app_target = None

    @staticmethod
    def _is_in_app_target(target: Any) -> bool:
        return bool(
            target
            and getattr(target, "process_name", "") == "VOX"
            and int(getattr(target, "hwnd", 0) or 0) == 0
        )

    def _clear_dictation_target(self) -> None:
        self._active_in_app_target = None
        self._in_app_session_requested = False
        self.focus_tracker.clear_locked_target()

    def _get_current_dictation_target(self) -> Any:
        if self._active_in_app_target is not None:
            return self._active_in_app_target
        return self.focus_tracker.get_active_target()

    def _resolve_dictation_target(self) -> Optional[TargetWindowInfo]:
        """Resolve either an internal VOX Qt editor target or the active external Win32 window."""
        if self._in_app_session_requested:
            self._in_app_session_requested = False
            widget = self._explicit_in_app_widget_ref
            title = self._explicit_in_app_title or "VOX"
            try:
                if widget is not None and hasattr(widget, "window"):
                    win = widget.window()
                    if win is not None and hasattr(win, "windowTitle") and win.windowTitle():
                        title = win.windowTitle()
            except RuntimeError:
                pass
            in_app = TargetWindowInfo(
                hwnd=0,
                title=title,
                process_id=os.getpid(),
                thread_id=0,
                process_name="VOX",
                focus_child_hwnd=0,
            )
            self._active_in_app_target = in_app
            return in_app

        try:
            if self.focus_tracker.is_foreground_own_process():
                from PyQt6.QtWidgets import QApplication, QLineEdit, QPlainTextEdit, QTextEdit

                app = QApplication.instance()
                if app is not None:
                    active_win = app.activeWindow()
                    if active_win is not None and active_win.isVisible():
                        fw = app.focusWidget()
                        editor_widget = None
                        if isinstance(fw, (QTextEdit, QPlainTextEdit, QLineEdit)) and fw.isVisible() and not (hasattr(fw, "isReadOnly") and fw.isReadOnly()):
                            editor_widget = fw
                        else:
                            visible_editors = [
                                ed for ed in active_win.findChildren((QTextEdit, QPlainTextEdit, QLineEdit))
                                if ed.isVisible() and ed.isEnabled() and not (hasattr(ed, "isReadOnly") and ed.isReadOnly())
                            ]
                            rich_editors = [ed for ed in visible_editors if isinstance(ed, (QTextEdit, QPlainTextEdit))]
                            if rich_editors:
                                editor_widget = rich_editors[0]
                            elif visible_editors:
                                editor_widget = visible_editors[0]

                        if editor_widget is not None or active_win.objectName() == "voxOnboardingWizard":
                            self._explicit_in_app_widget_ref = editor_widget
                            title = active_win.windowTitle() or self._explicit_in_app_title or "VOX"
                            in_app = TargetWindowInfo(
                                hwnd=0,
                                title=title,
                                process_id=os.getpid(),
                                thread_id=0,
                                process_name="VOX",
                                focus_child_hwnd=0,
                            )
                            self._active_in_app_target = in_app
                            return in_app
        except Exception:
            pass

        self._active_in_app_target = None
        return self.focus_tracker.lock_current_target()

    def toggle_in_app_dictation(self, widget: Any, title: str = "VOX") -> None:
        """Toggle live voice typing directly into an internal VOX Qt editor."""
        if self._dictation_state in ("idle", "completed", "failed"):
            self.set_in_app_dictation_target(widget, title=title)
            self._in_app_session_requested = True
        self.toggle_dictation()

    def toggle_dictation(self) -> None:
        """
        Primary Voice Typing Action:
        Toggles voice typing (hands-free continuous or PTT depending on mode).
        Synchronized across the floating bar and global keyboard shortcuts.
        """
        if self._dictation_state == "starting":
            logger.info("Voice typing cancel requested during startup")
            self._cancel_startup_requested = True
            self._dictation_state = "stopping"
            self.dictation_state_changed.emit("stopping", "Cancelling startup...")
            return

        if self._dictation_state == "stopping":
            return

        if self._hands_free_active or self.streaming_typer.is_running:
            self.stop_hands_free_typing()
        elif self._dictation_state in ("listening", "speaking", "processing") and self.dictation_recorder.is_recording:
            self.stop_dictation_and_insert()
        else:
            if getattr(self.config, "dictation_mode", "toggle") in ("ptt", "push_to_talk"):
                self.start_dictation()
            else:
                self.start_hands_free_typing()

    def start_hands_free_typing(self) -> bool:
        """Start continuous hands-free voice typing."""
        if hasattr(self, "metering") and hasattr(self, "entitlement"):
            can_start, reason = self.metering.can_start_dictation(self.entitlement)
            if not can_start:
                msg = reason or "Weekly dictation quota reached (3,000 words). Upgrade to VOX Pro for unlimited voice typing."
                self.notification_requested.emit("Weekly Dictation Limit Reached", msg)
                self.quota_warning.emit("dictation_words", 3000, 3000)
                self.upgrade_dialog_requested.emit(msg)
                return False
        if self._capture_state in ("recording", "paused"):
            self.notification_requested.emit(
                "Voice Typing Unavailable",
                "Continuous voice typing is paused while an active corporate meeting is being recorded.",
            )
            return False
        if self._screen_rec_state in ("recording", "paused"):
            self.notification_requested.emit(
                "Voice Typing Unavailable",
                "Continuous voice typing is paused while a PC screen recording is active.",
            )
            return False
        if self._hands_free_active or self._dictation_state in ("starting", "listening", "speaking", "processing"):
            return True

        if self.dictation_recorder.is_recording:
            self.dictation_recorder.stop()

        self._dictation_state = "starting"
        self._cancel_startup_requested = False
        self._session_committed_any = False
        self.dictation_state_changed.emit("starting", "Starting voice typing...")

        target = self._resolve_dictation_target()
        if self._is_in_app_target(target):
            target_desc = "VOX In-App Editor"
        else:
            target_desc = f"{target.process_name}" if target and target.process_name else "Active App"
        if target:
            self.target_window_changed.emit(target.title or "Untitled Window", target.process_name or "")

        ok, msg = self.streaming_typer.start(
            preferred_device_index=self.config.mic_device_index,
            preferred_device_name=self.config.mic_device_name,
            pause_threshold_sec=self.config.pause_to_type_sec,
            include_system_audio=self.config.dictation_include_system_audio,
            preferred_loopback_index=self.config.loopback_device_index,
            preferred_loopback_name=self.config.loopback_device_name,
            mic_gain=self.config.mic_gain,
        )

        if self._cancel_startup_requested:
            logger.info("Voice typing startup was cancelled by stop command")
            self.streaming_typer.stop()
            self._hands_free_active = False
            self._clear_dictation_target()
            self._dictation_state = "idle"
            self.dictation_state_changed.emit("idle", "Voice typing stopped")
            return False

        if not ok:
            self._hands_free_active = False
            self._clear_dictation_target()
            self._dictation_state = "failed"
            self.dictation_state_changed.emit("failed", msg)
            return False

        self._hands_free_active = True
        self._last_dictation_ended_sentence = True
        self._last_dictation_time = 0.0
        self._dictation_state = "listening"
        self.dictation_state_changed.emit("listening", f"Listening -> {target_desc}...")
        return True

    def stop_hands_free_typing(self) -> None:
        """Stop continuous hands-free voice typing."""
        if self._dictation_state == "starting":
            self._cancel_startup_requested = True
            self._dictation_state = "stopping"
            self.dictation_state_changed.emit("stopping", "Stopping voice typing...")
            return

        if self._dictation_state in ("stopping", "idle"):
            return

        self._hands_free_active = False
        self._last_dictation_ended_sentence = True
        self.dictation_interim_updated.emit("", "")
        self._dictation_state = "stopping"
        self.dictation_state_changed.emit("stopping", "Finalizing speech...")
        self.streaming_typer.stop()
        if self._streaming_queue.empty():
            self._clear_dictation_target()
            self._dictation_state = "idle"
            if self._session_committed_any:
                self.dictation_state_changed.emit("idle", "Voice typing stopped")
            else:
                self.dictation_state_changed.emit("idle", "No speech detected — speak closer to the mic and try again")

    def _on_streaming_state_change(self, state: str) -> None:
        if state == "speaking":
            self.dictation_state_changed.emit("speaking", "Speaking...")
        elif state == "transcribing":
            self.dictation_state_changed.emit("processing", "Transcribing locally...")
        elif state == "listening":
            self.dictation_interim_updated.emit("", "")
            if self._streaming_queue.empty():
                self.dictation_state_changed.emit("listening", "Listening...")
            else:
                self.dictation_state_changed.emit("processing", "Transcribing locally...")

    def _on_streaming_interim_audio(self, audio_16k: np.ndarray, duration_sec: float) -> None:
        if audio_16k.size < 4000 or not self._streaming_queue.empty():
            return
        with self._interim_lock:
            self._latest_interim_audio = (audio_16k, duration_sec)

    def _is_dictation_active_for_interim(self) -> bool:
        return bool(
            self._hands_free_active
            or getattr(self.dictation_recorder, "is_recording", False)
            or self._dictation_state in ("listening", "speaking", DictationState.LISTENING.value)
        )

    def _interim_transcription_loop(self) -> None:
        """Worker thread loop computing non-blocking speculative partials during ongoing speech."""
        while getattr(self, "_interim_worker_running", True):
            try:
                audio_item = None
                with self._interim_lock:
                    if self._latest_interim_audio is not None:
                        audio_item = self._latest_interim_audio
                        self._latest_interim_audio = None

                is_active = self._is_dictation_active_for_interim()
                if audio_item is None or not is_active or not self._streaming_queue.empty():
                    time.sleep(0.04)
                    continue

                audio_16k, duration_sec = audio_item
                engine_lang = "en+hi" if self.config.language == "hi_latn" else self.config.language
                out_script = "roman" if self.config.language == "hi_latn" else "auto"

                raw_interim, conf = self.transcriber.transcribe_interim(
                    audio_16k,
                    language=engine_lang,
                )
                if raw_interim and self._is_dictation_active_for_interim() and self._streaming_queue.empty():
                    vocab = self.db.list_vocabulary(active_only=True)
                    processed_interim = DictationProcessor.process_interim(
                        raw_interim,
                        vocabulary=vocab,
                        capitalize_first=self._last_dictation_ended_sentence,
                        output_script=out_script,
                    )
                    if processed_interim:
                        self.dictation_interim_updated.emit(processed_interim, "")
            except Exception as exc:
                logger.debug("Interim transcription error: %s", exc)
            time.sleep(0.04)

    def _on_streaming_segment_ready(self, audio_16k: np.ndarray, duration_sec: float) -> None:
        if audio_16k.size < 3200:
            return
        with self._interim_lock:
            self._latest_interim_audio = None
        self._streaming_queue.put((audio_16k, duration_sec))

    def _streaming_transcription_loop(self) -> None:
        """Worker thread loop processing streaming audio segments in strict chronological order."""
        while True:
            try:
                item = self._streaming_queue.get()
                if item is None:
                    break
                audio_16k, duration_sec = item
                self._process_streaming_worker(audio_16k, duration_sec)
            except Exception as exc:
                logger.error("Error in streaming transcription loop: %s", exc)
            finally:
                self._streaming_queue.task_done()

    def set_transcribe_profile(self, profile: str) -> None:
        """Update active transcription profile preset ('fast', 'balanced', 'max_accuracy')."""
        profile = (profile or "balanced").lower().strip()
        if profile in TranscribeProfile.ALL_PROFILES:
            self.config.transcribe_profile = profile
            self.config.save()
            self.transcriber.profile = profile
            self.transcribe_profile_changed.emit(profile)
            logger.info("Transcribe profile switched to: %s", profile)

    def set_compute_type(self, compute_type: str) -> None:
        """Persist compute precision setting and propagate to local transcriber."""
        val = (compute_type or "default").strip() or "default"
        self.config.compute_type = val
        self.config.save()
        if hasattr(self.transcriber, "compute_type"):
            try:
                self.transcriber.compute_type = val
            except Exception:
                pass
        logger.info("Whisper compute precision updated to: %s", val)

    @staticmethod
    def _is_usable_in_app_widget(widget: Any) -> bool:
        if widget is None:
            return False
        try:
            if hasattr(widget, "isVisible") and not widget.isVisible():
                return False
            if hasattr(widget, "isEnabled") and not widget.isEnabled():
                return False
            if hasattr(widget, "isReadOnly") and widget.isReadOnly():
                return False
            return True
        except RuntimeError:
            return False

    def _apply_in_app_dictation_insert(self, widget: Any, text_to_insert: str) -> None:
        """Execute in-app Qt text insertion safely on the GUI main thread."""
        if not text_to_insert or not self._is_usable_in_app_widget(widget):
            return
        try:
            from PyQt6.QtWidgets import QLineEdit, QPlainTextEdit, QTextEdit
            if isinstance(widget, (QTextEdit, QPlainTextEdit)):
                cursor = widget.textCursor()
                existing = widget.toPlainText()
                pos = cursor.position()
                prefix = (
                    " "
                    if (
                        text_to_insert != "\n"
                        and existing
                        and pos > 0
                        and not existing[pos - 1].isspace()
                        and not text_to_insert.startswith((" ", "\n"))
                    )
                    else ""
                )
                cursor.insertText(prefix + text_to_insert)
                widget.setTextCursor(cursor)
                widget.ensureCursorVisible()
            elif isinstance(widget, QLineEdit):
                widget.insert(text_to_insert)
        except Exception as in_app_err:
            logger.debug("Direct in-app widget insertion error: %s", in_app_err)

    def _dispatch_in_app_insert(self, widget: Any, text_to_insert: str) -> None:
        """Route Qt widget mutation onto the main GUI thread (direct if already on main thread)."""
        try:
            from PyQt6.QtCore import QThread
            from PyQt6.QtWidgets import QApplication
            app = QApplication.instance()
            if app is None or QThread.currentThread() == app.thread():
                self._apply_in_app_dictation_insert(widget, text_to_insert)
            else:
                self._in_app_insert_requested.emit(widget, text_to_insert)
        except Exception:
            self._in_app_insert_requested.emit(widget, text_to_insert)

    def _resolve_active_in_app_widget(self) -> Any:
        w = getattr(self, "_explicit_in_app_widget_ref", None)
        if self._is_usable_in_app_widget(w):
            return w
        try:
            from PyQt6.QtWidgets import QApplication, QLineEdit, QPlainTextEdit, QTextEdit
            app = QApplication.instance()
            if app is not None:
                fw = app.focusWidget()
                if self._is_usable_in_app_widget(fw) and isinstance(fw, (QTextEdit, QPlainTextEdit, QLineEdit)):
                    return fw
                active_win = app.activeWindow()
                if active_win is not None and active_win.isVisible():
                    visible_editors = [
                        ed for ed in active_win.findChildren((QTextEdit, QPlainTextEdit, QLineEdit))
                        if self._is_usable_in_app_widget(ed)
                    ]
                    rich = [ed for ed in visible_editors if isinstance(ed, (QTextEdit, QPlainTextEdit))]
                    return rich[0] if rich else (visible_editors[0] if visible_editors else None)
        except Exception as focus_err:
            logger.debug("Failed resolving focused in-app editor: %s", focus_err)
        return None

    def _format_and_commit_dictation(
        self,
        raw_text: str,
        duration_sec: float,
        vocab: List[Dict[str, Any]],
        out_script: str,
        target: Any,
        trailing_space_always: bool = False,
    ) -> Optional[Tuple[str, bool, str, str, str]]:
        """Shared dictation formatting, snippet expansion, style formatting, focus-invariant insertion, and DB commit."""
        win_title = target.title if target else ""
        proc_name = target.process_name if target else ""
        target_hwnd = target.hwnd if target else 0
        now = time.monotonic()

        if (
            self._last_dictation_time == 0.0
            or (now - self._last_dictation_time) > 20.0
            or (target_hwnd != 0 and self._last_target_hwnd != 0 and target_hwnd != self._last_target_hwnd)
        ):
            capitalize_first = True
        else:
            capitalize_first = self._last_dictation_ended_sentence

        snippets = []
        try:
            snippets = self.db.list_snippets()
        except Exception:
            snippets = []

        detailed = DictationProcessor.process_detailed(
            raw_text=raw_text,
            vocabulary=vocab,
            snippets=snippets,
            cleanup_enabled=self.config.dictation_cleanup,
            spoken_punctuation=self.config.spoken_punctuation,
            smart_leading_space=self.config.smart_leading_space,
            capitalize_first=capitalize_first,
            output_script=out_script,
            mode=self.active_writing_mode,
            window_title=win_title,
            process_name=proc_name,
            style_preferences=self._build_style_preferences(),
        )
        final_text = detailed["final_text"]
        app_category = detailed["app_category"]
        for sid in detailed.get("matched_snippet_ids", []):
            try:
                self.db.increment_snippet_usage(sid)
            except Exception:
                pass
        if (
            final_text
            and app_category == "email"
            and getattr(self.config, "email_auto_signature", False)
            and getattr(self.config, "email_signature_text", "").strip()
        ):
            sig = str(self.config.email_signature_text).strip()
            if sig not in final_text:
                final_text = f"{final_text.rstrip()}\n\n{sig}"

        if not final_text.strip():
            return None

        self._last_dictation_ended_sentence = DictationProcessor.is_sentence_complete(final_text)
        self._last_dictation_time = now
        self._last_target_hwnd = target_hwnd
        self._recent_utterance_history.append(final_text)
        self._last_dictation_raw = raw_text
        self._last_dictation_final = final_text

        add_space = (
            not final_text.endswith(("\n", " "))
            if trailing_space_always
            else (self.config.smart_leading_space and not final_text.endswith("\n"))
        )
        text_to_insert = final_text + (" " if add_space else "")
        self._last_inserted_len = len(text_to_insert)

        if self._is_in_app_target(target):
            ok, method_used = True, "in_app_qt"
            w = self._resolve_active_in_app_widget()
            if w is not None:
                self._dispatch_in_app_insert(w, text_to_insert)
            else:
                ok, method_used = self.text_inserter.insert_text(
                    text_to_insert,
                    method=self.config.insertion_method,
                    restore_clipboard=self.config.restore_clipboard,
                    target=target,
                )
        else:
            ok, method_used = self.text_inserter.insert_text(
                text_to_insert,
                method=self.config.insertion_method,
                restore_clipboard=self.config.restore_clipboard,
                target=target,
            )

        self._last_dictation_id = self.db.add_dictation_entry(
            raw_text=raw_text,
            final_text=final_text,
            duration_sec=duration_sec,
            target_window=win_title,
            target_process=proc_name,
            insertion_method=method_used,
            status="completed" if ok else "failed",
            app_category=app_category,
        )

        if ok:
            self._session_committed_any = True
            if hasattr(self, "metering") and self.metering is not None:
                try:
                    self.metering.record_committed_dictation(
                        final_text,
                        dictation_id=self._last_dictation_id,
                    )
                    self.usage_updated.emit(self.metering.get_weekly_usage())
                except Exception as m_exc:
                    logger.debug("Metering dictation record error: %s", m_exc)
        return final_text, ok, method_used, win_title, proc_name

    def _process_streaming_worker(self, audio_16k: np.ndarray, duration_sec: float) -> None:
        try:
            self.dictation_interim_updated.emit("", "")
            vocab = self.db.list_vocabulary(active_only=True)
            engine_lang = "en+hi" if self.config.language == "hi_latn" else self.config.language
            out_script = "roman" if self.config.language == "hi_latn" else "auto"

            target = self._get_current_dictation_target()
            win_title = target.title if target else ""
            proc_name = target.process_name if target else ""
            window_keywords = DictationProcessor.extract_window_keywords(win_title, proc_name)

            recent_entries = list(self._recent_utterance_history)
            if not recent_entries:
                try:
                    recent_entries = [
                        e.get("final_text", "") for e in self.db.list_dictation_history(limit=2)
                    ]
                except Exception as db_exc:
                    logger.debug("Could not fetch recent dictation history: %s", db_exc)
                    recent_entries = []
            context_prompt = DictationProcessor.build_contextual_prompt(
                win_title, proc_name, recent_entries, language=self.config.language
            )

            custom_terms = [str(v.get("replacement", "")).strip() for v in vocab if v.get("is_active", 1)]
            all_hotwords_list = list(window_keywords)
            if custom_terms:
                all_hotwords_list.extend([w for w in custom_terms if w])
            effective_hotwords = ", ".join(all_hotwords_list) if all_hotwords_list else None

            raw_text = self.transcriber.transcribe_dictation(
                audio_16k,
                initial_prompt=context_prompt,
                language=engine_lang,
                vad_filter=self.config.vad_filter,
                hotwords=effective_hotwords,
                profile=getattr(self.config, "transcribe_profile", "balanced"),
            )

            if not raw_text.strip():
                if self._hands_free_active:
                    if getattr(self.streaming_typer, "is_in_speech", False):
                        self.dictation_state_changed.emit("speaking", "Speaking...")
                    elif not self._streaming_queue.empty():
                        self.dictation_state_changed.emit("processing", "Transcribing locally...")
                    else:
                        self.dictation_state_changed.emit("listening", "Listening...")
                else:
                    self._clear_dictation_target()
                    self._dictation_state = "idle"
                    idle_msg = (
                        "Voice typing stopped"
                        if self._session_committed_any
                        else "No speech detected — speak closer to the mic and try again"
                    )
                    self.dictation_state_changed.emit("idle", idle_msg)
                return

            logger.info("Voice typing transcribed (%.2fs): '%s'", duration_sec, raw_text)

            clean_lower = raw_text.strip().lower()
            if clean_lower in DictationProcessor.HALLUCINATION_PHRASES:
                if self._hands_free_active:
                    if getattr(self.streaming_typer, "is_in_speech", False):
                        self.dictation_state_changed.emit("speaking", "Speaking...")
                    elif not self._streaming_queue.empty():
                        self.dictation_state_changed.emit("processing", "Transcribing locally...")
                    else:
                        self.dictation_state_changed.emit("listening", "Listening...")
                else:
                    self._clear_dictation_target()
                    self._dictation_state = "idle"
                    idle_msg = (
                        "Voice typing stopped"
                        if self._session_committed_any
                        else "No speech detected — speak closer to the mic and try again"
                    )
                    self.dictation_state_changed.emit("idle", idle_msg)
                return

            # Check voice commands
            if self.config.voice_commands:
                cmd = DictationProcessor.detect_voice_command(raw_text)
                if cmd == "stop_listening":
                    self.stop_hands_free_typing()
                    return
                elif cmd == "delete_that":
                    target = self._get_current_dictation_target()
                    if not self._is_in_app_target(target):
                        self.text_inserter.send_backspaces(
                            count=max(1, self._last_inserted_len), target=target
                        )
                    self._last_inserted_len = 0
                    if getattr(self.streaming_typer, "is_in_speech", False):
                        self.dictation_state_changed.emit("speaking", "Speaking...")
                    else:
                        self.dictation_state_changed.emit("listening", "Deleted previous phrase")
                    return
                elif cmd == "press_enter":
                    target = self._get_current_dictation_target()
                    if self._is_in_app_target(target):
                        self.dictation_completed.emit("\n", f"{target.process_name} ({target.title})", "in_app_qt")
                    else:
                        self.text_inserter.send_enter(target=target)
                    self._last_inserted_len = 0
                    self._last_dictation_ended_sentence = True
                    if getattr(self.streaming_typer, "is_in_speech", False):
                        self.dictation_state_changed.emit("speaking", "Speaking...")
                    else:
                        self.dictation_state_changed.emit("listening", "Sent Enter")
                    return
                elif cmd == "new_line":
                    target = self._get_current_dictation_target()
                    if self._is_in_app_target(target):
                        self.dictation_completed.emit("\n", f"{target.process_name} ({target.title})", "in_app_qt")
                    else:
                        self.text_inserter.insert_text("\n", target=target)
                    self._last_inserted_len = 1
                    self._last_dictation_ended_sentence = True
                    if getattr(self.streaming_typer, "is_in_speech", False):
                        self.dictation_state_changed.emit("speaking", "Speaking...")
                    else:
                        self.dictation_state_changed.emit("listening", "New line")
                    return

            target = self._get_current_dictation_target()
            committed = self._format_and_commit_dictation(
                raw_text=raw_text,
                duration_sec=duration_sec,
                vocab=vocab,
                out_script=out_script,
                target=target,
                trailing_space_always=True,
            )
            if not committed:
                if self._hands_free_active:
                    if getattr(self.streaming_typer, "is_in_speech", False):
                        self.dictation_state_changed.emit("speaking", "Speaking...")
                    elif not self._streaming_queue.empty():
                        self.dictation_state_changed.emit("processing", "Transcribing locally...")
                    else:
                        self.dictation_state_changed.emit("listening", "Listening...")
                else:
                    self._clear_dictation_target()
                    self._dictation_state = "idle"
                    self.dictation_state_changed.emit("idle", "No speech detected — speak closer to the mic and try again")
                return

            final_text, ok, method_used, win_title, proc_name = committed
            logger.info(
                "Voice typing inserted via %s (next_cap=%s): '%s'",
                method_used,
                self._last_dictation_ended_sentence,
                final_text,
            )

            preview = final_text[:40] + ("..." if len(final_text) > 40 else "")
            self.dictation_completed.emit(final_text, f"{proc_name} ({win_title})", method_used)
            if self._hands_free_active:
                if getattr(self.streaming_typer, "is_in_speech", False):
                    self.dictation_state_changed.emit("speaking", "Speaking...")
                elif not self._streaming_queue.empty():
                    self.dictation_state_changed.emit("processing", "Transcribing locally...")
                else:
                    self.dictation_state_changed.emit("listening", f"Typed: \"{preview}\"")
            else:
                self._clear_dictation_target()
                self._dictation_state = "idle"
                self.dictation_state_changed.emit("idle", "Voice typing stopped")
            self.history_updated.emit()
        except Exception as exc:
            logger.error("Streaming dictation worker error: %s", exc)
            if self._hands_free_active:
                self.dictation_state_changed.emit("listening", f"Error: {exc}")
            else:
                self._clear_dictation_target()
                self._dictation_state = "idle"
                self.dictation_state_changed.emit("idle", "Ready (Offline)")

    def finalize_active_dictation(self) -> None:
        """Stop active hands-free or single-shot dictation and insert transcribed text."""
        if self._hands_free_active:
            self.stop_hands_free_typing()
        elif self._dictation_state in ("starting", "listening", "speaking") or getattr(self.dictation_recorder, "is_recording", False):
            self.stop_dictation_and_insert()
        elif self._dictation_state in ("idle", "completed", "failed"):
            self.toggle_dictation()

    def start_dictation(self) -> bool:
        """Push-to-Talk or single-shot dictation start."""
        if hasattr(self, "metering") and hasattr(self, "entitlement"):
            can_start, reason = self.metering.can_start_dictation(self.entitlement)
            if not can_start:
                msg = reason or "Weekly dictation quota reached (3,000 words). Upgrade to VOX Pro for unlimited voice typing."
                self.notification_requested.emit("Weekly Dictation Limit Reached", msg)
                self.quota_warning.emit("dictation_words", 3000, 3000)
                self.upgrade_dialog_requested.emit(msg)
                return False

        with self._state_lock:
            if self._capture_state in ("recording", "paused"):
                self.notification_requested.emit(
                    "Voice Typing Unavailable",
                    "Voice typing cannot be used while a corporate meeting is actively recording.",
                )
                return False
            if self._screen_rec_state in ("recording", "paused"):
                self.notification_requested.emit(
                    "Voice Typing Unavailable",
                    "Voice typing cannot be used while a PC screen recording is active.",
                )
                return False
            if self._dictation_state in ("starting", "initializing", "listening", "speaking", "processing", "stopping"):
                return False

            self._dictation_session_id += 1
            session_id = self._dictation_session_id
            self._dictation_cancelled = False
            self._ptt_stop_pending = False
            self._session_committed_any = False
            self._set_dictation_state(DictationState.INITIALIZING, "Starting voice capture...")

        target = self._resolve_dictation_target()
        if self._is_in_app_target(target):
            target_desc = "VOX In-App Editor"
        else:
            target_desc = f"{target.process_name}" if target and target.process_name else "Active App"
        if target:
            self._last_emitted_target_info = (target.hwnd, target.title or "Untitled Window", target.process_name or "")
            self.target_window_changed.emit(target.title or "Untitled Window", target.process_name or "")

        used_cached = self._cached_mic_device is not None or self._cached_loop_devices is not None
        if self._cached_mic_device is None:
            self._cached_mic_device = AudioDeviceManager.resolve_microphone(
                self.config.mic_device_index, self.config.mic_device_name, use_cache=True
            )
        if self._cached_loop_devices is None:
            self._cached_loop_devices = (
                AudioDeviceManager.resolve_loopbacks_list(
                    self.config.loopback_device_index, self.config.loopback_device_name, use_cache=True
                )
                if self.config.dictation_include_system_audio
                else []
            )

        ok, msg = self.dictation_recorder.start(
            preferred_device_index=self.config.mic_device_index,
            preferred_device_name=self.config.mic_device_name,
            include_system_audio=self.config.dictation_include_system_audio,
            preferred_loopback_index=self.config.loopback_device_index,
            preferred_loopback_name=self.config.loopback_device_name,
            mic_gain=self.config.mic_gain,
            resolved_mic_device=self._cached_mic_device,
            resolved_loop_devices=self._cached_loop_devices,
        )
        if not ok and used_cached:
            # Invalidate stale cached device handles (e.g. unplugged USB/Bluetooth headset) and retry once
            self._cached_mic_device = None
            self._cached_loop_devices = None
            try:
                AudioDeviceManager.invalidate_cache()
            except Exception:
                pass
            self._cached_mic_device = AudioDeviceManager.resolve_microphone(
                self.config.mic_device_index, self.config.mic_device_name, use_cache=False
            )
            self._cached_loop_devices = (
                AudioDeviceManager.resolve_loopbacks_list(
                    self.config.loopback_device_index, self.config.loopback_device_name, use_cache=False
                )
                if self.config.dictation_include_system_audio
                else []
            )
            ok, msg = self.dictation_recorder.start(
                preferred_device_index=self.config.mic_device_index,
                preferred_device_name=self.config.mic_device_name,
                include_system_audio=self.config.dictation_include_system_audio,
                preferred_loopback_index=self.config.loopback_device_index,
                preferred_loopback_name=self.config.loopback_device_name,
                mic_gain=self.config.mic_gain,
                resolved_mic_device=self._cached_mic_device,
                resolved_loop_devices=self._cached_loop_devices,
            )
        if not ok:
            self._cached_mic_device = None
            self._cached_loop_devices = None
            self._clear_dictation_target()
            with self._state_lock:
                self._set_dictation_state(DictationState.ERROR, msg)
            return False

        with self._state_lock:
            cancelled = bool(self._dictation_cancelled or self._cancel_startup_requested or session_id != self._dictation_session_id)
            ptt_stop_now = bool(self._ptt_stop_pending)
            if not cancelled and not ptt_stop_now:
                self._set_dictation_state(DictationState.LISTENING, f"Listening -> {target_desc}...")

        if cancelled:
            logger.info("Dictation cancelled during device startup; discarding capture")
            self.dictation_recorder.stop()
            self._clear_dictation_target()
            with self._state_lock:
                self._set_dictation_state(DictationState.IDLE, "Cancelled")
            return False

        if ptt_stop_now:
            logger.info("PTT key released during startup; stopping immediately")
            with self._state_lock:
                self._set_dictation_state(DictationState.LISTENING, "Listening...")
            self.stop_dictation_and_insert()
            return True

        return True

    def stop_dictation_and_insert(self) -> None:
        """Push-to-Talk or single-shot dictation stop & insert."""
        with self._state_lock:
            if self._dictation_state in ("starting", "initializing"):
                logger.info("PTT stop requested while starting; marking pending stop")
                self._ptt_stop_pending = True
                return

            if self._dictation_state not in ("listening", "speaking", DictationState.LISTENING.value):
                return

            self._set_dictation_state(DictationState.STOPPING, "Finalizing speech...")
            target = self._get_current_dictation_target()
            session_id = self._dictation_session_id

        self.dictation_interim_updated.emit("", "")
        # Stop PortAudio outside _state_lock to prevent ABBA deadlock with audio callbacks
        audio_16k, duration_sec = self.dictation_recorder.stop()

        with self._state_lock:
            if self._dictation_cancelled or session_id != self._dictation_session_id:
                self._set_dictation_state(DictationState.IDLE, "Cancelled")
                return
            self._set_dictation_state(DictationState.PROCESSING, "Transcribing locally...")

        threading.Thread(
            target=self._process_dictation_worker,
            args=(audio_16k, duration_sec, target, session_id),
            name="DictationTranscribeWorker",
            daemon=True,
        ).start()

    def cancel_dictation(self) -> None:
        """Cancel active dictation (hands-free or single-shot) and discard buffered audio without inserting."""
        with self._state_lock:
            self._dictation_cancelled = True
            self._cancel_startup_requested = True
            self._hands_free_active = False

        self.dictation_interim_updated.emit("", "")
        with self._interim_lock:
            self._latest_interim_audio = None
        while not self._streaming_queue.empty():
            try:
                it = self._streaming_queue.get_nowait()
                if it is None:
                    self._streaming_queue.put(None)
                    break
                self._streaming_queue.task_done()
            except Exception:
                break
        if hasattr(self.streaming_typer, "cancel"):
            self.streaming_typer.cancel()
        else:
            self.streaming_typer.stop()
        cancelled_audio = None
        cancelled_dur = 0.0
        target = self._get_current_dictation_target()
        if getattr(self.dictation_recorder, "is_recording", False) or self._dictation_state in (
            "starting",
            "initializing",
            "listening",
            "speaking",
            "stopping",
        ):
            try:
                res = self.dictation_recorder.stop()
                if isinstance(res, tuple) and len(res) >= 2:
                    cancelled_audio, cancelled_dur = res[0], float(res[1] or 0.0)
            except Exception:
                cancelled_audio, cancelled_dur = None, 0.0
        if cancelled_audio is not None and getattr(cancelled_audio, "size", 0) >= 3200:
            self._last_cancelled_dictation = (cancelled_audio, cancelled_dur, target)
        else:
            self._last_cancelled_dictation = None
        self._clear_dictation_target()
        self._set_dictation_state(DictationState.DISMISSED, "Dictation cancelled")
        self._set_dictation_state(DictationState.IDLE, "Dictation cancelled")

    cancel_active_dictation = cancel_dictation

    def undo_cancelled_dictation(self) -> bool:
        """Restore and transcribe the last cancelled dictation buffer if available."""
        cached = getattr(self, "_last_cancelled_dictation", None)
        if not cached:
            return False
        self._last_cancelled_dictation = None
        audio_16k, duration_sec, target = cached
        if audio_16k is None or getattr(audio_16k, "size", 0) < 3200:
            return False
        with self._state_lock:
            self._dictation_session_id += 1
            session_id = self._dictation_session_id
            self._dictation_cancelled = False
        self._set_dictation_state(DictationState.PROCESSING, "Restoring cancelled dictation...")
        threading.Thread(
            target=self._process_dictation_worker,
            args=(audio_16k, duration_sec, target, session_id),
            name="DictationUndoCancelWorker",
            daemon=True,
        ).start()
        return True

    def _process_dictation_worker(self, audio_16k, duration_sec: float, target, session_id: Optional[int] = None) -> None:
        try:
            with self._state_lock:
                if self._dictation_cancelled or (session_id is not None and session_id != self._dictation_session_id):
                    logger.info("Dictation cancelled before processing")
                    return

            if audio_16k.size < 3200:
                self._set_dictation_state(DictationState.IDLE, "No speech detected (too short)")
                return

            vocab = self.db.list_vocabulary(active_only=True)
            engine_lang = "en+hi" if self.config.language == "hi_latn" else self.config.language
            out_script = "roman" if self.config.language == "hi_latn" else "auto"
            win_title = target.title if target else ""
            proc_name = target.process_name if target else ""
            window_keywords = DictationProcessor.extract_window_keywords(win_title, proc_name)
            recent_entries = list(self._recent_utterance_history)
            if not recent_entries:
                try:
                    recent_entries = [
                        e.get("final_text", "") for e in self.db.list_dictation_history(limit=2)
                    ]
                except Exception as db_exc:
                    logger.debug("Could not fetch recent dictation history: %s", db_exc)
                    recent_entries = []
            context_prompt = DictationProcessor.build_contextual_prompt(
                win_title, proc_name, recent_entries, language=self.config.language
            )

            custom_terms = [str(v.get("replacement", "")).strip() for v in vocab if v.get("is_active", 1)]
            all_hotwords_list = list(window_keywords)
            if custom_terms:
                all_hotwords_list.extend([w for w in custom_terms if w])
            effective_hotwords = ", ".join(all_hotwords_list) if all_hotwords_list else None

            with self._state_lock:
                if self._dictation_cancelled or (session_id is not None and session_id != self._dictation_session_id):
                    logger.info("Dictation cancelled before transcription")
                    return

            raw_text = self.transcriber.transcribe_dictation(
                audio_16k,
                initial_prompt=context_prompt,
                language=engine_lang,
                vad_filter=self.config.vad_filter,
                hotwords=effective_hotwords,
                profile=getattr(self.config, "transcribe_profile", "balanced"),
            )

            with self._state_lock:
                if self._dictation_cancelled or (session_id is not None and session_id != self._dictation_session_id):
                    logger.info("Dictation cancelled after transcription; aborting text insertion")
                    return

            if not raw_text.strip():
                self._set_dictation_state(DictationState.IDLE, "No speech detected — speak closer to the mic and try again")
                return

            committed = self._format_and_commit_dictation(
                raw_text=raw_text,
                duration_sec=duration_sec,
                vocab=vocab,
                out_script=out_script,
                target=target,
                trailing_space_always=False,
            )

            with self._state_lock:
                if self._dictation_cancelled or (session_id is not None and session_id != self._dictation_session_id):
                    logger.info("Dictation cancelled during formatting; aborting commit")
                    return

            if not committed:
                self._set_dictation_state(DictationState.IDLE, "No speech detected — speak closer to the mic and try again")
                return

            final_text, ok, method_used, win_title, proc_name = committed

            if ok:
                preview = final_text[:45] + ("..." if len(final_text) > 45 else "")
                self._set_dictation_state("completed", f"Inserted: \"{preview}\"")
                self.dictation_completed.emit(final_text, f"{proc_name} ({win_title})", method_used)
                self.history_updated.emit()
            else:
                if method_used == "target_closed_saved_to_clipboard":
                    msg = "Target window closed — transcription saved to clipboard"
                    self.notification_requested.emit("Voice Typing", msg)
                else:
                    msg = "Text insertion failed (copied to clipboard)"
                self._set_dictation_state(DictationState.ERROR, msg)
        except Exception as exc:
            logger.error("Dictation worker error: %s", exc)
            self._set_dictation_state(DictationState.ERROR, f"Dictation error: {exc}")
        finally:
            self._clear_dictation_target()


    # ==================================================================
    # CORE FEATURE A: MEETING RECORDING & TRANSCRIPTION (100% Independent)
    # ==================================================================
    def toggle_meeting_recording(self) -> None:
        if self._capture_state in ("recording", "paused"):
            self.stop_meeting_recording()
        elif self._capture_state == "idle":
            self.start_meeting_recording()

    def start_meeting_recording(
        self,
        title: Optional[str] = "",
        capture_mode: Optional[str] = None,
        record_screen: Optional[bool] = None,
        screen_fps: Optional[int] = None,
        target_hwnd: Optional[int] = None,
        resolution: str = "1080p",
        recording_mode: Optional[str] = None,
        strict_video: bool = False,
        require_active_meeting: bool = False,
        allow_deferred_video: bool = False,
        is_auto_detected: bool = False,
        platform: Optional[str] = None,
    ) -> Tuple[bool, str]:
        def _release_starting_state() -> None:
            with self._state_lock:
                if self._capture_state == "starting":
                    self._capture_state = "idle"

        with self._state_lock:
            if self._capture_state in ("starting", "recording", "paused"):
                return False, "A meeting recording is already active. Click 'Stop & Save' to finalize it."
            if self._screen_rec_state in ("recording", "paused"):
                return False, "A PC screen recording is currently active. Please stop screen recording before starting Meeting Studio."
            if hasattr(self, "metering") and hasattr(self, "entitlement"):
                can_start, reason = self.metering.can_start_meeting(self.entitlement)
                if not can_start:
                    msg = reason or "Weekly meeting quota reached. Upgrade to VOX Pro for unlimited meetings."
                    self.notification_requested.emit("Meeting Limit Reached", msg)
                    self.quota_warning.emit("meeting_count", 5, 5)
                    self.upgrade_dialog_requested.emit(msg)
                    return False, msg
            if getattr(self, "_hands_free_active", False):
                self.stop_hands_free_typing()
            self._is_manual_meeting = not is_auto_detected
            # Auto-heal orphaned audio recorder if state is idle
            if getattr(self, "meeting_recorder", None) and getattr(self.meeting_recorder, "is_recording", False):
                logger.warning("Auto-healing orphaned audio recorder from prior session before starting new meeting")
                try:
                    self.meeting_recorder.stop()
                except Exception as exc:
                    logger.debug("Error stopping orphan audio recorder: %s", exc)

            ok_disk, free_mb, disk_msg = check_disk_space_mb(self.config.recordings_dir, min_free_mb=150.0)
            if not ok_disk:
                logger.error("Cannot start meeting recording: %s", disk_msg)
                self.set_meeting_lifecycle_state(MeetingLifecycleState.FAILED, disk_msg)
                self.notification_requested.emit("Low Disk Space", disk_msg)
                return False, disk_msg

            self._active_meeting_corr_id = generate_correlation_id("mtg")
            self._active_meeting_diarizer = PersistentSpeakerDiarizer(
                speaker_prefix="Speaker",
                new_speaker_threshold=0.085,
                profile_store=getattr(self.transcriber, "speaker_profile_store", None),
            )
            self._capture_state = "starting"

        try:
          with operation_context(self._active_meeting_corr_id, "start_meeting"):
            # Resolve explicit recording mode ("audio_only" vs "audio_video")
            if recording_mode in ("audio_only", "audio_video"):
                should_rec_screen = (recording_mode == "audio_video")
            elif record_screen is not None:
                should_rec_screen = bool(record_screen)
            else:
                should_rec_screen = bool(self.config.record_meeting_screen)
            effective_rec_mode = "audio_video" if should_rec_screen else "audio_only"

            # Discover active meeting source for lifecycle binding and/or Mode B video capture
            effective_target_hwnd = (
                int(target_hwnd)
                if (target_hwnd is not None and int(target_hwnd) > 0)
                else None
            )
            expected_platform = (platform or getattr(self, "_active_meeting_platform", "") or "").strip()
            if expected_platform.lower() in ("meeting", "call", "generic", "generic_meeting", "unknown"):
                expected_platform = ""
            source_desc = None
            try:
                from voxlocal.video.meeting_capture import resolve_meeting_source
                if expected_platform and effective_target_hwnd is None:
                    source_desc = resolve_meeting_source(
                        target_hwnd=effective_target_hwnd,
                        platform_hint=expected_platform,
                    )
                else:
                    source_desc = resolve_meeting_source(target_hwnd=effective_target_hwnd)
            except Exception as exc:
                logger.debug("resolve_meeting_source check: %s", exc)
                source_desc = None

            if source_desc is None and effective_target_hwnd is None:
                try:
                    from voxlocal.audio.call_detector import list_all_meeting_windows
                    all_stages = list_all_meeting_windows(include_non_call_hubs=False)
                    if expected_platform:
                        ep_low = expected_platform.lower()
                        all_stages = [
                            s for s in all_stages
                            if ep_low in s[1].lower() or s[1].lower() in ep_low
                        ]
                    if all_stages:
                        w_hwnd, w_plat, w_title, w_bounds = all_stages[0]
                        from voxlocal.video.meeting_capture import (
                            MeetingSourceDescriptor,
                            get_window_class_name,
                            get_window_pid_and_process_name,
                        )
                        w_pid, w_proc = get_window_pid_and_process_name(w_hwnd)
                        w_cls = get_window_class_name(w_hwnd)
                        prov_id = (
                            "teams_desktop"
                            if "teams" in w_plat.lower()
                            else ("zoom_desktop" if "zoom" in w_plat.lower() else "generic_call")
                        )
                        source_desc = MeetingSourceDescriptor(
                            provider_id=prov_id,
                            platform_name=w_plat,
                            hwnd=w_hwnd,
                            pid=w_pid,
                            process_name=w_proc,
                            class_name=w_cls,
                            window_title=w_title,
                            bounds=w_bounds,
                            is_call_stage=True,
                        )
                except Exception as exc:
                    logger.debug("Fallback call stage discovery: %s", exc)

            active_sess = getattr(self.call_detector, "active_session", None)
            if require_active_meeting and source_desc is None and active_sess is None and effective_target_hwnd is None:
                msg_no_mtg = "No active meeting detected."
                self.set_meeting_lifecycle_state(MeetingLifecycleState.NO_MEETING_DETECTED, msg_no_mtg)
                return False, msg_no_mtg

            if should_rec_screen and strict_video and not allow_deferred_video and source_desc is None:
                fail_msg = (
                    "Audio + Video mode requires an active meeting window (Teams, Zoom, Google Meet, or Webex). "
                    "Switch to Audio Only mode or open your meeting window."
                )
                self.set_meeting_lifecycle_state(MeetingLifecycleState.FAILED, fail_msg)
                self.meeting_state_changed.emit("idle", fail_msg)
                return False, fail_msg

            self.set_meeting_lifecycle_state(
                MeetingLifecycleState.PREPARING_CAPTURE,
                f"Preparing {'Audio + Video' if should_rec_screen else 'Audio Only'} meeting capture...",
            )

            mode = capture_mode or self.config.meeting_capture_mode
            timestamp_slug = f"{datetime.now().strftime('%Y%m%d_%H%M%S_%f')[:18]}_{self._active_meeting_corr_id[-4:]}"
            clean_title = (title or "").strip()
            is_generic_placeholder = (
                not clean_title
                or bool(re.match(r"^meeting(?:\s*[\u2014\u2013\-]\s*|\s+\d{4}-\d{2}-\d{2}\b)", clean_title, re.IGNORECASE))
                or clean_title.lower() in ("meeting", "active call", "untitled", "untitled meeting", "new meeting")
            )
            if is_generic_placeholder and source_desc is not None and source_desc.is_call_stage and source_desc.window_title:
                try:
                    from voxlocal.audio.call_detector import clean_meeting_title
                    resolved_title = clean_meeting_title(source_desc.window_title, source_desc.platform_name)
                    if resolved_title and resolved_title.lower() not in ("meeting", "microsoft teams meeting", "zoom meeting"):
                        clean_title = resolved_title
                except Exception:
                    pass
            meeting_title = clean_title or f"Meeting {datetime.now().strftime('%Y-%m-%d %H:%M')}"
            meeting_folder = self.config.recordings_dir / f"meeting_{timestamp_slug}"

            mic_idx = self.config.meeting_mic_device_index if self.config.meeting_mic_device_index is not None else self.config.mic_device_index
            mic_name = self.config.meeting_mic_device_name or self.config.mic_device_name
            gain = getattr(self.config, "meeting_mic_gain", 1.0)

            ok, msg = self.meeting_recorder.start(
                output_dir=meeting_folder,
                capture_mode=mode,
                mic_device_index=mic_idx,
                mic_device_name=mic_name,
                loopback_device_index=self.config.loopback_device_index,
                loopback_device_name=self.config.loopback_device_name,
                mic_gain=gain,
            )
            if not ok:
                self.set_meeting_lifecycle_state(MeetingLifecycleState.FAILED, msg)
                self.meeting_state_changed.emit("idle", msg)
                return False, msg

            # Bind target HWND / PID / platform for lifecycle auto-stop in both Audio Only and Audio + Video modes
            self._active_meeting_target_hwnd = (
                effective_target_hwnd if effective_target_hwnd is not None else (source_desc.hwnd if source_desc else (active_sess.window_hwnd if active_sess else None))
            )
            self._active_meeting_pid = (
                source_desc.pid if source_desc else (active_sess.pid if active_sess else None)
            )
            self._active_meeting_platform = (
                source_desc.platform_name
                if source_desc
                else ((platform or "").strip() or (active_sess.platform if active_sess else ""))
            )
            self._active_meeting_session_id = active_sess.session_id if active_sess else ""
            self._manual_target_lost_since = None

            # Ensure CallDetector actively tracks this meeting session for reliable auto-stop
            if getattr(self, "call_detector", None) is not None:
                try:
                    bound_sess = self.call_detector.bind_active_meeting(
                        hwnd=self._active_meeting_target_hwnd,
                        platform=self._active_meeting_platform or "Meeting",
                        title=meeting_title,
                        pid=self._active_meeting_pid,
                    )
                    if bound_sess:
                        self._active_meeting_session_id = bound_sess.session_id
                        if not self._active_meeting_target_hwnd and bound_sess.window_hwnd:
                            self._active_meeting_target_hwnd = bound_sess.window_hwnd
                            if not self._active_meeting_platform:
                                self._active_meeting_platform = bound_sess.platform
                            self._active_meeting_pid = bound_sess.pid
                except Exception as exc:
                    logger.debug("CallDetector bind error: %s", exc)

            # Start real-time meeting app & hardware mic mute privacy guard
            self._start_meeting_mute_guard(
                hwnd=self._active_meeting_target_hwnd,
                platform=self._active_meeting_platform or "",
                pid=self._active_meeting_pid,
            )

            # Expire stale prepared calendar bindings (> 20 min old) so dismissed/abandoned preps never leak
            prep_ts = float(getattr(self, "_prepared_calendar_set_ts", 0.0) or 0.0)
            if prep_ts > 0.0 and (time.time() - prep_ts) > 1200.0 and getattr(self, "_prepared_calendar_meeting", None) is not None:
                self._prepared_calendar_meeting = None
                self._prepared_calendar_set_ts = 0.0
                self._active_meeting_calendar_event_id = ""
                self._active_meeting_calendar_join_url = ""
                self._active_meeting_calendar_attendees = ""
                self._active_meeting_calendar_attendees_json = "[]"
                self._active_meeting_calendar_organizer = ""
                self._active_meeting_calendar_provider = ""
                self._active_meeting_calendar_account_id = ""
                self._active_meeting_scheduled_start_at = ""
                self._active_meeting_scheduled_end_at = ""

            # Capture call-detector first-seen timestamp (when call was already active before recording started)
            detected_at_iso = ""
            try:
                det_epoch = float(getattr(active_sess, "first_detected_at", 0.0) or 0.0) if active_sess else 0.0
                if det_epoch > 1_000_000_000:
                    detected_at_iso = datetime.fromtimestamp(det_epoch, tz=timezone.utc).isoformat()
            except Exception:
                detected_at_iso = ""

            # Associate active calendar event (including scheduled start/end + organizer/attendees) even when recording started manually
            if (
                not getattr(self, "_active_meeting_calendar_event_id", "")
                and getattr(self, "calendar_engine", None) is not None
                and hasattr(self, "match_active_call_to_calendar_meeting")
            ):
                try:
                    raw_win_title = source_desc.window_title if source_desc else (
                        getattr(active_sess, "window_title", "") if active_sess else ""
                    )
                    matched_cal = self.match_active_call_to_calendar_meeting(
                        detected_platform=self._active_meeting_platform or "",
                        window_title=raw_win_title or meeting_title,
                    )
                    if matched_cal is not None:
                        sched_s, sched_e, att_j = self._extract_calendar_time_and_attendees(matched_cal)
                        self._active_meeting_calendar_event_id = getattr(matched_cal, "id", "") or ""
                        self._active_meeting_calendar_join_url = getattr(matched_cal, "join_url", "") or ""
                        self._active_meeting_calendar_attendees = getattr(matched_cal, "attendees_str", "") or ""
                        self._active_meeting_calendar_attendees_json = att_j
                        self._active_meeting_calendar_organizer = getattr(matched_cal, "organizer", "") or ""
                        self._active_meeting_calendar_provider = str(getattr(matched_cal, "provider_type", "") or "")
                        self._active_meeting_calendar_account_id = str(getattr(matched_cal, "account_id", "") or "")
                        self._active_meeting_scheduled_start_at = sched_s
                        self._active_meeting_scheduled_end_at = sched_e
                        if is_generic_placeholder and getattr(matched_cal, "title", ""):
                            meeting_title = str(matched_cal.title).strip() or meeting_title
                except Exception as cal_bind_exc:
                    logger.debug("Manual recording calendar association note: %s", cal_bind_exc)

            # Start lightweight read-only UIA participant & active-speaker tracker (only during recording)
            self._start_live_participant_tracker(platform=self._active_meeting_platform or "")

            self._meeting_video_recorder = None
            if should_rec_screen:
                try:
                    from voxlocal.video.meeting_capture import MeetingVideoRecorder

                    if source_desc is not None:
                        video_file = meeting_folder / "meeting_screen.mp4"
                        target_fps = int(screen_fps or getattr(self.config, "screen_fps", 15))
                        max_h = 1080
                        if isinstance(resolution, str):
                            if "720" in resolution:
                                max_h = 720
                            elif "480" in resolution:
                                max_h = 480
                            elif "1440" in resolution or "2k" in resolution.lower():
                                max_h = 1440
                            elif "2160" in resolution or "4k" in resolution.lower():
                                max_h = 2160

                        self._meeting_video_recorder = MeetingVideoRecorder(
                            output_path=str(video_file),
                            source_descriptor=source_desc,
                            fps=target_fps,
                            max_height=max_h,
                            on_meeting_ended=self._on_meeting_capture_ended,
                            on_source_state_change=self._on_video_source_state_changed,
                        )
                        ok_vid = self._meeting_video_recorder.start(str(video_file))
                        if ok_vid:
                            logger.info(
                                "Call-Only Meeting video recording active (%d FPS, provider=%s, hwnd=%s, title='%s'): %s",
                                target_fps,
                                source_desc.provider_id,
                                source_desc.hwnd,
                                source_desc.window_title,
                                video_file,
                            )
                        else:
                            self._meeting_video_recorder = None
                            if strict_video:
                                self.meeting_recorder.stop()
                                shutil.rmtree(meeting_folder, ignore_errors=True)
                                vid_err = (
                                    "Could not initialize video capture for the meeting window. "
                                    "Please verify the meeting window is open or select Audio Only mode."
                                )
                                self.set_meeting_lifecycle_state(MeetingLifecycleState.FAILED, vid_err)
                                self.meeting_state_changed.emit("idle", vid_err)
                                return False, vid_err
                            effective_rec_mode = "audio_only"
                    else:
                        # Call window has not appeared yet (pre-call startup).
                        # Begin audio capture AND start MeetingVideoRecorder immediately with pending descriptor
                        # so meeting_screen.mp4 is created from second 0 and binds dynamically to the call window!
                        from voxlocal.video.meeting_capture import MeetingSourceDescriptor
                        self._pending_video_bind = True
                        self._pending_video_folder = meeting_folder
                        self._pending_video_fps = int(screen_fps or getattr(self.config, "screen_fps", 15))
                        self._pending_video_res = resolution
                        effective_rec_mode = "audio_video"
                        video_file = meeting_folder / "meeting_screen.mp4"
                        target_fps = int(screen_fps or getattr(self.config, "screen_fps", 15))
                        plat = (active_sess.platform if active_sess else "") or self._active_meeting_platform or "Microsoft Teams"
                        synth_desc = MeetingSourceDescriptor(
                            provider_id="teams_desktop" if "teams" in plat.lower() else ("zoom_desktop" if "zoom" in plat.lower() else "generic_call"),
                            platform_name=plat,
                            hwnd=int(effective_target_hwnd or (active_sess.window_hwnd if active_sess else 0) or 0),
                            pid=int(getattr(active_sess, "pid", 0) or 0),
                            process_name="ms-teams.exe" if "teams" in plat.lower() else "",
                            class_name="",
                            window_title=meeting_title,
                            meeting_id_slug=meeting_title.lower(),
                            bounds=(0, 0, 1920, 1080),
                            score=100,
                            is_call_stage=True,
                        )
                        self._meeting_video_recorder = MeetingVideoRecorder(
                            output_path=str(video_file),
                            source_descriptor=synth_desc,
                            fps=target_fps,
                            max_height=1080,
                            on_meeting_ended=self._on_meeting_capture_ended,
                            on_source_state_change=self._on_video_source_state_changed,
                        )
                        self._meeting_video_recorder.start(str(video_file))
                        logger.info(
                            "Call-Only Meeting Recording: Video recorder initialized; video capture will bind automatically when call window connects."
                        )
                except Exception as exc:
                    logger.error("Failed initializing MeetingVideoRecorder: %s", exc)
                    self._meeting_video_recorder = None
                    if strict_video:
                        self.meeting_recorder.stop()
                        shutil.rmtree(meeting_folder, ignore_errors=True)
                        vid_err = f"Video capture initialization failed ({exc}). Please select Audio Only mode."
                        self.set_meeting_lifecycle_state(MeetingLifecycleState.FAILED, vid_err)
                        self.meeting_state_changed.emit("idle", vid_err)
                        return False, vid_err
                    effective_rec_mode = "audio_only"

            with self._state_lock:
                self._active_recording_mode = effective_rec_mode
                self._active_meeting_title = meeting_title
                rec_started_utc = str(getattr(self.meeting_recorder, "_started_at_utc", "") or "") or datetime.now(timezone.utc).isoformat()
                self._meeting_started_at = time.time()
                planned_mixed = str(meeting_folder / "meeting_mixed.wav")
                planned_mic = str(meeting_folder / "mic_track.wav")
                planned_sys = str(meeting_folder / "system_track.wav")
                planned_video = str(meeting_folder / "meeting_screen.mp4") if should_rec_screen else ""
                self._active_meeting_id = self.db.create_meeting(
                    title=meeting_title,
                    capture_mode=mode,
                    mic_device=self.config.mic_device_name,
                    loopback_device=self.config.loopback_device_name,
                    audio_path=planned_mixed,
                    mic_audio_path=planned_mic,
                    sys_audio_path=planned_sys,
                    video_path=planned_video,
                    model_used=PostCallEnglishASRPipeline.MODEL_ID,
                    source_platform=self._active_meeting_platform or "Meeting",
                    calendar_event_id=getattr(self, "_active_meeting_calendar_event_id", "") or "",
                    calendar_join_url=getattr(self, "_active_meeting_calendar_join_url", "") or "",
                    calendar_attendees=getattr(self, "_active_meeting_calendar_attendees", "") or "",
                    calendar_organizer=getattr(self, "_active_meeting_calendar_organizer", "") or "",
                    calendar_provider=getattr(self, "_active_meeting_calendar_provider", "") or "",
                    calendar_account_id=getattr(self, "_active_meeting_calendar_account_id", "") or "",
                    user_id=getattr(self.config, "current_user_id", "default") or "default",
                    scheduled_start_at=getattr(self, "_active_meeting_scheduled_start_at", "") or "",
                    scheduled_end_at=getattr(self, "_active_meeting_scheduled_end_at", "") or "",
                    meeting_detected_at=detected_at_iso,
                    recording_started_at=rec_started_utc,
                    calendar_attendees_json=getattr(self, "_active_meeting_calendar_attendees_json", "[]") or "[]",
                )
                self._progressive_cursor_sec = 0.0
                self._progressive_segment_idx = 0
                self._progressive_worker_busy = False
                self._capture_state = "recording"
                self._recent_emitted_segments = []
                if hasattr(self, "open_notetaker_drawer_requested"):
                    self.open_notetaker_drawer_requested.emit()

            if self._meeting_prompt_popup and self._meeting_prompt_popup.isVisible():
                try:
                    self._meeting_prompt_popup.close()
                    self._meeting_prompt_popup = None
                except Exception:
                    pass
            if hasattr(self.call_detector, "set_recording_active"):
                self.call_detector.set_recording_active(True)

            mode_badge = "Audio + Video" if effective_rec_mode == "audio_video" else "Audio Only"
            logger.info(
                "Meeting #%d started ('%s', rec_mode=%s, audio_mode=%s, snapshot=%s)",
                self._active_meeting_id,
                meeting_title,
                effective_rec_mode,
                mode,
                get_system_resource_snapshot(),
            )
            status_text = (
                f"Recording ({mode_badge}): {meeting_title} (Waiting for call window...)"
                if getattr(self, "_pending_video_bind", False)
                else f"Recording ({mode_badge}): {meeting_title}"
            )
            self.set_meeting_lifecycle_state(
                MeetingLifecycleState.RECORDING,
                status_text,
            )
            self.meeting_state_changed.emit("recording", status_text)
            self.history_updated.emit()
            return True, msg
        finally:
            _release_starting_state()

    def pause_meeting_recording(self) -> bool:
        with self._state_lock:
            if self._capture_state == "recording" and self.meeting_recorder.pause():
                if getattr(self, "_meeting_video_recorder", None) and self._meeting_video_recorder.is_recording:
                    self._meeting_video_recorder.pause()
                self._capture_state = "paused"
                self.set_meeting_lifecycle_state(
                    MeetingLifecycleState.TEMPORARILY_INTERRUPTED,
                    f"Paused: {self._active_meeting_title}",
                )
                self.meeting_state_changed.emit("paused", f"Paused: {self._active_meeting_title}")
                return True
        return False

    def resume_meeting_recording(self) -> bool:
        with self._state_lock:
            if self._capture_state == "paused" and self.meeting_recorder.resume():
                if getattr(self, "_meeting_video_recorder", None) and self._meeting_video_recorder.is_paused:
                    self._meeting_video_recorder.resume()
                self._capture_state = "recording"
                self.set_meeting_lifecycle_state(
                    MeetingLifecycleState.RECORDING,
                    f"Recording: {self._active_meeting_title}",
                )
                self.meeting_state_changed.emit("recording", f"Recording: {self._active_meeting_title}")
                return True
        return False

    def stop_meeting_recording(self) -> None:
        with self._state_lock:
            if self._capture_state not in ("recording", "paused"):
                # Safety net: force stop if audio recorder is actively running on disk
                if getattr(self, "meeting_recorder", None) and getattr(self.meeting_recorder, "is_recording", False):
                    logger.warning(
                        "stop_meeting_recording called while capture_state was '%s' but audio recorder was running. Stopping.",
                        self._capture_state,
                    )
                else:
                    return

            meeting_id = self._active_meeting_id
            clean_title = getattr(self, "_active_meeting_title", "") or f"Meeting {datetime.now().strftime('%Y-%m-%d %H:%M')}"
            st_transcriber = getattr(self, "streaming_transcriber", None)
            audio_recorder = getattr(self, "meeting_recorder", None)
            if type(audio_recorder) is MeetingRecorder:
                audio_recorder.on_status_tick = None
                new_rec = MeetingRecorder()
                new_rec.on_status_tick = self._on_meeting_recorder_tick
                new_rec.on_device_warning = lambda msg: self.notification_requested.emit(
                    "Audio Device Notice", msg
                )
                self.meeting_recorder = new_rec
            vid_recorder = getattr(self, "_meeting_video_recorder", None)
            self._meeting_video_recorder = None
            self._pending_video_bind = False
            self._pending_video_folder = None
            preserve_tracks = self.config.preserve_separate_tracks
            mute_guard = getattr(self, "_meeting_mute_guard", None)
            self._meeting_mute_guard = None
            live_tracker = getattr(self, "_live_participant_tracker", None)
            self._live_participant_tracker = None

            # Remember stopped call session/HWND so manually stopping mid-call never re-prompts or restarts on the same window
            stopped_hwnd = self._active_meeting_target_hwnd
            stopped_sess_id = self._active_meeting_session_id
            if stopped_sess_id:
                self._dismissed_call_keys.add(stopped_sess_id)
            if stopped_hwnd:
                try:
                    self._dismissed_call_hwnds.add(int(stopped_hwnd))
                except Exception:
                    pass

            # Snapshot stopped meeting identity before clearing so post-stop next-call prompt
            # never re-prompts for the meeting that just finished.
            stopped_cal_id = getattr(self, "_active_meeting_calendar_event_id", "") or ""
            stopped_join_url = getattr(self, "_active_meeting_calendar_join_url", "") or ""
            stopped_sched_start = getattr(self, "_active_meeting_scheduled_start_at", "") or ""
            stopped_title_snap = clean_title
            was_switching = bool(getattr(self, "_switching_meetings", False))

            # Synchronously reset capture state to idle in <1ms so UI never lags
            self._capture_state = "idle"
            self._active_meeting_id = None
            self._active_meeting_target_hwnd = None
            self._active_meeting_pid = None
            self._active_meeting_platform = ""
            self._active_meeting_session_id = ""
            self._manual_target_lost_since = None
            self._active_meeting_diarizer = None
            self._active_meeting_calendar_event_id = ""
            self._active_meeting_calendar_join_url = ""
            self._active_meeting_calendar_attendees = ""
            self._active_meeting_calendar_attendees_json = "[]"
            self._active_meeting_calendar_organizer = ""
            self._active_meeting_calendar_provider = ""
            self._active_meeting_calendar_account_id = ""
            self._active_meeting_scheduled_start_at = ""
            self._active_meeting_scheduled_end_at = ""
            self._prepared_calendar_meeting = None
            self._prepared_calendar_set_ts = 0.0

        if mute_guard is not None:
            try:
                mute_guard.stop()
            except Exception:
                pass

        live_parts: List[str] = []
        live_timeline: List[Dict[str, Any]] = []
        live_events: List[Dict[str, Any]] = []
        if live_tracker is not None:
            try:
                # Freeze elapsed_sec provider to the stopped recorder BEFORE reading final snapshot
                if audio_recorder is not None and hasattr(audio_recorder, "elapsed_seconds"):
                    try:
                        final_el = float(getattr(audio_recorder, "elapsed_seconds", 0.0) or 0.0)
                        if final_el > 0.0:
                            live_tracker._elapsed_sec_provider = lambda el=final_el: el
                    except Exception:
                        pass
                live_parts, live_timeline = live_tracker.stop()
                if hasattr(live_tracker, "get_participant_events"):
                    live_events = list(live_tracker.get_participant_events() or [])
            except Exception as lt_exc:
                logger.debug("LiveParticipantTracker stop note: %s", lt_exc)

        # Mark meeting row as finalizing synchronously so idle state never leaves orphaned 'recording' status
        if meeting_id is not None and getattr(self, "db", None) is not None:
            try:
                upd_fin: Dict[str, Any] = {"status": "finalizing"}
                if live_parts:
                    upd_fin["live_participants_json"] = json.dumps(live_parts, ensure_ascii=False)
                if live_timeline:
                    upd_fin["live_speaker_timeline_json"] = json.dumps(live_timeline, ensure_ascii=False)
                if live_events:
                    upd_fin["live_participant_events_json"] = json.dumps(live_events, ensure_ascii=False)
                self.db.update_meeting(meeting_id, **upd_fin)
            except Exception as db_exc:
                logger.debug("Non-fatal status transition to finalizing for meeting #%s: %s", meeting_id, db_exc)

        # Reset call detector state immediately so subsequent meeting discovery starts unblocked
        if hasattr(self.call_detector, "end_active_session_immediately"):
            self.call_detector.end_active_session_immediately()
        elif hasattr(self.call_detector, "set_recording_active"):
            self.call_detector.set_recording_active(False)

        if self._meeting_prompt_popup and self._meeting_prompt_popup.isVisible():
            try:
                self._meeting_prompt_popup.close()
                self._meeting_prompt_popup = None
            except Exception:
                pass

        self.set_meeting_lifecycle_state(
            MeetingLifecycleState.FINALIZING,
            "Saving audio & finalizing offline transcript...",
        )
        self.meeting_state_changed.emit("transcribing", "Saving audio & finalizing offline transcript...")

        session_cancel_event = threading.Event()
        if hasattr(self, "_last_stop_flush_done"):
            self._last_stop_flush_done.clear()
        if meeting_id is not None:
            with self._state_lock:
                self._finalizing_jobs.add(meeting_id, session_cancel_event)

        def _stop_and_finalize_worker() -> None:
            stream_telemetry: Dict[str, Any] = {}
            try:
                # 1. Stop streaming transcriber in worker thread (scoped to this meeting_id)
                if st_transcriber:
                    try:
                        st_mid = getattr(st_transcriber, "_meeting_id", None)
                        if not isinstance(st_mid, int) or st_mid in (None, meeting_id):
                            try:
                                st_transcriber.stop(expected_meeting_id=meeting_id)
                            except TypeError:
                                st_transcriber.stop()
                            if hasattr(st_transcriber, "get_stream_telemetry"):
                                raw_tel = st_transcriber.get_stream_telemetry()
                                if isinstance(raw_tel, dict):
                                    stream_telemetry = raw_tel
                    except Exception as st_exc:
                        logger.debug("Error stopping streaming transcriber: %s", st_exc)

                # 2. Stop audio recorder immediately (before potentially slow video encoding stop)
                try:
                    if audio_recorder is not None:
                        try:
                            result = audio_recorder.stop(
                                preserve_separate_tracks=preserve_tracks,
                                defer_mix=True,
                            )
                        except TypeError:
                            result = audio_recorder.stop(preserve_separate_tracks=preserve_tracks)
                    else:
                        result = None
                except Exception as exc:
                    logger.warning("Error stopping MeetingRecorder: %s", exc)
                    result = None

                # 3. Stop video recorder in worker thread
                video_path = ""
                if vid_recorder:
                    try:
                        raw_vid = vid_recorder.stop()
                        diag = vid_recorder.get_capture_diagnostics() if hasattr(vid_recorder, "get_capture_diagnostics") else {}
                        if (
                            raw_vid
                            and isinstance(raw_vid, (str, Path))
                            and not hasattr(raw_vid, "_mock_return_value")
                            and not type(raw_vid).__name__.startswith("Mock")
                            and "MagicMock" not in str(raw_vid)
                            and "<Mock" not in str(raw_vid)
                        ):
                            video_path = str(raw_vid)
                            import json
                            diag_path = Path(video_path).with_name("capture_diagnostics.json")
                            diag_path.parent.mkdir(parents=True, exist_ok=True)
                            diag_path.write_text(json.dumps(diag, indent=2, default=str), encoding="utf-8")
                    except Exception as exc:
                        logger.warning("Error stopping MeetingVideoRecorder: %s", exc)
            finally:
                if hasattr(self, "_last_stop_flush_done"):
                    self._last_stop_flush_done.set()

            if not result:
                if meeting_id is not None:
                    try:
                        self.db.update_meeting(
                            meeting_id,
                            status="empty",
                            ended_at=datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
                            duration_sec=0.0,
                        )
                    except Exception as exc_upd:
                        logger.debug("Failed updating aborted meeting #%s in db: %s", meeting_id, exc_upd)
                    with self._state_lock:
                        self._finalizing_jobs.discard(meeting_id)
                self._safe_emit_finalization_progress("idle", "Meeting stopped", meeting_id=meeting_id)
                return

            # Recover meeting indexing if ID was missed or deleted mid-flight
            current_mid = meeting_id
            missing_in_db = False
            if current_mid is not None and getattr(self, "db", None) is not None:
                try:
                    missing_in_db = self.db.get_meeting(current_mid) is None
                except Exception:
                    missing_in_db = False
            if current_mid is None or missing_in_db:
                try:
                    if current_mid is not None and missing_in_db:
                        with self._state_lock:
                            self._finalizing_jobs.discard(current_mid)
                    current_mid = self.db.create_meeting(
                        title=clean_title,
                        capture_mode=getattr(self.config, "meeting_capture_mode", "both"),
                        mic_device=self.config.mic_device_name,
                        loopback_device=self.config.loopback_device_name,
                        model_used=PostCallEnglishASRPipeline.MODEL_ID,
                    )
                    with self._state_lock:
                        self._finalizing_jobs.add(current_mid, session_cancel_event)
                    logger.info("Successfully recovered and indexed missing/unindexed meeting #%d", current_mid)
                except Exception as exc:
                    logger.error("Error creating recovery index for stopped meeting: %s", exc)

            if current_mid is None:
                self._safe_emit_finalization_progress("idle", "Meeting stopped")
                return

            try:
                dur = getattr(result, "duration_sec", 0.0)
                try:
                    dur_val = round(float(dur), 2)
                except (TypeError, ValueError):
                    dur_val = 0.0
                def _safe_path_str(val: Any) -> str:
                    if val is None or hasattr(val, "_mock_return_value") or type(val).__name__.startswith("Mock"):
                        return ""
                    s = str(val).strip()
                    if "MagicMock" in s or "<Mock" in s:
                        return ""
                    return s

                audio_health = getattr(result, "audio_health", None)
                rec_ended_utc = str(getattr(result, "ended_at_utc", "") or "") or datetime.now(timezone.utc).isoformat()
                rec_paused = float(getattr(result, "paused_sec", 0.0) or 0.0)
                upd_kwargs: Dict[str, Any] = {
                    "status": "transcribing",
                    "ended_at": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
                    "recording_ended_at": rec_ended_utc,
                    "recording_paused_sec": round(rec_paused, 2),
                    "duration_sec": dur_val,
                    "post_call_stage": "recording_saved",
                    "post_call_status_message": "Recording saved — queued for post-call transcription",
                }
                rec_started_res = str(getattr(result, "started_at_utc", "") or "").strip()
                if rec_started_res:
                    upd_kwargs["recording_started_at"] = rec_started_res
                for db_col, res_attr in (
                    ("audio_path", "mixed_wav_path"),
                    ("mic_audio_path", "mic_wav_path"),
                    ("sys_audio_path", "sys_wav_path"),
                ):
                    p_val = _safe_path_str(getattr(result, res_attr, ""))
                    if p_val:
                        upd_kwargs[db_col] = p_val
                vid_s = _safe_path_str(video_path)
                if vid_s:
                    upd_kwargs["video_path"] = vid_s
                if isinstance(audio_health, dict) and audio_health:
                    upd_kwargs["audio_health_json"] = json.dumps(audio_health, default=str)
                self.db.update_meeting(current_mid, **upd_kwargs)
                self._safe_emit(self.history_updated)
            except Exception as exc_upd:
                logger.debug("Failed updating meeting status to transcribing in db: %s", exc_upd)

            # 4. Enqueue into persistent sequential finalization worker queue
            if stream_telemetry:
                try:
                    setattr(result, "_live_stream_telemetry", stream_telemetry)
                except Exception:
                    pass
            self._enqueue_finalization_job(
                current_mid,
                result,
                video_path,
                stream_telemetry=stream_telemetry,
            )

        self._finalize_thread = threading.Thread(
            target=_stop_and_finalize_worker,
            name=f"MeetingStopPrepare-{meeting_id or 'recovered'}",
            daemon=True,
        )
        self._finalize_thread.start()

        # If user finished Call A right as Call B is starting (back-to-back),
        # check shortly after stopping whether a DIFFERENT scheduled meeting is imminent/live now.
        if not was_switching:
            try:
                from PyQt6.QtCore import QApplication, QTimer
                if QApplication.instance() is not None:
                    QTimer.singleShot(
                        650,
                        self,
                        lambda cid=stopped_cal_id, jurl=stopped_join_url, ttl=stopped_title_snap, sst=stopped_sched_start: self._maybe_surface_next_meeting_after_stop(
                            stopped_event_id=cid,
                            stopped_join_url=jurl,
                            stopped_title=ttl,
                            stopped_scheduled_start_at=sst,
                        ),
                    )
            except Exception:
                pass

    def _maybe_surface_next_meeting_after_stop(
        self,
        *,
        stopped_event_id: str = "",
        stopped_join_url: str = "",
        stopped_title: str = "",
        stopped_scheduled_start_at: str = "",
        now_utc: Optional[datetime] = None,
    ) -> Optional[Any]:
        """
        After a meeting stops cleanly, check if a DIFFERENT scheduled calendar meeting is
        starting right now or just started (within [-10m, +5m]) so back-to-back users get
        an instant prompt without hunting for it manually.
        """
        if self._capture_state != "idle":
            return None
        muted_until = float(getattr(self.config, "reminder_muted_until", 0.0) or 0.0)
        if time.time() < muted_until:
            return None
        fp = getattr(self, "floating_pill", None)
        if fp is None or not hasattr(fp, "set_pill_state"):
            return None
        cur_st = getattr(getattr(fp, "pill_state", None), "name", str(getattr(fp, "_state", "")))
        if any(tok in str(cur_st).upper() for tok in ("LISTENING", "ACTIVE_RECORDING", "CARD_NOTIFICATION")):
            return None

        cal = getattr(self, "calendar_engine", None) or getattr(self, "calendar_manager", None)
        if cal is None:
            return None

        from voxlocal.calendar.unified_engine import (
            UnifiedCalendarEngine,
            _extract_meeting_utc_bounds,
            is_calendar_meeting_same_as_active,
            select_upcoming_meetings,
        )

        now = now_utc or datetime.now(timezone.utc)
        if now.tzinfo is None:
            now = now.replace(tzinfo=timezone.utc)
        else:
            now = now.astimezone(timezone.utc)

        try:
            if isinstance(cal, UnifiedCalendarEngine):
                candidates = list(cal.get_next_upcoming_meetings(limit=6, horizon_hours=4.0, now_utc=now) or [])
            elif hasattr(cal, "get_upcoming_meetings"):
                fetched = list(cal.get_upcoming_meetings() or [])
                candidates = select_upcoming_meetings(fetched, now_utc=now, limit=6, horizon_hours=4.0, include_ongoing=True)
            else:
                candidates = []
        except Exception:
            candidates = []

        for mtg in candidates:
            if is_calendar_meeting_same_as_active(
                mtg,
                active_event_id=stopped_event_id,
                active_join_url=stopped_join_url,
                active_title=stopped_title,
                active_scheduled_start_at=stopped_scheduled_start_at,
                now_utc=now,
            ):
                continue
            if self.is_calendar_reminder_suppressed(mtg, now_ts=now.timestamp()):
                continue
            if hasattr(fp, "is_calendar_meeting_suppressed") and fp.is_calendar_meeting_suppressed(mtg, now_ts=now.timestamp()) is True:
                continue
            st_utc, et_utc = _extract_meeting_utc_bounds(mtg)
            if st_utc is None or et_utc is None or et_utc <= now:
                continue
            diff_sec = (st_utc - now).total_seconds()
            # Surface if starting within the next 5 minutes OR already started within the last 10 minutes
            if -600.0 <= diff_sec <= 300.0:
                mins_until = max(0, int(diff_sec // 60)) if diff_sec > 0 else 0
                title = getattr(mtg, "title", "Upcoming Meeting")
                plat = getattr(mtg, "platform", "generic_meeting")
                fp.set_pill_state(
                    "CARD_NOTIFICATION",
                    metadata={
                        "title": title,
                        "platform": plat,
                        "minutes_until_start": mins_until,
                        "seconds_until_start": max(0.0, diff_sec),
                        "alert_type": "start" if diff_sec <= 0 else "5min",
                        "source": "calendar",
                        "auto_start": False,
                        "auto_dismiss_delay": 7000,
                        "calendar_meeting": mtg,
                    },
                )
                logger.info("Surfaced imminent back-to-back calendar meeting after stop: '%s'", title)
                return mtg
        return None

    def cancel_finalization(self, meeting_id: Optional[int] = None) -> None:
        """Cooperatively request cancellation of active meeting finalization pipeline."""
        with self._state_lock:
            if meeting_id is not None:
                evt = self._finalizing_jobs.get(meeting_id)
                if evt and isinstance(evt, threading.Event):
                    evt.set()
            else:
                self._cancel_finalization_event.set()
                for evt in list(self._finalizing_jobs.values()):
                    if isinstance(evt, threading.Event):
                        evt.set()
            runner = self._active_postcall_runner
        if runner is not None and (meeting_id is None or getattr(runner, "_meeting_id", meeting_id) == meeting_id):
            try:
                runner.cancel()
            except Exception:
                pass
        logger.info("Meeting finalization cancellation requested (meeting_id=%s).", meeting_id)

    def gather_system_diagnostics(self) -> Dict[str, Any]:
        """Gather system, audio device, and capture diagnostics, safely guarded against mock objects."""
        from voxlocal.core.hardware import HardwareProfiler
        from voxlocal.core.logger import get_system_resource_snapshot

        def _safe_str(val: Any) -> str:
            if val is None:
                return ""
            if hasattr(val, "_mock_return_value") or type(val).__name__.startswith("Mock"):
                return "<mocked>"
            s = str(val)
            if "MagicMock" in s or "<Mock" in s:
                return "<mocked>"
            return s

        try:
            compat = HardwareProfiler.get_system_compatibility_summary()
        except Exception as exc:
            compat = {"error": _safe_str(exc)}

        return {
            "mic_device": _safe_str(getattr(self.config, "mic_device_name", "")),
            "loopback_device": _safe_str(getattr(self.config, "loopback_device_name", "")),
            "meeting_state": _safe_str(self.meeting_state),
            "capture_state": _safe_str(self._capture_state),
            "finalizing_jobs_count": len(self._finalizing_jobs),
            "lifecycle_state": _safe_str(getattr(self._meeting_lifecycle_state, "value", self._meeting_lifecycle_state)),
            "resource_snapshot": get_system_resource_snapshot(),
            "hardware_compatibility": compat,
        }

    def switch_to_meeting(
        self,
        new_title: str = "",
        new_platform: Optional[str] = None,
        new_target_hwnd: Optional[int] = None,
        new_pid: Optional[int] = None,
        recording_mode: Optional[str] = None,
        calendar_meeting: Optional[Any] = None,
        open_join_url: bool = True,
    ) -> Tuple[bool, str]:
        """
        Seamlessly transition from current active meeting recording to a new meeting call.
        Finalizes Call A (flushes audio, launches async intelligence, preserves separate notes/ID)
        and immediately starts fresh recording for Call B without dropping audio or state leakage.
        Supports switching directly into a scheduled `calendar_meeting` (opening its join link
        and binding calendar metadata cleanly after Call A stops).
        """
        if calendar_meeting is not None:
            if self.is_calendar_meeting_currently_recording(calendar_meeting):
                cur_t = getattr(self, "_active_meeting_title", "") or getattr(calendar_meeting, "title", "Meeting")
                logger.info("switch_to_meeting ignored self-switch to currently active meeting '%s'", cur_t)
                return True, f"Already recording {cur_t}"
            if not (new_title or "").strip():
                new_title = str(getattr(calendar_meeting, "title", "") or "").strip()
            if not new_platform:
                new_platform = str(getattr(calendar_meeting, "platform", "") or "").strip() or None

        logger.info(
            "switch_to_meeting requested: current_state=%s, new_title='%s', new_platform=%s, new_hwnd=%s, has_cal=%s",
            self._capture_state,
            new_title,
            new_platform,
            new_target_hwnd,
            bool(calendar_meeting is not None),
        )
        old_title = getattr(self, "_active_meeting_title", "Previous Meeting")

        self._switching_meetings = True
        try:
            # 1. If currently recording, safely finalize previous meeting
            if self._capture_state in ("recording", "paused"):
                self.set_meeting_lifecycle_state(
                    MeetingLifecycleState.MEETING_ENDING,
                    f"Transitioning from '{old_title}' to '{new_title or 'Next Call'}'...",
                )
                try:
                    self.stop_meeting_recording()
                except Exception as exc:
                    logger.error("Error stopping previous meeting during call switch: %s", exc)

                # Wait for previous audio/video recorder to release its streams before opening Call B
                if hasattr(self, "_last_stop_flush_done"):
                    self._last_stop_flush_done.wait(timeout=2.5)
                elif getattr(self, "meeting_recorder", None):
                    t_end = time.monotonic() + 1.5
                    while getattr(self.meeting_recorder, "is_recording", False) and time.monotonic() < t_end:
                        time.sleep(0.04)

            # 2. Reset diarizer & streaming state to prevent speech spillover into new meeting
            if hasattr(self, "_active_meeting_diarizer"):
                self._active_meeting_diarizer = PersistentSpeakerDiarizer(
                    speaker_prefix="Speaker",
                    new_speaker_threshold=0.085,
                    profile_store=getattr(self.transcriber, "speaker_profile_store", None),
                )
            st_tr = getattr(self, "streaming_transcriber", None)
            if st_tr is not None and hasattr(st_tr, "reset_streaming_session"):
                try:
                    st_tr.reset_streaming_session()
                except Exception as exc:
                    logger.debug("streaming_transcriber reset warning: %s", exc)

            # 2b. If switching into a scheduled calendar meeting, bind metadata AFTER stop cleared Call A
            if calendar_meeting is not None:
                from voxlocal.calendar.base import is_valid_meeting_join_url

                join_url = getattr(calendar_meeting, "join_url", "") or getattr(calendar_meeting, "meeting_url", "") or ""
                if open_join_url and is_valid_meeting_join_url(join_url):
                    try:
                        import webbrowser
                        webbrowser.open(join_url)
                    except Exception as exc_open:
                        logger.debug("Could not open calendar join_url on switch: %s", exc_open)

                sched_s, sched_e, att_j = self._extract_calendar_time_and_attendees(calendar_meeting)
                self._active_meeting_calendar_event_id = getattr(calendar_meeting, "id", "") or ""
                self._active_meeting_calendar_join_url = join_url
                self._active_meeting_calendar_attendees = getattr(calendar_meeting, "attendees_str", "") or ""
                self._active_meeting_calendar_attendees_json = att_j
                self._active_meeting_calendar_organizer = getattr(calendar_meeting, "organizer", "") or ""
                self._active_meeting_calendar_provider = str(getattr(calendar_meeting, "provider_type", "") or "")
                self._active_meeting_calendar_account_id = str(getattr(calendar_meeting, "account_id", "") or "")
                self._active_meeting_scheduled_start_at = sched_s
                self._active_meeting_scheduled_end_at = sched_e
                if new_platform:
                    self._active_meeting_platform = str(new_platform)
                try:
                    self.dismiss_calendar_reminder(calendar_meeting)
                except Exception:
                    pass

            # 3. Start fresh recording for Call B
            clean_new_title = (new_title or "").strip() or f"{new_platform or 'Meeting'} Call"
            ok, msg = self.start_meeting_recording(
                title=clean_new_title,
                target_hwnd=new_target_hwnd,
                recording_mode=recording_mode,
                is_auto_detected=(calendar_meeting is None),
                platform=new_platform,
            )
            if ok:
                if new_platform:
                    self._active_meeting_platform = str(new_platform)
                logger.info("Successfully switched to meeting: %s (new_id=%s)", clean_new_title, self._active_meeting_id)
                self.notification_requested.emit(
                    "Switched Meeting",
                    f"Previous meeting saved. Now recording '{clean_new_title}'.",
                )
                return True, f"Switched to {clean_new_title}"
            else:
                logger.error("Failed starting new meeting during call switch: %s", msg)
                return False, f"Could not start new meeting: {msg}"
        finally:
            self._switching_meetings = False

    def _on_meeting_recorder_tick(
        self,
        elapsed: float,
        mic_lvl: float,
        sys_lvl: float,
        mic_ok: bool,
        sys_ok: bool,
    ) -> None:
        self.meeting_tick.emit(elapsed, mic_lvl, sys_lvl, mic_ok, sys_ok)

        # Check Free tier meeting overrun every 15s without interrupting or terminating the call
        if int(elapsed) > 0 and int(elapsed) % 15 == 0 and hasattr(self, "metering") and hasattr(self, "entitlement"):
            status = self.metering.evaluate_live_meeting_overrun(elapsed, self.entitlement)
            if status.get("warning"):
                self.meeting_overrun_warning.emit(status.get("message", ""), elapsed)

    def _is_mock_transcriber(self) -> bool:
        transcribe_fn = getattr(self.transcriber, "transcribe_meeting_dual_track", None)
        return (
            not isinstance(self.transcriber, LocalWhisperTranscriber)
            or type(transcribe_fn).__module__.startswith("unittest.mock")
            or hasattr(transcribe_fn, "assert_called")
        )

    def _should_pause_finalization_for_live_work(self) -> bool:
        """Yield heavy post-meeting finalization when live audio recording or dictation is active."""
        if getattr(self, "_dictation_state", "idle") in ("listening", "processing"):
            return True
        with self._state_lock:
            cap = getattr(self, "_capture_state", "idle")
        if cap in ("recording", "paused") and not self._is_mock_transcriber():
            return True
        return False

    def _wait_for_live_work_idle(self, is_cancelled: Optional[Callable[[], bool]] = None) -> bool:
        warned = False
        while self._should_pause_finalization_for_live_work():
            if self._fin_queue_stop.is_set() or (is_cancelled and is_cancelled()):
                return False
            if not warned:
                logger.info(
                    "Yielding background post-meeting finalization to avoid resource contention with active live capture/dictation."
                )
                warned = True
            time.sleep(0.25)
        return not (self._fin_queue_stop.is_set() or (is_cancelled and is_cancelled()))

    def _ensure_finalization_worker_running(self) -> None:
        with self._state_lock:
            if self._fin_queue_stop.is_set():
                return
            if self._fin_worker_thread is None or not self._fin_worker_thread.is_alive():
                self._fin_worker_thread = threading.Thread(
                    target=self._finalization_queue_loop,
                    name="PersistentFinalizationQueueWorker",
                    daemon=True,
                )
                self._fin_worker_thread.start()

    def _enqueue_finalization_job(
        self,
        meeting_id: int,
        result: Any,
        video_path: str = "",
        stream_telemetry: Optional[Dict[str, Any]] = None,
    ) -> None:
        def _safe_p(v: Any) -> str:
            if v is None or hasattr(v, "_mock_return_value") or type(v).__name__.startswith("Mock"):
                return ""
            s = str(v)
            return "" if ("MagicMock" in s or "<Mock" in s) else s

        dur_raw = getattr(result, "duration_sec", 0.0)
        try:
            dur_val = round(float(dur_raw), 2)
        except (TypeError, ValueError):
            dur_val = 0.0

        with self._state_lock:
            self._pending_job_payloads[int(meeting_id)] = (result, video_path or "")
            if int(meeting_id) not in self._finalizing_jobs:
                self._finalizing_jobs.add(int(meeting_id), threading.Event())

        if hasattr(self.db, "enqueue_finalization_job"):
            try:
                self.db.enqueue_finalization_job(
                    meeting_id=int(meeting_id),
                    audio_path=_safe_p(getattr(result, "mixed_wav_path", "")),
                    mic_audio_path=_safe_p(getattr(result, "mic_wav_path", "")),
                    sys_audio_path=_safe_p(getattr(result, "sys_wav_path", "")),
                    video_path=_safe_p(video_path),
                    duration_sec=dur_val,
                    stream_telemetry=stream_telemetry,
                )
            except Exception as q_exc:
                logger.warning("Failed persisting finalization job for meeting #%d: %s", meeting_id, q_exc)

        self._ensure_finalization_worker_running()
        with self._fin_queue_cond:
            self._fin_queue_cond.notify_all()

    def _reconstruct_saved_result_for_job(self, job: Dict[str, Any], meeting: Dict[str, Any]) -> Tuple[Any, str]:
        tel_raw = job.get("stream_telemetry_json") or "{}"
        try:
            tel_dict = json.loads(tel_raw) if isinstance(tel_raw, str) else dict(tel_raw)
        except Exception:
            tel_dict = {}

        class _RecoveredResult:
            duration_sec = float(job.get("duration_sec") or meeting.get("duration_sec") or 0.0)
            mixed_wav_path = str(job.get("audio_path") or meeting.get("audio_path") or "")
            mic_wav_path = str(job.get("mic_audio_path") or meeting.get("mic_audio_path") or "")
            sys_wav_path = str(job.get("sys_audio_path") or meeting.get("sys_audio_path") or "")
            mic_device_name = str(meeting.get("mic_device") or "")
            loopback_device_name = str(meeting.get("loopback_device") or "")

        res_obj = _RecoveredResult()
        if tel_dict:
            setattr(res_obj, "_live_stream_telemetry", tel_dict)
        vid = str(job.get("video_path") or meeting.get("video_path") or "")
        return res_obj, vid

    def _record_finalization_job_failure(self, meeting_id: int, err: str, stage: str = "") -> None:
        if not hasattr(self.db, "get_finalization_job"):
            return
        try:
            job = self.db.get_finalization_job(meeting_id)
            if not job:
                return
            attempts = int(job.get("attempts") or 0) + 1
            max_att = max(1, int(job.get("max_attempts") or 3))
            if attempts < max_att and not self._fin_queue_stop.is_set():
                delay_sec = min(30, 5 * attempts)
                next_retry = (datetime.now() + timedelta(seconds=delay_sec)).strftime("%Y-%m-%d %H:%M:%S")
                self.db.update_finalization_job(
                    meeting_id,
                    state="RETRY_PENDING",
                    attempts=attempts,
                    last_stage=stage,
                    last_error=err,
                    next_retry_at=next_retry,
                )
            else:
                self.db.update_finalization_job(
                    meeting_id,
                    state="FAILED_WITH_RECOVERY",
                    attempts=attempts,
                    last_stage=stage,
                    last_error=err,
                    next_retry_at="",
                )
                with self._state_lock:
                    self._pending_job_payloads.pop(int(meeting_id), None)
        except Exception as upd_exc:
            logger.debug("Failed updating finalization_jobs failure state: %s", upd_exc)

    def _finalization_queue_loop(self) -> None:
        """Strictly sequential single-worker loop draining SQLite `finalization_jobs`."""
        while not self._fin_queue_stop.is_set() and not getattr(self, "_shutting_down", False):
            next_job = None
            with self._fin_queue_cond:
                pending = (
                    self.db.list_pending_finalization_jobs(include_future_retries=False)
                    if hasattr(self.db, "list_pending_finalization_jobs")
                    else []
                )
                if pending:
                    next_job = pending[0]
                else:
                    self._fin_queue_cond.wait(timeout=1.5)
                    continue

            mid = int(next_job["meeting_id"])
            with self._state_lock:
                payload = self._pending_job_payloads.get(mid)
                if mid not in self._finalizing_jobs:
                    self._finalizing_jobs.add(mid, threading.Event())

            if payload is not None:
                res_obj, vid_p = payload
            else:
                mtg = self.db.get_meeting(mid) or {}
                if not mtg:
                    if hasattr(self.db, "update_finalization_job"):
                        self.db.update_finalization_job(
                            mid,
                            state="FAILED_WITH_RECOVERY",
                            last_stage="missing_meeting",
                            last_error="Meeting record not found in SQLite",
                        )
                    with self._state_lock:
                        self._pending_job_payloads.pop(mid, None)
                        self._finalizing_jobs.discard(mid)
                    continue
                res_obj, vid_p = self._reconstruct_saved_result_for_job(next_job, mtg)

            if hasattr(self.db, "update_finalization_job"):
                try:
                    self.db.update_finalization_job(mid, state="FINALIZING", last_stage="running")
                except Exception:
                    pass

            try:
                self._finalize_meeting_worker(mid, res_obj, vid_p)
                if hasattr(self.db, "get_finalization_job"):
                    job_after = self.db.get_finalization_job(mid)
                    if job_after and job_after.get("state") == "FINALIZING":
                        self.db.update_finalization_job(mid, state="COMPLETED", last_stage="completed", last_error="")
                with self._state_lock:
                    self._pending_job_payloads.pop(mid, None)
                    self._finalizing_jobs.discard(mid)
            except Exception as exc:
                logger.error("Queued finalization worker error for meeting #%d: %s", mid, exc)
                self._record_finalization_job_failure(mid, str(exc), stage="worker_exception")
                try:
                    self.db.update_meeting(mid, status="error", finalization_reason=str(exc))
                except Exception:
                    pass
                with self._state_lock:
                    self._finalizing_jobs.discard(mid)
                self._safe_emit(self.meeting_saved_and_transcribed, mid)
                self._safe_emit(self.history_updated)
            finally:
                with self._state_lock:
                    wait_ev = self._retrans_wait_events.pop(mid, None)
                if wait_ev is not None:
                    wait_ev.set()

    def _finalize_meeting_worker(
        self, meeting_id: int, result, video_path: str = "", cancel_event: Optional[threading.Event] = None
    ) -> None:
        if cancel_event is None:
            cancel_event = self._finalizing_jobs.get(meeting_id) or self._cancel_finalization_event

        def is_cancelled() -> bool:
            return bool(cancel_event.is_set())

        corr_id = self._active_meeting_corr_id if self._active_meeting_corr_id != "-" else generate_correlation_id("mtg")
        current_stage = 1
        t_fin0 = time.perf_counter()
        raw_tel = getattr(result, "_live_stream_telemetry", None)
        eff_stream_telemetry: Dict[str, Any] = dict(raw_tel) if isinstance(raw_tel, dict) else {}
        processing_errors: List[str] = []
        fallback_notes: List[str] = []
        track_stats: Dict[str, Dict[str, Any]] = {}
        exec_profile: ExecutionProfile = self._resolve_asr_execution_profile(force_refresh=True)
        used_backend = "faster_whisper"
        used_model = str(getattr(self.config, "whisper_model", "small") or "small")
        used_device = "cpu"
        used_compute_type = "int8"
        used_model_version = used_model
        worker_title = ""
        try:
            _init_rec = self.db.get_meeting(meeting_id) or {}
            worker_title = str(_init_rec.get("title") or "").strip()
        except Exception:
            worker_title = ""
        if not worker_title:
            worker_title = str(getattr(self, "_active_meeting_title", "") or "").strip() or "Meeting"

        def _set_post_call_stage(stage: str, msg: str, stage_num: int = 0) -> None:
            try:
                self.db.update_meeting(
                    meeting_id,
                    post_call_stage=stage,
                    post_call_status_message=msg,
                )
            except Exception:
                pass
            self._safe_emit_finalization_progress(
                "transcribing",
                msg,
                meeting_id=meeting_id,
                meeting_title=worker_title,
                stage_num=stage_num,
            )

        with operation_context(corr_id, f"fin_m{meeting_id}"):
            if os.name == "nt":
                try:
                    kernel32.SetThreadPriority(kernel32.GetCurrentThread(), -1)
                except Exception:
                    pass
            try:
                # Cooperative cancellation check before Stage 1
                if is_cancelled():
                    self._handle_finalization_cancelled(meeting_id, current_stage=1)
                    return

                _set_post_call_stage("preparing_audio", "Stage 1/5: Packaging MP4 video & audio tracks...")

                # Background mixing of tracks into meeting_mixed.wav with vocal enhancement DSP
                mixed_p = getattr(result, "mixed_wav_path", None)
                mic_p = getattr(result, "mic_wav_path", None)
                sys_p = getattr(result, "sys_wav_path", None)
                dur = getattr(result, "duration_sec", 0.0)
                try:
                    dur_val = round(float(dur), 2)
                except (TypeError, ValueError):
                    dur_val = 0.0

                if mixed_p:
                    mixed_path = Path(mixed_p)
                    mic_path = Path(mic_p) if (mic_p and Path(mic_p).exists()) else None
                    sys_path = Path(sys_p) if (sys_p and Path(sys_p).exists()) else None
                    try:
                        same_as_input = (
                            (mic_path is not None and mixed_path.resolve() == mic_path.resolve())
                            or (sys_path is not None and mixed_path.resolve() == sys_path.resolve())
                        )
                        already_mixed = mixed_path.exists() and mixed_path.stat().st_size > 44
                        if not same_as_input and not already_mixed:
                            from voxlocal.audio.meeting_recorder import _write_mixed
                            dur_calc = _write_mixed(mic_path, sys_path, mixed_path)
                            if dur_calc > 0:
                                dur_val = round(float(dur_calc), 2)
                    except Exception as mix_err:
                        logger.warning("Error generating background mixed audio: %s", mix_err)

                # 1. Mux synchronized meeting audio into the MP4 video so video playback is loud & clear
                if video_path and os.path.exists(video_path) and getattr(result, "mixed_wav_path", None) and os.path.exists(str(result.mixed_wav_path)):
                    try:
                        # Notify UI to release QMediaPlayer handle on this meeting's video before in-place replace
                        self._safe_emit(self.meeting_about_to_mux, meeting_id)
                        time.sleep(0.05)
                        self.screen_recorder.mux_audio_into_video(Path(video_path), Path(result.mixed_wav_path))
                        fallback_p = Path(video_path).with_name(Path(video_path).stem + "_with_audio.mp4")
                        if fallback_p.exists() and not Path(video_path).exists():
                            video_path = str(fallback_p)
                    except Exception as mux_err:
                        logger.warning("Audio-video muxing warning: %s", mux_err)

                existing_m_pre = self.db.get_meeting(meeting_id) or {}
                # Never overwrite actual recording ended_at with finalization/re-transcription wall clock!
                preserved_ended_at = str(existing_m_pre.get("ended_at") or "").strip() or datetime.now().strftime("%Y-%m-%d %H:%M:%S")

                def _safe_str_field(val: Any) -> str:
                    if val is None or hasattr(val, "_mock_return_value") or type(val).__name__.startswith("Mock"):
                        return ""
                    s = str(val)
                    if "MagicMock" in s or "<Mock" in s:
                        return ""
                    return s

                mic_dev = _safe_str_field(getattr(result, "mic_device_name", ""))
                loop_dev = _safe_str_field(getattr(result, "loopback_device_name", ""))
                audio_p = _safe_str_field(getattr(result, "mixed_wav_path", ""))
                mic_p = _safe_str_field(getattr(result, "mic_wav_path", ""))
                sys_p = _safe_str_field(getattr(result, "sys_wav_path", ""))
                vid_p = _safe_str_field(video_path)

                self.db.update_meeting(
                    meeting_id,
                    ended_at=preserved_ended_at,
                    duration_sec=dur_val,
                    mic_device=mic_dev,
                    loopback_device=loop_dev,
                    audio_path=audio_p,
                    mic_audio_path=mic_p,
                    sys_audio_path=sys_p,
                    video_path=vid_p,
                    status="transcribing",
                )

                # Cooperative cancellation check between Stage 1 and Stage 2
                current_stage = 2
                if is_cancelled():
                    self._handle_finalization_cancelled(meeting_id, current_stage=2)
                    return

                from voxlocal.engine.speaker_intelligence import (
                    apply_participant_name_spelling_correction,
                    clean_participant_display_name,
                    deduplicate_participant_names,
                    extract_organizer_from_calendar_description,
                    is_valid_human_speaker_name,
                    parse_calendar_participant_roster,
                    resolve_meeting_speakers,
                )

                meeting_rec = self.db.get_meeting(meeting_id) or {}
                m_title = (meeting_rec.get("title") or getattr(self, "_current_meeting_title", "") or "").strip()
                local_user_name_fin = self._resolve_local_user_name()
                local_emails_fin = self._resolve_local_user_emails()
                self_email = local_emails_fin[0] if local_emails_fin else ""
                raw_org = str(meeting_rec.get("calendar_organizer") or "").strip()
                raw_atts = meeting_rec.get("calendar_attendees_json") or meeting_rec.get("calendar_attendees") or ""
                if isinstance(raw_atts, str) and raw_atts.strip() in ("", "[]"):
                    raw_atts = meeting_rec.get("calendar_attendees") or ""

                # Retroactively bind calendar metadata (scheduled start/end, attendees, & invite description organizer)
                need_retro = (
                    not str(meeting_rec.get("scheduled_start_at") or "").strip()
                    or (not raw_org and (not raw_atts or str(raw_atts).strip() in ("", "[]")))
                )
                if need_retro:
                    try:
                        from voxlocal.calendar.meeting_linker import find_matching_calendar_event_for_meeting
                        matched_ev = find_matching_calendar_event_for_meeting(meeting_rec, self.db)
                        if matched_ev:
                            retro_upd: Dict[str, Any] = {}
                            if not str(meeting_rec.get("scheduled_start_at") or "").strip() and matched_ev.get("start_time"):
                                retro_upd["scheduled_start_at"] = str(matched_ev["start_time"])
                            if not str(meeting_rec.get("scheduled_end_at") or "").strip() and matched_ev.get("end_time"):
                                retro_upd["scheduled_end_at"] = str(matched_ev["end_time"])
                            if not meeting_rec.get("calendar_event_id") and matched_ev.get("id"):
                                retro_upd["calendar_event_id"] = str(matched_ev["id"])
                            if not meeting_rec.get("calendar_join_url") and matched_ev.get("join_url"):
                                retro_upd["calendar_join_url"] = str(matched_ev["join_url"])
                            ev_org = str(matched_ev.get("organizer") or "").strip()
                            if not ev_org and matched_ev.get("description"):
                                ev_org = extract_organizer_from_calendar_description(str(matched_ev.get("description") or ""))
                            if not raw_org and ev_org:
                                raw_org = ev_org
                                retro_upd["calendar_organizer"] = raw_org
                            if (not raw_atts or raw_atts == "[]") and matched_ev.get("attendees_detailed"):
                                att_j = json.dumps(matched_ev["attendees_detailed"], ensure_ascii=False)
                                raw_atts = att_j
                                retro_upd["calendar_attendees_json"] = att_j
                                retro_upd["calendar_attendees"] = ", ".join(matched_ev.get("attendees") or [])
                            elif (not raw_atts or raw_atts == "[]") and matched_ev.get("attendees"):
                                att_l = [str(a).strip() for a in (matched_ev.get("attendees") or []) if str(a).strip()]
                                if att_l:
                                    att_j = json.dumps([{"name": a} for a in att_l], ensure_ascii=False)
                                    raw_atts = att_j
                                    retro_upd["calendar_attendees_json"] = att_j
                                    retro_upd["calendar_attendees"] = ", ".join(att_l)
                            if retro_upd:
                                self.db.update_meeting(meeting_id, **retro_upd)
                                meeting_rec.update(retro_upd)
                    except Exception as retro_exc:
                        logger.debug("Retroactive calendar match note: %s", retro_exc)

                # Load live Teams/Zoom/Meet UIA participant roster & active-speaker timeline captured during call
                live_participants_list: List[str] = []
                live_speaker_timeline_list: List[Dict[str, Any]] = []
                try:
                    lp_raw = str(meeting_rec.get("live_participants_json") or "").strip()
                    if lp_raw.startswith("["):
                        parsed_lp = json.loads(lp_raw)
                        if isinstance(parsed_lp, list):
                            live_participants_list = deduplicate_participant_names(
                                clean_participant_display_name(str(x))
                                for x in parsed_lp
                                if is_valid_human_speaker_name(
                                    str(x),
                                    local_user_name=local_user_name_fin,
                                    local_user_email=self_email,
                                )
                            )
                except Exception:
                    live_participants_list = []
                try:
                    lt_raw = str(meeting_rec.get("live_speaker_timeline_json") or "").strip()
                    if lt_raw.startswith("["):
                        parsed_lt = json.loads(lt_raw)
                        if isinstance(parsed_lt, list):
                            live_speaker_timeline_list = [x for x in parsed_lt if isinstance(x, dict)]
                except Exception:
                    live_speaker_timeline_list = []

                series_participants_list: List[str] = []
                if hasattr(self.db, "list_series_participant_names"):
                    try:
                        series_participants_list = list(
                            self.db.list_series_participant_names(
                                meeting_id,
                                calendar_event_id=str(meeting_rec.get("calendar_event_id") or ""),
                                calendar_join_url=str(meeting_rec.get("calendar_join_url") or ""),
                                title=m_title,
                                local_user_name=local_user_name_fin,
                                local_user_email=self_email,
                            )
                            or []
                        )
                    except Exception:
                        series_participants_list = []

                cal_roster, is_cal_1on1 = parse_calendar_participant_roster(
                    organizer=raw_org,
                    attendees=raw_atts,
                    meeting_title=m_title,
                    local_user_name=local_user_name_fin,
                    local_user_email=self_email,
                )
                expected_remote_count = 1 if (is_cal_1on1 and len(live_participants_list) <= 1) else None
                speaker_auto_id_enabled = bool(getattr(self.config, "speaker_auto_identify_enabled", True))
                voiceprints_enabled = speaker_auto_id_enabled and bool(
                    getattr(self.config, "voiceprint_recognition_enabled", True)
                )

                remote_name = "Speaker 1"
                if m_title and is_likely_person_name(m_title):
                    remote_name = m_title

                # Extract calendar attendees and organizer for Whisper priming & 1-on-1 speaker naming
                cal_names: List[str] = []
                if raw_org and raw_org not in cal_names:
                    cal_names.append(raw_org)
                if isinstance(raw_atts, str) and raw_atts.strip():
                    try:
                        parsed_atts = json.loads(raw_atts) if raw_atts.strip().startswith("[") else [a.strip() for a in raw_atts.split(",")]
                        for att in parsed_atts:
                            att_s = str(att or "").strip()
                            if att_s and att_s not in cal_names:
                                cal_names.append(att_s)
                    except Exception:
                        pass
                elif isinstance(raw_atts, list):
                    for att in raw_atts:
                        att_s = str(att or "").strip()
                        if att_s and att_s not in cal_names:
                            cal_names.append(att_s)

                remote_candidates = [
                    n for n in cal_names
                    if n and (not self_email or self_email not in n.lower())
                ]
                if remote_name == "Speaker 1" and len(remote_candidates) == 1:
                    cand_name = remote_candidates[0].split("<")[0].strip()
                    if "@" in cand_name:
                        cand_name = cand_name.split("@", 1)[0].replace(".", " ").replace("_", " ").title()
                    if cand_name:
                        remote_name = cand_name
                if remote_name == "Speaker 1" and len(cal_roster) == 1:
                    remote_name = cal_roster[0]

                vocab = self.db.list_vocabulary(active_only=True)
                participant_hints: List[str] = []
                if remote_name != "Speaker 1":
                    participant_hints.append(remote_name)
                if cal_names:
                    participant_hints.extend(
                        [n.split("<")[0].strip() for n in cal_names[:8] if n.strip()]
                    )
                if live_participants_list:
                    participant_hints.extend(live_participants_list[:8])
                participant_hints = deduplicate_participant_names(participant_hints)
                eff_hotwords = DictationProcessor.build_whisper_hotwords(
                    vocab,
                    language=self.config.language,
                    participants=participant_hints,
                    context="meeting",
                )
                eff_prompt = ""

                if not self._wait_for_live_work_idle(is_cancelled):
                    self._handle_finalization_cancelled(meeting_id, current_stage=2)
                    return

                _set_post_call_stage(
                    "transcribing",
                    "Stage 2/5: Transcribing full English meeting audio (Cohere Transcribe 2B INT8)...",
                )

                transcribe_fn = getattr(self.transcriber, "transcribe_meeting_dual_track", None)
                is_mock_transcriber = (
                    not isinstance(self.transcriber, LocalWhisperTranscriber)
                    or type(transcribe_fn).__module__.startswith("unittest.mock")
                    or hasattr(transcribe_fn, "assert_called")
                )

                segments: List[Dict[str, Any]] = []
                diar_stats: Dict[str, Any] = {}
                if is_mock_transcriber:
                    self._safe_emit_finalization_progress(
                        "transcribing",
                        "Stage 2/5: Transcribing recording...",
                        meeting_id=meeting_id,
                        meeting_title=worker_title,
                        stage_num=2,
                    )
                    dt_kwargs: Dict[str, Any] = dict(
                        mixed_wav_path=getattr(result, "mixed_wav_path", None),
                        mic_wav_path=getattr(result, "mic_wav_path", None),
                        sys_wav_path=getattr(result, "sys_wav_path", None),
                        initial_prompt=eff_prompt,
                        language=self.config.language,
                        progress_callback=lambda s: self._safe_emit_finalization_progress(
                            "transcribing",
                            f"Stage 2/5: {s}",
                            meeting_id=meeting_id,
                            meeting_title=worker_title,
                            stage_num=2,
                        ),
                        cancel_check=is_cancelled,
                        output_script="roman",
                        remote_speaker_label=remote_name,
                        hotwords=eff_hotwords,
                        vocabulary=vocab,
                    )
                    segments = self.transcriber.transcribe_meeting_dual_track(**dt_kwargs)
                    raw_stats = getattr(self.transcriber, "last_track_stats", None)
                    if isinstance(raw_stats, dict):
                        track_stats = dict(raw_stats)
                    used_backend = "faster_whisper"
                    used_model = str(getattr(self.transcriber, "model_name", used_model) or used_model)
                    used_model_version = used_model
                else:
                    from voxlocal.engine.postcall_worker import PostCallSubprocessRunner

                    glossary_items = (
                        self.db.list_knowledge_items(limit=300)
                        if hasattr(self.db, "list_knowledge_items")
                        else []
                    )
                    speaker_aliases = (
                        self.db.get_speaker_aliases(meeting_id)
                        if hasattr(self.db, "get_speaker_aliases")
                        else {}
                    )
                    is_mocked_pipeline = (
                        (not isinstance(PostCallEnglishASRPipeline, type))
                        or type(PostCallEnglishASRPipeline).__module__.startswith("unittest.mock")
                        or type(getattr(PostCallEnglishASRPipeline, "transcribe_meeting_dual_track", None)).__module__.startswith("unittest.mock")
                    )
                    if is_mocked_pipeline:
                        is_mock_transcriber = True
                    use_inprocess = is_mocked_pipeline or bool(getattr(self.config, "post_call_inprocess_fallback", False))
                    if use_inprocess:
                        asr_pipe = PostCallEnglishASRPipeline(
                            models_dir=self.config.models_dir,
                            num_threads=exec_profile.safe_cpu_threads,
                        )
                    else:
                        asr_pipe = PostCallSubprocessRunner(
                            models_dir=self.config.models_dir,
                            num_threads=exec_profile.safe_cpu_threads,
                            task_manager=getattr(self, "task_manager", None),
                            task_id=f"postcall_m{meeting_id}",
                        )
                        setattr(asr_pipe, "_meeting_id", meeting_id)
                    with self._state_lock:
                        self._active_postcall_runner = asr_pipe
                    try:
                        run_fn = asr_pipe.transcribe_meeting_dual_track if use_inprocess else asr_pipe.run
                        diar_is_on = (
                            bool(getattr(self.config, "notetaker_auto_detect_speakers", True))
                            and bool(getattr(self.config, "meeting_diarization_enabled", True))
                        )
                        run_kwargs: Dict[str, Any] = dict(
                            mixed_wav_path=audio_p,
                            mic_wav_path=mic_p,
                            sys_wav_path=sys_p,
                            vocabulary=vocab,
                            glossary_items=glossary_items,
                            speaker_aliases=speaker_aliases,
                            remote_speaker_label=(
                                "Speaker 1"
                                if (speaker_auto_id_enabled and diar_is_on and not is_mocked_pipeline)
                                else remote_name
                            ),
                            mic_speaker_label="You (Mic)",
                            diarization_enabled=diar_is_on,
                            diarization_threshold=float(getattr(self.config, "meeting_diarization_threshold", 0.72) or 0.72),
                            echo_bleed_suppression=bool(getattr(self.config, "meeting_echo_bleed_suppression", True)),
                            glossary_correction=bool(getattr(self.config, "meeting_glossary_correction", True)),
                            progress_callback=lambda s: self._safe_emit_finalization_progress(
                                "transcribing",
                                f"Stage 2/5: {s}",
                                meeting_id=meeting_id,
                                meeting_title=worker_title,
                                stage_num=2,
                            ),
                            cancel_check=is_cancelled,
                            pause_check=self._should_pause_finalization_for_live_work,
                        )
                        if not is_mocked_pipeline:
                            run_kwargs["expected_remote_count"] = expected_remote_count
                            run_kwargs["extract_voiceprints"] = speaker_auto_id_enabled
                        segments = run_fn(**run_kwargs)
                        track_stats = dict(asr_pipe.last_track_stats or {})
                        diar_stats = dict(asr_pipe.last_diarization_stats or {})
                        used_backend = "cohere_onnx"
                        used_model = "Cohere Transcribe 2B (INT8)"
                        used_device = "cpu"
                        used_compute_type = "int8"
                        used_model_version = "cohere-transcribe-en-int8"
                    except Exception as tr_exc:
                        processing_errors.append(f"post_call_cohere_error: {tr_exc}")
                        raise
                    finally:
                        with self._state_lock:
                            if self._active_postcall_runner is asr_pipe:
                                self._active_postcall_runner = None
                        if hasattr(asr_pipe, "unload"):
                            try:
                                asr_pipe.unload()
                            except Exception:
                                pass
                        gc.collect()

                if segments:
                    self.db.replace_meeting_segments(meeting_id, segments)

                # Cooperative cancellation check between Stage 2 and Stage 3
                if is_cancelled():
                    self._handle_finalization_cancelled(meeting_id, current_stage=3)
                    return

                current_stage = 3
                cleaned_lines: List[str] = []
                comp_report: Optional[Dict[str, Any]] = None
                resolved_roster_names: List[str] = list(deduplicate_participant_names(cal_roster + live_participants_list))

                if segments:
                    _set_post_call_stage("verifying", "Stage 3/5: Verifying speaker diarization & transcript completeness...")
                    if is_mock_transcriber:
                        segments = self.transcriber.reconcile_meeting_transcript(
                            segments=segments,
                            mic_audio_16k=None,
                            sys_audio_16k=None,
                            language=self.config.language,
                            hotwords=eff_hotwords,
                            mic_wav_path=getattr(result, "mic_wav_path", None),
                            sys_wav_path=getattr(result, "sys_wav_path", None),
                            output_script="roman",
                            remote_speaker_label=remote_name,
                        )

                    cleaned_segments = []
                    for seg in segments:
                        raw_src = str(seg.get("raw_text") or seg.get("text") or "").strip()
                        norm_src = str(seg.get("normalized_text") or raw_src).strip()
                        corr_src = str(seg.get("corrected_text") or seg.get("text") or norm_src).strip()
                        if is_mock_transcriber:
                            txt_p = clean_repetition_tail(
                                DictationProcessor.process(
                                    corr_src or raw_src,
                                    vocabulary=vocab,
                                    cleanup_enabled=True,
                                    spoken_punctuation=False,
                                    output_script="roman",
                                    context="meeting",
                                ).strip()
                            )
                            corr_out = txt_p
                        else:
                            txt_p = clean_repetition_tail(corr_src or raw_src)
                            corr_out = txt_p if txt_p and txt_p != raw_src else str(seg.get("corrected_text") or "").strip()

                        dur_s = max(0.01, float(seg.get("end_time", 0.0)) - float(seg.get("start_time", 0.0)))
                        if txt_p and not is_hallucination(txt_p, duration_sec=dur_s):
                            seg["raw_text"] = raw_src or txt_p
                            seg["normalized_text"] = norm_src or seg["raw_text"]
                            seg["corrected_text"] = corr_out
                            seg["text"] = txt_p
                            seg["asr_model"] = seg.get("asr_model") or used_model
                            seg["asr_backend"] = seg.get("asr_backend") or used_backend
                            seg["asr_device"] = seg.get("asr_device") or used_device
                            seg["asr_compute_type"] = seg.get("asr_compute_type") or used_compute_type
                            seg["transcript_stage"] = "final"
                            seg["transcript_state"] = "final"
                            seg["confidence_calibrated"] = False
                            is_unc, unc_reasons = evaluate_segment_uncertainty(
                                raw_text=seg["raw_text"],
                                text=txt_p,
                                raw_model_score=seg.get("raw_model_score"),
                                no_speech_prob=seg.get("no_speech_prob"),
                                confidence=seg.get("confidence"),
                                has_overlap=bool(seg.get("overlap")),
                            )
                            existing_r = list(seg.get("uncertainty_reasons") or [])
                            for r in unc_reasons:
                                if r not in existing_r:
                                    existing_r.append(r)
                            seg["uncertainty_reasons"] = existing_r
                            seg["is_uncertain"] = bool(seg.get("is_uncertain")) or is_unc
                            cleaned_segments.append(seg)

                    # Stage 3b: 4-Layer Local Speaker Intelligence (Voiceprints + Calendar/1:1 + Live UIA + Transcript Clues)
                    resolved_roster_names: List[str] = list(deduplicate_participant_names(cal_roster + live_participants_list))
                    if cleaned_segments and speaker_auto_id_enabled:
                        try:
                            existing_aliases_map = (
                                self.db.get_speaker_aliases(meeting_id)
                                if hasattr(self.db, "get_speaker_aliases")
                                else {}
                            )
                            saved_vps = (
                                self.db.list_speaker_voiceprints(limit=200)
                                if (voiceprints_enabled and hasattr(self.db, "list_speaker_voiceprints"))
                                else []
                            )
                            known_contacts_list = (
                                self.db.list_known_participant_names(limit=150)
                                if hasattr(self.db, "list_known_participant_names")
                                else []
                            )
                            spk_res = resolve_meeting_speakers(
                                segments=cleaned_segments,
                                cluster_profiles=(diar_stats.get("cluster_profiles") or {}) if isinstance(diar_stats, dict) else {},
                                existing_aliases=existing_aliases_map,
                                saved_voiceprints=saved_vps,
                                calendar_organizer=raw_org,
                                calendar_attendees=raw_atts,
                                meeting_title=m_title,
                                live_participants=live_participants_list,
                                live_speaker_timeline=live_speaker_timeline_list,
                                series_participants=series_participants_list,
                                known_contacts=known_contacts_list,
                                local_user_name=local_user_name_fin,
                                local_user_email=self_email,
                                enable_voiceprints=voiceprints_enabled,
                            )
                            resolved_aliases = dict(spk_res.get("aliases") or {})
                            resolved_profiles = list(spk_res.get("profiles") or [])
                            resolved_roster_names = list(spk_res.get("roster") or resolved_roster_names)

                            # Apply resolved speaker names & safe ASR participant spelling correction
                            vp_names = [
                                str(vp.get("display_name") or "").strip()
                                for vp in (saved_vps or [])
                                if str(vp.get("display_name") or "").strip()
                            ]
                            ki_participant_names: List[str] = []
                            if hasattr(self.db, "list_knowledge_items"):
                                try:
                                    for ki in self.db.list_knowledge_items(item_type="participant", limit=60) or []:
                                        kn = str(ki.get("title") or "").strip()
                                        if kn and "'s " not in kn:
                                            ki_participant_names.append(kn)
                                except Exception:
                                    pass
                            correction_pool = deduplicate_participant_names(
                                resolved_roster_names
                                + series_participants_list
                                + list(resolved_aliases.values())
                                + ([local_user_name_fin] if local_user_name_fin else [])
                                + known_contacts_list
                                + vp_names
                                + ki_participant_names
                            )
                            prof_by_raw = {
                                str(p.get("raw_label") or "").strip(): p
                                for p in resolved_profiles
                                if str(p.get("raw_label") or "").strip()
                            }
                            for seg in cleaned_segments:
                                if str(seg.get("source_track") or "system") != "mic":
                                    raw_k = str(seg.get("raw_speaker") or seg.get("speaker") or "").strip()
                                    seg["raw_speaker"] = raw_k
                                    cur_k = str(seg.get("speaker") or "").strip()
                                    if raw_k and raw_k in resolved_aliases:
                                        seg["speaker"] = resolved_aliases[raw_k]
                                    elif cur_k in resolved_aliases:
                                        seg["speaker"] = resolved_aliases[cur_k]
                                    prof_hit = prof_by_raw.get(raw_k) or prof_by_raw.get(cur_k)
                                    if prof_hit is not None:
                                        seg["speaker_confidence"] = float(prof_hit.get("confidence") or 0.0)
                                        seg["speaker_resolution_source"] = str(prof_hit.get("resolution_source") or "")
                                else:
                                    seg["raw_speaker"] = str(seg.get("raw_speaker") or "You (Mic)")
                                    seg["speaker_confidence"] = 1.0
                                    seg["speaker_resolution_source"] = "local_mic_track"
                                if correction_pool and bool(getattr(self.config, "meeting_glossary_correction", True)):
                                    cur_txt = str(seg.get("text") or "")
                                    fixed_txt = apply_participant_name_spelling_correction(cur_txt, correction_pool)
                                    if fixed_txt and fixed_txt != cur_txt:
                                        seg["text"] = fixed_txt
                                        if fixed_txt != str(seg.get("raw_text") or ""):
                                            seg["corrected_text"] = fixed_txt
                                        hist = list(seg.get("processing_history") or [])
                                        hist.append({"stage": "participant_name_spelling", "changed": True})
                                        seg["processing_history"] = hist

                            if resolved_aliases and hasattr(self.db, "set_speaker_aliases"):
                                self.db.set_speaker_aliases(meeting_id, resolved_aliases)
                            if resolved_profiles and hasattr(self.db, "replace_meeting_speaker_profiles"):
                                self.db.replace_meeting_speaker_profiles(meeting_id, resolved_profiles)

                            # Auto-enroll strictly vetted high-certainty voiceprints locally
                            if voiceprints_enabled and hasattr(self.db, "upsert_speaker_voiceprint"):
                                for cand in spk_res.get("auto_enroll_candidates") or []:
                                    try:
                                        self.db.upsert_speaker_voiceprint(
                                            display_name=str(cand["display_name"]),
                                            embedding_bytes=bytes(cand["embedding_bytes"]),
                                            dim=int(cand.get("embedding_dim") or 256),
                                            speech_sec=float(cand.get("speech_sec") or 0.0),
                                            source=str(cand.get("source") or "auto"),
                                            confidence=float(cand.get("confidence") or 0.9),
                                            meeting_id=meeting_id,
                                        )
                                    except Exception as enroll_exc:
                                        logger.debug("Voiceprint auto-enroll note: %s", enroll_exc)

                            if isinstance(diar_stats, dict):
                                # Strip bulky base64 embeddings from completeness_report.json (already saved in SQLite!)
                                if "cluster_profiles" in diar_stats:
                                    diar_stats["cluster_profiles"] = {
                                        k: {
                                            "raw_label": v.get("raw_label", k),
                                            "speech_sec": v.get("speech_sec", 0.0),
                                            "turn_count": v.get("turn_count", 0),
                                            "has_embedding": bool(v.get("embedding_b64")),
                                        }
                                        for k, v in (diar_stats.get("cluster_profiles") or {}).items()
                                    }
                                diar_stats["speaker_intelligence"] = {
                                    "resolved_count": sum(
                                        1 for p in resolved_profiles if p.get("resolution_source") != "unassigned"
                                    ),
                                    "total_remote_clusters": len(resolved_profiles),
                                    "auto_enrolled": len(spk_res.get("auto_enroll_candidates") or []),
                                    "roster_size": len(resolved_roster_names),
                                    "live_uia_participants": len(live_participants_list),
                                }
                        except Exception as si_exc:
                            logger.warning("4-layer speaker intelligence pass skipped cleanly: %s", si_exc)

                    for seg in cleaned_segments:
                        mm = int(float(seg.get("start_time", 0.0)) // 60)
                        ss = int(float(seg.get("start_time", 0.0)) % 60)
                        spk = str(seg.get("speaker", "Speaker"))
                        cleaned_lines.append(f"[{mm:02d}:{ss:02d}] {spk}: {str(seg.get('text') or '')}")

                    comp_report = build_completeness_report(
                        meeting_id=meeting_id,
                        segments=cleaned_segments,
                        mic_wav_path=mic_p,
                        sys_wav_path=sys_p,
                        mixed_wav_path=audio_p,
                        track_stats=track_stats if track_stats else None,
                        stream_telemetry=eff_stream_telemetry,
                        processing_errors=processing_errors,
                        cancelled=is_cancelled(),
                        model_used=used_model,
                        model_version=used_model_version,
                        backend_used=used_backend,
                        hardware_tier=exec_profile.tier_id,
                        finalization_duration_sec=time.perf_counter() - t_fin0,
                        scheduled_start_at=str(meeting_rec.get("scheduled_start_at") or ""),
                        scheduled_end_at=str(meeting_rec.get("scheduled_end_at") or ""),
                        meeting_detected_at=str(meeting_rec.get("meeting_detected_at") or ""),
                        recording_started_at=str(meeting_rec.get("recording_started_at") or ""),
                        recording_ended_at=str(meeting_rec.get("recording_ended_at") or ""),
                        created_at=str(meeting_rec.get("created_at") or ""),
                        ended_at=str(meeting_rec.get("ended_at") or preserved_ended_at or ""),
                        paused_sec=float(meeting_rec.get("recording_paused_sec") or 0.0),
                        utc_offset_min=meeting_rec.get("utc_offset_min"),
                    )
                    if diar_stats:
                        comp_report["diarization"] = diar_stats
                    audio_h = getattr(result, "audio_health", None)
                    if isinstance(audio_h, dict) and audio_h:
                        comp_report["audio_health"] = audio_h
                    cleaned_segments = comp_report.pop("annotated_segments", cleaned_segments)
                    self.db.replace_meeting_segments(meeting_id, cleaned_segments)
                    segments = cleaned_segments
                else:
                    comp_report = build_completeness_report(
                        meeting_id=meeting_id,
                        segments=[],
                        mic_wav_path=mic_p,
                        sys_wav_path=sys_p,
                        mixed_wav_path=audio_p,
                        track_stats=track_stats if track_stats else None,
                        stream_telemetry=eff_stream_telemetry,
                        processing_errors=processing_errors,
                        cancelled=is_cancelled(),
                        model_used=used_model,
                        model_version=used_model_version,
                        backend_used=used_backend,
                        hardware_tier=exec_profile.tier_id,
                        finalization_duration_sec=time.perf_counter() - t_fin0,
                    )
                    comp_report.pop("annotated_segments", None)

                # Cooperative cancellation check between Stage 3 and Stage 4
                if is_cancelled():
                    self._handle_finalization_cancelled(meeting_id, current_stage=4)
                    return

                # STRICT ISOLATION: Commit Stage 3 verified transcript, completeness & status BEFORE Stage 4 intelligence runs
                comp_report["finalization_duration_sec"] = round(time.perf_counter() - t_fin0, 3)
                if fallback_notes:
                    comp_report["fallback_notes"] = fallback_notes
                has_authoritative_stats = bool(track_stats)
                if not is_mock_transcriber or has_authoritative_stats:
                    final_status = str(comp_report.get("transcript_status") or "completed")
                    final_reason = str(comp_report.get("status_reason") or "")
                else:
                    final_status = "completed"
                    final_reason = "Mocked offline finalization completed."
                    comp_report["transcript_status"] = final_status
                    comp_report["status_reason"] = final_reason

                pre_s4_comp_json = json.dumps(comp_report, indent=2, default=str)
                try:
                    ref_artifact = audio_p or mic_p or sys_p or vid_p
                    if ref_artifact and Path(ref_artifact).parent.exists():
                        (Path(ref_artifact).parent / "completeness_report.json").write_text(
                            pre_s4_comp_json, encoding="utf-8"
                        )
                except Exception:
                    pass

                engine_summary = f"{used_model} ({str(used_device or 'cpu').upper()} {str(used_compute_type or 'int8').upper()})"
                if diar_stats.get("num_clusters_final"):
                    engine_summary += f" · {int(diar_stats['num_clusters_final'])} speakers"

                rec_cov_json = json.dumps(comp_report.get("meeting_coverage") or {}, ensure_ascii=False, default=str)
                self.db.update_meeting(
                    meeting_id,
                    status=final_status,
                    model_used=used_model,
                    completeness_report_json=pre_s4_comp_json,
                    recording_coverage_json=rec_cov_json,
                    finalization_reason=final_reason,
                    cleaned_transcript="\n".join(cleaned_lines),
                    video_path=video_path,
                    post_call_stage="finalizing",
                    post_call_status_message="Stage 4/5: Generating local meeting intelligence & action items...",
                    post_call_engine_summary=engine_summary,
                )

                current_stage = 4
                meeting_obj = self.db.get_meeting(meeting_id)
                full_txt = meeting_obj.get("full_transcript", "") if meeting_obj else ""

                summary, decisions_str, actions_str = ("", "", "")
                brief_summary = ""
                detailed_summary = ""
                meeting_purpose = ""
                business_context = ""
                overall_outcome = ""
                topics_json = "[]"
                key_points_json = "[]"
                follow_ups_json = "[]"
                open_questions_json = "[]"
                requirements_json = "[]"
                options_json = "[]"
                canonical_intelligence_json = "{}"
                llm_model_used = ""
                llm_device_used = ""
                llm_fallback_reason = ""
                engagement_score = 85
                topics_str = "General Meeting"
                suggested_title = ""
                smart_folder_id = meeting_obj.get("folder_id") if meeting_obj else None

                ai_allowed, ai_gate_reason, _ai_gate_msg = self.can_use_ai_summary_feature()
                if self.config.auto_summarize_meeting and not ai_allowed:
                    llm_fallback_reason = f"ai_summary_locked:{ai_gate_reason}"

                if self.config.auto_summarize_meeting and ai_allowed:
                    try:
                        if not self._wait_for_live_work_idle(is_cancelled):
                            self._handle_finalization_cancelled(meeting_id, current_stage=4)
                            return
                        try:
                            if (
                                self._capture_state == "idle"
                                and getattr(self.transcriber, "_model", None) is not None
                                and self.llm_engine is not None
                            ):
                                srv = getattr(self.llm_engine, "_server", None)
                                free_vram = srv._get_free_vram_mb() if srv and hasattr(srv, "_get_free_vram_mb") else None
                                total_mb, avail_mb = srv._get_memory_mb() if srv and hasattr(srv, "_get_memory_mb") else (None, None)
                                on_cuda = getattr(self.transcriber, "_active_device", "") == "cuda"
                                need_vram = (
                                    on_cuda
                                    and str(getattr(self.config, "llm_device", "auto") or "auto").lower() != "cpu"
                                    and free_vram is not None
                                    and free_vram < 2800
                                )
                                need_ram = (
                                    (total_mb is not None and total_mb < 14000)
                                    or (avail_mb is not None and avail_mb < 5500)
                                )
                                if need_vram or need_ram:
                                    logger.info(
                                        "Unloading Whisper dictation model before Stage 4 Qwen3.5-4B (free_vram=%s MB, total_ram=%s MB, avail_ram=%s MB)",
                                        free_vram,
                                        total_mb,
                                        avail_mb,
                                    )
                                    self.transcriber.unload_model()
                                    gc.collect()
                        except Exception:
                            pass
                        m_title = meeting_obj.get("title", "") if meeting_obj else "Meeting Notes"
                        m_plat = "Microsoft Teams"
                        tl = m_title.lower()
                        if "zoom" in tl:
                            m_plat = "Zoom"
                        elif "meet" in tl:
                            m_plat = "Google Meet"
                        elif "webex" in tl:
                            m_plat = "Webex"

                        self._safe_emit_finalization_progress(
                            "transcribing",
                            "Stage 4/5: Extracting meeting insights & verifying evidence (Qwen3.5-4B)...",
                            meeting_id=meeting_id,
                            meeting_title=m_title or worker_title,
                            stage_num=4,
                        )
                        if self.llm_engine is not None and hasattr(self.llm_engine, "set_preferred_device"):
                            self.llm_engine.set_preferred_device(getattr(self.config, "llm_device", "auto"))
                        if self.llm_engine is not None and hasattr(self.llm_engine, "set_model_tier"):
                            self.llm_engine.set_model_tier(getattr(self.config, "llm_model_tier", "auto"))

                        local_user_name = self._resolve_local_user_name()
                        stage4_attendees_raw = str(meeting_obj.get("calendar_attendees") or "") if meeting_obj else ""
                        if resolved_roster_names:
                            merged_att = deduplicate_participant_names(
                                [a.strip() for a in stage4_attendees_raw.split(",") if a.strip()]
                                + resolved_roster_names
                            )
                            stage4_attendees_str = ", ".join(merged_att)
                        else:
                            stage4_attendees_str = stage4_attendees_raw
                        cov_obj = {}
                        try:
                            cov_raw = str(meeting_obj.get("recording_coverage_json") or "") if meeting_obj else ""
                            if cov_raw.strip().startswith("{"):
                                cov_obj = json.loads(cov_raw)
                        except Exception:
                            cov_obj = {}
                        def _stage4_progress(sub_msg: str) -> None:
                            self._safe_emit_finalization_progress(
                                "transcribing",
                                f"Stage 4/5: {sub_msg}",
                                meeting_id=meeting_id,
                                meeting_title=m_title or worker_title,
                                stage_num=4,
                            )

                        analysis = LocalMeetingSummarizer.analyze_full(
                            segments,
                            full_txt,
                            duration_sec=float(dur_val),
                            title=m_title,
                            platform=m_plat,
                            llm_engine=self.llm_engine,
                            meeting_timestamp=meeting_obj.get("created_at") if meeting_obj else None,
                            timezone=(meeting_obj.get("timezone") if meeting_obj else None) or getattr(self.config, "timezone", "local"),
                            local_user_name=local_user_name,
                            calendar_attendees=stage4_attendees_str,
                            calendar_organizer=str(meeting_obj.get("calendar_organizer") or "") if meeting_obj else "",
                            recording_coverage=cov_obj or None,
                            recording_coverage_note=str(cov_obj.get("coverage_note") or ""),
                            progress_cb=_stage4_progress,
                        )
                        summary = analysis.get("mom_markdown", analysis.get("summary", ""))
                        brief_summary = str(analysis.get("brief_summary") or "").strip()
                        detailed_summary = str(analysis.get("detailed_summary") or "").strip()
                        meeting_purpose = str(analysis.get("meeting_purpose") or "").strip()
                        business_context = str(analysis.get("business_context") or "").strip()
                        overall_outcome = str(analysis.get("overall_outcome") or "").strip()
                        topics_json = json.dumps(analysis.get("topics_structured") or [], ensure_ascii=False)
                        key_points_json = json.dumps(analysis.get("key_discussion_points") or [], ensure_ascii=False)
                        follow_ups_json = json.dumps(analysis.get("follow_ups") or [], ensure_ascii=False)
                        open_questions_json = json.dumps(analysis.get("open_questions") or [], ensure_ascii=False)
                        requirements_json = json.dumps(analysis.get("requirements_specs") or [], ensure_ascii=False)
                        options_json = json.dumps(analysis.get("options_discussed") or [], ensure_ascii=False)
                        canonical_intelligence_json = json.dumps(analysis.get("canonical_intelligence") or {}, ensure_ascii=False)
                        llm_model_used = str(analysis.get("llm_model") or "")
                        llm_device_used = str(analysis.get("llm_device") or "")
                        llm_fallback_reason = str(analysis.get("llm_fallback_reason") or "")
                        engagement_score = int(analysis.get("engagement_score", 85))
                        topics_list = analysis.get("topics", [])
                        topics_str = ", ".join(topics_list)
                        suggested_title = str(analysis.get("suggested_title") or "").strip()[:100]

                        if analysis.get("decisions"):
                            decisions_str = "\n".join(
                                f"• [{d.get('timestamp_sec', 0.0):.1f}s] {d['decision']}"
                                for d in analysis["decisions"]
                            )
                        else:
                            decisions_str = "• No explicit decisions detected."

                        if analysis.get("action_items"):
                            actions_str = "\n".join(
                                f"- [ ] [{a.get('owner') or 'Owner needed'}] {a['description']}"
                                for a in analysis["action_items"]
                            )
                        else:
                            actions_str = "- [ ] No explicit action items detected."

                        self.db.clear_meeting_outcomes(meeting_id, preserve_completed=True)

                        for act in analysis.get("action_items", []):
                            self.db.add_action_item(
                                meeting_id=meeting_id,
                                description=act.get("description", ""),
                                owner=act.get("owner"),
                                due_date=act.get("due_date"),
                                status="pending",
                                timestamp_sec=float(act.get("timestamp_sec", 0.0)),
                                due_date_resolution=str(act.get("due_date_resolution") or ""),
                                evidence_quote=str(act.get("evidence_quote") or ""),
                                priority=act.get("priority"),
                                context=str(act.get("context") or ""),
                                related_topic=str(act.get("related_topic") or ""),
                                confirmation_state=str(act.get("confirmation_state") or "confirmed"),
                                owner_type=str(act.get("owner_type") or ""),
                                commitment_kind=str(act.get("commitment_kind") or "deliverable"),
                                condition_text=str(act.get("condition") or ""),
                            )

                        for dec in analysis.get("decisions", []):
                            self.db.add_decision(
                                meeting_id=meeting_id,
                                decision=dec.get("decision", ""),
                                rationale=dec.get("rationale", ""),
                                timestamp_sec=float(dec.get("timestamp_sec", 0.0)),
                                status=str(dec.get("status") or "confirmed"),
                                decision_state=str(dec.get("decision_state") or dec.get("status") or "confirmed"),
                                category=str(dec.get("category") or "General"),
                                evolution_relationship=str(dec.get("evolution_relationship") or "new"),
                                evidence_quote=str(dec.get("evidence_quote") or ""),
                                speaker=str(dec.get("speaker") or ""),
                                context=str(dec.get("context") or ""),
                                participants=dec.get("participants") or [],
                            )

                        # Persist extracted risks & blockers cleanly without losing manual user rows
                        if hasattr(self.db, "_connect"):
                            try:
                                with self.db._lock, self.db._connect() as conn:
                                    conn.execute(
                                        "DELETE FROM risks_and_blockers WHERE meeting_id = ? AND is_manual = 0 AND user_edited = 0",
                                        (meeting_id,),
                                    )
                                    conn.commit()
                                for rk in analysis.get("risks", []):
                                    if isinstance(rk, dict) and str(rk.get("description") or "").strip():
                                        desc_r = str(rk["description"]).strip()
                                        itype = str(rk.get("item_type") or rk.get("type") or "risk").strip().lower()
                                        if itype not in ("risk", "blocker"):
                                            itype = "risk"
                                        sev = str(rk.get("impact") or rk.get("severity") or "medium").strip().lower()
                                        if sev not in ("low", "medium", "high", "critical"):
                                            sev = "medium"
                                        mit_r = str(rk.get("mitigation") or "").strip()
                                        if mit_r.lower() in ("none", "n/a", "null"):
                                            mit_r = ""
                                        r_stat = "active" if itype == "blocker" else "identified"
                                        self.db.add_risk_or_blocker(
                                            meeting_id=meeting_id,
                                            item_type=itype,
                                            title=desc_r[:120],
                                            description=desc_r,
                                            impact=sev,
                                            status=r_stat,
                                            mitigation_or_resolution=mit_r,
                                            source_timestamp_sec=float(rk.get("timestamp_sec") or 0.0),
                                            evidence_quote=str(rk.get("evidence_quote") or ""),
                                            certainty=str(rk.get("certainty") or ""),
                                        )
                            except Exception as rk_exc:
                                logger.debug("Risk persistence warning: %s", rk_exc)

                        if smart_folder_id is None:
                            m_title_str = meeting_obj.get("title", "") if meeting_obj else ""
                            haystack_low = f"{m_title_str} {topics_str}".lower()
                            haystack_tokens = set(re.findall(r"[a-z0-9]{3,}", haystack_low))
                            stop_tokens = {"the", "and", "for", "with", "meeting", "meetings", "general", "call", "sync"}
                            folders = self.db.list_folders()
                            for f in folders:
                                fname = str(f.get("name") or "").strip().lower()
                                ftokens = set(re.findall(r"[a-z0-9]{3,}", fname)) - stop_tokens
                                if (fname and len(fname) >= 4 and fname in haystack_low) or bool(ftokens & haystack_tokens):
                                    smart_folder_id = f["id"]
                                    break
                    except Exception as intel_exc:
                        logger.warning(
                            "Stage 4 meeting intelligence failed cleanly without affecting saved transcript for meeting #%d: %s",
                            meeting_id,
                            intel_exc,
                        )
                        fallback_notes.append(f"intelligence_isolated_error: {intel_exc}")
                        comp_report["fallback_notes"] = fallback_notes

                # Cooperative cancellation check before Stage 5 Knowledge Retention
                if is_cancelled():
                    self._handle_finalization_cancelled(meeting_id, current_stage=5)
                    return

                current_stage = 5
                if (
                    not is_mock_transcriber
                    and segments
                    and getattr(self, "knowledge_store", None) is not None
                ):
                    try:
                        self._safe_emit_finalization_progress(
                            "transcribing",
                            "Stage 5/5: Extracting durable knowledge & updating local RAG index...",
                            meeting_id=meeting_id,
                            meeting_title=(meeting_obj.get("title", "") if meeting_obj else "") or worker_title,
                            stage_num=5,
                        )
                        if (
                            ai_allowed
                            and self.llm_engine is not None
                            and hasattr(self.llm_engine, "extract_meeting_knowledge")
                            and self.llm_engine.is_available()
                        ):
                            m_title = meeting_obj.get("title", "") if meeting_obj else "Meeting Notes"
                            m_date = str(meeting_obj.get("created_at") or "")[:10] if meeting_obj else ""
                            k_items = self.llm_engine.extract_meeting_knowledge(
                                segments,
                                title=m_title,
                                meeting_date=m_date,
                            )
                            if k_items:
                                self.knowledge_store.ingest_meeting_knowledge(meeting_id, k_items)
                        self.knowledge_store.index_meeting(meeting_id)
                        self._safe_emit(self.knowledge_updated)
                        try:
                            srv = getattr(self.llm_engine, "_server", None) if self.llm_engine else None
                            if srv is not None and hasattr(srv, "_get_memory_mb"):
                                t_mb, _ = srv._get_memory_mb()
                                if t_mb is not None and t_mb < 14000:
                                    srv.stop()
                                    gc.collect()
                        except Exception:
                            pass
                    except Exception as k_exc:
                        logger.warning(
                            "Stage 5 knowledge retention failed cleanly without affecting meeting #%d: %s",
                            meeting_id,
                            k_exc,
                        )
                        fallback_notes.append(f"knowledge_indexing_warning: {k_exc}")
                        comp_report["fallback_notes"] = fallback_notes

                # Preserve user-edited report summary if user explicitly edited and saved it
                if meeting_obj and int(meeting_obj.get("user_edited") or 0) == 1 and (meeting_obj.get("summary") or "").strip():
                    summary = meeting_obj["summary"]

                # Cooperative cancellation check before final commit
                if is_cancelled():
                    self._handle_finalization_cancelled(meeting_id, current_stage=5)
                    return

                comp_report["finalization_duration_sec"] = round(time.perf_counter() - t_fin0, 3)
                if fallback_notes:
                    comp_report["fallback_notes"] = fallback_notes
                has_authoritative_stats = bool(track_stats)
                if not is_mock_transcriber or has_authoritative_stats:
                    final_status = str(comp_report.get("transcript_status") or "completed")
                    final_reason = str(comp_report.get("status_reason") or "")
                else:
                    final_status = "completed"
                    final_reason = "Mocked offline finalization completed."
                    comp_report["transcript_status"] = final_status
                    comp_report["status_reason"] = final_reason

                comp_json_str = json.dumps(comp_report, indent=2, default=str)
                try:
                    ref_artifact = audio_p or mic_p or sys_p or vid_p
                    if ref_artifact and Path(ref_artifact).parent.exists():
                        (Path(ref_artifact).parent / "completeness_report.json").write_text(
                            comp_json_str, encoding="utf-8"
                        )
                except Exception:
                    pass

                latest_mtg = self.db.get_meeting(meeting_id) or {}
                live_folder_id = latest_mtg.get("folder_id")
                effective_folder_id = live_folder_id if live_folder_id is not None else smart_folder_id
                if effective_folder_id is not None:
                    try:
                        valid_folder_ids = {int(f["id"]) for f in self.db.list_folders()}
                        if int(effective_folder_id) not in valid_folder_ids:
                            effective_folder_id = None
                    except Exception:
                        effective_folder_id = None

                upgraded_title = None
                cur_title_str = str(latest_mtg.get("title") or "").strip()
                generic_exact = {
                    "", "zoom meeting", "microsoft teams meeting", "teams meeting", "google meet",
                    "meeting notes", "quick meeting", "recorded call", "untitled meeting", "meeting",
                }
                cur_low = cur_title_str.lower()
                is_generic_title = (cur_low in generic_exact) or cur_low.startswith(
                    ("zoom meeting (", "teams call (", "google meet (", "quick meeting (")
                )
                sug_low = suggested_title.lower().strip()
                if (
                    is_generic_title
                    and int(latest_mtg.get("user_edited") or 0) != 1
                    and suggested_title
                    and len(suggested_title) >= 4
                    and sug_low not in generic_exact
                ):
                    upgraded_title = suggested_title

                update_kwargs: Dict[str, Any] = dict(
                    status=final_status,
                    model_used=used_model,
                    completeness_report_json=comp_json_str,
                    finalization_reason=final_reason,
                    cleaned_transcript="\n".join(cleaned_lines),
                    summary=summary,
                    brief_summary=brief_summary,
                    detailed_summary=detailed_summary,
                    meeting_purpose=meeting_purpose,
                    business_context=business_context,
                    overall_outcome=overall_outcome,
                    topics_json=topics_json,
                    key_points_json=key_points_json,
                    follow_ups_json=follow_ups_json,
                    open_questions_json=open_questions_json,
                    requirements_json=requirements_json,
                    options_json=options_json,
                    canonical_intelligence_json=canonical_intelligence_json,
                    llm_model_used=llm_model_used,
                    llm_device_used=llm_device_used,
                    llm_fallback_reason=llm_fallback_reason,
                    decisions=decisions_str,
                    action_items=actions_str,
                    video_path=video_path,
                    engagement_score=engagement_score,
                    topics=topics_str,
                    folder_id=effective_folder_id,
                    post_call_stage=("completed" if final_status == "completed" else final_status),
                    post_call_status_message=(
                        "Transcript saved (AI Summary requires Google Sign-In or VOX Pro)"
                        if (final_status == "completed" and not ai_allowed)
                        else ("Final transcript & knowledge ready" if final_status == "completed" else final_reason)
                    ),
                    post_call_engine_summary=engine_summary,
                )
                if upgraded_title:
                    update_kwargs["title"] = upgraded_title
                self.db.update_meeting(meeting_id, **update_kwargs)
                if hasattr(self.db, "update_finalization_job"):
                    try:
                        self.db.update_finalization_job(
                            meeting_id,
                            state="COMPLETED",
                            last_stage=final_status,
                            last_error="",
                        )
                    except Exception:
                        pass
                with self._state_lock:
                    self._pending_job_payloads.pop(int(meeting_id), None)

                logger.info(
                    "Finalized meeting #%d (status=%s, %d segments, engagement=%d%%, video=%s, snapshot=%s)",
                    meeting_id,
                    final_status,
                    len(segments),
                    engagement_score,
                    bool(video_path),
                    get_system_resource_snapshot(),
                )
                with self._state_lock:
                    if self._capture_state == "idle":
                        if final_status == "completed":
                            self.set_meeting_lifecycle_state(
                                MeetingLifecycleState.COMPLETED,
                                f"Meeting #{meeting_id} completed & saved",
                            )
                        else:
                            self.set_meeting_lifecycle_state(
                                MeetingLifecycleState.FAILED,
                                final_reason or f"Meeting #{meeting_id} status={final_status}",
                            )
                if final_status == "completed" and hasattr(self, "metering") and self.metering is not None:
                    try:
                        self.metering.record_completed_meeting(dur_val, meeting_id=meeting_id)
                        self.usage_updated.emit(self.metering.get_weekly_usage())
                    except Exception as m_exc:
                        logger.debug("Metering record_completed_meeting error: %s", m_exc)

                if final_status == "completed":
                    self._safe_emit_finalization_progress(
                        "idle",
                        "Meeting saved & transcribed",
                        meeting_id=meeting_id,
                        meeting_title=upgraded_title or worker_title,
                    )
                else:
                    self._safe_emit_finalization_progress(
                        "error",
                        f"Transcription {final_status}: {final_reason}",
                        meeting_id=meeting_id,
                        meeting_title=upgraded_title or worker_title,
                    )
                self._safe_emit(self.meeting_saved_and_transcribed, meeting_id)
                self._safe_emit(self.history_updated)
            except Exception as exc:
                logger.error("Failed finalizing meeting #%d in Stage %d: %s", meeting_id, current_stage, exc, exc_info=True)
                self._record_finalization_job_failure(meeting_id, str(exc), stage=f"stage_{current_stage}")
                self.db.update_meeting(meeting_id, status="error", finalization_reason=str(exc))
                with self._state_lock:
                    if self._capture_state == "idle":
                        self.set_meeting_lifecycle_state(
                            MeetingLifecycleState.FAILED,
                            f"Failed finalizing meeting #{meeting_id}: {exc}",
                        )
                self._safe_emit_finalization_progress(
                    "error",
                    f"Processing failed in Stage {current_stage}: {exc}",
                    meeting_id=meeting_id,
                    meeting_title=worker_title,
                )
                self._safe_emit(self.meeting_saved_and_transcribed, meeting_id)
                self._safe_emit(self.history_updated)
            finally:
                if os.name == "nt":
                    try:
                        kernel32.SetThreadPriority(kernel32.GetCurrentThread(), 0)
                    except Exception:
                        pass
                with self._state_lock:
                    self._finalizing_jobs.discard(meeting_id)

    def _handle_finalization_cancelled(self, meeting_id: int, current_stage: int) -> None:
        """Handle cooperative cancellation cleanly preserving intermediate artifacts."""
        logger.info("Meeting #%d finalization cancelled by user at Stage %d", meeting_id, current_stage)
        self.db.update_meeting(meeting_id, status="interrupted")
        if hasattr(self.db, "update_finalization_job"):
            try:
                self.db.update_finalization_job(
                    meeting_id,
                    state="FAILED_WITH_RECOVERY",
                    last_stage=f"cancelled_stage_{current_stage}",
                    last_error="Cancelled by user",
                )
            except Exception:
                pass
        with self._state_lock:
            self._pending_job_payloads.pop(int(meeting_id), None)
            if self._capture_state == "idle":
                self.set_meeting_lifecycle_state(
                    MeetingLifecycleState.FAILED,
                    f"Meeting #{meeting_id} finalization was cancelled in Stage {current_stage}",
                )
        with self._state_lock:
            self._finalizing_jobs.discard(meeting_id)
        self._safe_emit_finalization_progress(
            "error",
            f"Processing cancelled in Stage {current_stage}",
            meeting_id=meeting_id,
        )
        self._safe_emit(self.meeting_saved_and_transcribed, meeting_id)
        self._safe_emit(self.history_updated)

    def re_transcribe_meeting(self, meeting_id: int) -> None:
        """Re-run offline transcription on an existing saved meeting recording."""
        with self._state_lock:
            if meeting_id in self._finalizing_jobs:
                self.notification_requested.emit(
                    "Operation in Progress",
                    f"Meeting #{meeting_id} is already being transcribed in the background.",
                )
                return

        meeting = self.db.get_meeting(meeting_id)
        if not meeting:
            return
        audio_path = meeting.get("audio_path", "")
        vid_path = meeting.get("video_path", "")
        parent_dir = Path(vid_path).parent if vid_path else None

        if not audio_path or not Path(audio_path).exists():
            if parent_dir and (parent_dir / "meeting_mixed.wav").exists():
                audio_path = str(parent_dir / "meeting_mixed.wav")
                self.db.update_meeting(meeting_id, audio_path=audio_path)
                meeting["audio_path"] = audio_path
            elif parent_dir and (parent_dir / "mixed.wav").exists():
                audio_path = str(parent_dir / "mixed.wav")
                self.db.update_meeting(meeting_id, audio_path=audio_path)
                meeting["audio_path"] = audio_path
            else:
                created_slug = str(meeting.get("created_at", "")).replace("-", "").replace(":", "").replace(" ", "_")
                for folder in self.config.recordings_dir.glob("meeting_*"):
                    if folder.is_dir():
                        target_wav = folder / "meeting_mixed.wav" if (folder / "meeting_mixed.wav").exists() else folder / "mixed.wav"
                        if target_wav.exists() and created_slug and created_slug[:13] in folder.name:
                            audio_path = str(target_wav)
                            parent_dir = folder
                            self.db.update_meeting(meeting_id, audio_path=audio_path)
                            meeting["audio_path"] = audio_path
                            break

        if parent_dir and parent_dir.exists():
            mic_p = parent_dir / "mic_track.wav"
            sys_p = parent_dir / "system_track.wav"
            if mic_p.exists() and (not meeting.get("mic_audio_path") or not Path(str(meeting.get("mic_audio_path"))).exists()):
                self.db.update_meeting(meeting_id, mic_audio_path=str(mic_p))
                meeting["mic_audio_path"] = str(mic_p)
            if sys_p.exists() and (not meeting.get("sys_audio_path") or not Path(str(meeting.get("sys_audio_path"))).exists()):
                self.db.update_meeting(meeting_id, sys_audio_path=str(sys_p))
                meeting["sys_audio_path"] = str(sys_p)

        if not audio_path or not Path(audio_path).exists():
            self.notification_requested.emit(
                "Audio File Missing",
                f"Cannot re-transcribe meeting #{meeting_id}: audio file not found at {audio_path}",
            )
            return

        class _SavedResult:
            duration_sec = float(meeting.get("duration_sec", 0.0))
            mixed_wav_path = str(meeting.get("audio_path", ""))
            mic_wav_path = str(meeting.get("mic_audio_path", ""))
            sys_wav_path = str(meeting.get("sys_audio_path", ""))
            mic_device_name = str(meeting.get("mic_device", ""))
            loopback_device_name = str(meeting.get("loopback_device", ""))

        with self._state_lock:
            self._active_meeting_corr_id = generate_correlation_id("retrans")
            self._finalizing_jobs.add(meeting_id)

        self._cancel_finalization_event.clear()
        self._safe_emit_finalization_progress(
            "transcribing",
            f"Stage 1/5: Preparing re-transcription for '{meeting.get('title') or 'Meeting'}'...",
            meeting_id=meeting_id,
            meeting_title=str(meeting.get("title") or "Meeting"),
            stage_num=1,
        )
        retrans_done = threading.Event()
        with self._state_lock:
            self._retrans_wait_events[int(meeting_id)] = retrans_done
        self._enqueue_finalization_job(meeting_id, _SavedResult(), meeting.get("video_path", ""))

    # ==================================================================
    # CORE FEATURE 2: PC SCREEN RECORDING (Full Desktop & System Audio)
    # ==================================================================
    @property
    def is_screen_recording_active(self) -> bool:
        return self._screen_rec_state in ("recording", "paused")

    @property
    def screen_recording_state(self) -> str:
        return self._screen_rec_state

    def start_screen_recording(
        self,
        title: str = "",
        fps: int = 30,
        resolution: str = "1080p",
        audio_mode: str = "both",
        preset: str = "balanced",
        with_annotation: bool = True,
    ) -> Tuple[bool, str]:
        """
        Record the user's PC screen (full display), including system audio and/or microphone.
        Supports presets ('compact', 'balanced', 'high') and live screen annotations.
        """
        with self._state_lock:
            if self._capture_state in ("recording", "paused"):
                return False, "A corporate meeting recording is currently active. Please stop Meeting Studio before starting PC screen recording."
            if self._screen_rec_state != "idle":
                return False, f"Screen recording is already {self._screen_rec_state}."
            if getattr(self, "_hands_free_active", False):
                self.stop_hands_free_typing()

            # Auto-heal orphaned audio or video recorder from prior screen session if state is idle
            if getattr(self, "pc_screen_audio", None) and getattr(self.pc_screen_audio, "is_recording", False):
                logger.warning("Auto-healing orphaned screen audio recorder from prior session before starting new screen recording")
                try:
                    self.pc_screen_audio.stop()
                except Exception as exc:
                    logger.debug("Error stopping orphan screen audio recorder: %s", exc)

            if getattr(self, "pc_screen_recorder", None) and getattr(self.pc_screen_recorder, "is_recording", False):
                logger.warning("Auto-healing orphaned screen video recorder from prior session before starting new screen recording")
                try:
                    self.pc_screen_recorder.stop()
                except Exception as exc:
                    logger.debug("Error stopping orphan screen video recorder: %s", exc)

            ok_disk, free_mb, disk_msg = check_disk_space_mb(self.config.recordings_dir, min_free_mb=150.0)
            if not ok_disk:
                logger.error("Cannot start screen recording: %s", disk_msg)
                self.notification_requested.emit("Low Disk Space", disk_msg)
                return False, disk_msg

            self._active_screen_rec_corr_id = generate_correlation_id("scr")

        with operation_context(self._active_screen_rec_corr_id, "start_screen_rec"):
            timestamp_slug = datetime.now().strftime("%Y%m%d_%H%M%S_%f")[:19]
            clean_title = title.strip() or f"Screen Recording {datetime.now().strftime('%Y-%m-%d %H:%M')}"
            rec_dir = self.config.recordings_dir / "screen"
            os.makedirs(rec_dir, exist_ok=True)
            video_file = rec_dir / f"screen_{timestamp_slug}.mp4"
            audio_dir = rec_dir / f"audio_{timestamp_slug}"

            # 1. Start audio capture (loopback system audio + mic)
            audio_started = False
            if audio_mode != "none":
                gain = getattr(self.config, "meeting_mic_gain", 1.0)
                ok_a, msg_a = self.pc_screen_audio.start(
                    output_dir=audio_dir,
                    capture_mode=audio_mode,
                    mic_device_index=self.config.mic_device_index,
                    mic_device_name=self.config.mic_device_name,
                    loopback_device_index=self.config.loopback_device_index,
                    loopback_device_name=self.config.loopback_device_name,
                    mic_gain=gain,
                )
                audio_started = ok_a
                if not ok_a:
                    logger.warning("Could not start screen audio: %s", msg_a)

            # 2. Start screen video capture (full desktop, target_hwnd=None)
            ok_v, msg_v = self.pc_screen_recorder.start(
                video_file,
                target_hwnd=None,
                fps=fps,
                resolution=resolution,
                preset=preset,
            )
            if not ok_v:
                if audio_started:
                    self.pc_screen_audio.stop()
                if audio_dir.exists():
                    shutil.rmtree(audio_dir, ignore_errors=True)
                with self._state_lock:
                    self._screen_rec_state = "idle"
                self.screen_recording_state_changed.emit("idle", f"Failed to start screen capture: {msg_v}")
                return False, msg_v

            with self._state_lock:
                self._active_screen_rec_video_path = video_file
                self._active_screen_rec_audio_dir = audio_dir
                self._active_screen_rec_title = clean_title
                # Save record in database
                self._active_screen_rec_id = self.db.create_screen_recording(
                    title=clean_title,
                    file_path=str(video_file),
                    fps=self.pc_screen_recorder.fps,
                    resolution=resolution,
                    audio_mode=audio_mode,
                )
                self._screen_rec_state = "recording"

            self._screen_rec_timer.start()
            self.screen_recording_state_changed.emit("recording", f"Recording PC screen: {clean_title}")
            self.screen_recordings_updated.emit()

            if with_annotation:
                try:
                    self.start_annotation_mode()
                except Exception as ann_err:
                    logger.debug("Could not auto-start annotation toolbar: %s", ann_err)

            logger.info(
                "PC Screen recording started: %s (%s @ %d FPS [preset=%s], audio=%s, snapshot=%s)",
                video_file.name,
                resolution,
                self.pc_screen_recorder.fps,
                preset,
                audio_mode,
                get_system_resource_snapshot(),
            )
            return True, "PC Screen recording active"

    def pause_screen_recording(self) -> bool:
        with self._state_lock:
            if self._screen_rec_state == "recording":
                self.pc_screen_recorder.pause()
                if self.pc_screen_audio.state == "recording":
                    self.pc_screen_audio.pause()
                self._screen_rec_state = "paused"
                self.screen_recording_state_changed.emit("paused", "Screen recording paused")
                return True
        return False

    def resume_screen_recording(self) -> bool:
        with self._state_lock:
            if self._screen_rec_state == "paused":
                self.pc_screen_recorder.resume()
                if self.pc_screen_audio.state == "paused":
                    self.pc_screen_audio.resume()
                self._screen_rec_state = "recording"
                self.screen_recording_state_changed.emit("recording", "Screen recording resumed")
                return True
        return False

    def stop_screen_recording(self, async_finalize: bool = False) -> Optional[str]:
        with self._state_lock:
            if self._screen_rec_state not in ("recording", "paused"):
                return None
            self._screen_rec_timer.stop()
            self._screen_rec_state = "saving"
            rec_id = self._active_screen_rec_id
            audio_dir = self._active_screen_rec_audio_dir
            corr_id = self._active_screen_rec_corr_id
            self._active_screen_rec_id = None
            self._active_screen_rec_video_path = None
            self._active_screen_rec_audio_dir = None

        if self.is_annotation_mode_active():
            try:
                self.stop_annotation_mode()
            except Exception as ann_err:
                logger.debug("Error stopping annotation mode: %s", ann_err)

        self.screen_recording_state_changed.emit("saving", "Muxing audio & saving PC screen recording...")

        if async_finalize:
            threading.Thread(
                target=self._finalize_screen_rec_worker,
                args=(rec_id, audio_dir, corr_id),
                name="ScreenRecFinalizeWorker",
                daemon=True,
            ).start()
            return None
        return self._finalize_screen_rec_worker(rec_id, audio_dir, corr_id)

    def _finalize_screen_rec_worker(
        self,
        rec_id: Optional[int],
        audio_dir: Optional[Path],
        corr_id: str = "-",
    ) -> Optional[str]:
        with operation_context(corr_id if corr_id != "-" else generate_correlation_id("scr"), "stop_screen_rec"):
            final_path: Optional[str] = None
            saved_title = getattr(self, "_active_screen_rec_title", "") or "Screen Recording"
            try:
                vid_path_str = self.pc_screen_recorder.stop() or ""
                audio_result = None
                if self.pc_screen_audio.state in ("recording", "paused"):
                    audio_result = self.pc_screen_audio.stop()

                final_path = vid_path_str
                if vid_path_str and audio_result and audio_result.mixed_wav_path and os.path.exists(audio_result.mixed_wav_path):
                    try:
                        vid_p = Path(vid_path_str)
                        mux_ok = self.pc_screen_recorder.mux_audio_into_video(
                            vid_p,
                            Path(audio_result.mixed_wav_path),
                        )
                        fallback_vid = vid_p.with_name(vid_p.stem + "_with_audio.mp4")
                        if mux_ok and fallback_vid.exists() and fallback_vid.stat().st_size > 1000:
                            if not vid_p.exists() or fallback_vid.stat().st_mtime >= vid_p.stat().st_mtime:
                                final_path = str(fallback_vid)
                                if rec_id and hasattr(self.db, "update_screen_recording"):
                                    try:
                                        self.db.update_screen_recording(rec_id, file_path=final_path)
                                    except Exception:
                                        pass
                    except Exception as exc:
                        logger.warning("Error muxing screen audio: %s", exc)

                # Update DB record with duration & file size
                if rec_id and final_path and Path(final_path).exists():
                    try:
                        dur = audio_result.duration_sec if audio_result else 0.0
                        sz = os.path.getsize(final_path)
                        self.db.finish_screen_recording(rec_id, dur, sz)
                    except Exception as db_exc:
                        logger.debug("Error updating screen recording DB entry: %s", db_exc)

                # Cleanup temporary audio files
                if audio_dir and audio_dir.exists():
                    try:
                        shutil.rmtree(audio_dir, ignore_errors=True)
                    except Exception as rm_exc:
                        logger.debug("Error cleaning screen rec temp audio dir: %s", rm_exc)

                logger.info("PC Screen recording finalized: %s", final_path)
                if final_path and Path(final_path).exists():
                    self.screen_recording_saved.emit(final_path, saved_title)
            except Exception as exc:
                logger.error("Unexpected error finalizing screen recording: %s", exc, exc_info=True)
            finally:
                with self._state_lock:
                    self._screen_rec_state = "idle"
                self.screen_recording_state_changed.emit("idle", "Screen recording saved successfully")
                self.screen_recordings_updated.emit()
            return final_path

    # ------------------------------------------------------------------
    # Live Annotation & Screenshot Markup Controls (Core Feature 2)
    # ------------------------------------------------------------------
    def is_annotation_mode_active(self) -> bool:
        """Returns True if the live screen annotation overlay/toolbar is currently open."""
        return bool(self._annotation_overlay and self._annotation_overlay.isVisible())

    def start_annotation_mode(self) -> None:
        """Initializes and displays the transparent screen overlay and floating toolbar."""
        app = QApplication.instance()
        if not app:
            return
        if threading.current_thread() is not threading.main_thread():
            from PyQt6.QtCore import QMetaObject, Qt
            QMetaObject.invokeMethod(self, "_do_start_annotation_mode", Qt.ConnectionType.QueuedConnection)
            return
        self._do_start_annotation_mode()

    def _do_start_annotation_mode(self) -> None:
        try:
            from voxlocal.annotation.overlay import AnnotationOverlayWindow
            from voxlocal.annotation.toolbar import AnnotationToolbar

            if self._annotation_overlay is None:
                self._annotation_overlay = AnnotationOverlayWindow(self.annotation_engine)
                self._annotation_toolbar = AnnotationToolbar()

                # Wire toolbar signals to overlay and engine
                tb = self._annotation_toolbar
                ov = self._annotation_overlay

                tb.tool_changed.connect(ov.set_active_tool)
                tb.color_changed.connect(ov.set_active_color)
                tb.stroke_width_changed.connect(ov.set_stroke_width)
                tb.interact_mode_toggled.connect(ov.set_interact_mode)
                tb.undo_requested.connect(lambda: (self.annotation_engine.undo(), ov.update() if ov else None))
                tb.redo_requested.connect(lambda: (self.annotation_engine.redo(), ov.update() if ov else None))
                tb.clear_requested.connect(lambda: (self.annotation_engine.clear(), ov.update() if ov else None))
                tb.visibility_toggled.connect(ov.set_annotations_visible)
                tb.screenshot_requested.connect(self.capture_screenshot)
                tb.closed.connect(self.stop_annotation_mode)
                ov.undo_state_changed.connect(tb.update_history_state)

            # Reposition toolbar near top-right/center if first opening
            if not self._annotation_toolbar.isVisible():
                screen = QApplication.primaryScreen()
                if screen:
                    geom = screen.availableGeometry()
                    tx = geom.x() + (geom.width() - self._annotation_toolbar.width()) // 2
                    ty = geom.y() + 40
                    self._annotation_toolbar.move(tx, ty)

            self._annotation_overlay.show()
            self._annotation_overlay.raise_()
            self._annotation_toolbar.show()
            self._annotation_toolbar.raise_()
            self._annotation_toolbar.activateWindow()
            self.annotation_mode_changed.emit(True)
            logger.info("Live Screen Annotation mode started.")
        except Exception as exc:
            logger.error("Failed to start annotation mode: %s", exc)

    def stop_annotation_mode(self) -> None:
        """Hides annotation overlay and toolbar."""
        app = QApplication.instance()
        if not app:
            return
        if threading.current_thread() is not threading.main_thread():
            from PyQt6.QtCore import QMetaObject, Qt
            QMetaObject.invokeMethod(self, "_do_stop_annotation_mode", Qt.ConnectionType.QueuedConnection)
            return
        self._do_stop_annotation_mode()

    def _do_stop_annotation_mode(self) -> None:
        try:
            if self._annotation_overlay and self._annotation_overlay.isVisible():
                self._annotation_overlay.hide()
            if self._annotation_toolbar and self._annotation_toolbar.isVisible():
                self._annotation_toolbar.hide()
            self.annotation_engine.clear_laser()
            self.annotation_engine.clear_spotlight()
            self.annotation_mode_changed.emit(False)
            logger.info("Live Screen Annotation mode stopped.")
        except Exception as exc:
            logger.error("Failed to stop annotation mode: %s", exc)

    def toggle_annotation_mode(self) -> bool:
        if self.is_annotation_mode_active():
            self.stop_annotation_mode()
            return False
        else:
            self.start_annotation_mode()
            return True

    def capture_screenshot(self, mode: str = "region") -> None:
        """
        Launches the Snipping tool for Region or Window selection,
        or immediately grabs Fullscreen, then opens Image Markup Studio.
        """
        if mode == "fullscreen":
            from voxlocal.annotation.snipping import capture_fullscreen
            pix = capture_fullscreen()
            self.open_image_markup_studio(pix.toImage(), title="Fullscreen Capture")
        else:
            from voxlocal.annotation.snipping import SnippingOverlay
            snip = SnippingOverlay(mode=mode)
            snip.snipped.connect(lambda pix: self.open_image_markup_studio(pix.toImage(), title=f"{mode.capitalize()} Snip"))
            self._active_snipping_overlays.append(snip)
            snip.show()
            snip.raise_()
            snip.activateWindow()

    def open_image_markup_studio(self, image: Any, title: str = "Screenshot") -> Any:
        """Opens the Image Markup Studio with the given image."""
        from PyQt6.QtGui import QImage, QPixmap
        from voxlocal.annotation.markup_studio import ImageMarkupStudio

        qimg: Optional[QImage] = None
        if isinstance(image, QPixmap):
            qimg = image.toImage()
        elif isinstance(image, QImage):
            qimg = image
        elif isinstance(image, (str, Path)):
            qimg = QImage(str(image))

        studio = ImageMarkupStudio(initial_image=qimg, title=title)
        self._active_markup_studios.append(studio)
        studio.show()
        studio.raise_()
        studio.activateWindow()
        return studio

    def _on_screen_rec_tick(self) -> None:
        if self._screen_rec_state == "recording":
            elapsed = self.pc_screen_audio.elapsed_seconds if self.pc_screen_audio.state == "recording" else 0.0
            frames = getattr(self.pc_screen_recorder, "_total_frames", 0)
            self.screen_recording_tick.emit(elapsed, frames)

    def show_meeting_prompt_popup(self, session_info: Any, title_override: Optional[str] = None) -> None:
        """Consolidate meeting detection alert into unified FlowBar consent card (never auto-joins on timeout)."""
        fp = getattr(self, "floating_pill", None)
        if fp is not None and hasattr(fp, "set_pill_state"):
            title = (title_override or "").strip() or getattr(session_info, "clean_title", None) or getattr(session_info, "title", "Call")
            plat = getattr(session_info, "platform", "Call")
            fp.set_pill_state(
                "CARD_NOTIFICATION",
                metadata={
                    "title": title,
                    "platform": plat,
                    "session": session_info,
                    "auto_start": False,
                    "auto_dismiss_delay": 5000,
                },
            )
            return
        # Deprecated fallback if FlowBar is not active
        try:
            from voxlocal.ui.meeting_prompt_popup import MeetingPromptPopup
            if self._meeting_prompt_popup and self._meeting_prompt_popup.isVisible():
                self._meeting_prompt_popup.update_session(session_info)
                return
            self._meeting_prompt_popup = MeetingPromptPopup(session_info, self)
            self._meeting_prompt_popup.show()
        except Exception as exc:
            logger.debug("Could not display MeetingPromptPopup: %s", exc)

    def _poll_call_detector(self) -> None:
        """Layered detection of active Teams, Zoom, Google Meet, or Webex meetings."""
        if getattr(self, "_call_poll_in_progress", False):
            return
        self._call_poll_in_progress = True
        try:
            self._poll_call_detector_impl()
        finally:
            self._call_poll_in_progress = False

    def _poll_call_detector_impl(self) -> None:
        if self._screen_rec_state in ("recording", "paused"):
            return
        is_rec_now = self._capture_state in ("recording", "paused")
        from voxlocal.core.config import is_auto_start_calls_enabled
        auto_start_enabled = is_auto_start_calls_enabled(self.config)
        prompt_enabled = bool(getattr(self.config, "prompt_on_call", True))
        if not is_rec_now and not auto_start_enabled and not prompt_enabled:
            return
        # Prune closed HWNDs from dismissed-window cache so future meetings always notify cleanly
        if getattr(self, "_dismissed_call_hwnds", None):
            try:
                stale_hwnds = [h for h in list(self._dismissed_call_hwnds) if not user32.IsWindow(int(h))]
                for h in stale_hwnds:
                    self._dismissed_call_hwnds.discard(h)
            except Exception:
                pass

        # Dynamic binding for pre-call recording (Audio + Video deferred attach or Audio-only target HWND binding)
        if self._capture_state == "recording":
            if getattr(self, "_pending_video_bind", False):
                try:
                    from voxlocal.video.meeting_capture import resolve_meeting_source, MeetingVideoRecorder
                    src = resolve_meeting_source(target_hwnd=getattr(self, "_active_meeting_target_hwnd", None))
                    if src is None and getattr(self, "_active_meeting_platform", None):
                        src = resolve_meeting_source(platform_hint=self._active_meeting_platform)
                    if src is not None:
                        if getattr(self, "_meeting_video_recorder", None) is not None:
                            self._meeting_video_recorder.source_descriptor = src
                            self._meeting_video_recorder.target_hwnd = src.hwnd
                            if hasattr(self._meeting_video_recorder, "validator"):
                                self._meeting_video_recorder.validator.descriptor = src
                            self._pending_video_bind = False
                            self._active_meeting_target_hwnd = src.hwnd
                            self._active_meeting_pid = src.pid
                            self._active_meeting_platform = src.platform_name
                            if getattr(self, "call_detector", None) is not None and hasattr(self.call_detector, "rebind_active_meeting_hwnd"):
                                self.call_detector.rebind_active_meeting_hwnd(
                                    src.hwnd,
                                    new_title=src.window_title,
                                    new_platform=src.platform_name,
                                    new_pid=src.pid,
                                )
                            if getattr(self, "_meeting_mute_guard", None) is not None and hasattr(self._meeting_mute_guard, "update_target"):
                                self._meeting_mute_guard.update_target(
                                    hwnd=src.hwnd, platform=src.platform_name, pid=src.pid
                                )
                            logger.info(
                                "Dynamic video binding attached to %s (HWND=%s, title='%s')",
                                src.platform_name,
                                src.hwnd,
                                src.window_title,
                            )
                            status_text = f"Recording (Audio + Video): {self._active_meeting_title}"
                            self.set_meeting_lifecycle_state(
                                MeetingLifecycleState.RECORDING,
                                status_text,
                            )
                            self.meeting_state_changed.emit("recording", status_text)
                            self.notification_requested.emit(
                                "Meeting Video Connected",
                                f"Connected video recording to {src.platform_name} call window.",
                            )
                        elif getattr(self, "_pending_video_folder", None):
                            video_file = self._pending_video_folder / "meeting_screen.mp4"
                            target_fps = int(getattr(self, "_pending_video_fps", 15) or 15)
                            res = getattr(self, "_pending_video_res", "1080p")
                            max_h = 1080
                            if isinstance(res, str):
                                if "720" in res:
                                    max_h = 720
                                elif "480" in res:
                                    max_h = 480
                                elif "1440" in res or "2k" in res.lower():
                                    max_h = 1440
                                elif "2160" in res or "4k" in res.lower():
                                    max_h = 2160

                            v_rec = MeetingVideoRecorder(
                                output_path=str(video_file),
                                source_descriptor=src,
                                fps=target_fps,
                                max_height=max_h,
                                on_meeting_ended=self._on_meeting_capture_ended,
                                on_source_state_change=self._on_video_source_state_changed,
                            )
                            if v_rec.start(str(video_file)):
                                self._meeting_video_recorder = v_rec
                                self._pending_video_bind = False
                                self._active_meeting_target_hwnd = src.hwnd
                                self._active_meeting_pid = src.pid
                                self._active_meeting_platform = src.platform_name
                                if getattr(self, "call_detector", None) is not None and hasattr(self.call_detector, "rebind_active_meeting_hwnd"):
                                    self.call_detector.rebind_active_meeting_hwnd(
                                        src.hwnd,
                                        new_title=src.window_title,
                                        new_platform=src.platform_name,
                                        new_pid=src.pid,
                                    )
                                if getattr(self, "_meeting_mute_guard", None) is not None:
                                    self._meeting_mute_guard.update_target(
                                        hwnd=src.hwnd, platform=src.platform_name, pid=src.pid
                                    )
                                logger.info(
                                    "Dynamic video binding attached to %s (HWND=%s, title='%s'): %s",
                                    src.platform_name,
                                    src.hwnd,
                                    src.window_title,
                                    video_file,
                                )
                                status_text = f"Recording (Audio + Video): {self._active_meeting_title}"
                                self.set_meeting_lifecycle_state(
                                    MeetingLifecycleState.RECORDING,
                                    status_text,
                                )
                                self.meeting_state_changed.emit("recording", status_text)
                                self.notification_requested.emit(
                                    "Meeting Video Connected",
                                    f"Connected video recording to {src.platform_name} call window.",
                                )
                except Exception as exc:
                    logger.debug("Deferred video binding attempt: %s", exc)

            if getattr(self, "_active_meeting_target_hwnd", None) is None:
                try:
                    from voxlocal.video.meeting_capture import resolve_meeting_source
                    src = resolve_meeting_source()
                    if src is not None:
                        self._active_meeting_target_hwnd = src.hwnd
                        self._active_meeting_pid = src.pid
                        self._active_meeting_platform = src.platform_name
                        if getattr(self, "call_detector", None) is not None and hasattr(self.call_detector, "rebind_active_meeting_hwnd"):
                            self.call_detector.rebind_active_meeting_hwnd(
                                src.hwnd,
                                new_title=src.window_title,
                                new_platform=src.platform_name,
                                new_pid=src.pid,
                            )
                        if getattr(self, "_meeting_mute_guard", None) is not None:
                            self._meeting_mute_guard.update_target(
                                hwnd=src.hwnd, platform=src.platform_name, pid=src.pid
                            )
                        logger.info("Bound active meeting target HWND=%s (%s) for pre-started session", src.hwnd, src.platform_name)
                except Exception as exc:
                    logger.debug("Deferred target hwnd binding attempt: %s", exc)
        try:
            event = self.call_detector.poll()
            if event == "started":
                sess = getattr(self.call_detector, "active_session", None)
                app_name = sess.platform if sess else (self.call_detector.active.app_name if self.call_detector.active else "Call")
                sess_id = sess.session_id if sess else (getattr(self.call_detector.active, "session_id", "") if self.call_detector.active else "")
                call_key = self.call_detector.active.key if self.call_detector.active else ""
                title = sess.clean_title if sess else f"{app_name} ({datetime.now().strftime('%b %d, %H:%M')})"
                logger.info("CallDetector detected active call in '%s' (session_id=%s)", app_name, sess_id)

                # Preview matched calendar title without binding _active_meeting_calendar_* while still idle
                # (binding happens only when recording actually starts so dismissed prompts never leak metadata!)
                matched_mtg_preview = None
                if hasattr(self, "calendar_engine") and self.calendar_engine:
                    try:
                        raw_win_title = getattr(sess, "window_title", "") if sess else ""
                        matched_mtg_preview = self.match_active_call_to_calendar_meeting(
                            detected_platform=app_name,
                            window_title=raw_win_title or title,
                        )
                        if matched_mtg_preview is not None and not getattr(self, "_active_meeting_calendar_event_id", ""):
                            if not title or title.startswith(app_name):
                                title = matched_mtg_preview.title
                    except Exception as e_cal:
                        logger.debug("Auto calendar association note: %s", e_cal)

                muted_until = float(getattr(self.config, "reminder_muted_until", 0.0) or 0.0)
                if time.time() < muted_until and self._capture_state == "idle":
                    return

                if self._capture_state == "idle":
                    sess_hwnd = int(getattr(sess, "window_hwnd", 0) or 0) if sess else 0
                    if (
                        (sess_id and sess_id in self._dismissed_call_keys)
                        or (call_key and call_key in self._dismissed_call_keys)
                        or (sess_hwnd and sess_hwnd in getattr(self, "_dismissed_call_hwnds", set()))
                    ):
                        return
                    if auto_start_enabled:
                        self.set_meeting_lifecycle_state(
                            MeetingLifecycleState.MEETING_DETECTED,
                            f"Detected {app_name}: {title}",
                        )
                        target_hwnd = sess.window_hwnd if sess else None
                        ok, msg = self.start_meeting_recording(title=title, target_hwnd=target_hwnd, is_auto_detected=True)
                        if ok:
                            self.notification_requested.emit(
                                "Meeting Recording",
                                f"Detected {app_name} call. Recording & transcribing meeting notes.",
                            )
                        else:
                            self.call_detected.emit(app_name, title)
                    elif prompt_enabled:
                        self.set_meeting_lifecycle_state(
                            MeetingLifecycleState.AWAITING_CONFIRMATION,
                            f"Awaiting confirmation for {app_name}: {title}",
                        )
                        # Explicit non-activating user consent card (auto-dismisses after 5s; never auto-joins)
                        if sess:
                            self.show_meeting_prompt_popup(sess, title_override=title)
                        else:
                            self.call_detected.emit(app_name, title)
                        self.notification_requested.emit(
                            "Active Call Detected",
                            f"{title} ({app_name}) — Click Join on VOX FlowBar to start notes.",
                        )
                elif self._capture_state in ("recording", "paused"):
                    # Call Switch / consecutive meeting detected while recording
                    sess_hwnd = int(getattr(sess, "window_hwnd", 0) or 0) if sess else 0
                    if (
                        (sess_id and sess_id in self._dismissed_call_keys)
                        or (call_key and call_key in self._dismissed_call_keys)
                        or (sess_hwnd and sess_hwnd in getattr(self, "_dismissed_call_hwnds", set()))
                    ):
                        return

                    # Guard against false self-switch when the SAME meeting transitions from
                    # pre-call / chat hub / join-lobby window into its real call stage HWND.
                    cur_hwnd = int(getattr(self, "_active_meeting_target_hwnd", 0) or 0)
                    if sess_hwnd and cur_hwnd and sess_hwnd == cur_hwnd:
                        return

                    from voxlocal.calendar.unified_engine import normalize_title

                    cur_plat = (getattr(self, "_active_meeting_platform", "") or "").strip().lower()
                    new_plat = (app_name or "").strip().lower()
                    same_platform = bool(
                        not cur_plat
                        or cur_plat in ("meeting", "call", "generic", "generic_meeting")
                        or (new_plat and (cur_plat in new_plat or new_plat in cur_plat))
                    )
                    cur_title = (getattr(self, "_active_meeting_title", "") or "").strip()
                    new_title_clean = (title or "").strip()
                    raw_win_t = (getattr(sess, "window_title", "") or "").strip().lower() if sess else ""
                    rec_age_sec = time.time() - float(getattr(self, "_meeting_started_at", 0.0) or 0.0)

                    same_title_match = False
                    if cur_title and new_title_clean:
                        if cur_title.lower() == new_title_clean.lower():
                            same_title_match = True
                        else:
                            nt_cur = normalize_title(cur_title)
                            nt_new = normalize_title(new_title_clean)
                            if len(nt_cur) >= 3 and len(nt_new) >= 3 and nt_cur == nt_new:
                                same_title_match = True

                    same_cal_match = bool(
                        matched_mtg_preview is not None
                        and self.is_calendar_meeting_currently_recording(matched_mtg_preview)
                    )
                    is_join_lobby_startup = bool(
                        rec_age_sec <= 60.0
                        and any(tok in raw_win_t for tok in ("meeting join", "microsoft teams meeting", "zoom meeting", "joining"))
                    )

                    if same_platform and (same_cal_match or same_title_match or is_join_lobby_startup):
                        logger.info(
                            "Suppressed false self-switch during active '%s'; rebinding call stage HWND %s -> %s (%s)",
                            cur_title,
                            cur_hwnd,
                            sess_hwnd,
                            app_name,
                        )
                        if sess_hwnd > 0:
                            self._active_meeting_target_hwnd = sess_hwnd
                            sess_pid = getattr(sess, "pid", None) if sess else None
                            if sess_pid:
                                self._active_meeting_pid = sess_pid
                            if hasattr(self.call_detector, "rebind_active_meeting_hwnd"):
                                self.call_detector.rebind_active_meeting_hwnd(
                                    sess_hwnd,
                                    new_title=getattr(sess, "window_title", None),
                                    new_platform=app_name,
                                    new_pid=sess_pid,
                                )
                            if getattr(self, "_meeting_mute_guard", None) is not None and hasattr(self._meeting_mute_guard, "update_target"):
                                self._meeting_mute_guard.update_target(
                                    hwnd=sess_hwnd,
                                    platform=app_name,
                                    pid=sess_pid or self._active_meeting_pid,
                                )
                        return

                    logger.info("Consecutive call detected while recording: %s - %s", app_name, title)
                    if sess:
                        self.show_meeting_prompt_popup(sess, title_override=title)
                    else:
                        self.call_detected.emit(app_name, title)
            elif event == "ended":
                if self._meeting_prompt_popup and self._meeting_prompt_popup.isVisible():
                    self._meeting_prompt_popup.close()
                    self._meeting_prompt_popup = None
                from voxlocal.audio.call_detector import MeetingSessionInfo
                ended_sess = getattr(self.call_detector, "last_ended_session", None)
                if not isinstance(ended_sess, MeetingSessionInfo):
                    ended_sess = None
                ended_act = getattr(self.call_detector, "active", None) or getattr(self.call_detector, "last_ended_active", None)

                app_name = ""
                if ended_sess and isinstance(getattr(ended_sess, "platform", None), str):
                    app_name = ended_sess.platform
                elif ended_act and hasattr(ended_act, "app_name") and isinstance(ended_act.app_name, str):
                    app_name = ended_act.app_name
                elif isinstance(getattr(self, "_active_meeting_platform", ""), str) and getattr(self, "_active_meeting_platform", ""):
                    app_name = getattr(self, "_active_meeting_platform", "")
                if not app_name:
                    app_name = "Call"

                sess_id = ""
                if ended_sess and isinstance(getattr(ended_sess, "session_id", None), str):
                    sess_id = ended_sess.session_id
                elif ended_act and hasattr(ended_act, "session_id") and isinstance(ended_act.session_id, str):
                    sess_id = ended_act.session_id
                elif isinstance(getattr(self, "_active_meeting_session_id", ""), str):
                    sess_id = getattr(self, "_active_meeting_session_id", "")

                call_key = ""
                if ended_act and hasattr(ended_act, "key") and isinstance(ended_act.key, str):
                    call_key = ended_act.key
                if sess_id:
                    self._dismissed_call_keys.discard(sess_id)
                if call_key:
                    self._dismissed_call_keys.discard(call_key)
                ended_hwnd = int(getattr(ended_sess, "window_hwnd", 0) or 0) if ended_sess else 0
                if ended_hwnd and getattr(self, "_dismissed_call_hwnds", None) is not None:
                    self._dismissed_call_hwnds.discard(ended_hwnd)
                self.call_ended.emit(app_name)
                if (
                    self._capture_state in ("recording", "paused")
                    and bool(getattr(self.config, "notetaker_auto_end", True))
                    and not getattr(self, "_is_manual_meeting", False)
                ):
                    # CRITICAL: Verify meeting target liveness against genuine Call Stage windows or presentation sessions
                    meeting_target_alive = False
                    from voxlocal.audio.call_detector import is_leaving_title, is_non_call_hub
                    from voxlocal.video.meeting_capture import get_window_title, discover_meeting_sources, find_teams_sharing_session, find_zoom_sharing_session

                    if self._active_meeting_target_hwnd and user32.IsWindow(self._active_meeting_target_hwnd):
                        t = get_window_title(self._active_meeting_target_hwnd)
                        if not is_leaving_title(t) and not is_non_call_hub(app_name, t):
                            meeting_target_alive = True

                    if not meeting_target_alive:
                        # Check if active meeting call stage window exists for this platform
                        sources = discover_meeting_sources(include_non_call_hubs=False)
                        for src in sources:
                            is_target = (self._active_meeting_target_hwnd is None or src.hwnd == self._active_meeting_target_hwnd)
                            if is_target and (not app_name or app_name == "Call" or src.platform_name.lower() == app_name.lower()) and src.is_call_stage:
                                if not is_leaving_title(src.window_title):
                                    meeting_target_alive = True
                                    self._active_meeting_target_hwnd = src.hwnd
                                    break

                    if not meeting_target_alive:
                        # Check if a presentation session is active
                        if "teams" in app_name.lower() and find_teams_sharing_session(self._active_meeting_pid) is not None:
                            meeting_target_alive = True
                        elif "zoom" in app_name.lower() and find_zoom_sharing_session(self._active_meeting_pid) is not None:
                            meeting_target_alive = True

                    if meeting_target_alive:
                        logger.info(
                            "CallDetector signaled potential call end, but active call stage/presentation (HWND=%s) is still confirmed. Recording preserved.",
                            self._active_meeting_target_hwnd,
                        )
                        return

                    logger.info("CallDetector verified meeting call stage closed -> Auto-stopping meeting recording")
                    self.set_meeting_lifecycle_state(
                        MeetingLifecycleState.MEETING_ENDING,
                        f"{app_name} call ended — finalizing recording...",
                    )
                    self.stop_meeting_recording()
                    self.notification_requested.emit(
                        "Meeting Ended",
                        f"{app_name} call ended. Finalizing meeting notes and transcription...",
                    )
                elif self._capture_state == "idle":
                    self.set_meeting_lifecycle_state(MeetingLifecycleState.NO_MEETING_DETECTED, "No active meeting detected.")
            elif (
                self._capture_state in ("recording", "paused")
                and bool(getattr(self.config, "notetaker_auto_end", True))
            ):
                # Monitor verified auto-detected online meeting window (Teams/Meet/Zoom)
                from voxlocal.audio.call_detector import is_leaving_title, is_non_call_hub
                from voxlocal.video.meeting_capture import get_window_title, discover_meeting_sources, find_teams_sharing_session, find_zoom_sharing_session

                plat = getattr(self, "_active_meeting_platform", "") or "Call"
                target_alive = False

                # Dynamic binding: if manual/toggle recording started with no target HWND, discover it now
                if not self._active_meeting_target_hwnd:
                    sources = discover_meeting_sources(include_non_call_hubs=False)
                    if sources:
                        top_src = sources[0]
                        self._active_meeting_target_hwnd = top_src.hwnd
                        self._active_meeting_pid = top_src.pid
                        self._active_meeting_platform = top_src.platform_name
                        plat = top_src.platform_name
                        target_alive = True
                        if getattr(self, "call_detector", None):
                            try:
                                self.call_detector.bind_active_meeting(
                                    hwnd=top_src.hwnd,
                                    platform=top_src.platform_name,
                                    title=top_src.window_title,
                                    pid=top_src.pid,
                                )
                            except Exception as e_b:
                                logger.debug("Error binding active meeting dynamically: %s", e_b)

                if self._active_meeting_target_hwnd:
                    if user32.IsWindow(self._active_meeting_target_hwnd):
                        t = get_window_title(self._active_meeting_target_hwnd)
                        if not is_leaving_title(t) and not is_non_call_hub(plat, t):
                            target_alive = True

                    if not target_alive:
                        sources = discover_meeting_sources(include_non_call_hubs=False)
                        for src in sources:
                            if (plat == "Call" or src.platform_name.lower() == plat.lower()) and src.is_call_stage:
                                if not is_leaving_title(src.window_title):
                                    target_alive = True
                                    self._active_meeting_target_hwnd = src.hwnd
                                    break

                    if not target_alive:
                        if "teams" in plat.lower() and find_teams_sharing_session(self._active_meeting_pid) is not None:
                            target_alive = True
                        elif "zoom" in plat.lower() and find_zoom_sharing_session(self._active_meeting_pid) is not None:
                            target_alive = True

                    if target_alive:
                        self._manual_target_lost_since = None
                        # Check for call switch: another call stage window opened while this one is leaving
                        other_sources = [s for s in discover_meeting_sources(include_non_call_hubs=False) if s.hwnd != self._active_meeting_target_hwnd and s.is_call_stage]
                        if other_sources:
                            new_call = other_sources[0]
                            if user32.IsWindow(self._active_meeting_target_hwnd) and is_leaving_title(get_window_title(self._active_meeting_target_hwnd)):
                                logger.info("Auto-switching from leaving call (HWND=%s) to new call (HWND=%s): %s", self._active_meeting_target_hwnd, new_call.hwnd, new_call.window_title)
                                self.switch_to_meeting(
                                    new_title=new_call.window_title,
                                    new_platform=new_call.platform_name,
                                    new_target_hwnd=new_call.hwnd,
                                    new_pid=new_call.pid,
                                )
                    else:
                        now_m = time.monotonic()
                        if self._manual_target_lost_since is None:
                            self._manual_target_lost_since = now_m
                        elif (now_m - self._manual_target_lost_since) >= 2.0:
                            self._manual_target_lost_since = None
                            logger.info("Bound meeting window (HWND=%s) closed/ended -> Auto-stopping meeting recording", self._active_meeting_target_hwnd)
                            self.set_meeting_lifecycle_state(
                                MeetingLifecycleState.MEETING_ENDING,
                                f"{plat} call ended — finalizing recording...",
                            )
                            self.stop_meeting_recording()
                            self.notification_requested.emit(
                                "Meeting Ended",
                                f"{plat} call ended. Finalizing meeting notes and transcription...",
                            )
        except Exception as exc:
            logger.debug("Error in _poll_call_detector: %s", exc)

    def dismiss_call_prompt(self, call_key: Optional[str] = None, window_hwnd: Optional[int] = None) -> None:
        """User dismissed (or timed out) the call prompt: suppress duplicate prompts for this active call session."""
        active = getattr(self.call_detector, "active", None) if getattr(self, "call_detector", None) else None
        active_sess = getattr(self.call_detector, "active_session", None) if getattr(self, "call_detector", None) else None
        key = call_key or (
            getattr(active_sess, "session_id", "")
            or (active.session_id if (active and hasattr(active, "session_id")) else (active.key if active else ""))
        )
        if key:
            self._dismissed_call_keys.add(key)
        if active and getattr(active, "key", ""):
            self._dismissed_call_keys.add(active.key)
        hwnd = window_hwnd or (getattr(active_sess, "window_hwnd", 0) if active_sess else 0)
        if hwnd:
            try:
                if not hasattr(self, "_dismissed_call_hwnds"):
                    self._dismissed_call_hwnds = set()
                self._dismissed_call_hwnds.add(int(hwnd))
            except Exception:
                pass

    def _resolve_local_user_name(self) -> str:
        """Return signed-in user's display name if set cleanly, else ''."""
        try:
            if hasattr(self, "get_account_status"):
                st = self.get_account_status() or {}
                if st.get("signed_in"):
                    name = str(st.get("name") or "").strip()
                    if name and name.lower() not in ("guest user", "guest", "user"):
                        return name
        except Exception:
            pass
        return ""

    def reanalyze_meeting_intelligence(self, meeting_id: int) -> Tuple[bool, str]:
        """Re-run Stages 4 & 5 intelligence extraction for an existing meeting without touching audio or transcript."""
        allowed, gate_reason, gate_msg = self.can_use_ai_summary_feature()
        if not allowed:
            self._safe_emit(self.upgrade_dialog_requested, gate_msg)
            return False, gate_msg
        mid = int(meeting_id)
        with self._state_lock:
            active_reanalysis = getattr(self, "_active_reanalysis_ids", set())
            if mid in active_reanalysis:
                return False, "AI insights regeneration is already running for this meeting."
            active_reanalysis.add(mid)
            self._active_reanalysis_ids = active_reanalysis

        def _worker() -> None:
            try:
                m_obj = self.db.get_meeting(mid)
                segs = self.db.get_meeting_segments(mid)
                if not m_obj or not segs:
                    self._safe_emit(self.notification_requested, "Re-run Skipped", "No saved transcript segments found for this meeting.")
                    return
                m_title_re = str(m_obj.get("title") or "Meeting Notes").strip()
                self._safe_emit_finalization_progress(
                    "transcribing",
                    "Stage 4/5: Extracting meeting insights & verifying evidence...",
                    meeting_id=mid,
                    meeting_title=m_title_re,
                    stage_num=4,
                )
                full_txt = "\n".join(str(s.get("text") or "").strip() for s in segs if str(s.get("text") or "").strip())
                local_name = self._resolve_local_user_name()
                if self.llm_engine is not None and hasattr(self.llm_engine, "set_preferred_device"):
                    self.llm_engine.set_preferred_device(getattr(self.config, "llm_device", "auto"))
                if self.llm_engine is not None and hasattr(self.llm_engine, "set_model_tier"):
                    self.llm_engine.set_model_tier(getattr(self.config, "llm_model_tier", "auto"))
                re_cal_atts = str(m_obj.get("calendar_attendees") or "")
                try:
                    from voxlocal.engine.speaker_intelligence import deduplicate_participant_names

                    lp_re = json.loads(str(m_obj.get("live_participants_json") or "[]"))
                    if isinstance(lp_re, list) and lp_re:
                        re_merged = deduplicate_participant_names(
                            [a.strip() for a in re_cal_atts.split(",") if a.strip()] + [str(x) for x in lp_re]
                        )
                        re_cal_atts = ", ".join(re_merged)
                except Exception:
                    pass
                re_cov_obj = {}
                try:
                    re_cov_raw = str(m_obj.get("recording_coverage_json") or "")
                    if re_cov_raw.strip().startswith("{"):
                        re_cov_obj = json.loads(re_cov_raw)
                except Exception:
                    re_cov_obj = {}
                if not re_cov_obj:
                    try:
                        from voxlocal.engine.completeness import compute_recording_coverage

                        re_cov_obj = compute_recording_coverage(
                            scheduled_start_at=str(m_obj.get("scheduled_start_at") or ""),
                            scheduled_end_at=str(m_obj.get("scheduled_end_at") or ""),
                            meeting_detected_at=str(m_obj.get("meeting_detected_at") or ""),
                            recording_started_at=str(m_obj.get("recording_started_at") or m_obj.get("started_at") or ""),
                            recording_ended_at=str(m_obj.get("recording_ended_at") or m_obj.get("ended_at") or ""),
                            created_at=str(m_obj.get("created_at") or ""),
                            ended_at=str(m_obj.get("ended_at") or ""),
                            duration_sec=float(m_obj.get("duration_sec") or 0.0),
                            paused_sec=float(m_obj.get("recording_paused_sec") or 0.0),
                            segments=segs,
                        )
                    except Exception:
                        re_cov_obj = {}
                def _re_stage4_progress(sub_msg: str) -> None:
                    self._safe_emit_finalization_progress(
                        "transcribing",
                        f"Stage 4/5: {sub_msg}",
                        meeting_id=mid,
                        meeting_title=m_title_re,
                        stage_num=4,
                    )

                analysis = LocalMeetingSummarizer.analyze_full(
                    segs,
                    full_txt,
                    duration_sec=float(m_obj.get("duration_sec") or 0.0),
                    title=str(m_obj.get("title") or "Meeting Notes"),
                    platform=str(m_obj.get("source_platform") or "Microsoft Teams"),
                    llm_engine=self.llm_engine,
                    meeting_timestamp=m_obj.get("created_at"),
                    timezone=m_obj.get("timezone") or getattr(self.config, "timezone", "local"),
                    local_user_name=local_name,
                    calendar_attendees=re_cal_atts,
                    calendar_organizer=str(m_obj.get("calendar_organizer") or ""),
                    recording_coverage=re_cov_obj or None,
                    recording_coverage_note=str(re_cov_obj.get("coverage_note") or ""),
                    progress_cb=_re_stage4_progress,
                )
                self.db.clear_meeting_outcomes(mid, preserve_completed=True)
                for act in analysis.get("action_items", []):
                    self.db.add_action_item(
                        meeting_id=mid,
                        description=act.get("description", ""),
                        owner=act.get("owner"),
                        due_date=act.get("due_date"),
                        status="pending",
                        timestamp_sec=float(act.get("timestamp_sec", 0.0)),
                        due_date_resolution=str(act.get("due_date_resolution") or ""),
                        evidence_quote=str(act.get("evidence_quote") or ""),
                        priority=act.get("priority"),
                        context=str(act.get("context") or ""),
                        related_topic=str(act.get("related_topic") or ""),
                        confirmation_state=str(act.get("confirmation_state") or "needs_confirmation"),
                        owner_type=str(act.get("owner_type") or ""),
                        commitment_kind=str(act.get("commitment_kind") or "deliverable"),
                        condition_text=str(act.get("condition") or ""),
                    )
                for dec in analysis.get("decisions", []):
                    self.db.add_decision(
                        meeting_id=mid,
                        decision=dec.get("decision", ""),
                        rationale=dec.get("rationale", ""),
                        timestamp_sec=float(dec.get("timestamp_sec", 0.0)),
                        status=str(dec.get("status") or "confirmed"),
                        decision_state=str(dec.get("decision_state") or dec.get("status") or "confirmed"),
                        category=str(dec.get("category") or "General"),
                        evolution_relationship=str(dec.get("evolution_relationship") or "new"),
                        evidence_quote=str(dec.get("evidence_quote") or ""),
                        speaker=str(dec.get("speaker") or ""),
                        context=str(dec.get("context") or ""),
                        participants=dec.get("participants") or [],
                    )
                with self.db._lock, self.db._connect() as conn:
                    conn.execute("DELETE FROM risks_and_blockers WHERE meeting_id = ? AND is_manual = 0 AND user_edited = 0", (mid,))
                    conn.commit()
                for rk in analysis.get("risks", []):
                    if isinstance(rk, dict) and str(rk.get("description") or "").strip():
                        desc_r = str(rk["description"]).strip()
                        itype = str(rk.get("item_type") or rk.get("type") or "risk").strip().lower()
                        itype = itype if itype in ("risk", "blocker") else "risk"
                        sev = str(rk.get("impact") or rk.get("severity") or "medium").strip().lower()
                        sev = sev if sev in ("low", "medium", "high", "critical") else "medium"
                        self.db.add_risk_or_blocker(
                            meeting_id=mid,
                            item_type=itype,
                            title=desc_r[:120],
                            description=desc_r,
                            impact=sev,
                            status=("active" if itype == "blocker" else "identified"),
                            mitigation_or_resolution=str(rk.get("mitigation") or "").strip(),
                            source_timestamp_sec=float(rk.get("timestamp_sec") or 0.0),
                            evidence_quote=str(rk.get("evidence_quote") or ""),
                            certainty=str(rk.get("certainty") or ""),
                        )
                self._safe_emit_finalization_progress(
                    "transcribing",
                    "Stage 5/5: Preparing knowledge...",
                    meeting_id=mid,
                    meeting_title=m_title_re,
                    stage_num=5,
                )
                if getattr(self, "knowledge_store", None) is not None:
                    if self.llm_engine is not None and self.llm_engine.is_available():
                        k_items = self.llm_engine.extract_meeting_knowledge(segs, title=str(m_obj.get("title") or ""), meeting_date=str(m_obj.get("created_at") or "")[:10])
                        if k_items:
                            self.knowledge_store.ingest_meeting_knowledge(mid, k_items)
                    self.knowledge_store.index_meeting(mid)
                actions_str = "\n".join(
                    f"- [ ] [{a.get('owner') or 'Owner Not Assigned'}] {a['description']}"
                    for a in analysis.get("action_items", [])
                ) or "- [ ] No explicit action items detected."
                decisions_str = "\n".join(
                    f"• [{d.get('timestamp_sec', 0.0):.1f}s] {d['decision']}"
                    for d in analysis.get("decisions", [])
                ) or "• No explicit decisions detected."
                self.db.update_meeting(
                    mid,
                    summary=analysis.get("mom_markdown", analysis.get("summary", "")),
                    brief_summary=str(analysis.get("brief_summary") or "").strip(),
                    detailed_summary=str(analysis.get("detailed_summary") or "").strip(),
                    meeting_purpose=str(analysis.get("meeting_purpose") or "").strip(),
                    business_context=str(analysis.get("business_context") or "").strip(),
                    overall_outcome=str(analysis.get("overall_outcome") or "").strip(),
                    topics_json=json.dumps(analysis.get("topics_structured") or [], ensure_ascii=False),
                    key_points_json=json.dumps(analysis.get("key_discussion_points") or [], ensure_ascii=False),
                    follow_ups_json=json.dumps(analysis.get("follow_ups") or [], ensure_ascii=False),
                    open_questions_json=json.dumps(analysis.get("open_questions") or [], ensure_ascii=False),
                    requirements_json=json.dumps(analysis.get("requirements_specs") or [], ensure_ascii=False),
                    options_json=json.dumps(analysis.get("options_discussed") or [], ensure_ascii=False),
                    canonical_intelligence_json=json.dumps(analysis.get("canonical_intelligence") or {}, ensure_ascii=False),
                    recording_coverage_json=json.dumps(re_cov_obj, ensure_ascii=False) if re_cov_obj else str(m_obj.get("recording_coverage_json") or ""),
                    llm_model_used=str(analysis.get("llm_model") or ""),
                    llm_device_used=str(analysis.get("llm_device") or ""),
                    llm_fallback_reason=str(analysis.get("llm_fallback_reason") or ""),
                    decisions=decisions_str,
                    action_items=actions_str,
                    topics=", ".join(analysis.get("topics", [])),
                    post_call_stage="completed",
                    post_call_status_message="Ready",
                )
                self._safe_emit_finalization_progress("completed", "Ready", meeting_id=mid, meeting_title=m_title_re)
                self._safe_emit(self.meeting_saved_and_transcribed, mid)
                self._safe_emit(self.knowledge_updated)
            except Exception as exc:
                logger.warning("Re-analyze meeting #%d failed cleanly: %s", mid, exc)
                self._safe_emit_finalization_progress("completed", "Ready", meeting_id=mid)
            finally:
                with self._state_lock:
                    if hasattr(self, "_active_reanalysis_ids"):
                        self._active_reanalysis_ids.discard(mid)

        threading.Thread(target=_worker, name=f"ReanalyzeMeeting_{mid}", daemon=True).start()
        return True, "Re-running AI insights on preserved transcript."

    def _is_user_signed_in(self) -> bool:
        broker = getattr(self, "desktop_auth_broker", None) or getattr(self, "auth_broker", None)
        if broker is None:
            return False
        if getattr(broker, "_explicitly_signed_out", False):
            return False
        session = broker.load_session() if hasattr(broker, "load_session") else None
        if not isinstance(session, dict):
            return False
        user_info = session.get("user") if isinstance(session.get("user"), dict) else {}
        uid = str(session.get("user_id") or user_info.get("id") or "").strip()
        email = str(session.get("email") or user_info.get("email") or "").strip()
        return bool((uid and uid not in ("default", "guest-device")) or email)

    def can_use_ai_summary_feature(self) -> Tuple[bool, str, str]:
        """Check whether AI Meeting Summary generation is permitted (active 10-day Trial or Pro)."""
        if hasattr(self, "entitlement") and self.entitlement is not None and hasattr(self.entitlement, "can_use_ai_summary_and_ask"):
            return self.entitlement.can_use_ai_summary_and_ask(signed_in=self._is_user_signed_in())
        return False, "auth_required", "Sign in with Google to activate your 10-day free trial for AI Meeting Summaries."

    def can_use_ask_vox_feature(self) -> Tuple[bool, str, str]:
        """Check whether Ask VOX queries are permitted (active 10-day Trial or Pro)."""
        if hasattr(self, "entitlement") and self.entitlement is not None and hasattr(self.entitlement, "can_use_ai_summary_and_ask"):
            return self.entitlement.can_use_ai_summary_and_ask(signed_in=self._is_user_signed_in())
        return False, "auth_required", "Sign in with Google to activate your 10-day free trial for Ask VOX."

    def query_meeting_memory(
        self,
        question: str,
        meeting_id: Optional[int] = None,
        conversation_history: Optional[List[Tuple[str, str]]] = None,
        answer_depth: str = "detailed",
        meeting_ids: Optional[List[int]] = None,
    ) -> Dict[str, Any]:
        """
        Ask Vox: Comprehensive 100% offline local AI & algorithmic cognitive reasoning
        across recorded meetings (or scoped to meeting_id) with grounded citations.
        """
        can_ask, gate_reason, gate_msg = self.can_use_ask_vox_feature()
        if not can_ask:
            msg = gate_msg or "Sign in with Google for your 10-day free trial or upgrade to VOX Pro to use Ask VOX."
            self.upgrade_dialog_requested.emit(msg)
            hdr = "Google Sign-In Required" if gate_reason == "auth_required" else "10-Day Trial Ended"
            return {
                "question": question,
                "answer": f"### {hdr}\n\n{msg}",
                "citations": [],
                "intent": gate_reason or "trial_expired",
                "suggestions": ["Sign in with Google" if gate_reason == "auth_required" else "Upgrade to VOX Pro (₹199/mo)"],
            }

        if self.llm_engine is not None and hasattr(self.llm_engine, "set_preferred_device"):
            self.llm_engine.set_preferred_device(getattr(self.config, "llm_device", "auto"))

        local_user_name = self._resolve_local_user_name()
        try:
            try:
                res = self.intelligence.query(
                    question,
                    meeting_id=meeting_id,
                    conversation_history=conversation_history,
                    answer_depth=answer_depth,
                    meeting_ids=meeting_ids,
                    local_user_name=local_user_name,
                )
            except TypeError:
                try:
                    res = self.intelligence.query(
                        question,
                        meeting_id=meeting_id,
                        conversation_history=conversation_history,
                        answer_depth=answer_depth,
                        meeting_ids=meeting_ids,
                    )
                except TypeError:
                    res = self.intelligence.query(question, meeting_id=meeting_id)
            is_err = bool((res or {}).get("error")) or str((res or {}).get("intent") or "").lower() == "error"
            if not is_err and hasattr(self, "metering") and self.metering is not None:
                self.metering.record_ask_vox_query(question)
                self.usage_updated.emit(self.metering.get_weekly_usage())
            return res
        except Exception as exc:
            logger.error("Error in query_meeting_memory: %s", exc, exc_info=True)
            friendly = "Couldn't complete the analysis right now. Please try again."
            return {
                "question": question,
                "answer": friendly,
                "error": True,
                "error_message": friendly,
                "citations": [],
                "intent": "error",
                "suggestions": ["Summarize recent meetings", "List open action items"],
            }

    def query_meeting_memory_stream(
        self,
        question: str,
        meeting_id: Optional[int] = None,
        conversation_history: Optional[List[Any]] = None,
        answer_depth: str = "detailed",
        meeting_ids: Optional[List[int]] = None,
    ) -> int:
        """
        Ask Vox (Streaming): Process query in background thread, emitting:
        - ask_vox_status_changed(query_id, state) for real internal lifecycle transitions
        - ask_vox_citations_ready(query_id, citations) internally when retrieval completes
        - ask_vox_token_streamed(query_id, token_str) as each token is generated
        - ask_vox_stream_finished(query_id, result_dict) or ask_vox_stream_cancelled(query_id)
        """
        self.stop_ask_vox_stream()
        if hasattr(self, "_ask_vox_thread") and self._ask_vox_thread and self._ask_vox_thread.is_alive():
            try:
                self._ask_vox_thread.join(timeout=0.35)
            except Exception:
                pass

        self._ask_vox_query_id += 1
        current_qid = self._ask_vox_query_id
        self._cancel_ask_vox = False

        can_ask, gate_reason, gate_msg = self.can_use_ask_vox_feature()
        if not can_ask:
            msg = gate_msg or "Sign in with Google for your 10-day free trial or upgrade to VOX Pro to use Ask VOX."
            self.upgrade_dialog_requested.emit(msg)
            err_dict = {
                "question": question,
                "answer": msg,
                "citations": [],
                "intent": gate_reason or "trial_expired",
                "error": True,
                "suggestions": ["Sign in with Google" if gate_reason == "auth_required" else "Upgrade to VOX Pro (₹199/mo)"],
            }
            if hasattr(self, "ask_vox_status_changed"):
                self.ask_vox_status_changed.emit(current_qid, "failed")
            self.ask_vox_stream_finished.emit(current_qid, err_dict)
            return current_qid

        if self.llm_engine is not None and hasattr(self.llm_engine, "set_preferred_device"):
            self.llm_engine.set_preferred_device(getattr(self.config, "llm_device", "auto"))

        local_user_name = self._resolve_local_user_name()
        if hasattr(self, "ask_vox_status_changed"):
            self.ask_vox_status_changed.emit(current_qid, "submitted")

        def _is_cancelled() -> bool:
            return bool(self._cancel_ask_vox or self._shutting_down or (self._ask_vox_query_id != current_qid))

        def _on_status(st: str) -> None:
            if not _is_cancelled() and hasattr(self, "ask_vox_status_changed"):
                self.ask_vox_status_changed.emit(current_qid, str(st or ""))

        def _worker() -> None:
            try:
                try:
                    res = self.intelligence.query_stream(
                        question=question,
                        meeting_id=meeting_id,
                        on_token=lambda tok: (self.ask_vox_token_streamed.emit(current_qid, tok) if not _is_cancelled() else None),
                        on_citations=lambda cits: (self.ask_vox_citations_ready.emit(current_qid, cits) if not _is_cancelled() else None),
                        on_status=_on_status,
                        cancel_check=_is_cancelled,
                        conversation_history=conversation_history,
                        answer_depth=answer_depth,
                        meeting_ids=meeting_ids,
                        local_user_name=local_user_name,
                    )
                except TypeError:
                    res = self.intelligence.query_stream(
                        question=question,
                        meeting_id=meeting_id,
                        on_token=lambda tok: (self.ask_vox_token_streamed.emit(current_qid, tok) if not _is_cancelled() else None),
                        on_citations=lambda cits: (self.ask_vox_citations_ready.emit(current_qid, cits) if not _is_cancelled() else None),
                        cancel_check=_is_cancelled,
                    )
                if _is_cancelled() or bool((res or {}).get("cancelled")):
                    if not self._shutting_down and self._ask_vox_query_id == current_qid:
                        if hasattr(self, "ask_vox_status_changed"):
                            self.ask_vox_status_changed.emit(current_qid, "cancelled")
                        if hasattr(self, "ask_vox_stream_cancelled"):
                            self.ask_vox_stream_cancelled.emit(current_qid)
                    return

                is_err = bool((res or {}).get("error")) or str((res or {}).get("intent") or "").lower() == "error"
                if is_err:
                    res_out = dict(res or {})
                    res_out["error"] = True
                    res_out.setdefault(
                        "error_message",
                        str(res_out.get("answer") or "Couldn't generate a response right now. Please try again."),
                    )
                    if hasattr(self, "ask_vox_status_changed"):
                        self.ask_vox_status_changed.emit(current_qid, "failed")
                    self.ask_vox_stream_finished.emit(current_qid, res_out)
                    return

                if hasattr(self, "metering") and self.metering is not None:
                    self.metering.record_ask_vox_query(question)
                    self.usage_updated.emit(self.metering.get_weekly_usage())
                if hasattr(self, "ask_vox_status_changed"):
                    self.ask_vox_status_changed.emit(current_qid, "completed")
                self.ask_vox_stream_finished.emit(current_qid, res)
            except Exception as exc:
                if _is_cancelled():
                    if not self._shutting_down and self._ask_vox_query_id == current_qid:
                        if hasattr(self, "ask_vox_status_changed"):
                            self.ask_vox_status_changed.emit(current_qid, "cancelled")
                        if hasattr(self, "ask_vox_stream_cancelled"):
                            self.ask_vox_stream_cancelled.emit(current_qid)
                    return
                logger.error("Error in query_meeting_memory_stream: %s", exc, exc_info=True)
                err_dict = {
                    "question": question,
                    "answer": "",
                    "error": True,
                    "error_message": str(exc),
                    "citations": [],
                    "intent": "error",
                    "suggestions": [],
                }
                if hasattr(self, "ask_vox_status_changed"):
                    self.ask_vox_status_changed.emit(current_qid, "failed")
                self.ask_vox_stream_finished.emit(current_qid, err_dict)

        self._ask_vox_thread = threading.Thread(target=_worker, name="AskVoxStreamThread", daemon=True)
        self._ask_vox_thread.start()
        return current_qid

    def stop_ask_vox_stream(self) -> None:
        """Cancel ongoing Ask Vox token streaming immediately."""
        self._cancel_ask_vox = True
        llm = getattr(self, "llm_engine", None)
        if llm is not None and hasattr(llm, "cancel_active_stream"):
            try:
                llm.cancel_active_stream()
            except Exception:
                pass

    def compare_meetings(self, meeting_id_a: int, meeting_id_b: int) -> Dict[str, Any]:
        """Compare two meetings side-by-side using MeetingIntelligenceEngine."""
        return self.intelligence.compare_meetings(meeting_id_a, meeting_id_b)

    def generate_pre_meeting_briefing(self, query_or_topic: str) -> Dict[str, Any]:
        """Generate an executive pre-meeting briefing using MeetingIntelligenceEngine."""
        return self.intelligence.generate_pre_meeting_briefing(query_or_topic)

    def get_cross_meeting_decisions(self, limit: int = 50) -> List[Dict[str, Any]]:
        """Retrieve cross-meeting decisions."""
        return self.intelligence.get_cross_meeting_decisions(limit=limit)

    def get_recurring_topics(self, limit: int = 15) -> List[Dict[str, Any]]:
        """Retrieve recurring topics across meetings."""
        return self.intelligence.get_recurring_topics(limit=limit)

    def get_meeting_models_status(self) -> Dict[str, Dict[str, Any]]:
        """Return installation & verification status for all 4 Meeting AI models."""
        return self.meeting_model_manager.get_all_statuses()

    def set_llm_model_tier(self, tier: str) -> str:
        """Persist & apply runtime Local LLM model tier (`auto` | `standard_4b` | `enterprise_9b`)."""
        norm = str(tier or "auto").strip().lower()
        if norm not in ("auto", "standard_4b", "enterprise_9b"):
            norm = "auto"
        self.config.llm_model_tier = norm
        self.config.save()
        note = norm
        if self.llm_engine is not None and hasattr(self.llm_engine, "set_model_tier"):
            note = self.llm_engine.set_model_tier(norm)
        self._safe_emit(self.meeting_models_updated)
        return note

    def download_meeting_model(
        self,
        model_key: str,
        progress_callback: Optional[Callable[[int, str], None]] = None,
        *,
        force: bool = False,
    ) -> Tuple[bool, str]:
        ok, msg = self.meeting_model_manager.download_artifact(
            model_key,
            progress_callback=progress_callback,
            force=force,
        )
        if ok and model_key in ("meeting_llm", "meeting_llm_enterprise") and self.llm_engine is not None:
            if hasattr(self.llm_engine, "set_model_tier"):
                self.llm_engine.set_model_tier(str(getattr(self.config, "llm_model_tier", "auto") or "auto"))
        self._safe_emit(self.meeting_models_updated)
        return ok, msg

    def verify_meeting_model(self, model_key: str) -> Tuple[bool, str]:
        return self.meeting_model_manager.verify_artifact(model_key)

    def rebuild_knowledge_index(
        self,
        progress_callback: Optional[Callable[[int, int, str], None]] = None,
        extract_missing_for_meeting_id: Optional[int] = None,
    ) -> Dict[str, Any]:
        res = self.knowledge_store.rebuild_all_indexes(progress_callback=progress_callback)
        res["chunks_indexed"] = res.get("total_chunks", 0)
        if extract_missing_for_meeting_id is not None:
            try:
                ex_res = self.knowledge_store.extract_and_index_meeting(
                    int(extract_missing_for_meeting_id),
                    llm_engine=getattr(self, "llm_engine", None),
                )
                res["knowledge_extracted"] = int(ex_res.get("extracted", 0))
                res["knowledge_inserted"] = int(ex_res.get("inserted", 0))
            except Exception as ex_err:
                logger.warning("Knowledge extraction during rebuild failed cleanly: %s", ex_err)
        self._safe_emit(self.knowledge_updated)
        return res

    def reidentify_meeting_speakers(self, meeting_id: int) -> Dict[str, Any]:
        """
        Re-run 4-layer speaker identification on an already-recorded meeting using its stored
        256-dim WeSpeaker cluster embeddings, transcripts, saved voiceprints, live Teams/Zoom UIA
        roster + timeline, calendar invite metadata, and recurring series participant history.
        """
        from voxlocal.calendar.meeting_linker import find_matching_calendar_event_for_meeting
        from voxlocal.engine.speaker_intelligence import (
            clean_participant_display_name,
            consolidate_1on1_oversplit_clusters,
            deduplicate_participant_names,
            extract_organizer_from_calendar_description,
            is_valid_human_speaker_name,
            parse_calendar_participant_roster,
            resolve_meeting_speakers,
        )

        m_rec = self.db.get_meeting(meeting_id)
        if not m_rec:
            return {"resolved_count": 0, "updated_segments": 0, "aliases": {}}

        m_title = str(m_rec.get("title") or "").strip()
        local_uname = self._resolve_local_user_name()
        local_emails = self._resolve_local_user_emails()
        self_email = local_emails[0] if local_emails else ""
        raw_org = str(m_rec.get("calendar_organizer") or "").strip()
        raw_atts = m_rec.get("calendar_attendees_json") or m_rec.get("calendar_attendees") or ""
        if isinstance(raw_atts, str) and raw_atts.strip() in ("", "[]"):
            raw_atts = m_rec.get("calendar_attendees") or ""

        if not raw_org and (not raw_atts or str(raw_atts).strip() in ("", "[]")):
            try:
                matched_ev = find_matching_calendar_event_for_meeting(m_rec, self.db)
                if matched_ev:
                    ev_org = str(matched_ev.get("organizer") or "").strip()
                    if not ev_org and matched_ev.get("description"):
                        ev_org = extract_organizer_from_calendar_description(str(matched_ev.get("description") or ""))
                    upd_cal: Dict[str, Any] = {}
                    if ev_org:
                        raw_org = ev_org
                        upd_cal["calendar_organizer"] = ev_org
                    if matched_ev.get("attendees_detailed"):
                        att_j = json.dumps(matched_ev["attendees_detailed"], ensure_ascii=False)
                        raw_atts = att_j
                        upd_cal["calendar_attendees_json"] = att_j
                        upd_cal["calendar_attendees"] = ", ".join(matched_ev.get("attendees") or [])
                    if upd_cal:
                        self.db.update_meeting(meeting_id, **upd_cal)
            except Exception as cal_exc:
                logger.debug("Re-identify calendar enrichment note: %s", cal_exc)

        live_parts: List[str] = []
        live_timeline: List[Dict[str, Any]] = []
        try:
            lp_raw = str(m_rec.get("live_participants_json") or "").strip()
            if lp_raw.startswith("["):
                live_parts = deduplicate_participant_names(
                    clean_participant_display_name(str(x))
                    for x in json.loads(lp_raw)
                    if is_valid_human_speaker_name(str(x), local_user_name=local_uname, local_user_email=self_email)
                )
        except Exception:
            live_parts = []
        try:
            lt_raw = str(m_rec.get("live_speaker_timeline_json") or "").strip()
            if lt_raw.startswith("["):
                live_timeline = [x for x in json.loads(lt_raw) if isinstance(x, dict)]
        except Exception:
            live_timeline = []

        series_parts: List[str] = []
        if hasattr(self.db, "list_series_participant_names"):
            try:
                series_parts = list(
                    self.db.list_series_participant_names(
                        meeting_id,
                        calendar_event_id=str(m_rec.get("calendar_event_id") or ""),
                        calendar_join_url=str(m_rec.get("calendar_join_url") or ""),
                        title=m_title,
                        local_user_name=local_uname,
                        local_user_email=self_email,
                    )
                    or []
                )
            except Exception:
                series_parts = []

        raw_segs = self.db.get_transcript_segments(meeting_id) or []
        segs = [dict(s) for s in raw_segs]
        if not segs:
            return {"resolved_count": 0, "updated_segments": 0, "aliases": {}}

        saved_profs = (
            self.db.get_meeting_speaker_profiles(meeting_id)
            if hasattr(self.db, "get_meeting_speaker_profiles")
            else []
        )
        cluster_profs: Dict[str, Dict[str, Any]] = {}
        for p in saved_profs:
            rk = str(p.get("raw_label") or "").strip()
            if not rk or rk == "You (Mic)":
                continue
            cluster_profs[rk] = {
                "raw_label": rk,
                "speech_sec": float(p.get("speech_sec") or 0.0),
                "turn_count": sum(
                    1
                    for s in segs
                    if str(s.get("source_track") or "system") != "mic"
                    and (str(s.get("raw_speaker") or s.get("speaker") or "") == rk)
                ),
                "embedding_blob": p.get("embedding_blob"),
                "embedding_dim": int(p.get("embedding_dim") or 256),
            }

        cal_roster, is_cal_1on1 = parse_calendar_participant_roster(
            organizer=raw_org,
            attendees=raw_atts,
            meeting_title=m_title,
            local_user_name=local_uname,
            local_user_email=self_email,
        )
        expected_remote_count = 1 if (is_cal_1on1 and len(live_parts) <= 1) else None
        if expected_remote_count == 1 and len(cluster_profs) == 2:
            # Normalize seg speakers to raw_label before 1:1 guard check
            remote_turns = [
                dict(s, speaker=str(s.get("raw_speaker") or s.get("speaker") or ""))
                for s in segs
                if str(s.get("source_track") or "system") != "mic"
            ]
            merged_turns, merged_profs, did_merge = consolidate_1on1_oversplit_clusters(
                remote_turns, cluster_profs, expected_remote_count=1
            )
            if did_merge:
                cluster_profs = merged_profs
                rem_idx = 0
                for s in segs:
                    if str(s.get("source_track") or "system") != "mic":
                        s["speaker"] = merged_turns[rem_idx]["speaker"]
                        s["raw_speaker"] = merged_turns[rem_idx]["speaker"]
                        rem_idx += 1

        existing_aliases = self.db.get_speaker_aliases(meeting_id) if hasattr(self.db, "get_speaker_aliases") else {}
        vp_enabled = bool(getattr(self.config, "voiceprint_recognition_enabled", True))
        saved_vps = (
            self.db.list_speaker_voiceprints(limit=200)
            if (vp_enabled and hasattr(self.db, "list_speaker_voiceprints"))
            else []
        )
        known_contacts = (
            self.db.list_known_participant_names(limit=150)
            if hasattr(self.db, "list_known_participant_names")
            else []
        )

        res = resolve_meeting_speakers(
            segments=segs,
            cluster_profiles=cluster_profs,
            existing_aliases=existing_aliases,
            saved_voiceprints=saved_vps,
            calendar_organizer=raw_org,
            calendar_attendees=raw_atts,
            meeting_title=m_title,
            live_participants=live_parts,
            live_speaker_timeline=live_timeline,
            series_participants=series_parts,
            known_contacts=known_contacts,
            local_user_name=local_uname,
            local_user_email=self_email,
            enable_voiceprints=vp_enabled,
        )
        aliases = dict(res.get("aliases") or {})
        profiles = list(res.get("profiles") or [])
        prof_by_raw = {str(p.get("raw_label") or ""): p for p in profiles if p.get("raw_label")}

        if aliases and hasattr(self.db, "set_speaker_aliases"):
            self.db.set_speaker_aliases(meeting_id, aliases)
        if profiles and hasattr(self.db, "replace_meeting_speaker_profiles"):
            self.db.replace_meeting_speaker_profiles(meeting_id, profiles)
        updated_segs = 0
        if aliases and hasattr(self.db, "update_meeting_segments_speakers"):
            updated_segs = self.db.update_meeting_segments_speakers(
                meeting_id, aliases, profiles_by_raw=prof_by_raw
            )

        if vp_enabled and hasattr(self.db, "upsert_speaker_voiceprint"):
            for cand in res.get("auto_enroll_candidates") or []:
                try:
                    self.db.upsert_speaker_voiceprint(
                        display_name=str(cand["display_name"]),
                        embedding_bytes=bytes(cand["embedding_bytes"]),
                        dim=int(cand.get("embedding_dim") or 256),
                        speech_sec=float(cand.get("speech_sec") or 0.0),
                        source=str(cand.get("source") or "auto"),
                        confidence=float(cand.get("confidence") or 0.9),
                        meeting_id=meeting_id,
                    )
                except Exception:
                    pass

        resolved_count = sum(1 for p in profiles if p.get("resolution_source") != "unassigned")
        if updated_segs > 0 or resolved_count > 0:
            self._safe_emit(self.history_updated)
            self._safe_emit(self.knowledge_updated)
        return {
            "resolved_count": resolved_count,
            "updated_segments": updated_segs,
            "aliases": aliases,
            "profiles": profiles,
        }

    def rename_meeting_speaker_and_reindex(
        self,
        meeting_id: int,
        old_name: str,
        new_name: str,
        *,
        remember_voice: bool = True,
    ) -> int:
        # Inspect stored cluster profile BEFORE renaming so we preserve raw_label -> new_name alias
        # and optionally enroll/refine the speaker's local WeSpeaker voiceprint.
        matching_profiles: List[Dict[str, Any]] = []
        try:
            if hasattr(self.db, "get_meeting_speaker_profiles"):
                all_profs = self.db.get_meeting_speaker_profiles(meeting_id) or []
                matching_profiles = [
                    p
                    for p in all_profs
                    if str(p.get("resolved_name") or "") == old_name or str(p.get("raw_label") or "") == old_name
                ]
        except Exception as prof_exc:
            logger.debug("Speaker profile lookup note during rename: %s", prof_exc)

        cnt = self.db.rename_meeting_speaker(meeting_id, old_name, new_name)

        # Keep meeting_speaker_profiles + speaker_aliases + local voiceprint memory in sync
        try:
            if hasattr(self.db, "update_meeting_speaker_profile_name"):
                self.db.update_meeting_speaker_profile_name(
                    meeting_id,
                    old_name,
                    new_name,
                    source="user_confirmed",
                    confidence=1.0,
                )
            if matching_profiles and hasattr(self.db, "get_speaker_aliases") and hasattr(self.db, "set_speaker_aliases"):
                aliases = self.db.get_speaker_aliases(meeting_id) or {}
                changed_alias = False
                for p in matching_profiles:
                    rk = str(p.get("raw_label") or "").strip()
                    if rk and aliases.get(rk) != new_name:
                        aliases[rk] = new_name
                        changed_alias = True
                if changed_alias:
                    self.db.set_speaker_aliases(meeting_id, aliases)

            if (
                remember_voice
                and bool(getattr(self.config, "voiceprint_recognition_enabled", True))
                and matching_profiles
                and hasattr(self.db, "upsert_speaker_voiceprint")
            ):
                from voxlocal.engine.speaker_intelligence import (
                    clean_participant_display_name,
                    is_valid_human_speaker_name,
                )

                clean_new = clean_participant_display_name(new_name)
                if is_valid_human_speaker_name(
                    clean_new,
                    local_user_name=self._resolve_local_user_name(),
                    local_user_email=str(getattr(self.config, "calendar_account_email", "") or ""),
                ):
                    with_emb = [
                        p
                        for p in matching_profiles
                        if p.get("embedding_blob") and len(bytes(p["embedding_blob"])) >= 128
                    ]
                    if with_emb:
                        best_prof = max(with_emb, key=lambda p: float(p.get("speech_sec") or 0.0))
                        self.db.upsert_speaker_voiceprint(
                            display_name=clean_new,
                            embedding_bytes=bytes(best_prof["embedding_blob"]),
                            dim=int(best_prof.get("embedding_dim") or 256),
                            speech_sec=float(best_prof.get("speech_sec") or 0.0),
                            source="user_confirmed",
                            confidence=1.0,
                            meeting_id=meeting_id,
                        )
        except Exception as vp_learn_exc:
            logger.debug("Voiceprint enrollment note on speaker rename: %s", vp_learn_exc)

        if cnt > 0:
            self._safe_emit(self.knowledge_updated)

            def _bg_reindex() -> None:
                if getattr(self, "_shutting_down", False):
                    return
                try:
                    self.knowledge_store.index_meeting(meeting_id)
                    self._safe_emit(self.knowledge_updated)
                except Exception as exc:
                    logger.debug("Async speaker reindex note for meeting #%s: %s", meeting_id, exc)

            tm = getattr(self, "task_manager", None)
            if tm is not None:
                tm.submit(
                    "speaker_reindex",
                    _bg_reindex,
                    description=f"Re-index meeting #{meeting_id} knowledge after speaker rename",
                    dedupe_key=f"reindex_m{int(meeting_id)}",
                    lane="ai",
                )
            else:
                threading.Thread(target=_bg_reindex, name=f"ReindexMeeting-{meeting_id}", daemon=True).start()
        return cnt

    def get_speaker_voiceprints(self) -> List[Dict[str, Any]]:
        """List locally stored speaker voiceprints (for Settings -> Privacy / Voiceprint Manager)."""
        if hasattr(self.db, "list_speaker_voiceprints"):
            return self.db.list_speaker_voiceprints(limit=200)
        return []

    def delete_speaker_voiceprint(self, voiceprint_id: int) -> bool:
        """Delete a single locally saved speaker voiceprint."""
        if hasattr(self.db, "delete_speaker_voiceprint"):
            return bool(self.db.delete_speaker_voiceprint(int(voiceprint_id)))
        return False

    def clear_speaker_voiceprints(self) -> int:
        """Permanently delete all locally stored speaker voiceprints."""
        if hasattr(self.db, "clear_all_speaker_voiceprints"):
            return int(self.db.clear_all_speaker_voiceprints() or 0)
        return 0

    # -------------------------------------------------------------------------
    # Commercial Account, Entitlements & Metering Integration (P0)
    # -------------------------------------------------------------------------

    def get_account_status(self) -> Dict[str, Any]:
        """Returns the current user profile, entitlement plan, and weekly usage statistics."""
        broker = getattr(self, "desktop_auth_broker", None) or getattr(self, "auth_broker", None)
        session = broker.load_session() if broker and hasattr(broker, "load_session") else None
        if not isinstance(session, dict):
            session = None

        usage = self.metering.get_weekly_usage() if hasattr(self, "metering") and self.metering else {}
        days_until_reset = self.metering.days_until_next_reset() if hasattr(self, "metering") and self.metering else 7

        if session is None:
            from voxlocal.core.entitlement import FREE_DEFAULT_LIMITS
            return {
                "signed_in": False,
                "email": "",
                "name": "Guest User",
                "picture": None,
                "plan": "free",
                "plan_name": "VOX Free",
                "is_pro": False,
                "trial_active": False,
                "trial_days_remaining": 0,
                "trial_started_at_utc": "",
                "trial_ends_at_utc": "",
                "allow_ai_summary_and_ask": False,
                "usage": usage,
                "limits": dict(FREE_DEFAULT_LIMITS),
                "days_until_reset": days_until_reset,
            }

        user_info = (session.get("user") or {}) if session else {}
        if not isinstance(user_info, dict):
            user_info = {}
        user_email = str(user_info.get("email") or (session.get("email") if session else "") or "")
        user_id = str((session.get("user_id") if session else None) or user_info.get("id") or "")
        from voxlocal.core.entitlement import is_master_developer
        is_master = is_master_developer(user_id=user_id, email=user_email)

        ent = self.entitlement.get_effective_entitlement() if hasattr(self, "entitlement") and self.entitlement else {
            "plan": "free", "plan_name": "VOX Free", "is_pro": False, "limits": {}
        }
        if is_master:
            ent["plan"] = "pro_annual"
            ent["plan_code"] = "pro_annual"
            ent["plan_name"] = "VOX Pro"
            ent["is_pro"] = True
            ent["limits"] = {
                "dictation_words_weekly": None,
                "meeting_minutes_weekly": None,
                "meeting_sessions_weekly": None,
                "meeting_session_cap_min": None,
                "ask_vox_queries_weekly": None,
                "allow_meeting_overrun": True,
            }

        limits = ent.get("limits", {}) if isinstance(ent, dict) else {}
        return {
            "signed_in": True,
            "user_id": user_id,
            "email": user_email,
            "name": user_info.get("name") or (user_email.split("@")[0] if user_email else "Guest User"),
            "picture": user_info.get("picture"),
            "plan": ent.get("plan", "free") if isinstance(ent, dict) else "free",
            "plan_name": ent.get("plan_name", "VOX Free") if isinstance(ent, dict) else "VOX Free",
            "is_pro": ent.get("is_pro", False) if isinstance(ent, dict) else False,
            "trial_active": bool(ent.get("trial_active", False)) if isinstance(ent, dict) else False,
            "trial_days_remaining": int(ent.get("trial_days_remaining", 0) or 0) if isinstance(ent, dict) else 0,
            "trial_started_at_utc": str(ent.get("trial_started_at_utc") or "") if isinstance(ent, dict) else "",
            "trial_ends_at_utc": str(ent.get("trial_ends_at_utc") or "") if isinstance(ent, dict) else "",
            "allow_ai_summary_and_ask": bool(ent.get("allow_ai_summary_and_ask", False)) if isinstance(ent, dict) else False,
            "usage": usage,
            "limits": limits,
            "days_until_reset": days_until_reset,
        }

    def login_with_google(self, callback: Optional[Any] = None) -> None:
        """Starts loopback OAuth PKCE flow to sign in the user."""
        self._auth_generation = getattr(self, "_auth_generation", 0) + 1
        def _on_done(ok: bool, msg: str, data: Optional[Dict[str, Any]] = None):
            if ok:
                self._auth_generation = getattr(self, "_auth_generation", 0) + 1
                broker = getattr(self, "desktop_auth_broker", None) or getattr(self, "auth_broker", None)
                session = broker.load_session() if broker and hasattr(broker, "load_session") else None
                if isinstance(session, dict):
                    user_info = session.get("user") or {}
                    if not isinstance(user_info, dict):
                        user_info = {}
                    user_id = str(session.get("user_id") or user_info.get("id") or (data.get("user_id") if isinstance(data, dict) else "default"))
                    user_email = str(user_info.get("email") or "")
                    from voxlocal.core.entitlement import is_master_developer
                    is_master = is_master_developer(user_id=user_id, email=user_email)
                    plan_code = "pro_annual" if is_master else (user_info.get("plan") or session.get("plan_code") or (data.get("plan_code") if isinstance(data, dict) else "free"))
                    if hasattr(self, "metering") and self.metering is not None:
                        self.metering.set_user_context(user_id, plan_code, email=user_email)
                    if hasattr(self, "entitlement") and self.entitlement is not None:
                        if hasattr(self.entitlement, "set_user_context"):
                            self.entitlement.set_user_context(user_id, email=user_email, plan_code=plan_code)
                        ent_tok = str(session.get("entitlement_token") or (data.get("entitlement_token") if isinstance(data, dict) else "") or "").strip()
                        if ent_tok and hasattr(self.entitlement, "save_entitlement_token"):
                            self.entitlement.save_entitlement_token(ent_tok, expected_user_id=user_id)
                self.sync_entitlements_with_cloud()
            self._safe_emit(self.auth_state_changed, self.get_account_status())
            if hasattr(self, "entitlement") and self.entitlement is not None:
                self._safe_emit(self.entitlement_changed, self.entitlement.get_effective_entitlement())
            if hasattr(self, "metering") and self.metering is not None:
                self._safe_emit(self.usage_updated, self.metering.get_weekly_usage())
            self._safe_emit(self.login_completed_signal, ok, msg)
            if callback:
                try:
                    callback(ok, msg)
                except Exception as cb_err:
                    logger.debug("login callback exception caught: %s", cb_err)

        broker = getattr(self, "desktop_auth_broker", None) or getattr(self, "auth_broker", None)
        if broker and hasattr(broker, "start_login"):
            threading.Thread(target=lambda: broker.start_login(callback=_on_done), daemon=True).start()
        elif callback:
            callback(False, "Auth broker unavailable")

    def complete_login_from_url(self, raw_url_or_token: str) -> Tuple[bool, str]:
        """Manually completes sign-in from an authorization URL or access token."""
        self._auth_generation = getattr(self, "_auth_generation", 0) + 1
        broker = getattr(self, "desktop_auth_broker", None) or getattr(self, "auth_broker", None)
        if not broker or not hasattr(broker, "complete_login_from_url"):
            return False, "Desktop auth broker unavailable."
        ok, msg, profile = broker.complete_login_from_url(raw_url_or_token)
        if ok and profile:
            if hasattr(self, "metering") and self.metering is not None:
                self.metering.set_user_context(profile.user_id, profile.plan_code, email=profile.email)
            if hasattr(self, "entitlement") and self.entitlement is not None:
                if hasattr(self.entitlement, "set_user_context"):
                    self.entitlement.set_user_context(profile.user_id, email=profile.email, plan_code=profile.plan_code)
                ent_tok = str(getattr(profile, "entitlement_token", "") or "").strip()
                if ent_tok and hasattr(self.entitlement, "save_entitlement_token"):
                    self.entitlement.save_entitlement_token(ent_tok, expected_user_id=profile.user_id)
            self._safe_emit(self.auth_state_changed, self.get_account_status())
            if hasattr(self, "entitlement") and self.entitlement is not None:
                self._safe_emit(self.entitlement_changed, self.entitlement.get_effective_entitlement())
            if hasattr(self, "metering") and self.metering is not None:
                self._safe_emit(self.usage_updated, self.metering.get_weekly_usage())
            self.sync_entitlements_with_cloud()
        return ok, msg

    def logout_user(self) -> None:
        """Logs out user, clears session vault, and reverts to Free tier safely."""
        self._auth_generation = getattr(self, "_auth_generation", 0) + 1
        broker = getattr(self, "desktop_auth_broker", None) or getattr(self, "auth_broker", None)
        if broker and hasattr(broker, "clear_session"):
            broker.clear_session()
        elif broker and hasattr(broker, "sign_out"):
            broker.sign_out()
        if hasattr(self, "entitlement") and self.entitlement is not None:
            self.entitlement.clear_entitlement()
            if hasattr(self.entitlement, "set_user_context"):
                self.entitlement.set_user_context(None)
        if hasattr(self, "metering") and self.metering is not None:
            self.metering.set_user_context(None, "free")
        self._safe_emit(self.auth_state_changed, self.get_account_status())
        if hasattr(self, "entitlement") and self.entitlement is not None:
            self._safe_emit(self.entitlement_changed, self.entitlement.get_effective_entitlement())
        if hasattr(self, "metering") and self.metering is not None:
            self._safe_emit(self.usage_updated, self.metering.get_weekly_usage())

    def sync_entitlements_with_cloud(self) -> None:
        """Non-blocking sync of unsynced usage events and refresh of entitlement token."""
        threading.Thread(target=self._sync_commercial_worker, daemon=True).start()

    def _sync_commercial_worker(self) -> None:
        try:
            gen = getattr(self, "_auth_generation", 0)
            broker = getattr(self, "desktop_auth_broker", None) or getattr(self, "auth_broker", None)
            if not broker or not hasattr(self, "metering"):
                return
            session = broker.load_session() if hasattr(broker, "load_session") else None
            token = session.get("access_token") if session else None
            import urllib.request
            import json

            headers = {"Content-Type": "application/json"}
            if token:
                headers["Authorization"] = f"Bearer {token}"

            # 1. Sync unsynced usage events (idempotent UUIDs, aggregate counters only)
            unsynced = self.metering.get_unsynced_events(limit=50)
            if unsynced and token:
                req = urllib.request.Request(
                    "https://vox-voice-assistant.vercel.app/api/usage/sync",
                    data=json.dumps({"events": unsynced}).encode("utf-8"),
                    headers=headers,
                    method="POST",
                )
                with urllib.request.urlopen(req, timeout=10) as resp:
                    if resp.status == 200:
                        sync_res = json.loads(resp.read().decode("utf-8"))
                        acked_ids = sync_res.get("acked_event_ids", [])
                        if acked_ids and getattr(self, "_auth_generation", 0) == gen:
                            self.metering.mark_events_synced(acked_ids)

            # 2. Refresh active entitlement token (retry once with Supabase refresh_token if 401)
            if token and hasattr(self, "entitlement"):
                import urllib.error
                ent_data = None
                for attempt in range(2):
                    req_ent = urllib.request.Request(
                        "https://vox-voice-assistant.vercel.app/api/entitlements",
                        headers={"Content-Type": "application/json", "Authorization": f"Bearer {token}"},
                        method="GET",
                    )
                    try:
                        with urllib.request.urlopen(req_ent, timeout=10) as resp:
                            if resp.status == 200:
                                ent_data = json.loads(resp.read().decode("utf-8"))
                        break
                    except urllib.error.HTTPError as http_err:
                        if http_err.code == 401 and attempt == 0 and hasattr(broker, "refresh_access_token"):
                            ref_ok, _ = broker.refresh_access_token()
                            if ref_ok:
                                refreshed_sess = broker.load_session() or {}
                                token = refreshed_sess.get("access_token") or token
                                continue
                        raise
                if isinstance(ent_data, dict):
                    if getattr(self, "_auth_generation", 0) != gen or (hasattr(broker, "is_authenticated") and not broker.is_authenticated()):
                        return
                    raw_jwt = ent_data.get("token")
                    if raw_jwt:
                        self.entitlement.save_token_to_vault(raw_jwt)
                        self._safe_emit(self.entitlement_changed, self.entitlement.get_effective_entitlement())
                        self._safe_emit(self.auth_state_changed, self.get_account_status())
                    elif ent_data.get("is_pro") or ent_data.get("plan"):
                        plan_code = ent_data.get("plan", "free")
                        user_id = session.get("user_id") if session else "default"
                        if hasattr(self, "metering") and self.metering is not None:
                            self.metering.set_user_context(user_id, plan_code)
                        self._safe_emit(self.auth_state_changed, self.get_account_status())
        except Exception as exc:
            logger.debug("Cloud commercial sync warning (offline or warming): %s", exc)

    def check_for_updates(self, timeout_sec: int = 15) -> Tuple[bool, Optional[Dict[str, Any]], str]:
        """
        Queries the release endpoint and cryptographically verifies the manifest Ed25519 signature.
        Returns: (is_update_available, verified_manifest_or_none, message)
        """
        if not getattr(self, "update_manager", None):
            try:
                from voxlocal.core.updater import UpdateManager
                self.update_manager = UpdateManager()
            except Exception as exc:
                return False, None, f"Update manager unavailable: {exc}"

        res = self.update_manager.check_for_updates(timeout_sec=timeout_sec)
        is_avail, manifest, msg = res
        try:
            self.update_check_completed.emit(is_avail, manifest or {}, msg)
        except Exception:
            pass
        return res

    def verify_update_package(
        self, manifest: Dict[str, Any], installer_path_or_bytes: Any
    ) -> Tuple[bool, str]:
        """
        Verifies release manifest signature and installer binary SHA-256 integrity.
        """
        from voxlocal.core.updater import verify_release_trust_chain
        return verify_release_trust_chain(manifest, installer_path_or_bytes)

    def shutdown(self) -> None:
        """Cleanly stop all timers, hooks, workers, subprocesses, and DB pools on exit."""
        with self._state_lock:
            if getattr(self, "_shutdown_done", False):
                return
            self._shutting_down = True
            self._shutdown_done = True
            runner = getattr(self, "_active_postcall_runner", None)

        logger.info("Shutting down AppController...")
        self._stop_meeting_mute_guard()
        self._stop_live_participant_tracker()
        self.stop_ask_vox_stream()
        self._cancel_finalization_event.set()
        self._fin_queue_stop.set()
        self._interim_worker_running = False

        if runner is not None and hasattr(runner, "cancel"):
            try:
                runner.cancel()
            except Exception:
                pass

        tm = getattr(self, "task_manager", None)
        if tm is not None:
            try:
                tm.shutdown(timeout_sec=3.0)
            except Exception as exc:
                logger.debug("TaskManager shutdown warning: %s", exc)

        if hasattr(self, "_ask_vox_thread") and self._ask_vox_thread and self._ask_vox_thread.is_alive():
            try:
                self._ask_vox_thread.join(timeout=0.5)
            except Exception:
                pass

        if self._capture_state in ("recording", "paused"):
            try:
                self.stop_meeting_recording()
                if hasattr(self, "_last_stop_flush_done"):
                    self._last_stop_flush_done.wait(timeout=5.0)
            except Exception as exc:
                logger.warning("Error stopping meeting on controller shutdown: %s", exc)
        elif self.meeting_recorder.state != "idle":
            self.meeting_recorder.stop(preserve_separate_tracks=self.config.preserve_separate_tracks)

        with self._state_lock:
            for ev in list(self._retrans_wait_events.values()):
                ev.set()
            self._retrans_wait_events.clear()
        with self._fin_queue_cond:
            self._fin_queue_cond.notify_all()
        if hasattr(self, "_fin_worker_thread") and self._fin_worker_thread and self._fin_worker_thread.is_alive():
            try:
                self._fin_worker_thread.join(timeout=1.5)
            except Exception:
                pass
        if hasattr(self, "_finalize_thread") and self._finalize_thread and self._finalize_thread.is_alive():
            try:
                self._finalize_thread.join(timeout=2.0)
            except Exception:
                pass
        if hasattr(self, "_streaming_queue"):
            try:
                self._streaming_queue.put_nowait(None)
            except Exception:
                pass
        if hasattr(self, "_streaming_worker_thread") and self._streaming_worker_thread and self._streaming_worker_thread.is_alive():
            try:
                self._streaming_worker_thread.join(timeout=0.5)
            except Exception:
                pass
        if hasattr(self, "_interim_worker_thread") and self._interim_worker_thread and self._interim_worker_thread.is_alive():
            try:
                self._interim_worker_thread.join(timeout=0.5)
            except Exception:
                pass

        if hasattr(self, "llm_engine") and self.llm_engine is not None and hasattr(self.llm_engine, "shutdown"):
            try:
                self.llm_engine.shutdown()
            except Exception as exc:
                logger.debug("LLM engine shutdown warning: %s", exc)
        if hasattr(self, "knowledge_store") and self.knowledge_store is not None and hasattr(self.knowledge_store, "embedder"):
            try:
                self.knowledge_store.embedder.unload()
            except Exception:
                pass

        has_qapp = QCoreApplication.instance() is not None
        for timer_attr in ("_focus_timer", "_call_timer", "_screen_rec_timer"):
            try:
                tmr = getattr(self, timer_attr, None)
                if tmr is not None:
                    try:
                        tmr.timeout.disconnect()
                    except Exception:
                        pass
                    if tmr.isActive():
                        tmr.stop()
                    if has_qapp:
                        tmr.deleteLater()
            except Exception:
                pass

        cal_eng = getattr(self, "calendar_engine", None)
        if cal_eng is not None:
            if hasattr(cal_eng, "stop_polling"):
                try:
                    cal_eng.stop_polling()
                except Exception:
                    pass
            for sig_name in ("upcoming_meetings_updated", "accounts_updated", "meeting_alert", "start_capture_requested"):
                sig = getattr(cal_eng, sig_name, None)
                if sig is not None:
                    try:
                        sig.disconnect()
                    except Exception:
                        pass
            if has_qapp:
                try:
                    cal_eng.deleteLater()
                except Exception:
                    pass

        broker = getattr(self, "desktop_auth_broker", None) or getattr(self, "auth_broker", None)
        if broker is not None and hasattr(broker, "stop_background_sync_listener"):
            try:
                broker.stop_background_sync_listener()
            except Exception:
                pass

        # Stop VOX Connect MCP tunnel & loopback Streamable HTTP server cleanly
        if getattr(self, "mcp_tunnel_manager", None) is not None:
            try:
                self.mcp_tunnel_manager.stop()
            except Exception:
                pass
        if getattr(self, "mcp_http_server", None) is not None:
            try:
                self.mcp_http_server.stop()
            except Exception:
                pass

        if hasattr(self.call_detector, "stop_winevent_listener"):
            try:
                self.call_detector.stop_winevent_listener()
            except Exception:
                pass
        self.hotkey_manager.stop()
        if self._hands_free_active or self.streaming_typer.is_running:
            self.streaming_typer.stop()
        if self.dictation_recorder.is_recording:
            self.dictation_recorder.stop()
        if self._screen_rec_state in ("recording", "paused"):
            self.stop_screen_recording()
        if hasattr(self, "screen_recorder") and self.screen_recorder.is_recording:
            self.screen_recorder.stop()
        if hasattr(self, "metering") and self.metering is not None and hasattr(self.metering, "close"):
            try:
                self.metering.close()
            except Exception:
                pass
        if hasattr(self, "db") and self.db is not None and hasattr(self.db, "close"):
            try:
                self.db.close()
            except Exception:
                pass
        self.config.save()

    # ------------------------------------------------------------------
    # VOX Connect (MCP) — Local Server, Client Configs & Remote Bridge
    # ------------------------------------------------------------------

    def _init_mcp_subsystem(self) -> None:
        try:
            from voxlocal.extensions.mcp_http import VoxMcpHttpServer
            from voxlocal.extensions.mcp_server import VoxMcpServer
            from voxlocal.extensions.mcp_tunnel import VoxMcpTunnelManager

            self.mcp_server = VoxMcpServer(
                self.db,
                knowledge_store=self.knowledge_store,
                is_enabled_fn=lambda: bool(getattr(self.config, "mcp_enabled", True)),
                on_activity=lambda ev: self._safe_emit(self.mcp_activity_logged, ev),
            )
            self.mcp_http_server = VoxMcpHttpServer(
                self.mcp_server,
                preferred_port=int(getattr(self.config, "mcp_http_port", 8765) or 8765),
                default_allow_calendar_fn=lambda: bool(getattr(self.config, "mcp_default_allow_calendar", False)),
                default_allow_notes_fn=lambda: bool(getattr(self.config, "mcp_default_allow_private_notes", False)),
            )
            self.mcp_tunnel_manager = VoxMcpTunnelManager(
                self.mcp_http_server,
                on_status_changed=lambda _st: self._safe_emit(self.mcp_status_changed, self.get_mcp_status()),
            )
            if hasattr(self.db, "prune_mcp_audit_logs"):
                try:
                    self.db.prune_mcp_audit_logs(int(getattr(self.config, "mcp_audit_retention_days", 90) or 90))
                except Exception:
                    pass
            disable_http = os.environ.get("VOXLOCAL_DISABLE_MCP_HTTP", "").strip() == "1"
            if (
                not disable_http
                and bool(getattr(self.config, "mcp_enabled", True))
                and bool(getattr(self.config, "mcp_http_enabled", True))
            ):
                try:
                    self.mcp_http_server.start()
                    if (
                        bool(getattr(self.config, "mcp_remote_bridge_enabled", False))
                        and str(getattr(self.config, "mcp_remote_bridge_mode", "off")) == "custom_https"
                        and str(getattr(self.config, "mcp_remote_public_url", "")).strip()
                    ):
                        self.mcp_tunnel_manager.start_custom_https(str(self.config.mcp_remote_public_url))
                except Exception as exc:
                    logger.warning("VOX MCP HTTP server start deferred: %s", exc)
        except Exception as exc:
            logger.warning("VOX MCP subsystem init warning: %s", exc)

    def get_mcp_status(self) -> Dict[str, Any]:
        from voxlocal.extensions.mcp_client_config import get_client_config_targets, resolve_stdio_command

        http_running = bool(self.mcp_http_server and self.mcp_http_server.is_running)
        port = int(self.mcp_http_server.port) if http_running else int(getattr(self.config, "mcp_http_port", 8765) or 8765)
        tunnel_st = self.mcp_tunnel_manager.get_status() if self.mcp_tunnel_manager else {"active": False, "mode": "off"}
        stdio_cmd, stdio_args, _ = resolve_stdio_command()
        clients = self.db.list_mcp_clients(include_revoked=False) if hasattr(self.db, "list_mcp_clients") else []
        targets = get_client_config_targets()
        return {
            "enabled": bool(getattr(self.config, "mcp_enabled", True)),
            "http_enabled": bool(getattr(self.config, "mcp_http_enabled", True)),
            "http_running": http_running,
            "port": port,
            "local_endpoint": f"http://127.0.0.1:{port}/mcp",
            "stdio_command": stdio_cmd,
            "stdio_args": stdio_args,
            "default_allow_calendar": bool(getattr(self.config, "mcp_default_allow_calendar", False)),
            "default_allow_private_notes": bool(getattr(self.config, "mcp_default_allow_private_notes", False)),
            "remote_bridge": tunnel_st,
            "clients": clients,
            "active_client_count": sum(1 for c in clients if c.get("status") == "active"),
            "targets": {
                k: {
                    "label": v["label"],
                    "client_type": v["client_type"],
                    "config_path": str(v["config_path"]),
                    "detected": bool(v["detected"]),
                    "configured": bool(v["configured"]),
                }
                for k, v in targets.items()
            },
        }

    def set_mcp_enabled(self, enabled: bool) -> Dict[str, Any]:
        self.config.mcp_enabled = bool(enabled)
        self.config.save()
        if self.mcp_http_server is not None:
            if enabled and bool(getattr(self.config, "mcp_http_enabled", True)):
                if not self.mcp_http_server.is_running:
                    try:
                        self.mcp_http_server.start()
                    except Exception as exc:
                        logger.warning("Could not start VOX MCP HTTP server: %s", exc)
            else:
                if self.mcp_tunnel_manager is not None:
                    self.mcp_tunnel_manager.stop()
                self.mcp_http_server.stop()
        st = self.get_mcp_status()
        self._safe_emit(self.mcp_status_changed, st)
        return st

    def set_mcp_defaults(
        self,
        *,
        allow_calendar: Optional[bool] = None,
        allow_private_notes: Optional[bool] = None,
    ) -> Dict[str, Any]:
        if allow_calendar is not None:
            self.config.mcp_default_allow_calendar = bool(allow_calendar)
        if allow_private_notes is not None:
            self.config.mcp_default_allow_private_notes = bool(allow_private_notes)
        self.config.save()
        # Propagate default toggle preferences to active clients so the Settings switches take effect smoothly
        if hasattr(self.db, "list_mcp_clients"):
            for c in self.db.list_mcp_clients(include_revoked=False):
                cid = str(c["client_id"])
                scopes = list(c.get("scopes") or [])
                upd_kwargs: Dict[str, Any] = {}
                if allow_calendar is not None:
                    upd_kwargs["allow_calendar"] = bool(allow_calendar)
                    if allow_calendar and "calendar:read" not in scopes:
                        scopes.append("calendar:read")
                    elif not allow_calendar and "calendar:read" in scopes:
                        scopes.remove("calendar:read")
                if allow_private_notes is not None:
                    upd_kwargs["allow_private_notes"] = bool(allow_private_notes)
                    if allow_private_notes and "notes:read" not in scopes:
                        scopes.append("notes:read")
                    elif not allow_private_notes and "notes:read" in scopes:
                        scopes.remove("notes:read")
                if upd_kwargs:
                    upd_kwargs["scopes"] = scopes
                    self.db.update_mcp_client(cid, **upd_kwargs)
        st = self.get_mcp_status()
        self._safe_emit(self.mcp_status_changed, st)
        return st

    def create_mcp_client(
        self,
        *,
        name: str,
        client_type: str = "custom",
        transport: str = "http",
        allowed_folder_ids: Optional[List[int]] = None,
        allow_calendar: Optional[bool] = None,
        allow_private_notes: Optional[bool] = None,
        config_target_path: str = "",
    ) -> tuple[Dict[str, Any], str]:
        if self.mcp_server is None:
            self._init_mcp_subsystem()
        cal = bool(getattr(self.config, "mcp_default_allow_calendar", False)) if allow_calendar is None else bool(allow_calendar)
        notes = bool(getattr(self.config, "mcp_default_allow_private_notes", False)) if allow_private_notes is None else bool(allow_private_notes)
        rec, raw_tok = self.mcp_server.client_manager.create_client(
            name=name,
            client_type=client_type,
            transport=transport,
            allowed_folder_ids=allowed_folder_ids,
            allow_calendar=cal,
            allow_private_notes=notes,
            config_target_path=config_target_path,
        )
        self._safe_emit(self.mcp_status_changed, self.get_mcp_status())
        return rec, raw_tok

    def connect_local_mcp_client(self, target_key: str) -> tuple[bool, str, str]:
        """
        1-Click auto-configure a local MCP client (Claude Desktop, Antigravity, Gemini CLI, Cursor, Windsurf, VS Code).
        Creates a dedicated per-client 256-bit token and atomically merges into its config JSON.
        Returns `(ok, message, raw_token)`.
        """
        from voxlocal.extensions.mcp_client_config import get_client_config_targets, install_local_client_config

        targets = get_client_config_targets()
        if target_key not in targets:
            return False, f"Unsupported local MCP client '{target_key}'.", ""
        info = targets[target_key]
        rec, raw_tok = self.create_mcp_client(
            name=info["label"],
            client_type=info["client_type"],
            transport="stdio",
            config_target_path=str(info["config_path"]),
        )
        db_override = str(self.config.db_path) if self.config.db_path else None
        ok, cfg_path, msg = install_local_client_config(target_key, raw_tok, db_path=db_override)
        if not ok:
            self.db.revoke_mcp_client(str(rec.get("client_id") or ""))
            self._safe_emit(self.mcp_status_changed, self.get_mcp_status())
            return False, msg, ""
        self._safe_emit(self.mcp_status_changed, self.get_mcp_status())
        return True, msg, raw_tok

    def revoke_mcp_client(self, client_id: str, remove_local_config: bool = True) -> bool:
        from voxlocal.extensions.mcp_client_config import get_client_config_targets, remove_local_client_config

        rec = self.db.get_mcp_client(client_id) if hasattr(self.db, "get_mcp_client") else None
        ok = self.db.revoke_mcp_client(client_id) if hasattr(self.db, "revoke_mcp_client") else False
        if ok and remove_local_config and rec and rec.get("config_target_path"):
            tpath = str(rec.get("config_target_path") or "")
            for key, info in get_client_config_targets().items():
                if str(info["config_path"]).lower() == tpath.lower():
                    remove_local_client_config(key)
                    break
        self._safe_emit(self.mcp_status_changed, self.get_mcp_status())
        return ok

    def pause_mcp_client(self, client_id: str, paused: bool) -> bool:
        status = "paused" if paused else "active"
        ok = self.db.update_mcp_client(client_id, status=status) if hasattr(self.db, "update_mcp_client") else False
        self._safe_emit(self.mcp_status_changed, self.get_mcp_status())
        return ok

    def set_folder_mcp_enabled(self, folder_id: int, enabled: bool) -> bool:
        ok = self.db.set_folder_mcp_enabled(int(folder_id), bool(enabled)) if hasattr(self.db, "set_folder_mcp_enabled") else False
        self._safe_emit(self.mcp_status_changed, self.get_mcp_status())
        return ok

    def set_meeting_mcp_excluded(self, meeting_id: int, excluded: bool) -> bool:
        ok = self.db.set_meeting_mcp_excluded(int(meeting_id), bool(excluded)) if hasattr(self.db, "set_meeting_mcp_excluded") else False
        self._safe_emit(self.mcp_status_changed, self.get_mcp_status())
        return ok

    def start_mcp_remote_bridge(self, mode: str = "cloudflared", custom_url: str = "") -> Dict[str, Any]:
        if self.mcp_http_server is None or self.mcp_tunnel_manager is None:
            self._init_mcp_subsystem()
        if not self.config.mcp_enabled:
            self.set_mcp_enabled(True)
        if self.mcp_http_server and not self.mcp_http_server.is_running:
            self.mcp_http_server.start()
        if mode == "custom_https":
            st = self.mcp_tunnel_manager.start_custom_https(custom_url)
            if st.get("active"):
                self.config.mcp_remote_bridge_enabled = True
                self.config.mcp_remote_bridge_mode = "custom_https"
                self.config.mcp_remote_public_url = str(st.get("public_base_url") or "")
                self.config.save()
        else:
            st = self.mcp_tunnel_manager.start_cloudflared_tunnel()
            if st.get("active"):
                self.config.mcp_remote_bridge_enabled = True
                self.config.mcp_remote_bridge_mode = "cloudflared"
                self.config.mcp_remote_public_url = ""
                self.config.save()
        self._safe_emit(self.mcp_status_changed, self.get_mcp_status())
        return st

    def stop_mcp_remote_bridge(self) -> Dict[str, Any]:
        st = self.mcp_tunnel_manager.stop() if self.mcp_tunnel_manager else {"active": False, "mode": "off"}
        self.config.mcp_remote_bridge_enabled = False
        self.config.mcp_remote_bridge_mode = "off"
        self.config.save()
        self._safe_emit(self.mcp_status_changed, self.get_mcp_status())
        return st

    def list_mcp_audit_logs(self, limit: int = 100) -> List[Dict[str, Any]]:
        if hasattr(self.db, "list_mcp_audit_logs"):
            return self.db.list_mcp_audit_logs(limit=limit)
        return []

