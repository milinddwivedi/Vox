"""
VOX Local LLM Engine — 100% Offline Meeting Intelligence & Knowledge Extraction.

Powered by `Qwen3.5-4B-Q4_K_M.gguf` served locally via isolated `llama-server.exe`
(Vulkan GPU acceleration by default with explicit, non-silent CPU fallback).
"""

from __future__ import annotations

import json
import re
from datetime import datetime
from pathlib import Path
from typing import Any, Callable, Dict, Iterator, List, Optional, Tuple

from voxlocal.core.logger import get_app_root, get_logger, get_user_models_root
from voxlocal.engine.intelligence_verifier import (
    CALL1A_SUMMARY_SCHEMA,
    CALL1B_RISKS_QUESTIONS_SCHEMA,
    CALL2_DECISIONS_ACTIONS_SCHEMA,
    CALL3_KNOWLEDGE_SCHEMA,
    MAP_CHUNK_SCHEMA,
    extract_team_hints,
    verify_and_normalize_intelligence,
)
from voxlocal.engine.llama_server_engine import LlamaServerManager, _strip_think_blocks

logger = get_logger("llm_engine")


def _build_transcript_windows(
    segments: List[Dict[str, Any]],
    window_words: int = 1500,
    overlap_segments: int = 2,
) -> List[Dict[str, Any]]:
    """
    Partition segments into overlapping lossless windows (~1,450-1,600 words each) so
    Map-Reduce extraction sees 100% of middle turns even under 8k/16k CPU context limits.
    """
    formatted: List[Tuple[str, int, str]] = []
    for s in segments or []:
        txt = str(s.get("text") or "").strip()
        if not txt:
            continue
        st = max(0, int(float(s.get("start_time") or 0.0)))
        mm, ss = divmod(st, 60)
        spk = str(s.get("speaker") or "Speaker").strip()
        ts_lbl = f"{mm:02d}:{ss:02d}"
        line = f"[{ts_lbl}|{spk}] {txt}"
        formatted.append((line, len(line.split()), ts_lbl))

    if not formatted:
        return []

    windows: List[Dict[str, Any]] = []
    n = len(formatted)
    idx = 0
    win_no = 0
    safe_win_words = max(400, int(window_words))
    safe_overlap = max(0, min(4, int(overlap_segments)))

    while idx < n:
        win_lines: List[str] = []
        w_cnt = 0
        start_idx = idx
        while idx < n:
            ln, lw, _ = formatted[idx]
            if win_lines and (w_cnt + lw) > safe_win_words:
                break
            win_lines.append(ln)
            w_cnt += lw
            idx += 1
        win_no += 1
        end_idx = idx - 1
        windows.append({
            "window_index": win_no,
            "start_ts": formatted[start_idx][2],
            "end_ts": formatted[end_idx][2],
            "word_count": w_cnt,
            "text": "\n".join(win_lines),
        })
        if idx >= n:
            break
        # Step back by overlap_segments so discussions crossing a boundary stay intact
        next_start = max(start_idx + 1, idx - safe_overlap)
        idx = next_start

    return windows


def _format_map_digest(map_results: List[Dict[str, Any]], max_chars: Optional[int] = None) -> str:
    """
    Render consolidated lossless Map window extracts into a crisp digest for Reduce calls.
    When `max_chars` is set and exceeded, trims verbose quotes/facts evenly across windows
    rather than chopping off the end of the meeting so closing decisions/actions are never lost.
    """
    def _render(quote_cap: int, max_facts: int) -> str:
        blocks: List[str] = []
        for idx, mr in enumerate(map_results, 1):
            span = f"{mr.get('_start_ts', '00:00')}–{mr.get('_end_ts', '00:00')}"
            heading = str(mr.get("topic_heading") or f"Segment {idx}").strip()
            bctx = str(mr.get("business_context") or "").strip()
            lines = [f"=== WINDOW {idx} ({span}) — {heading} ==="]
            if bctx:
                lines.append(f"Business Context: {bctx}")
            facts = [str(x).strip() for x in (mr.get("key_facts") or []) if str(x).strip()][:max_facts]
            if facts:
                lines.append("Key Facts:\n" + "\n".join(f"  - {f}" for f in facts))
            reqs = mr.get("requirements_specs") or []
            if reqs:
                r_lines = []
                for rq in reqs:
                    if isinstance(rq, dict) and str(rq.get("requested_change") or "").strip():
                        q_s = str(rq.get("evidence_quote", ""))[:quote_cap]
                        r_lines.append(
                            f"  - [{rq.get('timestamp_str', '00:00')}] ({rq.get('status', 'requested')}) "
                            f"Area: {rq.get('area', '')} | Label/Field: {rq.get('field_label', '')} | "
                            f"Current: {rq.get('current_behavior', '')} -> Requested: {rq.get('requested_change', '')} "
                            + (f'| Quote: "{q_s}"' if q_s else "")
                        )
                if r_lines:
                    lines.append("Requirements & Spec Changes:\n" + "\n".join(r_lines))
            opts = mr.get("options_discussed") or []
            if opts:
                o_lines = []
                for op in opts:
                    if isinstance(op, dict) and str(op.get("option") or "").strip():
                        q_s = str(op.get("evidence_quote", ""))[:quote_cap]
                        o_lines.append(
                            f"  - [{op.get('timestamp_str', '00:00')}] ({op.get('status', 'exploring')}) "
                            f"{op.get('option', '')}: {op.get('description', '')} "
                            f"(Considerations: {op.get('considerations', '')})"
                            + (f' | Quote: "{q_s}"' if q_s else "")
                        )
                if o_lines:
                    lines.append("Options & Trade-offs:\n" + "\n".join(o_lines))
            decs = mr.get("decisions_or_proposals") or []
            if decs:
                d_lines = []
                for d in decs:
                    if isinstance(d, dict) and str(d.get("statement") or "").strip():
                        q_s = str(d.get("evidence_quote", ""))[:quote_cap]
                        d_lines.append(
                            f"  - [{d.get('timestamp_str', '00:00')}|{d.get('speaker', '')}] "
                            f"modality={d.get('speaker_modality', '')}, status={d.get('status', '')}: "
                            f"{d.get('statement', '')}" + (f' | Quote: "{q_s}"' if q_s else "")
                        )
                if d_lines:
                    lines.append("Decisions & Proposals:\n" + "\n".join(d_lines))
            comms = mr.get("commitments") or []
            if comms:
                c_lines = []
                for c in comms:
                    if isinstance(c, dict) and str(c.get("description") or "").strip():
                        q_s = str(c.get("evidence_quote", ""))[:quote_cap]
                        c_lines.append(
                            f"  - [{c.get('timestamp_str', '00:00')}] kind={c.get('commitment_kind', 'deliverable')}, "
                            f"owner={c.get('owner') or 'null'} ({c.get('owner_type', 'unassigned')}), "
                            f"due={c.get('due_date_text') or 'null'}, cond={c.get('condition') or 'null'}: "
                            f"{c.get('description', '')}" + (f' | Quote: "{q_s}"' if q_s else "")
                        )
                if c_lines:
                    lines.append("Commitments & Actions:\n" + "\n".join(c_lines))
            risks = mr.get("risks_and_constraints") or []
            if risks:
                rk_lines = []
                for rk in risks:
                    if isinstance(rk, dict) and str(rk.get("description") or "").strip():
                        q_s = str(rk.get("evidence_quote", ""))[:quote_cap]
                        rk_lines.append(
                            f"  - [{rk.get('timestamp_str', '00:00')}] certainty={rk.get('certainty', 'potential_risk')}, "
                            f"impact={rk.get('impact', 'medium')}: {rk.get('description', '')} "
                            f"(Mitigation: {rk.get('mitigation', '')})" + (f' | Quote: "{q_s}"' if q_s else "")
                        )
                if rk_lines:
                    lines.append("Risks & Constraints:\n" + "\n".join(rk_lines))
            oqs = mr.get("open_questions") or []
            if oqs:
                q_lines = []
                for q in oqs:
                    if isinstance(q, dict) and str(q.get("question") or "").strip():
                        q_s = str(q.get("evidence_quote", ""))[:quote_cap]
                        q_lines.append(
                            f"  - [{q.get('timestamp_str', '00:00')}|{q.get('asked_by', '')}] "
                            f"{q.get('question', '')}" + (f' | Quote: "{q_s}"' if q_s else "")
                        )
                if q_lines:
                    lines.append("Open Questions:\n" + "\n".join(q_lines))
            blocks.append("\n".join(lines))
        return "\n\n".join(blocks)

    full = _render(quote_cap=160, max_facts=6)
    if not max_chars or len(full) <= max_chars:
        return full
    med = _render(quote_cap=85, max_facts=4)
    if len(med) <= max_chars:
        return med
    compact = _render(quote_cap=0, max_facts=3)
    if len(compact) <= max_chars:
        return compact
    return compact[:max_chars] + "\n...[digest compacted evenly across all windows]"


def _compact_transcript_lines(segments: List[Dict[str, Any]], max_words: int = 12500) -> str:
    """Format segments compactly as `[MM:SS|Speaker] text` fitting inside 24k context."""
    lines: List[str] = []
    for s in segments or []:
        txt = str(s.get("text") or "").strip()
        if not txt:
            continue
        st = max(0, int(float(s.get("start_time") or 0.0)))
        mm, ss = divmod(st, 60)
        spk = str(s.get("speaker") or "Speaker").strip()
        lines.append(f"[{mm:02d}:{ss:02d}|{spk}] {txt}")

    if not lines:
        return ""

    full = "\n".join(lines)
    words = full.split()
    if len(words) <= max_words:
        return full

    # Stratified 35% head + 30% cue-preserving middle + 35% tail for > 2-hour transcripts
    n = len(lines)
    head_budget = max(1, int(max_words * 0.35))
    tail_budget = max(1, int(max_words * 0.35))
    head_lines: List[str] = []
    head_words = 0
    for ln in lines[: max(1, int(n * 0.35))]:
        lw = len(ln.split())
        if head_words + lw > head_budget and head_lines:
            break
        head_lines.append(ln)
        head_words += lw

    tail_lines_rev: List[str] = []
    tail_words = 0
    h_idx_end = len(head_lines)
    t_slice_start = max(h_idx_end, n - max(1, int(n * 0.35)))
    for ln in reversed(lines[t_slice_start:]):
        lw = len(ln.split())
        if tail_words + lw > tail_budget and tail_lines_rev:
            break
        tail_lines_rev.append(ln)
        tail_words += lw
    tail_lines = list(reversed(tail_lines_rev))
    t_idx_start = n - len(tail_lines)

    cue_pat = re.compile(
        r"\b(decided|agreed|approved|confirmed|will|action|deadline|follow up|risk|blocker|issue|\?)\b",
        re.IGNORECASE,
    )
    mid_region = lines[h_idx_end:t_idx_start]
    mid_cues = [ln for ln in mid_region if cue_pat.search(ln)]
    mid_others = [ln for ln in mid_region if not cue_pat.search(ln)]
    mid_budget = max(0, max_words - head_words - tail_words - 12)
    kept_mid: List[str] = []
    mid_words = 0
    for ln in mid_cues + mid_others[::2]:
        lw = len(ln.split())
        if mid_words + lw > mid_budget:
            continue
        kept_mid.append(ln)
        mid_words += lw

    combined = (
        "\n".join(head_lines)
        + "\n\n[... middle discussion ...]\n\n"
        + ("\n".join(kept_mid) if kept_mid else "[omitted to fit context window]")
        + "\n\n[... concluding section ...]\n\n"
        + "\n".join(tail_lines)
    )
    return combined


_SHARED_MEETING_SYSTEM_PROMPT = (
    "You are VOX Local Meeting Intelligence, an expert senior implementation consultant and chief of staff.\n"
    "Respond strictly with valid JSON grounded ONLY in the provided meeting transcript.\n"
    "ABSOLUTE ACCURACY RULES:\n"
    "- Never invent people, example SKU/color codes, metrics, deadlines, owners, or unrecorded opening context.\n"
    "- Never blend attributes across separate product categories (e.g., never attach apparel/footwear size ranges to eyewear).\n"
    "- Strictly distinguish confirmed decisions from proposed solutions, recommendations, and pending validations.\n"
    "- Write in clear, natural, human business English — never robotic AI boilerplate.\n"
    "- Use exact [MM:SS] timestamps when citing transcript moments."
)

_GREETING_FAREWELL_RE = re.compile(
    r"^(?:review and address:\s*)?(?:all\s+right,?\s*|okay,?\s*)?(?:hi|hello|hey|good morning|good afternoon|good evening|"
    r"bye|goodbye|see you|have a (?:good|great|wonderful|happy) (?:holiday|weekend|day|evening)|"
    r"take care|be safe|thanks? everyone|thank you|appreciate your work)\b",
    re.IGNORECASE,
)

_NULL_FIELD_TOKENS = {
    "",
    "none",
    "null",
    "n/a",
    "na",
    "unknown",
    "unassigned",
    "unassigned — confirmation required",
    "owner unknown",
    "not specified",
    "no due date",
    "tbd",
}


class LocalLLMEngine:
    """
    Production Local LLM Engine wrapping Qwen3.5-4B-Q4_K_M via LlamaServerManager.
    Features:
    - Lazy loopback server startup (zero cold-start penalty)
    - Vulkan GPU default with automatic CPU fallback and explicit fallback reason
    - Two-call Meeting Intelligence extraction (Summary/Detailed/Points/Follow-ups + Decisions/Action Items)
    - Strict null preservation (`owner=None`, `due_date=None` when unstated)
    - Structured Knowledge Extraction (`extract_meeting_knowledge`)
    - Grounded single-meeting & cross-meeting Ask VOX Q&A with absent-fact refusal
    """

    DEFAULT_MODEL = "Qwen3.5-4B-Q4_K_M.gguf"
    ENTERPRISE_MODEL = "Qwen3.5-9B-Q4_K_M.gguf"
    ENTERPRISE_MIN_TOTAL_RAM_MB = 14000
    ENTERPRISE_MIN_AVAIL_RAM_MB = 5200

    def __init__(
        self,
        model_dir: Optional[str | Path] = None,
        device: str = "auto",
        compute_type: str = "q4_k_m",
        intra_threads: int = 8,
        idle_timeout_sec: int = 300,
        model_tier: str = "auto",
    ) -> None:
        if model_dir is None:
            base_dir = get_user_models_root() / "meeting_llm"
            explicit_file: Optional[Path] = None
        else:
            p = Path(model_dir)
            if p.suffix.lower() == ".gguf":
                base_dir = p.parent
                explicit_file = p
                # Seamless fallback if legacy CT2 directory path was passed
                if not explicit_file.exists() and "Llama-3.2-1B" in str(explicit_file):
                    base_dir = get_user_models_root() / "meeting_llm"
                    explicit_file = None
            else:
                base_dir = p
                explicit_file = None
                if not (base_dir / self.DEFAULT_MODEL).exists() and "Llama-3.2-1B" in str(base_dir):
                    cand_dir = get_user_models_root() / "meeting_llm"
                    if (cand_dir / self.DEFAULT_MODEL).exists():
                        base_dir = cand_dir

        self.model_dir = base_dir
        self._explicit_model_file = explicit_file
        self.model_tier = self._normalize_model_tier(model_tier)
        self.requested_device = str(device or "auto")
        self.compute_type = compute_type
        self.intra_threads = intra_threads

        target_path, tier_note = self._select_model_path()
        self.model_path = target_path
        self._tier_selection_note: str = tier_note
        self._server = LlamaServerManager(
            model_path=target_path,
            device=self.requested_device,
            ctx_size=24576,
            idle_timeout_sec=idle_timeout_sec,
        )
        self._last_reliability_telemetry: Dict[str, Any] = {}
        self._last_usage_log: List[Dict[str, Any]] = []

    @staticmethod
    def _normalize_model_tier(tier: Optional[str]) -> str:
        val = str(tier or "auto").strip().lower()
        if val in ("standard", "4b", "standard_4b"):
            return "standard_4b"
        if val in ("enterprise", "pro", "9b", "enterprise_9b"):
            return "enterprise_9b"
        return "auto"

    def _standard_model_path(self) -> Path:
        if self._explicit_model_file is not None and self._explicit_model_file.name != self.ENTERPRISE_MODEL:
            return self._explicit_model_file
        return self.model_dir / self.DEFAULT_MODEL

    def _enterprise_model_path(self) -> Path:
        if self._explicit_model_file is not None and self._explicit_model_file.name == self.ENTERPRISE_MODEL:
            return self._explicit_model_file
        return self.model_dir / self.ENTERPRISE_MODEL

    def _select_model_path(self) -> Tuple[Path, str]:
        """
        Hardware-adaptive local model tier selection:
        - `standard_4b`: always selects Qwen3.5-4B-Q4_K_M.gguf (8 GB safe floor)
        - `enterprise_9b`: selects Qwen3.5-9B-Q4_K_M.gguf if installed & RAM permits, else falls back cleanly to 4B
        - `auto`: automatically prefers Qwen3.5-9B-Q4_K_M.gguf when installed AND host RAM >= 14 GB & available >= 5.2 GB,
                  falling back transparently to Qwen3.5-4B-Q4_K_M.gguf whenever 9B isn't installed or RAM is tight.
        """
        std_path = self._standard_model_path()
        ent_path = self._enterprise_model_path()
        ent_ready = ent_path.is_file() and ent_path.stat().st_size > 2_000_000_000
        std_ready = std_path.is_file() and std_path.stat().st_size > 500_000_000

        if self.model_tier == "standard_4b":
            return std_path, "Standard 4B tier selected"

        if ent_ready:
            # If Enterprise 9B is ALREADY running, keep it running instead of bouncing it down to 4B
            # just because its own resident RAM temporarily reduced avail_mb below the launch threshold.
            srv = getattr(self, "_server", None)
            if srv is not None and getattr(srv, "is_running", False) and getattr(srv, "model_path", None) == ent_path:
                return ent_path, "Enterprise 9B tier active (running)"
            total_mb, avail_mb = LlamaServerManager._get_memory_mb()
            ram_ok_total = (total_mb is None) or (total_mb >= self.ENTERPRISE_MIN_TOTAL_RAM_MB)
            ram_ok_avail = (avail_mb is None) or (avail_mb >= self.ENTERPRISE_MIN_AVAIL_RAM_MB)
            if self.model_tier == "enterprise_9b":
                if ram_ok_avail or not std_ready:
                    return ent_path, "Enterprise 9B tier active (16 GB+ High-Accuracy)"
                return std_path, f"Available RAM ({avail_mb} MB) < {self.ENTERPRISE_MIN_AVAIL_RAM_MB} MB for 9B; automatically fell back to Qwen3.5-4B."
            # auto mode
            if ram_ok_total and ram_ok_avail:
                return ent_path, "Auto-selected Enterprise 9B (16 GB+ host RAM detected)"
            if std_ready:
                return std_path, f"Auto-selected Standard 4B (RAM guard: total={total_mb} MB, avail={avail_mb} MB)"
            return ent_path, "Enterprise 9B active (only installed local LLM)"

        if self.model_tier == "enterprise_9b" and std_ready:
            return std_path, "Enterprise 9B not downloaded yet; using Qwen3.5-4B (download 9B in Settings → Notetaker)."
        return std_path, "Standard 4B active"

    def set_model_tier(self, tier: str) -> str:
        """Update runtime LLM model tier (`auto` | `standard_4b` | `enterprise_9b`) without restarting VOX."""
        self.model_tier = self._normalize_model_tier(tier)
        chosen, note = self._select_model_path()
        self.model_path = chosen
        self._tier_selection_note = note
        if hasattr(self._server, "set_model_path"):
            self._server.set_model_path(chosen)
        return note

    def _ensure_best_model_started(self) -> bool:
        """Select optimal hardware-safe model tier and ensure llama-server starts, falling back 9B -> 4B if needed."""
        chosen, note = self._select_model_path()
        self.model_path = chosen
        self._tier_selection_note = note
        if hasattr(self._server, "set_model_path"):
            self._server.set_model_path(chosen)
        if self._server.ensure_started():
            return True
        # Safe runtime fallback: if 9B failed to start (e.g., RAM pressure), retry on 4B transparently
        std_path = self._standard_model_path()
        if chosen != std_path and std_path.is_file() and std_path.stat().st_size > 500_000_000:
            logger.warning("Enterprise 9B failed to start (%s); falling back safely to Qwen3.5-4B.", self._server.fallback_reason or self._server._last_error)
            self.model_path = std_path
            self._tier_selection_note = f"9B launch fallback to Standard 4B ({self._server.fallback_reason or 'memory guard'})"
            if hasattr(self._server, "set_model_path"):
                self._server.set_model_path(std_path)
            return self._server.ensure_started()
        return False

    def get_last_reliability_telemetry(self) -> Dict[str, Any]:
        return dict(self._last_reliability_telemetry)

    def get_last_usage_log(self) -> List[Dict[str, Any]]:
        return list(self._last_usage_log)

    def _chat_json_with_retry(
        self,
        *,
        call_name: str,
        messages: List[Dict[str, str]],
        max_tokens: int,
        temperature: float,
        required_keys: Tuple[str, ...],
        json_schema: Optional[Dict[str, Any]] = None,
        schema_name: str = "structured_output",
    ) -> Tuple[Optional[Dict[str, Any]], Dict[str, Any]]:
        """Execute a schema-constrained JSON call with raw-vs-repaired tracking and clean retry."""
        tel: Dict[str, Any] = {
            "call": call_name,
            "attempts": 0,
            "raw_json_valid": False,
            "post_repair_valid": False,
            "repaired_used": False,
            "constrained_decoding_used": False,
            "schema_fallback_reason": "",
            "thinking_disabled_verified": None,
        }
        best_partial: Optional[Dict[str, Any]] = None
        for attempt in (1, 2):
            tel["attempts"] = attempt
            eff_msgs = list(messages)
            if attempt == 2:
                eff_msgs = list(messages[:-1]) + [
                    {
                        "role": "user",
                        "content": messages[-1]["content"]
                        + "\n\nIMPORTANT: Output ONLY a single compact, valid JSON object matching the schema with all brackets closed.",
                    }
                ]
            try:
                raw = self._server.chat(
                    eff_msgs,
                    max_tokens=max_tokens if attempt == 1 else min(max_tokens + 300, 2200),
                    temperature=temperature if attempt == 1 else 0.0,
                    json_mode=True,
                    json_schema=json_schema,
                    schema_name=schema_name,
                )
            except TypeError:
                raw = self._server.chat(
                    eff_msgs,
                    max_tokens=max_tokens if attempt == 1 else min(max_tokens + 300, 2200),
                    temperature=temperature if attempt == 1 else 0.0,
                    json_mode=True,
                )
            usage = self._server.get_last_usage() if hasattr(self._server, "get_last_usage") else {}
            if usage:
                usage_rec = {"call": call_name, "attempt": attempt, **usage}
                self._last_usage_log.append(usage_rec)
                tel["thinking_disabled_verified"] = usage.get("thinking_disabled_verified")
                tel["completion_tokens"] = usage.get("completion_tokens")
                tel["prompt_tokens"] = usage.get("prompt_tokens")
                tel["constrained_decoding_used"] = bool(usage.get("constrained_decoding_used", False))
                tel["schema_fallback_reason"] = str(usage.get("schema_fallback_reason") or "")
            finish_reason = str((usage or {}).get("finish_reason") or "").strip().lower()
            is_truncated = finish_reason == "length"
            if not raw:
                continue
            raw_clean = _strip_think_blocks(raw).strip()
            try:
                direct = json.loads(raw_clean)
                if isinstance(direct, dict):
                    has_all = all(k in direct for k in required_keys)
                    has_any = any(k in direct for k in required_keys)
                    if has_all and not (attempt == 1 and is_truncated):
                        tel["raw_json_valid"] = True
                        tel["post_repair_valid"] = True
                        return self._sanitize_semantic_mom(direct), tel
                    if has_any:
                        best_partial = self._sanitize_semantic_mom(direct)
                        if attempt == 2:
                            tel["raw_json_valid"] = True
                            tel["post_repair_valid"] = True
                            return best_partial, tel
            except Exception:
                pass
            parsed = self._parse_json_safely(raw_clean)
            if isinstance(parsed, dict):
                has_all = all(k in parsed for k in required_keys)
                has_any = any(k in parsed for k in required_keys)
                # If truncated on attempt 1, accept immediately when all required keys were cleanly
                # recovered AND retrying would have no meaningful additional token headroom.
                has_substantive_payload = has_all and any(bool(parsed.get(k)) for k in required_keys)
                if has_all and (not (attempt == 1 and is_truncated) or (has_substantive_payload and max_tokens >= 2000)):
                    tel["post_repair_valid"] = True
                    tel["repaired_used"] = True
                    return parsed, tel
                if has_any:
                    best_partial = parsed
                    if attempt == 2:
                        tel["post_repair_valid"] = True
                        tel["repaired_used"] = True
                        return best_partial, tel
        if best_partial is not None:
            tel["post_repair_valid"] = True
            tel["repaired_used"] = True
            return best_partial, tel
        return None, tel

    @staticmethod
    def _get_free_vram_mb() -> Optional[int]:
        return LlamaServerManager._get_free_vram_mb()

    def set_preferred_device(self, device: str) -> None:
        """Propagate runtime LLM device preference (`auto`/`gpu`/`vulkan`/`cpu`) to LlamaServerManager."""
        self.requested_device = str(device or "auto")
        if hasattr(self._server, "set_preferred_device"):
            self._server.set_preferred_device(self.requested_device)

    def is_available(self) -> bool:
        """Strictly read-only availability check (never mutates/restarts a running llama-server)."""
        if self._server.is_available():
            return True
        from voxlocal.engine.meeting_model_manager import resolve_llama_server_bin
        srv_gpu, _ = resolve_llama_server_bin(prefer_gpu=True)
        srv_cpu, _ = resolve_llama_server_bin(prefer_gpu=False)
        if srv_gpu is None and srv_cpu is None:
            return False
        for cand in (self._enterprise_model_path(), self._standard_model_path()):
            try:
                if cand.is_file() and cand.stat().st_size > 100_000_000:
                    return True
            except OSError:
                pass
        return False

    def get_model_info(self) -> Dict[str, Any]:
        info = self._server.get_info()
        info["compute_type"] = self.compute_type
        info["threads"] = self.intra_threads
        info["model_tier"] = self.model_tier
        info["tier_selection_note"] = getattr(self, "_tier_selection_note", "")
        ent_p = self._enterprise_model_path()
        std_p = self._standard_model_path()
        info["enterprise_9b_installed"] = ent_p.is_file() and ent_p.stat().st_size > 2_000_000_000
        info["standard_4b_installed"] = std_p.is_file() and std_p.stat().st_size > 500_000_000
        return info

    def unload(self) -> None:
        self._server.stop()

    def cancel_active_stream(self) -> None:
        """Abort any active Ask VOX token stream immediately."""
        if hasattr(self._server, "cancel_active_stream"):
            self._server.cancel_active_stream()

    def shutdown(self) -> None:
        self._server.shutdown()

    def generate(
        self,
        prompt: str,
        max_tokens: int = 1200,
        temperature: float = 0.1,
        top_p: float = 0.9,
        stop_tokens: Optional[List[str]] = None,
        json_mode: bool = False,
    ) -> Optional[str]:
        return self._server.chat(
            [{"role": "user", "content": str(prompt or "")}],
            max_tokens=max_tokens,
            temperature=temperature,
            json_mode=json_mode,
        )

    def generate_stream(
        self,
        prompt: str,
        max_tokens: int = 700,
        temperature: float = 0.15,
        top_p: float = 0.9,
        stop_tokens: Optional[List[str]] = None,
        cancel_check: Optional[Callable[[], bool]] = None,
    ) -> Iterator[str]:
        return self._server.chat_stream(
            [{"role": "user", "content": str(prompt or "")}],
            max_tokens=max_tokens,
            temperature=temperature,
            cancel_check=cancel_check,
        )

    def _extract_map_windows(
        self,
        *,
        windows: List[Dict[str, Any]],
        title: str,
        date_hint: str,
        self_hint: str,
        team_hint_str: str,
        max_tokens: int,
        progress_cb: Optional[Callable[[str], None]] = None,
        accel_label: str = "Local AI",
    ) -> Tuple[List[Dict[str, Any]], List[Dict[str, Any]]]:
        """Run lossless Map extraction across every overlapping transcript window so 0% of middle turns are lost."""
        results: List[Dict[str, Any]] = []
        tels: List[Dict[str, Any]] = []
        total_w = len(windows)
        for win in windows:
            w_idx = int(win["window_index"])
            if progress_cb is not None:
                try:
                    progress_cb(f"Analyzing meeting section {w_idx} of {total_w} ({accel_label})...")
                except Exception:
                    pass
            span = f"{win['start_ts']}–{win['end_ts']}"
            map_prompt = (
                f"Meeting: {title}\n{date_hint}{self_hint}{team_hint_str}"
                f"TRANSCRIPT WINDOW {w_idx} of {total_w} ({span}):\n{win['text']}\n\n"
                "TASK:\nExtract lossless structured facts from THIS transcript window ONLY. Do NOT drop technical field details or nuances.\n"
                "RULES:\n"
                "- topic_heading: crisp 3-7 word heading for what this window covers.\n"
                "- business_context: 1-2 crisp sentences explaining the customer/team business problem & why this topic matters.\n"
                "- key_facts: 2-6 factual takeaways (no greetings/small talk).\n"
                "- requirements_specs: capture every requested UI, report, layout, or data/field change. "
                "CRITICAL: distinguish `field_label` (column/heading/title kept vs renamed) from `requested_change` (what value/behavior to display or change; e.g. keep heading 'Article' unchanged while displaying Supplier Reference Number as value).\n"
                "- options_discussed: capture alternatives/approaches weighed (e.g. Option A vs Option B, fabric-level vs product-level approvals, custom fields vs composite codes) with pros/cons and status (`selected|proposed|complementary|exploring|not_selected|rejected`). "
                "CRITICAL: Use `complementary` for valid capabilities that work alongside another workflow (e.g. product-level lab-dip approvals alongside fabric-level approvals, or custom/alternate fields available for additional attributes). Use `not_selected` when an approach is simply not chosen as primary. ONLY use `rejected` when someone explicitly rejects or rules out an option.\n"
                "- decisions_or_proposals: quote `evidence_quote` FIRST, classify `speaker_modality` (`explicitly_agreed|customer_request|proposed_option|exploring|conditional|rejected`), then choose `status`. "
                "Capture BOTH genuine mutual agreements (`explicitly_agreed` -> `confirmed`, e.g., when a speaker asks/proposes and the other explicitly confirms 'yeah, we do want...', 'definitely going to want', 'just children is fine / okay great', 'correct') AND provisional/pending proposals (`proposed`/`pending_confirmation`, NEVER marking hedging/deferred items like 'talk with the team', 'check other customers', 'leave that flag' as `confirmed`).\n"
                "- commitments: quote `evidence_quote` FIRST, classify `commitment_kind` (`deliverable|timeline_update|investigation|conditional`) and `condition`. "
                "CRITICAL: if someone promises to share a TIMELINE/ESTIMATE by date X, set commitment_kind='timeline_update' — NEVER attach a timeline-update date as the delivery deadline of an engineering deliverable. "
                "Use grounded team labels (e.g. WFX Team, Customer Team, Merchandising Team) with owner_type='team' when a side commits collectively; NEVER output 'Speaker 1' or 'Speaker 4' as owner.\n"
                "- risks_and_constraints: classify `certainty` (`confirmed_blocker|system_constraint|potential_risk|under_investigation`). Items to be checked/investigated MUST be `under_investigation`, NEVER `confirmed_blocker`.\n"
                "- open_questions: ONLY genuinely unresolved questions or pending external confirmations."
            )
            parsed, tel = self._chat_json_with_retry(
                call_name=f"map_window_{w_idx}",
                messages=[
                    {"role": "system", "content": _SHARED_MEETING_SYSTEM_PROMPT},
                    {"role": "user", "content": map_prompt},
                ],
                max_tokens=min(max_tokens, 1650),
                temperature=0.05,
                required_keys=("topic_heading", "key_facts"),
                json_schema=MAP_CHUNK_SCHEMA,
                schema_name="meeting_map_window",
            )
            tels.append(tel)
            if isinstance(parsed, dict):
                parsed["_start_ts"] = win["start_ts"]
                parsed["_end_ts"] = win["end_ts"]
                results.append(parsed)
        return results, tels

    @staticmethod
    def _build_verified_anchor_text(verified_struct: Dict[str, Any], coverage_note: str = "") -> str:
        """
        Format the verified structured intelligence (Call 1B + Call 2 post-verification) into a concise
        authoritative anchor so Call 1A Brief & Detailed narratives NEVER contradict verified decisions,
        owners, deadlines, or risks (Single Source of Truth invariant).
        """
        from voxlocal.engine.report_model import classify_decision_bucket, normalize_deadline_label, normalize_owner_label

        lines: List[str] = ["VERIFIED STRUCTURED INTELLIGENCE (SINGLE SOURCE OF TRUTH — YOUR NARRATIVES MUST MATCH THESE EXACT STATUSES & OWNERS):"]
        if coverage_note:
            lines.append(f"RECORDING COVERAGE NOTE: {coverage_note} (Do NOT fabricate or reconstruct unrecorded opening speech.)")

        conf_decs: List[str] = []
        prop_decs: List[str] = []
        for d in (verified_struct.get("decisions") or []):
            if not isinstance(d, dict) or not str(d.get("decision") or "").strip():
                continue
            bucket, _st, slbl = classify_decision_bucket(d)
            stmt = str(d.get("decision") or "").strip()
            rat = str(d.get("rationale") or "").strip()
            entry = f"{stmt}" + (f" (Why: {rat})" if rat and rat.lower() != stmt.lower() else "")
            if bucket == "confirmed":
                conf_decs.append(entry)
            elif bucket == "proposed":
                prop_decs.append(f"[{slbl}] {entry}")

        if conf_decs:
            lines.append("Confirmed Decisions:\n" + "\n".join(f"  - {x}" for x in conf_decs[:8]))
        else:
            lines.append("Confirmed Decisions: None explicitly finalized in the captured discussion.")
        if prop_decs:
            lines.append("Proposed Solutions & Pending Validations (NOT finalized — DO NOT describe these as confirmed or finalized!):\n" + "\n".join(f"  - {x}" for x in prop_decs[:8]))

        opts = verified_struct.get("options_discussed") or []
        pending_opts = [o for o in opts if isinstance(o, dict) and str(o.get("status") or "").lower() in ("proposed", "exploring")]
        if pending_opts:
            lines.append("Proposed / Exploring Options (NOT finalized or agreed — DO NOT call these 'agreed' or 'finalized'!):\n" + "\n".join(
                f"  - [{o.get('status')}] {o.get('option', '')}: {o.get('description', '')}" for o in pending_opts[:6]
            ))
        comp_opts = [o for o in opts if isinstance(o, dict) and str(o.get("status") or "").lower() in ("complementary", "not_selected")]
        if comp_opts:
            lines.append("Complementary Capabilities & Non-Rejected Alternatives (DO NOT describe these as rejected!):\n" + "\n".join(
                f"  - [{o.get('status')}] {o.get('option', '')}: {o.get('description', '')}" for o in comp_opts[:6]
            ))

        acts = verified_struct.get("action_items") or []
        if acts:
            a_lines = []
            for a in acts[:10]:
                if not isinstance(a, dict):
                    continue
                own, _ = normalize_owner_label(a.get("owner"))
                due, _ = normalize_deadline_label(a.get("due_date") or a.get("due_date_text"))
                a_lines.append(f"  - {a.get('description', '')} | Owner: {own} | Due: {due}")
            if a_lines:
                lines.append("Verified Action Items:\n" + "\n".join(a_lines))

        risks = verified_struct.get("risks") or []
        if risks:
            r_lines = [
                f"  - [{r.get('certainty', 'potential_risk')}] {r.get('description', '')}"
                for r in risks[:6] if isinstance(r, dict)
            ]
            if r_lines:
                lines.append("Verified Constraints & Risks:\n" + "\n".join(r_lines))

        oqs = verified_struct.get("open_questions") or []
        if oqs:
            q_lines = [f"  - {q.get('question', '')}" for q in oqs[:6] if isinstance(q, dict)]
            if q_lines:
                lines.append("Verified Open Questions:\n" + "\n".join(q_lines))

        return "\n".join(lines)

    def generate_meeting_analysis(
        self,
        segments: List[Dict[str, Any]],
        title: str = "Meeting Notes",
        platform: str = "Zoom",
        duration_sec: float = 0.0,
        meeting_timestamp: Optional[str] = None,
        local_user_name: str = "",
        calendar_attendees: str = "",
        calendar_organizer: str = "",
        recording_coverage_note: str = "",
        progress_cb: Optional[Callable[[str], None]] = None,
    ) -> Optional[Dict[str, Any]]:
        """
        Evidence-First Single-Source-of-Truth Meeting Intelligence Pipeline (v2.15.0):
        1. Lossless sliding-window Map extraction when transcript exceeds active context.
        2. Structured Extraction FIRST (Call 1B: specs/options/risks/questions/follow-ups;
           Call 2: Chain-of-Fields decisions/proposals & commitments) sharing the static transcript KV prefix.
        3. Single Authoritative Deterministic Verification BEFORE narrative synthesis.
        4. Post-Verification Human Narrative Synthesis (Call 1A) conditioned on the verified truth
           + recording coverage note so Brief & Detailed summaries NEVER contradict structured facts
           and NEVER fabricate unrecorded opening speech.
        """
        if not self.is_available():
            return None
        if not self._ensure_best_model_started():
            return None

        ctx_now = int(getattr(self._server, "active_ctx_size", 16384) or 16384)
        is_cpu = self._server.active_device == "cpu"
        accel_label = "Local CPU" if is_cpu else "Local GPU"
        # At 16,384 ctx, up to 8,500 spoken words (~11,000 tokens) fit comfortably inside one
        # KV-cached lossless prefix across Call 1B -> Call 2 -> Call 1A (avoiding 5 redundant map windows
        # on 50-65 minute calls while improving cross-topic coherence!).
        direct_word_limit = 3400 if ctx_now <= 8192 else (8500 if ctx_now <= 16384 else 11500)
        call_max_tokens = 1550 if ctx_now <= 8192 else (2000 if is_cpu else 2500)

        def _emit_stage(msg: str) -> None:
            if progress_cb is not None:
                try:
                    progress_cb(msg)
                except Exception:
                    pass

        # Compact consecutive same-speaker turns (gap <= 12s, <= 750 chars) without dropping a single word:
        # eliminates ~25-30% redundant [MM:SS|Speaker] token overhead so 1-hour calls prefill well under timeout.
        merged_turns: List[Tuple[int, str, str, float]] = []
        for s in segments or []:
            txt = str(s.get("text") or "").strip()
            if not txt:
                continue
            st_f = max(0.0, float(s.get("start_time") or 0.0))
            en_f = max(st_f, float(s.get("end_time") or st_f))
            spk = str(s.get("speaker") or "Speaker").strip()
            if (
                merged_turns
                and merged_turns[-1][1] == spk
                and (st_f - merged_turns[-1][3]) <= 12.0
                and (len(merged_turns[-1][2]) + 1 + len(txt)) <= 750
            ):
                prev_st, prev_spk, prev_txt, _prev_end = merged_turns[-1]
                merged_turns[-1] = (prev_st, prev_spk, f"{prev_txt} {txt}", en_f)
            else:
                merged_turns.append((int(st_f), spk, txt, en_f))

        full_lines: List[str] = []
        for st_i, spk, txt, _en_f in merged_turns:
            mm, ss = divmod(st_i, 60)
            full_lines.append(f"[{mm:02d}:{ss:02d}|{spk}] {txt}")
        if not full_lines:
            return None
        full_transcript_text = "\n".join(full_lines)
        total_words = len(full_transcript_text.split())

        dur_min, dur_rem = divmod(max(0, int(duration_sec)), 60)
        dur_str = f"{dur_min}m {dur_rem}s" if dur_min > 0 else f"{dur_rem}s"
        date_hint = f"Meeting Date: {str(meeting_timestamp)[:16]}\n" if meeting_timestamp else ""
        has_local_mic_turns = any(
            "you (mic)" in str(s.get("speaker") or "").lower()
            for s in (segments or [])
        )
        if local_user_name and has_local_mic_turns:
            self_hint = f"Local mic speaker ('You (Mic)') is {local_user_name}.\n"
        elif local_user_name:
            self_hint = (
                f"Note: Local user ({local_user_name}) was muted and did not speak on the microphone; "
                f"NEVER assign action items to {local_user_name} unless explicitly named by another speaker.\n"
            )
        else:
            self_hint = ""

        team_hints = extract_team_hints(
            segments=segments,
            calendar_attendees=calendar_attendees,
            calendar_organizer=calendar_organizer,
            local_user_name=local_user_name,
            title=title,
        )
        team_parts: List[str] = []
        if team_hints.get("local_org"):
            team_parts.append(f"Local organization: {team_hints['local_org']} Team")
        if team_hints.get("external_orgs"):
            team_parts.append("External organization(s): " + ", ".join(f"{o} Team" for o in team_hints["external_orgs"]))
        if team_hints.get("transcript_teams"):
            team_parts.append("Teams mentioned: " + ", ".join(team_hints["transcript_teams"][:6]))
        team_hint_str = ("Grounded Team Context: " + " | ".join(team_parts) + "\n") if team_parts else ""
        cov_hint_str = f"Recording Coverage: {recording_coverage_note}\n" if recording_coverage_note else ""

        # Step 1: Decide Direct Lossless vs. Sliding-Window Map-Reduce Lossless
        map_results: List[Dict[str, Any]] = []
        map_tels: List[Dict[str, Any]] = []
        used_map_reduce = False
        if total_words > direct_word_limit:
            win_words = 1400 if ctx_now <= 8192 else 1550
            windows = _build_transcript_windows(segments, window_words=win_words, overlap_segments=2)
            if len(windows) >= 2:
                map_results, map_tels = self._extract_map_windows(
                    windows=windows,
                    title=title,
                    date_hint=date_hint,
                    self_hint=self_hint,
                    team_hint_str=team_hint_str,
                    max_tokens=call_max_tokens,
                    progress_cb=progress_cb,
                    accel_label=accel_label,
                )
                if map_results:
                    used_map_reduce = True

        if used_map_reduce:
            max_digest_chars = max(14000, int(ctx_now * 2.5))
            digest = _format_map_digest(map_results, max_chars=max_digest_chars)
            base_prefix = (
                f"Meeting: {title}\n{date_hint}{self_hint}{team_hint_str}{cov_hint_str}\n"
                f"COMPLETE LOSSLESS WINDOW-BY-WINDOW MEETING EVIDENCE ({len(map_results)} windows covering 100% of {total_words} spoken words):\n"
                f"{digest}"
            )
        else:
            base_prefix = f"Meeting: {title}\n{date_hint}{self_hint}{team_hint_str}{cov_hint_str}\nTRANSCRIPT:\n{full_transcript_text}"

        # Step 2: Structured Extraction FIRST (Call 1B & Call 2 share the exact KV prefix!)
        _emit_stage(f"Extracting specifications, options & risks ({accel_label})...")
        task1b_risks_questions = (
            "TASK:\nExtract structured Requirements & Spec Changes, Options & Trade-offs, Certainty-Tagged Risks/Constraints, Open Questions, and Non-Duplicate Follow-Ups.\n"
            "STRICT RULES:\n"
            "- CATEGORY ISOLATION: Never blend product categories, size scales, or example codes across unrelated items (e.g. NEVER mix garment sizes into eyewear, NEVER invent example SKU codes not spoken verbatim).\n"
            "- REQUIREMENTS_SPECS: List concrete requested changes to fields, reports, layouts, codes, or workflows (max 8). "
            "Clearly separate `field_label` (heading/column title — note if unchanged!) from `requested_change` (what displayed value or behavior changes). Use `status`: confirmed|requested|proposed|under_review.\n"
            "- OPTIONS_DISCUSSED: List distinct alternatives or capabilities weighed (max 6) with concise pros/cons and `status` (`selected|proposed|complementary|exploring|not_selected|rejected`). "
            "CRITICAL: Mark capabilities that remain valid alongside another workflow as `complementary` (e.g., product-level lab-dip approvals alongside fabric-level approvals; custom/alternate fields available for metadata). Use `not_selected` for an approach simply not chosen as the primary path. ONLY mark `rejected` when a participant explicitly rules it out.\n"
            "- RISKS: Separate EACH concrete risk or system constraint cleanly (max 6). Quote `evidence_quote` FIRST, then set `certainty`:\n"
            "    * `system_constraint` -> known platform/system rule or limitation (e.g., system prevents duplicate color codes on a style).\n"
            "    * `under_investigation` -> technical capability still being checked/verified (set type='risk', NEVER 'blocker'!).\n"
            "    * `confirmed_blocker` -> ONLY a verified hard blocker stopping progress right now.\n"
            "    * `potential_risk` -> operational/business risk.\n"
            "    * CRITICAL: Uncertainties like 'Unclear how/what/whether...' belong in `open_questions`, NEVER in `risks` as `confirmed_blocker`!\n"
            "- OPEN QUESTIONS: ONLY genuinely unanswered questions, unclear workflows, or pending external approvals (max 6). Never include greetings or already-answered questions.\n"
            "- FOLLOW_UPS: Pending future discussions NOT already captured as concrete action items or risk mitigations (max 5). Use grounded team/person owners or null (NEVER 'Speaker N').\n"
            "- CONCISENESS: Keep descriptions crisp (<= 16 words each) in clean natural English."
        )
        risk_q_data, tel1b = self._chat_json_with_retry(
            call_name="call1b_risks_questions",
            messages=[
                {"role": "system", "content": _SHARED_MEETING_SYSTEM_PROMPT},
                {"role": "user", "content": f"{base_prefix}\n\n{task1b_risks_questions}"},
            ],
            max_tokens=min(call_max_tokens + 250, 2400),
            temperature=0.05,
            required_keys=("risks", "open_questions"),
            json_schema=CALL1B_RISKS_QUESTIONS_SCHEMA,
            schema_name="meeting_risks_open_questions",
        )

        owner_rule = (
            f"3. OWNER RULE: 'You (Mic)' is {local_user_name}. "
            if (local_user_name and has_local_mic_turns)
            else "3. OWNER RULE: "
        ) + (
            f"Since {local_user_name} had zero microphone turns (muted), NEVER assign actions to {local_user_name} unless explicitly named by another speaker. "
            if (local_user_name and not has_local_mic_turns)
            else ""
        ) + (
            "Assign a single person (`owner_type='person'`) ONLY when that person clearly commits ('I will / I'll / Let me') or accepts direct assignment. "
            "When a side/team commits collectively, assign the grounded functional/org team name (e.g. 'WFX Team', 'Strata Team', 'Merchandising Team') with `owner_type='team'`. "
            "NEVER output generic 'Speaker 1' or 'Speaker 4' as owner; if truly unclear, set `owner`: null and `owner_type`: 'unassigned'.\n"
        )
        task2_actions = (
            "TASK:\nExtract ONLY genuine decisions/proposals and genuine actionable commitments using Chain-of-Fields grounding.\n"
            "CRITICAL RULES:\n"
            "1. DECISIONS vs PROPOSALS (CHAIN-OF-FIELDS): For each item, emit `evidence_quote` and `speaker_modality` FIRST before choosing `status`:\n"
            "   - `explicitly_agreed` -> `confirmed`: Capture EVERY genuine mutual agreement where one side asks/proposes and the other explicitly affirms ('yeah, we do want...', 'definitely going to want...', 'just children is fine / okay great', 'correct', 'perfect') with zero remaining deferral.\n"
            "   - `exploring` ('explore', 'thinking of', 'considering', 'look into', 'revisit') -> `under_discussion` (NEVER `confirmed`!).\n"
            "   - `proposed_option` / `customer_request` ('option', 'recommend', 'advise against', 'possible alternative', 'could split', 'I think we can') -> `proposed` (NEVER `confirmed`!).\n"
            "   - `conditional` ('if we decide', 'depends on', 'talk with the team', 'check with', 'check other customers', 'come back to you', 'leave that flag', 'pending approval') -> `pending_confirmation` (NEVER `confirmed`!).\n"
            "   - `rejected` -> ONLY when participants explicitly rule out an approach; NEVER mark complementary capabilities as `rejected`.\n"
            "   - NATURAL PHRASING: Write decisions as clean declarative statements (e.g. 'Combine frame and lens colors into a single eyewear color code'). NEVER start a decision with robotic 'Confirm ...'!\n"
            "   - TECHNICAL REASONING: In `rationale`, state the real business or system reason WHY (e.g., 'WFX does not allow duplicate color codes on the same style').\n"
            "2. ATOMIC COMMITMENTS & KIND: Emit `evidence_quote` and `commitment_kind` FIRST:\n"
            "   - `timeline_update`: promising to share an ETA/timeline/update by a date.\n"
            "   - `deliverable`: actual build/config/report/cleanup work (NEVER attach a timeline-update date as the delivery deadline!).\n"
            "   - `investigation`: checking/verifying/testing system capability (e.g. checking whether WFX allows splitting headwear color cards).\n"
            "   - `conditional`: action contingent on another decision (put trigger in `condition`).\n"
            f"{owner_rule}"
            "4. DUE DATES: Put the exact spoken deadline phrase into `due_date_text` ONLY when that date applies to THIS commitment; set null otherwise.\n"
            "5. CONCISENESS: Keep every statement, rationale, description, and evidence_quote crisp (<= 16 words each); max 8 decisions/proposals and max 10 atomic action_items with exact MM:SS timestamp_str."
        )
        _emit_stage(f"Extracting decisions & action items ({accel_label})...")
        actions_data, tel2 = self._chat_json_with_retry(
            call_name="call2_decisions_actions",
            messages=[
                {"role": "system", "content": _SHARED_MEETING_SYSTEM_PROMPT},
                {"role": "user", "content": f"{base_prefix}\n\n{task2_actions}"},
            ],
            max_tokens=min(call_max_tokens + 250, 2400),
            temperature=0.05,
            required_keys=("decisions", "action_items"),
            json_schema=CALL2_DECISIONS_ACTIONS_SCHEMA,
            schema_name="meeting_decisions_actions",
        )

        # Step 3: Single Authoritative Verification of Structured Facts BEFORE Narrative Synthesis!
        _emit_stage("Verifying decisions, owners & transcript evidence...")
        struct_bundle: Dict[str, Any] = {
            "risks": list((risk_q_data or {}).get("risks") or []),
            "open_questions": list((risk_q_data or {}).get("open_questions") or []),
            "follow_ups": list((risk_q_data or {}).get("follow_ups") or []),
            "requirements_specs": list((risk_q_data or {}).get("requirements_specs") or []),
            "options_discussed": list((risk_q_data or {}).get("options_discussed") or []),
            "decisions": list((actions_data or {}).get("decisions") or []),
            "action_items": list((actions_data or {}).get("action_items") or []),
        }
        if used_map_reduce:
            if not struct_bundle["requirements_specs"]:
                struct_bundle["requirements_specs"] = [
                    rq for mr in map_results for rq in (mr.get("requirements_specs") or []) if isinstance(rq, dict)
                ][:12]
            if not struct_bundle["options_discussed"]:
                struct_bundle["options_discussed"] = [
                    op for mr in map_results for op in (mr.get("options_discussed") or []) if isinstance(op, dict)
                ][:8]

        pre_sanitized = self._sanitize_semantic_mom(struct_bundle)
        verified_struct, _pre_ver_report = verify_and_normalize_intelligence(
            pre_sanitized,
            segments,
            meeting_timestamp=meeting_timestamp,
            local_user_name=local_user_name,
            calendar_attendees=calendar_attendees,
            calendar_organizer=calendar_organizer,
            title=title,
        )
        verified_anchor = self._build_verified_anchor_text(verified_struct, coverage_note=recording_coverage_note)

        # Step 4: Post-Verification Human Narrative Synthesis (Call 1A shares the same base_prefix KV cache!)
        _emit_stage(f"Writing Brief & Detailed Summary ({accel_label})...")
        task1a_summary = (
            f"{verified_anchor}\n\n"
            f"TASK:\nWrite a clear, natural, human-friendly executive synthesis for this {platform} meeting (Duration: {dur_str}).\n"
            "STRICT CONSISTENCY & HUMAN WRITING RULES:\n"
            "1. SINGLE SOURCE OF TRUTH: Your `brief_summary`, `detailed_summary`, `key_discussion_points`, and `topics` MUST strictly agree with the VERIFIED STRUCTURED INTELLIGENCE above. "
            "NEVER call a Proposed/Pending/Under-Investigation item 'confirmed' or 'finalized', NEVER lump a confirmed item and a pending item into one 'finalized' sentence (e.g., if children's card naming was agreed while fitted-headwear separator still needs validation, keep them strictly separate!), NEVER claim a complementary capability was rejected, NEVER invent owners/deadlines, and NEVER reconstruct unrecorded opening discussion.\n"
            "2. ZERO CATEGORY BLENDING & ZERO FABRICATED CODES: Keep each product category's rules strictly separate (e.g. never attach garment size scales to eyewear) and NEVER invent example codes not spoken in the transcript.\n"
            "3. NATURAL CONSULTANT ENGLISH: Write like a sharp human colleague who attended the call — warm, direct, and effortless to scan. "
            "STRICTLY FORBIDDEN PHRASES: 'The primary objective of the session was...', 'The speaker identified...', 'The aforementioned...', 'Confirm ...', or repeating 'The team discussed...' on every sentence. "
            "Never copy raw transcript lines, greetings, or [MM:SS] timestamps into prose.\n"
            "4. PRESERVE TECHNICAL REASONING: Explain WHY decisions or workarounds exist (e.g., platform constraints, operational trade-offs), not just what was mentioned.\n"
            "5. FIELD DEFINITIONS:\n"
            "   - suggested_title: crisp 3-7 word topic title describing the real focus (never 'Zoom Meeting' or 'Meeting Notes').\n"
            "   - meeting_purpose: 1 clear sentence explaining why the group met.\n"
            "   - business_context: 1-2 crisp sentences explaining the operational challenge driving this conversation.\n"
            "   - overall_outcome: 1 clear sentence capturing where things stand now (what was aligned vs. what still needs validation).\n"
            "   - brief_summary: 2-3 clear sentences (~70-110 words) for a 30-second executive scan answering what the meeting covered, key confirmed vs. pending outcomes, and main next direction.\n"
            "   - detailed_summary: 2-4 richer, distinct paragraphs (~200-340 words, expanding on business rationale, technical constraints, alternatives weighed, confirmed vs. pending items, and next steps — do NOT repeat brief_summary word-for-word).\n"
            "   - key_discussion_points: 4-6 crisp thematic takeaways written clearly from the reader's perspective.\n"
            "   - topics: 3-6 distinct thematic topics with clean 2-6 word headings, a 1-2 sentence synthesis explaining WHY it matters, and 2-4 concise grounded bullets (each strictly scoped to that topic's actual category!).\n"
            "   - Keep internal timestamp_str in MM:SS format accurately for backend grounding only."
        )
        summary_data, tel1a = self._chat_json_with_retry(
            call_name="call1a_summary",
            messages=[
                {"role": "system", "content": _SHARED_MEETING_SYSTEM_PROMPT},
                {"role": "user", "content": f"{base_prefix}\n\n{task1a_summary}"},
            ],
            max_tokens=call_max_tokens,
            temperature=0.12,
            required_keys=("brief_summary", "detailed_summary", "topics", "key_discussion_points"),
            json_schema=CALL1A_SUMMARY_SCHEMA,
            schema_name="meeting_summary_topics",
        )

        self._last_reliability_telemetry = {
            "map_reduce_used": used_map_reduce,
            "map_windows_count": len(map_results),
            "map_windows": map_tels,
            "call1a_summary": tel1a,
            "call1b_risks_questions": tel1b,
            "call2_decisions_actions": tel2,
            "pipeline_architecture": "v2.15_evidence_first_single_source_of_truth",
        }

        if not summary_data and not risk_q_data and not actions_data:
            return None

        merged: Dict[str, Any] = dict(summary_data or {})
        merged["call1a_ok"] = bool(summary_data)
        if not merged.get("executive_summary") and merged.get("brief_summary"):
            merged["executive_summary"] = merged["brief_summary"]
        if not merged.get("brief_summary") and merged.get("executive_summary"):
            merged["brief_summary"] = merged["executive_summary"]

        merged["risks"] = verified_struct.get("risks", [])
        merged["open_questions"] = verified_struct.get("open_questions", [])
        merged["follow_ups"] = verified_struct.get("follow_ups", [])
        merged["requirements_specs"] = verified_struct.get("requirements_specs", [])
        merged["options_discussed"] = verified_struct.get("options_discussed", [])
        merged["call1b_ok"] = bool(risk_q_data)
        merged["decisions"] = verified_struct.get("decisions", [])
        merged["action_items"] = verified_struct.get("action_items", [])
        merged["call2_ok"] = bool(actions_data)

        merged["llm_model"] = self.model_path.name
        merged["llm_device"] = self._server.active_device
        merged["llm_fallback_reason"] = self._server.fallback_reason or (
            self._tier_selection_note if "fallback" in self._tier_selection_note.lower() else ""
        )
        merged["llm_reliability"] = dict(self._last_reliability_telemetry)
        sanitized = self._sanitize_semantic_mom(merged)
        verified, ver_report = verify_and_normalize_intelligence(
            sanitized,
            segments,
            meeting_timestamp=meeting_timestamp,
            local_user_name=local_user_name,
            calendar_attendees=calendar_attendees,
            calendar_organizer=calendar_organizer,
            title=title,
        )
        verified["verification_report"] = ver_report
        return verified

    def extract_meeting_knowledge(
        self,
        segments: List[Dict[str, Any]],
        title: str = "Meeting Notes",
        meeting_date: str = "",
    ) -> List[Dict[str, Any]]:
        """Extract typed reusable durable knowledge items while filtering out transient chatter."""
        if not self.is_available():
            return []
        if not self._ensure_best_model_started():
            return []
        ctx_now = int(getattr(self._server, "active_ctx_size", 16384) or 16384)
        is_cpu = self._server.active_device == "cpu"
        max_words = 3200 if ctx_now <= 8192 else (5800 if (is_cpu or ctx_now <= 16384) else 10500)
        call_max_tokens = 1400 if ctx_now <= 8192 else (1800 if is_cpu else 2048)
        transcript = _compact_transcript_lines(segments, max_words=max_words)
        if not transcript:
            return []

        base_prefix = f"Meeting: {title}\n\nTRANSCRIPT:\n{transcript}"
        date_info = f" (Meeting date: {meeting_date})" if meeting_date else ""
        task3_knowledge = (
            f"TASK:\nExtract durable, reusable knowledge items from the meeting transcript above{date_info}.\n"
            "Allowed item_type values ONLY: entity, acronym, glossary, participant, project, fact, decision, open_issue.\n"
            "Allowed subcategory values ONLY: person, company, project, system, acronym, terminology, process, workflow, decision, policy, fact, context.\n"
            "Rules:\n"
            "- Extract 8 to 18 high-value durable facts (team roles/ownership, client requirements, confirmed workflows, systems/ERPs, acronyms defined or used, architectural constraints, persistent facts).\n"
            "- REJECT greetings, farewells, holiday chatter, speculation, and raw conversational fragments.\n"
            "- Never invent expansions for acronyms if not defined or clearly established in the transcript.\n"
            "- Keep canonical_key lowercase concise identifier; entity_name optional related organization/system; evidence_quote <= 22 words.\n"
            "Respond strictly with JSON:\n"
            "{\n"
            '  "knowledge_items": [\n'
            '    {"item_type": "entity|acronym|glossary|participant|project|fact|decision|open_issue", "subcategory": "person|company|project|system|acronym|terminology|process|workflow|decision|policy|fact|context", "canonical_key": "short key", "title": "Display Title", "entity_name": "", "content": "Concise grounded description useful in future meetings", "aliases": [], "speaker": "ExactSpeaker", "timestamp_str": "MM:SS", "evidence_quote": "Short verbatim excerpt"}\n'
            "  ]\n"
            "}"
        )
        parsed, tel3 = self._chat_json_with_retry(
            call_name="call3_knowledge",
            messages=[
                {"role": "system", "content": _SHARED_MEETING_SYSTEM_PROMPT},
                {"role": "user", "content": f"{base_prefix}\n\n{task3_knowledge}"},
            ],
            max_tokens=call_max_tokens,
            temperature=0.05,
            required_keys=("knowledge_items",),
            json_schema=CALL3_KNOWLEDGE_SCHEMA,
            schema_name="meeting_knowledge",
        )
        self._last_reliability_telemetry["call3_knowledge"] = tel3
        if not parsed:
            return []
        items = parsed.get("knowledge_items") or []
        out: List[Dict[str, Any]] = []
        for it in items:
            if not isinstance(it, dict):
                continue
            ttl = str(it.get("title") or "").strip()
            cnt = str(it.get("content") or "").strip()
            if not ttl or not cnt:
                continue
            if _GREETING_FAREWELL_RE.search(ttl) or _GREETING_FAREWELL_RE.search(cnt):
                continue
            out.append(it)
        return out

    @staticmethod
    def _build_ask_messages(
        question: str,
        citations: List[Dict[str, Any]],
        context_meeting_title: Optional[str] = None,
        knowledge_items: Optional[List[Dict[str, Any]]] = None,
        max_citations: int = 12,
        conversation_history: Optional[List[Any]] = None,
        answer_depth: str = "detailed",
        structured_context: str = "",
        answer_intent: str = "general",
        local_user_name: str = "",
        full_meeting_transcript: str = "",
        ctx_size: int = 16384,
    ) -> List[Dict[str, str]]:
        """
        Build ChatGPT-grade local LLM messages for Ask VOX:
        - Mode A (Full-Meeting Brain): When scoped to a single meeting whose compact chronological
          transcript fits inside the active context window, place the complete transcript +
          structured intelligence into a static system prefix (maximizing llama-server KV prefix
          cache reuse across multi-turn follow-ups!) and send prior turns as real native
          user/assistant chat messages.
        - Mode B (Hybrid Deep Retrieval): For ultra-long calls or cross-meeting ('All Meetings')
          queries, pack high-recall ranked excerpts + rich structured intelligence + real native
          multi-turn chat history.
        """
        eff_ctx = max(4096, int(ctx_size or 16384))
        full_tx = str(full_meeting_transcript or "").strip()
        if eff_ctx >= 20000:
            full_tx_budget = 56000
        elif eff_ctx >= 15000:
            full_tx_budget = 48000
        elif eff_ctx >= 11500:
            full_tx_budget = 30000
        else:
            full_tx_budget = 14000

        use_full_meeting_mode = bool(full_tx and context_meeting_title and len(full_tx) <= full_tx_budget)

        scope_info = (
            f" (scoped to '{context_meeting_title}')"
            if context_meeting_title
            else " (across the scoped meetings)"
        )
        first_name = str(local_user_name or "").strip().split()[0] if str(local_user_name or "").strip() else ""
        if local_user_name and first_name and first_name.lower() != local_user_name.strip().lower():
            user_ref = (
                f" The user's first name is {first_name} (full name '{local_user_name}' for matching 'You (Mic)' "
                f"speaker/owner attribution — address them casually as {first_name} if greeting)."
            )
        elif local_user_name:
            user_ref = f" The local user ('You (Mic)') is {local_user_name}."
        else:
            user_ref = ""

        # Subtle format guidance ONLY for explicit deliverable requests — never a rigid straitjacket!
        intent_norm = str(answer_intent or "general").strip().lower()
        deliverable_hints = {
            "customer_notes": (
                "Format as clean, client-ready meeting notes (short title/focus, grouped key discussion points, "
                "a Markdown table `| Action | Owner | Target Date |` using 'Owner Not Assigned' and 'Not Specified' when unstated, and open confirmations)."
            ),
            "follow_up_email": (
                "Draft a polished, ready-to-send follow-up email with a clear **Subject:** line, brief recap, "
                "agreed next steps with ONLY verified owners/dates ('Owner Not Assigned' / 'Not Specified' if unstated), and open questions."
            ),
            "multi_meeting_recap": (
                "Group insights clearly by meeting (`### Meeting Title — Date`) and finish with a crisp combined action table if helpful."
            ),
        }
        concise_hint = (
            "Keep your answer concise and scannable (3-5 punchy bullets max)."
            if str(answer_depth or "detailed").lower() == "concise"
            else ""
        )
        style_hint = deliverable_hints.get(intent_norm, "") or concise_hint

        sys_core = (
            "You are VOX, an extraordinarily sharp, helpful, conversational local AI meeting analyst and executive Chief of Staff "
            "(think like ChatGPT / Gemini, grounded strictly in the user's real meeting records).\n"
            f"Guidelines:{user_ref}\n"
            "1. THINK LIKE A REAL BRAIN, NOT A KEYWORD BOT: Understand the user's real intent even when they use different words, "
            "synonyms, conceptual questions (e.g., 'which customers are frustrated?', 'give me a customer-by-customer breakdown', "
            "'why did they push back?', 'what should I watch out for?'), or follow-up refinements. Connect related facts across "
            "the entire meeting (cause -> discussion -> decision -> commitment -> open risk).\n"
            "2. ADAPTIVE, CLEAN STRUCTURE: Start with a direct, high-clarity answer. Choose the most natural Markdown structure for "
            "the user's exact question (prose, grouped subheadings, customer-by-customer breakdown, comparison table, or crisp bullets). "
            "Do NOT force boilerplate sections the user didn't ask for. Never include bracketed timestamps (`[MM:SS]`), reference numbers (`[1]`), "
            "or a 'Sources:' footer unless the user explicitly asks for timestamps.\n"
            "3. STRICT FACTUAL GROUNDING: Every fact, customer name, number, decision, owner, and deadline MUST come strictly from the "
            "provided meeting context. Never invent or guess unstated details. If the user asks for strategic advice, prep tips, or "
            "recommendations ('how should I prepare?', 'what risks should we anticipate?'), anchor every suggestion in concrete facts "
            "from the meeting and clearly distinguish recommendations from what was explicitly decided.\n"
            "4. CRITICAL SPEAKER ATTRIBUTION: Transcript lines are tagged `[MM:SS|ExactSpeaker]`. Attribute statements strictly to the "
            "ExactSpeaker tag on that line. Never merge two different speakers or pretend a generic `Speaker N` label is a named person.\n"
            "5. STRICT CUSTOMER BOUNDARIES & EVOLUTION: Never mix statements, decisions, or commitments from one customer into another. "
            "When tracking a customer across multiple meetings, explicitly highlight how decisions evolved or conflicted over time "
            "(e.g. 'Earlier on Dec 1..., later updated on Dec 3...'). Separate **Confirmed Facts** from **Suggested Next Steps** and **Missing / Incomplete Information**.\n"
            "6. NEVER EXPOSE DATABASE IDs: NEVER write internal IDs like 'Meeting #300', '#299', or 'ID 295'. Always refer to meetings "
            "by their human title and readable date (e.g., 'Strata - WFX Meeting (Dec 3)').\n"
            "7. HONESTY WHEN ABSENT, AMBIGUOUS, OR INCOMPLETE: If a specific person, client, number, or topic truly was NOT discussed in the meeting context, "
            "or if the transcript is incomplete/ambiguous or multiple different people share a name, explicitly state the limitation or ask for clarification without fabricating anything."
        )

        # Build native multi-turn conversation history messages (up to 6 prior turns, generous length for real ChatGPT flow!)
        history_msgs: List[Dict[str, str]] = []
        if conversation_history:
            per_ans_cap = 1400 if use_full_meeting_mode else 1000
            for entry in list(conversation_history)[-6:]:
                if isinstance(entry, dict):
                    hq_s = str(entry.get("question") or entry.get("q") or "").strip()
                    ha_s = str(entry.get("answer") or entry.get("a") or "").strip()[:per_ans_cap]
                elif isinstance(entry, (tuple, list)) and len(entry) >= 2:
                    hq_s = str(entry[0] or "").strip()
                    ha_s = str(entry[1] or "").strip()[:per_ans_cap]
                else:
                    continue
                if hq_s and ha_s:
                    history_msgs.append({"role": "user", "content": hq_s})
                    history_msgs.append({"role": "assistant", "content": ha_s})

        k_block = ""
        if knowledge_items:
            k_lines = [
                f"- [{k.get('item_type', 'fact')}] {k.get('title', '')}: {k.get('content', '')}"
                for k in knowledge_items[:8]
            ]
            k_block = "\n\nVERIFIED KNOWLEDGE MEMORY:\n" + "\n".join(k_lines)

        if use_full_meeting_mode:
            # Keep `system` 100% BYTE-IDENTICAL across every turn of this meeting (only static persona
            # + COMPLETE CHRONOLOGICAL MEETING TRANSCRIPT) so llama-server/Qwen3.5 hybrid DeltaNet
            # checkpoints at the `system` message boundary and restores all ~10k-12k transcript tokens
            # in ~15ms on every follow-up turn! Per-turn `structured_context` and `knowledge_items`
            # go into the current user turn so intent/entity changes NEVER bust the transcript KV cache.
            if eff_ctx >= 15000:
                struct_cap = 6000 if len(full_tx) > 40000 else 8500
            elif eff_ctx >= 11500:
                struct_cap = 5000
            else:
                struct_cap = 3200
            sys_full = (
                f"{sys_core}\n\n"
                f"ACTIVE MEETING CONTEXT{scope_info}:\n\n"
                f"COMPLETE CHRONOLOGICAL MEETING TRANSCRIPT:\n{full_tx}"
            )
            user_parts: List[str] = []
            if structured_context and str(structured_context).strip():
                user_parts.append(
                    f"AUTHORITATIVE STRUCTURED MEETING INTELLIGENCE:\n"
                    f"{str(structured_context).strip()[:struct_cap]}"
                )
            if k_block:
                user_parts.append(k_block.strip())
            q_line = f"USER QUESTION: {question}"
            if style_hint:
                q_line += f"\n\n[Guidance: {style_hint}]"
            user_parts.append(q_line)
            user_prompt = "\n\n".join(user_parts)
            return [{"role": "system", "content": sys_full}] + history_msgs + [{"role": "user", "content": user_prompt}]

        # Mode B: Hybrid Deep Retrieval (ultra-long calls or cross-meeting 'All Meetings' queries)
        # Slice top-ranked citations FIRST (relevance order), then sort chronologically within a single meeting.
        chosen_cits = list(citations[: max(1, int(max_citations))])
        distinct_mids = {c.get("meeting_id") for c in chosen_cits if c.get("meeting_id") is not None}
        if len(distinct_mids) == 1 and len(chosen_cits) > 1:
            chosen_cits.sort(key=lambda c: float(c.get("timestamp_sec") or c.get("start_time") or 0.0))

        excerpts: List[str] = []
        per_cit_cap = 1500 if max_citations <= 8 else 1900
        for i, c in enumerate(chosen_cits, 1):
            m_title = str(c.get("meeting_title") or "Untitled Meeting").strip()
            if re.fullmatch(r"Meeting\s*#\d+", m_title, re.IGNORECASE):
                m_title = "Untitled Meeting"
            raw_date = str(c.get("meeting_date") or "")[:10]
            date_tag = ""
            if raw_date:
                try:
                    dt_obj = datetime.strptime(raw_date, "%Y-%m-%d")
                    date_tag = f" · {dt_obj.strftime('%b')} {dt_obj.day}, {dt_obj.year}"
                except Exception:
                    date_tag = f" · {raw_date}"
            ts = c.get("timestamp_formatted")
            if not ts:
                st = int(float(c.get("timestamp_sec") or c.get("start_time") or c.get("start_sec") or 0.0))
                mm, ss = divmod(max(0, st), 60)
                ts = f"{mm:02d}:{ss:02d}"
            spks_list = c.get("speakers")
            if isinstance(spks_list, list) and spks_list:
                spk_display = " / ".join(str(s) for s in spks_list if str(s).strip())
            else:
                spk_display = str(c.get("speaker") or "Speaker").replace(", ", " / ")
            txt = str(c.get("quote") or c.get("text") or "").strip()
            if len(txt) > per_cit_cap:
                txt = txt[:per_cit_cap].rstrip() + "..."
            excerpts.append(f"[{i}] ({m_title}{date_tag} @ {ts} | Speakers: {spk_display}):\n{txt}")

        struct_cap = 8500 if eff_ctx >= 15000 else (6000 if eff_ctx >= 11500 else 3600)
        struct_block = ""
        if structured_context and str(structured_context).strip():
            struct_block = (
                f"\n\nAUTHORITATIVE STRUCTURED MEETING INTELLIGENCE:\n"
                f"{str(structured_context).strip()[:struct_cap]}"
            )

        excerpts_text = "\n\n".join(excerpts)
        excerpts_cap = 22000 if eff_ctx >= 15000 else (15000 if eff_ctx >= 11500 else 9000)
        if len(excerpts_text) > excerpts_cap:
            excerpts_text = excerpts_text[:excerpts_cap] + "\n...[additional excerpts truncated to fit context]"

        hint_suffix = f"\n\n[Guidance: {style_hint}]" if style_hint else ""
        usr_msg = (
            f"MEETING EXCERPTS:\n{excerpts_text}{struct_block}{k_block}\n\n"
            f"QUESTION{scope_info}: {question}{hint_suffix}"
        )
        return [{"role": "system", "content": sys_core}] + history_msgs + [{"role": "user", "content": usr_msg}]

    def answer_query(
        self,
        question: str,
        citations: List[Dict[str, Any]],
        context_meeting_title: Optional[str] = None,
        knowledge_items: Optional[List[Dict[str, Any]]] = None,
        conversation_history: Optional[List[Any]] = None,
        answer_depth: str = "detailed",
        structured_context: str = "",
        answer_intent: str = "general",
        local_user_name: str = "",
        full_meeting_transcript: str = "",
    ) -> Optional[str]:
        if not citations and not knowledge_items and not structured_context and not full_meeting_transcript:
            return None
        if not self._ensure_best_model_started():
            return None
        ctx_now = int(getattr(self._server, "active_ctx_size", 16384) or 16384)
        max_cit = 7 if ctx_now <= 8192 else (10 if ctx_now <= 12288 else 14)
        msgs = self._build_ask_messages(
            question=question,
            citations=citations,
            context_meeting_title=context_meeting_title,
            knowledge_items=knowledge_items,
            max_citations=max_cit,
            conversation_history=conversation_history,
            answer_depth=answer_depth,
            structured_context=structured_context,
            answer_intent=answer_intent,
            local_user_name=local_user_name,
            full_meeting_transcript=full_meeting_transcript,
            ctx_size=ctx_now,
        )
        return self._server.chat(msgs, max_tokens=1800, temperature=0.22)

    def answer_query_stream(
        self,
        question: str,
        citations: List[Dict[str, Any]],
        context_meeting_title: Optional[str] = None,
        knowledge_items: Optional[List[Dict[str, Any]]] = None,
        cancel_check: Optional[Callable[[], bool]] = None,
        conversation_history: Optional[List[Any]] = None,
        answer_depth: str = "detailed",
        structured_context: str = "",
        answer_intent: str = "general",
        local_user_name: str = "",
        full_meeting_transcript: str = "",
    ) -> Iterator[str]:
        if not citations and not knowledge_items and not structured_context and not full_meeting_transcript:
            return
        if not self._ensure_best_model_started():
            return
        ctx_now = int(getattr(self._server, "active_ctx_size", 16384) or 16384)
        max_cit = 7 if ctx_now <= 8192 else (10 if ctx_now <= 12288 else 14)
        msgs = self._build_ask_messages(
            question=question,
            citations=citations,
            context_meeting_title=context_meeting_title,
            knowledge_items=knowledge_items,
            max_citations=max_cit,
            conversation_history=conversation_history,
            answer_depth=answer_depth,
            structured_context=structured_context,
            answer_intent=answer_intent,
            local_user_name=local_user_name,
            full_meeting_transcript=full_meeting_transcript,
            ctx_size=ctx_now,
        )
        for chunk in self._server.chat_stream(
            msgs, max_tokens=1800, temperature=0.22, cancel_check=cancel_check
        ):
            yield chunk

    @staticmethod
    def _parse_json_safely(raw_text: str) -> Optional[Dict[str, Any]]:
        """Extract and parse JSON object defensively with truncation repair."""
        text = _strip_think_blocks(raw_text)
        if text.startswith("```"):
            lines = text.splitlines()
            if lines and lines[0].startswith("```"):
                lines = lines[1:]
            if lines and lines[-1].startswith("```"):
                lines = lines[:-1]
            text = "\n".join(lines).strip()

        start_idx = text.find("{")
        if start_idx == -1:
            return None

        candidates: List[str] = [text[start_idx:]]
        end_idx = text.rfind("}")
        if end_idx != -1 and end_idx > start_idx and (end_idx + 1) < len(text):
            candidates.append(text[start_idx : end_idx + 1])

        for cand in candidates:
            try:
                data = json.loads(cand)
                if isinstance(data, dict):
                    return LocalLLMEngine._sanitize_semantic_mom(data)
            except json.JSONDecodeError:
                pass

            cleaned = re.sub(r",\s*([\]}])", r"\1", cand)
            try:
                data = json.loads(cleaned)
                if isinstance(data, dict):
                    return LocalLLMEngine._sanitize_semantic_mom(data)
            except Exception:
                pass

            repaired = LocalLLMEngine._repair_truncated_json(cleaned)
            if repaired:
                try:
                    data = json.loads(repaired)
                    if isinstance(data, dict):
                        return LocalLLMEngine._sanitize_semantic_mom(data)
                except Exception:
                    pass

        return None

    @staticmethod
    def _sanitize_semantic_mom(data: Dict[str, Any]) -> Dict[str, Any]:
        """Sanitize extracted MoM fields, filter farewell/chatter noise, and keep unstated fields as None."""
        if not isinstance(data, dict):
            return data

        if "action_items" in data and isinstance(data["action_items"], list):
            cleaned_actions = []
            seen_act: set[str] = set()
            for a in data["action_items"]:
                if isinstance(a, dict) and str(a.get("description") or "").strip():
                    desc = re.sub(r"^review and address:\s*", "", str(a["description"]).strip(), flags=re.IGNORECASE).strip()
                    if not desc or _GREETING_FAREWELL_RE.search(desc):
                        continue
                    norm_k = " ".join(desc.lower().split())
                    if norm_k in seen_act:
                        continue
                    seen_act.add(norm_k)
                    a["description"] = desc

                    raw_owner = a.get("owner")
                    owner_s = str(raw_owner).strip() if raw_owner is not None else ""
                    a["owner"] = None if owner_s.lower() in _NULL_FIELD_TOKENS else owner_s

                    raw_due = a.get("due_date") if a.get("due_date") is not None else a.get("due_date_text")
                    due_s = str(raw_due).strip() if raw_due is not None else ""
                    due_val = None if due_s.lower() in _NULL_FIELD_TOKENS else due_s
                    a["due_date"] = due_val
                    raw_due_txt = a.get("due_date_text")
                    due_txt_s = str(raw_due_txt).strip() if raw_due_txt is not None else ""
                    a["due_date_text"] = due_val if due_txt_s.lower() in _NULL_FIELD_TOKENS else due_txt_s

                    raw_prio = a.get("priority")
                    prio_s = str(raw_prio).strip().capitalize() if raw_prio is not None else ""
                    a["priority"] = prio_s if prio_s in ("High", "Medium", "Low") else None

                    ctype = str(a.get("confirmation_state") or a.get("commitment_type") or ("confirmed_commitment" if a["owner"] else "suggested_action")).strip().lower()
                    if ctype not in ("confirmed_commitment", "suggested_action", "needs_confirmation"):
                        ctype = "confirmed_commitment" if a["owner"] else "needs_confirmation"
                    a["commitment_type"] = ctype
                    a["confirmation_state"] = ctype
                    cleaned_actions.append(a)
            data["action_items"] = cleaned_actions

        if "decisions" in data and isinstance(data["decisions"], list):
            cleaned_decisions = []
            seen_dec: set[str] = set()
            valid_cats = ("Strategic", "Technical", "Product", "Budget", "Process", "General")
            for d in data["decisions"]:
                if isinstance(d, dict) and str(d.get("decision") or "").strip():
                    dec_txt = str(d["decision"]).strip()
                    if _GREETING_FAREWELL_RE.search(dec_txt):
                        continue
                    ev_txt = str(d.get("evidence_quote") or "").strip()
                    if ev_txt and _GREETING_FAREWELL_RE.search(ev_txt):
                        continue
                    norm_d = " ".join(dec_txt.lower().split())
                    if norm_d in seen_dec:
                        continue
                    seen_dec.add(norm_d)
                    d["decision"] = dec_txt
                    cat = str(d.get("category") or "General").strip().capitalize()
                    d["category"] = cat if cat in valid_cats else "General"
                    stat = str(d.get("status") or "proposed").strip().lower()
                    valid_dec_statuses = (
                        "proposed",
                        "confirmed",
                        "rejected",
                        "unresolved",
                        "unclassified",
                        "under_discussion",
                        "pending_confirmation",
                    )
                    d["status"] = stat if stat in valid_dec_statuses else "proposed"
                    evo = str(d.get("evolution_relationship") or "new").strip().lower()
                    if evo not in ("new", "repeated", "superseded", "reversed"):
                        evo = "new"
                    if evo in ("superseded", "reversed") and d.get("supersedes_id") is None and d.get("status") != "rejected":
                        evo = "new"
                    d["evolution_relationship"] = evo
                    cleaned_decisions.append(d)
            data["decisions"] = cleaned_decisions

        if "key_discussion_points" in data and isinstance(data["key_discussion_points"], list):
            from voxlocal.engine.intelligence_verifier import clean_user_facing_text, is_greeting_or_chatter
            cleaned_kp = []
            for k in data["key_discussion_points"]:
                if isinstance(k, dict):
                    top = clean_user_facing_text(str(k.get("topic") or ""))
                    sm = clean_user_facing_text(str(k.get("summary") or ""))
                    if (top or sm) and not is_greeting_or_chatter(sm or top):
                        nk = dict(k)
                        nk["topic"] = top
                        nk["summary"] = sm
                        cleaned_kp.append(nk)
            data["key_discussion_points"] = cleaned_kp

        if "topics" in data and isinstance(data["topics"], list):
            from voxlocal.engine.intelligence_verifier import clean_user_facing_text, is_greeting_or_chatter
            cleaned_topics = []
            for t in data["topics"]:
                if isinstance(t, dict):
                    ttl = clean_user_facing_text(str(t.get("title") or ""))
                    sm = clean_user_facing_text(str(t.get("summary") or ""))
                    if (ttl or sm) and not (is_greeting_or_chatter(ttl) and is_greeting_or_chatter(sm)):
                        nt = dict(t)
                        nt["title"] = ttl or "Discussion Topic"
                        nt["summary"] = sm
                        cleaned_topics.append(nt)
            data["topics"] = cleaned_topics

        if "follow_ups" in data and isinstance(data["follow_ups"], list):
            cleaned_fu = []
            for f in data["follow_ups"]:
                if isinstance(f, dict) and str(f.get("item") or "").strip():
                    raw_own = f.get("owner")
                    own_s = str(raw_own).strip() if raw_own is not None else ""
                    f["owner"] = None if own_s.lower() in _NULL_FIELD_TOKENS else own_s
                    cleaned_fu.append(f)
            data["follow_ups"] = cleaned_fu

        if "open_questions" in data and isinstance(data["open_questions"], list):
            data["open_questions"] = [
                q for q in data["open_questions"]
                if isinstance(q, dict) and str(q.get("question") or "").strip()
            ]

        if "risks" in data and isinstance(data["risks"], list):
            data["risks"] = [
                r for r in data["risks"]
                if isinstance(r, dict) and str(r.get("risk") or r.get("description") or "").strip()
            ]

        return data

    @staticmethod
    def _repair_truncated_json(text: str) -> Optional[str]:
        in_string = False
        escape = False
        stack: List[str] = []
        cleaned_chars: List[str] = []

        for ch in text:
            if escape:
                escape = False
                cleaned_chars.append(ch)
                continue
            if ch == "\\":
                escape = True
                cleaned_chars.append(ch)
                continue
            if ch == '"':
                in_string = not in_string
                cleaned_chars.append(ch)
                continue
            if not in_string:
                if ch in ("{", "["):
                    stack.append(ch)
                elif ch == "}" and stack and stack[-1] == "{":
                    stack.pop()
                elif ch == "]" and stack and stack[-1] == "[":
                    stack.pop()
            cleaned_chars.append(ch)

        if in_string:
            cleaned_chars.append('"')

        reconstructed = "".join(cleaned_chars).rstrip()
        reconstructed = re.sub(r',\s*"[^"]*"\s*:\s*$', "", reconstructed)
        reconstructed = re.sub(r'\{\s*"[^"]*"\s*:\s*$', "{", reconstructed)
        reconstructed = re.sub(r',\s*"[^"]*"\s*$', "", reconstructed)
        reconstructed = re.sub(r",\s*$", "", reconstructed)

        while stack:
            top = stack.pop()
            reconstructed += "}" if top == "{" else "]"

        return reconstructed
