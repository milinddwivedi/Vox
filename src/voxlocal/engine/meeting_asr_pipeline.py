"""
VOX Post-Call English Meeting ASR Pipeline (v2.0 Single-Winner Architecture).

Empirically selected & locked-in pipeline:
1. Read-only Dual-Track Audio Loading (`system_track.wav` + `mic_track.wav`, or `meeting_mixed.wav`)
2. Silero VAD Chunking (<= 24s speech chunks) + Strict RMS Silence Floor (>= 0.002 -> 0/15 hallucinations)
3. Cross-Track Acoustic Mic Echo-Bleed Suppression (`xcorr >= 0.30` in [-150ms, +350ms])
4. Single-Model Post-Call English ASR: Cohere Transcribe 2B (ONNX INT8 via sherpa-onnx, CPU, 0 VRAM)
5. Post-Call Neural Speaker Diarization: sherpa-onnx PyAnnote-3.0 + WeSpeaker ResNet34-LM
   with tuned clustering (threshold=0.72) + <5s micro-cluster consolidation + persistent aliases
6. Optional Deterministic Glossary Normalization writing `corrected_text` while keeping immutable `raw_text`

Voice Dictation (`LocalWhisperTranscriber.transcribe_dictation`) is completely separate and untouched.
"""

from __future__ import annotations

import gc
import os
import re
import time
import wave
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Tuple

import numpy as np

from voxlocal.audio.devices import TARGET_SAMPLE_RATE, resample_audio_to_16k_mono
from voxlocal.core.hardware import compute_safe_bg_threads
from voxlocal.core.logger import get_app_root, get_logger, get_user_models_root
from voxlocal.engine.meeting_model_manager import MeetingModelManager
from voxlocal.engine.transcriber import clean_repetition_tail, is_hallucination

logger = get_logger("engine.meeting_asr_pipeline")

SR = TARGET_SAMPLE_RATE  # 16000 Hz
DEFAULT_RMS_SILENCE_FLOOR = 0.002
DEFAULT_DIARIZATION_THRESHOLD = 0.72
DEFAULT_MIN_CLUSTER_SEC = 5.0


def load_wav_mono_16k_readonly(wav_path: str | Path) -> np.ndarray:
    """Load a WAV file strictly read-only into 16 kHz mono float32 [-1.0, 1.0]."""
    p = Path(wav_path)
    if not p.is_file() or p.stat().st_size <= 44:
        return np.zeros(0, dtype=np.float32)
    try:
        with wave.open(str(p), "rb") as wf:
            ch = wf.getnchannels()
            rate = wf.getframerate()
            n_frames = wf.getnframes()
            raw = wf.readframes(n_frames)
        pcm = np.frombuffer(raw, dtype=np.int16)
        return resample_audio_to_16k_mono(pcm, rate, ch)
    except Exception as exc:
        logger.warning("Failed loading WAV '%s': %s", p, exc)
        return np.zeros(0, dtype=np.float32)


def detect_vad_speech_chunks(
    audio_16k: np.ndarray,
    *,
    rms_floor: float = DEFAULT_RMS_SILENCE_FLOOR,
    max_chunk_sec: float = 24.0,
    min_speech_ms: int = 250,
    min_silence_ms: int = 500,
    vad_threshold: float = 0.35,
    merge_gap_sec: float = 0.6,
) -> List[Dict[str, Any]]:
    """
    Split a 16 kHz mono float32 signal into bounded speech chunks using Silero VAD,
    merge short pauses (<= 0.6s) up to <= 24s, split >25s runs on the lowest-RMS valley,
    and enforce an RMS energy floor so dead air / thermal noise never enters ASR.
    """
    if audio_16k is None or audio_16k.size < int(0.2 * SR):
        return []

    total_samples = int(audio_16k.size)
    spans_samples: List[Tuple[int, int]] = []

    try:
        from faster_whisper.vad import VadOptions, get_speech_timestamps

        opts = VadOptions(
            threshold=float(vad_threshold),
            neg_threshold=max(0.10, float(vad_threshold) - 0.15),
            min_speech_duration_ms=int(min_speech_ms),
            min_silence_duration_ms=int(min_silence_ms),
            speech_pad_ms=200,
        )
        raw_stamps = get_speech_timestamps(audio_16k.astype(np.float32), vad_options=opts, sampling_rate=SR)
        for sp in raw_stamps:
            s_idx = max(0, int(sp.get("start", 0)))
            e_idx = min(total_samples, int(sp.get("end", 0)))
            if e_idx > s_idx:
                spans_samples.append((s_idx, e_idx))
    except Exception as vad_exc:
        logger.warning("Silero VAD unavailable (%s); falling back to RMS envelope chunker", vad_exc)
        win = int(0.05 * SR)
        hop = win
        active = False
        seg_start = 0
        last_active = 0
        for pos in range(0, total_samples - win + 1, hop):
            fr = audio_16k[pos : pos + win]
            rms = float(np.sqrt(np.mean(np.square(fr))))
            if rms >= rms_floor:
                if not active:
                    active = True
                    seg_start = max(0, pos - int(0.15 * SR))
                last_active = pos + win
                if (pos + win - seg_start) / SR >= max_chunk_sec:
                    spans_samples.append((seg_start, pos + win))
                    active = False
            elif active and (pos - last_active) >= int((min_silence_ms / 1000.0) * SR):
                spans_samples.append((seg_start, min(total_samples, last_active + int(0.15 * SR))))
                active = False
        if active:
            spans_samples.append((seg_start, min(total_samples, last_active + int(0.15 * SR))))

    max_samples = int(max_chunk_sec * SR)
    merge_gap_samples = int(merge_gap_sec * SR)
    merged: List[Tuple[int, int]] = []
    for s_idx, e_idx in spans_samples:
        if not merged:
            merged.append((s_idx, e_idx))
        else:
            ps, pe = merged[-1]
            if (s_idx - pe) <= merge_gap_samples and (e_idx - ps) <= max_samples:
                merged[-1] = (ps, e_idx)
            else:
                merged.append((s_idx, e_idx))

    hard_limit = int((max_chunk_sec + 1.0) * SR)
    chunks: List[Dict[str, Any]] = []
    for ps, pe in merged:
        cur = ps
        while (pe - cur) > hard_limit:
            search_start = cur + int(12.0 * SR)
            search_end = min(pe - int(2.0 * SR), cur + int(23.5 * SR))
            if search_end <= search_start:
                split_pt = cur + max_samples
            else:
                win_len = int(0.10 * SR)
                step = int(0.02 * SR)
                best_rms = 1e9
                split_pt = search_start + (search_end - search_start) // 2
                for pos in range(search_start, search_end - win_len, step):
                    w = audio_16k[pos : pos + win_len]
                    r = float(np.sqrt(np.mean(np.square(w))))
                    if r < best_rms:
                        best_rms = r
                        split_pt = pos + win_len // 2
            sl = audio_16k[cur:split_pt]
            if sl.size >= int(0.25 * SR):
                rms = float(np.sqrt(np.mean(np.square(sl))))
                if rms >= rms_floor:
                    chunks.append(
                        {
                            "start_sample": cur,
                            "end_sample": split_pt,
                            "start_sec": round(cur / SR, 3),
                            "end_sec": round(split_pt / SR, 3),
                            "rms": round(rms, 6),
                        }
                    )
            cur = split_pt
        if pe > cur and (pe - cur) >= int(0.25 * SR):
            sl = audio_16k[cur:pe]
            rms = float(np.sqrt(np.mean(np.square(sl))))
            if rms >= rms_floor:
                chunks.append(
                    {
                        "start_sample": cur,
                        "end_sample": pe,
                        "start_sec": round(cur / SR, 3),
                        "end_sec": round(pe / SR, 3),
                        "rms": round(rms, 6),
                    }
                )

    return chunks


def _max_normalized_xcorr(mic_seg: np.ndarray, sys_win: np.ndarray) -> float:
    """Compute peak normalized cross-correlation between mic chunk and padded system window."""
    if mic_seg.size < 320 or sys_win.size < mic_seg.size:
        return 0.0
    m = mic_seg.astype(np.float64) - float(np.mean(mic_seg))
    s = sys_win.astype(np.float64) - float(np.mean(sys_win))
    m_energy = float(np.dot(m, m))
    if m_energy < 1e-9:
        return 0.0

    # FFT cross-correlation over valid sliding offsets
    n_fft = 1 << int(np.ceil(np.log2(len(s) + len(m))))
    corr = np.fft.irfft(np.fft.rfft(s, n_fft) * np.conj(np.fft.rfft(m, n_fft)), n_fft)
    valid_len = len(s) - len(m) + 1
    if valid_len <= 0:
        return 0.0
    corr_valid = np.abs(corr[:valid_len])

    # Local energy of sys_win sliding windows via cumulative sum
    sq = np.concatenate(([0.0], np.cumsum(s * s)))
    win_energies = sq[len(m) : len(m) + valid_len] - sq[:valid_len]
    win_energies = np.maximum(win_energies, 1e-9)
    norm_corr = corr_valid / np.sqrt(m_energy * win_energies)
    return float(np.max(norm_corr))


def _max_envelope_xcorr(mic_seg: np.ndarray, sys_win: np.ndarray, frame_samples: int = 400, hop_samples: int = 160) -> float:
    """
    Phase-invariant normalized cross-correlation over short-time RMS energy envelopes.
    Catches acoustic speaker bleed even when Windows 85Hz HPF or room reverberation alters waveform phase.
    """
    if mic_seg.size < frame_samples * 2 or sys_win.size < mic_seg.size:
        return 0.0

    def _rms_env(arr: np.ndarray) -> np.ndarray:
        n_frames = 1 + (arr.size - frame_samples) // hop_samples
        if n_frames < 3:
            return np.zeros(0, dtype=np.float64)
        # Strided RMS envelope computation
        sq = np.square(arr.astype(np.float64))
        cs = np.concatenate(([0.0], np.cumsum(sq)))
        starts = np.arange(n_frames) * hop_samples
        ends = starts + frame_samples
        return np.sqrt(np.maximum(0.0, (cs[ends] - cs[starts]) / float(frame_samples)))

    m_env = _rms_env(mic_seg)
    s_env = _rms_env(sys_win)
    if m_env.size < 3 or s_env.size < m_env.size:
        return 0.0

    m = m_env - float(np.mean(m_env))
    m_energy = float(np.dot(m, m))
    if m_energy < 1e-12:
        return 0.0

    valid_len = s_env.size - m_env.size + 1
    best = 0.0
    for off in range(valid_len):
        sw = s_env[off : off + m_env.size]
        s = sw - float(np.mean(sw))
        s_energy = float(np.dot(s, s))
        if s_energy < 1e-12:
            continue
        r = float(np.dot(m, s)) / float(np.sqrt(m_energy * s_energy))
        if r > best:
            best = r
    return best


def suppress_mic_echo_bleed(
    mic_audio: np.ndarray,
    sys_audio: np.ndarray,
    mic_chunks: List[Dict[str, Any]],
    *,
    xcorr_threshold: float = 0.30,
) -> Tuple[List[Dict[str, Any]], Dict[str, int]]:
    """
    Filter out mic VAD chunks that are acoustic bleed from open speakers playing system audio.
    Combines waveform cross-correlation, phase-invariant RMS energy-envelope correlation,
    and short low-energy mic bleed rejection while preserving true near-end speech and double-talk.
    """
    if (
        mic_audio is None
        or sys_audio is None
        or mic_audio.size == 0
        or sys_audio.size == 0
        or not mic_chunks
    ):
        kept = list(mic_chunks or [])
        return kept, {
            "mic_chunks_total": len(kept),
            "mic_chunks_suppressed_bleed": 0,
            "mic_chunks_kept": len(kept),
        }

    kept_chunks: List[Dict[str, Any]] = []
    suppressed = 0
    # Causal acoustic echo delay: audio leaves speakers (sys_audio) BEFORE reaching the mic,
    # search up to 0.45s before and 0.25s after in sys_audio.
    pad_before = int(0.45 * SR)
    pad_after = int(0.25 * SR)

    for ch in mic_chunks:
        s_idx = int(ch["start_sample"])
        e_idx = int(ch["end_sample"])
        mic_sl = mic_audio[s_idx:e_idx]
        sys_s = max(0, s_idx - pad_before)
        sys_e = min(sys_audio.size, e_idx + pad_after)
        sys_sl = sys_audio[sys_s:sys_e]

        is_bleed = False
        if mic_sl.size >= int(0.15 * SR) and sys_sl.size > 0:
            # Zero-pad sys_sl near EOF so trailing acoustic bleed still aligns cleanly
            if sys_sl.size < mic_sl.size + 160:
                sys_sl = np.pad(sys_sl, (0, (mic_sl.size + 160) - sys_sl.size), mode="constant")
            # Evaluate RMS on direct aligned overlap inside system track
            ov_s = min(s_idx, sys_audio.size)
            ov_e = min(e_idx, sys_audio.size)
            sys_direct = sys_audio[ov_s:ov_e] if ov_e > ov_s else sys_sl
            sys_rms = float(np.sqrt(np.mean(np.square(sys_direct)))) if sys_direct.size else 0.0
            mic_rms = float(ch.get("rms") or np.sqrt(np.mean(np.square(mic_sl))))
            dur_sec = float(mic_sl.size) / float(SR)

            if sys_rms >= 0.003 and mic_rms > 0.0:
                xcorr = _max_normalized_xcorr(mic_sl, sys_sl)
                env_xcorr = _max_envelope_xcorr(mic_sl, sys_sl) if mic_rms <= 1.2 * sys_rms else 0.0
                # Strong waveform xcorr, OR strong phase-invariant envelope correlation,
                # OR short faint mic burst drowned out by loud active remote audio (e.g. sys_rms >= 3.5x mic_rms)
                bleed_candidate = (
                    (xcorr >= xcorr_threshold and mic_rms <= 1.8 * sys_rms)
                    or (xcorr >= 0.45 and mic_rms <= 2.4 * sys_rms)
                    or (env_xcorr >= 0.62 and mic_rms <= 0.75 * sys_rms)
                    or (dur_sec <= 2.5 and sys_rms >= 0.015 and sys_rms >= 3.5 * mic_rms and mic_rms <= 0.018)
                )
                if bleed_candidate:
                    # Sub-window double-talk preservation: if any 0.4s sub-window has strong near-end speech
                    # without strong bleed dominance, keep the chunk!
                    has_double_talk = False
                    if mic_sl.size >= int(0.8 * SR):
                        sub_n = int(0.4 * SR)
                        for off in range(0, mic_sl.size - sub_n + 1, sub_n):
                            m_sub = mic_sl[off : off + sub_n]
                            s_off_s = max(0, (s_idx + off) - pad_before)
                            s_off_e = min(sys_audio.size, (s_idx + off + sub_n) + pad_after)
                            s_sub = sys_audio[s_off_s:s_off_e]
                            m_sub_rms = float(np.sqrt(np.mean(np.square(m_sub))))
                            s_sub_rms = float(np.sqrt(np.mean(np.square(s_sub)))) if s_sub.size else 0.0
                            if m_sub_rms >= 0.015 and (s_sub_rms < 0.002 or m_sub_rms > 2.5 * s_sub_rms):
                                has_double_talk = True
                                break
                    if not has_double_talk:
                        is_bleed = True

        if is_bleed:
            suppressed += 1
        else:
            kept_chunks.append(ch)

    return kept_chunks, {
        "mic_chunks_total": len(mic_chunks),
        "mic_chunks_suppressed_bleed": suppressed,
        "mic_chunks_kept": len(kept_chunks),
    }


def _strip_cohere_special_tokens(text: str) -> str:
    s = re.sub(r"<\|[^|>]*\|>", " ", str(text or ""))
    s = re.sub(r"<asr_text>", " ", s)
    return re.sub(r"\s+", " ", s).strip()


def apply_meeting_glossary(
    raw_text: str,
    vocabulary: Optional[List[Dict[str, Any]]] = None,
    glossary_items: Optional[List[Dict[str, Any]]] = None,
    domain_profile: Optional[Dict[str, Any]] = None,
) -> Tuple[str, str]:
    """
    Apply safe deterministic domain/participant spelling normalization to produce `corrected_text`
    while strictly keeping `raw_text` immutable.
    Delegates to the two-tier context-gated domain glossary engine.
    """
    immutable_raw = str(raw_text or "").strip()
    if not immutable_raw:
        return "", ""
    from voxlocal.engine.domain_glossary import apply_contextual_domain_glossary

    corrected, _changes = apply_contextual_domain_glossary(
        immutable_raw,
        domain_profile=domain_profile,
        vocabulary=vocabulary,
        glossary_items=glossary_items,
    )
    return immutable_raw, corrected


def align_vad_chunks_with_diarization(
    audio_16k: np.ndarray,
    vad_chunks: List[Dict[str, Any]],
    diar_turns: List[Dict[str, Any]],
    *,
    rms_floor: float = DEFAULT_RMS_SILENCE_FLOOR,
    min_subchunk_sec: float = 0.35,
) -> List[Dict[str, Any]]:
    """
    Split Silero VAD chunks cleanly along PyAnnote speaker-change boundaries so that
    two different speakers speaking back-to-back (e.g. a quick handover) are never fused
    into a single ASR chunk assigned to one speaker.
    """
    if not vad_chunks or not diar_turns or audio_16k is None or audio_16k.size == 0:
        return list(vad_chunks or [])

    # Collect timestamps where diarization switches from speaker A to speaker B
    sorted_turns = sorted(diar_turns, key=lambda t: (float(t["start_sec"]), float(t["end_sec"])))
    change_points: List[float] = []
    for i in range(1, len(sorted_turns)):
        prev_t = sorted_turns[i - 1]
        cur_t = sorted_turns[i]
        if str(prev_t.get("speaker")) != str(cur_t.get("speaker")):
            # Midpoint if small gap, else start of new speaker turn
            gap = float(cur_t["start_sec"]) - float(prev_t["end_sec"])
            if 0.0 <= gap <= 0.6:
                cp = 0.5 * (float(prev_t["end_sec"]) + float(cur_t["start_sec"]))
            else:
                cp = float(cur_t["start_sec"])
            change_points.append(cp)

    if not change_points:
        return list(vad_chunks)

    aligned: List[Dict[str, Any]] = []
    total_samples = int(audio_16k.size)

    for ch in vad_chunks:
        cs = float(ch["start_sec"])
        ce = float(ch["end_sec"])
        # Find interior speaker-change points far enough from chunk edges
        splits = [
            cp
            for cp in change_points
            if (cp - cs) >= min_subchunk_sec and (ce - cp) >= min_subchunk_sec
        ]
        if not splits:
            aligned.append(ch)
            continue

        # Deduplicate split points closer than min_subchunk_sec
        clean_splits: List[float] = []
        last_pt = cs
        for cp in sorted(splits):
            if (cp - last_pt) >= min_subchunk_sec and (ce - cp) >= min_subchunk_sec:
                clean_splits.append(cp)
                last_pt = cp

        if not clean_splits:
            aligned.append(ch)
            continue

        boundaries = [cs] + clean_splits + [ce]
        for b0, b1 in zip(boundaries[:-1], boundaries[1:]):
            s_idx = max(0, min(total_samples, int(round(b0 * SR))))
            e_idx = max(s_idx, min(total_samples, int(round(b1 * SR))))
            if (e_idx - s_idx) < int(0.25 * SR):
                continue
            sl = audio_16k[s_idx:e_idx]
            rms = float(np.sqrt(np.mean(np.square(sl)))) if sl.size else 0.0
            if rms < rms_floor:
                continue
            aligned.append(
                {
                    "start_sample": s_idx,
                    "end_sample": e_idx,
                    "start_sec": round(s_idx / SR, 3),
                    "end_sec": round(e_idx / SR, 3),
                    "rms": round(rms, 6),
                }
            )

    return aligned or list(vad_chunks)


def consolidate_diarization_turns(
    raw_turns: List[Dict[str, Any]],
    *,
    min_cluster_sec: float = DEFAULT_MIN_CLUSTER_SEC,
    cluster_embeddings: Optional[Dict[str, np.ndarray]] = None,
    min_preserve_distinct_sec: float = 1.8,
    distinct_cosine_max: float = 0.45,
) -> Tuple[List[Dict[str, Any]], Dict[str, Any]]:
    """
    Consolidate tiny diarization micro-clusters (< min_cluster_sec) into their closest
    dominant cluster and renumber speakers chronologically (Speaker 1, Speaker 2, ...).
    When `cluster_embeddings` are supplied, genuine brief speakers (>= 1.8s) whose
    WeSpeaker voice embedding is acoustically distinct (cosine < 0.45) from every major
    cluster are preserved as their own speaker instead of being silently absorbed.
    """
    if not raw_turns:
        return [], {"num_clusters_raw": 0, "num_clusters_final": 0, "speaker_durations": {}}

    turns = [dict(t) for t in sorted(raw_turns, key=lambda x: (float(x["start_sec"]), float(x["end_sec"])))]
    dur_by_spk: Dict[str, float] = {}
    for t in turns:
        spk = str(t["speaker"])
        dur_by_spk[spk] = dur_by_spk.get(spk, 0.0) + max(0.05, float(t["end_sec"]) - float(t["start_sec"]))

    raw_cluster_count = len(dur_by_spk)
    major = {s for s, d in dur_by_spk.items() if d >= min_cluster_sec}
    if not major and dur_by_spk:
        # Keep top cluster if whole meeting is short
        top_s = max(dur_by_spk.items(), key=lambda kv: kv[1])[0]
        major = {top_s}

    # Cosine-guarded preservation of brief genuinely distinct speakers (e.g., handover guest)
    preserved_brief: List[str] = []
    if cluster_embeddings and len(major) < len(dur_by_spk):
        for spk, dur in dur_by_spk.items():
            if spk in major or dur < min_preserve_distinct_sec:
                continue
            emb = cluster_embeddings.get(spk)
            if emb is None or getattr(emb, "size", 0) == 0:
                continue
            n1 = float(np.linalg.norm(emb))
            if n1 < 1e-8:
                continue
            max_sim = -1.0
            compared = False
            for m_spk in major:
                m_emb = cluster_embeddings.get(m_spk)
                if m_emb is None or getattr(m_emb, "size", 0) != emb.size:
                    continue
                n2 = float(np.linalg.norm(m_emb))
                if n2 < 1e-8:
                    continue
                sim = float(np.dot(emb, m_emb) / (n1 * n2))
                compared = True
                if sim > max_sim:
                    max_sim = sim
            if compared and max_sim < distinct_cosine_max:
                major.add(spk)
                preserved_brief.append(spk)

    if len(major) < len(dur_by_spk):
        # Snapshot immutable major turns BEFORE mutating micro-cluster labels so reassigned
        # micro-clusters never cascade into false nearest neighbors, and use interval-edge distance!
        major_turns = [
            (float(cand["start_sec"]), float(cand["end_sec"]), str(cand["speaker"]))
            for cand in turns
            if str(cand["speaker"]) in major
        ]
        for t in turns:
            spk = str(t["speaker"])
            if spk in major:
                continue
            ts, te = float(t["start_sec"]), float(t["end_sec"])
            best_spk = None
            best_gap = 1e12
            for cs, ce, cspk in major_turns:
                # Exact interval-edge distance (0.0 if overlapping)
                if te < cs:
                    gap = cs - te
                elif ts > ce:
                    gap = ts - ce
                else:
                    gap = 0.0
                if gap < best_gap:
                    best_gap = gap
                    best_spk = cspk
            if best_spk is not None:
                t["speaker"] = best_spk

    # Renumber chronologically by first appearance -> Speaker 1, Speaker 2, ...
    remap: Dict[str, str] = {}
    final_durations: Dict[str, float] = {}
    for t in turns:
        orig = str(t["speaker"])
        if orig not in remap:
            remap[orig] = f"Speaker {len(remap) + 1}"
        lbl = remap[orig]
        t["speaker"] = lbl
        final_durations[lbl] = final_durations.get(lbl, 0.0) + max(0.05, float(t["end_sec"]) - float(t["start_sec"]))

    # Merge adjacent identical speaker turns separated by <= 0.35s
    merged: List[Dict[str, Any]] = []
    for t in turns:
        if merged and merged[-1]["speaker"] == t["speaker"] and (float(t["start_sec"]) - float(merged[-1]["end_sec"])) <= 0.35:
            merged[-1]["end_sec"] = max(float(merged[-1]["end_sec"]), float(t["end_sec"]))
        else:
            merged.append(t)

    stats = {
        "num_clusters_raw": raw_cluster_count,
        "num_clusters_final": len(remap),
        "preserved_brief_speakers": len(preserved_brief),
        "speaker_durations": {k: round(v, 2) for k, v in final_durations.items()},
    }
    return merged, stats


def assign_speaker_to_segment(
    start_sec: float,
    end_sec: float,
    diar_turns: List[Dict[str, Any]],
    default_speaker: str = "Speaker 1",
) -> str:
    """Map an ASR segment to the diarized speaker with highest temporal overlap (nearest turn fallback)."""
    if not diar_turns:
        return default_speaker

    ov_scores: Dict[str, float] = {}
    for dt in diar_turns:
        s0 = max(start_sec, float(dt["start_sec"]))
        e0 = min(end_sec, float(dt["end_sec"]))
        if e0 > s0:
            spk = str(dt["speaker"])
            ov_scores[spk] = ov_scores.get(spk, 0.0) + (e0 - s0)

    if ov_scores:
        return max(ov_scores.items(), key=lambda kv: kv[1])[0]

    mid = 0.5 * (start_sec + end_sec)
    nearest_spk = default_speaker
    nearest_dist = 2.5  # Max 2.5s tolerance for nearest-turn fallback
    for dt in diar_turns:
        t0 = float(dt["start_sec"])
        t1 = float(dt["end_sec"])
        d = max(0.0, t0 - mid, mid - t1)
        if d < nearest_dist:
            nearest_dist = d
            nearest_spk = str(dt["speaker"])
    return nearest_spk


class PostCallEnglishASRPipeline:
    """
    Production Post-Call English Meeting ASR + Diarization Pipeline.
    Single ASR model: Cohere Transcribe 2B (sherpa-onnx CPU INT8).
    """

    MODEL_ID = "cohere-transcribe-2b-en-int8"
    BACKEND_ID = "sherpa_onnx_cohere"

    def __init__(
        self,
        models_dir: Optional[str | Path] = None,
        num_threads: Optional[int] = None,
    ) -> None:
        self.models_dir = Path(models_dir) if models_dir else get_user_models_root()
        self.model_manager = MeetingModelManager(self.models_dir)
        self.num_threads = num_threads or compute_safe_bg_threads()
        self._recognizer: Optional[Any] = None
        self.last_track_stats: Dict[str, Any] = {}
        self.last_diarization_stats: Dict[str, Any] = {}

    def is_available(self) -> bool:
        return bool(self.model_manager.get_artifact_status("meeting_asr").get("installed"))

    def _ensure_asr_loaded(self) -> Any:
        if self._recognizer is not None:
            return self._recognizer
        ok, msg = self.model_manager.verify_artifact("meeting_asr")
        if not ok:
            raise RuntimeError(
                f"Cohere Transcribe 2B meeting ASR model is not installed or incomplete ({msg}). "
                "Open Settings -> Notetaker -> Meeting AI Models to download/verify it."
            )
        import sherpa_onnx

        asr_dir = self.model_manager.get_artifact_dir("meeting_asr")
        t0 = time.perf_counter()
        self._recognizer = sherpa_onnx.OfflineRecognizer.from_cohere_transcribe(
            encoder=str(asr_dir / "encoder.int8.onnx"),
            decoder=str(asr_dir / "decoder.int8.onnx"),
            tokens=str(asr_dir / "tokens.txt"),
            language="en",
            use_punct=True,
            use_itn=True,
            num_threads=int(self.num_threads),
            provider="cpu",
        )
        logger.info(
            "Loaded Cohere Transcribe 2B (CPU INT8, threads=%d) in %.2fs",
            self.num_threads,
            time.perf_counter() - t0,
        )
        return self._recognizer

    def unload(self) -> None:
        self._recognizer = None
        gc.collect()

    def _transcribe_chunk(self, audio_f32: np.ndarray) -> str:
        rec = self._ensure_asr_loaded()
        clean_f32 = np.asarray(audio_f32, dtype=np.float32)
        if not np.all(np.isfinite(clean_f32)):
            clean_f32 = np.nan_to_num(clean_f32, nan=0.0, posinf=1.0, neginf=-1.0)
        st = rec.create_stream()
        st.accept_waveform(SR, clean_f32)
        rec.decode_stream(st)
        raw = _strip_cohere_special_tokens(getattr(st.result, "text", "") or "")
        return raw

    def _run_diarization(
        self,
        sys_audio: np.ndarray,
        threshold: float = DEFAULT_DIARIZATION_THRESHOLD,
        min_cluster_sec: float = DEFAULT_MIN_CLUSTER_SEC,
        cancel_check: Optional[Callable[[], bool]] = None,
        expected_remote_count: Optional[int] = None,
        extract_voiceprints: bool = True,
    ) -> Tuple[List[Dict[str, Any]], Dict[str, Any]]:
        """Run sherpa-onnx PyAnnote + WeSpeaker neural diarization on system audio track."""
        ok_dia, msg_dia = self.model_manager.verify_artifact("meeting_diarization")
        if not ok_dia:
            return [], {"enabled": False, "fallback_reason": f"Diarization model unavailable: {msg_dia}"}
        if sys_audio is None or sys_audio.size < int(1.0 * SR):
            return [], {"enabled": True, "num_clusters_final": 0, "fallback_reason": ""}

        try:
            import sherpa_onnx

            dia_dir = self.model_manager.get_artifact_dir("meeting_diarization")
            t0 = time.perf_counter()
            cfg = sherpa_onnx.OfflineSpeakerDiarizationConfig(
                segmentation=sherpa_onnx.OfflineSpeakerSegmentationModelConfig(
                    pyannote=sherpa_onnx.OfflineSpeakerSegmentationPyannoteModelConfig(
                        model=str(dia_dir / "pyannote-seg-3-0" / "model.onnx"),
                    ),
                    num_threads=min(4, self.num_threads),
                    provider="cpu",
                ),
                embedding=sherpa_onnx.SpeakerEmbeddingExtractorConfig(
                    model=str(dia_dir / "wespeaker_en_voxceleb_resnet34_LM.onnx"),
                    num_threads=min(4, self.num_threads),
                    provider="cpu",
                ),
                clustering=sherpa_onnx.FastClusteringConfig(
                    num_clusters=-1,
                    threshold=float(threshold),
                ),
                min_duration_on=0.3,
                min_duration_off=0.5,
            )
            if not cfg.validate():
                return [], {"enabled": False, "fallback_reason": "Invalid sherpa-onnx diarization config"}

            sd = sherpa_onnx.OfflineSpeakerDiarization(cfg)
            if cancel_check and cancel_check():
                return [], {"enabled": False, "fallback_reason": "Cancelled before diarization"}

            raw_turns: List[Dict[str, Any]] = []
            sd_obj = sd
            try:
                res = sd_obj.process(sys_audio.astype(np.float32)).sort_by_start_time()
                for seg in res:
                    raw_turns.append(
                        {
                            "start_sec": round(float(seg.start), 3),
                            "end_sec": round(float(seg.end), 3),
                            "speaker": f"Speaker {int(seg.speaker) + 1}",
                        }
                    )
            finally:
                del sd_obj
                del sd
                gc.collect()
            # Compute pre-consolidation embeddings when brief micro-clusters (1.8s..min_cluster_sec) exist
            # so genuinely distinct brief speakers (e.g. opening handover) are preserved instead of absorbed.
            pre_embs: Optional[Dict[str, np.ndarray]] = None
            if raw_turns and not (cancel_check and cancel_check()):
                dur_raw: Dict[str, float] = {}
                for rt in raw_turns:
                    sp = str(rt["speaker"])
                    dur_raw[sp] = dur_raw.get(sp, 0.0) + max(0.05, float(rt["end_sec"]) - float(rt["start_sec"]))
                has_brief = any(1.8 <= d < min_cluster_sec for d in dur_raw.values())
                has_major = any(d >= min_cluster_sec for d in dur_raw.values())
                if has_brief and has_major:
                    try:
                        from voxlocal.engine.speaker_intelligence import extract_cluster_embeddings

                        wespeaker_path = str(dia_dir / "wespeaker_en_voxceleb_resnet34_LM.onnx")
                        raw_profs = extract_cluster_embeddings(
                            sys_audio,
                            raw_turns,
                            wespeaker_path,
                            num_threads=min(4, self.num_threads),
                        )
                        pre_embs = {
                            k: np.asarray(v["embedding"], dtype=np.float32)
                            for k, v in raw_profs.items()
                            if v.get("embedding") is not None
                        }
                    except Exception as pre_exc:
                        logger.debug("Pre-consolidation brief-speaker embedding guard skipped: %s", pre_exc)

            turns, stats = consolidate_diarization_turns(
                raw_turns,
                min_cluster_sec=min_cluster_sec,
                cluster_embeddings=pre_embs,
            )
            cluster_profiles_json: Dict[str, Dict[str, Any]] = {}
            merged_1on1 = False
            if extract_voiceprints and turns and not (cancel_check and cancel_check()):
                try:
                    from voxlocal.engine.speaker_intelligence import (
                        consolidate_1on1_oversplit_clusters,
                        extract_cluster_embeddings,
                    )

                    wespeaker_path = str(dia_dir / "wespeaker_en_voxceleb_resnet34_LM.onnx")
                    cluster_profiles = extract_cluster_embeddings(
                        sys_audio,
                        turns,
                        wespeaker_path,
                        num_threads=min(4, self.num_threads),
                    )
                    turns, cluster_profiles, merged_1on1 = consolidate_1on1_oversplit_clusters(
                        turns,
                        cluster_profiles,
                        expected_remote_count=expected_remote_count,
                    )
                    if merged_1on1:
                        stats["num_clusters_final"] = len(cluster_profiles)
                        stats["speaker_durations"] = {
                            k: round(float(v.get("speech_sec") or 0.0), 2)
                            for k, v in cluster_profiles.items()
                        }
                    cluster_profiles_json = {
                        lbl: {
                            "raw_label": str(p.get("raw_label") or lbl),
                            "speech_sec": round(float(p.get("speech_sec") or 0.0), 2),
                            "turn_count": int(p.get("turn_count") or 0),
                            "embedding_b64": str(p.get("embedding_b64") or ""),
                            "embedding_dim": int(p.get("embedding_dim") or 0),
                        }
                        for lbl, p in cluster_profiles.items()
                    }
                except Exception as vp_exc:
                    logger.debug("Voiceprint cluster extraction skipped: %s", vp_exc)

            stats["enabled"] = True
            stats["elapsed_sec"] = round(time.perf_counter() - t0, 2)
            stats["threshold"] = float(threshold)
            stats["raw_turns"] = len(raw_turns)
            stats["merged_turns"] = len(turns)
            stats["merged_1on1_oversplit"] = bool(merged_1on1)
            stats["cluster_profiles"] = cluster_profiles_json
            stats["fallback_reason"] = ""
            logger.info(
                "Neural diarization complete in %.2fs: %d turns -> %d speakers (raw clusters=%d)",
                stats["elapsed_sec"],
                len(turns),
                stats["num_clusters_final"],
                stats["num_clusters_raw"],
            )
            return turns, stats
        except Exception as exc:
            logger.warning("Neural diarization failed (falling back cleanly to single remote speaker): %s", exc)
            return [], {"enabled": False, "fallback_reason": f"Diarization error: {exc}"}

    def transcribe_meeting_dual_track(
        self,
        *,
        mixed_wav_path: str | Path = "",
        mic_wav_path: str | Path = "",
        sys_wav_path: str | Path = "",
        vocabulary: Optional[List[Dict[str, Any]]] = None,
        glossary_items: Optional[List[Dict[str, Any]]] = None,
        speaker_aliases: Optional[Dict[str, str]] = None,
        remote_speaker_label: str = "Speaker 1",
        mic_speaker_label: str = "You (Mic)",
        diarization_enabled: bool = True,
        diarization_threshold: float = DEFAULT_DIARIZATION_THRESHOLD,
        echo_bleed_suppression: bool = True,
        glossary_correction: bool = True,
        expected_remote_count: Optional[int] = None,
        extract_voiceprints: bool = True,
        progress_callback: Optional[Callable[[str], None]] = None,
        cancel_check: Optional[Callable[[], bool]] = None,
        pause_check: Optional[Callable[[], bool]] = None,
        asr_checkpoint_callback: Optional[Callable[[List[Dict[str, Any]]], None]] = None,
    ) -> List[Dict[str, Any]]:
        """
        Transcribe a recorded meeting end-to-end (post-call) with Cohere Transcribe 2B,
        acoustic echo-bleed suppression, Silero VAD + RMS silence gate, neural speaker
        diarization, and non-destructive glossary normalization.
        """
        t_all0 = time.perf_counter()
        self.last_track_stats = {}
        self.last_diarization_stats = {}

        if progress_callback:
            progress_callback("Loading recorded audio tracks (read-only)...")

        sys_audio = load_wav_mono_16k_readonly(sys_wav_path) if sys_wav_path else np.zeros(0, dtype=np.float32)
        mic_audio = load_wav_mono_16k_readonly(mic_wav_path) if mic_wav_path else np.zeros(0, dtype=np.float32)
        mixed_only = False
        if sys_audio.size == 0 and mic_audio.size == 0 and mixed_wav_path:
            sys_audio = load_wav_mono_16k_readonly(mixed_wav_path)
            mixed_only = True

        # 1. Silero VAD + RMS silence floor per track
        if progress_callback:
            progress_callback("Running Silero VAD speech segmentation...")
        sys_chunks = detect_vad_speech_chunks(sys_audio)
        mic_chunks = detect_vad_speech_chunks(mic_audio)

        bleed_stats = {
            "mic_chunks_total": len(mic_chunks),
            "mic_chunks_suppressed_bleed": 0,
            "mic_chunks_kept": len(mic_chunks),
        }
        if echo_bleed_suppression and sys_audio.size > 0 and mic_chunks:
            mic_chunks, bleed_stats = suppress_mic_echo_bleed(mic_audio, sys_audio, mic_chunks)
            logger.info(
                "Echo-bleed filter: %d/%d mic chunks suppressed as speaker bleed, %d genuine mic chunks kept.",
                bleed_stats["mic_chunks_suppressed_bleed"],
                bleed_stats["mic_chunks_total"],
                bleed_stats["mic_chunks_kept"],
            )

        # 2. Diarization-First Turn-Guided Chunking (unloads PyAnnote/WeSpeaker cleanly before ASR loads)
        # Running diarization before Cohere splits cross-speaker VAD chunks cleanly at speaker-change boundaries
        # while keeping peak RAM low because diarization models are unloaded + gc.collect() before ASR loads.
        diar_turns: List[Dict[str, Any]] = []
        diar_stats: Dict[str, Any] = {"enabled": False, "fallback_reason": "Diarization disabled"}
        if diarization_enabled and sys_audio.size >= int(1.0 * SR) and not (cancel_check and cancel_check()):
            if progress_callback:
                progress_callback("Running neural speaker diarization (PyAnnote + WeSpeaker)...")
            diar_turns, diar_stats = self._run_diarization(
                sys_audio,
                threshold=diarization_threshold,
                min_cluster_sec=DEFAULT_MIN_CLUSTER_SEC,
                cancel_check=cancel_check,
                expected_remote_count=expected_remote_count,
                extract_voiceprints=extract_voiceprints,
            )
            if diar_turns and sys_chunks:
                before_cnt = len(sys_chunks)
                sys_chunks = align_vad_chunks_with_diarization(sys_audio, sys_chunks, diar_turns)
                if len(sys_chunks) != before_cnt:
                    logger.info(
                        "Turn-guided chunking split system VAD chunks along speaker boundaries: %d -> %d chunks",
                        before_cnt,
                        len(sys_chunks),
                    )

        if cancel_check and cancel_check():
            return []

        # 3. Load Cohere Transcribe 2B once & decode chunks chronologically
        self._ensure_asr_loaded()
        total_chunks = len(sys_chunks) + len(mic_chunks)
        done_chunks = 0

        raw_segments: List[Dict[str, Any]] = []
        track_chunk_counts = {"system": len(sys_chunks), "mic": len(mic_chunks)}
        track_decoded_counts = {"system": 0, "mic": 0}
        track_dropped_counts = {"system": 0, "mic": 0}

        def _decode_track(
            audio_arr: np.ndarray,
            chunks: List[Dict[str, Any]],
            track_name: str,
            base_speaker: str,
        ) -> None:
            nonlocal done_chunks
            for ch in chunks:
                if cancel_check and cancel_check():
                    return
                while pause_check and pause_check():
                    if cancel_check and cancel_check():
                        return
                    time.sleep(0.2)

                sl = audio_arr[int(ch["start_sample"]) : int(ch["end_sample"])]
                raw_txt = self._transcribe_chunk(sl)
                if (os.cpu_count() or 4) <= 8:
                    time.sleep(0.005)
                done_chunks += 1
                if progress_callback and (done_chunks == 1 or done_chunks % 10 == 0 or done_chunks == total_chunks):
                    progress_callback(f"Transcribing English speech ({done_chunks}/{max(1, total_chunks)} chunks)...")

                dur_s = max(0.05, float(ch["end_sec"]) - float(ch["start_sec"]))
                # Preserve true verbatim ASR output in `raw_text` BEFORE repetition tail trimming
                verbatim_raw = str(raw_txt or "").strip()
                cleaned_raw = clean_repetition_tail(verbatim_raw).strip()
                if not cleaned_raw or is_hallucination(cleaned_raw, duration_sec=dur_s):
                    track_dropped_counts[track_name] += 1
                    continue

                seg_hist: List[Dict[str, Any]] = []
                if cleaned_raw != verbatim_raw:
                    seg_hist.append({"stage": "repetition_tail_clean", "from_len": len(verbatim_raw), "to_len": len(cleaned_raw)})

                track_decoded_counts[track_name] += 1
                raw_segments.append(
                    {
                        "start_time": round(float(ch["start_sec"]), 2),
                        "end_time": round(float(ch["end_sec"]), 2),
                        "speaker": base_speaker,
                        "source_track": "mixed" if mixed_only else track_name,
                        "raw_text": verbatim_raw,
                        "normalized_text": cleaned_raw,
                        "corrected_text": cleaned_raw if cleaned_raw != verbatim_raw else "",
                        "text": cleaned_raw,
                        "processing_history": seg_hist,
                        "confidence": 0.94,
                        "asr_model": self.MODEL_ID,
                        "asr_backend": self.BACKEND_ID,
                        "asr_device": "cpu",
                        "asr_compute_type": "int8",
                        "detected_language": "en",
                        "transcript_stage": "final",
                        "transcript_state": "final",
                    }
                )

        try:
            _decode_track(sys_audio, sys_chunks, "system", remote_speaker_label or "Speaker 1")
            if not (cancel_check and cancel_check()):
                _decode_track(mic_audio, mic_chunks, "mic", mic_speaker_label)
        finally:
            self.unload()

        if cancel_check and cancel_check():
            return []

        if asr_checkpoint_callback is not None and raw_segments:
            try:
                # Save chronologically sorted, indexed, alias-mapped segments so checkpoint recovery is clean
                ck_aliases = dict(speaker_aliases or {})
                ck_segs = sorted(
                    [
                        dict(s, speaker=ck_aliases.get(str(s.get("speaker", "")), str(s.get("speaker", ""))))
                        for s in raw_segments
                    ],
                    key=lambda s: (float(s["start_time"]), float(s["end_time"])),
                )
                for ck_i, ck_s in enumerate(ck_segs):
                    ck_s["segment_index"] = ck_i
                asr_checkpoint_callback(ck_segs)
            except Exception as ck_exc:
                logger.debug("ASR checkpoint callback skipped: %s", ck_exc)

        # Fallback voiceprint centroid extraction for single-speaker calls when diarization
        # was disabled or produced 0 turns on short audio, so voiceprint matching still works
        if (
            extract_voiceprints
            and not diar_stats.get("cluster_profiles")
            and sys_chunks
            and sys_audio.size >= int(1.5 * SR)
            and not (cancel_check and cancel_check())
        ):
            try:
                dia_dir = self.model_manager.get_artifact_dir("meeting_diarization")
                wespeaker_path = dia_dir / "wespeaker_en_voxceleb_resnet34_LM.onnx"
                if wespeaker_path.is_file():
                    from voxlocal.engine.speaker_intelligence import extract_cluster_embeddings

                    synth_turns = [
                        {
                            "start_sec": float(ch["start_sec"]),
                            "end_sec": float(ch["end_sec"]),
                            "speaker": "Speaker 1",
                        }
                        for ch in sys_chunks
                    ]
                    fb_profiles = extract_cluster_embeddings(
                        sys_audio,
                        synth_turns,
                        str(wespeaker_path),
                        num_threads=min(4, self.num_threads),
                    )
                    if fb_profiles:
                        diar_stats["cluster_profiles"] = {
                            lbl: {
                                "raw_label": str(p.get("raw_label") or lbl),
                                "speech_sec": round(float(p.get("speech_sec") or 0.0), 2),
                                "turn_count": int(p.get("turn_count") or 0),
                                "embedding_b64": str(p.get("embedding_b64") or ""),
                                "embedding_dim": int(p.get("embedding_dim") or 0),
                            }
                            for lbl, p in fb_profiles.items()
                        }
            except Exception as fb_vp_exc:
                logger.debug("Fallback single-speaker voiceprint extraction skipped: %s", fb_vp_exc)

        self.last_diarization_stats = diar_stats

        # Assign speaker labels + apply persistent speaker aliases
        aliases = dict(speaker_aliases or {})
        use_diar_turns = bool(diar_turns) and int(diar_stats.get("num_clusters_final", 0)) >= 1
        for seg in raw_segments:
            if seg["source_track"] in ("system", "mixed"):
                if use_diar_turns:
                    spk = assign_speaker_to_segment(
                        float(seg["start_time"]),
                        float(seg["end_time"]),
                        diar_turns,
                        default_speaker=remote_speaker_label or "Speaker 1",
                    )
                    raw_cluster_lbl = spk
                    # If 1 remote speaker & caller passed an explicit person name (1-on-1 call), keep explicit name
                    # ONLY when the user hasn't already defined a custom speaker_alias for this cluster.
                    if (
                        diar_stats.get("num_clusters_final", 0) == 1
                        and spk not in aliases
                        and remote_speaker_label
                        and remote_speaker_label != "Speaker 1"
                    ):
                        spk = remote_speaker_label
                else:
                    raw_cluster_lbl = "Speaker 1"
                    spk = remote_speaker_label or "Speaker 1"
                seg["raw_speaker"] = raw_cluster_lbl
            else:
                spk = mic_speaker_label
                seg["raw_speaker"] = mic_speaker_label
            seg["speaker"] = aliases.get(spk, spk)

        raw_segments.sort(key=lambda s: (float(s["start_time"]), float(s["end_time"])))

        # 4. Meeting-level two-tier context-gated domain glossary + conservative sentence reconstruction
        #    & punctuation polish (strictly keeps `raw_text` immutable and logs audit `processing_history_json`).
        glossary_stats: Dict[str, Any] = {}
        try:
            from voxlocal.engine.domain_glossary import apply_glossary_and_reconstruct_segments

            raw_segments, glossary_stats = apply_glossary_and_reconstruct_segments(
                raw_segments,
                vocabulary=vocabulary,
                glossary_items=glossary_items,
                enable_glossary=bool(glossary_correction),
                enable_reconstruction=True,
            )
        except Exception as g_exc:
            logger.debug("Domain glossary / reconstruction pass skipped: %s", g_exc)
            for idx, seg in enumerate(raw_segments):
                seg["segment_index"] = idx

        elapsed_total = round(time.perf_counter() - t_all0, 2)
        track_stats: Dict[str, Any] = {
            "pipeline": "post_call_cohere_en_int8",
            "elapsed_sec": elapsed_total,
            "audio_duration_sec": round(max(sys_audio.size, mic_audio.size) / SR, 2),
            "system_chunks": track_chunk_counts["system"],
            "mic_chunks_total": bleed_stats["mic_chunks_total"],
            "mic_chunks_suppressed_bleed": bleed_stats["mic_chunks_suppressed_bleed"],
            "mic_chunks_kept": bleed_stats["mic_chunks_kept"],
            "decoded_segments": len(raw_segments),
            "dropped_hallucinations_or_empty": track_dropped_counts["system"] + track_dropped_counts["mic"],
            "diarization": diar_stats,
            "domain_glossary": glossary_stats,
        }
        if sys_audio.size > 0 and not mixed_only:
            track_stats["system"] = {
                "samples_captured": int(sys_audio.size),
                "samples_processed": int(sys_audio.size),
                "cursor_sec": round(float(sys_audio.size) / SR, 3),
                "cancelled": False,
            }
        if mic_audio.size > 0:
            track_stats["mic"] = {
                "samples_captured": int(mic_audio.size),
                "samples_processed": int(mic_audio.size),
                "cursor_sec": round(float(mic_audio.size) / SR, 3),
                "cancelled": False,
            }
        if mixed_only and sys_audio.size > 0:
            track_stats["mixed"] = {
                "samples_captured": int(sys_audio.size),
                "samples_processed": int(sys_audio.size),
                "cursor_sec": round(float(sys_audio.size) / SR, 3),
                "cancelled": False,
            }
        self.last_track_stats = track_stats
        logger.info(
            "Post-call Cohere EN pipeline finished in %.2fs -> %d segments (%d bleed suppressed, %s speakers)",
            elapsed_total,
            len(raw_segments),
            bleed_stats["mic_chunks_suppressed_bleed"],
            diar_stats.get("num_clusters_final", 1),
        )
        return raw_segments
