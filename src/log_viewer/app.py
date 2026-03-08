"""log-viewer: TUI multi-log viewer using Textual.

Usage:
    uv run --project ~/work/log-viewer python -m log_viewer.app [--timestamp-re PATTERN] label=path [label2=path2 ...]

Options:
    --timestamp-re PATTERN  Regex with one capture group for the timestamp (used for merge sort).
                            Default: r"^\\[(\\d{2}:\\d{2}:\\d{2})\\] ?"  (matches [HH:MM:SS] + optional space)
                            Pass empty string to disable timestamp parsing.

Keys:
    m           - Toggle mode (Split ↔ Merge)
    t           - Toggle timestamp display
    w           - Toggle wrap mode (line wrapping)
    Tab         - Switch focus to next pane (split mode)
    ctrl+f      - Toggle fullscreen for focused pane (split mode)
    /           - Toggle filter bar (hides non-matching lines)
    f           - Toggle search bar (highlights matches, all lines shown)
    n           - Next search match
    N           - Previous search match
    Click+Drag  - Select text
    y           - Copy selected text to clipboard
    Esc         - Clear selection / close filter/search bar
    q           - Quit
"""

from __future__ import annotations

import re
import subprocess
import sys
from pathlib import Path

from rich.text import Text
from textual import events
from textual.app import App, ComposeResult
from textual.binding import Binding
from textual.containers import Horizontal, Vertical
from textual.message import Message
from textual.widgets import DataTable, Footer, Input, Label

ANSI_ESCAPE = re.compile(r"\x1b\[[0-9;]*[mK]")
DEFAULT_TIMESTAMP_RE = re.compile(r"^\[(\d{2}:\d{2}:\d{2})\] ?")

# Color palette for source labels in merged mode
SOURCE_COLORS = ["cyan", "magenta", "yellow", "green", "blue", "red"]


def strip_ansi(text: str) -> str:
    return ANSI_ESCAPE.sub("", text)


def wrap_rich_text(text: Text, width: int) -> Text:
    """Wrap Rich Text to given width, preserving styles."""
    plain = text.plain
    if len(plain) <= width:
        return text
    offsets = list(range(width, len(plain), width))
    parts = text.divide(offsets)
    result = Text()
    for i, part in enumerate(parts):
        if i > 0:
            result.append("\n  ")
        result.append_text(part)
    return result


def wrapped_col_to_original(col: int, wrap_width: int) -> int:
    """Convert a column position in wrapped text to the original text position.

    Wrapped text layout: part0(w chars)\\n  part1(w chars)\\n  part2...
    - Sub-line 0: offset 0..w-1, screen col c -> original c
    - Sub-line i (i>=1): starts at wrapped offset i*(w+3), screen cols 0-1 are indent,
      screen col 2+ is content. Screen col c -> wrapped offset i*(w+3)-2+c
    """
    if col < 0:
        return 0
    # sub-line 0
    if col < wrap_width:
        return col
    # After sub-line 0, each sub-line occupies (w+3) chars in wrapped text: \n + 2 spaces + w content chars
    # Wrapped offset of sub-line i start = i * (w + 3)
    # But we need to figure out which sub-line 'col' falls into
    remaining = col - wrap_width  # offset past end of sub-line 0
    # Each separator+subline = 3 (separator) + wrap_width (content)
    sub_line = remaining // (wrap_width + 3) + 1
    pos_in_block = remaining % (wrap_width + 3)
    if pos_in_block < 3:
        # In the separator region (\n + 2 spaces) -> clamp to content start
        return sub_line * wrap_width
    content_offset = pos_in_block - 3
    return sub_line * wrap_width + content_offset


def decode_ansi(line: str) -> Text:
    return Text.from_ansi(line)


def parse_filter(filter_str: str) -> tuple[list[str], list[str]]:
    """フィルター文字列をinclude/excludeリストに分解する。
    `-word` は除外、それ以外は包含。スペース区切りでAND。
    """
    includes, excludes = [], []
    for term in filter_str.split():
        if term.startswith("-") and len(term) > 1:
            excludes.append(term[1:].lower())
        else:
            includes.append(term.lower())
    return includes, excludes


def matches_filter(line: str, includes: list[str], excludes: list[str]) -> bool:
    """ログ行がフィルター条件に一致するか判定する。"""
    plain = strip_ansi(line).lower()
    if any(ex in plain for ex in excludes):
        return False
    if includes and not all(inc in plain for inc in includes):
        return False
    return True


def highlight_filter(text: Text, includes: list[str]) -> None:
    """包含ワードに一致する箇所をハイライト。"""
    plain = text.plain
    lower_plain = plain.lower()
    for term in includes:
        start = 0
        while True:
            pos = lower_plain.find(term, start)
            if pos == -1:
                break
            text.stylize("on #2d5e2d", pos, pos + len(term))
            start = pos + len(term)


def highlight_search(text: Text, search_str: str) -> None:
    """検索ワードに一致する箇所を緑背景でハイライト。"""
    if not search_str:
        return
    plain = text.plain
    lower_plain = plain.lower()
    lower_search = search_str.lower()
    start = 0
    while True:
        pos = lower_plain.find(lower_search, start)
        if pos == -1:
            break
        text.stylize("on #1a4a1a", pos, pos + len(search_str))
        start = pos + len(search_str)


def strip_timestamp_prefix(line: str, ts_re: re.Pattern | None = None) -> str:
    """Strip timestamp prefix from a line if present."""
    if ts_re is None:
        return line
    plain = strip_ansi(line)
    m = ts_re.match(plain)
    if m:
        return line[len(m.group(0)):]
    return line


def copy_to_clipboard(text: str) -> bool:
    """Copy text to clipboard using pbcopy (macOS)."""
    try:
        subprocess.run(["pbcopy"], input=text.encode(), check=True, timeout=2)
        return True
    except Exception:
        return False


class LogSource:
    """Tracks a log file and yields new lines on demand."""

    def __init__(self, label: str, path: Path) -> None:
        self.label = label
        self.path = path
        self._pos = 0
        self._ino: int | None = None

    def read_new_lines(self) -> list[str]:
        lines: list[str] = []
        try:
            st = self.path.stat()
            # ファイルが再作成(inode変化)またはtruncateされた場合、先頭から読み直す
            if st.st_ino != self._ino or st.st_size < self._pos:
                self._pos = 0
                self._ino = st.st_ino
            with open(self.path, errors="replace") as f:
                f.seek(self._pos)
                for line in f:
                    lines.append(line.rstrip("\n"))
                self._pos = f.tell()
        except (FileNotFoundError, OSError):
            self._ino = None
            self._pos = 0
        return lines


class SelectableLog(DataTable):
    """DataTable with mouse drag text selection."""

    SCROLL_EDGE = 2       # rows from edge to trigger auto-scroll
    SCROLL_INTERVAL = 0.05  # seconds between auto-scroll ticks

    class SelectionChanged(Message):
        def __init__(self, start: tuple[int, int] | None, end: tuple[int, int] | None) -> None:
            super().__init__()
            self.start = start  # (row_idx, col) or None = clear
            self.end = end      # (row_idx, col) or None = clear

    def __init__(self, **kwargs) -> None:
        super().__init__(**kwargs)
        self._mouse_down = False
        self._drag_start: tuple[int, int] | None = None
        self._drag_last: tuple[int, int] | None = None
        self._scroll_timer = None
        self._last_mouse_x: int = 0
        self._last_mouse_y: int = 0
        self._wrap_width: int = 0

    def _row_at_y(self, y: int) -> tuple[int, int]:
        """Return (row_index, sub_line) for a given screen y coordinate."""
        target_y = y + int(self.scroll_offset.y)
        cumulative = 0
        for i, row in enumerate(self.rows.values()):
            prev = cumulative
            cumulative += row.height
            if target_y < cumulative:
                return (i, target_y - prev)
        return (max(0, self.row_count - 1), 0)

    def _wrap_col(self, sub_line: int, x: int, wrap_width: int) -> int:
        """Convert screen (sub_line, x) to a column in the wrapped text."""
        col = max(0, x - 1 + int(self.scroll_offset.x))
        if sub_line == 0:
            return col
        # Sub-line i: wrapped offset = i*(w+3), content starts at offset+2 on screen
        # In wrapped text: sub_line_start = sub_line * (wrap_width + 3)
        # Screen col 0,1 = indent (2 spaces), col 2+ = content
        return sub_line * (wrap_width + 3) - 2 + col

    def _start_auto_scroll(self) -> None:
        if self._scroll_timer is None:
            self._scroll_timer = self.set_interval(self.SCROLL_INTERVAL, self._auto_scroll_tick)

    def _stop_auto_scroll(self) -> None:
        if self._scroll_timer is not None:
            self._scroll_timer.stop()
            self._scroll_timer = None

    def _auto_scroll_tick(self) -> None:
        if not self._mouse_down or self._drag_start is None:
            self._stop_auto_scroll()
            return
        y = self._last_mouse_y
        visible_height = self.size.height
        if y < self.SCROLL_EDGE:
            self.scroll_relative(y=-1, animate=False)
        elif y >= visible_height - self.SCROLL_EDGE:
            self.scroll_relative(y=1, animate=False)
        else:
            return
        # Update selection after scroll
        row, sub_line = self._row_at_y(y)
        if self._wrap_width > 0:
            col = self._wrap_col(sub_line, self._last_mouse_x, self._wrap_width)
        else:
            col = self._col_at_x(self._last_mouse_x)
        current = (row, col)
        if current != self._drag_last:
            self._drag_last = current
            self.post_message(self.SelectionChanged(self._drag_start, current))

    def _col_at_x(self, x: int) -> int:
        return max(0, x - 1 + int(self.scroll_offset.x))

    def on_mouse_down(self, event: events.MouseDown) -> None:
        if event.button == 1:
            self._mouse_down = True
            row, sub_line = self._row_at_y(event.y)
            if self._wrap_width > 0:
                col = self._wrap_col(sub_line, event.x, self._wrap_width)
            else:
                col = self._col_at_x(event.x)
            self._drag_start = (row, col)
            self._drag_last = (row, col)
            self._last_mouse_x = event.x
            self._last_mouse_y = event.y
            self.post_message(self.SelectionChanged(self._drag_start, self._drag_start))

    def on_mouse_move(self, event: events.MouseMove) -> None:
        if not self._mouse_down or self._drag_start is None:
            return
        self._last_mouse_x = event.x
        self._last_mouse_y = event.y
        row, sub_line = self._row_at_y(event.y)
        if self._wrap_width > 0:
            col = self._wrap_col(sub_line, event.x, self._wrap_width)
        else:
            col = self._col_at_x(event.x)
        current = (row, col)
        if current != self._drag_last:
            self._drag_last = current
            self.post_message(self.SelectionChanged(self._drag_start, current))
        # Start/stop auto-scroll based on edge proximity
        visible_height = self.size.height
        if event.y < self.SCROLL_EDGE or event.y >= visible_height - self.SCROLL_EDGE:
            self._start_auto_scroll()
        else:
            self._stop_auto_scroll()

    def on_mouse_up(self, event: events.MouseUp) -> None:
        self._stop_auto_scroll()
        if self._mouse_down and self._drag_start is not None:
            if self._drag_start == self._drag_last:
                # Pure click (no drag) → clear selection
                self.post_message(self.SelectionChanged(None, None))
        self._mouse_down = False
        self._drag_start = None
        self._drag_last = None


class LogPane(Vertical):
    """Scrollable pane for a single log source."""

    DEFAULT_CSS = """
    LogPane {
        height: 1fr;
        width: 1fr;
    }
    LogPane > Label {
        background: $panel-darken-2;
        width: 100%;
        padding: 0 1;
        text-style: bold;
    }
    LogPane SelectableLog {
        height: 1fr;
    }
    """

    PREFIX_LEN = 0

    def __init__(self, source: LogSource, timestamp_re: re.Pattern | None = None) -> None:
        super().__init__()
        self.source = source
        self._timestamp_re = timestamp_re
        self._filter_includes: list[str] = []
        self._filter_excludes: list[str] = []
        self._search = ""
        self._search_matches: list[int] = []
        self._all_lines: list[str] = []
        self._displayed_lines: list[str] = []
        self._sel_start: tuple[int, int] | None = None
        self._sel_end: tuple[int, int] | None = None
        self._show_timestamp: bool = True
        self._wrap: bool = False

    def compose(self) -> ComposeResult:
        yield Label(f"▶ {self.source.label}")
        yield SelectableLog(show_header=False, cursor_type="none", zebra_stripes=False)

    def on_mount(self) -> None:
        self.query_one(SelectableLog).add_column("log", key="log")

    @property
    def log_widget(self) -> SelectableLog:
        return self.query_one(SelectableLog)

    def _normalized_sel(self) -> tuple[tuple[int, int], tuple[int, int]]:
        s, e = self._sel_start, self._sel_end
        assert s is not None and e is not None
        if s[0] < e[0] or (s[0] == e[0] and s[1] <= e[1]):
            return s, (e[0], e[1] + 1)
        return e, (s[0], s[1] + 1)

    def _sel_row_range(self) -> range:
        if self._sel_start is None or self._sel_end is None:
            return range(0, 0)
        lo = min(self._sel_start[0], self._sel_end[0])
        hi = max(self._sel_start[0], self._sel_end[0])
        return range(lo, hi + 1)

    def _row_text(self, row_idx: int, line: str) -> Text:
        t = Text()
        display = line if self._show_timestamp else strip_timestamp_prefix(line, self._timestamp_re)
        content = decode_ansi(display)
        if self._wrap:
            w = self.size.width - 2  # -2 for LogPane border
            if w > 20:
                content = wrap_rich_text(content, w)
        highlight_filter(content, self._filter_includes)
        highlight_search(content, self._search)
        t.append_text(content)

        # Apply selection highlight
        if self._sel_start is not None and self._sel_end is not None:
            (lo_row, lo_col), (hi_row, hi_col) = self._normalized_sel()
            text_len = len(t.plain)
            if lo_row <= row_idx <= hi_row:
                if lo_row == hi_row:
                    t.stylize("reverse", min(lo_col, text_len), min(hi_col, text_len))
                elif row_idx == lo_row:
                    t.stylize("reverse", min(lo_col, text_len), text_len)
                elif row_idx == hi_row:
                    t.stylize("reverse", 0, min(hi_col, text_len))
                else:
                    t.stylize("reverse", 0, text_len)

        return t

    def _update_selection(self, new_start: tuple[int, int] | None, new_end: tuple[int, int] | None) -> None:
        old_range = self._sel_row_range()
        self._sel_start = new_start
        self._sel_end = new_end
        new_range = self._sel_row_range()
        rows_to_update: set[int] = set(old_range) | set(new_range)
        table = self.log_widget
        for row_idx in rows_to_update:
            if 0 <= row_idx < len(self._displayed_lines):
                table.update_cell(
                    str(row_idx), "log",
                    self._row_text(row_idx, self._displayed_lines[row_idx]),
                )

    def on_selectable_log_selection_changed(self, event: SelectableLog.SelectionChanged) -> None:
        event.stop()
        if event.start is None:
            self.clear_selection()
        else:
            self._update_selection(event.start, event.end)

    # --- Data management ---

    def _add_row(self, table, text: Text, key: str) -> None:
        height = text.plain.count("\n") + 1
        table.add_row(text, height=height, key=key)

    def add_lines(self, lines: list[str], auto_follow: bool = True) -> None:
        table = self.log_widget
        for line in lines:
            self._all_lines.append(line)
            if not matches_filter(line, self._filter_includes, self._filter_excludes):
                continue
            idx = len(self._displayed_lines)
            self._displayed_lines.append(line)
            self._add_row(table, self._row_text(idx, line), str(idx))
        if auto_follow:
            table.scroll_end(animate=False)

    def apply_filter(self, filter_text: str) -> None:
        self._filter_includes, self._filter_excludes = parse_filter(filter_text)
        table = self.log_widget
        table.clear()
        self._displayed_lines = []
        self._sel_start = None
        self._sel_end = None
        for line in self._all_lines:
            if not matches_filter(line, self._filter_includes, self._filter_excludes):
                continue
            idx = len(self._displayed_lines)
            self._displayed_lines.append(line)
            self._add_row(table, self._row_text(idx, line), str(idx))
        self._update_search_matches()
        table.scroll_end(animate=False)

    def _update_search_matches(self) -> None:
        if self._search:
            lower = self._search.lower()
            self._search_matches = [
                i for i, line in enumerate(self._displayed_lines)
                if lower in strip_ansi(line).lower()
            ]
        else:
            self._search_matches = []

    def apply_search(self, search_text: str) -> int:
        """Apply search and return total match count."""
        self._search = search_text
        self._update_search_matches()
        table = self.log_widget
        for idx, line in enumerate(self._displayed_lines):
            table.update_cell(str(idx), "log", self._row_text(idx, line))
        return len(self._search_matches)

    def _current_match_pos(self) -> int | None:
        """Return 1-based position of cursor row in search matches, or None."""
        row = self.log_widget.cursor_row
        try:
            return self._search_matches.index(row) + 1
        except ValueError:
            return None

    def search_next(self) -> tuple[int, int] | None:
        """Move to next match. Returns (1-based position, total) or None."""
        if not self._search_matches:
            return None
        table = self.log_widget
        current = table.cursor_row
        for i, idx in enumerate(self._search_matches):
            if idx > current:
                table.move_cursor(row=idx)
                return (i + 1, len(self._search_matches))
        table.move_cursor(row=self._search_matches[0])
        return (1, len(self._search_matches))

    def search_prev(self) -> tuple[int, int] | None:
        """Move to previous match. Returns (1-based position, total) or None."""
        if not self._search_matches:
            return None
        table = self.log_widget
        current = table.cursor_row
        for i, idx in enumerate(reversed(self._search_matches)):
            if idx < current:
                pos = len(self._search_matches) - i
                table.move_cursor(row=idx)
                return (pos, len(self._search_matches))
        last = len(self._search_matches)
        table.move_cursor(row=self._search_matches[-1])
        return (last, last)

    def clear_selection(self) -> None:
        old_range = self._sel_row_range()
        self._sel_start = None
        self._sel_end = None
        table = self.log_widget
        for row_idx in old_range:
            if 0 <= row_idx < len(self._displayed_lines):
                table.update_cell(
                    str(row_idx), "log",
                    self._row_text(row_idx, self._displayed_lines[row_idx]),
                )

    def set_show_timestamp(self, show: bool) -> None:
        self._show_timestamp = show
        table = self.log_widget
        table.clear()
        for col in table.columns.values():
            col.content_width = 0
        for idx, line in enumerate(self._displayed_lines):
            self._add_row(table, self._row_text(idx, line), str(idx))
        table.scroll_end(animate=False)

    def set_wrap(self, wrap: bool) -> None:
        self._wrap = wrap
        table = self.log_widget
        table.clear()
        for idx, line in enumerate(self._displayed_lines):
            self._add_row(table, self._row_text(idx, line), str(idx))
        if wrap:
            w = max(20, self.size.width - 2)
            for col in table.columns.values():
                col.content_width = w
            table.add_class("wrap-mode")
            table._wrap_width = w
        else:
            table.remove_class("wrap-mode")
            table._wrap_width = 0
        table.scroll_end(animate=False)

    def on_resize(self) -> None:
        if self._wrap:
            self.set_wrap(True)

    def _copy_line(self, line: str) -> str:
        """Return line for clipboard, stripping timestamp if hidden."""
        text = strip_ansi(line)
        if not self._show_timestamp:
            text = strip_ansi(strip_timestamp_prefix(line, self._timestamp_re))
        return text

    def copy_text(self) -> str:
        if self._sel_start is None:
            # No selection → copy cursor row
            table = self.log_widget
            row_idx = table.cursor_row
            if 0 <= row_idx < len(self._displayed_lines):
                return self._copy_line(self._displayed_lines[row_idx])
            return ""

        (lo_row, lo_col), (hi_row, hi_col) = self._normalized_sel()
        wrap_w = self.log_widget._wrap_width
        parts = []
        for row_idx in range(lo_row, hi_row + 1):
            if row_idx >= len(self._displayed_lines):
                break
            line = self._copy_line(self._displayed_lines[row_idx])
            if wrap_w > 0:
                lo_col_orig = wrapped_col_to_original(lo_col, wrap_w)
                hi_col_orig = wrapped_col_to_original(hi_col, wrap_w)
            else:
                lo_col_orig = max(0, lo_col - self.PREFIX_LEN)
                hi_col_orig = max(0, hi_col - self.PREFIX_LEN)
            if lo_row == hi_row:
                parts.append(line[lo_col_orig:hi_col_orig])
            elif row_idx == lo_row:
                parts.append(line[lo_col_orig:])
            elif row_idx == hi_row:
                parts.append(line[:hi_col_orig])
            else:
                parts.append(line)
        return "\n".join(parts)


class LogViewerApp(App):
    """TUI viewer for multiple log files."""

    CSS = """
    Screen {
        padding: 0;
        margin: 0;
    }
    #split-view {
        height: 1fr;
        margin: 0;
    }
    #merged-view {
        height: 1fr;
        margin: 0;
    }
    #merged-log {
        height: 1fr;
    }
    SelectableLog {
        scrollbar-size-horizontal: 0;
        scrollbar-size-vertical: 1;
        padding: 0;
    }
    .wrap-mode {
        overflow-x: hidden;
    }
    #filter-bar-wrap {
        height: 3;
        display: none;
    }
    #filter-bar-wrap Label {
        width: 8;
        padding: 1 1;
        background: $panel-darken-2;
        color: $text-muted;
    }
    #filter-bar {
        width: 1fr;
    }
    #search-bar-wrap {
        height: 3;
        display: none;
    }
    #search-bar-wrap Label {
        width: 8;
        padding: 1 1;
        background: $panel-darken-2;
        color: $text-muted;
    }
    #search-bar {
        width: 1fr;
    }
#search-hint {
        height: 1;
        padding: 0 1;
        background: $panel-darken-2;
        color: $text-muted;
        display: none;
    }
    """

    BINDINGS = [
        Binding("m", "toggle_mode", "Merge"),
        Binding("t", "toggle_timestamp", "Timestamp"),
        Binding("w", "toggle_wrap", "Wrap"),
        Binding("ctrl+f", "toggle_fullscreen", "Fullscreen"),
        Binding("slash", "toggle_filter", "Filter"),
        Binding("f", "toggle_search", "Find"),
        Binding("tab", "focus_next_pane", "Next pane", show=False, priority=True),
        Binding("a", "toggle_auto_follow", "Auto-follow"),
        Binding("c", "yank", "Copy"),
        Binding("q", "quit", "Quit"),
    ]

    def __init__(self, sources: list[LogSource], timestamp_re: re.Pattern | None = None) -> None:
        super().__init__()
        self.sources = sources
        self._timestamp_re = timestamp_re
        self._mode = "split"
        self._filter_includes: list[str] = []
        self._filter_excludes: list[str] = []
        self._show_timestamp = True
        self._wrap = False
        self._merged_lines: list[tuple[str, str, str]] = []  # (timestamp, label, raw_line)
        self._merged_displayed: list[tuple[str, str, str]] = []
        self._merged_sel_start: tuple[int, int] | None = None
        self._merged_sel_end: tuple[int, int] | None = None
        self._fullscreen_pane: LogPane | None = None
        self._auto_follow = True
        self._search = ""
        self._search_matches_merged: list[int] = []
        self._label_colors = {
            src.label: SOURCE_COLORS[i % len(SOURCE_COLORS)] for i, src in enumerate(sources)
        }
        self._max_label_len = max(len(src.label) for src in sources)

    def compose(self) -> ComposeResult:
        with Horizontal(id="split-view"):
            for source in self.sources:
                yield LogPane(source, self._timestamp_re)

        with Vertical(id="merged-view"):
            yield SelectableLog(id="merged-log", show_header=False, cursor_type="none", zebra_stripes=False)

        with Horizontal(id="filter-bar-wrap"):
            yield Label("Filter")
            yield Input(placeholder="Enter to apply, Esc to close", id="filter-bar")
        with Horizontal(id="search-bar-wrap"):
            yield Label("Find")
            yield Input(placeholder="", id="search-bar")
        yield Label("  ctrl+f: Find   n: Next hit   N: Prev hit   Esc: Close", id="search-hint")
        yield Footer()

    def on_mount(self) -> None:
        self.title = "log-viewer"
        self.sub_title = " | ".join(s.label for s in self.sources)
        self.query_one("#merged-log", SelectableLog).add_column("log", key="log")
        self._set_mode("split")
        self.set_interval(0.1, self._poll_logs)
        self.call_after_refresh(self._focus_first_pane)

    def _focus_first_pane(self) -> None:
        panes = list(self.query(LogPane))
        if panes:
            panes[0].query_one(SelectableLog).focus()

    def _set_mode(self, mode: str) -> None:
        self._mode = mode
        # フッターの m キー表示を更新
        from dataclasses import replace as _replace
        label = "Split" if mode == "merged" else "Merge"
        self._bindings.key_to_bindings["m"] = [
            _replace(b, description=label)
            for b in self._bindings.key_to_bindings["m"]
        ]
        self.refresh_bindings()
        self.query_one("#split-view").display = mode == "split"
        self.query_one("#merged-view").display = mode == "merged"
        # フルスクリーン解除
        if self._fullscreen_pane is not None:
            for pane in self.query(LogPane):
                pane.display = True
            self._fullscreen_pane = None
        if mode == "split":
            self.call_after_refresh(self._focus_first_pane)
        elif mode == "merged":
            self.call_after_refresh(lambda: self.query_one("#merged-log", SelectableLog).focus())

    def _merged_normalized_sel(self) -> tuple[tuple[int, int], tuple[int, int]]:
        s, e = self._merged_sel_start, self._merged_sel_end
        assert s is not None and e is not None
        if s[0] < e[0] or (s[0] == e[0] and s[1] <= e[1]):
            return s, (e[0], e[1] + 1)
        return e, (s[0], s[1] + 1)

    def _merged_sel_row_range(self) -> range:
        if self._merged_sel_start is None or self._merged_sel_end is None:
            return range(0, 0)
        lo = min(self._merged_sel_start[0], self._merged_sel_end[0])
        hi = max(self._merged_sel_start[0], self._merged_sel_end[0])
        return range(lo, hi + 1)

    def _merged_row_text(self, row_idx: int, label: str, line: str) -> Text:
        label_tag = f"[{label:<{self._max_label_len}}] "
        t = Text()
        t.append(label_tag, style=f"bold {self._label_colors.get(label, 'white')}")
        display = line if self._show_timestamp else strip_timestamp_prefix(line, self._timestamp_re)
        content = decode_ansi(display)
        if self._wrap:
            merged_log = self.query_one("#merged-log", SelectableLog)
            w = merged_log.size.width - len(label_tag)
            if w > 20:
                content = wrap_rich_text(content, w)
        highlight_filter(content, self._filter_includes)
        highlight_search(content, self._search)
        t.append_text(content)

        # Apply selection highlight
        if self._merged_sel_start is not None and self._merged_sel_end is not None:
            (lo_row, lo_col), (hi_row, hi_col) = self._merged_normalized_sel()
            text_len = len(t.plain)
            if lo_row <= row_idx <= hi_row:
                if lo_row == hi_row:
                    t.stylize("reverse", min(lo_col, text_len), min(hi_col, text_len))
                elif row_idx == lo_row:
                    t.stylize("reverse", min(lo_col, text_len), text_len)
                elif row_idx == hi_row:
                    t.stylize("reverse", 0, min(hi_col, text_len))
                else:
                    t.stylize("reverse", 0, text_len)

        return t

    def _update_merged_selection(self, new_start: tuple[int, int], new_end: tuple[int, int]) -> None:
        old_range = self._merged_sel_row_range()
        self._merged_sel_start = new_start
        self._merged_sel_end = new_end
        new_range = self._merged_sel_row_range()
        rows_to_update: set[int] = set(old_range) | set(new_range)
        merged_table = self.query_one("#merged-log", SelectableLog)
        for row_idx in rows_to_update:
            if 0 <= row_idx < len(self._merged_displayed):
                ts, label, line = self._merged_displayed[row_idx]
                merged_table.update_cell(
                    str(row_idx), "log",
                    self._merged_row_text(row_idx, label, line),
                )

    def _clear_merged_selection(self) -> None:
        old_range = self._merged_sel_row_range()
        self._merged_sel_start = None
        self._merged_sel_end = None
        merged_table = self.query_one("#merged-log", SelectableLog)
        for row_idx in old_range:
            if 0 <= row_idx < len(self._merged_displayed):
                ts, label, line = self._merged_displayed[row_idx]
                merged_table.update_cell(
                    str(row_idx), "log",
                    self._merged_row_text(row_idx, label, line),
                )

    # LogPane からのイベントは LogPane 内で stop() されるため、
    # このハンドラーはマージビューの SelectableLog からのイベントのみ受け取る
    def on_selectable_log_selection_changed(self, event: SelectableLog.SelectionChanged) -> None:
        if event.start is None:
            self._clear_merged_selection()
        else:
            self._update_merged_selection(event.start, event.end)

    def _poll_logs(self) -> None:
        new_by_source: dict[str, list[str]] = {}
        for source in self.sources:
            lines = source.read_new_lines()
            if lines:
                new_by_source[source.label] = lines

        if not new_by_source:
            return

        # Update split panes
        for pane in self.query(LogPane):
            lines = new_by_source.get(pane.source.label, [])
            if lines:
                pane.add_lines(lines, auto_follow=self._auto_follow)

        # Collect and sort new lines for merged view
        new_merged: list[tuple[str, str, str]] = []
        for label, lines in new_by_source.items():
            for line in lines:
                plain = strip_ansi(line)
                if self._timestamp_re:
                    m = self._timestamp_re.match(plain)
                    ts = m.group(1) if m else "00:00:00"
                else:
                    ts = "00:00:00"
                new_merged.append((ts, label, line))

        if new_merged:
            new_merged.sort(key=lambda x: x[0])
            self._merged_lines.extend(new_merged)
            merged_table = self.query_one("#merged-log", SelectableLog)
            for ts, label, line in new_merged:
                if not matches_filter(line, self._filter_includes, self._filter_excludes):
                    continue
                idx = len(self._merged_displayed)
                self._merged_displayed.append((ts, label, line))
                text = self._merged_row_text(idx, label, line)
                merged_table.add_row(text, height=text.plain.count("\n") + 1, key=str(idx))
            if self._auto_follow:
                merged_table.scroll_end(animate=False)

    def _focused_pane(self) -> LogPane | None:
        focused = self.focused
        if isinstance(focused, SelectableLog) and isinstance(focused.parent, LogPane):
            return focused.parent
        return None

    def _focused_merged(self) -> bool:
        focused = self.focused
        return isinstance(focused, SelectableLog) and focused.id == "merged-log"

    def check_action(self, action: str, parameters: tuple) -> bool | None:
        if action == "toggle_fullscreen" and self._mode != "split":
            return False
        return True

    def action_toggle_auto_follow(self) -> None:
        self._auto_follow = not self._auto_follow
        state = "ON" if self._auto_follow else "OFF"
        self.notify(f"Auto-follow: {state}", timeout=1)

    def action_toggle_mode(self) -> None:
        new_mode = "merged" if self._mode == "split" else "split"
        self._set_mode(new_mode)

    def action_focus_next_pane(self) -> None:
        if self._mode == "split":
            panes = list(self.query(LogPane))
            if not panes:
                return
            focused = self._focused_pane()
            if focused is None:
                next_pane = panes[0]
            else:
                idx = panes.index(focused)
                next_pane = panes[(idx + 1) % len(panes)]
            if self._fullscreen_pane is not None:
                for pane in panes:
                    pane.display = pane is next_pane
                self._fullscreen_pane = next_pane
            next_pane.query_one(SelectableLog).focus()
        elif self._mode == "merged":
            self.query_one("#merged-log", SelectableLog).focus()

    def _rerender_merged(self) -> None:
        merged_table = self.query_one("#merged-log", SelectableLog)
        merged_table.clear()
        for col in merged_table.columns.values():
            col.content_width = 0
        for idx, (ts, label, line) in enumerate(self._merged_displayed):
            text = self._merged_row_text(idx, label, line)
            merged_table.add_row(text, height=text.plain.count("\n") + 1, key=str(idx))
        if self._wrap:
            w = max(20, merged_table.size.width)
            for col in merged_table.columns.values():
                col.content_width = w
            merged_table.add_class("wrap-mode")
            label_tag_len = self._max_label_len + 3  # "[" + label + "] "
            merged_table._wrap_width = w - label_tag_len
        else:
            merged_table.remove_class("wrap-mode")
            merged_table._wrap_width = 0
        merged_table.scroll_end(animate=False)

    def action_toggle_wrap(self) -> None:
        self._wrap = not self._wrap
        for pane in self.query(LogPane):
            pane.set_wrap(self._wrap)
        self._rerender_merged()
        state = "ON" if self._wrap else "OFF"
        self.notify(f"折り返し表示: {state}", timeout=1.5)

    def on_resize(self) -> None:
        if self._wrap:
            for pane in self.query(LogPane):
                pane.set_wrap(True)
            self._rerender_merged()

    def action_toggle_timestamp(self) -> None:
        self._show_timestamp = not self._show_timestamp
        # Update split panes
        for pane in self.query(LogPane):
            pane.set_show_timestamp(self._show_timestamp)
        # Update merged view
        self._rerender_merged()
        state = "ON" if self._show_timestamp else "OFF"
        self.notify(f"タイムスタンプ表示: {state}", timeout=1.5)

    def action_toggle_fullscreen(self) -> None:
        if self._mode != "split":
            return
        panes = list(self.query(LogPane))
        if self._fullscreen_pane is not None:
            # 解除
            for pane in panes:
                pane.display = True
            self._fullscreen_pane = None
        else:
            focused = self._focused_pane()
            if focused is None and panes:
                focused = panes[0]
            if focused is None:
                return
            for pane in panes:
                pane.display = pane is focused
            self._fullscreen_pane = focused

    def _refocus_log(self) -> None:
        """フィルター/検索バーを閉じた後にログパネルにフォーカスを戻す。"""
        if self._mode == "merged":
            self.query_one("#merged-log", SelectableLog).focus()
        else:
            panes = list(self.query(LogPane))
            if panes:
                panes[0].query_one(SelectableLog).focus()

    def action_toggle_filter(self) -> None:
        wrap = self.query_one("#filter-bar-wrap")
        filter_bar = self.query_one("#filter-bar", Input)
        if wrap.display:
            wrap.display = False
            self._apply_filter("")
            self._refocus_log()
        else:
            wrap.display = True
            filter_bar.focus()

    def action_yank(self) -> None:
        pane = self._focused_pane()
        if pane:
            text = pane.copy_text()
            pane.clear_selection()
        elif self._focused_merged():
            text = self._merged_copy_text()
            self._clear_merged_selection()
        else:
            return

        if not text:
            return
        if copy_to_clipboard(text):
            n = text.count("\n") + 1
            self.notify(f"{n} 行をクリップボードにコピーしました", timeout=1.5)
        else:
            self.notify("クリップボードへのコピーに失敗しました", severity="error")

    def _merged_copy_line(self, line: str) -> str:
        """Return merged line for clipboard, stripping timestamp if hidden."""
        text = strip_ansi(line)
        if not self._show_timestamp:
            text = strip_ansi(strip_timestamp_prefix(line, self._timestamp_re))
        return text

    def _merged_copy_text(self) -> str:
        table = self.query_one("#merged-log", SelectableLog)
        if self._merged_sel_start is None:
            # No selection → cursor row
            row_idx = table.cursor_row
            if 0 <= row_idx < len(self._merged_displayed):
                ts, label, line = self._merged_displayed[row_idx]
                return f"[{label}] {self._merged_copy_line(line)}"
            return ""

        # Character-based selection
        merged_prefix_offset = 0
        (lo_row, lo_col), (hi_row, hi_col) = self._merged_normalized_sel()
        wrap_w = table._wrap_width
        label_tag_len = self._max_label_len + 3  # "[" + label + "] "
        parts = []
        for row_idx in range(lo_row, hi_row + 1):
            if row_idx >= len(self._merged_displayed):
                break
            ts, label, line = self._merged_displayed[row_idx]
            full_text = f"[{label:<{self._max_label_len}}] {self._merged_copy_line(line)}"
            if wrap_w > 0:
                # Subtract label_tag prefix, convert via wrap, then index into full_text
                lo_orig = wrapped_col_to_original(max(0, lo_col - label_tag_len), wrap_w) + label_tag_len
                hi_orig = wrapped_col_to_original(max(0, hi_col - label_tag_len), wrap_w) + label_tag_len
                # Clamp columns that fall within label_tag to their raw value
                if lo_col < label_tag_len:
                    lo_orig = lo_col
                if hi_col < label_tag_len:
                    hi_orig = hi_col
            else:
                lo_orig = max(0, lo_col - merged_prefix_offset)
                hi_orig = max(0, hi_col - merged_prefix_offset)
            if lo_row == hi_row:
                parts.append(full_text[lo_orig:hi_orig])
            elif row_idx == lo_row:
                parts.append(full_text[lo_orig:])
            elif row_idx == hi_row:
                parts.append(full_text[:hi_orig])
            else:
                parts.append(full_text)
        return "\n".join(parts)

    def on_input_changed(self, event: Input.Changed) -> None:
        if event.input.id == "filter-bar":
            self._apply_filter(event.value)
        elif event.input.id == "search-bar":
            self._apply_search(event.value)

    def on_input_submitted(self, event: Input.Submitted) -> None:
        if event.input.id == "filter-bar":
            self._refocus_log()
        elif event.input.id == "search-bar":
            self.set_focus(None)

    def on_key(self, event) -> None:
        if event.key == "escape":
            search_wrap = self.query_one("#search-bar-wrap")
            filter_wrap = self.query_one("#filter-bar-wrap")
            if search_wrap.display:
                search_wrap.display = False
                self.query_one("#search-hint").display = False
                self._apply_search("")
            elif filter_wrap.display:
                filter_wrap.display = False
                self._apply_filter("")
                self._refocus_log()
            else:
                for pane in self.query(LogPane):
                    pane.clear_selection()
                self._clear_merged_selection()
        elif event.character in ("n", "N") and self._search and not isinstance(self.focused, Input):
            event.prevent_default()
            if event.character == "n":
                self.action_search_next()
            else:
                self.action_search_prev()

    def action_toggle_search(self) -> None:
        wrap = self.query_one("#search-bar-wrap")
        search_bar = self.query_one("#search-bar", Input)
        hint = self.query_one("#search-hint", Label)
        if wrap.display:
            search_bar.focus()
        else:
            wrap.display = True
            hint.display = True
            self._update_search_hint(None, 0)
            search_bar.focus()

    def _update_search_hint(self, current: int | None, total: int) -> None:
        hint = self.query_one("#search-hint", Label)
        if total == 0:
            count_str = "no matches" if self._search else ""
        elif current is None:
            count_str = f"{total} matches"
        else:
            count_str = f"{current} / {total}"
        nav = "  n: Next   N: Prev   Esc: Close"
        hint.update(f"  {count_str}{nav}" if count_str else f"  {nav.lstrip()}")

    def _apply_search(self, search_text: str) -> None:
        self._search = search_text
        total = 0
        for pane in self.query(LogPane):
            total += pane.apply_search(search_text)

        # Merged view
        merged_table = self.query_one("#merged-log", SelectableLog)
        if search_text:
            lower = search_text.lower()
            self._search_matches_merged = [
                i for i, (ts, label, line) in enumerate(self._merged_displayed)
                if lower in strip_ansi(line).lower()
            ]
        else:
            self._search_matches_merged = []
        for idx, (ts, label, line) in enumerate(self._merged_displayed):
            merged_table.update_cell(
                str(idx), "log",
                self._merged_row_text(idx, label, line),
            )

        if self._mode == "merged":
            total = len(self._search_matches_merged)
        self._update_search_hint(None, total)

    def action_search_next(self) -> None:
        if self._mode == "split":
            pane = self._focused_pane()
            if pane is None:
                panes = list(self.query(LogPane))
                pane = panes[0] if panes else None
            if pane:
                result = pane.search_next()
                if result:
                    self._update_search_hint(*result)
        elif self._mode == "merged":
            matches = self._search_matches_merged
            if not matches:
                return
            table = self.query_one("#merged-log", SelectableLog)
            current = table.cursor_row
            for i, idx in enumerate(matches):
                if idx > current:
                    table.move_cursor(row=idx)
                    self._update_search_hint(i + 1, len(matches))
                    return
            table.move_cursor(row=matches[0])
            self._update_search_hint(1, len(matches))

    def action_search_prev(self) -> None:
        if self._mode == "split":
            pane = self._focused_pane()
            if pane is None:
                panes = list(self.query(LogPane))
                pane = panes[0] if panes else None
            if pane:
                result = pane.search_prev()
                if result:
                    self._update_search_hint(*result)
        elif self._mode == "merged":
            matches = self._search_matches_merged
            if not matches:
                return
            table = self.query_one("#merged-log", SelectableLog)
            current = table.cursor_row
            for i, idx in enumerate(reversed(matches)):
                if idx < current:
                    pos = len(matches) - i
                    table.move_cursor(row=idx)
                    self._update_search_hint(pos, len(matches))
                    return
            table.move_cursor(row=matches[-1])
            self._update_search_hint(len(matches), len(matches))

    def _apply_filter(self, filter_text: str) -> None:
        self._filter_includes, self._filter_excludes = parse_filter(filter_text)
        for pane in self.query(LogPane):
            pane.apply_filter(filter_text)

        merged_table = self.query_one("#merged-log", SelectableLog)
        merged_table.clear()
        self._merged_displayed = []
        self._merged_sel_start = None
        self._merged_sel_end = None
        for ts, label, line in self._merged_lines:
            if not matches_filter(line, self._filter_includes, self._filter_excludes):
                continue
            idx = len(self._merged_displayed)
            self._merged_displayed.append((ts, label, line))
            text = self._merged_row_text(idx, label, line)
            merged_table.add_row(text, height=text.plain.count("\n") + 1, key=str(idx))
        merged_table.scroll_end(animate=False)


def main() -> None:
    args = sys.argv[1:]
    if not args:
        print("Usage: log_viewer [--timestamp-re PATTERN] label=path [label2=path2 ...]")
        sys.exit(1)

    timestamp_re_str = r"^\[(\d{2}:\d{2}:\d{2})\] ?"
    source_args: list[str] = []
    i = 0
    while i < len(args):
        if args[i] == "--timestamp-re":
            if i + 1 >= len(args):
                print("--timestamp-re requires a pattern argument")
                sys.exit(1)
            timestamp_re_str = args[i + 1]
            i += 2
        else:
            source_args.append(args[i])
            i += 1

    try:
        timestamp_re = re.compile(timestamp_re_str) if timestamp_re_str else None
    except re.error as e:
        print(f"Invalid --timestamp-re pattern: {e}")
        sys.exit(1)

    if not source_args:
        print("Usage: log_viewer [--timestamp-re PATTERN] label=path [label2=path2 ...]")
        sys.exit(1)

    sources: list[LogSource] = []
    for arg in source_args:
        if "=" not in arg:
            print(f"Invalid argument: {arg!r}  Expected format: label=path")
            sys.exit(1)
        label, _, path_str = arg.partition("=")
        sources.append(LogSource(label.strip(), Path(path_str.strip())))

    LogViewerApp(sources, timestamp_re).run()


if __name__ == "__main__":
    main()
