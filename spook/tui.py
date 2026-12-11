"""The spook board: concerns → tasks with dependencies, alerts, and per-agent summaries."""

from __future__ import annotations

import os
import re
import subprocess
from pathlib import Path
import time

from rich.text import Text
from textual.app import App, ComposeResult
from textual.binding import Binding
from textual.containers import Horizontal, Vertical, VerticalScroll
from textual.screen import ModalScreen
from textual import work
from textual.widgets import (
    Button, DataTable, Input, Label, Markdown, OptionList, Select, SelectionList, Static,
    TabbedContent, TabPane, TextArea, Tree,
)

from . import activity, chat, herdr, launch, messages, missions, notes, questions, tags
from .popout import Copying, DetailModal
from .paths import session_name, read_json, state_dir, write_json
from .worker import (
    delete_forever, dismiss_alert, live_agents, load_added, load_dismissed, load_edits, load_overrides,
    agent_sessions, branch_agent, branch_plan, enqueue, load_changes, load_takeovers, load_task_times, restore_alert, load_trash, mission_records, restore_task, summary_problems,
    parse_priority, toggle_done, trash_task, update_task,
)

# Keyed by status, plus the two derived groups (unowned, waiting): on the board a
# task shows the icon of the status group it falls in (Board._status_group).
ICON = {
    "blocked": ("■", "red"),
    "unowned": ("◌", "magenta"),
    "in_progress": ("◐", "cyan"),
    "waiting": ("⧗", "yellow"),
    "open": ("○", "white"),
    "done": ("✓", "green3"),
    "dropped": ("✗", "grey50"),
}
# Task sort modes, cycled with `s`. "concern" is the grouped tree; "status" groups
# by what needs attention, most urgent first; "dependencies" nests each task's
# dependencies under it.
SORT_MODES = ("concern", "status", "priority", "dependencies", "tags", "owner", "added", "modified")
STATUS_GROUPS = [
    ("blocked", "Blocked", "red"),
    ("unowned", "Unowned", "magenta"),
    ("in_progress", "In progress", "cyan"),
    ("waiting", "Waiting on dependencies", "yellow"),
    ("open", "Open", "white"),
    ("done", "Done", "green3"),
    ("dropped", "Dropped", "grey50"),
]
SEV = {"critical": ("‼", "bold red"), "warn": ("!", "yellow"), "info": ("i", "blue")}


def _prio(t: dict) -> int:
    """Sort key: P0 first, tasks without a priority after every prioritized one."""
    p = t.get("priority")
    return p if isinstance(p, int) else 1 << 30


def _prio_badge(p: int) -> tuple[str, str]:
    """(text, style) for a priority: P0 in reverse red, P1 yellow, lower dim."""
    return f" P{p} ", ("bold white on red" if p == 0 else "bold yellow" if p == 1 else "grey62")


def _natural(name: str) -> list:
    """Sort key that compares numbers as numbers: Phase 2 before Phase 10."""
    return [int(x) if x.isdigit() else x.lower() for x in re.split(r"(\d+)", name)]


class TaskTree(Tree):
    """The Tasks tree. shift+up/down on a group header (concern view) moves the group;
    anywhere else they keep Tree's jump to the previous/next sibling."""

    def action_cursor_previous_sibling(self) -> None:
        if not self.app.move_group(-1):
            super().action_cursor_previous_sibling()

    def action_cursor_next_sibling(self) -> None:
        if not self.app.move_group(1):
            super().action_cursor_next_sibling()


UNATTENDED_DAYS = 3


def _short(v) -> str:
    if v is None or v == []:
        return "–"
    if isinstance(v, list):
        v = ", ".join(map(str, v))
    v = str(v)
    return v if len(v) <= 40 else v[:39] + "…"


def _task_num(tid: str) -> tuple:
    digits = "".join(ch for ch in tid if ch.isdigit())
    return (int(digits) if digits else 1 << 30, tid)


def _ago(ts: float | None) -> str:
    if not ts:
        return "never"
    s = int(time.time() - ts)
    if s >= 2 * 86400:
        return f"{s // 86400}d ago"
    return f"{s}s ago" if s < 90 else f"{s // 60}m ago" if s < 5400 else f"{s // 3600}h ago"


SPIN = "⠋⠙⠹⠸⠼⠴⠦⠧⠇⠏"


def _dur(seconds: float) -> str:
    s = int(seconds)
    return f"{s}s" if s < 60 else f"{s // 60}m{s % 60:02d}s"


def _trigger_sync() -> None:
    # Run through herdr so the analysis outlives this popup.
    subprocess.Popen(
        [herdr._bin(), "plugin", "action", "invoke", "spook.sync"],
        stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
    )


class AgentPicker(ModalScreen[None]):
    def __init__(self, mission: str | None = None) -> None:
        super().__init__()
        self.mission = mission or missions.active()

    """Choose which agents are on the active Mission. Agents can be on several Missions."""

    BINDINGS = [Binding("s", "save", "Save"), Binding("escape", "cancel", "Cancel")]
    DEFAULT_CSS = """
    AgentPicker { align: center middle; }
    #box { width: 96%; max-width: 110; height: auto; max-height: 90%; border: round $accent;
           padding: 1 2; background: $panel; }
    SelectionList { height: auto; max-height: 30; }
    #abuttons { height: auto; margin-top: 1; align-horizontal: right; }
    #abuttons Button { margin-left: 2; }
    """

    def compose(self) -> ComposeResult:
        mid = self.mission
        mine = missions.members(mid)
        aliases = read_json(state_dir() / "aliases.json", {})
        ws_labels = {w["workspace_id"]: w.get("label") or w["workspace_id"] for w in herdr.workspaces()}
        names = {m: info["name"] for m, info in missions.all_missions().items()}
        self.agents = live_agents()
        items = []
        for a in self.agents:
            sid = a["agent_session"]["value"]
            others = [names[m] for m in missions.missions_for_session(sid) if m != mid]
            kind = a.get("agent") or "claude"
            label = f"{aliases.get(sid, '··')}  {ws_labels.get(a['workspace_id'], a['workspace_id'])} · " \
                    f"{(a.get('terminal_title_stripped') or '')[:40]}" + (f"  ({kind})" if kind != "claude" else "")
            if others:
                label += f"  (also on: {', '.join(others)})"
            items.append((label, sid, sid in mine))
        with Vertical(id="box"):
            yield Label(f"Agents on Mission '{missions.info(mid)['name']}'   space: toggle · s: save · esc: cancel")
            yield SelectionList(*items)
            with Horizontal(id="abuttons"):
                yield Button("Cancel", id="cancel")
                yield Button("Save", id="save", variant="primary")

    def on_mount(self) -> None:
        self.query_one(SelectionList).focus()  # So space toggles right away.

    def on_button_pressed(self, event: Button.Pressed) -> None:
        if event.button.id == "save":
            self.action_save()
        elif event.button.id == "cancel":
            self.action_cancel()

    def action_cancel(self) -> None:
        self.dismiss(None)

    def action_save(self) -> None:
        mid = self.mission
        chosen = set(self.query_one(SelectionList).selected)
        mine = set(missions.members(mid))
        changed = False
        for a in self.agents:
            sid = a["agent_session"]["value"]
            if sid in chosen and sid not in mine:
                missions.add_agent(mid, a)
                changed = True
            elif sid not in chosen and sid in mine:
                missions.remove_agent(mid, sid)
                changed = True
        if changed:
            _trigger_sync()
        self.dismiss(None)


class MissionForm(ModalScreen[dict | None]):
    """Name and scope for a new or existing Mission."""

    BINDINGS = [Binding("escape", "cancel", "Cancel")]
    DEFAULT_CSS = """
    MissionForm { align: center middle; }
    #mform { width: 96%; max-width: 90; height: auto; border: round $accent; padding: 1 2; background: $panel; }
    #mform Label { margin-top: 1; color: $text-muted; }
    #mscope { height: 5; }
    #mbuttons { height: auto; margin-top: 1; align-horizontal: right; }
    #mbuttons Button { margin-left: 2; }
    """

    def __init__(self, title: str, name: str = "", scope: str = "") -> None:
        super().__init__()
        self.title_, self.name_, self.scope_ = title, name, scope

    def compose(self) -> ComposeResult:
        with Vertical(id="mform"):
            yield Static(self.title_, classes="bold")
            yield Label("Name")
            yield Input(value=self.name_, id="mname")
            yield Label("Scope: what belongs on this Mission. The task graph only includes agents' work that "
                        "fits it. Leave empty to include everything.")
            yield TextArea(self.scope_, id="mscope")
            with Horizontal(id="mbuttons"):
                yield Button("Cancel", id="cancel")
                yield Button("Save", id="save", variant="primary")

    def on_button_pressed(self, event: Button.Pressed) -> None:
        if event.button.id == "save" and self.query_one("#mname", Input).value.strip():
            self.dismiss({"name": self.query_one("#mname", Input).value.strip(),
                          "scope": self.query_one("#mscope", TextArea).text.strip()})
        elif event.button.id == "cancel":
            self.dismiss(None)

    def action_cancel(self) -> None:
        self.dismiss(None)


class BranchForm(ModalScreen[dict | None]):
    """b on an agent: name and scope for a new Mission, the tasks that go with it, and which
    shared tasks to bring too."""

    BINDINGS = [Binding("escape", "cancel", "Cancel")]
    DEFAULT_CSS = """
    BranchForm { align: center middle; }
    #bform { width: 96%; max-width: 110; height: auto; max-height: 92%; border: round $accent;
             padding: 1 2; background: $panel; }
    #bform Label { margin-top: 1; color: $text-muted; width: 100%; }
    #bscope { height: 4; }
    #btasks { height: auto; max-height: 10; }
    #bshared { height: auto; max-height: 8; }
    #bbuttons { height: auto; margin-top: 1; align-horizontal: right; }
    #bbuttons Button { margin-left: 2; }
    """

    def __init__(self, alias: str, src: str, tasks: list[dict], shared: list[dict]) -> None:
        super().__init__()
        self.alias, self.src, self.tasks, self.shared = alias, src, tasks, shared

    def compose(self) -> ComposeResult:
        with VerticalScroll(id="bform"):
            yield Static(f"Branch {self.alias} out of '{missions.info(self.src)['name']}' into a new Mission",
                         classes="bold")
            yield Label("Name")
            yield Input(id="bname", placeholder="e.g. Agent session delete")
            yield Label("Scope: what belongs on the new Mission (empty: everything the agent does)")
            yield TextArea("", id="bscope")
            yield Label(f"Coming along, with notes, tags, priorities, statuses, questions and decisions "
                        f"({len(self.tasks)}): tasks {self.alias} alone owns, and unowned tasks that depend on them")
            yield Static("\n".join(f"  {t['id']:>5}  {t['title'][:90]}" for t in self.tasks) or "  (none yet)",
                         id="btasks")
            if self.shared:
                yield Label("Shared with other agents: these stay unless you tick them (space)")
                yield SelectionList(*[(f"{t['id']}  {t['title'][:70]}  · {', '.join(t.get('owners', []))}",
                                       t["id"], False) for t in self.shared], id="bshared")
            yield Label(f"{self.alias} leaves this Mission and joins the new one. The tasks leave this board "
                        "(kept in its Trash, marked as branched).")
            with Horizontal(id="bbuttons"):
                yield Button("Cancel", id="cancel")
                yield Button("Branch", id="save", variant="primary")

    def on_mount(self) -> None:
        self.query_one("#bname", Input).focus()

    def on_button_pressed(self, event: Button.Pressed) -> None:
        if event.button.id == "save":
            name = self.query_one("#bname", Input).value.strip()
            if not name:
                self.notify("Give the new Mission a name", severity="warning")
                return
            extra = list(self.query_one("#bshared", SelectionList).selected) if self.shared else []
            self.dismiss({"name": name, "scope": self.query_one("#bscope", TextArea).text.strip(), "extra": extra})
        else:
            self.dismiss(None)

    def action_cancel(self) -> None:
        self.dismiss(None)


class GotoConfirm(ModalScreen[str | None]):
    """Confirm g: show the prompt it would type, then type and jump, just jump, or cancel."""

    BINDINGS = [Binding("escape", "cancel", "Cancel")]
    DEFAULT_CSS = """
    GotoConfirm { align: center middle; }
    #goto { width: 96%; max-width: 110; height: auto; max-height: 90%; border: round $accent;
            padding: 1 2; background: $panel; }
    #goto Label { margin-top: 1; color: $text-muted; }
    #goto_title { text-style: bold; }
    #goto_prompt { border: round $primary-darken-2; padding: 0 1; height: auto; max-height: 14; }
    #goto_warn { margin-top: 1; color: $warning; height: auto; }
    #goto_buttons { height: auto; margin-top: 1; align-horizontal: right; }
    #goto_buttons Button { margin-left: 2; }
    """

    def __init__(self, record: dict, task: dict | None, plan: dict) -> None:
        super().__init__()
        self.record, self.task_, self.plan = record, task, plan

    def compose(self) -> ComposeResult:
        r, p = self.record, self.plan
        with VerticalScroll(id="goto"):
            yield Static(f"Jump to {r['alias']} · {r.get('workspace', '')} · {p.get('status') or '?'}", id="goto_title")
            yield Static(f"About {self.task_['id']}: {self.task_['title']}" if self.task_
                         else "Delivering what's waiting for it (notes it hasn't seen, messages)", classes="muted")
            if p["why_not"]:
                yield Static(p["why_not"], id="goto_warn")
            else:
                yield Label("Prompt to type into its input box. It is NOT sent: you review it and press Enter.")
                yield Static(Text(p["prompt"]), id="goto_prompt")
                if p.get("pending_other"):
                    yield Static(f"{r['alias']} may still have the prompt for {p['pending_other']} typed and not "
                                 "sent. Typing adds this one after it.", id="goto_warn")
            with Horizontal(id="goto_buttons"):
                yield Button("Cancel", id="cancel")
                yield Button("Just jump", id="jump")
                if not p["why_not"]:
                    yield Button("Type prompt & jump", id="type", variant="primary")

    def on_mount(self) -> None:
        self.query_one("#cancel", Button).focus()  # Enter right after g does nothing by accident.

    def on_button_pressed(self, event: Button.Pressed) -> None:
        self.dismiss(None if event.button.id == "cancel" else event.button.id)

    def action_cancel(self) -> None:
        self.dismiss(None)


class LaunchAgent(ModalScreen[dict | None]):
    """Confirm, then start a Claude agent for a task with a pre-filled prompt."""

    BINDINGS = [Binding("escape", "cancel", "Cancel")]
    DEFAULT_CSS = """
    LaunchAgent { align: center middle; }
    #launch { width: 96%; max-width: 110; height: auto; max-height: 96%; border: round $accent;
              padding: 1 2; background: $panel; }
    #launch Label { margin-top: 1; color: $text-muted; }
    #launch #title { margin-top: 0; color: $text; text-style: bold; }
    #prompt { height: 7; }
    #buttons { height: auto; margin-top: 1; align-horizontal: right; }
    #buttons Button { margin-left: 2; }
    #progress { margin-top: 1; color: $warning; height: auto; }
    """

    NEW_WS = "__new__"

    def __init__(self, task: dict, graph: dict) -> None:
        super().__init__()
        self.task_ = task
        self.brief = launch.write_brief(task, graph)
        self.dirs = launch.candidate_dirs(task)
        self.ws_opts = [(f"New tab in '{w.get('label') or w['workspace_id']}'", w["workspace_id"])
                        for w in herdr.workspaces()]
        self.ws_opts.append(("New workspace", self.NEW_WS))

    def compose(self) -> ComposeResult:
        first = self.dirs[0][0] if self.dirs else ""
        with VerticalScroll(id="launch"):
            yield Static(f"Start an agent for {self.task_['id']}: {self.task_['title']}", id="title")
            yield Label("Directory")
            if self.dirs:
                yield Select([(f"{d}  ({why})", d) for d, why in self.dirs], value=first,
                             allow_blank=False, id="dir_pick")
            yield Input(value=first, placeholder="/path/to/project", id="dir")
            yield Label("Where")
            yield Select(self.ws_opts, value=(launch.workspace_for(first) if launch.workspace_for(first) in
                                              [w for _, w in self.ws_opts] else self.NEW_WS),
                         allow_blank=False, id="where")
            yield Label("Prompt: typed into the new agent, NOT sent. You review it and press Enter yourself.")
            yield TextArea(launch.default_prompt(self.task_, self.brief), id="prompt")
            yield Static(f"Brief: {self.brief}", classes="muted")
            yield Static("", id="progress")
            with Horizontal(id="buttons"):
                yield Button("Cancel", id="cancel")
                yield Button("Start agent", id="go", variant="primary")

    def on_select_changed(self, event: Select.Changed) -> None:
        if event.select.id == "dir_pick" and event.value:
            self.query_one("#dir", Input).value = str(event.value)
            self.query_one("#where", Select).value = launch.workspace_for(str(event.value)) or self.NEW_WS

    def action_cancel(self) -> None:
        self.dismiss(None)

    def on_button_pressed(self, event: Button.Pressed) -> None:
        if event.button.id == "cancel":
            self.dismiss(None)
            return
        directory = self.query_one("#dir", Input).value.strip()
        if not Path(directory).expanduser().is_dir():
            self.query_one("#progress", Static).update(f"Not a directory: {directory}")
            return
        where = self.query_one("#where", Select).value
        prompt = self.query_one("#prompt", TextArea).text
        for b in self.query(Button):
            b.disabled = True
        self._run(str(Path(directory).expanduser()), None if where == self.NEW_WS else where, prompt)

    @work(thread=True, exclusive=True)
    def _run(self, directory: str, workspace_id: str | None, prompt: str) -> None:
        say = lambda msg: self.app.call_from_thread(self.query_one("#progress", Static).update, msg)
        try:
            result = launch.launch(self.task_, directory, workspace_id, prompt, say)
        except Exception as e:  # Show it; let the user retry or cancel.
            say(f"Failed: {e}")
            self.app.call_from_thread(lambda: [setattr(b, "disabled", False) for b in self.query(Button)])
            return
        self.app.call_from_thread(self.dismiss, result)


class NotesEditor(ModalScreen[None]):
    """Notes on one task. The graph model uses them; agents see them via briefs."""

    BINDINGS = [Binding("escape", "close", "Close"), Binding("delete,backspace", "delete_note", "Delete note")]
    DEFAULT_CSS = """
    NotesEditor { align: center middle; }
    #notes_box { width: 96%; max-width: 100; height: auto; max-height: 96%; border: round $accent;
                 padding: 1 2; background: $panel; }
    #notes_box Label { margin-top: 1; color: $text-muted; }
    #notes_title { text-style: bold; }
    #note_list { height: auto; max-height: 12; }
    #note_text { height: 5; }
    #notes_buttons { height: auto; margin-top: 1; align-horizontal: right; }
    #notes_buttons Button { margin-left: 2; }
    """

    def __init__(self, task: dict) -> None:
        super().__init__()
        self.task_ = task
        self.changed = False  # Notes and tags feed the analysis: rebuild when the editor closes.

    def on_unmount(self) -> None:
        if self.changed:
            _trigger_sync()

    def compose(self) -> ComposeResult:
        with VerticalScroll(id="notes_box"):
            yield Static(f"Notes on {self.task_['id']}: {self.task_['title']}", id="notes_title")
            yield Static("Used by the analysis (rebuilds when you close this). Agents get them through the task brief "
                         "(when started with a, or when g finds notes they haven't seen).", classes="muted")
            yield Label("Notes (select one and press delete to remove it)")
            yield OptionList(id="note_list")
            yield Label("New note")
            yield TextArea(id="note_text")
            with Horizontal(id="notes_buttons"):
                yield Button("Close", id="close")
                yield Button("Add note", id="add", variant="primary")

    def on_mount(self) -> None:
        self._reload()
        self.query_one("#note_text", TextArea).focus()

    def _reload(self) -> None:
        ol = self.query_one("#note_list", OptionList)
        ol.clear_options()
        self.items = notes.for_task(self.task_["id"])
        if not self.items:
            ol.add_option("(none yet)")
            ol.disabled = True
            return
        ol.disabled = False
        for n in self.items:
            ol.add_option(f"{time.strftime('%m-%d %H:%M', time.localtime(n['at']))}  {n['text']}")

    def on_button_pressed(self, event: Button.Pressed) -> None:
        if event.button.id == "close":
            self.dismiss(None)
            return
        box = self.query_one("#note_text", TextArea)
        if box.text.strip():
            notes.add(self.task_["id"], box.text)
            self.changed = True
            box.clear()
            self._reload()
            self.app.notify(f"Note added to {self.task_['id']}")

    def action_delete_note(self) -> None:
        ol = self.query_one("#note_list", OptionList)
        if self.focused is not ol or ol.highlighted is None or not self.items:
            return
        notes.delete(self.task_["id"], self.items[ol.highlighted]["id"])
        self.changed = True
        self._reload()

    def action_close(self) -> None:
        self.dismiss(None)


class TagEditor(ModalScreen[None]):
    """Your tags on one task: single words, reused across tasks and Missions."""

    BINDINGS = [Binding("escape", "close", "Close"), Binding("delete,backspace", "remove_tag", "Remove tag")]
    DEFAULT_CSS = """
    TagEditor { align: center middle; }
    #tags_box { width: 70; max-width: 96%; height: auto; max-height: 96%; border: round $accent;
                padding: 1 2; background: $panel; }
    #tags_box Label { margin-top: 1; color: $text-muted; }
    #tags_title { text-style: bold; }
    #tag_list { height: auto; max-height: 6; }
    #tag_sugg { height: auto; max-height: 10; }
    """

    def __init__(self, task: dict) -> None:
        super().__init__()
        self.task_ = task
        self.changed = False  # Notes and tags feed the analysis: rebuild when the editor closes.

    def on_unmount(self) -> None:
        if self.changed:
            _trigger_sync()
        self.sugg: list[str] = []

    def compose(self) -> ComposeResult:
        with VerticalScroll(id="tags_box"):
            yield Static(f"Tags on {self.task_['id']}: {self.task_['title']}", id="tags_title")
            yield Static("Your labels for sorting and filtering. The analysis sees them as labels only.", classes="muted")
            yield Label("On this task (↑, then delete to remove)")
            yield OptionList(id="tag_list")
            yield Label("Add a tag (one word; enter adds, ↓ picks an existing one)")
            yield Input(placeholder="e.g. urgent", id="tag_in")
            yield OptionList(id="tag_sugg")

    def on_mount(self) -> None:
        self._reload()
        self.query_one("#tag_in", Input).focus()

    def _reload(self) -> None:
        ol = self.query_one("#tag_list", OptionList)
        ol.clear_options()
        self.items = tags.for_task(self.task_["id"])
        ol.disabled = not self.items
        for t in self.items or ["(none yet)"]:
            ol.add_option(f"#{t}" if self.items else t)
        if self.items:
            ol.highlighted = 0
        self._suggest(self.query_one("#tag_in", Input).value)

    def _suggest(self, text: str) -> None:
        """Existing tags that match what's typed, most used first."""
        q = text.strip().lstrip("#").lower()
        mine = {t.lower() for t in self.items}
        counts = tags.all_tags()
        self.sugg = [t for t, _ in sorted(counts.items(), key=lambda kv: (-kv[1], kv[0].lower()))
                     if t.lower() not in mine and q in t.lower()]
        ol = self.query_one("#tag_sugg", OptionList)
        ol.clear_options()
        for t in self.sugg:
            ol.add_option(f"#{t}  ({counts[t]})")
        ol.display = bool(self.sugg)

    def on_input_changed(self, event: Input.Changed) -> None:
        self._suggest(event.value)

    def on_key(self, event) -> None:
        box = self.query_one("#tag_in", Input)
        sugg = self.query_one("#tag_sugg", OptionList)
        if event.key == "down" and self.focused is box and self.sugg:
            sugg.focus()
            sugg.highlighted = 0
            event.stop()
        elif event.key == "up" and self.focused is box and self.items:
            self.query_one("#tag_list", OptionList).focus()
            event.stop()
        elif self.focused is sugg and event.character and event.character.isprintable() and event.key != "space":
            box.focus()  # Typing on the dropdown goes back to the input.
            box.insert_text_at_cursor(event.character)
            event.stop()

    def _add(self, text: str) -> None:
        tag = tags.add(self.task_["id"], text)
        box = self.query_one("#tag_in", Input)
        if not tag:
            self.app.notify("A tag is one word: letters, digits, - _ or .", severity="warning")
            return
        self.changed = True
        box.value = ""
        self._reload()
        box.focus()

    def on_input_submitted(self, event: Input.Submitted) -> None:
        if event.value.strip():
            self._add(event.value)

    def on_option_list_option_selected(self, event: OptionList.OptionSelected) -> None:
        if event.option_list.id == "tag_sugg" and self.sugg:
            self._add(self.sugg[event.option_index])

    def action_remove_tag(self) -> None:
        ol = self.query_one("#tag_list", OptionList)
        if self.focused is not ol or ol.highlighted is None or not self.items:
            return
        tags.remove(self.task_["id"], self.items[ol.highlighted])
        self.changed = True
        self._reload()

    def action_close(self) -> None:
        self.dismiss(None)


class TagFilter(ModalScreen[tuple | None]):
    """Pick a tag to show only its tasks (or untagged ones, or everything)."""

    BINDINGS = [Binding("escape", "cancel", "Cancel")]
    DEFAULT_CSS = """
    TagFilter { align: center middle; }
    #filter_box { width: 50; max-width: 96%; height: auto; max-height: 90%; border: round $accent;
                  padding: 1 2; background: $panel; }
    #filter_title { text-style: bold; margin-bottom: 1; }
    #filter_list { height: auto; max-height: 20; }
    """

    def __init__(self, counts: dict[str, int], untagged: int, current) -> None:
        super().__init__()
        self.choices: list = [None] + sorted(counts, key=str.lower) + ([""] if untagged else [])
        self.counts, self.untagged, self.current = counts, untagged, current

    def compose(self) -> ComposeResult:
        with Vertical(id="filter_box"):
            yield Static("Show only tasks tagged…", id="filter_title")
            yield OptionList(id="filter_list")

    def on_mount(self) -> None:
        ol = self.query_one(OptionList)
        for c in self.choices:
            if c is None:
                ol.add_option("All tasks (no filter)")
            elif c == "":
                ol.add_option(f"Untagged  ({self.untagged})")
            else:
                ol.add_option(f"#{c}  ({self.counts[c]})")
        ol.highlighted = self.choices.index(self.current) if self.current in self.choices else 0
        ol.focus()

    def on_option_list_option_selected(self, event: OptionList.OptionSelected) -> None:
        self.dismiss((self.choices[event.option_index],))

    def action_cancel(self) -> None:
        self.dismiss(None)


class SearchBox(ModalScreen[str | None]):
    """/: filter the task tree as you type. Enter keeps the filter, esc clears it."""

    BINDINGS = [Binding("escape", "clear", "Clear")]
    DEFAULT_CSS = """
    SearchBox { align: center top; background: $background 0%; }
    #search_box { width: 70; max-width: 96%; height: auto; margin-top: 4; border: round $accent;
                  padding: 0 1; background: $panel; }
    #search_hint { color: $text-muted; }
    """

    def __init__(self, current: str, on_change) -> None:
        super().__init__()
        self.current, self.on_change = current, on_change

    def compose(self) -> ComposeResult:
        with Vertical(id="search_box"):
            yield Input(value=self.current, placeholder="Search tasks: id, title, detail, owner, concern, tag",
                        id="search_in")
            yield Static("enter: keep filter · esc: clear", id="search_hint")

    def on_mount(self) -> None:
        self.query_one(Input).focus()

    def on_input_changed(self, event: Input.Changed) -> None:
        self.on_change(event.value)

    def on_input_submitted(self, event: Input.Submitted) -> None:
        self.dismiss(event.value.strip())

    def action_clear(self) -> None:
        self.dismiss("")


class Confirm(ModalScreen[bool]):
    BINDINGS = [Binding("escape", "no", "Cancel")]
    DEFAULT_CSS = """
    Confirm { align: center middle; }
    #confirm { width: 60; max-width: 96%; height: auto; border: round $error; padding: 1 2; background: $panel; }
    #confirm_buttons { height: auto; margin-top: 1; align-horizontal: right; }
    #confirm_buttons Button { margin-left: 2; }
    """

    def __init__(self, message: str, yes: str, variant: str = "error") -> None:
        super().__init__()
        self.message, self.yes, self.variant = message, yes, variant

    def compose(self) -> ComposeResult:
        with Vertical(id="confirm"):
            yield Static(self.message)
            with Horizontal(id="confirm_buttons"):
                yield Button("Cancel", id="no")
                yield Button(self.yes, id="yes", variant=self.variant)

    def on_mount(self) -> None:
        self.query_one("#no", Button).focus()  # Safe default.

    def on_button_pressed(self, event: Button.Pressed) -> None:
        self.dismiss(event.button.id == "yes")

    def action_no(self) -> None:
        self.dismiss(False)


class AnswerEditor(ModalScreen[str | None]):
    """n on a question: answer it on the board. Dismisses the answer text, or None on cancel."""

    BINDINGS = [Binding("escape", "cancel", "Cancel")]
    DEFAULT_CSS = """
    AnswerEditor { align: center middle; }
    #ans_box { width: 96%; max-width: 100; height: auto; border: round $accent; padding: 1 2; background: $panel; }
    #ans_box Label { margin-top: 1; color: $text-muted; }
    #ans_buttons { height: auto; margin-top: 1; align-horizontal: right; }
    #ans_buttons Button { margin-left: 2; }
    """

    def __init__(self, q: dict, current: str = "") -> None:
        super().__init__()
        self.q, self.current = q, current

    def compose(self) -> ComposeResult:
        with Vertical(id="ans_box"):
            yield Static(f"{self.q['id']} · asked by {', '.join(self.q.get('asked_by', [])) or 'an agent'}", classes="bold")
            yield Static(self.q.get("text", ""))
            yield Label("Your answer. It becomes a decision: the analysis applies it to the tasks it concerns, "
                        "and g types it into the agent that asked (not sent).")
            yield Input(value=self.current, placeholder="e.g. Use Postgres, not SQLite", id="ans_in")
            with Horizontal(id="ans_buttons"):
                yield Button("Cancel", id="cancel")
                yield Button("Save", id="save", variant="primary")

    def on_mount(self) -> None:
        self.query_one("#ans_in", Input).focus()

    def _save(self) -> None:
        text = self.query_one("#ans_in", Input).value.strip()
        if text:
            self.dismiss(text)

    def on_input_submitted(self, event: Input.Submitted) -> None:
        self._save()

    def on_button_pressed(self, event: Button.Pressed) -> None:
        if event.button.id == "save":
            self._save()
        else:
            self.dismiss(None)

    def action_cancel(self) -> None:
        self.dismiss(None)


class PriorityEditor(ModalScreen[dict | None]):
    """p: set or clear a task's priority. Dismisses {"value": int | None}, or None on cancel."""

    BINDINGS = [Binding("escape", "cancel", "Cancel")]
    DEFAULT_CSS = """
    PriorityEditor { align: center middle; }
    #prio_box { width: 96%; max-width: 80; height: auto; border: round $accent; padding: 1 2; background: $panel; }
    #prio_box Label { margin-top: 1; color: $text-muted; }
    #prio_err { color: $error; height: auto; }
    #prio_buttons { height: auto; margin-top: 1; align-horizontal: right; }
    #prio_buttons Button { margin-left: 2; }
    """

    def __init__(self, task: dict) -> None:
        super().__init__()
        self.task_ = task

    def compose(self) -> ComposeResult:
        cur = self.task_.get("priority")
        with Vertical(id="prio_box"):
            yield Static(f"Priority of {self.task_['id']}: {self.task_['title']}", classes="bold")
            yield Label("0 (P0) is the highest: drop everything, use it rarely. Then 1, 2, ... "
                        "Leave empty for no priority. The analysis sees it but never changes it.")
            yield Input(value="" if cur is None else str(cur), placeholder="e.g. 1", id="prio_in")
            yield Static("", id="prio_err")
            with Horizontal(id="prio_buttons"):
                yield Button("Cancel", id="cancel")
                yield Button("Save", id="save", variant="primary")

    def on_mount(self) -> None:
        self.query_one("#prio_in", Input).focus()

    def _save(self) -> None:
        text = self.query_one("#prio_in", Input).value.strip()
        if not text:
            self.dismiss({"value": None})
            return
        value = parse_priority(text)
        if value is None:
            self.query_one("#prio_err", Static).update("A whole number from 0 up (2 or P2).")
            return
        self.dismiss({"value": value})

    def on_input_submitted(self, event: Input.Submitted) -> None:
        self._save()

    def on_button_pressed(self, event: Button.Pressed) -> None:
        if event.button.id == "save":
            self._save()
        else:
            self.dismiss(None)

    def action_cancel(self) -> None:
        self.dismiss(None)


class Board(Copying, App):
    TITLE = "spook"
    AUTO_FOCUS = "#tree"
    CSS = """
    #status { height: auto; padding: 0 1; background: $boost; }
    /* Take what's left under the status line; otherwise the screen scrolls it out of view. */
    TabbedContent { height: 1fr; }
    #keys { dock: bottom; height: 1; padding: 0 1; background: $boost; color: $text-muted; }
    #help_box { padding: 0 1; }
    /* Pin the Help tab to the right end of the tab bar. */
    #--content-tab-tab_help { dock: right; }
    #tree, #agents { width: 50%; }
    #act_head { height: auto; padding: 0 1; color: $text-muted; border-bottom: solid $primary-darken-2; }
    #calls, #trash, #missions, #msgs { width: 50%; }
    #msg_box { width: 50%; border-left: solid $primary-darken-2; padding: 0 1; }
    .narrow #msgs { width: 100%; height: 50%; }
    .narrow #msg_box { width: 100%; height: 50%; border-left: none; border-top: solid $primary-darken-2; }
    #mission_box { width: 50%; border-left: solid $primary-darken-2; padding: 0 1; }
    .narrow #missions { width: 100%; height: 40%; }
    .narrow #mission_box { width: 100%; height: 60%; border-left: none; border-top: solid $primary-darken-2; }
    #trash_box { width: 50%; border-left: solid $primary-darken-2; padding: 0 1; }
    .narrow #trash { width: 100%; height: 55%; }
    .narrow #trash_box { width: 100%; height: 45%; border-left: none; border-top: solid $primary-darken-2; }
    #call_box { width: 50%; border-left: solid $primary-darken-2; padding: 0 1; }
    .narrow #calls { width: 100%; height: 60%; }
    .narrow #call_box { width: 100%; height: 40%; border-left: none; border-top: solid $primary-darken-2; }
    #chat_log { height: 1fr; padding: 0 1; }
    #chat_in { dock: bottom; }
    #detail_box, #agent_box { width: 50%; border-left: solid $primary-darken-2; padding: 0 1; }
    /* Docked in a narrow column: stack the list above the details. */
    .narrow .split { layout: vertical; }
    .narrow #tree, .narrow #agents { width: 100%; height: 55%; }
    .narrow #detail_box, .narrow #agent_box { width: 100%; height: 45%; border-left: none; border-top: solid $primary-darken-2; }
    /* v hides every split's detail pane; the list takes the whole tab. Last, so it wins over .narrow. */
    .nodetail #detail_box, .nodetail #agent_box, .nodetail #msg_box, .nodetail #call_box,
    .nodetail #trash_box, .nodetail #mission_box { display: none; }
    .nodetail #tree, .nodetail #agents, .nodetail #msgs, .nodetail #calls, .nodetail #trash,
    .nodetail #missions { width: 100%; height: 100%; }
    """
    NARROW_COLS = 110
    BINDINGS = [
        Binding("q,escape", "quit", "Close"),
        Binding("question_mark", "help", "Help"),
        Binding("r", "sync", "Re-analyze"),
        Binding("w", "agents", "Agents on Mission"),
        Binding("m", "missions", "Missions"),
        Binding("e", "mission_edit", "Edit Mission"),
        Binding("delete", "mission_delete", "Delete Mission"),
        Binding("g", "goto", "Jump to agent"),
        Binding("b", "branch", "Branch agent"),
        Binding("a", "assign", "Start agent"),
        Binding("c", "close_task", "Done"),
        Binding("n", "notes", "Notes"),
        Binding("p", "priority", "Priority"),
        Binding("number_sign", "tags", "Tags"),
        Binding("f", "tag_filter", "Filter"),
        Binding("slash", "search", "Search"),
        Binding("s", "cycle_sort", "Sort"),
        Binding("x", "hide_task", "Hide"),
        Binding("d", "toggle_hidden", "Show hidden"),
        Binding("o", "toggle_open_only", "Open only"),
        Binding("t", "trash_task", "Trash"),
        Binding("u", "restore_task", "Restore"),
        Binding("X", "delete_forever", "Delete forever"),
        Binding("ctrl+l", "chat_clear", "Clear chat"),
        Binding("v", "toggle_details", "Details"),
        Binding("z", "popout", "Pop out"),
        Binding("y", "copy_detail", "Copy detail"),
    ]
    HELP = [
        ("Everywhere", [
            ("?", "Help", "Open this tab; press again to go back."),
            ("q / esc", "Close", "Close the board (asks first). Analysis keeps running in the background."),
            ("v", "Details", "Show or hide the detail pane on every tab with one (Tasks, Agents, Messages, "
             "Activity, Trash, Missions). The list then takes the whole tab. Remembered across restarts."),
            ("z", "Pop out", "Open the detail for what's selected in a large window for reading: in herdr it covers "
             "the whole tab, otherwise the whole board. It stays current; esc or q closes it. Works with the detail "
             "pane hidden too."),
            ("y", "Copy", "Copy the detail for what's selected (as markdown) to the clipboard. Or drag over text in "
             "the detail or the pop-out: it's copied when you let go (ctrl+c copies it too)."),
            ("", "Confirms", "Keys that change something (c t u x X r g a q, Mission delete) ask first; n # p open an editor with Save and Cancel. Cancel "
             "has focus, so Enter alone does nothing; esc cancels. View keys (s d o v z y ? arrows, shift+arrows) don't ask."),
            ("r", "Re-analyze", "Re-read every agent on a Mission and rebuild the task graphs now (asks first: it costs model calls)."),
            ("m", "Missions", "Go to the Missions tab."),
            ("w", "Agents on Mission", "Choose which agents are on this Mission. An agent can be on "
             "several Missions."),
        ]),
        ("Missions", [
            ("enter", "Open", "Make the selected Mission current and show its tasks."),
            ("n", "New", "Create a Mission: name and scope."),
            ("e", "Edit", "Change the selected Mission's name or scope."),
            ("w", "Agents", "Choose the selected Mission's agents."),
            ("delete", "Delete", "Delete the selected Mission (asks first; its folder is kept under "
             "missions/_deleted for recovery). Agents and their summaries are unaffected."),
        ]),
        ("Tasks", [
            ("↑ ↓ / enter", "Move / fold", "Move through concerns, tasks and alerts; enter folds a group."),
            ("Unattended", "Group", "Open tasks nobody is on (no owner, or every owner's pane closed) and "
             "unchanged for 3 days sit in a collapsed 'Unattended' group at the bottom. a starts an agent on one."),
            ("s", "Sort", "Cycle how tasks are grouped: by concern; by status (blocked, unowned, "
             "in progress, waiting on dependencies, open, done, dropped); by priority (P0, P1, ..., then "
             "none); or as a dependency tree, "
             "each task with the tasks it depends on beneath it; or by your tags (a task with "
             "several tags shows under each, untagged ones last); or by owner agent (a task with "
             "several owners shows under each, unowned ones last); or by when tasks were added or last "
             "modified, newest first, in day groups. Except in those two, higher priorities come first "
             "within a group."),
            ("shift+↑ ↓", "Move group", "On a group header in the concern view: move the whole group up or "
             "down. The order is kept per Mission (the model never sees it); groups you haven't placed "
             "come after, by name (Phase 2 before Phase 10). shift+↑ twice on the top group resets it."),
            ("g", "Jump to agent", "Jump to the agent that owns the task. A dialog shows the prompt it would "
             "type, pointing the agent at the task's brief and notes it hasn't seen: Type prompt & jump, Just "
             "jump, or Cancel (focused; esc too). Typed, not sent; only when the agent is idle. On an unowned "
             "task, or one whose agent's pane closed, offers to start one."),
            ("a", "Start agent", "Start a new Claude agent for the task. Confirm first; the prompt is typed, not sent."),
            ("c", "Done / reopen", "Mark the task done by hand, or reopen a done task. Again to undo. Your call wins over the model."),
            ("c / t on an alert", "Dismiss", "Set the alert aside. It moves to 'Dismissed' under Alerts, and the "
             "model is told not to raise it again unless something new happens. u on a dismissed one restores it."),
            ("n on a question", "Answer", "Answer a question an agent asked you. It becomes a decision: the "
             "analysis applies it, briefs include it, and g on the question types it into the agent (not sent)."),
            ("c on a question", "Settle / reopen", "Settle a question without an answer (answered elsewhere, or "
             "moot). On a decision you made here: reopen it."),
            ("p", "Priority", "Set the task's priority: 0 (P0, highest: drop everything, rarely used), then "
             "1, 2, ... Empty clears it. P0 shows in red and is counted on the status line. Agents can "
             "set it too (`spook task update T3 --priority 1`). The analysis sees it but never changes it."),
            ("n", "Notes", "Add or delete notes on the task. The analysis uses them on the next "
             "rebuild, and agents working on the task get them (a, g)."),
            ("#", "Tags", "Add your own one-word tags to the task. Existing tags are suggested as you type "
             "(↓ to pick one); ↑ to the task's tags, then delete removes one. The analysis sees them as labels only."),
            ("f", "Filter", "Show only the tasks with one of your tags (or untagged ones). "
             "The status line shows the filter; f again to change or clear it."),
            ("x", "Hide", "Hide a completed task from the board (display only)."),
            ("d", "Show hidden", "Show or hide the tasks you hid."),
            ("/", "Search", "Filter the tasks as you type, keeping the tree: every word must appear in the task's "
             "id, title, detail, owners, concern, tags or status. Enter keeps the filter (the status line shows "
             "it); esc clears it. Combines with f, o and d."),
            ("o", "Open only", "Hide every done and dropped task; press again to show them. The status "
             "line says \"open only\" while they're hidden. Remembered across restarts."),
            ("t", "Trash", "Move any task to the Trash tab. The model is told not to recreate it."),
        ]),
        ("Messages", [
            ("↑ ↓", "Inspect", "Messages agents left for each other with `spook tell`. Waiting ones (✉) "
             "come first; delivered ones (✓) below them."),
            ("g", "Deliver", "Type the selected message, with anything else waiting for that agent, into its "
             "input box, after a confirm dialog showing the prompt. Not sent: review it there and press Enter. "
             "Only when the agent is idle. On a delivered message (✓), types it in again."),
            ("t", "Discard", "Drop the selected message without delivering it (or clear a delivered one)."),
            ("–", "Closed", "Spook's analysis closes waiting messages with nothing to act on (acknowledgements, "
             "thanks, news already on the board), with the reason. They're greyed with the history; g delivers "
             "one anyway."),
        ]),
        ("Agents", [
            ("g", "Jump to agent", "Jump to the selected agent's pane. A dialog shows the prompt it would type, "
             "pointing it at notes it hasn't seen on tasks it owns and messages other agents left for it "
             "(typed, not sent), or lets you just jump. ✉ shows how many messages are waiting."),
            ("b", "Branch to new Mission", "Move the selected agent out to a new Mission (name and scope). "
             "It takes the tasks it alone owns, and unowned tasks that depend on them, with your notes, tags, "
             "priorities, statuses, questions and decisions; ids stay the same. Tick shared tasks to bring "
             "them too. The agent leaves this Mission; the tasks go to this board's Trash, marked as branched."),
        ]),
        ("Chat", [
            ("type, enter", "Ask", "Ask about this Mission's board (tasks, alerts, agents' summaries, your notes). "
             "Ask it to check an agent's conversation for detail. Ask it to change the board too: tags, "
             "statuses, priorities, notes and dependencies change right away and stick like your own edits; "
             "trash asks you first. It can't message or type to agents."),
            ("ctrl+l", "Clear", "Clear this Mission's chat (asks first)."),
        ]),
        ("Activity", [
            ("↑ ↓", "Inspect", "Select a background analysis call to see its timing, size, cost and errors."),
        ]),
        ("Trash", [
            ("u", "Restore", "Put the task back on the board."),
            ("X", "Delete forever", "Remove it from the trash (asks first). The model is no longer told about it."),
        ]),
    ]

    def __init__(self) -> None:
        super().__init__()
        self.show_hidden = False
        self.tag_filter: str | None = None  # a tag, "" for untagged, or None for all
        self.search = ""  # / : words every shown task must contain
        self.graph: dict = {}
        self.records: dict[str, dict] = {}  # alias -> agent record
        self._sig = None
        self._agents_sig = None
        self._selected_key = None
        self._rebuilding = False
        self._concern_names: dict[str, str] = {}
        self.sort_mode = read_json(state_dir() / "board_prefs.json", {}).get("sort", "concern")
        self.open_only = read_json(state_dir() / "board_prefs.json", {}).get("open_only", False)
        if self.sort_mode not in SORT_MODES:
            self.sort_mode = "concern"

    def compose(self) -> ComposeResult:
        yield Static(id="status")
        with TabbedContent(initial="tab_tasks"):
            with TabPane("Missions", id="tab_missions"):
                with Horizontal(classes="split"):
                    yield DataTable(id="missions", cursor_type="row")
                    with VerticalScroll(id="mission_box"):
                        yield Markdown(id="mission_detail")
            with TabPane("Tasks", id="tab_tasks"):
                with Horizontal(classes="split"):
                    yield TaskTree("tasks", id="tree")
                    with VerticalScroll(id="detail_box"):
                        yield Markdown(id="detail")
            with TabPane("Messages", id="tab_messages"):
                with Horizontal(classes="split"):
                    yield DataTable(id="msgs", cursor_type="row")
                    with VerticalScroll(id="msg_box"):
                        yield Markdown(id="msg_detail")
            with TabPane("Agents", id="tab_agents"):
                with Horizontal(classes="split"):
                    yield DataTable(id="agents", cursor_type="row")
                    with VerticalScroll(id="agent_box"):
                        yield Markdown(id="agent_detail")
            with TabPane("Activity", id="tab_activity"):
                with Vertical():
                    yield Static(id="act_head")
                    with Horizontal(classes="split"):
                        yield DataTable(id="calls", cursor_type="row")
                        with VerticalScroll(id="call_box"):
                            yield Markdown(id="call_detail")
            with TabPane("Chat", id="tab_chat"):
                with Vertical():
                    with VerticalScroll(id="chat_log"):
                        yield Markdown(id="chat_md")
                    yield Input(placeholder="Ask about this Mission's board, e.g. are all items deployed to dev?  "
                                            "(enter: send · ctrl+l: clear)", id="chat_in")
            with TabPane("Trash", id="tab_trash"):
                with Horizontal(classes="split"):
                    yield DataTable(id="trash", cursor_type="row")
                    with VerticalScroll(id="trash_box"):
                        yield Markdown(id="trash_detail")
            with TabPane("Help", id="tab_help"):
                with VerticalScroll(id="help_box"):
                    yield Markdown(self._help_md(), id="help")
        yield Static(Text.assemble("Commands are in the ", ("Help", "bold"), " tab · press ", ("?", "bold orange1")), id="keys")

    def on_mount(self) -> None:
        tree = self.query_one(Tree)
        tree.show_root = False
        t = self.query_one("#agents", DataTable)
        t.add_columns("id", "workspace", "status", "phase", "about")
        self.query_one("#calls", DataTable).add_columns("", "started", "what", "model", "time", "cost")
        self.query_one("#trash", DataTable).add_columns("id", "status", "title", "trashed")
        self.query_one("#msgs", DataTable).add_columns("", "from", "to", "task", "left", "message")
        self.all_msgs: list[dict] = []
        self.query_one("#missions", DataTable).add_columns("", "Mission", "agents", "open", "alerts", "updated")
        self._missions_sig = None
        self.trash: dict = {}
        self.calls: list[dict] = []
        self.screen.set_class(self.size.width < self.NARROW_COLS, "narrow")
        self.screen.set_class(not read_json(state_dir() / "board_prefs.json", {}).get("details", True), "nodetail")
        self._ghost_ws = herdr.workspace_of(os.environ["HERDR_PANE_ID"]) if os.environ.get("HERDR_PANE_ID") else None
        missions.use_workspace(self._ghost_ws)  # This board shows its workspace's Mission.
        self._register_pane(True)
        self.poll()
        self.set_interval(1, self.poll)
        self._show_ghost()
        self.set_interval(herdr.BOARD_TOKEN_TTL_MS / 3000, self._show_ghost)
        tree.focus()

    def _show_ghost(self) -> None:
        """Keep the 👻 on this workspace in herdr's sidebar while the board is open."""
        if self._ghost_ws:
            herdr.mark_board(self._ghost_ws, True)

    def on_unmount(self) -> None:
        self._register_pane(False)
        ws = getattr(self, "_ghost_ws", None)
        # Another board may still be open in this workspace; it puts the ghost back
        # within a refresh.
        if ws:
            herdr.mark_board(ws, False)

    def _register_pane(self, on: bool) -> None:
        """Tell the worker which pane is the board so it never analyzes it as an agent."""
        pane = os.environ.get("HERDR_PANE_ID")
        if not pane:
            return
        p = state_dir() / "board_panes.json"
        panes = read_json(p, {})
        # Boards closed with the pane (not q) never unregister; drop ones whose process is gone.
        panes = {k: v for k, v in panes.items() if activity._alive(v.get("pid"))}
        if on:
            panes[pane] = {"size": [self.size.width, self.size.height], "pid": os.getpid()}
        else:
            panes.pop(pane, None)
        write_json(p, panes)

    def on_resize(self, event) -> None:
        self.screen.set_class(event.size.width < self.NARROW_COLS, "narrow")

    def _help_md(self) -> str:
        out = []
        for section, rows in self.HELP:
            out.append(f"## {section}")
            out += [f"- **`{key}`**: {name} — {desc}" for key, name, desc in rows]
            out.append("")
        return "\n".join(out)

    FOCUS_IN_TAB = {"tab_missions": "#missions", "tab_tasks": "#tree", "tab_agents": "#agents", "tab_activity": "#calls",
                    "tab_trash": "#trash", "tab_help": "#help_box",
                    "tab_messages": "#msgs", "tab_chat": "#chat_in"}

    def _switch_tab(self, tab: str) -> None:
        # Move focus into the new tab first: if focus stays on a widget in the old tab,
        # Textual follows it and switches straight back.
        self.set_focus(None)
        self.query_one(TabbedContent).active = tab
        self.query_one(self.FOCUS_IN_TAB[tab]).focus()

    def action_help(self) -> None:
        tc = self.query_one(TabbedContent)
        if tc.active == "tab_help":
            self._switch_tab(getattr(self, "_before_help", "tab_tasks"))
        else:
            self._before_help = tc.active
            self._switch_tab("tab_help")

    DETAIL_OF_TAB = {"tab_missions": "#mission_detail", "tab_tasks": "#detail", "tab_messages": "#msg_detail",
                     "tab_agents": "#agent_detail", "tab_activity": "#call_detail", "tab_trash": "#trash_detail",
                     "tab_help": "#help"}

    def action_popout(self) -> None:
        """z: show the detail pane bigger: a herdr overlay over the tab, or a full-screen modal."""
        wid = self.DETAIL_OF_TAB.get(self.query_one(TabbedContent).active)
        source = self.query_one(wid, Markdown).source if wid else ""
        if not source.strip():
            self.notify("Nothing to pop out here.")
            return
        self._popout = None
        if os.environ.get("HERDR_PANE_ID"):
            path = state_dir() / "popout" / f"{os.getpid()}.md"
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(source)
            try:
                herdr.sock("plugin.pane.open", {
                    # An overlay, not a popup: herdr popups get no mouse input, so no text selection.
                    "plugin_id": "spook", "entrypoint": "detail", "placement": "overlay",
                    "focus": True, "env": {"SPOOK_POPOUT": str(path)}})
                self._popout = {"wid": wid, "path": path, "source": source}
                return
            except Exception as e:
                path.unlink(missing_ok=True)
                self.notify(f"herdr overlay failed ({e}); showing it here.", severity="warning")
        modal = DetailModal(source)
        self._popout = {"wid": wid, "modal": modal, "source": source}
        self.push_screen(modal, lambda _: setattr(self, "_popout", None))

    def action_copy_detail(self) -> None:
        """y: copy the detail pane's text (markdown) for what's selected."""
        wid = self.DETAIL_OF_TAB.get(self.query_one(TabbedContent).active)
        source = self.query_one(wid, Markdown).source if wid else ""
        if source.strip():
            self.copy_to_clipboard(source)
        else:
            self.notify("Nothing to copy here.")

    def _sync_popout(self) -> None:
        """Keep an open popout current as the board's detail changes (e.g. a rebuild lands)."""
        po = getattr(self, "_popout", None)
        if not po:
            return
        if "path" in po and not po["path"].exists():  # The reader closed.
            self._popout = None
            return
        source = self.query_one(po["wid"], Markdown).source
        if source == po["source"] or not source.strip():
            return
        po["source"] = source
        if "path" in po:
            po["path"].write_text(source)
        else:
            po["modal"].show(source)

    # ---------------------------------------------------------------- data

    @staticmethod
    def _mtimes(files):
        return tuple((str(f), f.stat().st_mtime if f.exists() else 0) for f in files)

    def poll(self) -> None:
        self._sync_popout()
        d = state_dir()
        mid = missions.active()
        if mid != getattr(self, "_mission", None):  # Switched Missions: start fresh.
            self._mission = mid
            self._sig = self._agents_sig = None
            self._selected_key = None
            self.show_hidden = False
            self.tag_filter = None  # Tags are per Mission.
            self.search = ""
            self._render_chat()
        md = missions.mission_dir(mid)
        # Agent files change constantly during analysis; only redraw the tree when the graph does.
        agents_sig = self._mtimes([md / "agents.json", md / "messages.json", *sorted((d / "agents").glob("*.json"))])
        if agents_sig != self._agents_sig:
            self._agents_sig = agents_sig
            self.records = {r["alias"]: r for r in mission_records(mid)}
            self.problems = summary_problems(mid)
            self.inbox = messages.pending()
            self._render_agents()
        sig = self._mtimes([d / "missions.json", md / "graph.json", md / "agents.json", md / "trash.json",
                            md / "status_overrides.json", md / "task_notes.json", md / "hidden_tasks.json",
                            md / "added_tasks.json", md / "task_edits.json",
                            md / "task_tags.json", md / "messages.json", md / "takeovers.json",
                            md / "dismissed_alerts.json", md / "concern_order.json", md / "answers.json"])
        if sig != self._sig:
            self._sig = sig
            self.graph = read_json(md / "graph.json", {})
            self.overrides = load_overrides()
            self.added = load_added()
            self.edits = load_edits()
            self.task_times = load_task_times()
            self.takeovers = load_takeovers()
            self.dismissed = load_dismissed()
            self.answers = questions.load()
            self.task_tags = tags.load()
            self.all_msgs = messages.load()
            self.inbox = [m for m in self.all_msgs if messages.waiting(m)]
            self.task_notes = notes.load()
            self.trash = load_trash()
            self._render_tree()
            self._render_trash()
            self._render_messages()
        all_m = list(missions.all_missions())
        msig = self._mtimes([d / "missions.json"] + [state_dir() / "missions" / m / f
                                                     for m in all_m for f in ("graph.json", "agents.json")])
        if msig != self._missions_sig:
            self._missions_sig = msig
            self._render_missions()
        status = read_json(state_dir() / "status.json", {})
        self.calls, self.syncs = activity.load()
        self._render_status(status)
        self._render_activity(status)

    def _render_status(self, s: dict) -> None:
        g = self.graph
        n_t = len([x for x in g.get("tasks", []) if x["status"] not in ("done", "dropped")])
        n_done = len([x for x in g.get("tasks", []) if x["status"] == "done"])
        n_a = len(g.get("alerts", []))
        name = missions.info()["name"]
        n_closed = len([r for r in self.records.values() if r.get("gone")])
        sess = session_name()
        left = Text.assemble((f"[{sess}] " if sess != "default" else "", "bold magenta"),
                             (name, "bold"), f" · {len(self.records) - n_closed} agents"
                             + (f" ({n_closed} closed)" if n_closed else "")
                             + f" · {n_t} open · {n_done} done · {n_a} alerts")
        n_p0 = len([x for x in g.get("tasks", []) if x.get("priority") == 0
                    and x["status"] not in ("done", "dropped") and not x.get("departed")])
        if n_p0:
            left.append(" · ")
            left.append(f" {n_p0} P0 ", style="bold white on red")
        n_q = len(questions.open_questions({"questions": self._questions()}))
        if n_q:
            left.append(" · ")
            left.append(f"{n_q} question{'s' * (n_q > 1)} for you", style="bold cyan")
        n_bad = len(getattr(self, "problems", {}))
        if n_bad:
            left.append(f" · {n_bad} agent{'s' * (n_bad > 1)} without a summary", style="bold red")
        if self.sort_mode != "concern":
            left.append(f" · by {self.sort_mode}")
        if self.open_only:
            left.append(" · open only", style="bold cyan")
        if self.search.strip():
            left.append(f" · matching \"{self.search.strip()}\"", style="bold yellow")
        if self.tag_filter is not None:
            left.append(f" · only {'#' + self.tag_filter if self.tag_filter else 'untagged'}", style="bold orchid")
        if not missions.members():
            left = Text.assemble((f"[{sess}] " if sess != "default" else "", "bold magenta"),
                                 (name, "bold"), " · no agents yet: press w to add some")
        running = [c for c in self.calls if c["state"] == "running"]
        queued = read_json(state_dir() / "queue.json", [])
        if running:
            c = running[0]
            spin = SPIN[int(time.time() * 4) % len(SPIN)]
            act = Text.assemble((f"{spin} {c['label']}", "bold cyan"), f" · {_dur(time.time() - c['ts'])}")
            if queued:
                act.append(f" · {len(queued)} queued", style="yellow")
        elif s.get("running"):
            act = Text(f"{SPIN[int(time.time() * 4) % len(SPIN)]} {s.get('phase', 'working')}", style="cyan")
        elif s.get("phase") == "error":
            act = Text(f"✗ last run failed: {s.get('error', '')[:100]}  (see Activity)", style="red")
        else:
            act = Text(f"idle · graph updated {_ago(g.get('updated_at'))}", style="grey62")
        self.query_one("#status", Static).update(Text.assemble(left, "\n", act))

    def _render_activity(self, s: dict) -> None:
        queued = read_json(state_dir() / "queue.json", [])
        q = ", ".join("all agents" if x == "*" else f"turn ended in {x}" for x in queued) or "empty"
        worker = (f"running since {_ago(s.get('started_at'))}" if s.get("running")
                  else f"idle · last run {_ago(s.get('last_run'))}")
        spent = sum(c.get("cost") or 0 for c in self.calls if c["ts"] > time.time() - 86400)
        n_day = len([c for c in self.calls if c["ts"] > time.time() - 86400])
        self.query_one("#act_head", Static).update(
            f"Worker: {worker}\nQueue: {q}\nLast 24h: {n_day} calls · ${spent:.2f} at API rates"
        )
        table = self.query_one("#calls", DataTable)
        keep = table.cursor_row
        table.clear()
        icons = {"running": ("⟳", "cyan"), "done": ("✓", "green"), "error": ("✗", "red"), "lost": ("?", "yellow")}
        for c in self.calls[:200]:
            icon, color = icons.get(c["state"], ("?", "white"))
            elapsed = (time.time() - c["ts"]) if c["state"] == "running" else (c.get("duration_ms") or 0) / 1000
            table.add_row(
                Text(icon, style=color),
                time.strftime("%H:%M:%S", time.localtime(c["ts"])),
                c.get("label", ""),
                c.get("model", ""),
                _dur(elapsed),
                f"${c['cost']:.3f}" if c.get("cost") else "",
                key=c["id"],
            )
        if table.row_count:
            table.move_cursor(row=min(keep, table.row_count - 1))

    def on_data_table_row_highlighted_calls(self, row_key) -> None:
        c = next((c for c in self.calls if c["id"] == row_key), None)
        md = self.query_one("#call_detail", Markdown)
        if not c:
            md.update("")
            return
        lines = [
            f"## {c.get('label')}",
            f"**State**: {c['state']}  ·  **Model**: {c.get('model')}",
            "",
            f"**Started**: {time.strftime('%Y-%m-%d %H:%M:%S', time.localtime(c['ts']))}",
            "",
            f"**Sent**: {c.get('chars', 0):,} characters (about {c.get('chars', 0) // 4:,} tokens)",
        ]
        if c.get("duration_ms"):
            lines += ["", f"**Took**: {_dur(c['duration_ms'] / 1000)}"]
        if c.get("tokens_in") or c.get("tokens_out"):
            lines += ["", f"**Tokens**: {c.get('tokens_in') or 0:,} in, {c.get('tokens_out') or 0:,} out"]
        if c.get("cost"):
            lines += ["", f"**Cost at API rates**: ${c['cost']:.4f}"]
        if c.get("error"):
            lines += ["", "### Error", "```", c["error"], "```"]
        if c.get("changes"):
            lines += ["", "### Board changes", *[f"- {x}" for x in c["changes"]]]
        if c["state"] == "lost":
            lines += ["", "_The worker stopped before this call finished (process gone)._"]
        md.update("\n".join(lines))

    def _owner_label(self, alias: str) -> str:
        r = self.records.get(alias)
        return f"{alias} ({r['workspace']})" if r else alias

    def _task_label(self, t: dict, by_id: dict) -> Text:
        icon, color = self._icon(t, by_id)
        finished = t["status"] in ("done", "dropped")
        title_style = "grey62" if finished else ""
        if t["id"] in self.hidden:
            title_style = "grey42 italic"
        txt = Text.assemble((f"{icon} ", f"bold {color}"), (f"{t['id']} ", "bold"))
        if isinstance(t.get("priority"), int):
            badge, style = _prio_badge(t["priority"])
            txt.append(badge, style="grey50" if finished else style)
            txt.append(" ")
        txt.append(t["title"], style=title_style)
        if t.get("projects"):
            txt.append(f"  · {', '.join(t['projects'])}", style="grey62")
        if self.sort_mode != "concern":
            c = self._concern_names.get(t.get("concern_id"))
            if c:
                txt.append(f"  ◆ {c}", style="grey50")
        waiting = [d for d in t.get("depends_on", []) if by_id.get(d, {}).get("status") not in ("done", "dropped")]
        if waiting:
            txt.append(f"  ← {', '.join(waiting)}", style="yellow")
        if not t.get("owners") and not finished:
            txt.append("  unowned", style="magenta")
        if t["id"] in self.hidden:
            txt.append("  hidden", style="grey42")
        ov = getattr(self, "overrides", {}).get(t["id"])
        if ov:
            txt.append(f"  ({ov.get('by') or 'you'})", style="grey50 italic")
        for tg in getattr(self, "task_tags", {}).get(t["id"], []):
            txt.append(f"  #{tg}", style="orchid")
        n = len(getattr(self, "task_notes", {}).get(t["id"], []))
        if n:
            txt.append(f"  ✎{n}", style="khaki1")
        m = len([x for x in getattr(self, "inbox", []) if x.get("task") == t["id"]])
        if m:
            txt.append(f"  ✉{m}", style="bold sky_blue1")
        return txt

    def _render_tree(self) -> None:
        tree = self.query_one(Tree)
        keep = self._current_key()
        # Where the view was, so a rebuild doesn't jump: clear() resets the scroll.
        view = (tree.scroll_y, tree.cursor_line)
        self._rebuilding = True  # Ignore the highlight events clear() and rebuild fire.
        tree.clear()
        g = self.graph
        # Hiding only applies while a task is finished; if it reopens, it shows again.
        tasks = [
            t for t in g.get("tasks", [])
            if self.show_hidden or t["id"] not in self.hidden or t["status"] not in ("done", "dropped")
        ]
        if self.open_only:
            tasks = [t for t in tasks if t["status"] not in ("done", "dropped")]
        if self.search.strip():
            tasks = self._search(tasks)
        by_id = {t["id"]: t for t in g.get("tasks", [])}
        alerts = list(enumerate(g.get("alerts", [])))
        if self.tag_filter is not None:
            tt = getattr(self, "task_tags", {})
            tasks = [t for t in tasks if (self.tag_filter in tt.get(t["id"], []) if self.tag_filter
                                          else not tt.get(t["id"]))]
        if self.tag_filter is not None or self.search.strip():
            shown = {t["id"] for t in tasks}
            alerts = [(i, a) for i, a in alerts if shown & set(a.get("task_ids", []))]

        dismissed = getattr(self, "dismissed", {})
        if alerts or dismissed:
            an = tree.root.add(Text(f"Alerts ({len(alerts)})", style="bold yellow"), data=("alerts", None), expand=True)
            order = {"critical": 0, "warn": 1, "info": 2}
            for i, a in sorted(alerts, key=lambda x: order.get(x[1]["severity"], 3)):
                icon, style = SEV.get(a["severity"], ("?", ""))
                an.add_leaf(Text.assemble((f"{icon} ", style), a["text"]), data=("alert", i))
            if dismissed:
                dn = an.add(Text(f"Dismissed ({len(dismissed)})", style="grey50 italic"), data=("dismissed", None))
                for aid, e in sorted(dismissed.items(), key=lambda kv: -kv[1]["at"]):
                    dn.add_leaf(Text(f"✕ {e['alert']['text']}", style="grey50"), data=("dalert", aid))

        self._render_questions(tree, tasks)

        concerns = {c["id"]: c for c in g.get("concerns", [])}
        departed = [t for t in tasks if t.get("departed")]
        unattended = [t for t in tasks if not t.get("departed") and self._unattended(t)]
        tasks = [t for t in tasks if not t.get("departed") and not self._unattended(t)]
        self._concern_names = {k: c["name"] for k, c in concerns.items()}
        if self.sort_mode == "status":
            self._render_by_status(tree, tasks, by_id)
        elif self.sort_mode == "priority":
            self._render_by_priority(tree, tasks, by_id)
        elif self.sort_mode == "dependencies":
            self._render_by_dependencies(tree, tasks, by_id)
        elif self.sort_mode == "tags":
            self._render_by_tags(tree, tasks, by_id)
        elif self.sort_mode == "owner":
            self._render_by_owner(tree, tasks, by_id)
        elif self.sort_mode in ("added", "modified"):
            self._render_by_time(tree, tasks, by_id, self.sort_mode)
        else:
            self._render_by_concern(tree, tasks, by_id, concerns)

        if unattended:
            node = tree.root.add(Text(f"Unattended ({len(unattended)})", style="grey62 italic"),
                                 data=("concern", "_unattended"), expand=False)
            for t in sorted(unattended, key=lambda t: _task_num(t["id"])):
                lbl = self._task_label(t, by_id)
                lbl.stylize("grey62")
                node.add_leaf(lbl, data=("task", t["id"]))
        if departed:
            node = tree.root.add(Text("Agents removed from this Mission", style="grey50 italic"),
                                 data=("concern", "_departed"), expand=True)
            for t in departed:
                lbl = self._task_label(t, by_id)
                lbl.stylize("grey50")
                node.add_leaf(lbl, data=("task", t["id"]))
        if not tasks and self.tag_filter is not None:
            tree.root.add_leaf(Text(f"No tasks {'tagged #' + self.tag_filter if self.tag_filter else 'untagged'}. "
                                    "Press f to change the filter.", style="italic"))
        elif not tasks and self.search.strip():
            tree.root.add_leaf(Text(f"No tasks match \"{self.search.strip()}\". / to change it, esc there to clear.",
                                    style="italic"))
        elif not tasks and not alerts and not departed and not unattended:
            tree.root.add_leaf(Text("Nothing yet. Add agents with w; analysis runs when they finish a turn.", style="italic"))
        if not self.search.strip():  # While searching, every group with a match stays open.
            self._apply_open_state(tree.root)
        self.call_after_refresh(self._finish_rebuild, keep, view)

    # The branches the user opened or closed, per Mission, kept across rebuilds and restarts.
    @staticmethod
    def _node_key(data) -> str | None:
        return f"{data[0]}:{data[1] if data[1] is not None else ''}" if data else None

    def _open_state(self) -> dict:
        prefs = read_json(state_dir() / "board_prefs.json", {})
        return prefs.get("tree_open", {}).get(missions.active(), {})

    def _apply_open_state(self, root) -> None:
        state = self._open_state()
        if not state:
            return

        def walk(node):
            for child in node.children:
                want = state.get(self._node_key(child.data))
                if want is not None and child.allow_expand and want != child.is_expanded:
                    child.expand() if want else child.collapse()
                walk(child)
        walk(root)

    def _remember_open(self, node) -> None:
        key = self._node_key(node.data)
        if not key:
            return
        p = state_dir() / "board_prefs.json"
        prefs = read_json(p, {})
        mid = missions.active()
        state = prefs.setdefault("tree_open", {}).setdefault(mid, {})
        if state.get(key) != node.is_expanded:
            state[key] = node.is_expanded
            write_json(p, prefs)

    def on_tree_node_expanded(self, event: Tree.NodeExpanded) -> None:
        self._remember_open(event.node)

    def on_tree_node_collapsed(self, event: Tree.NodeCollapsed) -> None:
        self._remember_open(event.node)

    def _render_by_concern(self, tree, tasks, by_id, concerns) -> None:
        groups: dict[str, list] = {}
        for t in tasks:
            groups.setdefault(t.get("concern_id") if t.get("concern_id") in concerns else "_", []).append(t)
        for c in self._ordered_concerns(concerns) + ([{"id": "_", "name": "Other", "crosscutting": False}] if "_" in groups else []):
            items = groups.get(c["id"], [])
            if not items:
                continue
            label = Text.assemble(("◆ ", "cyan" if c.get("crosscutting") else "grey62"), (c["name"], "bold"))
            if c.get("crosscutting"):
                label.append("  crosscutting", style="cyan italic")
            node = tree.root.add(label, data=("concern", c["id"]), expand=True)
            for t in sorted(items, key=lambda t: (_prio(t), list(ICON).index(self._status_group(t, by_id)), _task_num(t["id"]))):
                node.add_leaf(self._task_label(t, by_id), data=("task", t["id"]))

    def _ordered_concerns(self, concerns: dict) -> list[dict]:
        """Concerns in the order you set (concern_order.json, matched by id, then by name);
        the rest after them, by name with numbers compared as numbers."""
        saved = read_json(missions.mission_dir() / "concern_order.json", [])
        by_name = {c["name"]: c for c in concerns.values()}
        out, seen = [], set()
        for e in saved:
            c = concerns.get(e.get("id")) or by_name.get(e.get("name"))
            if c and c["id"] not in seen:
                out.append(c)
                seen.add(c["id"])
        rest = sorted((c for c in concerns.values() if c["id"] not in seen), key=lambda c: _natural(c["name"]))
        return out + rest

    def move_group(self, step: int) -> bool:
        """shift+up/down on a group header in the concern view: move the group one place
        among the visible groups. Returns False when it doesn't apply (the tree then moves
        the cursor as usual). On the top group, shift+up twice resets the order."""
        tree = self.query_one(Tree)
        node = tree.cursor_node
        if self.sort_mode != "concern" or not node or not node.data or node.data[0] != "concern" \
                or node.data[1] in ("_", "_departed", "_unattended"):
            return False
        cid = node.data[1]
        concerns = {c["id"]: c for c in self.graph.get("concerns", [])}
        visible = [n.data[1] for n in tree.root.children
                   if n.data and n.data[0] == "concern" and n.data[1] in concerns]
        i = visible.index(cid)
        j = i + step
        path = missions.mission_dir() / "concern_order.json"
        if j < 0:
            if time.time() - getattr(self, "_reset_armed", 0) < 3:
                path.unlink(missing_ok=True)
                self._reset_armed = 0
                self._render_tree()
                self.notify("Group order reset: by name")
            else:
                self._reset_armed = time.time()
                self.notify("Already the first group. shift+↑ again resets the group order.")
            return True
        if j >= len(visible):
            return True
        full = [c["id"] for c in self._ordered_concerns(concerns)]
        full.remove(cid)
        k = full.index(visible[j])
        full.insert(k if step < 0 else k + 1, cid)
        write_json(path, [{"id": x, "name": concerns[x]["name"]} for x in full])
        self._render_tree()
        return True

    def _icon(self, t: dict, by_id: dict) -> tuple[str, str]:
        return ICON.get(self._status_group(t, by_id), ("?", "white"))

    @staticmethod
    def _status_group(t: dict, by_id: dict) -> str:
        st = t["status"]
        if st in ("blocked", "done", "dropped"):
            return st
        if not t.get("owners"):
            return "unowned"
        if st == "in_progress":
            return "in_progress"
        if any(by_id.get(d, {}).get("status") not in ("done", "dropped") for d in t.get("depends_on", [])):
            return "waiting"
        return "open"

    def _render_by_status(self, tree, tasks, by_id) -> None:
        groups: dict[str, list] = {}
        for t in tasks:
            groups.setdefault(self._status_group(t, by_id), []).append(t)
        for gid, name, color in STATUS_GROUPS:
            items = groups.get(gid, [])
            if not items:
                continue
            label = Text.assemble((f"{name} ", f"bold {color}"), (f"({len(items)})", "grey62"))
            node = tree.root.add(label, data=("status", gid), expand=True)
            for t in sorted(items, key=lambda t: (_prio(t), _task_num(t["id"]))):
                node.add_leaf(self._task_label(t, by_id), data=("task", t["id"]))

    def _render_by_priority(self, tree, tasks, by_id) -> None:
        """One group per priority, P0 first; tasks without one last."""
        groups: dict[int | None, list] = {}
        for t in tasks:
            groups.setdefault(t["priority"] if isinstance(t.get("priority"), int) else None, []).append(t)
        for p in sorted(x for x in groups if x is not None) + ([None] if None in groups else []):
            items = groups[p]
            if p is None:
                label = Text("No priority ", style="bold grey62")
            else:
                badge, style = _prio_badge(p)
                label = Text(badge, style=style if p < 2 else "bold")
                label.append(" ")
            label.append(f"({len(items)})", style="grey62")
            node = tree.root.add(label, data=("priority", "" if p is None else str(p)), expand=True)
            for t in sorted(items, key=lambda t: (list(ICON).index(self._status_group(t, by_id)), _task_num(t["id"]))):
                node.add_leaf(self._task_label(t, by_id), data=("task", t["id"]))

    WHEN_BUCKETS = [("today", "Today"), ("yesterday", "Yesterday"), ("week", "Earlier this week"),
                    ("earlier", "Earlier"), ("untracked", "Before spook tracked it")]

    @staticmethod
    def _when_bucket(ts: float | None) -> str:
        if ts is None:
            return "untracked"
        day = time.localtime(ts)
        today = time.localtime()
        start = time.mktime((today.tm_year, today.tm_mon, today.tm_mday, 0, 0, 0, 0, 0, -1))
        if ts >= start:
            return "today"
        if ts >= start - 86400:
            return "yesterday"
        return "week" if ts >= start - 6 * 86400 else "earlier"

    def _task_when(self, tid: str, field: str) -> float | None:
        return getattr(self, "task_times", {}).get(tid, {}).get(field)

    def _render_by_time(self, tree, tasks, by_id, field: str) -> None:
        """Newest first, in day groups. field: "added" or "modified"."""
        groups: dict[str, list] = {}
        for t in tasks:
            groups.setdefault(self._when_bucket(self._task_when(t["id"], field)), []).append(t)
        for gid, name in self.WHEN_BUCKETS:
            items = groups.get(gid)
            if not items:
                continue
            label = Text(f"{name} ", style="bold")
            label.append(f"({len(items)})", style="grey62")
            node = tree.root.add(label, data=("when", f"{field}:{gid}"), expand=True)
            for t in sorted(items, key=lambda t: (-(self._task_when(t["id"], field) or 0), -_task_num(t["id"])[0])):
                lbl = self._task_label(t, by_id)
                ts = self._task_when(t["id"], field)
                if ts:
                    lbl.append(f"  {_ago(ts)}", style="grey50")
                node.add_leaf(lbl, data=("task", t["id"]))

    def _render_by_dependencies(self, tree, tasks, by_id) -> None:
        """Each task with the tasks it depends on nested beneath it (like a package
        dependency tree). Roots are tasks nothing on the board depends on. A task
        needed by several others is expanded once; later mentions point back to it."""
        visible = {t["id"]: t for t in tasks}
        deps = {tid: [d for d in t.get("depends_on", []) if d in visible and d != tid] for tid, t in visible.items()}
        needed = {d for ds in deps.values() for d in ds}
        order = lambda tid: (_prio(visible[tid]), list(ICON).index(self._status_group(visible[tid], by_id)), _task_num(tid))
        shown: set[str] = set()

        def add(parent, tid, path):
            t = visible[tid]
            label = self._task_label(t, by_id)
            if tid in path:
                label.append("  ↺ cycle", style="red")
                parent.add_leaf(label, data=("task", tid))
                return
            if tid in shown and deps[tid]:
                label.append("  ↑ expanded above", style="grey50 italic")
                parent.add_leaf(label, data=("task", tid))
                return
            shown.add(tid)
            if not deps[tid]:
                parent.add_leaf(label, data=("task", tid))
                return
            node = parent.add(label, data=("task", tid), expand=True)
            for d in sorted(deps[tid], key=order):
                add(node, d, path | {tid})

        roots = [tid for tid in visible if deps[tid] and tid not in needed]
        for tid in sorted(roots, key=order):
            add(tree.root, tid, set())
        # Tasks only reachable through a cycle have no root; start from them directly.
        for tid in sorted(visible, key=order):
            if deps[tid] and tid not in shown:
                add(tree.root, tid, set())
        alone = [tid for tid in visible if not deps[tid] and tid not in needed]
        if alone:
            node = tree.root.add(Text.assemble(("No dependencies ", "bold grey62"), (f"({len(alone)})", "grey62")),
                                 data=("deps", "alone"), expand=True)
            for tid in sorted(alone, key=order):
                node.add_leaf(self._task_label(visible[tid], by_id), data=("task", tid))

    def _render_by_tags(self, tree, tasks, by_id) -> None:
        """One group per tag, alphabetical; a task with several tags is under each."""
        task_tags = getattr(self, "task_tags", {})
        groups: dict[str, list] = {}
        for t in tasks:
            for tg in task_tags.get(t["id"]) or [None]:
                groups.setdefault(tg, []).append(t)
        order = lambda t: (_prio(t), list(ICON).index(self._status_group(t, by_id)), _task_num(t["id"]))
        names = sorted((g for g in groups if g), key=str.lower) + ([None] if None in groups else [])
        for tg in names:
            items = groups[tg]
            label = Text.assemble((f"#{tg} " if tg else "Untagged ", "bold orchid" if tg else "bold grey62"),
                                  (f"({len(items)})", "grey62"))
            node = tree.root.add(label, data=("tag", tg or ""), expand=True)
            for t in sorted(items, key=order):
                node.add_leaf(self._task_label(t, by_id), data=("task", t["id"]))

    def _render_by_owner(self, tree, tasks, by_id) -> None:
        """One group per owner agent, in id order; a task with several owners is under each."""
        groups: dict[str, list] = {}
        for t in tasks:
            for o in t.get("owners") or [None]:
                groups.setdefault(o, []).append(t)
        order = lambda t: (_prio(t), list(ICON).index(self._status_group(t, by_id)), _task_num(t["id"]))
        names = sorted((o for o in groups if o), key=_task_num) + ([None] if None in groups else [])
        for o in names:
            items = groups[o]
            if o:
                r = self.records.get(o)
                label = Text.assemble((f"{o} ", "bold cyan"))
                if r:
                    label.append(f"{r.get('workspace', '')} · {(r.get('record') or {}).get('title', '')} ", style="grey62")
                    if r.get("gone"):
                        label.append("closed ", style="grey50 italic")
                else:
                    label.append("not on this Mission ", style="grey50 italic")
            else:
                label = Text("Unowned ", style="bold magenta")
            label.append(f"({len(items)})", style="grey62")
            node = tree.root.add(label, data=("owner", o or ""), expand=True)
            for t in sorted(items, key=order):
                node.add_leaf(self._task_label(t, by_id), data=("task", t["id"]))

    def action_toggle_details(self) -> None:
        if self.query_one(TabbedContent).active in ("tab_chat", "tab_help"):
            return
        show = self.screen.has_class("nodetail")
        self.screen.set_class(not show, "nodetail")
        p = state_dir() / "board_prefs.json"
        write_json(p, {**read_json(p, {}), "details": show})
        # Don't leave focus on a pane that just disappeared.
        tab = self.query_one(TabbedContent).active
        if not show and self.focused is not None and self.focused.id and self.focused.id.endswith("_box"):
            self.query_one(self.FOCUS_IN_TAB[tab]).focus()

    def action_cycle_sort(self) -> None:
        if self.query_one(TabbedContent).active != "tab_tasks":
            return
        i = SORT_MODES.index(self.sort_mode)
        self.sort_mode = SORT_MODES[(i + 1) % len(SORT_MODES)]
        p = state_dir() / "board_prefs.json"
        write_json(p, {**read_json(p, {}), "sort": self.sort_mode})
        self.notify(f"Tasks sorted by {self.sort_mode}")
        self._render_tree()

    def _finish_rebuild(self, key, view=None) -> None:
        tree = self.query_one(Tree)
        if view:  # Put the view back where it was before moving the cursor (which scrolls only if needed).
            tree.scroll_to(y=view[0], animate=False, immediate=True)

        def walk(node):
            for child in node.children:
                if child.data == key:
                    return child
                found = walk(child)
                if found:
                    return found
            return None

        node = walk(tree.root) if key else None
        while node is not None and node._line == -1 and node.parent is not None:  # Inside a closed branch.
            node = node.parent if node.parent is not tree.root else None
        if node is not None:
            tree.move_cursor(node)
        elif view and view[1] >= 0 and tree.last_line >= 0:  # It's gone: stay on the same line.
            tree.move_cursor(tree.get_node_at_line(min(view[1], tree.last_line)))
        self._rebuilding = False
        self._selected_key = tree.cursor_node.data if tree.cursor_node else None
        self._show_detail(self._selected_key)

    def _current_key(self):
        """What the tree cursor is on right now (the widget is the source of truth)."""
        tree = self.query_one(Tree)
        if tree.cursor_node is not None and tree.cursor_node.data:
            return tree.cursor_node.data
        return self._selected_key

    def _render_agents(self) -> None:
        table = self.query_one("#agents", DataTable)
        keep = table.cursor_row
        table.clear()
        # Open agents first; closed ones (pane gone) after them, greyed out.
        for alias, r in sorted(self.records.items(), key=lambda kv: (bool(kv[1].get("gone")), int(kv[0][1:]))):
            rec = r["record"]
            n = len([m for m in getattr(self, "inbox", []) if m["to"] == alias])
            dim = "grey50" if r.get("gone") else ""
            table.add_row(Text.assemble((alias, dim), (f" ✉{n}", "bold sky_blue1") if n else ""),
                          Text(r["workspace"] + (f" ({r['agent_kind']})" if r.get("agent_kind") not in (None, "claude")
                                                 else ""), style=dim),
                          Text("closed", style="grey50 italic") if r.get("gone") else (r.get("agent_status") or "?"),
                          Text("no summary", style="bold red") if alias in getattr(self, "problems", {})
                          else Text(rec.get("phase", ""), style=dim), Text(rec.get("title", ""), style=dim), key=alias)
        if table.row_count:
            table.move_cursor(row=min(keep, table.row_count - 1))

    def _unattended(self, t: dict) -> bool:
        """Open, nobody on it (no owner, or every owner's pane closed), unchanged for days."""
        if t.get("status") in ("done", "dropped"):
            return False
        if any(o in self.records and not self.records[o].get("gone") for o in t.get("owners", [])):
            return False
        tm = getattr(self, "task_times", {}).get(t["id"]) or {}
        when = tm.get("modified") or tm.get("added")
        return not when or time.time() - when >= UNATTENDED_DAYS * 86400

    def _render_questions(self, tree, shown_tasks: list[dict]) -> None:
        """Questions agents asked you (blocking first), and your decisions, collapsed."""
        qs = self._questions()
        if self.tag_filter is not None or self.search.strip():
            shown = {t["id"] for t in shown_tasks}
            words = self.search.lower().split()
            qs = [q for q in qs if shown & set(q.get("task_ids", []))
                  or (words and all(w in (q.get("text", "") + " " + q.get("answer", "")).lower() for w in words))]
        open_ = sorted(questions.open_questions({"questions": qs}),
                       key=lambda q: (not q.get("blocking"), _task_num(q.get("id", "Q0"))))
        decided = questions.decisions({"questions": qs})
        if not open_ and not decided:
            return
        qn = tree.root.add(Text(f"Questions for you ({len(open_)})", style="bold cyan"), data=("questions", None),
                           expand=True)
        for q in open_:
            who = ", ".join(q.get("asked_by", []))
            qn.add_leaf(Text.assemble(("? ", "bold cyan" if q.get("blocking") else "cyan"), (f"{q['id']} ", "bold"),
                                      q.get("text", ""), (f"  · {who}" if who else "", "grey50")),
                        data=("question", q["id"]))
        if decided:
            dn = qn.add(Text(f"Decisions ({len(decided)})", style="grey50 italic"), data=("decisions", None))
            for q in decided:
                ans = "settled" if q.get("settled") and not q.get("answer") else q.get("answer", "")
                dn.add_leaf(Text.assemble(("✓ ", "green"), (f"{q['id']} ", "grey50"), (q.get("text", ""), "grey62"),
                                          (f"  → {ans}", "")), data=("decision", q["id"]))

    def _questions(self) -> list[dict]:
        """The graph's questions with board answers (and reopens) applied right away, so the
        board doesn't wait for the rebuild they trigger."""
        board = getattr(self, "answers", {})
        out = []
        for q in self.graph.get("questions", []):
            a = board.get(q.get("id"))
            if a:
                q = {**q, "status": "answered", "answer": a.get("answer", ""), "answered_on": "board",
                     "answered_at": a["at"], "settled": bool(a.get("settled"))}
            elif q.get("answered_on") == "board":  # Reopened here; the rebuild will confirm it.
                q = {**q, "status": "open", "answer": ""}
            out.append(q)
        return out

    def _question(self, qid: str) -> dict | None:
        return next((q for q in self._questions() if q.get("id") == qid), None)

    def _question_md(self, q: dict) -> str:
        by_id = {t["id"]: t for t in self.graph.get("tasks", [])}
        answered = q.get("status") == "answered"
        lines = [f"## {q['id']} · {'decided' if answered else ('blocking' if q.get('blocking') else 'open')}",
                 q.get("text", ""), ""]
        if q.get("asked_by"):
            lines.append("**Asked by**: " + ", ".join(self._owner_label(x) for x in q["asked_by"]))
        if answered:
            board = getattr(self, "answers", {}).get(q["id"]) or {}
            if q.get("settled") and not q.get("answer"):
                lines.append(f"**Settled** by you {_ago(q.get('answered_at') or 0)}, without an answer here.")
            else:
                where = "on the board" if q.get("answered_on") == "board" else "in the agent's conversation"
                lines.append(f"**Decision** ({where}, {_ago(q.get('answered_at') or 0)}): {q.get('answer', '')}")
            if board.get("answer"):
                got = [a for a in q.get("asked_by", []) if a in board.get("delivered", {})]
                waiting = [a for a in q.get("asked_by", []) if a not in board.get("delivered", {})]
                if got:
                    lines.append(f"**Typed into**: {', '.join(got)}")
                if waiting:
                    lines.append(f"**Not yet given to**: {', '.join(waiting)} (g types it in)")
        if q.get("task_ids"):
            lines += ["", "**Tasks waiting on it**:"]
            lines += [f"- **{tid}**: {by_id[tid]['title']} ({by_id[tid]['status']})" for tid in q["task_ids"] if tid in by_id]
        if answered:
            hint = ("n: change the answer · c: reopen it · g: jump to the agent" if q.get("answered_on") == "board"
                    else "n: answer differently · g: jump to the agent")
        else:
            hint = "n: answer it here · c: settle it without an answer · g: jump to the agent that asked"
        lines += ["", f"_{hint}_"]
        return "\n".join(lines)

    # ---------------------------------------------------------------- details

    def on_tree_node_highlighted(self, event: Tree.NodeHighlighted) -> None:
        if self._rebuilding:
            return
        self._selected_key = event.node.data
        self._show_detail(event.node.data)

    def _show_detail(self, data) -> None:
        md = self.query_one("#detail", Markdown)
        if not data:
            md.update("")
            return
        kind, key = data
        g = self.graph
        by_id = {t["id"]: t for t in g.get("tasks", [])}
        if kind == "task":
            md.update(self._task_md(by_id[key], by_id))
        elif kind == "dalert":
            e = getattr(self, "dismissed", {}).get(key)
            if e:
                a = e["alert"]
                md.update("\n".join([f"## Dismissed ({a.get('severity', '')})", a["text"], "",
                                      f"_Dismissed {_ago(e['at'])}. The model is told not to raise it again unless "
                                      "something new happens. u: restore it_"]))
        elif kind == "dismissed":
            md.update("## Dismissed alerts\n\nAlerts you dismissed with c or t. u on one restores it.")
        elif kind in ("question", "decision"):
            q = self._question(key)
            md.update(self._question_md(q) if q else "")
        elif kind == "questions":
            md.update("## Questions for you\n\nWhat the agents asked you and are waiting on, blocking ones "
                      "first. Answer one here with n (g then types your answer into the agent, unsent), or "
                      "in the agent's pane: spook notices either way. Answered ones move to Decisions.")
        elif kind == "decisions":
            md.update("## Decisions\n\nQuestions you've answered, newest first, on the board or in an agent's "
                      "conversation. The analysis treats them as settled, task briefs include them, and agents "
                      "can list them with `spook decisions`.")
        elif kind == "alert":
            a = g["alerts"][key]
            lines = [f"## {a['severity'].upper()}", a["text"], ""]
            if a.get("agents"):
                lines.append("**Agents**: " + ", ".join(self._owner_label(x) for x in a["agents"]))
            for tid in a.get("task_ids", []):
                if tid in by_id:
                    lines.append(f"- **{tid}**: {by_id[tid]['title']} ({by_id[tid]['status']})")
            lines += ["", "_c or t: dismiss this alert · g: jump to a related agent_"]
            md.update("\n".join(lines))
        elif kind == "owner":
            ts = [t for t in g.get("tasks", []) if (key in t.get("owners", []) if key else not t.get("owners"))]
            r = self.records.get(key) if key else None
            head = f"## {self._owner_label(key)}" if key else "## Unowned"
            if r:
                rec = r.get("record") or {}
                head += f"\n\n{rec.get('title', '')}  ·  {'closed' if r.get('gone') else r.get('agent_status')}"
            md.update(head + "\n\n" + "\n".join(
                f"- {self._icon(t, by_id)[0]} **{t['id']}**: {t['title']}" for t in sorted(ts, key=lambda t: _task_num(t["id"])))
                + ("\n\n_Agents tab: its summary · g on a task: jump to it_" if key else ""))
        elif kind == "tag":
            task_tags = getattr(self, "task_tags", {})
            ts = [t for t in g.get("tasks", []) if (key in task_tags.get(t["id"], []) if key else not task_tags.get(t["id"]))]
            md.update(f"## {'#' + key if key else 'Untagged'}\n\n" + "\n".join(
                f"- {self._icon(t, by_id)[0]} **{t['id']}**: {t['title']}" for t in sorted(ts, key=lambda t: _task_num(t["id"]))))
        elif kind == "priority":
            ts = [t for t in g.get("tasks", []) if (t.get("priority") == int(key) if key
                                                     else not isinstance(t.get("priority"), int))]
            md.update(f"## {'P' + key if key else 'No priority'}\n\n" + "\n".join(
                f"- {self._icon(t, by_id)[0]} **{t['id']}**: {t['title']}" for t in sorted(ts, key=lambda t: _task_num(t["id"]))))
        elif kind == "when":
            field, gid = key.split(":", 1)
            name = dict(self.WHEN_BUCKETS)[gid]
            ts = [t for t in g.get("tasks", []) if self._when_bucket(self._task_when(t["id"], field)) == gid]
            ts.sort(key=lambda t: -(self._task_when(t["id"], field) or 0))
            md.update(f"## {field.capitalize()}: {name}\n\n" + "\n".join(
                f"- {self._icon(t, by_id)[0]} **{t['id']}**: {t['title']}" for t in ts)
                + ("\n\n_Tasks on the board before spook started recording when tasks are added and "
                   "changed. They get a time when they next change._" if gid == "untracked" else ""))
        elif kind == "deps":
            md.update("## No dependencies\n\nTasks that neither depend on another task on the board "
                      "nor are depended on.")
        elif kind == "status":
            name = next((n for gid, n, _ in STATUS_GROUPS if gid == key), key)
            ts = [t for t in g.get("tasks", []) if self._status_group(t, by_id) == key]
            md.update(f"## {name}\n\n" + "\n".join(
                f"- {self._icon(t, by_id)[0]} **{t['id']}**: {t['title']}" for t in sorted(ts, key=lambda t: _task_num(t["id"]))))
        elif kind == "concern" and key == "_unattended":
            md.update("## Unattended\n\nOpen tasks nobody is on: no owner, or every owner's pane closed, and "
                      f"no change for {UNATTENDED_DAYS} days or more. They're still real work (spook's daily staleness "
                      "review closes only what's shown to be done or abandoned). a starts an agent on one; any "
                      "update to a task moves it back to the board.")
        elif kind == "concern":
            c = next((c for c in g.get("concerns", []) if c["id"] == key), None)
            if c:
                ts = [t for t in g.get("tasks", []) if t.get("concern_id") == key]
                projects = sorted({p for t in ts for p in t.get("projects", [])})
                md.update(
                    f"## {c['name']}\n\n{c['description']}\n\n**Projects**: {', '.join(projects) or '—'}\n\n"
                    + "\n".join(f"- {self._icon(t, by_id)[0]} **{t['id']}**: {t['title']}" for t in ts)
                    + ("\n\n_shift+↑ / shift+↓: move this group_" if self.sort_mode == "concern" else "")
                )
        else:
            md.update("")

    def _prio_md(self, t: dict) -> str:
        e = getattr(self, "edits", {}).get(t["id"], {}).get("priority")
        who = ("you" if not e.get("by") else self._owner_label(e["by"])) if e else "?"
        line = f"**Priority**: P{t['priority']}" + (f" (set by {who} {_ago(e['at'])}; p to change)" if e else "")
        return line + ("  \n**P0: highest priority, drop everything.**" if t["priority"] == 0 else "")

    def _task_md(self, t: dict, by_id: dict) -> str:
        blocks = [x for x in by_id.values() if t["id"] in x.get("depends_on", [])]
        out = [
            f"## {t['id']} · {t['title']}",
            f"**Status**: {t['status']}  ·  **Projects**: {', '.join(t.get('projects', [])) or '—'}",
            "",
            f"**Owners**: {', '.join(self._owner_label(o) for o in t.get('owners', [])) or '_unowned_'}",
            *(["", self._prio_md(t)] if isinstance(t.get("priority"), int) else []),
            *(["", f"**Tags**: {' '.join('#' + x for x in getattr(self, 'task_tags', {}).get(t['id'], []))}"]
              if getattr(self, "task_tags", {}).get(t["id"]) else []),
            "",
            t.get("detail", ""),
        ]
        finished = ("done", "dropped")
        waiting = [d for d in t.get("depends_on", []) if by_id.get(d, {}).get("status") not in finished]
        met = [d for d in t.get("depends_on", []) if by_id.get(d, {}).get("status") in finished]
        if waiting:
            out += ["", "### Waiting on"]
            out += [f"- **{d}**: {by_id[d]['title']} ({by_id[d]['status']})" if d in by_id else f"- {d}" for d in waiting]
        if met:
            out += ["", "### Done dependencies"]
            out += [f"- {ICON[by_id[d]['status']][0]} **{d}**: {by_id[d]['title']} ({by_id[d]['status']})" for d in met]
        if blocks:
            out += ["", "### Blocks"] + [f"- **{b['id']}**: {b['title']} ({b['status']})" for b in blocks]
        mine = getattr(self, "task_notes", {}).get(t["id"], [])
        if mine:
            out += ["", "### Your notes"]
            out += [f"- {time.strftime('%m-%d %H:%M', time.localtime(n['at']))}: {n['text']}" for n in mine]
        ov = getattr(self, "overrides", {}).get(t["id"])
        if ov:
            verb = "Marked done" if ov["status"] == "done" else "Reopened"
            if ov.get("by"):
                out += ["", f"_{verb} by {self._owner_label(ov['by'])} {_ago(ov['at'])} with `spook task "
                            f"{'done' if ov['status'] == 'done' else 'reopen'}` (c to change)_"]
            else:
                out += ["", f"_{verb} by you {_ago(ov['at'])} (c to undo)_"]
        tk = getattr(self, "takeovers", {}).get(t["id"])
        if tk:
            src = ", ".join(tk["from"])
            out += ["", f"_Taken over by {self._owner_label(tk['to'])} from {src} (closed) {_ago(tk['at'])}_"
                        if tk.get("to") else f"_Unowned since {src} closed ({_ago(tk['at'])})_"]
        ed = {f: e for f, e in getattr(self, "edits", {}).get(t["id"], {}).items() if f != "priority"}
        if ed:
            who = sorted({self._owner_label(e["by"]) if e.get("by") else "you" for e in ed.values()})
            names = ", ".join(f.replace("depends_on", "dependencies") for f in ed)
            out += ["", f"_{names.capitalize()} set by {', '.join(who)} with `spook task update`; the model "
                        f"keeps {'it' if len(ed) == 1 else 'them'} (`--release` hands back)._"]
        added = getattr(self, "added", {}).get(t["id"])
        if added:
            out += ["", f"_Added by {self._owner_label(added['added_by']) if added['added_by'] != 'the human' else 'you'} "
                        f"{_ago(added['at'])} with `spook task add`; the model keeps it._"]
        if t.get("review") and t.get("status") in ("done", "dropped") and not ov:
            out += ["", f"_Closed as {t['status']} by spook's staleness review: {t['review']} (c reopens)_"]
        if t.get("evidence"):
            out += ["", "### Evidence", t["evidence"]]
        hist = load_changes(task_id=t["id"], limit=6)
        if hist:
            out += ["", "### Recent changes"]
            for e in hist:
                what = ("added" if t["id"] in e.get("added", []) else "removed" if t["id"] in e.get("removed", [])
                        else ", ".join(f if v is None else f"{f}: {_short(v[0])} → {_short(v[1])}"
                                       for f, v in e["changed"][t["id"]].items()))
                by = {"patch": "update", "full": "full rebuild", "review": "staleness review"}.get(e.get("mode"), "")
                out.append(f"- {time.strftime('%m-%d %H:%M', time.localtime(e['at']))} ({by}): {what}")
        if t.get("owners"):
            out += ["", "_g: jump to owner agent_"]
        return "\n".join(out)

    def on_data_table_row_highlighted(self, event: DataTable.RowHighlighted) -> None:
        if event.data_table.id == "msgs":
            self._show_message(event.row_key.value if event.row_key else None)
            return
        if event.data_table.id == "missions":
            self._show_mission(event.row_key.value if event.row_key else None)
            return
        if event.data_table.id == "trash":
            tid = event.row_key.value if event.row_key else None
            e = self.trash.get(tid)
            md = self.query_one("#trash_detail", Markdown)
            if e:
                t = e["task"]
                md.update("\n".join([
                    f"## {tid} · {t['title']}",
                    f"**Status**: {t['status']}  ·  **Projects**: {', '.join(t.get('projects', [])) or '—'}",
                    "",
                    f"**Trashed**: {_ago(e['trashed_at'])}" + (f" by {e['by']}" if e.get("by") else "")
                    + (f", moved to {e['moved_to']} ({missions.info(e['moved_to']).get('name', '?')})"
                       if e.get("moved_to") and e["moved_to"] in missions.all_missions() else ""),
                    "",
                    t.get("detail", ""),
                    "",
                    "_u: restore to the board · X: delete forever_",
                ]))
            return
        if event.data_table.id == "calls":
            self.on_data_table_row_highlighted_calls(event.row_key.value if event.row_key else None)
            return
        alias = event.row_key.value if event.row_key else None
        r = self.records.get(alias)
        md = self.query_one("#agent_detail", Markdown)
        if not r:
            md.update("")
            return
        rec = r["record"]
        out = [
            f"## {alias} · {rec.get('title', '')}",
            f"`{r['cwd']}`  ·  pane {r['pane_id']}  ·  {'closed' if r.get('gone') else r.get('agent_status')}"
            f"  ·  updated {_ago(r.get('updated_at'))}",
            "",
            f"**Goal**: {rec.get('goal', '')}",
            "",
            rec.get("summary", ""),
            "",
            "### Work items",
        ]
        why = getattr(self, "problems", {}).get(alias)
        if why:
            err = r.get("summary_error") or {}
            tries = f" ({err['attempts']} failed sync{'s' * (err['attempts'] > 1)})" if err.get("attempts") else ""
            out[2:2] = [f"**No usable summary**{tries}: {why}. The board may be missing this agent's work. "
                        "Spook retries on its next turn; r retries now.", ""]
        for w in rec.get("work_items", []):
            out.append(f"- {ICON.get(w['status'], ('?',))[0]} **{w['title']}**: {', '.join(w.get('projects', []))}")
            out += [f"    - needs: {n}" for n in w.get("needs", [])]
            out += [f"    - provides: {p}" for p in w.get("provides", [])]
        qs = rec.get("questions") or [{"text": q, "status": "open"} for q in rec.get("open_questions", [])]
        if [q for q in qs if q.get("status") != "answered"]:
            out += ["", "### Questions for you"] + [f"- {q['text']}" for q in qs if q.get("status") != "answered"]
        if [q for q in qs if q.get("status") == "answered"]:
            out += ["", "### Decided"] + [f"- {q['text']} → {q.get('answer', '')}" for q in qs
                                           if q.get("status") == "answered"]
        waiting = [m for m in getattr(self, "inbox", []) if m["to"] == alias]
        if waiting:
            out += ["", "### Messages waiting for it"]
            out += [f"- from **{m['from']}**{' about ' + m['task'] if m.get('task') else ''}: {m['text']}" for m in waiting]
        out += ["", "_g: jump to this agent" + (" and type its messages (not sent)" if waiting else "") + "_"]
        md.update("\n".join(out))

    # ---------------------------------------------------------------- actions

    def _confirm(self, message: str, yes: str, then, danger: bool = False) -> None:
        """Ask first (Cancel focused, esc cancels); run then() only on yes."""
        self.push_screen(Confirm(message, yes, "error" if danger else "primary"),
                         lambda ok: then() if ok else None)

    # ---------------------------------------------------------------- Chat tab

    def _render_chat(self) -> None:
        log = chat.load(getattr(self, "_mission", None))
        out = []
        for e in log:
            when = time.strftime("%H:%M", time.localtime(e["at"]))
            if e["role"] == "user":
                out += [f"**You** · {when}", "", *[f"> {line}" for line in e["text"].splitlines()], ""]
            elif e["role"] == "error":
                out += [f"**spook** · {when} · _failed_", "", f"`{e['text'][:500]}`", ""]
            else:
                meta = [when] + ([f"read {', '.join(e['read'])}'s conversation"] if e.get("read") else []) + \
                       ([f"${e['cost']:.2f}"] if e.get("cost") else [])
                out += [f"**spook** · {' · '.join(meta)}", "", e["text"], ""]
                out += [f"- ✓ {c}" for c in e.get("changes", [])]
                out += [f"- _skipped: {c}_" for c in e.get("skipped", [])]
                if e.get("trash") and e.get("trash_state") != "done":
                    state = {"declined": "not trashed (cancelled)"}.get(e.get("trash_state"), "waiting for your confirm")
                    out += [f"- _trash {', '.join(e['trash'])}: {state}_"]
                out += ["", "---", ""]
        busy = getattr(self, "_chat_busy", None)
        if busy:
            out += [f"_{busy}…_"]
        if not log and not busy:
            out = ["_Ask anything about this Mission's board: what's left, what's blocked, what's deployed "
                   "where, what an agent is waiting on. Answers come from the board and the agents' summaries; "
                   "ask it to check an agent's conversation for detail. It can also change the board when you ask: "
                   "tags, statuses, priorities, notes, dependencies, and trash (after you confirm)._"]
        self.query_one("#chat_md", Markdown).update("\n".join(out))
        self.query_one("#chat_log", VerticalScroll).scroll_end(animate=False)

    def on_input_submitted(self, event: Input.Submitted) -> None:
        if event.input.id != "chat_in":
            return
        q = event.value.strip()
        if not q:
            return
        if getattr(self, "_chat_busy", None):
            self.notify("Still answering the last question", severity="warning")
            return
        event.input.value = ""
        mid = missions.active()
        chat.add_question(mid, q)  # Show the question right away.
        self._chat_busy = "thinking"
        self._render_chat()
        self._chat_ask(mid)

    @work(thread=True, exclusive=True, group="chat")
    def _chat_ask(self, mid: str) -> None:
        def progress(msg: str) -> None:
            self._chat_busy = msg
            self.call_from_thread(self._render_chat)
        entry = {}
        try:
            entry = chat.answer(mid, progress)
        finally:
            self._chat_busy = None
            self.call_from_thread(self._render_chat)
        if entry.get("changes"):
            self.call_from_thread(self.poll)
        if entry.get("trash_state") == "asking":
            self.call_from_thread(self._chat_confirm_trash, mid, entry)

    def _chat_confirm_trash(self, mid: str, entry: dict) -> None:
        titles = {t["id"]: t["title"] for t in self.graph.get("tasks", [])}
        listing = "\n".join(f"  {tid}  {titles.get(tid, '')}"[:90] for tid in entry["trash"])
        n = len(entry["trash"])

        def done(ok: bool) -> None:
            trashed = chat.resolve_trash(mid, entry["at"], bool(ok))
            if trashed:
                self.notify(f"Trashed {', '.join(trashed)}")
            self._render_chat()
            self.poll()
        self.push_screen(Confirm(f"Chat wants to move {'this task' if n == 1 else f'these {n} tasks'} to the "
                                 f"Trash:\n\n{listing}\n\nYou can restore {'it' if n == 1 else 'them'} from the Trash tab.",
                                 "Trash", "error"), done)

    def action_chat_clear(self) -> None:
        if self.query_one(TabbedContent).active != "tab_chat" or getattr(self, "_chat_busy", None):
            return
        name = missions.info()["name"]

        def go() -> None:
            chat.clear()
            self._render_chat()
        self._confirm(f"Clear the chat for '{name}'?\n\nThe conversation is deleted; the board isn't touched.",
                      "Clear chat", go, danger=True)

    def action_quit(self) -> None:
        where = "this pane" if os.environ.get("HERDR_PANE_ID") else "the popup"
        self._confirm(f"Close spook's board?\n\nThis closes {where}. Analysis keeps running in the "
                      "background; reopen the board from herdr.", "Close board", self.exit)

    def action_sync(self) -> None:
        def go() -> None:
            enqueue("full")  # A full rewrite of every board, not just the changes.
            _trigger_sync()
            self.notify("Re-analysis started")
        n = len(self.records)
        self._confirm(f"Re-analyze now?\n\nSpook re-reads every agent on every Mission and rebuilds the "
                      f"task graphs from scratch (normally only what changed is updated). Agents with nothing new cost "
                      f"nothing; each graph rebuild is a model "
                      f"call (this Mission has {n} agent{'s' * (n != 1)}).", "Re-analyze", go)

    # ---------------------------------------------------------------- Missions tab

    def _render_missions(self) -> None:
        table = self.query_one("#missions", DataTable)
        keep = table.cursor_row
        table.clear()
        act = missions.active()
        for mid, m in missions.all_missions().items():
            g = read_json(missions.mission_dir(mid) / "graph.json", {})
            tasks = g.get("tasks", [])
            open_ = len([t for t in tasks if t["status"] not in ("done", "dropped")])
            table.add_row(
                Text("●", style="bold green") if mid == act else "",
                Text(m["name"], style="bold" if mid == act else ""),
                str(len(missions.members(mid))),
                str(open_),
                str(len(g.get("alerts", []))),
                _ago(g.get("updated_at")) if g.get("updated_at") else "—",
                key=mid,
            )
        if table.row_count:
            table.move_cursor(row=min(keep, table.row_count - 1))

    def _mission_cursor(self) -> str | None:
        table = self.query_one("#missions", DataTable)
        if not table.row_count:
            return None
        return table.coordinate_to_cell_key(table.cursor_coordinate).row_key.value

    def _show_mission(self, mid: str | None) -> None:
        md = self.query_one("#mission_detail", Markdown)
        if not mid or mid not in missions.all_missions():
            md.update("")
            return
        m = missions.all_missions()[mid]
        names = {k: v["name"] for k, v in missions.all_missions().items()}
        g = read_json(missions.mission_dir(mid) / "graph.json", {})
        recs = mission_records(mid)
        out = [f"## {m['name']}" + ("  (current)" if mid == missions.active() else ""), "",
               "**Scope**: " + (m.get("scope") or "_none: all of the agents' work is included_"), "",
               "### Agents"]
        if not recs and not missions.members(mid):
            out.append("_None yet. Press w to add some._")
        for r in recs:
            others = [names[o] for o in missions.missions_for_session(r["session_id"]) if o != mid]
            state = "closed" if r.get("gone") else (r.get("agent_status") or "?")
            line = f"- **{r['alias']}**: {r['record'].get('title', '')} · {r['workspace']} · {state}"
            if others:
                line += f" · also on: {', '.join(others)}"
            out.append(line)
        waiting = len(missions.members(mid)) - len(recs)
        if waiting > 0:
            out.append(f"- _{waiting} more not analyzed yet_")
        concerns = g.get("concerns", [])
        if concerns:
            out += ["", "### Concerns"]
            for c in concerns:
                n = len([t for t in g.get("tasks", []) if t.get("concern_id") == c["id"]
                         and t["status"] not in ("done", "dropped")])
                out.append(f"- {c['name']}: {n} open" + (" · crosscutting" if c.get("crosscutting") else ""))
        out += ["", "_enter: open · n: new · e: edit · w: agents · delete: delete_"]
        md.update("\n".join(out))

    def on_data_table_row_selected(self, event: DataTable.RowSelected) -> None:
        if event.data_table.id != "missions" or not event.row_key:
            return
        missions.set_active(event.row_key.value)
        self.poll()
        self._switch_tab("tab_tasks")
        self.notify(f"Mission: {missions.info()['name']}")

    def _on_missions_tab(self) -> bool:
        return self.query_one(TabbedContent).active == "tab_missions"

    def action_missions(self) -> None:
        self._switch_tab("tab_missions")

    def action_agents(self) -> None:
        mid = self._mission_cursor() if self._on_missions_tab() else None
        self.push_screen(AgentPicker(mid), lambda _: self.poll())

    def action_branch(self) -> None:
        if self.query_one(TabbedContent).active != "tab_agents":
            return
        table = self.query_one("#agents", DataTable)
        if not table.row_count:
            return
        alias = table.coordinate_to_cell_key(table.cursor_coordinate).row_key.value
        src = missions.active()
        if not agent_sessions(src, alias):
            self.notify(f"{alias} isn't on this Mission", severity="warning")
            return
        plan = branch_plan(src, alias)
        by_id = {t["id"]: t for t in self.graph.get("tasks", [])}

        def done(res) -> None:
            if not res:
                return
            new, moved = branch_agent(src, alias, res["name"], res["scope"], res["extra"])
            missions.set_active(new)
            _trigger_sync()
            self._missions_sig = None
            self.poll()
            self.notify(f"{alias} branched to '{res['name']}' ({new}) with {len(moved)} tasks. "
                        f"Showing it now; m goes back to the Missions list.")
        self.push_screen(BranchForm(alias, src, [by_id[x] for x in plan["tasks"] if x in by_id],
                                    [by_id[x] for x in plan["shared"] if x in by_id]), done)

    def _mission_new(self) -> None:
        def made(res):
            if res:
                missions.create(res["name"], res["scope"])
                self.poll()
                self.notify(f"Mission '{res['name']}' created. Press w to add agents.")
        self.push_screen(MissionForm("New Mission"), made)

    def action_mission_edit(self) -> None:
        if not self._on_missions_tab():
            return
        mid = self._mission_cursor()
        if not mid:
            return
        m = missions.all_missions()[mid]

        def saved(res):
            if res:
                missions.update(mid, name=res["name"], scope=res["scope"])
                self._missions_sig = None
                self.poll()
                self._show_mission(mid)
        self.push_screen(MissionForm(f"Edit Mission '{m['name']}'", m["name"], m.get("scope", "")), saved)

    def action_mission_delete(self) -> None:
        if not self._on_missions_tab():
            return
        mid = self._mission_cursor()
        if not mid:
            return
        if len(missions.all_missions()) == 1:
            self.notify("Can't delete the only Mission", severity="warning")
            return
        name = missions.all_missions()[mid]["name"]

        def done(yes: bool) -> None:
            if yes and missions.delete(mid):
                self.notify(f"Mission '{name}' deleted")
                self._missions_sig = None
                self.poll()
        self.push_screen(Confirm(
            f"Delete Mission '{name}'?\n\nIts task graph, notes, trash and decisions go with it. "
            "Agents and their summaries are not affected. The folder is kept in the state "
            "directory under missions/_deleted, so it can be recovered by hand.",
            "Delete Mission",
        ), done)

    def _dismiss_selected_alert(self) -> bool:
        """c or t on an alert: dismiss it. True if the cursor was on an alert."""
        key = self._current_key()
        if not key or key[0] != "alert":
            return False
        a = self.graph.get("alerts", [])[key[1]] if key[1] < len(self.graph.get("alerts", [])) else None
        if not a:
            return True

        def go() -> None:
            self.query_one(Tree).action_cursor_down()  # Land on a neighbour after it's gone.
            aid = dismiss_alert(key[1], a["text"])
            self.notify(f"Alert dismissed (u restores it from 'Dismissed')" if aid
                        else "The alerts just changed; try again", severity="information" if aid else "warning")
            self.poll()
        self._confirm(f"Dismiss this alert?\n\n{a['text'][:300]}\n\nIt moves to 'Dismissed' under Alerts and "
                      "the model is told not to raise it again unless something new happens. u restores it.",
                      "Dismiss", go)
        return True

    def _settle_selected_question(self) -> bool:
        """c on a question: settle it without an answer; on a decision made here: reopen it."""
        key = self._current_key()
        if not key or key[0] not in ("question", "decision"):
            return False
        q = self._question(key[1])
        if not q:
            return True
        mid = missions.active()
        if key[0] == "decision":
            if q.get("answered_on") != "board":
                self.notify(f"{q['id']} was decided in the agent's conversation. n gives a different answer.",
                            severity="warning")
                return True

            def reopen() -> None:
                questions.reopen(q["id"], mid)
                _trigger_sync()
                self.notify(f"{q['id']} reopened; the next rebuild takes it in")
                self.poll()
            self._confirm(f"Reopen {q['id']}?\n\n{q.get('text', '')[:300]}\n\nYour answer here is taken back. "
                          "If an agent already got it, tell it yourself.", "Reopen", reopen)
            return True

        def settle() -> None:
            questions.answer(q, "", mid)
            _trigger_sync()
            self.notify(f"{q['id']} settled (c on it under Decisions reopens it)")
            self.poll()
        self._confirm(f"Settle {q['id']} without an answer?\n\n{q.get('text', '')[:300]}\n\nFor a question "
                      "answered elsewhere or no longer relevant. It moves to Decisions; nothing is typed to the agent.",
                      "Settle", settle)
        return True

    def action_close_task(self) -> None:
        if self.query_one(TabbedContent).active != "tab_tasks":
            return
        if self._dismiss_selected_alert() or self._settle_selected_question():
            return
        key = self._current_key()
        if not key or key[0] != "task":
            self.notify("Select a task first", severity="warning")
            return
        task = next((t for t in self.graph.get("tasks", []) if t["id"] == key[1]), None)
        if not task:
            return

        def go() -> None:
            new = toggle_done(key[1])
            if new:
                self.notify(f"{key[1]} marked done" if new == "done" else f"{key[1]} reopened ({new})")
                self.poll()
        if task["status"] in ("done", "dropped"):
            ov = getattr(self, "overrides", {}).get(task["id"]) or {}
            undo = ov.get("status") == "done" and not ov.get("by")
            msg = (f"Undo marking {task['id']} done?\n\n{task['title']}\n\nIt goes back to "
                   f"{ov.get('prev') or 'open'} and the model decides its status again." if undo else
                   f"Reopen {task['id']}?\n\n{task['title']}\n\nIt's {task['status']} now. It becomes open, "
                   "and the model keeps it open until you change it.")
            self._confirm(msg, "Undo" if undo else "Reopen", go)
        else:
            self._confirm(f"Mark {task['id']} done?\n\n{task['title']}\n\nIt's {task['status']} now. Your "
                          "call wins over the model; c again undoes it.", "Mark done", go)

    def _render_trash(self) -> None:
        table = self.query_one("#trash", DataTable)
        keep = table.cursor_row
        table.clear()
        for tid, e in sorted(self.trash.items(), key=lambda kv: -kv[1]["trashed_at"]):
            t = e["task"]
            icon, color = ICON.get(t["status"], ("?", "white"))
            table.add_row(tid, Text(icon, style=color), t["title"], _ago(e["trashed_at"]), key=tid)
        if table.row_count:
            table.move_cursor(row=min(keep, table.row_count - 1))
        else:
            self.query_one("#trash_detail", Markdown).update(
                "_Trash is empty. Press t on a task to move it here._"
            )

    def _render_messages(self) -> None:
        table = self.query_one("#msgs", DataTable)
        keep = table.cursor_row
        table.clear()
        # Waiting ones first (oldest first), then the delivered history (newest first).
        # Closed ones (unactionable, per the analysis) sit with the history, greyed.
        waiting = [m for m in self.all_msgs if messages.waiting(m)]
        done = sorted((m for m in self.all_msgs if not messages.waiting(m)),
                      key=lambda m: -(m.get("delivered_at") or m.get("closed_at") or 0))[:50]
        for m in waiting + done:
            dim = "" if messages.waiting(m) else "grey50"
            icon, color = ("✓", "green3") if m.get("delivered_at") else (("–", "grey50") if m.get("closed_at")
                                                                       else ("✉", "bold sky_blue1"))
            table.add_row(Text(icon, style=color),
                          Text(m["from"], style=dim), Text(m["to"], style=dim), Text(m.get("task") or "", style=dim),
                          Text(_ago(m["at"]), style=dim), Text(m["text"][:80], style=dim), key=m["id"])
        tab = self.query_one(TabbedContent).get_tab("tab_messages")
        tab.label = f"Messages ({len(waiting)})" if waiting else "Messages"
        if table.row_count:
            table.move_cursor(row=min(keep, table.row_count - 1))
        else:
            self.query_one("#msg_detail", Markdown).update(
                "_No messages. Agents leave them for each other with `spook tell A4 \"...\"`; "
                "they wait here until you deliver them._")

    def _msg_cursor(self) -> dict | None:
        table = self.query_one("#msgs", DataTable)
        if self.query_one(TabbedContent).active != "tab_messages" or not table.row_count:
            return None
        mid = table.coordinate_to_cell_key(table.cursor_coordinate).row_key.value
        return next((m for m in self.all_msgs if m["id"] == mid), None)

    def _show_message(self, msg_id: str | None) -> None:
        m = next((x for x in self.all_msgs if x["id"] == msg_id), None)
        md = self.query_one("#msg_detail", Markdown)
        if not m:
            md.update("")
            return
        by_id = {t["id"]: t for t in self.graph.get("tasks", [])}
        about = f" about **{m['task']}**: {by_id[m['task']]['title']}" if m.get("task") in by_id else \
            (f" about {m['task']}" if m.get("task") else "")
        if m.get("delivered_at"):
            foot = f"_Delivered {_ago(m['delivered_at'])} (typed into {m['to']}). t: remove from the list_"
        elif m.get("closed_at"):
            foot = (f"_Closed by spook's analysis {_ago(m['closed_at'])}: {m.get('closed_reason') or 'nothing to act on'}. "
                    f"g: deliver it anyway · t: remove from the list_")
        else:
            foot = f"_Not delivered yet. g: type it into {m['to']}'s input, with anything else waiting for it (not sent) · t: discard_"
        md.update("\n".join([
            f"## {self._owner_label(m['from'])} → {self._owner_label(m['to'])}",
            f"Left {_ago(m['at'])}{about}", "", m["text"], "", foot,
        ]))

    def _trash_cursor(self) -> str | None:
        table = self.query_one("#trash", DataTable)
        if self.query_one(TabbedContent).active != "tab_trash" or not table.row_count:
            return None
        return table.coordinate_to_cell_key(table.cursor_coordinate).row_key.value

    def action_trash_task(self) -> None:
        if self.query_one(TabbedContent).active == "tab_messages":
            m = self._msg_cursor()
            if m:
                def drop() -> None:
                    messages.discard(m["id"])
                    self.notify("Message removed" if not messages.waiting(m) else "Message discarded")
                    self.poll()
                if not messages.waiting(m):
                    self._confirm(f"Remove this delivered message from the list?\n\n{m['from']} → {m['to']}: "
                                  f"{m['text'][:200]}", "Remove", drop)
                else:
                    self._confirm(f"Discard this message without delivering it?\n\n{m['from']} → {m['to']}: "
                                  f"{m['text'][:200]}\n\n{m['to']} never sees it. This can't be undone.",
                                  "Discard", drop, danger=True)
            return
        if self.query_one(TabbedContent).active != "tab_tasks":
            return
        if self._dismiss_selected_alert():
            return
        key = self._current_key()
        if not key or key[0] != "task":
            self.notify("Select a task first", severity="warning")
            return
        title = next((t["title"] for t in self.graph.get("tasks", []) if t["id"] == key[1]), "")

        def go() -> None:
            self.query_one(Tree).action_cursor_down()  # Land on a neighbour after it's gone.
            if trash_task(key[1]):
                self.notify(f"{key[1]} moved to Trash (u restores it there)")
            self.poll()
        self._confirm(f"Move {key[1]} to Trash?\n\n{title}\n\nIt leaves the board and the model won't "
                      "recreate it. u in the Trash tab restores it.", "Move to Trash", go, danger=True)

    def action_restore_task(self) -> None:
        key = self._current_key() if self.query_one(TabbedContent).active == "tab_tasks" else None
        if key and key[0] == "dalert":
            e = getattr(self, "dismissed", {}).get(key[1])

            def back() -> None:
                if restore_alert(key[1]):
                    self.notify("Alert restored")
                    self.poll()
            self._confirm(f"Restore this alert?\n\n{(e or {}).get('alert', {}).get('text', '')[:300]}\n\n"
                          "It goes back under Alerts and the model may raise it again.", "Restore", back)
            return
        tid = self._trash_cursor()
        if not tid:
            return
        title = self.trash.get(tid, {}).get("task", {}).get("title", "")

        def go() -> None:
            if restore_task(tid):
                self.notify(f"{tid} restored to the board")
                self.poll()
        self._confirm(f"Restore {tid} to the board?\n\n{title}\n\nThe model is no longer told to leave "
                      "it out.", "Restore", go)

    def action_delete_forever(self) -> None:
        tid = self._trash_cursor()
        if not tid:
            if self.query_one(TabbedContent).active != "tab_trash":
                self.notify("Delete forever only works in the Trash tab", severity="warning")
            return
        title = self.trash.get(tid, {}).get("task", {}).get("title", "")

        def done(yes: bool) -> None:
            if yes and delete_forever(tid):
                self.notify(f"{tid} deleted")
                self.poll()

        self.push_screen(Confirm(
            f"Permanently delete {tid}: {title}?\n\n"
            "It leaves the trash, and the model is no longer told about it, "
            "so it may come back if an agent works on it again.",
            "Delete forever",
        ), done)

    @property
    def hidden(self) -> set[str]:
        return set(read_json(missions.mission_dir() / "hidden_tasks.json", []))

    def action_hide_task(self) -> None:
        key = self._current_key()
        task = next((t for t in self.graph.get("tasks", []) if key and key[0] == "task" and t["id"] == key[1]), None)
        if not task:
            self.notify("Select a task first", severity="warning")
            return
        unhide = task["id"] in self.hidden
        if not unhide and task["status"] not in ("done", "dropped"):
            self.notify("Only completed tasks can be hidden", severity="warning")
            return

        def go() -> None:
            hidden = self.hidden
            if unhide:
                hidden.discard(task["id"])
                self.notify(f"{task['id']} unhidden")
            else:
                hidden.add(task["id"])
                self.notify(f"{task['id']} hidden (d shows hidden tasks)")
                # Move off the row first so the cursor lands on a neighbour, not the top.
                if not self.show_hidden:
                    self.query_one(Tree).action_cursor_down()
            write_json(missions.mission_dir() / "hidden_tasks.json", sorted(hidden))
            self._render_tree()
        if unhide:
            self._confirm(f"Unhide {task['id']}?\n\n{task['title']}\n\nIt shows on the board again.", "Unhide", go)
        else:
            self._confirm(f"Hide {task['id']}?\n\n{task['title']}\n\nDisplay only: it stays in the graph. "
                          "d shows hidden tasks; x on it again unhides it.", "Hide", go)

    def action_toggle_open_only(self) -> None:
        if self.query_one(TabbedContent).active != "tab_tasks":
            return
        self.open_only = not self.open_only
        p = state_dir() / "board_prefs.json"
        write_json(p, {**read_json(p, {}), "open_only": self.open_only})
        self.notify("Done and dropped tasks hidden (o shows them)" if self.open_only else "Showing done and dropped tasks")
        self.poll()  # The status line.
        self._render_tree()

    def action_toggle_hidden(self) -> None:
        self.show_hidden = not self.show_hidden
        self._render_tree()

    def action_goto(self) -> None:
        alias = None
        resend: list[dict] = []
        on_agents = self.query_one(TabbedContent).active == "tab_agents"
        if on_agents:
            table = self.query_one("#agents", DataTable)
            if table.row_count:
                alias = table.coordinate_to_cell_key(table.cursor_coordinate).row_key.value
        elif self.query_one(TabbedContent).active == "tab_messages":
            m = self._msg_cursor()
            if not m:
                return
            # g on a delivered or closed message types it (again).
            resend = [m] if not messages.waiting(m) else []
            alias = m["to"]
            on_agents = True  # Deliver what's waiting for that agent; no task prompt.
        elif (self._current_key() or ("",))[0] in ("question", "decision"):
            q = self._question(self._current_key()[1]) or {}
            asked = q.get("asked_by", [])
            board = getattr(self, "answers", {}).get(q.get("id")) or {}
            # The asker that hasn't got the board answer yet, else the first open one.
            alias = next((a for a in asked if not self.records.get(a, {}).get("gone")
                          and board.get("answer") and a not in board.get("delivered", {})), None) \
                or next((a for a in asked if not self.records.get(a, {}).get("gone")), asked[0] if asked else None)
            on_agents = True  # Deliver what's waiting for that agent (its answers); no task prompt.
        else:
            t = self._selected_task()
            owners = t.get("owners", []) if t else []
            # Prefer an owner whose pane is still open.
            alias = next((o for o in owners if not self.records.get(o, {}).get("gone")), owners[0] if owners else None)
        r = self.records.get(alias) if alias else None
        task = None if on_agents else self._selected_task()
        if task and task.get("departed"):
            self.notify(f"{task['id']}'s agent isn't on this Mission anymore. Add it back with w, "
                        "or press a to start a new agent.", severity="warning")
            return
        if not r:
            if task:
                self.action_assign()  # Unowned task: offer to start one.
            else:
                self.notify("Select a task or an alert to jump to its agent", severity="warning")
            return
        if r.get("gone"):
            # The owner's pane has closed: nothing to deliver to or focus.
            if task and not on_agents:
                self.notify(f"{alias}'s pane is closed. Start a new agent for {task['id']}? "
                            "Its brief will include your notes.", severity="warning")
                self.action_assign()
            else:
                self.notify(f"{alias}'s pane is closed.", severity="warning")
            return
        owned = [t for t in self.graph.get("tasks", []) if alias in t.get("owners", [])]
        about = task if task and not on_agents else None
        try:
            plan = launch.plan_prompt(r, about, owned, self.graph, resend)
        except Exception as e:
            self.notify(f"Couldn't check {alias}: {e}", severity="error")
            return

        def done(choice: str | None) -> None:
            if not choice:
                return
            if choice == "type":
                try:
                    result = launch.type_prompt(r, plan)
                except Exception as e:
                    result = f"error:{e}"
                if result == "typed":
                    what = f"at {about['id']}" if about else "at what was waiting for it"
                    self.notify(f"Typed a prompt into {alias} pointing it {what}. Review it and press Enter.")
                elif result.startswith("busy:"):
                    self.notify(f"{alias} became {result[5:]}; nothing typed.", severity="warning")
                else:
                    self.notify(f"Couldn't type the prompt: {result[6:]}", severity="error")
            herdr.focus_pane(r["pane_id"])
            if not os.environ.get("HERDR_PANE_ID"):  # Popup: get out of the way. Docked: stay.
                self.exit()

        self.push_screen(GotoConfirm(r, about, plan), done)

    def action_notes(self) -> None:
        if self._on_missions_tab():
            self._mission_new()  # n means "new" on the Missions tab.
            return
        if self.query_one(TabbedContent).active != "tab_tasks":
            return
        key = self._current_key()
        if key and key[0] in ("question", "decision"):
            q = self._question(key[1])
            if q:
                def done(text: str | None) -> None:
                    if text:
                        questions.answer(q, text, missions.active())
                        _trigger_sync()
                        who = ", ".join(q.get("asked_by", [])) or "the agent"
                        self.notify(f"{q['id']} answered. g types it into {who}; the next rebuild applies it.")
                        self.poll()
                board = getattr(self, "answers", {}).get(q["id"]) or {}
                self.push_screen(AnswerEditor(q, board.get("answer", "")), done)
            return
        task = self._selected_task()
        if not task:
            self.notify("Select a task first", severity="warning")
            return
        self.push_screen(NotesEditor(task), lambda _: self.poll())

    def action_priority(self) -> None:
        if self.query_one(TabbedContent).active != "tab_tasks":
            return
        task = self._selected_task()
        if not task:
            self.notify("Select a task first", severity="warning")
            return

        def done(res: dict | None) -> None:
            if res is None or res["value"] == task.get("priority"):
                return
            mid = missions.active()
            if res["value"] is None:
                update_task(mid, task["id"], {}, ["priority"], None)
                self.notify(f"{task['id']}: priority cleared")
            else:
                update_task(mid, task["id"], {"priority": res["value"]}, [], None)
                self.notify(f"{task['id']}: P{res['value']}")
            self.poll()

        self.push_screen(PriorityEditor(task), done)

    def _search(self, tasks: list[dict]) -> list[dict]:
        """Tasks containing every word of the search, case-insensitively."""
        words = self.search.lower().split()
        concerns = {c["id"]: c.get("name", "") for c in self.graph.get("concerns", [])}
        tt = getattr(self, "task_tags", {})

        def text(t: dict) -> str:
            return " ".join([t["id"], t.get("title", ""), t.get("detail", ""), " ".join(t.get("owners", [])),
                             " ".join(t.get("projects", [])), concerns.get(t.get("concern_id"), ""),
                             " ".join("#" + x for x in tt.get(t["id"], [])), t.get("status", "")]).lower()
        return [t for t in tasks if all(w in text(t) for w in words)]

    def action_search(self) -> None:
        if self.query_one(TabbedContent).active != "tab_tasks":
            return
        before = self.search

        def live(q: str) -> None:
            self.search = q
            self._render_tree()
            self.poll()  # The status line.

        def done(q) -> None:
            self.search = q if q is not None else before
            self._render_tree()
            self.poll()
            self.query_one(Tree).focus()
        self.push_screen(SearchBox(self.search, live), done)

    def action_tag_filter(self) -> None:
        if self.query_one(TabbedContent).active != "tab_tasks":
            return
        tt = getattr(self, "task_tags", {})
        ids = {t["id"] for t in self.graph.get("tasks", [])}
        counts: dict[str, int] = {}
        for tid, tgs in tt.items():
            if tid in ids:
                for x in tgs:
                    counts[x] = counts.get(x, 0) + 1
        if not counts:
            self.notify("No tags on this Mission yet. Press # on a task to add one.", severity="warning")
            return
        untagged = len([i for i in ids if not tt.get(i)])

        def done(choice) -> None:
            if choice is None:
                return
            self.tag_filter = choice[0]
            self._render_tree()

        self.push_screen(TagFilter(counts, untagged, self.tag_filter), done)

    def action_tags(self) -> None:
        if self.query_one(TabbedContent).active != "tab_tasks":
            return
        task = self._selected_task()
        if not task:
            self.notify("Select a task first", severity="warning")
            return
        self.push_screen(TagEditor(task), lambda _: self.poll())

    def _selected_task(self) -> dict | None:
        """The task under the cursor, or the first task of a selected alert."""
        key_ = self._current_key()
        if self.query_one(TabbedContent).active != "tab_tasks" or not key_:
            return None
        kind, key = key_
        tasks = {t["id"]: t for t in self.graph.get("tasks", [])}
        if kind == "task":
            return tasks.get(key)
        if kind == "alert":
            ids = self.graph["alerts"][key].get("task_ids", [])
            unowned = [tasks[i] for i in ids if i in tasks and not tasks[i].get("owners")]
            return (unowned or [tasks[i] for i in ids if i in tasks] or [None])[0]
        return None

    def action_assign(self) -> None:
        task = self._selected_task()
        if not task:
            self.notify("Select a task (or an alert about one) first", severity="warning")
            return

        def done(result: dict | None) -> None:
            if result:
                self.notify(f"Agent started for {task['id']} in pane {result['pane_id']}. Prompt typed, not sent.")
                herdr.focus_pane(result["pane_id"])

        self.push_screen(LaunchAgent(task, self.graph), done)


def run() -> None:
    Board().run()
