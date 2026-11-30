"""
Regression tests for VOX v2.4.2 audit bug fixes:
1. Follow-up email prefers clean brief_summary/detailed_summary and never leaks MoM metadata.
2. Markdown/TXT/HTML exporters suppress legacy MoM dump when structured brief/detailed summaries exist.
3. Runtime LLM device switching updates preference and bounces mismatched running server.
4. Post-update startup check cleans up .update_backup from target_exe install dir.
5. First-run health check detects Vulkan acceleration independently of PyTorch CUDA and onboarding formats friendly labels.
6. AppConfig.load enforces retired legacy v1 flags off.
"""

from __future__ import annotations

import json
import sys
import tempfile
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

ROOT_DIR = Path(__file__).resolve().parent.parent
SRC_DIR = ROOT_DIR / "src"
if str(SRC_DIR) not in sys.path:
    sys.path.insert(0, str(SRC_DIR))

from PyQt6.QtWidgets import QApplication

from voxlocal import __version__
from voxlocal.core.config import AppConfig
from voxlocal.core.first_run_health import run_first_run_health_check
from voxlocal.core.hardware import HardwareProfile
from voxlocal.engine.llama_server_engine import LlamaServerManager
from voxlocal.engine.llm_engine import LocalLLMEngine
from voxlocal.engine.meeting_intelligence import MeetingIntelligenceEngine, MeetingMinutesPipeline
from voxlocal.storage.exporter import TranscriptExporter
from voxlocal.ui.main_window import MainWindow
from voxlocal.ui.onboarding_wizard import VoxOnboardingWizard


LEGACY_MOM_DUMP = (
    "📋 MINUTES OF MEETING (MoM)\n"
    "============================================================\n\n"
    "1. MEETING DETAILS\n"
    "------------------------------------------------------------\n"
    "• Meeting Title: Daily Scrum - PLM North America\n"
    "• Platform / Surface: Microsoft Teams (Call-Only Isolation)\n"
    "• Session ID: auto_session\n\n"
    "2. EXECUTIVE SUMMARY\n"
    "------------------------------------------------------------\n"
    "Legacy summary fallback paragraph describing PLM ticket review and action alignment."
)


def _ensure_qapp():
    return QApplication.instance() or QApplication([])


def test_follow_up_email_prefers_brief_and_never_leaks_metadata():
    meeting_data = {
        "title": "Daily Scrum - PLM North America",
        "created_at": "2026-11-30 19:33:06",
        "brief_summary": "The team aligned on daily unassigned ticket bucket checks and assigned follow-ups for American Tall.",
        "detailed_summary": "Detailed paragraph explaining workflow changes and ticket closure dates.",
        "summary": LEGACY_MOM_DUMP,
        "decisions": [{"decision": "Check unassigned bucket daily", "rationale": "Avoid stale tickets"}],
        "action_items": [{"description": "Follow up with Lacey", "owner": "Speaker 1", "due_date": "2026-11-30"}],
    }
    mmp = MeetingMinutesPipeline()
    mmp.db = None
    for cls_obj in (MeetingIntelligenceEngine(db=None), mmp):
        res = cls_obj.generate_follow_up_email(meeting_data=meeting_data)
        assert "The team aligned on daily unassigned ticket bucket checks" in res["summary"]
        assert "Meeting Title:" not in res["summary"]
        assert "Platform / Surface:" not in res["summary"]
        assert "MINUTES OF MEETING" not in res["summary"]

        # Legacy meeting without brief_summary should still extract section 2 prose, not section 1 metadata
        legacy_only = dict(meeting_data, brief_summary="", detailed_summary="")
        res_leg = cls_obj.generate_follow_up_email(meeting_data=legacy_only)
        assert "Legacy summary fallback paragraph" in res_leg["summary"]
        assert "Meeting Title:" not in res_leg["summary"]


def test_exporters_suppress_legacy_mom_dump_when_structured_summaries_exist():
    meeting = {
        "title": "Daily Scrum - PLM North America",
        "created_at": "2026-11-30 19:33:06",
        "duration_sec": 720.0,
        "brief_summary": "Clean brief recap for stakeholders.",
        "detailed_summary": "Clean detailed recap covering engineering and deployment milestones.",
        "summary": LEGACY_MOM_DUMP,
        "segments": [{"start_time": 1.0, "end_time": 5.0, "speaker": "Speaker 1", "text": "Hello team."}],
    }
    md_out = TranscriptExporter.to_markdown(meeting)
    txt_out = TranscriptExporter.to_txt(meeting)
    html_out = TranscriptExporter.to_html(meeting)

    assert "Clean brief recap for stakeholders." in md_out
    assert "Clean detailed recap covering engineering" in md_out
    assert "MINUTES OF MEETING (MoM)" not in md_out
    assert "MINUTES OF MEETING (MoM)" not in txt_out
    assert "Clean brief recap for stakeholders." in html_out
    assert "MINUTES OF MEETING (MoM)" not in html_out

    # Backward compatibility: legacy-only meeting preserves its summary
    legacy_only = dict(meeting, brief_summary="", detailed_summary="")
    assert "MINUTES OF MEETING (MoM)" in TranscriptExporter.to_markdown(legacy_only)


def test_runtime_llm_device_switching_restarts_mismatched_server():
    with tempfile.TemporaryDirectory() as td:
        fake_gguf = Path(td) / "Qwen3.5-4B-Q4_K_M.gguf"
        fake_gguf.write_bytes(b"GGUF")
        eng = LocalLLMEngine(model_dir=fake_gguf, device="auto")
        srv: LlamaServerManager = eng._server
        srv._proc = MagicMock()
        srv._proc.poll.return_value = None
        srv._active_device = "vulkan_gpu"

        with patch.object(srv, "stop", wraps=srv.stop) as stop_spy:
            eng.set_preferred_device("cpu")
            assert srv.requested_device == "cpu"
            assert eng.requested_device == "cpu"
            assert stop_spy.call_count == 1

        srv._proc = MagicMock()
        srv._proc.poll.return_value = None
        srv._active_device = "cpu"
        with patch.object(srv, "stop", wraps=srv.stop) as stop_spy2:
            eng.set_preferred_device("vulkan")
            assert srv.requested_device == "vulkan"
            assert stop_spy2.call_count == 1


def test_post_update_status_cleans_up_install_dir_backup():
    _ensure_qapp()
    with tempfile.TemporaryDirectory() as td:
        td_p = Path(td)
        install_dir = td_p / "ProgramsVOX"
        data_dir = td_p / "LocalAppDataVOX" / "data"
        install_dir.mkdir(parents=True)
        backup_dir = install_dir / ".update_backup"
        backup_dir.mkdir(parents=True)
        (backup_dir / "old.dll").write_text("old", encoding="utf-8")

        target_exe = install_dir / "VoxLocal.exe"
        target_exe.write_text("exe", encoding="utf-8")

        logs_dir = data_dir / "logs"
        logs_dir.mkdir(parents=True)
        status_p = logs_dir / "update_status.json"
        status_p.write_text(
            json.dumps(
                {
                    "status": "pending_startup_verify",
                    "from_version": "2.4.1",
                    "to_version": str(__version__),
                    "target_exe": str(target_exe),
                }
            ),
            encoding="utf-8",
        )

        fake_self = SimpleNamespace(
            controller=SimpleNamespace(config=SimpleNamespace(logs_dir=str(logs_dir), storage_dir=str(data_dir))),
            show_toast=MagicMock(),
        )
        MainWindow._check_post_update_status(fake_self)
        assert not backup_dir.exists()
        updated = json.loads(status_p.read_text(encoding="utf-8"))
        assert updated["status"] == "verified_success"
        fake_self.show_toast.assert_called_once()


def test_health_check_vulkan_without_cuda_and_friendly_onboarding_labels():
    _ensure_qapp()
    fake_hw = HardwareProfile(
        os_name="Windows 11",
        os_version="10.0",
        os_build="26100",
        is_64bit=True,
        cpu_name="Test CPU",
        cpu_cores=6,
        cpu_threads=12,
        ram_total_gb=16.0,
        ram_avail_gb=8.0,
        gpu_name="NVIDIA GeForce GTX 1650",
        gpu_type="NVIDIA CUDA Acceleration",
        gpu_vram_gb=4.0,
        cuda_available=False,
        cuda_device_count=0,
        disk_free_gb=50.0,
        corporate_tier="Tier 2",
        adaptive_cpu_threads=6,
        recommended_whisper_model="small",
        is_minimum_met=True,
        is_recommended_met=True,
    )
    with tempfile.TemporaryDirectory() as td, \
         patch("voxlocal.core.first_run_health.HardwareProfiler.get_profile", return_value=fake_hw), \
         patch("voxlocal.core.first_run_health.resolve_llama_server_bin", return_value=(Path(td) / "llama-server.exe", "vulkan")), \
         patch("voxlocal.engine.llama_server_engine.LlamaServerManager._get_free_vram_mb", return_value=3200):
        cfg = AppConfig(models_dir=td)
        rep = run_first_run_health_check(config=cfg, verify_hashes=False)
        assert rep["features"]["vulkan_acceleration_available"] is True

        # Check friendly label mapping in VoxOnboardingWizard
        fake_wiz = SimpleNamespace(
            controller=SimpleNamespace(config=cfg),
            lbl_readiness_title=MagicMock(),
            lbl_readiness_items=MagicMock(),
        )
        with patch("voxlocal.core.first_run_health.run_first_run_health_check", return_value=rep):
            VoxOnboardingWizard._refresh_first_run_readiness(fake_wiz)
        title_arg = fake_wiz.lbl_readiness_title.setText.call_args[0][0]
        assert "Meeting Transcription" in title_arg
        assert "meeting_asr" not in title_arg


def test_app_config_load_disables_retired_v1_flags():
    with tempfile.TemporaryDirectory() as td:
        cfg_p = Path(td) / "config.json"
        cfg_p.write_text(
            json.dumps(
                {
                    "llm_model": "Llama-3.2-1B-Instruct-ct2-int8",
                    "enable_hf_asr_rc": True,
                    "enable_phase2_asr_pipeline": True,
                    "selective_second_pass_enabled": True,
                    "post_call_adaptive_english_parakeet": True,
                }
            ),
            encoding="utf-8",
        )
        with patch.dict("os.environ", {"VOXLOCAL_CONFIG_PATH": str(cfg_p)}):
            cfg = AppConfig.load()
        assert cfg.llm_model == "Qwen3.5-4B-Q4_K_M.gguf"
        assert cfg.enable_hf_asr_rc is False
        assert cfg.enable_phase2_asr_pipeline is False
        assert cfg.selective_second_pass_enabled is False
        assert cfg.post_call_adaptive_english_parakeet is False
