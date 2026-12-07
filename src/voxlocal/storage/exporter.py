"""
Transcript Exporters (TXT, Markdown, SRT, VTT) and Local Offline Meeting Intelligence
(Extractive Summary, Decisions, and Action Items).
"""

from __future__ import annotations

from datetime import datetime
import html
import json
import os
import re
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple, Union

from voxlocal.core.logger import get_logger

logger = get_logger("storage.exporter")

try:
    from voxlocal.engine.intelligence_verifier import (
        clean_user_facing_text,
        is_greeting_or_chatter,
        is_noisy_topic_fragment,
        is_non_substantive_question,
    )
except Exception:  # pragma: no cover - defensive fallback
    def clean_user_facing_text(text: str) -> str:
        return str(text or "").strip()

    def is_greeting_or_chatter(text: str) -> bool:
        return False

    def is_noisy_topic_fragment(title: str, summary: str = "", bullets: Any = None) -> bool:
        return False

    def is_non_substantive_question(text: str) -> bool:
        return False


def format_meeting_local_datetime(created_at: Any, tz_label: str = "") -> str:
    """Format a persisted meeting timestamp cleanly in local display form with timezone hint."""
    raw = str(created_at or "").strip()
    if not raw:
        return ""
    parsed: Optional[datetime] = None
    try:
        iso_s = raw[:-1] + "+00:00" if raw.endswith("Z") else raw
        cand = datetime.fromisoformat(iso_s)
        if cand.tzinfo is not None:
            cand = cand.astimezone().replace(tzinfo=None)
        elif str(tz_label or "").strip().upper() == "UTC":
            from datetime import timezone as _dt_tz
            cand = cand.replace(tzinfo=_dt_tz.utc).astimezone().replace(tzinfo=None)
        parsed = cand
    except Exception:
        parsed = None
    if parsed is None:
        for fmt in ("%Y-%m-%d %H:%M:%S", "%Y-%m-%d %H:%M", "%Y-%m-%dT%H:%M:%S", "%Y-%m-%dT%H:%M:%SZ", "%Y-%m-%d"):
            try:
                parsed = datetime.strptime(raw[:19], fmt)
                break
            except Exception:
                continue
    try:
        from voxlocal.core.timezone_service import (
            convert_to_display_tz,
            get_display_timezone_id,
            get_system_local_tzinfo,
            get_tz_short_label,
            resolve_tzinfo,
        )

        active_tz_id = get_display_timezone_id()
        if parsed is not None and active_tz_id != "local":
            if parsed.tzinfo is None:
                src_tz = resolve_tzinfo(tz_label) if (tz_label and str(tz_label).strip().upper() not in ("LOCAL",)) else get_system_local_tzinfo()
                parsed = parsed.replace(tzinfo=src_tz)
            projected = convert_to_display_tz(parsed)
            abbr = get_tz_short_label(active_tz_id, ref_dt=projected)
            base = projected.strftime("%b %d, %Y · %I:%M %p").replace(" 0", " ")
            return f"{base} ({abbr})" if abbr else base
    except Exception:
        pass
    local_tz = ""
    try:
        local_tz = datetime.now().astimezone().tzname() or ""
    except Exception:
        pass
    eff_tz = str(tz_label or "").strip()
    if not eff_tz or eff_tz.upper() in ("UTC", "LOCAL"):
        eff_tz = local_tz
    if parsed is not None:
        base = parsed.strftime("%b %d, %Y · %I:%M %p").replace(" 0", " ")
        return f"{base} ({eff_tz})" if eff_tz else base
    return f"{raw[:16].replace('T', ' ')} ({eff_tz})" if eff_tz else raw[:16].replace("T", " ")


DEFAULT_SENSITIVE_KEYWORDS: Tuple[str, ...] = (
    "confidential",
    "internal only",
    "margin",
    "salary",
    "private",
)


def check_sensitive_content(
    meeting: Dict[str, Any],
    custom_keywords: Optional[List[str]] = None,
) -> List[str]:
    """
    Scans meeting text for sensitive warning keywords:
    ("confidential", "internal only", "margin", "salary", "private").
    Returns a list of detected sensitive keyword candidates for confirmation safeguards.
    """
    if not isinstance(meeting, dict):
        return []

    text_parts: List[str] = []

    # Title, notes, summary, and transcript fields
    for key in ("title", "notes", "summary", "full_transcript"):
        val = meeting.get(key)
        if isinstance(val, str) and val.strip():
            text_parts.append(val)

    # Decisions
    decisions = meeting.get("decisions")
    if isinstance(decisions, str) and decisions.strip():
        text_parts.append(decisions)
    elif isinstance(decisions, list):
        for d in decisions:
            if isinstance(d, dict):
                text_parts.extend(str(v) for v in d.values() if isinstance(v, str))
            elif isinstance(d, str):
                text_parts.append(d)

    # Action items
    action_items = meeting.get("action_items")
    if isinstance(action_items, str) and action_items.strip():
        text_parts.append(action_items)
    elif isinstance(action_items, list):
        for a in action_items:
            if isinstance(a, dict):
                text_parts.extend(str(v) for v in a.values() if isinstance(v, str))
            elif isinstance(a, str):
                text_parts.append(a)

    # Segments
    segments = meeting.get("segments")
    if isinstance(segments, list):
        for seg in segments:
            if isinstance(seg, dict):
                text = seg.get("text")
                if isinstance(text, str):
                    text_parts.append(text)

    # Chapters / Topics
    chapters = meeting.get("chapters")
    if isinstance(chapters, list):
        for c in chapters:
            if isinstance(c, dict):
                for k in ("title", "summary"):
                    v = c.get(k)
                    if isinstance(v, str):
                        text_parts.append(v)

    combined_text = " \n ".join(text_parts)
    if not combined_text:
        return []

    keywords = list(DEFAULT_SENSITIVE_KEYWORDS)
    if custom_keywords:
        for ck in custom_keywords:
            if ck not in keywords:
                keywords.append(ck)

    detected: List[str] = []
    for kw in keywords:
        if kw == "internal only":
            pattern = r"\binternal[\s-]+only\b"
        elif kw == "margin":
            pattern = r"\bmargins?\b"
        elif kw == "salary":
            pattern = r"\bsalar(?:y|ies)\b"
        else:
            pattern = rf"\b{re.escape(kw)}\b"

        if re.search(pattern, combined_text, re.IGNORECASE):
            detected.append(kw)

    return detected


def format_seconds_hms(seconds: float) -> str:
    """Format seconds as HH:MM:SS or MM:SS."""
    total_sec = max(0, int(round(seconds)))
    hrs = total_sec // 3600
    mins = (total_sec % 3600) // 60
    secs = total_sec % 60
    if hrs > 0:
        return f"{hrs:02d}:{mins:02d}:{secs:02d}"
    return f"{mins:02d}:{secs:02d}"


def format_timestamp_srt(seconds: float) -> str:
    """Format seconds as HH:MM:SS,mmm for SubRip (.srt)."""
    ms_total = max(0, int(round(seconds * 1000)))
    hrs = ms_total // 3_600_000
    rem = ms_total % 3_600_000
    mins = rem // 60_000
    rem %= 60_000
    secs = rem // 1000
    ms = rem % 1000
    return f"{hrs:02d}:{mins:02d}:{secs:02d},{ms:03d}"


def format_timestamp_vtt(seconds: float) -> str:
    """Format seconds as HH:MM:SS.mmm for WebVTT (.vtt)."""
    return format_timestamp_srt(seconds).replace(",", ".")


def _is_legacy_mom_dump(text: Any) -> bool:
    s = str(text or "").lstrip()
    return s.startswith("📋 MINUTES OF MEETING") or s.startswith("MINUTES OF MEETING (MoM)")


class TranscriptExporter:
    """Exports meeting transcripts to TXT, Markdown, SRT, and VTT formats."""

    @staticmethod
    def check_sensitive_content(
        meeting: Dict[str, Any],
        custom_keywords: Optional[List[str]] = None,
    ) -> List[str]:
        """Class alias for check_sensitive_content."""
        return check_sensitive_content(meeting, custom_keywords=custom_keywords)

    @classmethod
    def render_templated_summary(cls, meeting: Dict[str, Any], template_name: str) -> str:
        """
        Renders a truthful presentation-templated recap using the specified template name.
        Supports:
          - Executive Brief
          - Team Standup / Internal Status
          - Client Review / Client & Stakeholder Review
          - Technical Troubleshooting / Technical Triage & Incident Postmortem
        """
        title = meeting.get("title", "Untitled Meeting")
        created = meeting.get("created_at", "")
        dur = format_seconds_hms(float(meeting.get("duration_sec", 0.0)))
        source_plat = meeting.get("source_platform") or meeting.get("capture_mode") or "Desktop App"
        raw_summary = (meeting.get("summary") or "").strip()

        t_lower = (template_name or "").lower()

        # Build decision lines
        decision_lines: List[str] = []
        raw_decisions = meeting.get("decisions")
        if isinstance(raw_decisions, list):
            for d in raw_decisions:
                if isinstance(d, dict):
                    dec_text = d.get("decision", "").strip()
                    cert = f" ({d.get('certainty')})" if d.get("certainty") else ""
                    rat = f" (Rationale: {d.get('rationale')})" if d.get("rationale") and ("troubleshoot" in t_lower or "triage" in t_lower) else ""
                    if dec_text:
                        decision_lines.append(f"• {dec_text}{cert}{rat}")
                elif isinstance(d, str) and d.strip():
                    txt = d.strip()
                    if not txt.startswith("•") and not txt.startswith("-"):
                        txt = f"• {txt}"
                    decision_lines.append(txt)
        elif isinstance(raw_decisions, str) and raw_decisions.strip():
            for line in raw_decisions.strip().splitlines():
                line_s = line.strip()
                if line_s:
                    if not line_s.startswith("•") and not line_s.startswith("-"):
                        line_s = f"• {line_s}"
                    decision_lines.append(line_s)

        # Build action lines
        action_lines: List[str] = []
        pending_action_lines: List[str] = []
        raw_actions = meeting.get("action_items")
        if isinstance(raw_actions, list):
            for a in raw_actions:
                if isinstance(a, dict):
                    desc = a.get("description", "").strip()
                    owner = (a.get("owner") or "").strip()
                    status = a.get("status", "pending")
                    due_str = f" (Due: {a.get('due_date')})" if a.get("due_date") else ""
                    if desc:
                        prefix = f"[{owner}] " if owner else ""
                        line = f"• {prefix}{desc}{due_str}"
                        action_lines.append(line)
                        if status != "completed":
                            pending_action_lines.append(line)
                elif isinstance(a, str) and a.strip():
                    txt = a.strip()
                    if not txt.startswith("•") and not txt.startswith("-"):
                        txt = f"• {txt}"
                    action_lines.append(txt)
                    if "completed" not in txt.lower():
                        pending_action_lines.append(txt)
        elif isinstance(raw_actions, str) and raw_actions.strip():
            for line in raw_actions.strip().splitlines():
                line_s = line.strip()
                if line_s:
                    if not line_s.startswith("•") and not line_s.startswith("-"):
                        line_s = f"• {line_s}"
                    action_lines.append(line_s)
                    if "completed" not in line_s.lower():
                        pending_action_lines.append(line_s)

        if "executive" in t_lower:
            lines = [
                f"🎯 EXECUTIVE BRIEF: {title}",
                f"Date: {created} · Duration: {dur} · Platform: {source_plat}",
                "=" * 60,
                "",
                "📊 30-SECOND EXECUTIVE OVERVIEW:",
                raw_summary if raw_summary else "_No formal summary recorded._",
                "",
                "🎯 STRATEGIC DECISIONS & APPROVALS:",
            ]
            if decision_lines:
                lines.extend(decision_lines)
            else:
                lines.append("• No formal strategic decisions recorded.")

            lines.append("")
            lines.append("⚡ HIGH-PRIORITY DELIVERABLES:")
            if pending_action_lines:
                lines.extend(pending_action_lines[:5])
            elif action_lines:
                lines.extend(action_lines[:5])
            else:
                lines.append("• All deliverables completed or none pending.")
            return "\n".join(lines)

        elif "internal" in t_lower or "standup" in t_lower:
            lines = [
                f"💼 TEAM STANDUP / INTERNAL STATUS: {title}",
                f"Recorded: {created} · Duration: {dur}",
                "-" * 60,
                "",
                "📌 PROGRESS & HIGHLIGHTS:",
                raw_summary if raw_summary else "_No formal summary recorded._",
                "",
                "👥 TEAM COMMITMENTS & ASSIGNMENTS:",
            ]
            if action_lines:
                lines.extend(action_lines)
            else:
                lines.append("• No active commitments tracked.")

            lines.append("")
            lines.append("🎯 DECISIONS & ARCHITECTURAL CHOICES:")
            if decision_lines:
                lines.extend(decision_lines)
            else:
                lines.append("• Decisions logged in sprint board.")
            return "\n".join(lines)

        elif "client" in t_lower:
            lines = [
                f"👥 CLIENT & STAKEHOLDER REVIEW: {title}",
                f"Session Date: {created} · Platform: {source_plat}",
                "=" * 60,
                "",
                "🤝 CLIENT ENGAGEMENT SUMMARY:",
                raw_summary if raw_summary else "_No formal summary recorded._",
                "",
                "📋 AGREED DELIVERABLES & NEXT MILESTONES:",
            ]
            if action_lines:
                lines.extend(action_lines)
            else:
                lines.append("• Deliverables documented in statement of work.")

            lines.append("")
            lines.append("✅ CLIENT SIGN-OFFS & AGREEMENTS:")
            if decision_lines:
                lines.extend(decision_lines)
            else:
                lines.append("• Terms accepted as discussed.")
            return "\n".join(lines)

        elif "troubleshoot" in t_lower or "triage" in t_lower or "incident" in t_lower:
            lines = [
                f"🛠️ TECHNICAL TRIAGE & INCIDENT POSTMORTEM: {title}",
                f"Incident Time: {created} · Duration: {dur}",
                "=" * 60,
                "",
                "🔍 PROBLEM STATEMENT & DISCUSSION:",
                raw_summary if raw_summary else "_No formal summary recorded._",
                "",
                "⚙️ TECHNICAL DECISIONS & ROOT CAUSE FINDINGS:",
            ]
            if decision_lines:
                lines.extend(decision_lines)
            else:
                lines.append("• No root cause findings or technical decisions recorded.")

            lines.append("")
            lines.append("🔧 REMEDIATION & VERIFICATION TASKS:")
            if action_lines:
                lines.extend(action_lines)
            else:
                lines.append("• Diagnostics tasks in progress.")
            return "\n".join(lines)

        else:
            lines = [
                f"📋 {template_name.upper()}: {title}",
                f"Date: {created} · Duration: {dur}",
                "=" * 60,
                "",
                "SUMMARY:",
                raw_summary if raw_summary else "_No formal summary recorded._",
                "",
                "DECISIONS:",
            ]
            if decision_lines:
                lines.extend(decision_lines)
            else:
                lines.append("• None recorded.")
            lines.append("")
            lines.append("DELIVERABLES:")
            if action_lines:
                lines.extend(action_lines)
            else:
                lines.append("• None recorded.")
            return "\n".join(lines)

    @classmethod
    def to_txt(
        cls,
        meeting: Dict[str, Any],
        template_name: Optional[str] = None,
        templated_summary: Optional[str] = None,
        detail_mode: str = "detailed",
    ) -> str:
        from voxlocal.engine.report_model import build_meeting_report_model

        mode_l = "brief" if str(detail_mode or "").strip().lower() == "brief" else "detailed"
        report = build_meeting_report_model(meeting, detail_mode=mode_l)
        meta = report["meta"]
        brief_v = report["brief"]
        det_v = report["detailed"]
        cov = meta["coverage"]

        date_disp = meta.get("recording_start_str") or format_meeting_local_datetime(
            meeting.get("started_at") or meeting.get("created_at") or "",
            str(meeting.get("timezone") or ""),
        ) or str(meeting.get("created_at") or "")
        lines = [
            f"MEETING REPORT: {meta.get('title') or meeting.get('title', 'Untitled Meeting')}",
            f"Recorded: {date_disp}",
        ]
        if meta.get("scheduled_time_range") and cov.get("late_start_sec", 0) >= 45:
            lines.append(f"Scheduled Window: {meta['scheduled_time_range']}")
        lines.append(f"Duration: {meta.get('duration_str') or format_seconds_hms(float(meeting.get('duration_sec') or 0.0))}")
        if meta.get("platform"):
            lines.append(f"Platform: {meta['platform']}")
        if meta.get("participants"):
            lines.append("Participants: " + ", ".join(p["name"] for p in meta["participants"]))
        if cov.get("is_partial_capture") and cov.get("coverage_note"):
            lines.append(f"Recording Coverage Notice: {cov['coverage_note']}")
        if template_name:
            lines.append(f"Presentation Template: {template_name}")
        lines.extend(["=" * 72, ""])

        is_client_review = bool(template_name and "client review" in template_name.lower())
        use_template = bool(templated_summary or (template_name and template_name != "Standard MoM"))

        if use_template:
            t_summary = templated_summary
            if not t_summary and template_name:
                t_summary = cls.render_templated_summary(meeting, template_name)

            if t_summary:
                if is_client_review and meeting.get("notes"):
                    raw_notes = str(meeting["notes"]).strip()
                    if raw_notes:
                        t_summary = re.sub(
                            rf"\b{re.escape(raw_notes)}\b",
                            "[REDACTED]",
                            t_summary,
                            flags=re.IGNORECASE,
                        )
                lines.extend([t_summary.strip(), ""])
        else:
            brief_txt = str(meeting.get("brief_summary") or "").strip()
            det_txt = str(meeting.get("detailed_summary") or "").strip()
            has_structured_sum = bool(brief_txt or det_txt)
            raw_sum = str(meeting.get("summary") or "").strip()
            if not has_structured_sum and raw_sum and _is_legacy_mom_dump(raw_sum):
                lines.extend(["SUMMARY:", raw_sum, ""])
            else:
                if brief_v.get("purpose_and_outcome"):
                    lines.extend(["EXECUTIVE BRIEF:", brief_v["purpose_and_outcome"], ""])
                if mode_l == "detailed" and det_v.get("executive_summary") and det_v["executive_summary"].lower() != (brief_v.get("purpose_and_outcome") or "").lower():
                    lines.extend(["DETAILED SUMMARY:", det_v["executive_summary"], ""])

            conf_decs = brief_v["confirmed_decisions"] if mode_l == "brief" else det_v["confirmed_decisions"]
            prop_decs = brief_v["pending_proposals"] if mode_l == "brief" else det_v["proposed_validations"]
            if conf_decs:
                lines.extend(["CONFIRMED DECISIONS:", "\n".join(f"• {d['decision']}" for d in conf_decs), ""])
            if prop_decs:
                lines.extend([
                    "PROPOSED SOLUTIONS & PENDING VALIDATIONS:",
                    "\n".join(f"• [{d['status_label']}] {d['decision']}" for d in prop_decs),
                    "",
                ])
            acts = brief_v["top_actions"] if mode_l == "brief" else det_v["action_items"]
            if acts:
                act_str = "\n".join(
                    f"- [{'x' if a['status'] == 'completed' else ' '}] [{a['owner_display']}] {a['description']} (Due: {a['due_display']})"
                    for a in acts
                )
                lines.extend(["ACTION ITEMS:", act_str, ""])
            if mode_l == "detailed" and det_v["risks"]:
                lines.extend([
                    "RISKS & CONSTRAINTS:",
                    "\n".join(f"• [{r['certainty_label']}] {r['description']}" for r in det_v["risks"]),
                    "",
                ])
            oqs = det_v["open_questions"][:4] if mode_l == "brief" else det_v["open_questions"]
            if oqs:
                lines.extend(["OPEN QUESTIONS:", "\n".join(f"• {q['question']}" for q in oqs), ""])
            if mode_l == "detailed" and det_v["follow_ups"]:
                fu_lines = []
                for f_item in det_v["follow_ups"]:
                    pref = f"[{f_item['owner_display']}] " if f_item["owner_assigned"] else ""
                    fu_lines.append(f"• {pref}{f_item['item']}")
                lines.extend(["FOLLOW-UPS:", "\n".join(fu_lines), ""])
            if meeting.get("notes") and not is_client_review:
                lines.extend(["USER NOTES:", str(meeting["notes"]).strip(), ""])

        lines.append("TRANSCRIPT:")
        lines.append("-" * 72)

        segments = meeting.get("segments") or []
        if segments:
            for seg in segments:
                ts = format_seconds_hms(float(seg.get("start_time", 0.0)))
                speaker = seg.get("speaker", "Speaker")
                text = seg.get("text", "").strip()
                lines.append(f"[{ts}] {speaker}: {text}")
        else:
            lines.append(meeting.get("full_transcript", "").strip() or "(No transcript text)")

        return "\n".join(lines) + "\n"

    @classmethod
    def to_markdown(
        cls,
        meeting: Dict[str, Any],
        template_name: Optional[str] = None,
        templated_summary: Optional[str] = None,
        detail_mode: str = "detailed",
    ) -> str:
        from voxlocal.engine.report_model import build_meeting_report_model

        mode_l = "brief" if str(detail_mode or "").strip().lower() == "brief" else "detailed"
        report = build_meeting_report_model(meeting, detail_mode=mode_l)
        meta = report["meta"]
        brief_v = report["brief"]
        det_v = report["detailed"]
        cov = meta["coverage"]

        date_disp = meta.get("recording_start_str") or format_meeting_local_datetime(
            meeting.get("started_at") or meeting.get("created_at") or "",
            str(meeting.get("timezone") or ""),
        ) or str(meeting.get("created_at") or "")
        lines = [
            f"# {meta.get('title') or meeting.get('title', 'Untitled Meeting')}",
            "",
            f"- **Recorded:** {date_disp}",
        ]
        if meta.get("scheduled_time_range") and cov.get("late_start_sec", 0) >= 45:
            lines.append(f"- **Scheduled Window:** {meta['scheduled_time_range']}")
        lines.append(f"- **Duration:** {meta.get('duration_str') or format_seconds_hms(float(meeting.get('duration_sec') or 0.0))}")
        if meta.get("platform"):
            lines.append(f"- **Platform:** {meta['platform']}")
        if meta.get("participants"):
            lines.append("- **Participants:** " + ", ".join(p["name"] for p in meta["participants"]))
        if template_name:
            lines.append(f"- **Presentation Template:** `{template_name}`")
        lines.append("")
        if cov.get("is_partial_capture") and cov.get("coverage_note"):
            lines.extend([f"> **Recording Coverage Notice:** {cov['coverage_note']}", ""])

        is_client_review = bool(template_name and "client review" in template_name.lower())
        use_template = bool(templated_summary or (template_name and template_name != "Standard MoM"))

        if use_template:
            t_summary = templated_summary
            if not t_summary and template_name:
                t_summary = cls.render_templated_summary(meeting, template_name)

            if t_summary:
                if is_client_review and meeting.get("notes"):
                    raw_notes = str(meeting["notes"]).strip()
                    if raw_notes:
                        t_summary = re.sub(
                            rf"\b{re.escape(raw_notes)}\b",
                            "[REDACTED]",
                            t_summary,
                            flags=re.IGNORECASE,
                        )
                lines.extend([t_summary.strip(), ""])
        else:
            brief_txt = str(meeting.get("brief_summary") or "").strip()
            det_txt = str(meeting.get("detailed_summary") or "").strip()
            has_structured_sum = bool(brief_txt or det_txt)
            raw_sum = str(meeting.get("summary") or "").strip()
            if not has_structured_sum and raw_sum and _is_legacy_mom_dump(raw_sum):
                lines.extend(["## Executive Summary", "", raw_sum, ""])
            else:
                if brief_v.get("purpose_and_outcome"):
                    lines.extend(["## Executive Brief", "", brief_v["purpose_and_outcome"], ""])
                if mode_l == "detailed" and det_v.get("executive_summary") and det_v["executive_summary"].lower() != (brief_v.get("purpose_and_outcome") or "").lower():
                    lines.extend(["## Detailed Summary", "", det_v["executive_summary"], ""])

            if mode_l == "detailed" and det_v["topics"]:
                lines.extend(["## Topics Discussed", ""])
                for tp in det_v["topics"]:
                    lines.append(f"### {tp['title']}")
                    if tp.get("summary"):
                        lines.append(tp["summary"])
                    for b in tp.get("details") or []:
                        lines.append(f"- {b}")
                    lines.append("")

            if mode_l == "detailed" and det_v["requirements_specs"]:
                lines.extend([
                    "## Requested Changes & Specifications",
                    "",
                    "| Area | Field Label | Requested Change | Status |",
                    "|---|---|---|---|",
                ])
                for rq in det_v["requirements_specs"]:
                    lines.append(
                        f"| {rq['area'].replace('|', '/')} | {rq['field_label'].replace('|', '/')} | "
                        f"{rq['requested_change'].replace('|', '/')} | {rq['status_label']} |"
                    )
                lines.append("")

            conf_decs = brief_v["confirmed_decisions"] if mode_l == "brief" else det_v["confirmed_decisions"]
            prop_decs = brief_v["pending_proposals"] if mode_l == "brief" else det_v["proposed_validations"]
            if conf_decs:
                lines.extend(["## Confirmed Decisions", ""] + [f"- {d['decision']}" for d in conf_decs] + [""])
            if prop_decs:
                lines.extend(
                    ["## Proposed Solutions & Pending Validations", ""]
                    + [f"- **[{d['status_label']}]** {d['decision']}" for d in prop_decs]
                    + [""]
                )

            acts = brief_v["top_actions"] if mode_l == "brief" else det_v["action_items"]
            if acts:
                lines.extend([
                    "## Action Items",
                    "",
                    "| Action | Owner | Target Date | Status |",
                    "|---|---|---|---|",
                ])
                for a in acts:
                    lines.append(
                        f"| {a['description'].replace('|', '/')} | {a['owner_display']} | {a['due_display']} | {a['status'].title()} |"
                    )
                lines.append("")

            if mode_l == "detailed" and det_v["risks"]:
                lines.extend(
                    ["## Risks & Constraints", ""]
                    + [f"- **[{r['certainty_label']}]** {r['description']}" + (f" — *Mitigation:* {r['mitigation']}" if r.get("mitigation") else "") for r in det_v["risks"]]
                    + [""]
                )
            oqs = det_v["open_questions"][:4] if mode_l == "brief" else det_v["open_questions"]
            if oqs:
                lines.extend(["## Open Questions", ""] + [f"- {q['question']}" for q in oqs] + [""])
            if mode_l == "detailed" and det_v["follow_ups"]:
                fu_md_lines = []
                for f_item in det_v["follow_ups"]:
                    pref = f"**[{f_item['owner_display']}]** " if f_item["owner_assigned"] else ""
                    fu_md_lines.append(f"- {pref}{f_item['item']}")
                lines.extend(["## Follow-Ups", ""] + fu_md_lines + [""])
            if meeting.get("notes") and not is_client_review:
                lines.extend(["## Notes", "", str(meeting["notes"]).strip(), ""])

        lines.extend(["## Transcript", ""])
        segments = meeting.get("segments") or []
        if segments:
            for seg in segments:
                ts = format_seconds_hms(float(seg.get("start_time", 0.0)))
                speaker = seg.get("speaker", "Speaker")
                text = seg.get("text", "").strip()
                lines.append(f"- **`[{ts}]` {speaker}:** {text}")
        else:
            raw = meeting.get("full_transcript", "").strip()
            lines.append(raw if raw else "_No transcript available._")

        return "\n".join(lines) + "\n"

    @staticmethod
    def to_srt(meeting: Dict[str, Any]) -> str:
        segments = meeting.get("segments") or []
        if not segments and meeting.get("full_transcript"):
            # Fallback single block if edited as plain text without segments
            segments = [
                {
                    "start_time": 0.0,
                    "end_time": max(5.0, float(meeting.get("duration_sec", 5.0))),
                    "speaker": "Transcript",
                    "text": meeting.get("full_transcript", "").strip(),
                }
            ]
        blocks: List[str] = []
        for idx, seg in enumerate(segments, start=1):
            start_s = float(seg.get("start_time", 0.0))
            end_s = max(start_s + 0.5, float(seg.get("end_time", start_s + 2.0)))
            speaker = seg.get("speaker", "Speaker")
            text = seg.get("text", "").strip()
            if not text:
                continue
            blocks.append(
                f"{idx}\n{format_timestamp_srt(start_s)} --> {format_timestamp_srt(end_s)}\n[{speaker}] {text}"
            )
        return "\n\n".join(blocks) + ("\n" if blocks else "")

    @staticmethod
    def to_vtt(meeting: Dict[str, Any]) -> str:
        segments = meeting.get("segments") or []
        if not segments and meeting.get("full_transcript"):
            segments = [
                {
                    "start_time": 0.0,
                    "end_time": max(5.0, float(meeting.get("duration_sec", 5.0))),
                    "speaker": "Transcript",
                    "text": meeting.get("full_transcript", "").strip(),
                }
            ]
        lines = ["WEBVTT", f"NOTE Meeting: {meeting.get('title', 'Untitled Meeting')}", ""]
        for seg in segments:
            start_s = float(seg.get("start_time", 0.0))
            end_s = max(start_s + 0.5, float(seg.get("end_time", start_s + 2.0)))
            speaker = seg.get("speaker", "Speaker")
            text = seg.get("text", "").strip()
            if not text:
                continue
            lines.append(f"{format_timestamp_vtt(start_s)} --> {format_timestamp_vtt(end_s)}")
            lines.append(f"<v {speaker}>{text}")
            lines.append("")
        return "\n".join(lines)

    @classmethod
    def to_json(cls, meeting: Dict[str, Any]) -> str:
        """
        Serializes full meeting record as indented JSON deliverable including
        metadata, executive summary, action items matrix, decisions, and transcript segments.
        """
        segments = meeting.get("segments") or []
        if not segments and meeting.get("full_transcript"):
            segments = [
                {
                    "start_time": 0.0,
                    "end_time": max(5.0, float(meeting.get("duration_sec", 5.0))),
                    "speaker": "Transcript",
                    "text": str(meeting.get("full_transcript", "")).strip(),
                }
            ]

        # Normalized decisions
        decisions_raw = meeting.get("decisions_list") or meeting.get("decisions") or []
        decisions_list: List[Dict[str, Any]] = []
        if isinstance(decisions_raw, list):
            for d in decisions_raw:
                if isinstance(d, dict):
                    decisions_list.append(d)
                elif isinstance(d, str):
                    decisions_list.append({"decision": d, "status": "approved"})
        elif isinstance(decisions_raw, str) and decisions_raw.strip():
            decisions_list.append({"decision": decisions_raw.strip(), "status": "approved"})

        # Normalized action items
        actions_raw = meeting.get("actions_list") or meeting.get("action_items") or []
        actions_list: List[Dict[str, Any]] = []
        if isinstance(actions_raw, list):
            for a in actions_raw:
                if isinstance(a, dict):
                    actions_list.append(a)
                elif isinstance(a, str):
                    actions_list.append({"description": a, "owner": None, "due_date": None, "status": "open"})
        elif isinstance(actions_raw, str) and actions_raw.strip():
            actions_list.append({"description": actions_raw.strip(), "owner": None, "due_date": None, "status": "open"})

        def _safe_json_list(raw_val: Any, fallback_val: Any) -> Any:
            if isinstance(raw_val, str) and raw_val.strip().startswith("["):
                try:
                    parsed = json.loads(raw_val)
                    if isinstance(parsed, list):
                        return parsed
                except Exception:
                    pass
            return fallback_val or []

        payload = {
            "version": "1.0",
            "id": meeting.get("id"),
            "title": meeting.get("title", "Untitled Meeting"),
            "created_at": meeting.get("created_at", ""),
            "created_at_local": format_meeting_local_datetime(meeting.get("created_at", ""), str(meeting.get("timezone") or "")),
            "timezone": str(meeting.get("timezone") or "") or None,
            "duration_sec": float(meeting.get("duration_sec", 0.0)),
            "duration_formatted": format_seconds_hms(float(meeting.get("duration_sec", 0.0))),
            "capture_mode": meeting.get("capture_mode", "both"),
            "mic_device": meeting.get("mic_device", "N/A"),
            "loopback_device": meeting.get("loopback_device", "N/A"),
            "audio_path": meeting.get("audio_path", "N/A"),
            "video_path": meeting.get("video_path", ""),
            "meeting_purpose": str(meeting.get("meeting_purpose") or "").strip(),
            "overall_outcome": str(meeting.get("overall_outcome") or "").strip(),
            "brief_summary": str(meeting.get("brief_summary") or "").strip(),
            "executive_summary": str(meeting.get("summary") or "").strip(),
            "detailed_summary": str(meeting.get("detailed_summary") or "").strip(),
            "topics": _safe_json_list(meeting.get("topics_json"), meeting.get("topics_structured")),
            "key_discussion_points": _safe_json_list(meeting.get("key_points_json"), meeting.get("key_discussion_points")),
            "follow_ups": _safe_json_list(meeting.get("follow_ups_json"), meeting.get("follow_ups")),
            "open_questions": _safe_json_list(meeting.get("open_questions_json"), meeting.get("open_questions")),
            "risks_and_blockers": meeting.get("risks_and_blockers_list") or meeting.get("risks") or [],
            "decisions": decisions_list,
            "action_items": actions_list,
            "notes": str(meeting.get("notes") or "").strip(),
            "transcript": {
                "full_text": str(meeting.get("full_transcript") or "").strip(),
                "segment_count": len(segments),
                "segments": segments,
            },
        }
        return json.dumps(payload, indent=2, ensure_ascii=False) + "\n"

    @classmethod
    def to_html(
        cls,
        meeting: Dict[str, Any],
        template_name: Optional[str] = None,
        templated_summary: Optional[str] = None,
        detail_mode: str = "detailed",
    ) -> str:
        """
        Renders a clean, print-ready, responsive Google Material Design 3 HTML deliverable
        driven strictly from the canonical meeting report model (Light & Dark aware).
        """
        from voxlocal.engine.report_model import build_meeting_report_model

        mode_l = "brief" if str(detail_mode or "").strip().lower() == "brief" else "detailed"
        report = build_meeting_report_model(meeting, detail_mode=mode_l)
        meta = report["meta"]
        brief_v = report["brief"]
        det_v = report["detailed"]
        cov = meta["coverage"]

        title = html.escape(str(meta.get("title") or meeting.get("title") or "Untitled Meeting"))
        created_at = html.escape(
            str(meta.get("recording_start_str") or "")
            or format_meeting_local_datetime(
                meeting.get("started_at") or meeting.get("created_at") or "",
                str(meeting.get("timezone") or ""),
            )
            or str(meeting.get("created_at") or "")
        )
        duration = html.escape(str(meta.get("duration_str") or format_seconds_hms(float(meeting.get("duration_sec") or 0.0))))
        platform = html.escape(str(meta.get("platform") or meeting.get("source_platform") or "Meeting"))
        eyebrow = "VOX EXECUTIVE BRIEF" if mode_l == "brief" else "VOX DETAILED MEETING REPORT"

        sched_meta = ""
        if meta.get("scheduled_time_range") and cov.get("late_start_sec", 0) >= 45:
            sched_meta = f"<span class='meta-item'><strong>Scheduled:</strong> {html.escape(meta['scheduled_time_range'])}</span>"
        part_meta = ""
        if meta.get("participants"):
            p_names = ", ".join(p["name"] for p in meta["participants"][:10])
            part_meta = f"<span class='meta-item'><strong>Participants:</strong> {html.escape(p_names)}</span>"

        cov_html = ""
        if cov.get("is_partial_capture") and cov.get("coverage_note"):
            cov_html = (
                f"<div class='coverage-banner'><strong>Recording Coverage Notice:</strong> "
                f"{html.escape(cov['coverage_note'])}</div>"
            )

        summary_text = templated_summary or ""
        if not summary_text and template_name:
            summary_text = cls.render_templated_summary(meeting, template_name)

        summary_html = ""
        detailed_html = ""
        if summary_text:
            esc_sum = cls._pdf_inline_format(summary_text).replace("\n", "<br>")
            summary_html = f"<section class='section'><h2>Executive Summary</h2><div class='summary-box'>{esc_sum}</div></section>"
        else:
            brief_p = str(brief_v.get("purpose_and_outcome") or "").strip()
            det_p = str(det_v.get("executive_summary") or "").strip()
            if brief_p:
                summary_html = f"<section class='section'><h2>Executive Brief</h2><div class='summary-box'>{cls._pdf_inline_format(brief_p).replace(chr(10), '<br>')}</div></section>"
            if mode_l == "detailed" and det_p and det_p.lower() != brief_p.lower():
                detailed_html = f"<section class='section'><h2>Detailed Summary</h2><div class='summary-box'>{cls._pdf_inline_format(det_p).replace(chr(10), '<br>')}</div></section>"

        key_points = brief_v["key_highlights"] if mode_l == "brief" else det_v["key_points"]
        key_points_html = ""
        if key_points:
            kp_li_parts = []
            for kp in key_points:
                tp_pref = f"<strong>{html.escape(kp['topic'])}:</strong> " if kp.get("topic") else ""
                kp_li_parts.append(f"<li>{tp_pref}{cls._pdf_inline_format(kp['summary'])}</li>")
            kp_li = "".join(kp_li_parts)
            key_points_html = f"<section class='section'><h2>Key Highlights</h2><ul class='neutral-list'>{kp_li}</ul></section>"

        topics_html = ""
        if mode_l == "detailed" and det_v["topics"]:
            t_blocks = []
            for tp in det_v["topics"]:
                b_li = "".join(f"<li>{cls._pdf_inline_format(b)}</li>" for b in (tp.get("details") or []))
                t_blocks.append(
                    f"<div class='topic-block'><h3>{html.escape(tp['title'])}</h3>"
                    + (f"<p>{cls._pdf_inline_format(tp['summary'])}</p>" if tp.get("summary") else "")
                    + (f"<ul class='neutral-list'>{b_li}</ul>" if b_li else "")
                    + "</div>"
                )
            topics_html = f"<section class='section'><h2>Topics Discussed</h2>{''.join(t_blocks)}</section>"

        reqs_html = ""
        if mode_l == "detailed" and det_v["requirements_specs"]:
            r_rows = "".join(
                f"<tr><td><strong>{html.escape(rq['area'])}</strong><br><span class='muted-sub'>{html.escape(rq['field_label'])}</span></td>"
                f"<td>{cls._pdf_inline_format(rq['requested_change'])}"
                + (f"<br><span class='muted-sub'>Current: {cls._pdf_inline_format(rq['current_behavior'])}</span>" if rq.get("current_behavior") and rq["current_behavior"] != "Not Specified" else "")
                + f"</td><td><span class='badge badge-info'>{html.escape(rq['status_label'])}</span></td></tr>"
                for rq in det_v["requirements_specs"]
            )
            reqs_html = (
                "<section class='section'><h2>Requested Changes &amp; Specifications</h2>"
                "<table class='matrix-table'><thead><tr><th>Area / Field</th><th>Requested Change</th><th>Status</th></tr></thead>"
                f"<tbody>{r_rows}</tbody></table></section>"
            )

        opts_html = ""
        if mode_l == "detailed" and det_v["options_discussed"]:
            o_rows = "".join(
                f"<tr><td><strong>{html.escape(op['option'])}</strong></td>"
                f"<td>{cls._pdf_inline_format(op['description'])}"
                + (f"<br><span class='muted-sub'>Trade-offs: {cls._pdf_inline_format(op['considerations'])}</span>" if op.get("considerations") and op["considerations"] != "Not Specified" else "")
                + f"</td><td><span class='badge badge-info'>{html.escape(op['status_label'])}</span></td></tr>"
                for op in det_v["options_discussed"]
            )
            opts_html = (
                "<section class='section'><h2>Options &amp; Trade-Offs Evaluated</h2>"
                "<table class='matrix-table'><thead><tr><th>Option</th><th>Approach &amp; Considerations</th><th>Status</th></tr></thead>"
                f"<tbody>{o_rows}</tbody></table></section>"
            )

        conf_decs = brief_v["confirmed_decisions"] if mode_l == "brief" else det_v["confirmed_decisions"]
        prop_decs = brief_v["pending_proposals"] if mode_l == "brief" else det_v["proposed_validations"]
        decisions_html = ""
        if conf_decs:
            c_li = "".join(
                f"<li><span class='badge badge-confirmed'>Confirmed</span> {cls._pdf_inline_format(d['decision'])}"
                + (f"<div class='muted-sub'>{cls._pdf_inline_format(d['rationale'])}</div>" if d.get("rationale") else "")
                + "</li>"
                for d in conf_decs
            )
            decisions_html += f"<section class='section'><h2>Confirmed Decisions</h2><ul class='decisions-list'>{c_li}</ul></section>"
        if prop_decs:
            p_li = "".join(
                f"<li><span class='badge badge-pending'>{html.escape(d['status_label'])}</span> {cls._pdf_inline_format(d['decision'])}"
                + (f"<div class='muted-sub'>{cls._pdf_inline_format(d['rationale'])}</div>" if d.get("rationale") else "")
                + "</li>"
                for d in prop_decs
            )
            decisions_html += f"<section class='section'><h2>Proposed Solutions &amp; Pending Validations</h2><ul class='neutral-list'>{p_li}</ul></section>"

        acts = brief_v["top_actions"] if mode_l == "brief" else det_v["action_items"]
        actions_html = ""
        if acts:
            a_rows = "".join(
                f"<tr><td>{cls._pdf_inline_format(a['description'])}</td>"
                f"<td><strong>{html.escape(a['owner_display'])}</strong></td>"
                f"<td>{html.escape(a['due_display'])}</td>"
                f"<td><span class='badge badge-{html.escape(a['status'])}'>{html.escape(a['status'].title())}</span></td></tr>"
                for a in acts
            )
            actions_html = (
                "<section class='section'><h2>Action Items</h2>"
                "<table class='matrix-table'><thead><tr><th>Action Item</th><th>Owner</th><th>Target Date</th><th>Status</th></tr></thead>"
                f"<tbody>{a_rows}</tbody></table></section>"
            )

        risks_html = ""
        if det_v["risks"]:
            rk_list = det_v["risks"][:3] if mode_l == "brief" else det_v["risks"]
            r_li_parts = []
            for r in rk_list:
                r_cert = html.escape(str(r.get("certainty") or "potential_risk"))
                r_lbl = html.escape(str(r.get("certainty_label") or "Risk"))
                r_mit = f"<div class='muted-sub'><strong>Mitigation:</strong> {cls._pdf_inline_format(r['mitigation'])}</div>" if r.get("mitigation") else ""
                r_li_parts.append(f"<li><span class='badge badge-{r_cert}'>{r_lbl}</span> {cls._pdf_inline_format(r['description'])}{r_mit}</li>")
            risks_html = f"<section class='section'><h2>Risks &amp; Constraints</h2><ul class='neutral-list'>{''.join(r_li_parts)}</ul></section>"

        oqs_html = ""
        oqs = det_v["open_questions"][:4] if mode_l == "brief" else det_v["open_questions"]
        if oqs:
            q_li = "".join(f"<li>{cls._pdf_inline_format(q['question'])}</li>" for q in oqs)
            oqs_html = f"<section class='section'><h2>Open Questions</h2><ul class='neutral-list'>{q_li}</ul></section>"

        follow_ups_html = ""
        if mode_l == "detailed" and det_v["follow_ups"]:
            fu_li_parts = []
            for f_item in det_v["follow_ups"]:
                own_pref = f"<strong>[{html.escape(f_item['owner_display'])}]</strong> " if f_item["owner_assigned"] else ""
                fu_li_parts.append(f"<li>{own_pref}{cls._pdf_inline_format(f_item['item'])}</li>")
            follow_ups_html = f"<section class='section'><h2>Follow-Ups</h2><ul class='neutral-list'>{''.join(fu_li_parts)}</ul></section>"

        notes_html = ""
        notes_val = str(meeting.get("notes") or "").strip()
        if notes_val and not (template_name and "client review" in template_name.lower()):
            esc_notes = html.escape(notes_val).replace("\n", "<br>")
            notes_html = f"<section class='section'><h2>Meeting Notes</h2><div class='notes-box'>{esc_notes}</div></section>"

        segments = meeting.get("segments") or []
        if not segments and meeting.get("full_transcript"):
            segments = [{"start_time": 0.0, "end_time": max(5.0, float(meeting.get("duration_sec") or 5.0)), "speaker": "Transcript", "text": str(meeting.get("full_transcript", "")).strip()}]
        transcript_html = ""
        if segments:
            t_rows = [
                f"<div class='transcript-turn'><span class='timestamp'>[{format_seconds_hms(float(seg.get('start_time', 0.0)))}]</span> "
                f"<strong class='speaker'>{html.escape(str(seg.get('speaker') or 'Speaker'))}:</strong> "
                f"<span class='text'>{html.escape(str(seg.get('text') or ''))}</span></div>"
                for seg in segments
            ]
            transcript_html = f"<section class='section'><h2>Transcript</h2><div class='transcript-container'>{''.join(t_rows)}</div></section>"

        return f"""<!doctype html>
<html lang="en">
<head>
    <meta charset="utf-8">
    <meta name="viewport" content="width=device-width, initial-scale=1">
    <title>{title} — VOX Meeting Report</title>
    <style>
        :root {{
            --bg: #FFFFFF; --surface: #F8FAFC; --surface-alt: #F1F5F9; --border: #E2E8F0;
            --ink: #0F172A; --body: #1E293B; --muted: #475569; --accent: #1967D2;
            --accent-bg: #E8F0FE; --accent-fg: #174EA6;
            --ok-bg: #ECFDF5; --ok-fg: #047857;
            --warn-bg: #FFFBEB; --warn-fg: #92400E; --warn-bar: #D97706;
            --err-bg: #FEF2F2; --err-fg: #B91C1C;
        }}
        @media (prefers-color-scheme: dark) {{
            :root {{
                --bg: #0F172A; --surface: #1E293B; --surface-alt: #1E293B; --border: #334155;
                --ink: #F8FAFC; --body: #E2E8F0; --muted: #94A3B8; --accent: #60A5FA;
                --accent-bg: rgba(59,130,246,0.18); --accent-fg: #93C5FD;
                --ok-bg: rgba(16,185,129,0.16); --ok-fg: #6EE7B7;
                --warn-bg: rgba(245,158,11,0.16); --warn-fg: #FCD34D; --warn-bar: #F59E0B;
                --err-bg: rgba(239,68,68,0.16); --err-fg: #FCA5A5;
            }}
        }}
        body {{ font-family: "Google Sans", "Segoe UI", -apple-system, Roboto, sans-serif; line-height: 1.62; color: var(--body); background: var(--bg); margin: 0 auto; padding: 32px 44px; max-width: 880px; }}
        header {{ border-bottom: 1px solid var(--border); padding-bottom: 18px; margin-bottom: 24px; }}
        .eyebrow {{ display: inline-block; font-size: 11px; font-weight: 700; letter-spacing: 0.08em; color: var(--accent-fg); background: var(--accent-bg); border-radius: 6px; padding: 2px 9px; margin-bottom: 8px; }}
        h1 {{ font-size: 24px; color: var(--ink); margin: 0 0 10px 0; font-weight: 700; letter-spacing: -0.02em; }}
        .meta-strip {{ display: flex; flex-wrap: wrap; gap: 14px; font-size: 13px; color: var(--muted); }}
        .meta-item strong {{ color: var(--ink); font-weight: 600; }}
        .coverage-banner {{ background: var(--warn-bg); color: var(--warn-fg); border-left: 3px solid var(--warn-bar); border-radius: 8px; padding: 10px 14px; font-size: 13px; margin: 0 0 22px 0; }}
        .section {{ margin-bottom: 26px; }}
        h2 {{ font-size: 16px; color: var(--ink); border-bottom: 1px solid var(--border); padding-bottom: 6px; margin: 0 0 12px 0; font-weight: 600; }}
        h3 {{ font-size: 14.5px; color: var(--ink); margin: 12px 0 4px 0; font-weight: 600; }}
        .summary-box, .notes-box {{ background: var(--surface); border-left: 3px solid var(--accent); border-radius: 8px; padding: 14px 18px; font-size: 14px; }}
        .neutral-list, .decisions-list {{ list-style: none; padding: 0; margin: 0; }}
        .neutral-list li, .decisions-list li {{ padding: 8px 2px; border-bottom: 1px solid var(--border); font-size: 13.5px; }}
        .neutral-list li:last-child, .decisions-list li:last-child {{ border-bottom: none; }}
        .muted-sub {{ color: var(--muted); font-size: 12px; margin-top: 3px; }}
        .matrix-table {{ width: 100%; border-collapse: collapse; font-size: 13px; margin-top: 6px; }}
        .matrix-table th {{ background: var(--surface-alt); text-align: left; padding: 9px 10px; font-size: 11px; text-transform: uppercase; letter-spacing: 0.04em; color: var(--muted); border-bottom: 1px solid var(--border); }}
        .matrix-table td {{ padding: 9px 10px; border-bottom: 1px solid var(--border); vertical-align: top; }}
        .badge {{ display: inline-block; font-size: 11px; font-weight: 600; padding: 2px 8px; border-radius: 6px; margin-right: 4px; }}
        .badge-confirmed, .badge-completed {{ background: var(--ok-bg); color: var(--ok-fg); }}
        .badge-pending, .badge-potential_risk {{ background: var(--warn-bg); color: var(--warn-fg); }}
        .badge-info, .badge-under_investigation {{ background: var(--accent-bg); color: var(--accent-fg); }}
        .badge-system_constraint, .badge-dependency {{ background: var(--surface-alt); color: var(--muted); }}
        .badge-confirmed_blocker, .badge-rejected {{ background: var(--err-bg); color: var(--err-fg); }}
        .transcript-container {{ background: var(--surface); border: 1px solid var(--border); border-radius: 8px; padding: 14px 18px; font-size: 13px; }}
        .transcript-turn {{ margin-bottom: 7px; }}
        .timestamp {{ font-family: Consolas, monospace; font-size: 11.5px; color: var(--muted); }}
        .speaker {{ color: var(--ink); }}
        footer {{ margin-top: 32px; padding-top: 14px; border-top: 1px solid var(--border); text-align: center; font-size: 11.5px; color: var(--muted); }}
        @media print {{ body {{ padding: 0; max-width: none; }} .section {{ page-break-inside: avoid; }} }}
    </style>
</head>
<body>
    <header>
        <div class="eyebrow">{eyebrow}</div>
        <h1>{title}</h1>
        <div class="meta-strip">
            <span class="meta-item"><strong>Recorded:</strong> {created_at}</span>
            {sched_meta}
            <span class="meta-item"><strong>Duration:</strong> {duration}</span>
            <span class="meta-item"><strong>Platform:</strong> {platform}</span>
            {part_meta}
        </div>
    </header>
    {cov_html}
    {summary_html}
    {detailed_html}
    {key_points_html}
    {topics_html}
    {reqs_html}
    {opts_html}
    {decisions_html}
    {actions_html}
    {risks_html}
    {oqs_html}
    {follow_ups_html}
    {notes_html}
    {transcript_html}
    <footer>Generated by VOX · 100% Local AI &amp; Privacy-First Meeting Intelligence</footer>
</body>
</html>
"""

    @staticmethod
    def _pdf_safe_list(raw: Any) -> List[Any]:
        if isinstance(raw, list):
            return raw
        if isinstance(raw, str) and raw.strip():
            try:
                parsed = json.loads(raw)
                if isinstance(parsed, list):
                    return parsed
            except Exception:
                pass
        return []

    @staticmethod
    def _pdf_inline_format(text: str) -> str:
        escaped = html.escape(text)
        escaped = re.sub(r"\*\*(.+?)\*\*", r"<b>\1</b>", escaped)
        escaped = re.sub(r"`([^`]+)`", r"<span style='font-family:Consolas,monospace;background:#F1F5F9;padding:1px 3px;'>\1</span>", escaped)
        return escaped

    @classmethod
    def _pdf_prose_to_html(cls, raw_text: str) -> str:
        cleaned = clean_user_facing_text(str(raw_text or ""))
        if not cleaned or is_greeting_or_chatter(cleaned):
            return ""
        blocks: List[str] = []
        bullet_buf: List[str] = []

        def _flush_bullets() -> None:
            if bullet_buf:
                items = "".join(f"<li style='margin:0 0 4pt 0;'>{cls._pdf_inline_format(it)}</li>" for it in bullet_buf)
                blocks.append(f"<ul style='margin:4pt 0 6pt 16pt;padding:0;'>{items}</ul>")
                bullet_buf.clear()

        for raw_ln in cleaned.splitlines():
            ln = raw_ln.strip()
            if not ln:
                _flush_bullets()
                continue
            if ln.startswith(("- ", "• ", "* ")):
                bullet_txt = ln[2:].strip()
                if bullet_txt and not is_greeting_or_chatter(bullet_txt):
                    bullet_buf.append(bullet_txt)
            elif re.match(r"^#{1,4}\s+", ln):
                _flush_bullets()
                hd = re.sub(r"^#{1,4}\s+", "", ln).strip()
                if hd:
                    blocks.append(f"<p style='margin:6pt 0 3pt 0;font-weight:bold;color:#0F172A;'>{cls._pdf_inline_format(hd)}</p>")
            else:
                _flush_bullets()
                if not is_greeting_or_chatter(ln):
                    blocks.append(f"<p style='margin:0 0 6pt 0;'>{cls._pdf_inline_format(ln)}</p>")
        _flush_bullets()
        return "".join(blocks)

    @classmethod
    def to_pdf_html(
        cls,
        meeting: Dict[str, Any],
        detail_mode: str = "detailed",
        include_transcript: bool = False,
    ) -> str:
        """
        Generates a clean, executive QTextDocument-compatible HTML4/CSS2.1 report
        for high-DPI PDF rendering with zero raw transcript/greeting clutter.
        """
        m = meeting if isinstance(meeting, dict) else {}
        raw_mode = str(detail_mode or "").strip().lower()
        if raw_mode == "brief":
            mode_l = "brief"
        elif raw_mode in ("internal_notes", "internal", "memo"):
            mode_l = "internal_notes"
        else:
            mode_l = "detailed"
        title = html.escape(str(m.get("title") or "Untitled Meeting").strip())
        started = format_meeting_local_datetime(
            m.get("started_at") or m.get("created_at") or "",
            str(m.get("timezone") or ""),
        )
        dur_s = float(m.get("duration_sec") or 0.0)
        dur_str = format_seconds_hms(dur_s) if dur_s > 0 else "—"
        plat = str(m.get("source_platform") or "Meeting").strip()

        parts_raw = cls._pdf_safe_list(m.get("participants_json"))
        if not parts_raw:
            rp = m.get("participants")
            if isinstance(rp, list):
                parts_raw = rp
            elif isinstance(rp, str) and rp.strip():
                parts_raw = [x.strip() for x in rp.split(",") if x.strip()]
        participants = ", ".join(str(p).strip() for p in parts_raw if str(p).strip())

        meta_items = [x for x in (f"Meeting Date: {started}" if started else "", f"Duration: {dur_str}", plat) if x]
        meta_line = html.escape("  |  ".join(meta_items))

        raw_brief = str(m.get("brief_summary") or m.get("summary") or "").strip()
        raw_det = str(m.get("detailed_summary") or "").strip()
        biz_ctx = clean_user_facing_text(str(m.get("business_context") or "").strip())
        chosen_sum = raw_det if (mode_l in ("detailed", "internal_notes") and raw_det) else (raw_brief or raw_det)
        sum_html = cls._pdf_prose_to_html(chosen_sum)

        sections: List[str] = []

        # Executive Summary Box
        if sum_html or biz_ctx:
            ctx_part = (
                f"<p style='margin:0 0 6pt 0;font-size:9.8pt;color:#334155;'><b>Business Context:</b> {html.escape(biz_ctx)}</p>"
                if biz_ctx and biz_ctx.lower() not in (chosen_sum or "").lower()
                else ""
            )
            sections.append(
                "<h2 style='font-size:12pt;font-weight:bold;color:#1B365D;margin:14pt 0 6pt 0;"
                "padding-bottom:3pt;border-bottom:1px solid #CBD5E1;'>Executive Summary</h2>"
                "<table width='100%' cellspacing='0' cellpadding='0' style='border-collapse:collapse;margin-bottom:8pt;'>"
                "<tr><td style='background-color:#F8FAFC;border:1px solid #E2E8F0;border-left:4px solid #1A73E8;"
                f"padding:10pt 12pt;font-size:10pt;line-height:1.45;color:#1E293B;'>{ctx_part}{sum_html}</td></tr>"
                "</table>"
            )

        # Key Takeaways
        kp_raw = cls._pdf_safe_list(m.get("key_points_json") or m.get("key_discussion_points"))
        tk_items: List[str] = []
        seen_tk = set()
        for kp in kp_raw:
            if isinstance(kp, dict):
                top = clean_user_facing_text(str(kp.get("topic") or ""))
                sm = clean_user_facing_text(str(kp.get("summary") or kp.get("point") or ""))
            else:
                top = ""
                sm = clean_user_facing_text(str(kp or ""))
            if not sm or is_greeting_or_chatter(sm):
                continue
            key = f"{top.lower()}::{sm.lower()}"
            if key in seen_tk:
                continue
            seen_tk.add(key)
            prefix = f"<b>{html.escape(top)}:</b> " if top and not is_greeting_or_chatter(top) else ""
            tk_items.append(f"<li style='margin:0 0 5pt 0;'>{prefix}{html.escape(sm)}</li>")
        if tk_items:
            sections.append(
                "<h2 style='font-size:12pt;font-weight:bold;color:#1B365D;margin:14pt 0 6pt 0;"
                "padding-bottom:3pt;border-bottom:1px solid #CBD5E1;'>Key Takeaways</h2>"
                f"<ul style='margin:4pt 0 8pt 16pt;padding:0;font-size:10pt;line-height:1.45;color:#1E293B;'>{''.join(tk_items)}</ul>"
            )

        # Detailed & Internal Notes: Topics Discussed, Requirements/Specs, Options & Trade-offs
        if mode_l in ("detailed", "internal_notes"):
            topics_raw = cls._pdf_safe_list(m.get("topics_json") or m.get("topics_structured"))
            top_blocks: List[str] = []
            for top in topics_raw:
                if not isinstance(top, dict):
                    continue
                raw_t_title = str(top.get("title") or top.get("topic") or "").strip()
                raw_t_sum = str(top.get("summary") or "").strip()
                raw_t_buls = top.get("key_points") or top.get("details") or []
                if is_noisy_topic_fragment(raw_t_title, raw_t_sum, raw_t_buls):
                    continue
                t_title = clean_user_facing_text(raw_t_title)
                t_sum = clean_user_facing_text(raw_t_sum)
                t_buls = [clean_user_facing_text(str(b)) for b in raw_t_buls]
                t_buls = [b for b in t_buls if b and not is_greeting_or_chatter(b)]
                if t_title and is_greeting_or_chatter(t_title):
                    continue
                if t_sum and is_greeting_or_chatter(t_sum) and not t_buls:
                    continue
                if not t_title and not t_sum and not t_buls:
                    continue
                b_html = "".join(f"<li style='margin:0 0 3pt 0;'>{html.escape(b)}</li>" for b in t_buls)
                top_blocks.append(
                    "<div style='margin:0 0 8pt 0;padding:0 0 6pt 0;border-bottom:1px solid #F1F5F9;'>"
                    f"<div style='font-size:10.5pt;font-weight:bold;color:#0F172A;margin-bottom:2pt;'>{html.escape(t_title or 'Discussion Topic')}</div>"
                    + (f"<div style='font-size:10pt;color:#334155;margin-bottom:3pt;'>{html.escape(t_sum)}</div>" if t_sum and not is_greeting_or_chatter(t_sum) else "")
                    + (f"<ul style='margin:2pt 0 2pt 16pt;padding:0;font-size:9.5pt;color:#334155;'>{b_html}</ul>" if b_html else "")
                    + "</div>"
                )
            if top_blocks:
                sections.append(
                    "<h2 style='font-size:12pt;font-weight:bold;color:#1B365D;margin:14pt 0 6pt 0;"
                    "padding-bottom:3pt;border-bottom:1px solid #CBD5E1;'>Topics Discussed</h2>"
                    + "".join(top_blocks)
                )

            reqs_raw = cls._pdf_safe_list(m.get("requirements_json") or m.get("requirements_specs"))
            req_rows: List[str] = []
            for idx, rq in enumerate(reqs_raw):
                if not isinstance(rq, dict):
                    continue
                area = clean_user_facing_text(str(rq.get("area") or "General"))
                flbl = clean_user_facing_text(str(rq.get("field_label") or "—"))
                cur_b = clean_user_facing_text(str(rq.get("current_behavior") or ""))
                chg = clean_user_facing_text(str(rq.get("requested_change") or ""))
                if not chg:
                    continue
                rstat = str(rq.get("status") or "requested").replace("_", " ").title()
                detail_cell = f"{html.escape(chg)}" + (f"<br><span style='color:#64748B;font-size:8.8pt;'>Current: {html.escape(cur_b)}</span>" if cur_b else "")
                bg = "#FFFFFF" if idx % 2 == 0 else "#F8FAFC"
                req_rows.append(
                    f"<tr style='background-color:{bg};'>"
                    f"<td style='border:1px solid #E2E8F0;padding:5pt 7pt;font-size:9.5pt;'><b>{html.escape(area)}</b><br><span style='color:#475569;font-size:8.8pt;'>{html.escape(flbl)}</span></td>"
                    f"<td style='border:1px solid #E2E8F0;padding:5pt 7pt;font-size:9.5pt;'>{detail_cell}</td>"
                    f"<td style='border:1px solid #E2E8F0;padding:5pt 7pt;font-size:9pt;color:#1B365D;'><b>{html.escape(rstat)}</b></td>"
                    "</tr>"
                )
            if req_rows:
                sections.append(
                    "<h2 style='font-size:12pt;font-weight:bold;color:#1B365D;margin:14pt 0 6pt 0;"
                    "padding-bottom:3pt;border-bottom:1px solid #CBD5E1;'>Requested Changes &amp; Specifications</h2>"
                    "<table width='100%' cellspacing='0' cellpadding='0' style='border-collapse:collapse;margin-bottom:8pt;'>"
                    "<tr style='background-color:#1B365D;color:#FFFFFF;'>"
                    "<th align='left' width='26%' style='border:1px solid #1B365D;padding:6pt 7pt;font-size:9pt;color:#FFFFFF;'>Area / Field Label</th>"
                    "<th align='left' width='58%' style='border:1px solid #1B365D;padding:6pt 7pt;font-size:9pt;color:#FFFFFF;'>Requested Change</th>"
                    "<th align='left' width='16%' style='border:1px solid #1B365D;padding:6pt 7pt;font-size:9pt;color:#FFFFFF;'>Status</th>"
                    "</tr>" + "".join(req_rows) + "</table>"
                )

            opts_raw = cls._pdf_safe_list(m.get("options_json") or m.get("options_discussed"))
            opt_rows: List[str] = []
            for idx, op in enumerate(opts_raw):
                if not isinstance(op, dict):
                    continue
                oname = clean_user_facing_text(str(op.get("option") or ""))
                odesc = clean_user_facing_text(str(op.get("description") or ""))
                ocons = clean_user_facing_text(str(op.get("considerations") or ""))
                if not (oname or odesc):
                    continue
                ostat = str(op.get("status") or "exploring").replace("_", " ").title()
                bg = "#FFFFFF" if idx % 2 == 0 else "#F8FAFC"
                body = html.escape(odesc) + (f"<br><span style='color:#64748B;font-size:8.8pt;'>Trade-offs: {html.escape(ocons)}</span>" if ocons else "")
                opt_rows.append(
                    f"<tr style='background-color:{bg};'>"
                    f"<td style='border:1px solid #E2E8F0;padding:5pt 7pt;font-size:9.5pt;'><b>{html.escape(oname or 'Option')}</b></td>"
                    f"<td style='border:1px solid #E2E8F0;padding:5pt 7pt;font-size:9.5pt;'>{body}</td>"
                    f"<td style='border:1px solid #E2E8F0;padding:5pt 7pt;font-size:9pt;color:#1B365D;'><b>{html.escape(ostat)}</b></td>"
                    "</tr>"
                )
            if opt_rows:
                sections.append(
                    "<h2 style='font-size:12pt;font-weight:bold;color:#1B365D;margin:14pt 0 6pt 0;"
                    "padding-bottom:3pt;border-bottom:1px solid #CBD5E1;'>Options &amp; Trade-Offs Evaluated</h2>"
                    "<table width='100%' cellspacing='0' cellpadding='0' style='border-collapse:collapse;margin-bottom:8pt;'>"
                    "<tr style='background-color:#1B365D;color:#FFFFFF;'>"
                    "<th align='left' width='24%' style='border:1px solid #1B365D;padding:6pt 7pt;font-size:9pt;color:#FFFFFF;'>Option</th>"
                    "<th align='left' width='60%' style='border:1px solid #1B365D;padding:6pt 7pt;font-size:9pt;color:#FFFFFF;'>Description &amp; Considerations</th>"
                    "<th align='left' width='16%' style='border:1px solid #1B365D;padding:6pt 7pt;font-size:9pt;color:#FFFFFF;'>Status</th>"
                    "</tr>" + "".join(opt_rows) + "</table>"
                )

        # Decisions — cleanly separated into Confirmed Decisions vs Proposals & Pending Alignment
        decs_raw = cls._pdf_safe_list(m.get("decisions_list") or m.get("decisions"))
        conf_items: List[str] = []
        prop_items: List[str] = []
        for d in decs_raw:
            d_txt = clean_user_facing_text(str(d.get("decision") or "") if isinstance(d, dict) else str(d or ""))
            if not d_txt or is_greeting_or_chatter(d_txt):
                continue
            raw_st = str((d.get("decision_state") or d.get("status") or "confirmed") if isinstance(d, dict) else "confirmed").strip().lower()
            rat = clean_user_facing_text(str(d.get("rationale") or "")) if isinstance(d, dict) else ""
            rat_html = f"<div style='font-size:9.3pt;color:#475569;margin-top:2pt;'>{html.escape(rat)}</div>" if rat else ""
            if raw_st == "confirmed":
                conf_items.append(f"<li style='margin:0 0 5pt 0;'><b>{html.escape(d_txt)}</b>{rat_html}</li>")
            else:
                st_lbl = raw_st.replace("_", " ").title()
                prop_items.append(
                    f"<li style='margin:0 0 5pt 0;'><b>{html.escape(d_txt)}</b> "
                    f"<span style='color:#B45309;font-size:9pt;'>[{html.escape(st_lbl)}]</span>{rat_html}</li>"
                )
        if conf_items:
            sections.append(
                "<h2 style='font-size:12pt;font-weight:bold;color:#1B365D;margin:14pt 0 6pt 0;"
                "padding-bottom:3pt;border-bottom:1px solid #CBD5E1;'>Confirmed Decisions</h2>"
                f"<ul style='margin:4pt 0 8pt 16pt;padding:0;font-size:10pt;line-height:1.45;color:#1E293B;'>{''.join(conf_items)}</ul>"
            )
        if prop_items:
            sections.append(
                "<h2 style='font-size:12pt;font-weight:bold;color:#1B365D;margin:14pt 0 6pt 0;"
                "padding-bottom:3pt;border-bottom:1px solid #CBD5E1;'>Proposals &amp; Pending Decisions</h2>"
                f"<ul style='margin:4pt 0 8pt 16pt;padding:0;font-size:10pt;line-height:1.45;color:#1E293B;'>{''.join(prop_items)}</ul>"
            )

        # Action Items Table
        acts_raw = cls._pdf_safe_list(m.get("actions_list") or m.get("action_items"))
        act_rows: List[str] = []
        for idx, a in enumerate(acts_raw):
            if isinstance(a, dict):
                desc = clean_user_facing_text(str(a.get("description") or ""))
                own = str(a.get("owner") or "").strip()
                if not own or own.lower() in {"unassigned", "unassigned — confirmation required", "owner unknown", "none", "null", "n/a"}:
                    own = "-"
                due = str(a.get("due_date") or "").strip()
                if not due or due.lower() in {"not specified", "no due date", "tbd", "none", "null", "n/a"}:
                    due = "-"
                ckind = str(a.get("commitment_kind") or "").strip().lower()
                cond_t = str(a.get("condition") or a.get("condition_text") or "").strip()
                if cond_t and due == "-":
                    due = f"If: {cond_t}"
                prio = str(a.get("priority") or "").strip().capitalize() or "-"
                done = str(a.get("status") or "").strip().lower() == "completed"
                kind_tag = (
                    " [Timeline Update]" if ckind == "timeline_update"
                    else (" [Investigation]" if ckind == "investigation"
                          else (" [Conditional]" if ckind == "conditional" else ""))
                )
            else:
                desc = clean_user_facing_text(str(a or ""))
                own, due, prio, done, kind_tag = "-", "-", "-", False, ""
            if not desc or is_greeting_or_chatter(desc):
                continue
            bg = "#FFFFFF" if idx % 2 == 0 else "#F8FAFC"
            prefix = "[Done] " if done else ""
            act_rows.append(
                f"<tr style='background-color:{bg};'>"
                f"<td style='border:1px solid #E2E8F0;padding:6pt 8pt;font-size:9.8pt;color:#1E293B;'>{html.escape(prefix + desc)}{html.escape(kind_tag)}</td>"
                f"<td style='border:1px solid #E2E8F0;padding:6pt 8pt;font-size:9.5pt;color:#334155;'>{html.escape(own)}</td>"
                f"<td style='border:1px solid #E2E8F0;padding:6pt 8pt;font-size:9.5pt;color:#334155;'>{html.escape(due)}</td>"
                f"<td style='border:1px solid #E2E8F0;padding:6pt 8pt;font-size:9.5pt;color:#334155;'>{html.escape(prio)}</td>"
                "</tr>"
            )
        if act_rows:
            sections.append(
                "<h2 style='font-size:12pt;font-weight:bold;color:#1B365D;margin:14pt 0 6pt 0;"
                "padding-bottom:3pt;border-bottom:1px solid #CBD5E1;'>Action Items</h2>"
                "<table width='100%' cellspacing='0' cellpadding='0' style='border-collapse:collapse;margin-bottom:8pt;'>"
                "<tr style='background-color:#1B365D;'>"
                "<th align='left' width='50%' style='border:1px solid #1B365D;padding:6pt 8pt;font-size:9pt;color:#FFFFFF;'>Task</th>"
                "<th align='left' width='20%' style='border:1px solid #1B365D;padding:6pt 8pt;font-size:9pt;color:#FFFFFF;'>Owner</th>"
                "<th align='left' width='17%' style='border:1px solid #1B365D;padding:6pt 8pt;font-size:9pt;color:#FFFFFF;'>Due / Trigger</th>"
                "<th align='left' width='13%' style='border:1px solid #1B365D;padding:6pt 8pt;font-size:9pt;color:#FFFFFF;'>Priority</th>"
                "</tr>"
                + "".join(act_rows)
                + "</table>"
            )

        # Detailed & Internal Notes: Follow-Ups, Risks & Blockers, Open Questions
        if mode_l in ("detailed", "internal_notes"):
            fu_raw = cls._pdf_safe_list(m.get("follow_ups_json") or m.get("follow_ups"))
            fu_items: List[str] = []
            for fu in fu_raw:
                if isinstance(fu, dict):
                    desc = clean_user_facing_text(str(fu.get("item") or fu.get("description") or ""))
                    own = str(fu.get("owner") or "").strip()
                    if own.lower() in {"unassigned", "owner unknown", "none", "null", "n/a"}:
                        own = ""
                else:
                    desc = clean_user_facing_text(str(fu or ""))
                    own = ""
                if not desc or is_greeting_or_chatter(desc):
                    continue
                own_tag = f" <span style='color:#475569;font-size:9pt;'>({html.escape(own)})</span>" if own else ""
                fu_items.append(f"<li style='margin:0 0 4pt 0;'>{html.escape(desc)}{own_tag}</li>")
            if fu_items:
                sections.append(
                    "<h2 style='font-size:12pt;font-weight:bold;color:#1B365D;margin:14pt 0 6pt 0;"
                    "padding-bottom:3pt;border-bottom:1px solid #CBD5E1;'>Follow-Ups &amp; Next Steps</h2>"
                    f"<ul style='margin:4pt 0 8pt 16pt;padding:0;font-size:10pt;line-height:1.45;color:#1E293B;'>{''.join(fu_items)}</ul>"
                )

            raw_risks = (
                m.get("risks_and_blockers_list")
                or m.get("risks_and_blockers")
                or m.get("risks", [])
            )
            rk_iter = raw_risks if isinstance(raw_risks, list) else (raw_risks.splitlines() if isinstance(raw_risks, str) else [])
            rk_items: List[str] = []
            for r in rk_iter:
                if isinstance(r, dict):
                    itype = str(r.get("item_type") or r.get("type") or "risk").strip().lower()
                    cert = str(r.get("certainty") or "").strip().lower()
                    desc = clean_user_facing_text(str(r.get("description") or r.get("risk") or r.get("title") or ""))
                    mit = clean_user_facing_text(str(r.get("mitigation_or_resolution") or r.get("mitigation") or ""))
                    if mit.lower() in {"none", "n/a", "null", "under review"}:
                        mit = ""
                    sev = str(r.get("impact") or r.get("severity") or "Medium").strip().capitalize()
                    cert_labels = {
                        "confirmed_blocker": "Confirmed Blocker",
                        "system_constraint": "System Constraint",
                        "under_investigation": "Under Investigation",
                        "potential_risk": f"{sev} Risk",
                    }
                    lbl = cert_labels.get(cert, "Blocker" if itype == "blocker" else f"{sev} Risk")
                else:
                    desc = clean_user_facing_text(str(r or "").lstrip("•-* "))
                    mit = ""
                    lbl = "Risk"
                if not desc or is_greeting_or_chatter(desc):
                    continue
                mit_html = f"<div style='font-size:9.5pt;color:#475569;margin-top:2pt;'><b>Mitigation:</b> {html.escape(mit)}</div>" if mit else ""
                rk_items.append(
                    f"<li style='margin:0 0 6pt 0;'><b>[{html.escape(lbl)}]</b> {html.escape(desc)}{mit_html}</li>"
                )
            if rk_items:
                sections.append(
                    "<h2 style='font-size:12pt;font-weight:bold;color:#1B365D;margin:14pt 0 6pt 0;"
                    "padding-bottom:3pt;border-bottom:1px solid #CBD5E1;'>Risks &amp; Blockers</h2>"
                    f"<ul style='margin:4pt 0 8pt 16pt;padding:0;font-size:10pt;line-height:1.45;color:#1E293B;'>{''.join(rk_items)}</ul>"
                )

            oq_raw = cls._pdf_safe_list(m.get("open_questions_json") or m.get("open_questions"))
            oq_items: List[str] = []
            seen_oq = set()
            for q in oq_raw:
                qt = clean_user_facing_text(str(q.get("question") or q.get("description") or "") if isinstance(q, dict) else str(q or ""))
                if not qt or is_greeting_or_chatter(qt) or is_non_substantive_question(qt):
                    continue
                if qt.lower() in seen_oq:
                    continue
                seen_oq.add(qt.lower())
                oq_items.append(f"<li style='margin:0 0 4pt 0;'>{html.escape(qt)}</li>")
            if oq_items:
                sections.append(
                    "<h2 style='font-size:12pt;font-weight:bold;color:#1B365D;margin:14pt 0 6pt 0;"
                    "padding-bottom:3pt;border-bottom:1px solid #CBD5E1;'>Open Questions</h2>"
                    f"<ul style='margin:4pt 0 8pt 16pt;padding:0;font-size:10pt;line-height:1.45;color:#1E293B;'>{''.join(oq_items)}</ul>"
                )

        if include_transcript:
            segments = m.get("segments") or []
            if segments:
                seg_rows = []
                for s in segments:
                    ts = format_seconds_hms(float(s.get("start_time", 0.0)))
                    spk = html.escape(str(s.get("speaker") or "Speaker"))
                    txt = html.escape(str(s.get("text") or "").strip())
                    if txt:
                        seg_rows.append(
                            f"<div style='margin:0 0 4pt 0;font-size:9.5pt;'>"
                            f"<span style='color:#64748B;'>[{ts}]</span> <b>{spk}:</b> {txt}</div>"
                        )
                if seg_rows:
                    sections.append(
                        "<h2 style='font-size:12pt;font-weight:bold;color:#1B365D;margin:14pt 0 6pt 0;"
                        "padding-bottom:3pt;border-bottom:1px solid #CBD5E1;'>Transcript</h2>"
                        + "".join(seg_rows)
                    )

        if not sections:
            sections.append("<p style='font-size:10pt;color:#64748B;'>No meeting summary details recorded.</p>")

        part_html = (
            f"<div style='font-size:9.5pt;color:#475569;margin-top:3pt;'><b>Participants:</b> {html.escape(participants)}</div>"
            if participants else ""
        )
        mode_tag = (
            "BRIEF SUMMARY" if mode_l == "brief"
            else ("INTERNAL MEETING NOTES" if mode_l == "internal_notes" else "DETAILED SUMMARY")
        )
        gen_ts = datetime.now().strftime("%b %d, %Y · %I:%M %p").replace(" 0", " ")

        return f"""<!DOCTYPE html>
<html>
<head><meta charset="utf-8"></head>
<body style="font-family:'Segoe UI',Arial,sans-serif;font-size:10pt;color:#1E293B;line-height:1.45;">
  <table width="100%" cellspacing="0" cellpadding="0" style="border-collapse:collapse;margin-bottom:10pt;border-bottom:2px solid #1B365D;">
    <tr>
      <td style="padding:0 0 10pt 0;">
        <div style="font-size:8.5pt;font-weight:bold;color:#1A73E8;letter-spacing:1px;margin-bottom:3pt;">VOX MEETING REPORT · {mode_tag}</div>
        <div style="font-size:18pt;font-weight:bold;color:#0F172A;margin-bottom:4pt;">{title}</div>
        <div style="font-size:9.5pt;color:#475569;">{meta_line}</div>
        {part_html}
      </td>
    </tr>
  </table>
  {''.join(sections)}
  <div style="margin-top:16pt;padding-top:6pt;border-top:1px solid #E2E8F0;font-size:8.5pt;color:#64748B;">
    Generated by VOX Local Meeting Intelligence · {html.escape(gen_ts)}
  </div>
</body>
</html>
"""

    @staticmethod
    def _rl_escape(text: Any) -> str:
        """Escape arbitrary text safely for ReportLab Paragraph XML markup."""
        s = str(text or "")
        s = re.sub(r"[\x00-\x08\x0b\x0c\x0e-\x1f]", "", s)
        return html.escape(s, quote=False)

    @classmethod
    def _rl_inline_markdown(cls, text: str) -> str:
        """Escape ReportLab XML safely and render **bold** and `code` cleanly without leaking raw Markdown."""
        esc = cls._rl_escape(text)
        esc = re.sub(r"`([^`]+)`", r"<font name='Courier' size='8.4'>\1</font>", esc)
        esc = re.sub(r"\*\*([^*]+)\*\*", r"<b>\1</b>", esc)
        esc = re.sub(r"(?<!\*)\*([^*]+)\*(?!\*)", r"<i>\1</i>", esc)
        return esc

    @classmethod
    def _render_pdf_reportlab(
        cls,
        meeting: Dict[str, Any],
        target_path: Path,
        detail_mode: str = "detailed",
        include_transcript: bool = False,
    ) -> Path:
        """
        Publication-grade Google Material Design 3 ReportLab Platypus PDF renderer driven strictly
        from the canonical single-source-of-truth meeting report model:
        - Brief & Detailed PDFs never disagree on decisions, owners, deadlines, or risks
        - Deep Slate ink + Google Blue accent + tonal headers & horizontal hairlines (zero heavy Excel grids)
        - Honest Scheduled vs. Recording Start metadata & Recording Coverage notice when partial capture
        - Zero raw Markdown syntax leaks, zero 'Owner needed'/'Owner Unknown'/'—' placeholders
        - Custom two-pass NumberedCanvas with running header & `Page X of Y` footer
        """
        from reportlab.lib import colors
        from reportlab.lib.enums import TA_LEFT
        from reportlab.lib.pagesizes import A4
        from reportlab.lib.styles import ParagraphStyle, getSampleStyleSheet
        from reportlab.lib.units import mm
        from reportlab.pdfgen import canvas as rl_canvas
        from reportlab.platypus import (
            CondPageBreak,
            HRFlowable,
            KeepTogether,
            Paragraph,
            SimpleDocTemplate,
            Spacer,
            Table,
            TableStyle,
        )

        from voxlocal.engine.report_model import build_meeting_report_model

        m = meeting if isinstance(meeting, dict) else {}
        raw_mode = str(detail_mode or "").strip().lower()
        if raw_mode == "brief":
            mode_l = "brief"
        elif raw_mode in ("internal_notes", "internal", "memo"):
            mode_l = "internal_notes"
        else:
            mode_l = "detailed"

        report = build_meeting_report_model(m, detail_mode=("brief" if mode_l == "brief" else "detailed"))
        meta = report["meta"]
        brief_v = report["brief"]
        det_v = report["detailed"]
        cov = meta["coverage"]

        # Google Material Design 3 Print Color Tokens (Restrained Hierarchy)
        INK = colors.HexColor("#0F172A")
        ACCENT = colors.HexColor("#1967D2")
        TEXT_BODY = colors.HexColor("#1E293B")
        TEXT_MUTED = colors.HexColor("#475569")
        TEXT_DIM = colors.HexColor("#64748B")
        BG_CALLOUT = colors.HexColor("#F8FAFC")
        BG_TONAL_HDR = colors.HexColor("#F1F5F9")
        BG_ZEBRA = colors.HexColor("#FAFCFF")
        BORDER_HAIRLINE = colors.HexColor("#E2E8F0")
        BORDER_MID = colors.HexColor("#CBD5E1")
        AMBER_BG = colors.HexColor("#FFFBEB")
        AMBER_ACCENT = colors.HexColor("#D97706")
        AMBER_TEXT = colors.HexColor("#92400E")

        title_raw = str(meta.get("title") or m.get("title") or "Untitled Meeting").strip()
        started = str(meta.get("recording_start_str") or "").strip() or format_meeting_local_datetime(
            m.get("started_at") or m.get("created_at") or "",
            str(m.get("timezone") or ""),
        )
        dur_str = str(meta.get("duration_str") or "Not Specified")
        plat = str(meta.get("platform") or "Meeting").strip()
        gen_ts = datetime.now().strftime("%b %d, %Y · %I:%M %p").replace(" 0", " ")
        participants = ", ".join(p["name"] for p in (meta.get("participants") or [])[:12])

        mode_banner = (
            "VOX EXECUTIVE BRIEF" if mode_l == "brief"
            else ("VOX INTERNAL MEETING NOTES" if mode_l == "internal_notes" else "VOX DETAILED MEETING REPORT")
        )

        # Font priority: bundled Google Sans -> Windows Segoe UI -> Helvetica
        base_font = "Helvetica"
        bold_font = "Helvetica-Bold"
        italic_font = "Helvetica-Oblique"
        try:
            from reportlab.pdfbase import pdfmetrics
            from reportlab.pdfbase.ttfonts import TTFont
            from voxlocal.core.logger import get_app_root

            font_candidates = [
                (
                    "VoxGoogleSans",
                    get_app_root() / "assets" / "fonts" / "GoogleSans-Regular.ttf",
                    get_app_root() / "assets" / "fonts" / "GoogleSans-Bold.ttf",
                    get_app_root() / "assets" / "fonts" / "GoogleSans-Italic.ttf",
                ),
                (
                    "VoxSegoe",
                    Path(os.environ.get("WINDIR", r"C:\Windows")) / "Fonts" / "segoeui.ttf",
                    Path(os.environ.get("WINDIR", r"C:\Windows")) / "Fonts" / "segoeuib.ttf",
                    Path(os.environ.get("WINDIR", r"C:\Windows")) / "Fonts" / "segoeuii.ttf",
                ),
            ]
            for fam, reg_ttf, bold_ttf, ital_ttf in font_candidates:
                if reg_ttf.is_file() and bold_ttf.is_file():
                    if fam not in pdfmetrics.getRegisteredFontNames():
                        pdfmetrics.registerFont(TTFont(fam, str(reg_ttf)))
                        pdfmetrics.registerFont(TTFont(f"{fam}-Bold", str(bold_ttf)))
                        pdfmetrics.registerFont(TTFont(f"{fam}-Italic", str(ital_ttf if ital_ttf.is_file() else reg_ttf)))
                        pdfmetrics.registerFontFamily(
                            fam,
                            normal=fam,
                            bold=f"{fam}-Bold",
                            italic=f"{fam}-Italic",
                            boldItalic=f"{fam}-Bold",
                        )
                    base_font = fam
                    bold_font = f"{fam}-Bold"
                    italic_font = f"{fam}-Italic"
                    break
        except Exception:
            base_font, bold_font, italic_font = "Helvetica", "Helvetica-Bold", "Helvetica-Oblique"

        styles = getSampleStyleSheet()
        st_eyebrow = ParagraphStyle(
            "VoxEyebrow", parent=styles["Normal"], fontName=bold_font, fontSize=8.0,
            leading=10.5, textColor=ACCENT, spaceAfter=3, alignment=TA_LEFT,
        )
        st_title = ParagraphStyle(
            "VoxTitle", parent=styles["Title"], fontName=bold_font, fontSize=18.5,
            leading=23, textColor=INK, spaceAfter=6, alignment=TA_LEFT,
        )
        st_meta = ParagraphStyle(
            "VoxMeta", parent=styles["Normal"], fontName=base_font, fontSize=8.8,
            leading=12.8, textColor=TEXT_MUTED, spaceAfter=1,
        )
        st_cov = ParagraphStyle(
            "VoxCoverage", parent=styles["Normal"], fontName=base_font, fontSize=8.8,
            leading=12.6, textColor=AMBER_TEXT, spaceAfter=0,
        )
        st_h2 = ParagraphStyle(
            "VoxH2", parent=styles["Heading2"], fontName=bold_font, fontSize=11.8,
            leading=15, textColor=INK, spaceBefore=13, spaceAfter=4, keepWithNext=True,
        )
        st_h3 = ParagraphStyle(
            "VoxH3", parent=styles["Heading3"], fontName=bold_font, fontSize=10.2,
            leading=13.5, textColor=INK, spaceBefore=7, spaceAfter=3, keepWithNext=True,
        )
        st_body = ParagraphStyle(
            "VoxBody", parent=styles["Normal"], fontName=base_font, fontSize=9.6,
            leading=14.4, textColor=TEXT_BODY, spaceAfter=5,
        )
        st_small = ParagraphStyle(
            "VoxSmall", parent=styles["Normal"], fontName=base_font, fontSize=8.6,
            leading=12.4, textColor=TEXT_MUTED, spaceAfter=3,
        )
        st_bullet = ParagraphStyle(
            "VoxBullet", parent=styles["Normal"], fontName=base_font, fontSize=9.5,
            leading=14.0, textColor=TEXT_BODY, leftIndent=12, firstLineIndent=-8, spaceAfter=4.5,
        )
        st_th = ParagraphStyle(
            "VoxTH", parent=styles["Normal"], fontName=bold_font, fontSize=8.2,
            leading=11.0, textColor=TEXT_MUTED,
        )
        st_td = ParagraphStyle(
            "VoxTD", parent=styles["Normal"], fontName=base_font, fontSize=8.9,
            leading=12.6, textColor=TEXT_BODY,
        )
        st_td_bold = ParagraphStyle(
            "VoxTDBold", parent=styles["Normal"], fontName=bold_font, fontSize=8.9,
            leading=12.6, textColor=INK,
        )

        # Clean borderless-vertical Material 3 table style helper
        def _m3_table_style() -> TableStyle:
            return TableStyle([
                ("BACKGROUND", (0, 0), (-1, 0), BG_TONAL_HDR),
                ("ROWBACKGROUNDS", (0, 1), (-1, -1), [colors.white, BG_ZEBRA]),
                ("LINEBELOW", (0, 0), (-1, 0), 1.0, BORDER_MID),
                ("LINEBELOW", (0, 1), (-1, -1), 0.5, BORDER_HAIRLINE),
                ("TOPPADDING", (0, 0), (-1, -1), 6),
                ("BOTTOMPADDING", (0, 0), (-1, -1), 6),
                ("LEFTPADDING", (0, 0), (-1, -1), 7),
                ("RIGHTPADDING", (0, 0), (-1, -1), 7),
                ("VALIGN", (0, 0), (-1, -1), "TOP"),
            ])

        class _VoxNumberedCanvas(rl_canvas.Canvas):
            def __init__(self, *args: Any, **kwargs: Any) -> None:
                super().__init__(*args, **kwargs)
                self._saved_page_states: List[Dict[str, Any]] = []

            def showPage(self) -> None:
                self._saved_page_states.append(dict(self.__dict__))
                self._startPage()

            def save(self) -> None:
                total_pages = len(self._saved_page_states)
                for state in self._saved_page_states:
                    self.__dict__.update(state)
                    self._draw_chrome(total_pages)
                    super().showPage()
                super().save()

            def _draw_chrome(self, total_pages: int) -> None:
                page_w, page_h = A4
                margin_x = 18 * mm
                self.saveState()
                if self._pageNumber > 1:
                    self.setStrokeColor(BORDER_HAIRLINE)
                    self.setLineWidth(0.6)
                    self.line(margin_x, page_h - 13 * mm, page_w - margin_x, page_h - 13 * mm)
                    self.setFont(bold_font, 8)
                    self.setFillColor(INK)
                    short_t = title_raw if len(title_raw) <= 68 else (title_raw[:65] + "...")
                    self.drawString(margin_x, page_h - 11 * mm, f"VOX  ·  {short_t}")
                    self.setFont(base_font, 7.8)
                    self.setFillColor(TEXT_DIM)
                    self.drawRightString(page_w - margin_x, page_h - 11 * mm, mode_banner)
                self.setStrokeColor(BORDER_HAIRLINE)
                self.setLineWidth(0.6)
                self.line(margin_x, 13 * mm, page_w - margin_x, 13 * mm)
                self.setFont(base_font, 7.8)
                self.setFillColor(TEXT_DIM)
                self.drawString(margin_x, 9.5 * mm, f"VOX Local Meeting Intelligence (100% Offline)  ·  Generated {gen_ts}")
                self.drawRightString(page_w - margin_x, 9.5 * mm, f"Page {self._pageNumber} of {total_pages}")
                self.restoreState()

        doc = SimpleDocTemplate(
            str(target_path),
            pagesize=A4,
            leftMargin=18 * mm,
            rightMargin=18 * mm,
            topMargin=18 * mm,
            bottomMargin=18 * mm,
            title=title_raw,
            author="VOX Local Meeting Intelligence",
        )
        usable_w = A4[0] - 36 * mm
        story: List[Any] = []
        sec_num = 0

        def _add_section_header(heading_title: str) -> List[Any]:
            nonlocal sec_num
            if mode_l == "internal_notes":
                sec_num += 1
                txt = f"{sec_num}. {heading_title}"
            else:
                txt = heading_title
            return [
                Paragraph(cls._rl_escape(txt), st_h2),
                HRFlowable(width="100%", thickness=0.6, color=BORDER_HAIRLINE, spaceBefore=0, spaceAfter=6),
            ]

        def _status_color_hex(status_val: str) -> str:
            sl = str(status_val or "").strip().lower()
            if sl in ("confirmed", "selected", "completed", "complementary"):
                return "#047857"
            if sl in ("not_selected",):
                return "#475569"
            if sl in ("proposed", "requested"):
                return "#1967D2"
            if sl in ("under_investigation",):
                return "#6D28D9"
            if sl in ("system_constraint", "dependency"):
                return "#475569"
            if sl in ("confirmed_blocker", "blocker", "rejected"):
                return "#B91C1C"
            return "#B45309"

        # ── Document Header Block (Material 3 Clean Metadata) ──────────────
        story.append(Paragraph(cls._rl_escape(mode_banner), st_eyebrow))
        story.append(Paragraph(cls._rl_escape(title_raw), st_title))

        when_txt = f"<b>Recorded:</b> {cls._rl_escape(started or 'Not Specified')}"
        if meta.get("scheduled_time_range") and cov.get("late_start_sec", 0) >= 45:
            when_txt += f"  <font color='#64748B'>(Scheduled {cls._rl_escape(meta['scheduled_time_range'])})</font>"
        meta_rows = [
            [
                Paragraph(when_txt, st_meta),
                Paragraph(f"<b>Duration:</b> {cls._rl_escape(dur_str)}  ·  <b>Platform:</b> {cls._rl_escape(plat)}", st_meta),
            ]
        ]
        spk_attr = meta.get("speaker_attribution") or {}
        sched_invitees = [
            str(a.get("name") or "").strip()
            for a in (spk_attr.get("scheduled_attendees") or [])
            if str(a.get("name") or "").strip()
        ]
        unknown_cnt = len(spk_attr.get("unknown_speakers") or [])
        obs_labels: List[str] = []
        for p in (meta.get("participants") or []):
            nm = str(p.get("name") or "").strip()
            if not nm:
                continue
            tier = str(p.get("identity_tier") or "")
            if tier == "inferred":
                obs_labels.append(f"{nm} (inferred)")
            else:
                obs_labels.append(nm)
        obs_str = ", ".join(obs_labels) if obs_labels else participants
        span_rows = 0
        if obs_str:
            lbl_p = "Observed Speakers:" if unknown_cnt > 0 else "Participants:"
            meta_rows.append([
                Paragraph(f"<b>{lbl_p}</b> {cls._rl_escape(obs_str)}", st_meta),
                Paragraph("", st_meta),
            ])
            span_rows += 1
        if sched_invitees and unknown_cnt > 0:
            meta_rows.append([
                Paragraph(f"<b>Calendar Invitees:</b> {cls._rl_escape(', '.join(sched_invitees[:12]))}", st_meta),
                Paragraph("", st_meta),
            ])
            span_rows += 1
        meta_tbl = Table(meta_rows, colWidths=[usable_w * 0.62, usable_w * 0.38])
        meta_style_cmds = [
            ("BACKGROUND", (0, 0), (-1, -1), BG_CALLOUT),
            ("LINEABOVE", (0, 0), (-1, 0), 2.0, ACCENT),
            ("LINEBELOW", (0, -1), (-1, -1), 0.6, BORDER_HAIRLINE),
            ("TOPPADDING", (0, 0), (-1, -1), 5),
            ("BOTTOMPADDING", (0, 0), (-1, -1), 5),
            ("LEFTPADDING", (0, 0), (-1, -1), 9),
            ("RIGHTPADDING", (0, 0), (-1, -1), 9),
            ("VALIGN", (0, 0), (-1, -1), "TOP"),
        ]
        for r_i in range(1, 1 + span_rows):
            meta_style_cmds.append(("SPAN", (0, r_i), (1, r_i)))
        meta_tbl.setStyle(TableStyle(meta_style_cmds))
        story.append(meta_tbl)

        # Conditional Recording Coverage Banner
        if cov.get("is_partial_capture") and cov.get("coverage_note"):
            story.append(Spacer(1, 5))
            cov_tbl = Table(
                [[Paragraph(f"<b>Recording Coverage Notice:</b> {cls._rl_escape(cov['coverage_note'])}", st_cov)]],
                colWidths=[usable_w],
            )
            cov_tbl.setStyle(TableStyle([
                ("BACKGROUND", (0, 0), (-1, -1), AMBER_BG),
                ("LINEBEFORE", (0, 0), (0, -1), 3.0, AMBER_ACCENT),
                ("TOPPADDING", (0, 0), (-1, -1), 6),
                ("BOTTOMPADDING", (0, 0), (-1, -1), 6),
                ("LEFTPADDING", (0, 0), (-1, -1), 9),
                ("RIGHTPADDING", (0, 0), (-1, -1), 9),
            ]))
            story.append(cov_tbl)
        story.append(Spacer(1, 5))

        # ── 1. Executive Summary & Business Context Callout ────────────────
        chosen_sum = det_v["executive_summary"] if mode_l in ("detailed", "internal_notes") else brief_v["purpose_and_outcome"]
        purpose_txt = det_v.get("meeting_purpose") or ""
        biz_ctx = det_v.get("business_context") or ""
        outcome_txt = det_v.get("overall_outcome") or ""

        callout_paras: List[Any] = []
        if mode_l in ("detailed", "internal_notes") and purpose_txt and purpose_txt.lower() not in (chosen_sum or "").lower():
            callout_paras.append(Paragraph(f"<b>Meeting Purpose:</b> {cls._rl_inline_markdown(purpose_txt)}", st_body))
        if mode_l in ("detailed", "internal_notes") and biz_ctx and biz_ctx.lower() not in (chosen_sum or "").lower():
            callout_paras.append(Paragraph(f"<b>Business Context:</b> {cls._rl_inline_markdown(biz_ctx)}", st_body))
        if chosen_sum:
            for para in [p.strip() for p in re.split(r"\n{2,}", chosen_sum) if p.strip()]:
                clean_p = re.sub(r"^#{1,4}\s+", "", para).strip()
                if clean_p:
                    callout_paras.append(Paragraph(cls._rl_inline_markdown(clean_p), st_body))
        if outcome_txt and outcome_txt.lower() not in (chosen_sum or "").lower():
            callout_paras.append(Paragraph(f"<b>Outcome:</b> {cls._rl_inline_markdown(outcome_txt)}", st_body))

        if callout_paras:
            callout_tbl = Table([[callout_paras]], colWidths=[usable_w])
            callout_tbl.setStyle(TableStyle([
                ("BACKGROUND", (0, 0), (-1, -1), BG_CALLOUT),
                ("LINEBEFORE", (0, 0), (0, -1), 3.0, ACCENT),
                ("TOPPADDING", (0, 0), (-1, -1), 8),
                ("BOTTOMPADDING", (0, 0), (-1, -1), 6),
                ("LEFTPADDING", (0, 0), (-1, -1), 11),
                ("RIGHTPADDING", (0, 0), (-1, -1), 10),
            ]))
            hdr_title = "Executive Overview & Business Context" if mode_l == "internal_notes" else "Executive Summary"
            story.append(KeepTogether(_add_section_header(hdr_title) + [callout_tbl]))

        # ── 2. Key Highlights / Takeaways ──────────────────────────────────
        kps = brief_v["key_highlights"] if mode_l == "brief" else det_v["key_points"]
        tk_flows: List[Any] = []
        for kp in kps:
            pref = f"<b>{cls._rl_escape(kp['topic'])}:</b> " if kp.get("topic") else ""
            tk_flows.append(Paragraph(f"•  {pref}{cls._rl_inline_markdown(kp['summary'])}", st_bullet))
        if tk_flows:
            story.append(KeepTogether(_add_section_header("Key Highlights" if mode_l == "brief" else "Key Takeaways") + tk_flows[:2]))
            story.extend(tk_flows[2:])

        # ── 3. Topics, Specs & Options (Detailed & Internal Notes) ─────────
        if mode_l in ("detailed", "internal_notes"):
            topic_cards: List[Any] = []
            for top in det_v["topics"]:
                ts_ref = str(top.get("timestamp_str") or "").strip()
                ts_tag = f"  <font color='#64748B' size='8'>[{cls._rl_escape(ts_ref)}]</font>" if (ts_ref and ts_ref != "00:00") else ""
                block: List[Any] = [Paragraph(f"{cls._rl_escape(top['title'])}{ts_tag}", st_h3)]
                if top.get("summary"):
                    block.append(Paragraph(cls._rl_inline_markdown(top["summary"]), st_body))
                for b in (top.get("details") or []):
                    block.append(Paragraph(f"•  {cls._rl_inline_markdown(b)}", st_bullet))
                topic_cards.append(KeepTogether(block))
            if topic_cards:
                hdr_t = "Detailed Topic Notes" if mode_l == "internal_notes" else "Topics Discussed"
                story.append(KeepTogether(_add_section_header(hdr_t) + [topic_cards[0]]))
                story.extend(topic_cards[1:])

            # 4. Requested Changes & Field-Level Specifications
            if det_v["requirements_specs"]:
                req_data: List[List[Any]] = [[
                    Paragraph("AREA / FIELD", st_th),
                    Paragraph("REQUESTED CHANGE & CURRENT STATE", st_th),
                    Paragraph("STATUS", st_th),
                    Paragraph("REF", st_th),
                ]]
                for rq in det_v["requirements_specs"]:
                    rhex = _status_color_hex(rq["status"])
                    cur_b = rq.get("current_behavior") or ""
                    desc_html = cls._rl_inline_markdown(rq["requested_change"]) + (
                        f"<br/><font color='#64748B' size='8'>Current: {cls._rl_inline_markdown(cur_b)}</font>"
                        if cur_b and cur_b != "Not Specified" else ""
                    )
                    req_data.append([
                        Paragraph(f"<b>{cls._rl_escape(rq['area'])}</b><br/><font color='#475569' size='8'>{cls._rl_escape(rq['field_label'])}</font>", st_td),
                        Paragraph(desc_html, st_td),
                        Paragraph(f"<font color='{rhex}'><b>{cls._rl_escape(rq['status_label'])}</b></font>", st_td),
                        Paragraph(cls._rl_escape(rq["timestamp_str"] or ""), st_small),
                    ])
                req_tbl = Table(req_data, colWidths=[usable_w * 0.25, usable_w * 0.51, usable_w * 0.14, usable_w * 0.10], repeatRows=1)
                req_tbl.setStyle(_m3_table_style())
                story.append(CondPageBreak(115))
                story.extend(_add_section_header("Requested Changes & Specifications"))
                story.append(req_tbl)
                story.append(Spacer(1, 4))

            # 5. Options & Trade-Offs Evaluated
            if det_v["options_discussed"]:
                opt_data: List[List[Any]] = [[
                    Paragraph("OPTION", st_th),
                    Paragraph("APPROACH & TRADE-OFFS", st_th),
                    Paragraph("STATUS", st_th),
                ]]
                for op in det_v["options_discussed"]:
                    ohex = _status_color_hex(op["status"])
                    cons = op.get("considerations") or ""
                    body_html = cls._rl_inline_markdown(op["description"]) + (
                        f"<br/><font color='#64748B' size='8'>Trade-offs: {cls._rl_inline_markdown(cons)}</font>"
                        if cons and cons != "Not Specified" else ""
                    )
                    opt_data.append([
                        Paragraph(cls._rl_escape(op["option"]), st_td_bold),
                        Paragraph(body_html, st_td),
                        Paragraph(f"<font color='{ohex}'><b>{cls._rl_escape(op['status_label'])}</b></font>", st_td),
                    ])
                opt_tbl = Table(opt_data, colWidths=[usable_w * 0.24, usable_w * 0.57, usable_w * 0.19], repeatRows=1)
                opt_tbl.setStyle(_m3_table_style())
                story.append(CondPageBreak(115))
                story.extend(_add_section_header("Options & Trade-Offs Evaluated"))
                story.append(opt_tbl)
                story.append(Spacer(1, 4))

        # ── 6. Decisions (Strictly Separated: Confirmed vs Proposed/Pending) ──
        conf_list = brief_v["confirmed_decisions"] if mode_l == "brief" else det_v["confirmed_decisions"]
        prop_list = brief_v["pending_proposals"] if mode_l == "brief" else det_v["proposed_validations"]
        rej_list = [] if mode_l == "brief" else det_v["rejected_approaches"]

        def _dec_para(d: Dict[str, Any]) -> Paragraph:
            ts_str = str(d.get("timestamp_str") or "").strip()
            ts_part = f"  <font color='#64748B' size='8'>[{cls._rl_escape(ts_str)}]</font>" if (ts_str and ts_str != "00:00") else ""
            st_hex = _status_color_hex(d["status"])
            rat = d.get("rationale") or ""
            rat_line = f"<br/><font color='#475569' size='8.6'>{cls._rl_inline_markdown(rat)}</font>" if rat else ""
            return Paragraph(
                f"•  <b>{cls._rl_inline_markdown(d['decision'])}</b>  <font color='{st_hex}' size='8.1'><b>[{cls._rl_escape(d['status_label'])}]</b></font>{ts_part}{rat_line}",
                st_bullet,
            )

        if conf_list:
            c_flows = [_dec_para(d) for d in conf_list]
            story.append(KeepTogether(_add_section_header("Confirmed Decisions") + c_flows[:2]))
            story.extend(c_flows[2:])
        if prop_list:
            p_flows = [_dec_para(d) for d in prop_list]
            story.append(KeepTogether(_add_section_header("Proposed Solutions & Pending Validations") + p_flows[:2]))
            story.extend(p_flows[2:])
        if rej_list:
            r_flows = [_dec_para(d) for d in rej_list]
            story.append(KeepTogether(_add_section_header("Rejected Approaches") + r_flows[:2]))
            story.extend(r_flows[2:])

        # ── 7. Action Items & Commitments Register ─────────────────────────
        acts = brief_v["top_actions"] if mode_l == "brief" else det_v["action_items"]
        if acts:
            act_data: List[List[Any]] = [[
                Paragraph("ACTION / COMMITMENT", st_th),
                Paragraph("OWNER", st_th),
                Paragraph("TARGET DATE", st_th),
                Paragraph("TYPE / PRIORITY", st_th),
            ]]
            for a in acts:
                prefix = "[Done] " if a["status"] == "completed" else ""
                ts_str = str(a.get("timestamp_str") or "").strip()
                ts_tag = f" <font color='#64748B' size='7.8'>[{cls._rl_escape(ts_str)}]</font>" if (ts_str and ts_str != "00:00") else ""
                ctx_note = a.get("context") or ""
                cond_note = a.get("condition") or ""
                sub_lines: List[str] = []
                if ctx_note and len(ctx_note) > 12:
                    sub_lines.append(f"<font color='#64748B' size='7.8'>{cls._rl_inline_markdown(ctx_note)}</font>")
                if cond_note:
                    sub_lines.append(f"<font color='#475569' size='7.8'><i>Condition: {cls._rl_inline_markdown(cond_note)}</i></font>")
                ctx_sub = ("<br/>" + "<br/>".join(sub_lines)) if sub_lines else ""
                if a["owner_assigned"]:
                    own_html = f"<b>{cls._rl_escape(a['owner_display'])}</b>" + (
                        "<br/><font color='#64748B' size='7.6'>Team</font>" if a.get("owner_type") == "team" else ""
                    )
                else:
                    own_html = "<font color='#64748B'><i>Owner Not Assigned</i></font>"
                due_disp = a["due_display"]
                due_html = cls._rl_escape(due_disp) if a["due_specified"] else "<font color='#64748B'><i>Not Specified</i></font>"
                tp_parts = [f"<b>{cls._rl_escape(a['commitment_kind_label'])}</b>"] + ([cls._rl_escape(a["priority"])] if a.get("priority") else [])
                act_data.append([
                    Paragraph(f"{cls._rl_inline_markdown(prefix + a['description'])}{ts_tag}{ctx_sub}", st_td),
                    Paragraph(own_html, st_td),
                    Paragraph(due_html, st_td),
                    Paragraph("<br/>".join(tp_parts), st_small),
                ])
            act_tbl = Table(act_data, colWidths=[usable_w * 0.44, usable_w * 0.22, usable_w * 0.19, usable_w * 0.15], repeatRows=1)
            act_tbl.setStyle(_m3_table_style())
            hdr_a = "Agreed Next Steps & Ownership" if mode_l == "internal_notes" else "Action Items & Commitments"
            story.append(CondPageBreak(115))
            story.extend(_add_section_header(hdr_a))
            story.append(act_tbl)
            story.append(Spacer(1, 4))

        # ── 8. Risks & Constraints, Open Questions, Deduplicated Follow-Ups ─
        rk_list = det_v["risks"][:3] if mode_l == "brief" else det_v["risks"]
        if rk_list:
            rk_flows = []
            for r in rk_list:
                c_hex = _status_color_hex(r["certainty"])
                mit = r.get("mitigation") or ""
                mit_line = f"<br/><font color='#475569' size='8.6'><b>Mitigation:</b> {cls._rl_inline_markdown(mit)}</font>" if mit else ""
                r_desc = str(r["description"] or "").strip()
                if r.get("certainty") == "system_constraint":
                    r_desc = re.sub(r"^\s*system\s+constraint\s*[:\-–]\s*", "", r_desc, flags=re.I)
                rk_flows.append(Paragraph(
                    f"•  <font color='{c_hex}'><b>[{cls._rl_escape(r['certainty_label'])}]</b></font>  {cls._rl_inline_markdown(r_desc)}{mit_line}",
                    st_bullet,
                ))
            hdr_r = "System Constraints, Risks & Under Investigation" if mode_l == "internal_notes" else "Risks & Constraints"
            story.append(KeepTogether(_add_section_header(hdr_r) + rk_flows[:2]))
            story.extend(rk_flows[2:])

        oq_list = det_v["open_questions"][:4] if mode_l == "brief" else det_v["open_questions"]
        if oq_list:
            oq_flows = [Paragraph(f"•  {cls._rl_inline_markdown(q['question'])}", st_bullet) for q in oq_list]
            story.append(KeepTogether(_add_section_header("Open Questions & Pending Confirmations") + oq_flows[:2]))
            story.extend(oq_flows[2:])

        if mode_l in ("detailed", "internal_notes") and det_v["follow_ups"]:
            fu_flows = []
            for fu in det_v["follow_ups"]:
                own_tag = f"  <font color='#475569' size='8.5'>({cls._rl_escape(fu['owner_display'])})</font>" if fu["owner_assigned"] else ""
                fu_flows.append(Paragraph(f"•  {cls._rl_inline_markdown(fu['item'])}{own_tag}", st_bullet))
            story.append(KeepTogether(_add_section_header("Follow-Ups & Future Discussions") + fu_flows[:2]))
            story.extend(fu_flows[2:])

        if include_transcript:
            segments = m.get("segments") or []
            seg_flows: List[Any] = []
            for s in segments:
                txt = str(s.get("text") or "").strip()
                if not txt:
                    continue
                ts = format_seconds_hms(float(s.get("start_time", 0.0)))
                spk = str(s.get("speaker") or "Speaker")
                seg_flows.append(Paragraph(
                    f"<font color='#64748B' size='8.2'>[{cls._rl_escape(ts)}]</font> <b>{cls._rl_escape(spk)}:</b> {cls._rl_escape(txt)}",
                    st_small,
                ))
            if seg_flows:
                story.append(KeepTogether(_add_section_header("Transcript") + seg_flows[:2]))
                story.extend(seg_flows[2:])

        if len(story) <= 4:
            story.append(Paragraph("No meeting summary details recorded.", st_small))

        doc.build(story, canvasmaker=_VoxNumberedCanvas)
        return target_path

    @classmethod
    def to_pdf(
        cls,
        meeting: Dict[str, Any],
        target_path: Optional[Union[Path, str]] = None,
        detail_mode: str = "detailed",
        include_transcript: bool = False,
    ) -> Path:
        """
        Renders a publication-grade executive PDF document using ReportLab Platypus
        (with automatic graceful fallback to PyQt6 QPdfWriter + QTextDocument if ReportLab is absent).
        Supports `brief`, `detailed`, and `internal_notes` modes.
        """
        if target_path is None:
            import tempfile
            tf = tempfile.NamedTemporaryFile(suffix=".pdf", delete=False)
            target_path = Path(tf.name)
            tf.close()
        else:
            target_path = Path(target_path)
            target_path.parent.mkdir(parents=True, exist_ok=True)

        try:
            return cls._render_pdf_reportlab(
                meeting=meeting,
                target_path=target_path,
                detail_mode=detail_mode,
                include_transcript=include_transcript,
            )
        except Exception as rl_exc:
            logger.debug("ReportLab PDF rendering unavailable (%s); falling back to Qt PDF writer.", rl_exc)

        from PyQt6.QtCore import QMarginsF, QSizeF
        from PyQt6.QtGui import QFont, QFontDatabase, QPageLayout, QPageSize, QPdfWriter, QTextDocument
        from PyQt6.QtWidgets import QApplication

        app = QApplication.instance()
        if app is None:
            app = QApplication([])

        families = set(QFontDatabase.families())
        pdf_font_family = "Segoe UI"
        if pdf_font_family not in families:
            try:
                from voxlocal.ui.theme import ensure_google_fonts_loaded
                ensure_google_fonts_loaded()
                families = set(QFontDatabase.families())
            except Exception:
                pass
            if "Google Sans" in families:
                pdf_font_family = "Google Sans"
            elif "Arial" in families:
                pdf_font_family = "Arial"
            elif families:
                pdf_font_family = sorted(families)[0]

        writer = QPdfWriter(str(target_path))
        writer.setResolution(150)
        writer.setPageLayout(
            QPageLayout(
                QPageSize(QPageSize.PageSizeId.A4),
                QPageLayout.Orientation.Portrait,
                QMarginsF(14.0, 14.0, 14.0, 14.0),
                QPageLayout.Unit.Millimeter,
            )
        )

        html_content = cls.to_pdf_html(
            meeting,
            detail_mode=detail_mode,
            include_transcript=include_transcript,
        )
        if pdf_font_family != "Segoe UI":
            html_content = html_content.replace("'Segoe UI',", f"'{pdf_font_family}',")
        doc = QTextDocument()
        doc.setDefaultFont(QFont(pdf_font_family, 10))
        doc.setHtml(html_content)
        doc.setPageSize(QSizeF(writer.width(), writer.height()))
        doc.print(writer)
        return target_path

    @classmethod
    def export_to_file(
        cls,
        meeting: Dict[str, Any],
        target_path: Union[Path, str],
        fmt: str,
        template_name: Optional[str] = None,
        templated_summary: Optional[str] = None,
        detail_mode: str = "detailed",
    ) -> Path:
        fmt_lower = fmt.lower().strip(".")
        target_path = Path(target_path)
        target_path.parent.mkdir(parents=True, exist_ok=True)

        if fmt_lower == "txt":
            content = cls.to_txt(meeting, template_name=template_name, templated_summary=templated_summary, detail_mode=detail_mode)
            target_path.write_text(content, encoding="utf-8")
        elif fmt_lower in ("md", "markdown"):
            content = cls.to_markdown(meeting, template_name=template_name, templated_summary=templated_summary, detail_mode=detail_mode)
            target_path.write_text(content, encoding="utf-8")
        elif fmt_lower == "srt":
            content = cls.to_srt(meeting)
            target_path.write_text(content, encoding="utf-8")
        elif fmt_lower == "vtt":
            content = cls.to_vtt(meeting)
            target_path.write_text(content, encoding="utf-8")
        elif fmt_lower == "json":
            content = cls.to_json(meeting)
            target_path.write_text(content, encoding="utf-8")
        elif fmt_lower == "html":
            content = cls.to_html(meeting, template_name=template_name, templated_summary=templated_summary, detail_mode=detail_mode)
            target_path.write_text(content, encoding="utf-8")
        elif fmt_lower == "pdf":
            cls.to_pdf(meeting, target_path=target_path, detail_mode=detail_mode, include_transcript=False)
        else:
            raise ValueError(f"Unsupported export format: {fmt}")

        return target_path


class LocalMeetingSummarizer:
    """
    100% offline extractive analyzer that generates Summary bullets,
    Key Decisions, Action Items, Chapters/Topics, and Analytics from meeting transcript segments.
    """

    ACTION_PATTERNS = re.compile(
        r"\b(will|need to|needs to|should|must|action item|todo|to-do|follow up|send|schedule|prepare|review|assign|by tomorrow|by friday|by monday|next week|deadline|owner)\b",
        re.IGNORECASE,
    )
    DECISION_PATTERNS = re.compile(
        r"\b(decided|agreed|approved|confirmed|concluded|settled on|going with|resolved|finalized|consensus|plan is to|we will go ahead)\b",
        re.IGNORECASE,
    )
    QUESTION_PATTERNS = re.compile(
        r"\?|^(what|how|why|when|where|who|which|can we|can you|could you|should we|do we|is there|are there)\b",
        re.IGNORECASE,
    )
    DUE_DATE_PATTERNS = re.compile(
        r"\b(by tomorrow|by friday|by monday|by tuesday|by wednesday|by thursday|by end of day|by eod|by next week|next week|by end of week)\b",
        re.IGNORECASE,
    )

    @classmethod
    def analyze_full(
        cls,
        segments: List[Dict[str, Any]],
        full_transcript: str = "",
        duration_sec: float = 0.0,
        title: str = "Meeting Notes",
        platform: str = "Microsoft Teams",
        session_id: str = "",
        llm_engine: Optional[Any] = None,
        meeting_timestamp: Optional[str] = None,
        timezone: Optional[str] = None,
        local_user_name: str = "",
        calendar_attendees: str = "",
        calendar_organizer: str = "",
        recording_coverage: Optional[Dict[str, Any]] = None,
        recording_coverage_note: str = "",
        **kwargs: Any,
    ) -> Dict[str, Any]:
        """
        Comprehensive 7-stage Minutes of Meeting (MoM) intelligence pipeline.
        Generates the 10-section MoM schema grounded by transcript timestamps.
        """
        from voxlocal.engine.meeting_intelligence import MeetingMinutesPipeline

        return MeetingMinutesPipeline.generate_minutes(
            segments=segments,
            full_transcript=full_transcript,
            duration_sec=duration_sec,
            title=title,
            platform=platform,
            session_id=session_id,
            llm_engine=llm_engine,
            meeting_timestamp=meeting_timestamp,
            timezone=timezone,
            local_user_name=local_user_name,
            calendar_attendees=calendar_attendees,
            calendar_organizer=calendar_organizer,
            recording_coverage=recording_coverage,
            recording_coverage_note=recording_coverage_note,
            **kwargs,
        )

        # 1. Speaker word counts & talk times
        speaker_words: Dict[str, int] = {}
        speaker_time: Dict[str, float] = {}
        for item in raw_items:
            spk = item["speaker"]
            words = len(item["text"].split())
            dur = max(1.0, item["end"] - item["start"])
            speaker_words[spk] = speaker_words.get(spk, 0) + words
            speaker_time[spk] = speaker_time.get(spk, 0.0) + dur

        total_words = max(1, sum(speaker_words.values()))
        total_time = max(1.0, sum(speaker_time.values()))
        speaker_metrics: Dict[str, Dict[str, Any]] = {}
        for spk, words in speaker_words.items():
            pct = round((speaker_time[spk] / total_time) * 100.0, 1)
            mins = max(0.1, speaker_time[spk] / 60.0)
            wpm = round(words / mins, 1)
            speaker_metrics[spk] = {
                "words": words,
                "percentage": pct,
                "wpm": wpm,
                "time_sec": round(speaker_time[spk], 1),
            }

        # 2. Extract decisions, action items, questions
        decisions: List[Dict[str, Any]] = []
        action_items: List[Dict[str, Any]] = []
        questions: List[Dict[str, Any]] = []

        for item in raw_items:
            spk = item["speaker"]
            txt = item["text"]
            t = item["start"]

            # Decisions
            if cls.DECISION_PATTERNS.search(txt) and len(txt.split()) >= 4:
                decisions.append({
                    "decision": txt,
                    "rationale": f"Agreed by {spk} at {format_seconds_hms(t)}",
                    "timestamp_sec": t,
                })

            # Action Items
            if cls.ACTION_PATTERNS.search(txt) and len(txt.split()) >= 4:
                # Infer owner
                owner = spk
                m_owner = re.search(r"\b([A-Z][a-z]+)\s+(?:will|to|should|can)\b", txt)
                if m_owner:
                    owner = m_owner.group(1)
                elif " i will " in f" {txt.lower()} " or " i'll " in f" {txt.lower()} ":
                    owner = spk if spk != "Remote Audio" else "Participant"

                # Infer due date
                due_match = cls.DUE_DATE_PATTERNS.search(txt)
                due_date = due_match.group(0).strip() if due_match else ""

                action_items.append({
                    "description": txt,
                    "owner": owner,
                    "due_date": due_date,
                    "status": "pending",
                    "timestamp_sec": t,
                })

            # Questions
            if ("?" in txt or cls.QUESTION_PATTERNS.search(txt)) and len(txt.split()) >= 4:
                questions.append({
                    "speaker": spk,
                    "question": txt,
                    "timestamp_sec": t,
                })

        # 3. Chapters / Topics generation
        chapters: List[Dict[str, Any]] = []
        chunk_size_sec = max(120.0, (raw_items[-1]["end"] - raw_items[0]["start"]) / 4.0)
        curr_chunk: List[Dict[str, Any]] = []
        curr_chunk_start = raw_items[0]["start"]

        for item in raw_items:
            if item["start"] - curr_chunk_start >= chunk_size_sec and curr_chunk:
                # Summarize chunk as chapter
                chap_text = " ".join(c["text"] for c in curr_chunk)
                chap_title = cls._extract_chapter_title(curr_chunk)
                chapters.append({
                    "title": chap_title,
                    "start_time": curr_chunk_start,
                    "duration_sec": round(item["start"] - curr_chunk_start, 1),
                    "summary": chap_text[:160] + "..." if len(chap_text) > 160 else chap_text,
                })
                curr_chunk = [item]
                curr_chunk_start = item["start"]
            else:
                curr_chunk.append(item)

        if curr_chunk:
            chap_title = cls._extract_chapter_title(curr_chunk)
            chap_text = " ".join(c["text"] for c in curr_chunk)
            chapters.append({
                "title": chap_title,
                "start_time": curr_chunk_start,
                "duration_sec": round(raw_items[-1]["end"] - curr_chunk_start, 1),
                "summary": chap_text[:160] + "..." if len(chap_text) > 160 else chap_text,
            })

        # 4. Executive Summary synthesis
        scored_sentences: List[Tuple[float, int, str, str]] = []
        for idx, item in enumerate(raw_items):
            words = item["text"].split()
            if len(words) < 4:
                continue
            score = min(len(words), 25) * 1.0
            if cls.DECISION_PATTERNS.search(item["text"]):
                score += 8.0
            if cls.ACTION_PATTERNS.search(item["text"]):
                score += 6.0
            if idx == 0 or idx == len(raw_items) - 1:
                score += 3.0
            scored_sentences.append((score, idx, item["speaker"], item["text"]))

        scored_sentences.sort(key=lambda x: -x[0])
        top_summary = sorted(scored_sentences[:6], key=lambda x: x[1])

        summary_lines = [
            f"• Overview: Discussion across {len(speaker_words)} participants with {total_words} words recorded."
        ]
        for _, _, spk, txt in top_summary:
            summary_lines.append(f"• [{spk}] {txt}")

        # 5. Suggested prompts for Ask Vox
        suggested_prompts: List[str] = [
            "What were the key decisions made during this meeting?",
            "List all action items and their owners.",
        ]
        if questions:
            q_sample = questions[0]["question"].strip("?")
            suggested_prompts.append(f"How was '{q_sample[:40]}...' addressed?")
        if len(chapters) > 1:
            suggested_prompts.append(f"Summarize the discussion on {chapters[1]['title']}.")

        # 6. Overall Engagement Score calculation (0-100)
        # Based on speaker balance, turn transitions, question rate
        balance = 1.0 - (max(s["percentage"] for s in speaker_metrics.values()) - (100.0 / len(speaker_metrics))) / 100.0 if speaker_metrics else 0.8
        engagement = int(min(98, max(65, 70 + (balance * 20) + (len(questions) * 2))))

        topics = [c["title"] for c in chapters] if chapters else ["General Sync"]

        return {
            "summary": "\n".join(summary_lines),
            "decisions": decisions[:8],
            "action_items": action_items[:12],
            "chapters": chapters,
            "questions": questions[:8],
            "suggested_prompts": suggested_prompts[:4],
            "speaker_metrics": speaker_metrics,
            "engagement_score": engagement,
            "topics": topics,
        }

    @classmethod
    def _extract_chapter_title(cls, chunk: List[Dict[str, Any]]) -> str:
        """Derive an informative chapter title from segment texts."""
        full = " ".join(c["text"] for c in chunk)
        # Check for key terms
        tech_terms = [
            "Introduction", "Planning", "Budget", "Costing", "Vendor Search",
            "Release", "Architecture", "Design", "Deployment", "Review",
            "Security", "Database", "Testing", "Next Steps", "Q&A"
        ]
        for term in tech_terms:
            if re.search(rf"\b{term}\b", full, re.IGNORECASE):
                return f"{term} Discussion"
        # Fallback to first few words of the first sentence
        words = chunk[0]["text"].split()
        if len(words) >= 4:
            clean = " ".join(words[:4]).strip(".,;:?!")
            return f"{clean.capitalize()}..."
        return "Topic Discussion"

    @classmethod
    def analyze(cls, segments: List[Dict[str, Any]], full_transcript: str = "") -> Tuple[str, str, str]:
        """Backward-compatible method returning (summary_str, decisions_str, action_items_str)."""
        res = cls.analyze_full(segments, full_transcript)
        dec_str = "\n".join(f"• [{d['timestamp_sec']}s] {d['decision']}" for d in res["decisions"]) if res["decisions"] else "• No explicit decisions detected."
        act_str = "\n".join(f"- [ ] [{a.get('owner', 'Unassigned')}] {a['description']}" for a in res["action_items"]) if res["action_items"] else "- [ ] No action items detected."
        return res["summary"], dec_str, act_str
