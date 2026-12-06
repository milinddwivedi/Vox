"""
VOX 2026 Meeting Intelligence UI Helpers & Safe Rendering Primitives.

Provides:
- Safe HTML renderer for structured AI & note text (zero raw Markdown leaking)
- Clean plain-text formatter for clipboard copy
- Responsive non-trapping segmented controls, collapsible cards, and inline feedback pills
- Light/Dark theme adaptive styling via voxlocal.ui.theme tokens
"""

from __future__ import annotations

import html
import re
from datetime import datetime
from typing import Callable, Dict, List, Optional, Tuple

from PyQt6.QtCore import QEvent, QObject, QPoint, QRect, QRectF, QSize, Qt, QTimer, pyqtSignal
from PyQt6.QtGui import QColor, QFontMetrics, QPainter, QPen
from PyQt6.QtWidgets import (
    QAbstractScrollArea,
    QApplication,
    QComboBox,
    QFrame,
    QHBoxLayout,
    QLabel,
    QPushButton,
    QSizePolicy,
    QToolTip,
    QVBoxLayout,
    QWidget,
)

from voxlocal.ui.icons import get_icon, get_pixmap
from voxlocal.ui.theme import get_html_font_family, get_theme_tokens, get_ui_font

_TS_TOKEN_RE = re.compile(r"\[(\d{1,2}:\d{2}(?::\d{2})?)\]")
_ASK_THINK_BLOCK_RE = re.compile(r"<think>[\s\S]*?</think>", re.IGNORECASE)
_ASK_TRAILING_SOURCES_RE = re.compile(
    r"(?:\n\s*---+\s*)?\n\s*(?:#{1,4}\s*|\*\*)(?:Verified\s+Source\s+Citations|Direct\s+Source\s+Evidence|Source\s+Excerpts|Grounded\s+Source\s+Excerpts[^\n]*|Sources|References|Citations)\b:?[\s\S]*$",
    re.IGNORECASE,
)
_ASK_INFO_TIP_RE = re.compile(r"\n?>\s*ℹ️\s*\*?Click any citation[^\n]*\*?", re.IGNORECASE)
_ASK_BRACKET_TS_RE = re.compile(r"\(\s*\[\d{1,2}:\d{2}(?::\d{2})?(?:\s*[·|]\s*[^\]]+)?\]\s*\)|\[\d{1,2}:\d{2}(?::\d{2})?(?:\s*[·|]\s*[^\]]+)?\]")
_ASK_BACKTICK_TS_RE = re.compile(r"`\s*\[?\d{1,2}:\d{2}(?::\d{2})?\]?\s*`")
_ASK_REF_TAG_RE = re.compile(r"\[\d{1,2}\](?!\()")
_MEETING_ID_PAIR_RE = re.compile(r"\bMeeting\s*#\s*(\d+)\b", re.IGNORECASE)
_BARE_HASH_ID_RE = re.compile(r"(?<!\w)#(\d{2,6})\b")


def format_short_human_date(raw_date: str, include_year: bool = False) -> str:
    """Format an ISO timestamp/date string like '2026-12-03 18:14:22' into 'Dec 3' or 'Dec 3, 2026'."""
    s = str(raw_date or "").strip()
    if not s:
        return ""
    for fmt in ("%Y-%m-%d %H:%M:%S", "%Y-%m-%dT%H:%M:%S", "%Y-%m-%d"):
        try:
            dt = datetime.strptime(s[: len(fmt.replace("%Y", "2026").replace("%m", "01").replace("%d", "01").replace("%H", "00").replace("%M", "00").replace("%S", "00"))], fmt)
            day = str(dt.day)
            return f"{dt.strftime('%b')} {day}, {dt.year}" if include_year else f"{dt.strftime('%b')} {day}"
        except Exception:
            continue
    return s[:10]


def humanize_meeting_id_references(
    text: str,
    meeting_title_map: Optional[Dict[int, str]] = None,
) -> str:
    """
    Replace leaked internal database IDs (e.g. 'Meeting #300', '#299') with human meeting
    titles when known, or neutral wording so raw SQLite primary keys never reach users.
    """
    raw = str(text or "")
    if not raw or ("#" not in raw):
        return raw
    tmap = meeting_title_map or {}

    def _repl_named(m: re.Match) -> str:
        mid = int(m.group(1))
        label = str(tmap.get(mid) or "").strip()
        return label if label else "the meeting"

    out = _MEETING_ID_PAIR_RE.sub(_repl_named, raw)

    if tmap:
        def _repl_bare(m: re.Match) -> str:
            mid = int(m.group(1))
            label = str(tmap.get(mid) or "").strip()
            return label if label else m.group(0)

        out = _BARE_HASH_ID_RE.sub(_repl_bare, out)

    return out


def humanize_processing_stage_message(raw_msg: str, stage_num: int = 0, stage_total: int = 5) -> str:
    """Convert raw backend pipeline messages into calm, jargon-free human stage text."""
    msg = str(raw_msg or "").strip()
    low = msg.lower()
    if not msg:
        return "Processing meeting..."
    # Check specific late-stage signals first (Stage 4 mentions 'verifying evidence', Stage 5 mentions 'knowledge/RAG')
    if "stage 5/5" in low or stage_num == 5 or "knowledge" in low or "rag" in low or "index" in low:
        return "Updating meeting memory..."
    if (
        "stage 4/5" in low
        or stage_num == 4
        or "qwen" in low
        or "insight" in low
        or "action item" in low
        or "intelligence" in low
    ):
        return "Writing summary & action items..."
    if "stage 1/5" in low or stage_num == 1 or "packaging" in low or "preparing audio" in low or "mux" in low:
        return "Preparing audio & video..."
    if "stage 3/5" in low or stage_num == 3 or "completeness" in low or ("verif" in low and "diariz" in low):
        return "Refining transcript..."
    if "diariz" in low or "pyannote" in low or "wespeaker" in low:
        return "Identifying speakers..."
    if "cohere" in low or "whisper" in low or "transcrib" in low or "stage 2/5" in low or stage_num == 2:
        return "Transcribing speech..."
    if "verif" in low:
        return "Refining transcript..."
    # Strip any trailing parenthetical engine tags like "(PyAnnote + WeSpeaker)"
    cleaned = re.sub(r"^Stage\s+\d+/\d+:\s*", "", msg, flags=re.IGNORECASE).strip()
    cleaned = re.sub(r"\s*\([^)]*(?:PyAnnote|WeSpeaker|Cohere|Qwen|INT8|GGUF|ONNX|BGE)[^)]*\)", "", cleaned, flags=re.IGNORECASE).strip()
    return cleaned or "Processing meeting..."


def sanitize_ask_vox_display_markdown(text: str) -> str:
    """
    Strip technical source blocks, citation footers, bracketed [MM:SS]/[1] tags,
    and <think> reasoning fragments from Ask VOX responses while preserving clean
    conversational Markdown structure (headings, lists, tables, code, bold emphasis).
    """
    raw = str(text or "")
    if not raw.strip():
        return ""
    s = _ASK_THINK_BLOCK_RE.sub("", raw)
    if "<think>" in s.lower():
        idx = s.lower().find("<think>")
        s = s[:idx]
    s = _ASK_TRAILING_SOURCES_RE.sub("", s)
    s = _ASK_INFO_TIP_RE.sub("", s)

    cleaned_lines: List[str] = []
    in_code_fence = False
    for line in s.splitlines():
        stripped = line.strip()
        if stripped.startswith("```"):
            in_code_fence = not in_code_fence
            cleaned_lines.append(line)
            continue
        if not in_code_fence:
            line = _ASK_BRACKET_TS_RE.sub("", line)
            line = _ASK_BACKTICK_TS_RE.sub("", line)
            line = _ASK_REF_TAG_RE.sub("", line)
            line = re.sub(r"[ \t]{2,}", " ", line)
            line = re.sub(r"\s+([.,;:?!])", r"\1", line)
            line = re.sub(r"\(\s*\)", "", line)
            line = line.rstrip()
        cleaned_lines.append(line)

    out = "\n".join(cleaned_lines).strip()
    out = re.sub(r"\n{3,}", "\n\n", out)
    return out


def parse_timestamp_seconds(ts_str: str) -> float:
    parts = [p for p in str(ts_str or "").strip().split(":") if p]
    try:
        if len(parts) == 2:
            return float(int(parts[0]) * 60 + int(parts[1]))
        if len(parts) == 3:
            return float(int(parts[0]) * 3600 + int(parts[1]) * 60 + int(parts[2]))
    except Exception:
        pass
    return 0.0


def _apply_inline_markdown_html(escaped_line: str, t: dict, include_timestamp_chips: bool = True) -> str:
    """Apply safe inline Markdown formatting to an already HTML-escaped line."""
    accent = t.get("accent_fathom", "#4F46E5")
    chip_bg = t.get("chip_bg", "#F1F5F9")
    chip_bdr = t.get("chip_border", "#CBD5E1")
    code_bg = t.get("surface_well", "#E2E8F0")

    protected: List[str] = []

    def _stash(html_fragment: str) -> str:
        tok = f"\x00VOXTOK{len(protected)}\x00"
        protected.append(html_fragment)
        return tok

    # 1. Protect inline code `...` first so bold/italic/timestamp regexes never mangle code
    s = re.sub(
        r"`([^`]+)`",
        lambda m: _stash(
            f'<code style="background:{code_bg};padding:1px 5px;border-radius:4px;font-family:Consolas,monospace;font-size:90%;">{m.group(1)}</code>'
        ),
        escaped_line,
    )
    # Strip stray unclosed backticks outside protected spans
    s = s.replace("`", "")

    # 2. Protect Markdown links [label](https?://...) so underscores/asterisks inside URLs aren't italicized/bolded
    s = re.sub(
        r"\[([^\]]+)\]\((https?://[^)\s]+)\)",
        lambda m: _stash(
            f'<a href="{m.group(2)}" style="color:{accent};text-decoration:underline;">{m.group(1)}</a>'
        ),
        s,
    )

    # 3. Bold **...** and __...__
    s = re.sub(r"\*\*([^\*]+)\*\*", r"<strong>\1</strong>", s)
    s = re.sub(r"__([^_]+)__", r"<strong>\1</strong>", s)
    # 4. Italics *...*
    s = re.sub(r"(?<!\*)\*([^\*]+)\*(?!\*)", r"<em>\1</em>", s)

    if include_timestamp_chips:
        # 5. Clickable [MM:SS] timestamps (Summary / Overview workspace)
        def _ts_badge(m: re.Match) -> str:
            lbl = m.group(1)
            sec = parse_timestamp_seconds(lbl)
            return _stash(
                f'<a href="seek:{sec:.1f}" '
                f'style="background:{chip_bg};color:{accent};border:1px solid {chip_bdr};'
                f'border-radius:4px;padding:0px 5px;font-weight:700;text-decoration:none;font-size:11px;">'
                f"{lbl}</a>"
            )

        s = _TS_TOKEN_RE.sub(_ts_badge, s)

    for idx, frag in enumerate(protected):
        s = s.replace(f"\x00VOXTOK{idx}\x00", frag)
    return s


def render_safe_markdown_html(text: str, theme: str = "light", include_timestamp_chips: bool = True) -> str:
    """
    Convert structured or AI-generated Markdown/plain text into clean, safe HTML
    without exposing raw '#', '**', or '- [ ]' syntax in the Qt UI.
    """
    t = get_theme_tokens(theme)
    txt = str(text or "").strip()
    if not txt:
        return ""

    fg = t.get("text_primary", "#0F172A")
    muted = t.get("text_secondary", "#475569")
    border = t.get("border", "#CBD5E1")
    tbl_hdr_bg = t.get("table_header_bg", "#F8FAFC")
    code_bg = t.get("surface_container", "#F1F5F9")

    lines = txt.splitlines()
    font_css = get_html_font_family()
    out: List[str] = [
        f'<div style="font-family:{font_css};font-size:13.5px;line-height:148%;color:{fg};overflow-wrap:anywhere;">'
    ]
    in_ul = False
    in_ol = False
    in_table = False
    table_header_done = False
    in_code_block = False
    code_lines: List[str] = []

    def _close_lists() -> None:
        nonlocal in_ul, in_ol
        if in_ul:
            out.append("</ul>")
            in_ul = False
        if in_ol:
            out.append("</ol>")
            in_ol = False

    def _close_table() -> None:
        nonlocal in_table, table_header_done
        if in_table:
            out.append("</tbody></table>")
            in_table = False
            table_header_done = False

    def _flush_code_block() -> None:
        nonlocal in_code_block, code_lines
        if in_code_block:
            joined = html.escape("\n".join(code_lines))
            out.append(
                f'<pre style="background:{code_bg};border:1px solid {border};border-radius:8px;'
                f'padding:8px 10px;margin:6px 0;font-family:Consolas,monospace;font-size:12px;'
                f'white-space:pre-wrap;"><code>{joined}</code></pre>'
            )
            code_lines = []
            in_code_block = False

    for raw_ln in lines:
        s = raw_ln.strip()
        if s.startswith("```"):
            _close_lists()
            _close_table()
            if in_code_block:
                _flush_code_block()
            else:
                in_code_block = True
                code_lines = []
            continue

        if in_code_block:
            code_lines.append(raw_ln.rstrip("\n"))
            continue

        if not s:
            _close_lists()
            _close_table()
            out.append('<div style="height:6px;"></div>')
            continue

        # Horizontal rules / ASCII divider lines
        if re.fullmatch(r"[-=_]{3,}", s):
            _close_lists()
            _close_table()
            out.append(f'<hr style="border:none;border-top:1px solid {border};margin:8px 0;">')
            continue

        # Pipe tables
        if s.startswith("|") and s.endswith("|"):
            _close_lists()
            cells = [c.strip() for c in s.strip("|").split("|")]
            if all(re.fullmatch(r":?-{2,}:?", c or "---") for c in cells):
                continue
            if not in_table:
                in_table = True
                table_header_done = False
                out.append(
                    f'<table style="width:100%;border-collapse:collapse;margin:8px 0;font-size:12px;">'
                )
            if not table_header_done:
                out.append("<thead><tr>")
                for c in cells:
                    out.append(
                        f'<th style="text-align:left;padding:6px 8px;background:{tbl_hdr_bg};'
                        f'border-bottom:1px solid {border};color:{muted};font-weight:700;">'
                        f"{_apply_inline_markdown_html(html.escape(c), t, include_timestamp_chips=include_timestamp_chips)}</th>"
                    )
                out.append("</tr></thead><tbody>")
                table_header_done = True
            else:
                out.append("<tr>")
                for c in cells:
                    out.append(
                        f'<td style="padding:6px 8px;border-bottom:1px solid {border};vertical-align:top;">'
                        f"{_apply_inline_markdown_html(html.escape(c), t, include_timestamp_chips=include_timestamp_chips)}</td>"
                    )
                out.append("</tr>")
            continue

        _close_table()

        # Headings (# .. ####)
        m_h = re.match(r"^(#{1,4})\s+(.+)$", s)
        if m_h:
            _close_lists()
            lvl = len(m_h.group(1))
            fsize = {1: "16.5px", 2: "15px", 3: "14px", 4: "13.5px"}.get(lvl, "13.5px")
            top_m = "10px" if lvl <= 2 else "7px"
            out.append(
                f'<div style="font-size:{fsize};font-weight:600;color:{fg};margin:{top_m} 0 4px 0;">'
                f"{_apply_inline_markdown_html(html.escape(m_h.group(2)), t, include_timestamp_chips=include_timestamp_chips)}</div>"
            )
            continue

        # Checklists (- [ ] / - [x])
        m_chk = re.match(r"^[-*•]\s+\[([ xX])\]\s+(.+)$", s)
        if m_chk:
            _close_lists()
            checked = m_chk.group(1).lower() == "x"
            mark = f'<span style="color:{t.get("status_success", "#10B981")};font-weight:700;">☑</span>' if checked else f'<span style="color:{muted};">☐</span>'
            txt_style = f"color:{muted};text-decoration:line-through;" if checked else f"color:{fg};"
            out.append(
                f'<div style="margin:3px 0 3px 4px;{txt_style}">{mark} '
                f"{_apply_inline_markdown_html(html.escape(m_chk.group(2)), t, include_timestamp_chips=include_timestamp_chips)}</div>"
            )
            continue

        # Bullet lists
        m_ul = re.match(r"^(?:[-*•])\s+(.+)$", s)
        if m_ul:
            if in_ol:
                out.append("</ol>")
                in_ol = False
            if not in_ul:
                out.append('<ul style="margin:4px 0 4px 18px;padding-left:0;">')
                in_ul = True
            out.append(
                f'<li style="margin-bottom:4px;">{_apply_inline_markdown_html(html.escape(m_ul.group(1)), t, include_timestamp_chips=include_timestamp_chips)}</li>'
            )
            continue

        # Numbered lists
        m_ol = re.match(r"^(\d+)[.)]\s+(.+)$", s)
        if m_ol:
            if in_ul:
                out.append("</ul>")
                in_ul = False
            if not in_ol:
                out.append('<ol style="margin:4px 0 4px 18px;padding-left:0;">')
                in_ol = True
            out.append(
                f'<li style="margin-bottom:4px;">{_apply_inline_markdown_html(html.escape(m_ol.group(2)), t, include_timestamp_chips=include_timestamp_chips)}</li>'
            )
            continue

        # Plain paragraph
        _close_lists()
        out.append(
            f'<p style="margin:0 0 6px 0;">{_apply_inline_markdown_html(html.escape(s), t, include_timestamp_chips=include_timestamp_chips)}</p>'
        )

    _flush_code_block()
    _close_lists()
    _close_table()
    out.append("</div>")
    return "".join(out)


def strip_markdown_for_plain_copy(text: str) -> str:
    """Convert Markdown text cleanly to readable plain text with zero raw artifacts."""
    out_lines: List[str] = []
    for raw_ln in str(text or "").splitlines():
        s = raw_ln.rstrip()
        if re.fullmatch(r"\s*[-=_]{3,}\s*", s):
            continue
        s = re.sub(r"^\s*#{1,6}\s+", "", s)
        s = re.sub(r"^\s*[-*]\s+\[[xX]\]\s+", "☑ ", s)
        s = re.sub(r"^\s*[-*]\s+\[\s\]\s+", "☐ ", s)
        s = re.sub(r"^\s*[-*]\s+", "• ", s)
        s = re.sub(r"\*\*([^\*]+)\*\*", r"\1", s)
        s = re.sub(r"__([^_]+)__", r"\1", s)
        s = re.sub(r"(?<!\*)\*([^\*]+)\*(?!\*)", r"\1", s)
        s = re.sub(r"`([^`]+)`", r"\1", s)
        s = re.sub(r"\[([^\]]+)\]\((https?://[^)\s]+)\)", r"\1 (\2)", s)
        out_lines.append(s)
    return "\n".join(out_lines).strip()


def split_markdown_sections(markdown_text: str) -> List[Tuple[str, str]]:
    """Split markdown into (section_title, section_markdown) pairs on ##/###/#### headings."""
    lines = str(markdown_text or "").splitlines()
    sections: List[Tuple[str, List[str]]] = []
    cur_title = "Full Response"
    cur_lines: List[str] = []
    for ln in lines:
        m = re.match(r"^\s*#{2,4}\s+(.+?)\s*$", ln)
        if m:
            if cur_lines and any(x.strip() for x in cur_lines):
                sections.append((cur_title, cur_lines))
            cur_title = re.sub(r"[*_`]+", "", m.group(1)).strip()
            cur_lines = [ln]
        else:
            cur_lines.append(ln)
    if cur_lines and any(x.strip() for x in cur_lines):
        sections.append((cur_title, cur_lines))
    return [(title, "\n".join(body).strip()) for title, body in sections if any(x.strip() for x in body)]


class WheelForwardingFilter(QObject):
    """Forward wheel events from nested display widgets to parent scroll area so scrolling never traps."""

    def __init__(self, parent: Optional[QObject] = None) -> None:
        super().__init__(parent)
        self._forwarding: bool = False

    def eventFilter(self, obj: QObject, event: QEvent) -> bool:
        if event.type() == QEvent.Type.Wheel and not self._forwarding:
            w = obj if isinstance(obj, QWidget) else None
            if w is not None:
                p = w.parentWidget()
                while p is not None:
                    if isinstance(p, QAbstractScrollArea):
                        vsb = p.verticalScrollBar()
                        hsb = p.horizontalScrollBar()
                        can_scroll = (
                            (vsb is not None and vsb.maximum() > vsb.minimum())
                            or (hsb is not None and hsb.maximum() > hsb.minimum())
                        )
                        if can_scroll and p.viewport() is not None and p.viewport() is not w:
                            self._forwarding = True
                            try:
                                QApplication.sendEvent(p.viewport(), event)
                            finally:
                                self._forwarding = False
                            event.accept()
                            return True
                    p = p.parentWidget()
                event.ignore()
                return False
        return super().eventFilter(obj, event)


class VoxSegmentedControl(QFrame):
    """Compact 2026 segmented pill selector (e.g., Brief | Detailed)."""

    selection_changed = pyqtSignal(str)

    def __init__(
        self,
        options: List[Tuple[str, str]],
        parent: Optional[QWidget] = None,
        theme: str = "light",
        compact: bool = False,
    ) -> None:
        super().__init__(parent)
        self.theme = theme
        self._compact = bool(compact)
        self.setObjectName("voxSegmentedControl")
        self.setSizePolicy(QSizePolicy.Policy.Fixed, QSizePolicy.Policy.Fixed)
        self._options = list(options)
        self._buttons: dict[str, QPushButton] = {}
        self._current_key = options[0][0] if options else ""

        lay = QHBoxLayout(self)
        lay.setContentsMargins(2 if self._compact else 3, 2 if self._compact else 3, 2 if self._compact else 3, 2 if self._compact else 3)
        lay.setSpacing(2)

        for key, label in self._options:
            btn = QPushButton(label)
            btn.setCheckable(True)
            btn.setSizePolicy(QSizePolicy.Policy.Minimum, QSizePolicy.Policy.Fixed)
            btn.setCursor(Qt.CursorShape.PointingHandCursor)
            btn.clicked.connect(lambda _=False, k=key: self.set_current(k, emit=True))
            lay.addWidget(btn)
            self._buttons[key] = btn

        self.set_current(self._current_key, emit=False)
        self.set_theme(self.theme)

    def current_key(self) -> str:
        return self._current_key

    def set_current(self, key: str, emit: bool = False) -> None:
        if key not in self._buttons:
            return
        changed = (self._current_key != key)
        self._current_key = key
        for k, btn in self._buttons.items():
            btn.setChecked(k == key)
        self.set_theme(self.theme)
        if emit and changed:
            self.selection_changed.emit(key)

    def set_theme(self, theme_name: str) -> None:
        self.theme = (theme_name or "light").lower()
        t = get_theme_tokens(self.theme)
        self.setStyleSheet(
            f"QFrame#voxSegmentedControl {{ background-color: {t['surface_well']}; "
            f"border: 1px solid {t['border']}; border-radius: 9px; }}"
        )
        pad = "3px 9px" if getattr(self, "_compact", False) else "4px 12px"
        fsz = "11.5px" if getattr(self, "_compact", False) else "12.5px"
        for k, btn in self._buttons.items():
            active = (k == self._current_key)
            if active:
                btn.setStyleSheet(
                    f"QPushButton {{ background-color: {t['surface']}; color: {t['accent_dawn_text']}; "
                    f"border: 1px solid {t['outline_variant']}; border-radius: 7px; padding: {pad}; "
                    f"font-size: {fsz}; font-weight: 600; }}"
                )
            else:
                btn.setStyleSheet(
                    f"QPushButton {{ background-color: transparent; color: {t['text_secondary']}; "
                    f"border: 1px solid transparent; border-radius: 7px; padding: {pad}; "
                    f"font-size: {fsz}; font-weight: 500; }} "
                    f"QPushButton:hover {{ color: {t['text_primary']}; }}"
                )


class VoxCollapsibleSectionCard(QFrame):
    """Editorial section block supporting standalone card or flat embedded section inside a unified document card."""

    copy_requested = pyqtSignal()

    def __init__(
        self,
        title: str,
        *,
        section_id: str = "",
        show_copy: bool = True,
        copy_label: str = "Copy",
        collapsed: bool = False,
        flat_embedded: bool = False,
        parent: Optional[QWidget] = None,
        theme: str = "light",
    ) -> None:
        super().__init__(parent)
        self.theme = theme
        self.section_id = section_id
        self._collapsed = bool(collapsed)
        self._flat_embedded = bool(flat_embedded)
        self._copy_feedback_state = "idle"
        self.setObjectName("voxFlatSection" if self._flat_embedded else "voxSectionCard")
        self.setMinimumWidth(0)

        root = QVBoxLayout(self)
        root.setContentsMargins(0, 12, 0, 16) if self._flat_embedded else root.setContentsMargins(16, 12, 16, 14)
        root.setSpacing(8 if self._flat_embedded else 10)

        hdr = QHBoxLayout()
        hdr.setSpacing(6 if self._flat_embedded else 8)

        self.btn_toggle = QPushButton("")
        self.btn_toggle.setFixedSize(24, 24) if self._flat_embedded else self.btn_toggle.setFixedSize(26, 26)
        self.btn_toggle.setIconSize(QSize(13, 13) if self._flat_embedded else QSize(14, 14))
        self.btn_toggle.setCursor(Qt.CursorShape.PointingHandCursor)
        self.btn_toggle.setToolTip("Expand or collapse section")
        self.btn_toggle.setAccessibleName(f"Toggle {title} section")
        self.btn_toggle.clicked.connect(self.toggle_collapsed)
        hdr.addWidget(self.btn_toggle)

        self.lbl_title = QLabel(title)
        self.lbl_title.setMinimumWidth(0)
        self.lbl_title.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Preferred)
        hdr.addWidget(self.lbl_title, 1)

        self.lbl_badge = QLabel("")
        self.lbl_badge.setVisible(False)
        hdr.addWidget(self.lbl_badge)

        self._header_extra_layout = QHBoxLayout()
        self._header_extra_layout.setSpacing(6)
        hdr.addLayout(self._header_extra_layout)

        self.btn_copy: Optional[QPushButton] = None
        self._copy_reset_timer = QTimer(self)
        self._copy_reset_timer.setSingleShot(True)
        self._copy_reset_timer.setInterval(1600)
        self._copy_reset_timer.timeout.connect(self._reset_copy_icon)
        if show_copy:
            self.btn_copy = QPushButton("")
            self.btn_copy.setFixedSize(26, 26)
            self.btn_copy.setIconSize(QSize(13, 13))
            self.btn_copy.setCursor(Qt.CursorShape.PointingHandCursor)
            self.btn_copy.setToolTip(copy_label or f"Copy {title}")
            self.btn_copy.setAccessibleName(copy_label or f"Copy {title}")
            self.btn_copy.clicked.connect(self.copy_requested.emit)
            hdr.addWidget(self.btn_copy)

        root.addLayout(hdr)

        self.body_widget = QWidget()
        self.body_widget.setMinimumWidth(0)
        self.body_layout = QVBoxLayout(self.body_widget)
        self.body_layout.setContentsMargins(0, 0, 0, 0)
        self.body_layout.setSpacing(6 if self._flat_embedded else 8)
        self.body_widget.setVisible(not self._collapsed)
        root.addWidget(self.body_widget)

        self.set_theme(self.theme)

    def show_copied_feedback(self) -> None:
        self._copy_feedback_state = "copied"
        if self.btn_copy is not None:
            t = get_theme_tokens(self.theme)
            self.btn_copy.setIcon(get_icon("check", t.get("status_success_text", "#059669"), 13))
            self._copy_reset_timer.start()

    def _reset_copy_icon(self) -> None:
        self._copy_feedback_state = "idle"
        if self.btn_copy is not None:
            t = get_theme_tokens(self.theme)
            self.btn_copy.setIcon(get_icon("copy", t.get("text_secondary", "#475569"), 13 if self._flat_embedded else 14))

    def add_header_widget(self, widget: QWidget) -> None:
        self._header_extra_layout.addWidget(widget)

    def set_count_badge(self, text: str) -> None:
        clean = str(text or "").strip()
        self.lbl_badge.setText(clean)
        self.lbl_badge.setVisible(bool(clean))

    def set_collapsed(self, collapsed: bool) -> None:
        self._collapsed = bool(collapsed)
        self.body_widget.setVisible(not self._collapsed)
        t = get_theme_tokens(self.theme)
        self.btn_toggle.setIcon(
            get_icon("chevron_right" if self._collapsed else "chevron_down", t.get("text_secondary", "#475569"), 14)
        )

    def is_collapsed(self) -> bool:
        return self._collapsed

    def toggle_collapsed(self) -> None:
        self.set_collapsed(not self._collapsed)

    def set_theme(self, theme_name: str) -> None:
        self.theme = (theme_name or "light").lower()
        t = get_theme_tokens(self.theme)
        if self._flat_embedded:
            self.setStyleSheet(
                f"QFrame#voxFlatSection {{ background: transparent; border: none; border-bottom: 1px solid {t['outline_variant']}; }}"
            )
            self.lbl_title.setStyleSheet(
                f"font-size: 15px; font-weight: 600; letter-spacing: -0.01em; color: {t['text_primary']}; border: none; background: transparent;"
            )
        else:
            self.setStyleSheet(
                f"QFrame#voxSectionCard {{ background-color: {t['surface']}; "
                f"border: 1px solid {t['outline_variant']}; border-radius: 12px; }}"
            )
            self.lbl_title.setStyleSheet(
                f"font-size: 15px; font-weight: 600; color: {t['text_primary']}; border: none; background: transparent;"
            )
        self.lbl_badge.setStyleSheet(
            f"background: {t['surface_container']}; color: {t['text_secondary']}; border: none; "
            f"border-radius: 10px; padding: 2px 8px; font-size: 11px; font-weight: 600;"
        )
        self.btn_toggle.setIcon(
            get_icon("chevron_right" if self._collapsed else "chevron_down", t.get("text_secondary", "#475569"), 14)
        )
        self.btn_toggle.setStyleSheet(
            f"QPushButton {{ background: transparent; border: none; border-radius: 6px; padding: 0px; }} "
            f"QPushButton:hover {{ background: {t['surface_hover']}; }}"
        )
        if self.btn_copy is not None:
            icon_name = "check" if self._copy_feedback_state == "copied" else "copy"
            icon_col = (
                t.get("status_success_text", "#059669")
                if self._copy_feedback_state == "copied"
                else t.get("text_secondary", "#475569")
            )
            self.btn_copy.setIcon(get_icon(icon_name, icon_col, 13 if self._flat_embedded else 14))
            self.btn_copy.setStyleSheet(
                f"QPushButton {{ background: transparent; border: 1px solid transparent; border-radius: 7px; padding: 0px; }} "
                f"QPushButton:hover {{ background: {t['surface_hover']}; border-color: {t['outline_variant']}; }}"
            )


class VoxInlineFeedbackPill(QLabel):
    """Non-intrusive temporary status pill confirming Copy / Export / Save feedback."""

    def __init__(self, parent: Optional[QWidget] = None, theme: str = "light") -> None:
        super().__init__("", parent)
        self.theme = theme
        self.setVisible(False)
        self._timer = QTimer(self)
        self._timer.setSingleShot(True)
        self._timer.timeout.connect(lambda: self.setVisible(False))

    def show_message(self, text: str, kind: str = "success", duration_ms: int = 3200) -> None:
        t = get_theme_tokens(self.theme)
        if kind == "error":
            bg, fg, bdr = t["status_danger_bg"], t["status_danger_text"], t["status_danger"]
        elif kind == "warning":
            bg, fg, bdr = t["status_warning_bg"], t["status_warning_text"], t["status_warning"]
        else:
            bg, fg, bdr = t["status_success_bg"], t["status_success_text"], t["status_success"]
        self.setStyleSheet(
            f"background: {bg}; color: {fg}; border: 1px solid {bdr}; "
            f"border-radius: 8px; padding: 3px 10px; font-size: 11.5px; font-weight: 600;"
        )
        self.setText(text)
        self.setVisible(True)
        self._timer.start(max(1000, int(duration_ms)))


class VoxInfoTooltipButton(QPushButton):
    """
    Minimal 20x20 Material 3 circular 'i' info badge for progressive disclosure.
    Shows rich explanatory text strictly on hover or click, eliminating permanent subtitle clutter.
    """

    def __init__(
        self,
        info_text: str,
        *,
        theme: str = "light",
        accessible_name: str = "More information",
        size: int = 20,
        parent: Optional[QWidget] = None,
    ) -> None:
        super().__init__("", parent)
        self._theme = (theme or "light").lower()
        self._info_text = str(info_text or "").strip()
        self._icon_px = max(12, size - 6)
        self.setObjectName("voxInfoBadgeBtn")
        self.setFixedSize(size, size)
        self.setIconSize(QSize(self._icon_px, self._icon_px))
        self.setCursor(Qt.CursorShape.PointingHandCursor)
        self.setFocusPolicy(Qt.FocusPolicy.NoFocus)
        self.setAccessibleName(accessible_name)
        self.set_info_text(self._info_text)
        self.clicked.connect(self._show_popover)
        self.set_theme(self._theme)

    def set_info_text(self, text: str) -> None:
        self._info_text = str(text or "").strip()
        self.setToolTip(self._info_text)
        self.setAccessibleDescription(self._info_text)

    def _show_popover(self) -> None:
        if self._info_text:
            pos = self.mapToGlobal(QPoint(self.width() // 2, self.height() + 4))
            QToolTip.showText(pos, self._info_text, self)

    def set_theme(self, theme_name: str) -> None:
        self._theme = (theme_name or "light").lower()
        t = get_theme_tokens(self._theme)
        muted = t.get("text_muted", "#64748B")
        hover_bg = t.get("surface_hover", "#F1F5F9")
        r = self.width() // 2
        self.setIcon(get_icon("info", muted, self._icon_px))
        self.setStyleSheet(
            f"QPushButton#voxInfoBadgeBtn {{ background: transparent; border: none; border-radius: {r}px; padding: 0px; }} "
            f"QPushButton#voxInfoBadgeBtn:hover {{ background-color: {hover_bg}; }}"
        )


class VoxFlatComboBox(QComboBox):
    """Minimal Google Material 3 flat dropdown button with vector chevron (zero Windows 95 bevel)."""

    def __init__(
        self,
        parent: Optional[QWidget] = None,
        *,
        leading_icon_name: str = "",
        theme: str = "light",
        height: int = 32,
        radius: float = 8.0,
        min_width: int = 0,
    ) -> None:
        super().__init__(parent)
        self._leading_icon_name = str(leading_icon_name or "")
        self._theme = (theme or "light").lower()
        self._radius = float(radius)
        self._hovered = False
        self.setFixedHeight(int(height))
        if min_width > 0:
            self.setMinimumWidth(int(min_width))
        self.setCursor(Qt.CursorShape.PointingHandCursor)
        self.set_theme(self._theme)

    def sizeHint(self) -> QSize:
        sh = super().sizeHint()
        extra = 34 + (20 if self._leading_icon_name else 0)
        fm = QFontMetrics(get_ui_font(12, 550))
        cur_w = fm.horizontalAdvance(self.currentText() or "") + extra
        w = max(sh.width(), cur_w, self.minimumWidth(), 86)
        return QSize(min(w, 420), self.height())

    def add_section_header(self, title: str) -> None:
        """Insert a non-selectable Material 3 category header row inside the dropdown popup."""
        from PyQt6.QtGui import QStandardItem

        model = self.model()
        if hasattr(model, "appendRow"):
            item = QStandardItem(str(title or "").strip().upper())
            item.setFlags(Qt.ItemFlag.NoItemFlags)
            item.setData("__section_header__", Qt.ItemDataRole.UserRole)
            item.setFont(get_ui_font(9, 700))
            model.appendRow(item)
        else:
            self.addItem(str(title or "").strip().upper(), "__section_header__")

    def showPopup(self) -> None:
        # Ensure dropdown popup expands to fit the widest item label cleanly (zero '...& Design' elision!)
        view = self.view()
        if view is not None:
            fm = QFontMetrics(get_ui_font(12, 500))
            max_w = 0
            for idx in range(self.count()):
                txt = self.itemText(idx) or ""
                max_w = max(max_w, fm.horizontalAdvance(txt))
            target_w = min(440, max(self.width(), max_w + 48))
            view.setMinimumWidth(target_w)
            view.setTextElideMode(Qt.TextElideMode.ElideRight)
        super().showPopup()

    def set_theme(self, theme: str) -> None:
        self._theme = (theme or "light").lower()
        t = get_theme_tokens(self._theme)
        self.setStyleSheet(
            f"QComboBox QAbstractItemView {{ background-color: {t['surface']}; color: {t['text_primary']}; "
            f"border: 1px solid {t['border']}; border-radius: 10px; padding: 4px; outline: none; "
            f"selection-background-color: {t['accent_dawn']}; selection-color: {t['accent_dawn_text']}; }} "
            f"QComboBox QAbstractItemView::item {{ min-height: 28px; padding: 4px 10px; border-radius: 6px; }} "
            f"QComboBox QAbstractItemView::item:disabled {{ min-height: 22px; padding: 7px 10px 2px 10px; "
            f"color: {t['text_muted']}; background: transparent; font-size: 10px; font-weight: 700; }}"
        )
        self.update()

    def enterEvent(self, event) -> None:
        self._hovered = True
        self.update()
        super().enterEvent(event)

    def leaveEvent(self, event) -> None:
        self._hovered = False
        self.update()
        super().leaveEvent(event)

    def paintEvent(self, _event) -> None:
        p = QPainter(self)
        p.setRenderHint(QPainter.RenderHint.Antialiasing, True)
        p.setRenderHint(QPainter.RenderHint.SmoothPixmapTransform, True)

        t = get_theme_tokens(self._theme)
        rect = QRectF(self.rect()).adjusted(0.75, 0.75, -0.75, -0.75)
        popup_vis = bool(self.view() and self.view().isVisible())
        focused = self.hasFocus() or popup_vis

        if focused:
            bg = QColor(t.get("surface", "#FFFFFF"))
            bdr = QColor(t.get("input_focus_border", t.get("accent", "#1967D2")))
            pen_w = 1.4
        elif self._hovered:
            bg = QColor(t.get("surface_hover", "#F1F5F9"))
            bdr = QColor(t.get("border", "#CBD5E1"))
            pen_w = 1.0
        else:
            bg = QColor(t.get("surface_container", "#F8FAFC"))
            bdr = QColor(t.get("outline_variant", "#E2E8F0"))
            pen_w = 1.0

        p.setBrush(bg)
        p.setPen(QPen(bdr, pen_w))
        p.drawRoundedRect(rect, self._radius, self._radius)

        fg = t.get("text_primary", "#0F172A")
        sec = t.get("text_secondary", "#475569")

        left_x = 10
        if self._leading_icon_name:
            pm = get_pixmap(self._leading_icon_name, sec, 13)
            iy = int((self.height() - 13) // 2)
            p.drawPixmap(left_x, iy, pm)
            left_x += 19

        chev_sz = 12
        chev_x = self.width() - chev_sz - 9
        chev_y = int((self.height() - chev_sz) // 2)
        chev_pm = get_pixmap("chevron_down", sec, chev_sz)
        p.drawPixmap(chev_x, chev_y, chev_pm)

        text_w = max(24, chev_x - left_x - 6)
        font = get_ui_font(12, 550)
        p.setFont(font)
        p.setPen(QColor(fg))
        elided = QFontMetrics(font).elidedText(self.currentText(), Qt.TextElideMode.ElideRight, text_w)
        p.drawText(
            QRect(left_x, 0, text_w, self.height()),
            Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignVCenter,
            elided,
        )
        p.end()

