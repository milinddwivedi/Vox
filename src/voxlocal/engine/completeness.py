"""
Phase 3D — Transcript Completeness, Silence-Hallucination & Uncertainty Auditing Engine.

Provides measurable, sample-accurate verification that:
- Original WAV tracks remain intact and match recorded durations.
- Every present audio track (`mic`, `system`, or `mixed`) was processed through its final sample.
- No partial 70%/90% run is falsely marked as `completed`.
- Uncovered speech spans, possible silence hallucinations, and uncertain segments are visible.
"""

from __future__ import annotations

import re
import wave
from datetime import datetime, timedelta, timezone
import re
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

import numpy as np

from voxlocal.audio.devices import TARGET_SAMPLE_RATE
from voxlocal.engine.transcriber import load_wav_as_16k_f32

_SUSPICIOUS_SCRIPT_RE = re.compile(
    r"[\u4E00-\u9FFF\u3400-\u4DBF\u3040-\u30FF\uAC00-\uD7AF\u0400-\u04FF\u0600-\u06FF\u0590-\u05FF\u0E00-\u0E7F\u0980-\u0DFF\ufffd]"
)


def _has_repetition_loop(text: str) -> bool:
    """Detect repetitive decoder loops (low unique-word ratio or repeated 3-grams)."""
    words = [w.lower() for w in re.findall(r"[\w\u0900-\u097F']+", text or "")]
    if len(words) >= 8:
        uniq_ratio = len(set(words)) / float(len(words))
        if uniq_ratio < 0.42:
            return True
    if len(words) >= 9:
        trigram_counts: Dict[Tuple[str, str, str], int] = {}
        for idx in range(len(words) - 2):
            tg = (words[idx], words[idx + 1], words[idx + 2])
            trigram_counts[tg] = trigram_counts.get(tg, 0) + 1
            if trigram_counts[tg] >= 3:
                return True
    return False


def evaluate_segment_uncertainty(
    raw_text: str = "",
    text: str = "",
    raw_model_score: Optional[float] = None,
    no_speech_prob: Optional[float] = None,
    confidence: Optional[float] = None,
    has_overlap: bool = False,
    low_score_threshold: float = 0.45,
) -> Tuple[bool, List[str]]:
    """
    Honest, multi-signal segment uncertainty evaluation.
    Uses raw Whisper log-probability when available (never pretending exp(logprob)
    is a calibrated probability), falling back to uncalibrated confidence only
    when `raw_model_score` is absent.
    """
    reasons: List[str] = []
    raw_str = str(raw_text or "")
    txt_str = str(text or "")

    if raw_model_score is not None:
        try:
            if float(raw_model_score) < -0.80:
                reasons.append("low_raw_model_score")
        except (TypeError, ValueError):
            pass
    elif confidence is not None:
        try:
            if float(confidence) < float(low_score_threshold):
                reasons.append("low_uncalibrated_confidence")
        except (TypeError, ValueError):
            pass

    if no_speech_prob is not None:
        try:
            if float(no_speech_prob) >= 0.55:
                reasons.append("high_no_speech_prob")
        except (TypeError, ValueError):
            pass

    if "\ufffd" in raw_str or "[?" in txt_str:
        reasons.append("encoding_or_marker_artifact")

    if _SUSPICIOUS_SCRIPT_RE.search(raw_str) or _SUSPICIOUS_SCRIPT_RE.search(txt_str):
        reasons.append("unexpected_script")

    if _has_repetition_loop(txt_str) or _has_repetition_loop(raw_str):
        reasons.append("repetition_collapse")

    if has_overlap:
        reasons.append("cross_track_overlap")

    return bool(reasons), reasons


def inspect_wav_integrity(wav_path: Optional[str | Path]) -> Dict[str, Any]:
    """Inspect a WAV file read-only for sample rate, channels, sample count, and duration."""
    if not wav_path:
        return {"exists": False, "path": "", "total_samples": 0, "duration_sec": 0.0, "sample_rate": 0, "channels": 0}
    p = Path(wav_path)
    if not p.exists() or not p.is_file():
        return {"exists": False, "path": str(p), "total_samples": 0, "duration_sec": 0.0, "sample_rate": 0, "channels": 0}
    try:
        with wave.open(str(p), "rb") as wf:
            rate = int(wf.getframerate())
            channels = int(wf.getnchannels())
            width = int(wf.getsampwidth())
            frames = int(wf.getnframes())
        dur = (float(frames) / float(rate)) if rate > 0 else 0.0
        return {
            "exists": True,
            "path": str(p),
            "sample_rate": rate,
            "channels": channels,
            "sample_width_bytes": width,
            "total_samples": frames,
            "duration_sec": round(dur, 3),
            "error": "",
        }
    except Exception as exc:
        err_msg = f"{type(exc).__name__}: {exc}" if str(exc) else type(exc).__name__
        return {
            "exists": True,
            "path": str(p),
            "sample_rate": 0,
            "channels": 0,
            "sample_width_bytes": 0,
            "total_samples": 0,
            "duration_sec": 0.0,
            "error": err_msg,
        }


def detect_speech_regions(
    audio_16k: np.ndarray,
    *,
    rms_thresh: float = 0.0025,
    frame_sec: float = 0.25,
    min_region_sec: float = 0.45,
    merge_gap_sec: float = 0.50,
) -> List[Tuple[float, float]]:
    """Detect speech-energy intervals `[start_sec, end_sec]` via RMS energy framing."""
    if audio_16k is None or audio_16k.size == 0:
        return []
    frame_len = max(1, int(frame_sec * TARGET_SAMPLE_RATE))
    raw_spans: List[Tuple[float, float]] = []
    pos = 0
    while pos < audio_16k.size:
        end = min(audio_16k.size, pos + frame_len)
        sl = audio_16k[pos:end]
        rms = float(np.sqrt(np.mean(np.square(sl)))) if sl.size else 0.0
        if rms >= rms_thresh:
            s_t = float(pos) / float(TARGET_SAMPLE_RATE)
            e_t = float(end) / float(TARGET_SAMPLE_RATE)
            if raw_spans and (s_t - raw_spans[-1][1]) <= merge_gap_sec:
                raw_spans[-1] = (raw_spans[-1][0], e_t)
            else:
                raw_spans.append((s_t, e_t))
        pos = end
    return [(round(s, 2), round(e, 2)) for s, e in raw_spans if (e - s) >= min_region_sec]


def find_speech_regions_without_words(
    speech_regions: List[Tuple[float, float]],
    segments: List[Dict[str, Any]],
    *,
    track: str,
    min_uncovered_sec: float = 1.5,
) -> List[Dict[str, Any]]:
    """Identify speech regions on `track` that have zero overlapping recognized words."""
    track_segs = [
        s
        for s in segments
        if str(s.get("source_track") or "").lower() == track.lower() and str(s.get("text") or "").strip()
    ]
    missing: List[Dict[str, Any]] = []
    for r_s, r_e in speech_regions:
        if (r_e - r_s) < min_uncovered_sec:
            continue
        covered = 0.0
        for seg in track_segs:
            s_s = float(seg.get("start_time", seg.get("start", 0.0)))
            s_e = float(seg.get("end_time", seg.get("end", s_s)))
            ov = min(r_e, s_e) - max(r_s, s_s)
            if ov > 0:
                covered += ov
        if covered < min(0.35, 0.2 * (r_e - r_s)):
            missing.append(
                {
                    "track": track,
                    "start_time": round(r_s, 2),
                    "end_time": round(r_e, 2),
                    "duration_sec": round(r_e - r_s, 2),
                }
            )
    return missing


def detect_possible_silence_hallucinations(
    segments: List[Dict[str, Any]],
    *,
    mic_audio_16k: Optional[np.ndarray] = None,
    sys_audio_16k: Optional[np.ndarray] = None,
    mixed_audio_16k: Optional[np.ndarray] = None,
    mic_rms_thresh: float = 0.0020,
    sys_rms_thresh: float = 0.0007,
) -> List[Dict[str, Any]]:
    """Flag transcript segments whose corresponding track audio slice is effectively silent."""
    flagged: List[Dict[str, Any]] = []
    for idx, seg in enumerate(segments):
        txt = str(seg.get("text") or "").strip()
        if not txt:
            continue
        trk = str(seg.get("source_track") or "").lower()
        if trk == "mic":
            aud = mic_audio_16k
        elif trk == "system":
            aud = sys_audio_16k
        else:
            aud = mixed_audio_16k if (mixed_audio_16k is not None and mixed_audio_16k.size > 0) else (
                sys_audio_16k if (sys_audio_16k is not None and sys_audio_16k.size > 0) else mic_audio_16k
            )
        thresh = mic_rms_thresh if trk == "mic" else sys_rms_thresh
        if aud is None or aud.size == 0:
            continue
        s_t = max(0.0, float(seg.get("start_time", seg.get("start", 0.0))))
        e_t = max(s_t + 0.1, float(seg.get("end_time", seg.get("end", s_t))))
        s_i = min(aud.size, int(s_t * TARGET_SAMPLE_RATE))
        e_i = min(aud.size, int(e_t * TARGET_SAMPLE_RATE))
        if e_i <= s_i:
            continue
        sl = aud[s_i:e_i]
        rms = float(np.sqrt(np.mean(np.square(sl)))) if sl.size else 0.0
        peak = float(np.max(np.abs(sl))) if sl.size else 0.0
        if rms < thresh and peak < (thresh * 4.0):
            flagged.append(
                {
                    "segment_index": int(seg.get("segment_index", idx)),
                    "track": trk,
                    "start_time": round(s_t, 2),
                    "end_time": round(e_t, 2),
                    "rms": round(rms, 6),
                    "text": txt[:140],
                }
            )
    return flagged


def mark_uncertain_segments(
    segments: List[Dict[str, Any]],
    *,
    silence_hallucinations: Optional[List[Dict[str, Any]]] = None,
    low_score_threshold: float = 0.45,
) -> List[Dict[str, Any]]:
    """
    Annotate segments with explicit `is_uncertain` and `uncertainty_reasons` flags
    without inventing missing speech or dropping segments.
    """
    sil_keys = {
        (round(float(item["start_time"]), 2), round(float(item["end_time"]), 2), str(item["track"]))
        for item in (silence_hallucinations or [])
    }
    ordered = sorted(
        (dict(s) for s in segments),
        key=lambda x: (float(x.get("start_time", x.get("start", 0.0))), float(x.get("end_time", x.get("end", 0.0)))),
    )

    for i, seg in enumerate(ordered):
        reasons = list(seg.get("uncertainty_reasons") or [])
        txt = str(seg.get("text") or "").strip()
        raw_txt = str(seg.get("raw_text") or txt).strip()
        s_t = float(seg.get("start_time", seg.get("start", 0.0)))
        e_t = float(seg.get("end_time", seg.get("end", s_t)))
        trk = str(seg.get("source_track") or "").lower()

        has_overlap = False
        # Cross-track simultaneous overlap detection (mic vs system overlap >= 0.6s)
        for j in range(max(0, i - 4), min(len(ordered), i + 5)):
            if i == j:
                continue
            other = ordered[j]
            o_trk = str(other.get("source_track") or "").lower()
            if o_trk and trk and o_trk != trk:
                o_s = float(other.get("start_time", other.get("start", 0.0)))
                o_e = float(other.get("end_time", other.get("end", o_s)))
                if (min(e_t, o_e) - max(s_t, o_s)) >= 0.60:
                    has_overlap = True
                    break

        _, eval_reasons = evaluate_segment_uncertainty(
            raw_text=raw_txt,
            text=txt,
            raw_model_score=seg.get("raw_model_score"),
            no_speech_prob=seg.get("no_speech_prob"),
            confidence=seg.get("confidence"),
            has_overlap=has_overlap,
            low_score_threshold=low_score_threshold,
        )
        for r in eval_reasons:
            if r not in reasons:
                reasons.append(r)

        if (round(s_t, 2), round(e_t, 2), trk) in sil_keys:
            if "possible_silence_hallucination" not in reasons:
                reasons.append("possible_silence_hallucination")

        seg["confidence_calibrated"] = False
        seg["uncertainty_reasons"] = reasons
        seg["is_uncertain"] = bool(seg.get("is_uncertain")) or bool(reasons)
    return ordered


_MIDSTREAM_OPENING_RE = re.compile(
    r"\b(?:"
    r"i\s+have\s+to\s+go|got\s+to\s+(?:go|hop|run)|gotta\s+(?:go|hop|run)|"
    r"thanks?,?\s+[A-Z][a-z]+[\.,!]?\s*(?:take\s+care|bye)|"
    r"bye[\s\-]+bye|please\s+reach\s+out\s+to\s+me|"
    r"as\s+i\s+was\s+saying|picking\s+up\s+(?:where|from)|"
    r"where\s+were\s+we|sorry\s+(?:i'?m|we'?re)\s+late|"
    r"already\s+(?:started|in\s+progress)|last\s+second\s+thing"
    r")\b",
    re.IGNORECASE,
)


def _parse_iso_to_utc(raw: Any, utc_offset_min: Optional[int] = None) -> Optional[datetime]:
    """Parse an ISO-8601 or SQLite 'YYYY-MM-DD HH:MM:SS' timestamp cleanly to UTC."""
    s = str(raw or "").strip()
    if not s:
        return None
    try:
        if s.endswith("Z"):
            s = s[:-1] + "+00:00"
        dt = datetime.fromisoformat(s.replace(" ", "T", 1))
        if dt.tzinfo is not None:
            return dt.astimezone(timezone.utc)
        if utc_offset_min is not None:
            tz = timezone(timedelta(minutes=int(utc_offset_min)))
            return dt.replace(tzinfo=tz).astimezone(timezone.utc)
        return dt.astimezone().astimezone(timezone.utc)
    except Exception:
        return None


def _fmt_gap_human(seconds: float) -> str:
    sec = max(0, int(round(seconds)))
    if sec < 60:
        return f"{sec}s"
    mins, rem = divmod(sec, 60)
    if mins < 60:
        return f"{mins}m {rem}s" if rem >= 10 else f"{mins} min"
    hrs, mins = divmod(mins, 60)
    return f"{hrs}h {mins}m" if mins else f"{hrs}h"


def _fmt_dur_hms(seconds: float) -> str:
    sec = max(0, int(round(seconds)))
    h, rem = divmod(sec, 3600)
    m, s = divmod(rem, 60)
    return f"{h:d}:{m:02d}:{s:02d}" if h else f"{m:02d}:{s:02d}"


def compute_recording_coverage(
    *,
    scheduled_start_at: str = "",
    scheduled_end_at: str = "",
    meeting_detected_at: str = "",
    recording_started_at: str = "",
    recording_ended_at: str = "",
    created_at: str = "",
    ended_at: str = "",
    duration_sec: float = 0.0,
    paused_sec: float = 0.0,
    utc_offset_min: Optional[int] = None,
    segments: Optional[List[Dict[str, Any]]] = None,
    transcript_status: str = "completed",
) -> Dict[str, Any]:
    """
    Deterministically distinguish Scheduled/Detected Meeting Start from Actual Recording Start
    and compute honest Recording Coverage metadata (NEVER fabricating unrecorded speech).
    """
    sched_start = _parse_iso_to_utc(scheduled_start_at, utc_offset_min)
    sched_end = _parse_iso_to_utc(scheduled_end_at, utc_offset_min)
    det_start = _parse_iso_to_utc(meeting_detected_at, utc_offset_min)
    rec_start = _parse_iso_to_utc(recording_started_at, utc_offset_min) or _parse_iso_to_utc(created_at, utc_offset_min)
    rec_end = _parse_iso_to_utc(recording_ended_at, utc_offset_min) or _parse_iso_to_utc(ended_at, utc_offset_min)
    if rec_end is None and rec_start is not None and duration_sec > 0:
        rec_end = rec_start + timedelta(seconds=float(duration_sec) + max(0.0, float(paused_sec)))

    rec_dur = max(0.0, float(duration_sec or 0.0))
    p_sec = max(0.0, float(paused_sec or 0.0))

    # Late-start delta: prefer scheduled calendar start when valid and within reasonable ±2h window,
    # otherwise fall back to call-detector first-seen timestamp.
    late_start_sec = 0.0
    late_basis = ""
    if sched_start is not None and rec_start is not None:
        delta = (rec_start - sched_start).total_seconds()
        if 45.0 <= delta <= 7200.0:
            late_start_sec = round(delta, 1)
            late_basis = "scheduled_meeting_start"
    if late_start_sec <= 0.0 and det_start is not None and rec_start is not None:
        delta = (rec_start - det_start).total_seconds()
        if 45.0 <= delta <= 7200.0:
            late_start_sec = round(delta, 1)
            late_basis = "call_detected_start"

    early_stop_sec = 0.0
    if sched_end is not None and rec_end is not None:
        delta_end = (sched_end - rec_end).total_seconds()
        if 120.0 <= delta_end <= 7200.0:
            early_stop_sec = round(delta_end, 1)

    expected_sec = 0.0
    coverage_pct: Optional[float] = None
    if sched_start is not None and sched_end is not None and sched_end > sched_start:
        expected_sec = round((sched_end - sched_start).total_seconds(), 1)
        if expected_sec > 0 and rec_dur > 0:
            coverage_pct = round(min(100.0, (rec_dur / expected_sec) * 100.0), 1)

    # Midstream opening heuristic on the first 3 recorded segments (<= 45s)
    midstream_opening = False
    opening_cue = ""
    if segments:
        early_segs = [s for s in segments[:4] if float(s.get("start_time") or 0.0) <= 45.0]
        early_txt = " ".join(str(s.get("text") or "").strip() for s in early_segs)
        m_cue = _MIDSTREAM_OPENING_RE.search(early_txt)
        if m_cue:
            midstream_opening = True
            opening_cue = m_cue.group(0).strip()

    is_partial = False
    status = "full"
    notes: List[str] = []
    dur_str = _fmt_dur_hms(rec_dur) if rec_dur > 0 else ""

    if str(transcript_status or "").lower() in ("incomplete", "finalization_failed"):
        status = "interrupted"
        is_partial = True
        notes.append("Recording or transcription ended before full completion.")

    if late_start_sec >= 60.0:
        is_partial = True
        if status == "full":
            status = "late_start"
        ref_lbl = "scheduled meeting start" if late_basis == "scheduled_meeting_start" else "call detection"
        notes.append(
            f"Recording started {_fmt_gap_human(late_start_sec)} after the {ref_lbl}."
        )
    elif midstream_opening:
        is_partial = True
        if status == "full":
            status = "midstream_detected"
        notes.append(
            "Opening dialogue suggests the meeting was already underway when recording began."
        )

    if p_sec >= 30.0:
        is_partial = True
        if status == "full":
            status = "partial_paused"
        notes.append(f"Recording was paused for {_fmt_gap_human(p_sec)}.")

    if early_stop_sec >= 300.0 and coverage_pct is not None and coverage_pct < 85.0:
        is_partial = True
        if status == "full":
            status = "partial_early_stop"
        notes.append(f"Recording ended {_fmt_gap_human(early_stop_sec)} before the scheduled end time.")

    if is_partial:
        tail = (
            f"This summary covers only the recorded {dur_str} portion; discussion outside the recorded window was not captured."
            if dur_str
            else "This summary covers only the recorded portion; discussion outside the recorded window was not captured."
        )
        coverage_note = " ".join(notes + [tail])
    else:
        coverage_note = ""

    return {
        "basis": late_basis or ("midstream_cue" if midstream_opening else ("scheduled_window" if expected_sec > 0 else "recording_only")),
        "scheduled_start_at": scheduled_start_at or "",
        "scheduled_end_at": scheduled_end_at or "",
        "meeting_detected_at": meeting_detected_at or "",
        "recording_started_at": recording_started_at or created_at or "",
        "recording_ended_at": recording_ended_at or ended_at or "",
        "recorded_duration_sec": round(rec_dur, 2),
        "expected_meeting_sec": expected_sec,
        "late_start_sec": late_start_sec,
        "early_stop_sec": early_stop_sec,
        "paused_sec": round(p_sec, 2),
        "coverage_pct": coverage_pct,
        "midstream_opening_detected": midstream_opening,
        "midstream_opening_cue": opening_cue,
        "is_partial_capture": is_partial,
        "coverage_status": status,
        "coverage_note": coverage_note,
    }


def build_completeness_report(
    *,
    meeting_id: Optional[int],
    segments: List[Dict[str, Any]],
    mic_wav_path: Optional[str | Path] = None,
    sys_wav_path: Optional[str | Path] = None,
    mixed_wav_path: Optional[str | Path] = None,
    track_stats: Optional[Dict[str, Dict[str, Any]]] = None,
    stream_telemetry: Optional[Dict[str, Any]] = None,
    processing_errors: Optional[List[str]] = None,
    cancelled: bool = False,
    model_used: str = "",
    model_version: str = "",
    backend_used: str = "",
    hardware_tier: str = "",
    finalization_duration_sec: float = 0.0,
    scheduled_start_at: str = "",
    scheduled_end_at: str = "",
    meeting_detected_at: str = "",
    recording_started_at: str = "",
    recording_ended_at: str = "",
    created_at: str = "",
    ended_at: str = "",
    paused_sec: float = 0.0,
    utc_offset_min: Optional[int] = None,
) -> Dict[str, Any]:
    """Build complete Phase 3D transcript quality & audio coverage audit."""
    mic_info = inspect_wav_integrity(mic_wav_path)
    sys_info = inspect_wav_integrity(sys_wav_path)
    mix_info = inspect_wav_integrity(mixed_wav_path)

    t_stats = track_stats or {}
    errors = [str(e) for e in (processing_errors or []) if str(e).strip()]
    for label, info in (("mic", mic_info), ("system", sys_info), ("mixed", mix_info)):
        if info.get("error"):
            errors.append(f"{label}_wav_error: {info['error']}")

    def _track_coverage(trk: str, wav_info: Dict[str, Any]) -> Tuple[int, int, float, Optional[float]]:
        if not wav_info.get("exists") or wav_info.get("duration_sec", 0.0) <= 0.05:
            return 0, 0, 0.0, None
        raw_st = t_stats.get(trk, {})
        st = raw_st if isinstance(raw_st, dict) else {}
        dur = float(wav_info["duration_sec"])
        cap_samples = int(st.get("samples_captured") or 0)
        proc_samples = int(st.get("samples_processed") or 0)
        cursor_sec = float(st.get("cursor_sec") or 0.0)
        # Convert recorded sample count to 16k equivalent only when track stats wasn't populated
        if cap_samples <= 0:
            rate = max(1, int(wav_info.get("sample_rate") or 16000))
            cap_samples = int(round((int(wav_info.get("total_samples") or 0) / float(rate)) * TARGET_SAMPLE_RATE))
        if proc_samples <= 0 and segments:
            # Infer maximum covered time from segments if transcriber did not emit track stats
            max_end = max(
                (float(s.get("end_time", 0.0)) for s in segments if str(s.get("source_track", "")).lower() == trk),
                default=0.0,
            )
            cursor_sec = min(dur, max_end)
            proc_samples = min(cap_samples, int(round(cursor_sec * TARGET_SAMPLE_RATE)))
        if st.get("error"):
            errors.append(f"{trk}_track_error: {st['error']}")
        pct = min(100.0, round((proc_samples / max(1, cap_samples)) * 100.0, 2))
        if cursor_sec == 0.0 and proc_samples > 0:
            cursor_sec = round(min(dur, proc_samples / float(TARGET_SAMPLE_RATE)), 3)
        return cap_samples, proc_samples, round(cursor_sec, 3), pct

    mic_cap, mic_proc, mic_cur, mic_cov = _track_coverage("mic", mic_info)
    sys_cap, sys_proc, sys_cur, sys_cov = _track_coverage("system", sys_info)
    mix_cap, mix_proc, mix_cur, mix_cov = _track_coverage("mixed", mix_info)

    use_separate = (mic_cov is not None) or (sys_cov is not None)
    if use_separate:
        total_cap = mic_cap + sys_cap
        total_proc = mic_proc + sys_proc
        final_cursor = max(mic_cur, sys_cur)
        required_covs = [c for c in (mic_cov, sys_cov) if c is not None]
    else:
        total_cap = mix_cap
        total_proc = mix_proc
        final_cursor = mix_cur
        required_covs = [mix_cov] if mix_cov is not None else []

    total_duration_sec = max(
        float(mic_info.get("duration_sec") or 0.0),
        float(sys_info.get("duration_sec") or 0.0),
        float(mix_info.get("duration_sec") or 0.0),
    )

    def _safe_load_wav(info: Dict[str, Any], p: Optional[str | Path]) -> np.ndarray:
        if (
            not p
            or not info.get("exists")
            or info.get("error")
            or int(info.get("total_samples") or 0) <= 0
        ):
            return np.zeros(0, dtype=np.float32)
        try:
            return load_wav_as_16k_f32(p)
        except Exception as exc:
            err_msg = f"{type(exc).__name__}: {exc}" if str(exc) else type(exc).__name__
            errors.append(f"wav_load_error: {err_msg}")
            return np.zeros(0, dtype=np.float32)

    mic_aud = _safe_load_wav(mic_info, mic_wav_path)
    sys_aud = _safe_load_wav(sys_info, sys_wav_path)
    mix_aud = _safe_load_wav(mix_info, mixed_wav_path) if (not mic_aud.size and not sys_aud.size) else np.zeros(0, dtype=np.float32)
    mic_speech = detect_speech_regions(mic_aud, rms_thresh=0.0035)
    sys_speech = detect_speech_regions(sys_aud, rms_thresh=0.0012)
    mix_speech = detect_speech_regions(mix_aud, rms_thresh=0.0020) if mix_aud.size else []
    detected_speech_sec = round(
        sum(e - s for s, e in mic_speech) + sum(e - s for s, e in sys_speech) + sum(e - s for s, e in mix_speech),
        2,
    )

    missing_speech = (
        find_speech_regions_without_words(mic_speech, segments, track="mic")
        + find_speech_regions_without_words(sys_speech, segments, track="system")
        + (find_speech_regions_without_words(mix_speech, segments, track="mixed") if mix_speech else [])
    )
    silence_hallucs = detect_possible_silence_hallucinations(
        segments,
        mic_audio_16k=mic_aud if mic_aud.size else None,
        sys_audio_16k=sys_aud if sys_aud.size else None,
        mixed_audio_16k=mix_aud if mix_aud.size else None,
    )
    annotated_segments = mark_uncertain_segments(segments, silence_hallucinations=silence_hallucs)
    uncertain_list = [
        {
            "segment_index": int(s.get("segment_index", idx)),
            "start_time": float(s.get("start_time", 0.0)),
            "end_time": float(s.get("end_time", 0.0)),
            "source_track": str(s.get("source_track", "mixed")),
            "speaker": str(s.get("speaker", "Speaker")),
            "reasons": list(s.get("uncertainty_reasons") or []),
        }
        for idx, s in enumerate(annotated_segments)
        if s.get("is_uncertain")
    ]

    dropped_chunks = int((stream_telemetry or {}).get("dropped_chunks", 0) or 0)
    min_cov = min(required_covs) if required_covs else 0.0

    # Strict honest status determination: never mark Completed if tracks are incomplete or errored.
    if total_duration_sec <= 0.05 or total_cap <= 0:
        status = "finalization_failed"
        reason = "No readable audio samples found for finalization."
    elif cancelled or any(isinstance(v, dict) and bool(v.get("cancelled")) for v in t_stats.values()):
        status = "incomplete"
        reason = f"Finalization interrupted before full completion (min track coverage {min_cov:.1f}%)."
    elif errors and min_cov <= 0.0:
        status = "finalization_failed"
        reason = "; ".join(errors[:3])
    elif errors or min_cov < 99.5:
        status = "incomplete"
        reasons_parts = []
        if min_cov < 99.5:
            reasons_parts.append(f"Minimum track sample coverage is {min_cov:.1f}% (< 99.5%)")
        if errors:
            reasons_parts.append("; ".join(errors[:2]))
        reason = ". ".join(reasons_parts)
    else:
        status = "completed"
        reason = f"100% track sample coverage verified ({total_proc}/{total_cap} samples processed)."

    meeting_coverage = compute_recording_coverage(
        scheduled_start_at=scheduled_start_at,
        scheduled_end_at=scheduled_end_at,
        meeting_detected_at=meeting_detected_at,
        recording_started_at=recording_started_at,
        recording_ended_at=recording_ended_at,
        created_at=created_at,
        ended_at=ended_at,
        duration_sec=total_duration_sec,
        paused_sec=paused_sec,
        utc_offset_min=utc_offset_min,
        segments=annotated_segments,
        transcript_status=status,
    )

    return {
        "meeting_id": meeting_id,
        "transcript_status": status,
        "status_reason": reason,
        "meeting_coverage": meeting_coverage,
        "total_duration_sec": round(total_duration_sec, 3),
        "total_samples_captured": int(total_cap),
        "total_samples_processed": int(total_proc),
        "final_processed_cursor_sec": round(final_cursor, 3),
        "mic_track_coverage_pct": mic_cov,
        "system_track_coverage_pct": sys_cov,
        "mixed_track_coverage_pct": mix_cov,
        "detected_speech_duration_sec": detected_speech_sec,
        "speech_regions_without_words": missing_speech,
        "possible_silence_hallucinations": silence_hallucs,
        "dropped_audio_chunks": dropped_chunks,
        "processing_errors": errors,
        "uncertain_segment_count": len(uncertain_list),
        "uncertain_segments": uncertain_list,
        "model_used": model_used,
        "model_version": model_version,
        "backend_used": backend_used,
        "hardware_tier": hardware_tier,
        "finalization_duration_sec": round(float(finalization_duration_sec), 3),
        "stream_telemetry": dict(stream_telemetry or {}),
        "annotated_segments": annotated_segments,
    }
