"""The detail pane, popped out for reading.

Inside herdr the board opens a herdr overlay (a temporary zoomed pane over the tab) running
`spook detail`; the board writes the detail's markdown to a file and keeps it current,
and the reader shows that file. Outside herdr the board shows DetailModal instead.
"""
from __future__ import annotations

import os
import shutil
import subprocess
from pathlib import Path

from textual.app import App, ComposeResult
from textual.binding import Binding
from textual.containers import VerticalScroll
from textual.screen import ModalScreen
from textual.widgets import Markdown, Static

HINT = "↑↓ PgUp PgDn Home End: scroll · drag: select and copy · y: copy all · esc or q: close"
CSS = """
#pop_scroll { padding: 0 2; }
#pop_hint { dock: bottom; height: 1; color: $text-muted; padding: 0 2; }
"""


def _system_copy(text: str) -> bool:
    """Put text on the system clipboard directly (OSC 52 doesn't pass through every terminal)."""
    for cmd in (["pbcopy"], ["wl-copy"], ["xclip", "-selection", "clipboard"], ["xsel", "-ib"]):
        if shutil.which(cmd[0]):
            try:
                subprocess.run(cmd, input=text.encode(), timeout=3, check=True)
                return True
            except Exception:
                continue
    return False


class Copying:
    """App mixin: copy to the system clipboard too, and copy mouse selections when the drag ends."""

    def copy_to_clipboard(self, text: str) -> None:
        super().copy_to_clipboard(text)  # OSC 52, for remote sessions.
        _system_copy(text)
        n = len(text)
        self.notify(f"Copied {n} character{'s' if n != 1 else ''}", timeout=2)

    def on_text_selected(self, event) -> None:
        text = self.screen.get_selected_text()
        if text and text.strip():
            self.copy_to_clipboard(text)


class DetailModal(ModalScreen[None]):
    """Full-screen reader inside the board (used when the board isn't in herdr)."""
    BINDINGS = [Binding("escape,q,z", "close", "Close"), Binding("y", "copy_all", "Copy all")]
    DEFAULT_CSS = "DetailModal { background: $background; }" + CSS

    def __init__(self, source: str) -> None:
        super().__init__()
        self.source = source

    def compose(self) -> ComposeResult:
        with VerticalScroll(id="pop_scroll"):
            yield Markdown(self.source, id="pop_md")
        yield Static(HINT, id="pop_hint")

    def on_mount(self) -> None:
        self.query_one("#pop_scroll").focus()

    def show(self, source: str) -> None:
        if source != self.source:
            self.source = source
            self.query_one("#pop_md", Markdown).update(source)

    def action_close(self) -> None:
        self.dismiss(None)

    def action_copy_all(self) -> None:
        self.app.copy_to_clipboard(self.source)


class DetailReader(Copying, App):
    """`spook detail`: runs in the herdr overlay and shows the file the board keeps current."""
    BINDINGS = [Binding("escape,q", "quit", "Close"), Binding("y", "copy_all", "Copy all")]
    CSS = CSS

    def __init__(self, path: Path) -> None:
        super().__init__()
        self.path = path
        self._mtime = None

    def compose(self) -> ComposeResult:
        with VerticalScroll(id="pop_scroll"):
            yield Markdown(id="pop_md")
        yield Static(HINT, id="pop_hint")

    def on_mount(self) -> None:
        self.reload()
        self.set_interval(1, self.reload)
        self.query_one("#pop_scroll").focus()

    def reload(self) -> None:
        try:
            m = self.path.stat().st_mtime
        except OSError:
            return
        if m != self._mtime:
            self._mtime = m
            self.query_one("#pop_md", Markdown).update(self.path.read_text())

    def action_copy_all(self) -> None:
        self.copy_to_clipboard(self.query_one("#pop_md", Markdown).source)

    def on_unmount(self) -> None:
        # Tells the board the overlay is gone, so it stops writing.
        self.path.unlink(missing_ok=True)


def run_reader() -> None:
    p = os.environ.get("SPOOK_POPOUT")
    if not p:
        raise SystemExit("spook detail runs in the overlay the board opens (z on the board).")
    DetailReader(Path(p)).run()
