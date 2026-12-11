"""Ingest new conversation, update per-agent records, rebuild the task graph.

Herdr may fire many hook processes at once. Each one enqueues its pane and then
tries to become the single worker; whoever holds the lock drains the queue.
"""

from __future__ import annotations

import hashlib
import json
import subprocess
import time
from functools import lru_cache
from pathlib import Path

from . import activity, herdr, llm, messages, missions, notes, questions, tags
from . import analyze
from .analyze import update_agent_record, update_graph
from .paths import file_lock, load_config, log, read_json, state_dir, write_json
from .transcript import digest_lines, find_transcript, read_new_lines

FINISHED = {"idle", "done", "blocked"}


# ---------------------------------------------------------------- queue

def enqueue(item: str) -> None:
    with file_lock(state_dir() / "queue.lock"):
        q = read_json(state_dir() / "queue.json", [])
        if item not in q:
            q.append(item)
        write_json(state_dir() / "queue.json", q)


def drain() -> list[str]:
    with file_lock(state_dir() / "queue.lock"):
        q = read_json(state_dir() / "queue.json", [])
        write_json(state_dir() / "queue.json", [])
    return q


def set_status(**kw) -> None:
    p = state_dir() / "status.json"
    s = read_json(p, {})
    s.update(kw)
    write_json(p, s)


def run_worker() -> bool:
    """Drain the queue if no other worker is running. Returns False if one was."""
    debounce = load_config()["debounce_seconds"]
    for _ in range(3):
        with file_lock(state_dir() / "worker.lock", blocking=False) as got:
            if not got:
                return False
            set_status(running=True, started_at=time.time(), phase="starting", error=None)
            try:
                while True:
                    time.sleep(debounce)
                    items = drain()
                    if not items:
                        break
                    process(items)
                set_status(running=False, last_run=time.time(), phase="idle")
            except Exception as e:  # Keep the board usable and say what broke.
                log(f"worker error: {e!r}")
                set_status(running=False, last_run=time.time(), phase="error", error=str(e))
        # An event may have arrived between our last drain and releasing the lock.
        if not read_json(state_dir() / "queue.json", []):
            break
    return True


# ---------------------------------------------------------------- agents

def _agent_path(session_id: str) -> Path:
    return state_dir() / "agents" / f"{session_id}.json"


def _alias(session_id: str) -> str:
    p = state_dir() / "aliases.json"
    a = read_json(p, {})
    if session_id not in a:
        a[session_id] = f"A{len(a) + 1}"
        write_json(p, a)
    return a[session_id]


@lru_cache(maxsize=256)
def _repo(cwd: str) -> tuple[str, str]:
    try:
        top = subprocess.run(
            ["git", "-C", cwd, "rev-parse", "--show-toplevel"],
            capture_output=True, text=True, timeout=5,
        ).stdout.strip()
    except (OSError, subprocess.SubprocessError):
        top = ""
    if not top:
        return Path(cwd).name, ""
    rel = str(Path(cwd).relative_to(top)) if cwd.startswith(top) else ""
    return Path(top).name, "" if rel == "." else rel


def _chunks(lines: list[tuple[str, int]], budget: int, end: int) -> list[tuple[str, int]]:
    """Split (digest line, transcript offset after it) pairs into budget-sized chunks.
    Each chunk comes with the offset to save once it has been read; the last one gets `end`."""
    out, cur, size, at = [], [], 0, 0
    for line, off in lines:
        if size + len(line) > budget and cur:
            out.append(("\n".join(cur), at))
            cur, size = [], 0
        cur.append(line[:budget])
        size += len(line) + 1
        at = off
    if cur:
        out.append(("\n".join(cur), end))
    return out


# A summary that comes back empty (it happens: e.g. every field "x") must not replace a good
# one or skip the conversation it was meant to cover.
SUMMARY_TRIES = 2         # calls per chunk before giving up on it for now
SUMMARY_ATTEMPTS = 3      # syncs that give up on the same lines before spook stops retrying them
BIG_CHUNK = 20_000


def _unusable(record, chunk_chars: int = 0) -> str | None:
    """Why this agent record can't be used, or None if it's fine."""
    if not isinstance(record, dict):
        return "no record returned"
    title, summary = (record.get("title") or "").strip(), (record.get("summary") or "").strip()
    if len(title) < 3 or len(summary) < 3:
        return f"empty summary (title {title!r}, summary {summary[:20]!r})"
    if chunk_chars >= BIG_CHUNK and not record.get("work_items") and len(summary) < 40:
        return f"no work items or summary from {chunk_chars:,} characters of conversation"
    return None


def summary_problems(mission: str | None = None) -> dict[str, str]:
    """alias -> why spook has no usable summary, for this Mission's open agents."""
    out = {}
    for sid in missions.members(mission):
        r = read_json(_agent_path(sid), {})
        if not r.get("alias") or r.get("gone"):
            continue
        why = (r.get("summary_error") or {}).get("reason") or r.get("error")
        if not why and r.get("record"):
            why = _unusable(r["record"])
        if why:
            out[r["alias"]] = why
    return out


def update_agent(a: dict, ws_labels: dict[str, str], retry: bool = False) -> bool:
    """Bring one agent's record up to date. Returns True if its record changed.
    retry: try lines that have already failed SUMMARY_ATTEMPTS times again (a full sync)."""
    cfg = load_config()
    sid = a["agent_session"]["value"]
    path = _agent_path(sid)
    rec = read_json(path, {})
    cwd = a.get("cwd") or a.get("foreground_cwd") or ""
    repo, rel = _repo(cwd) if cwd else ("?", "")
    rec.update(
        session_id=sid,
        alias=_alias(sid),
        pane_id=a["pane_id"],
        workspace_id=a["workspace_id"],
        workspace=ws_labels.get(a["workspace_id"], a["workspace_id"]),
        cwd=cwd,
        repo=repo,
        path_in_repo=rel,
        agent_status=a.get("agent_status"),
        terminal_title=a.get("terminal_title_stripped"),
        agent_kind=a.get("agent") or (a.get("agent_session") or {}).get("agent"),
        herdr_socket=herdr.session_socket(),
    )
    tpath = find_transcript(sid, cwd, session_path(a))
    if not tpath:
        rec["error"] = "transcript not found"
        write_json(path, rec)
        return False
    rec["transcript"] = str(tpath)

    raw, new_offset = read_new_lines(tpath, rec.get("offset", 0))
    digest: list[tuple[str, int]] = []
    for line, off in raw:
        d, title = digest_lines([line])
        if title:
            rec["ai_title"] = title
        digest += [(x, off) for x in d]
    rec.pop("error", None)
    if not digest:
        rec["offset"] = new_offset
        rec.pop("summary_error", None)
        write_json(path, rec)
        return False

    err = rec.get("summary_error")
    if err and not retry and err.get("attempts", 0) >= SUMMARY_ATTEMPTS and new_offset <= err.get("size", 0):
        write_json(path, rec)  # Gave up on these lines; wait for new ones or a full sync.
        return False

    if "first_ask" not in rec:
        first = next((d for d, _ in digest if d.startswith("\n## USER")), None)
        rec["first_ask"] = first.split("\n", 2)[-1] if first else None

    chunks = _chunks(digest, llm.input_budget("agent", cfg["digest_budget_chars"]), new_offset)
    if not rec.get("record") or _unusable(rec["record"]):
        rec.pop("record", None)
        skipped = max(0, len(chunks) - cfg["max_backfill_chunks"])
        if skipped:
            log(f"{rec['alias']} backfill: skipping {skipped} older chunks")
        chunks = chunks[skipped:]

    meta = {k: rec.get(k) for k in ("alias", "workspace", "repo", "path_in_repo", "cwd", "ai_title")}
    changed = False
    for i, (chunk, end) in enumerate(chunks, 1):
        what = f"{rec['alias']} {rec['workspace']}" + (f" (part {i}/{len(chunks)})" if len(chunks) > 1 else "")
        set_status(phase=f"reading {what}")
        for attempt in range(1, SUMMARY_TRIES + 1):
            out = update_agent_record(rec.get("record"), meta, chunk, rec.get("first_ask"), what)
            why = _unusable(out, len(chunk))
            if not why:
                break
            activity.record("call_reject", id=analyze.last_call_id, error=f"unusable answer: {why}")
            log(f"{what}: unusable summary ({why}), try {attempt}/{SUMMARY_TRIES}")
        if why:
            # Keep the last good record and the offset it covers; a later sync tries again.
            same = err and err.get("offset") == rec.get("offset", 0)
            rec["summary_error"] = {"reason": why, "at": time.time(), "part": what,
                                    "attempts": (err.get("attempts", 0) if same else 0) + 1,
                                    "offset": rec.get("offset", 0), "size": new_offset}
            write_json(path, rec)
            log(f"{rec['alias']}: no usable summary after {SUMMARY_TRIES} tries ({why}); keeping the previous one")
            return changed
        rec["record"] = out
        rec["offset"] = end  # Progress is saved per part: a failure later doesn't redo this one.
        rec["updated_at"] = time.time()
        rec.pop("summary_error", None)
        err = None
        write_json(path, rec)
        changed = True
    log(f"{rec['alias']} updated from {len(digest)} digest lines")
    return True


def mission_records(mission: str | None = None) -> list[dict]:
    """Records of this Mission's agents, including ones whose pane has closed."""
    mem = missions.members(mission)
    out = []
    for sid in mem:
        r = read_json(_agent_path(sid), {})
        if r.get("record") or r.get("summary_error"):  # Unreadable agents still show, flagged.
            r.setdefault("record", {})
            out.append(r)
    return sorted(out, key=lambda r: int(r["alias"][1:]))


# ---------------------------------------------------------------- the human's decisions (per Mission)

def _md(mission: str | None):
    return missions.mission_dir(mission)


def load_trash(mission: str | None = None) -> dict[str, dict]:
    """task id -> {"task": snapshot, "trashed_at": ts}"""
    return read_json(_md(mission) / "trash.json", {})


def save_trash(trash: dict[str, dict], mission: str | None = None) -> None:
    write_json(_md(mission) / "trash.json", trash)


def trash_task(task_id: str, mission: str | None = None, by: str | None = None,
               moved_to: str | None = None) -> bool:
    d = _md(mission)
    with file_lock(d / "graph.lock"):
        g = read_json(d / "graph.json", {})
        task = next((t for t in g.get("tasks", []) if t["id"] == task_id), None)
        if not task:
            return False
        trash = load_trash(mission)
        trash[task_id] = {"task": task, "trashed_at": time.time(),
                          **({"by": by} if by else {}), **({"moved_to": moved_to} if moved_to else {})}
        save_trash(trash, mission)
        g["tasks"] = [t for t in g["tasks"] if t["id"] != task_id]
        _drop_orphan_questions(g, set(trash))
        write_graph(d / "graph.json", g)
    return True


def restore_task(task_id: str, mission: str | None = None) -> bool:
    d = _md(mission)
    with file_lock(d / "graph.lock"):
        trash = load_trash(mission)
        entry = trash.pop(task_id, None)
        if not entry:
            return False
        g = read_json(d / "graph.json", {})
        g.setdefault("tasks", []).append(entry["task"])
        write_graph(d / "graph.json", g)
        save_trash(trash, mission)
    return True


def delete_forever(task_id: str, mission: str | None = None) -> bool:
    d = _md(mission)
    with file_lock(d / "graph.lock"):
        trash = load_trash(mission)
        if trash.pop(task_id, None) is None:
            return False
        save_trash(trash, mission)
        added = load_added(mission)
        if added.pop(task_id, None) is not None:
            write_json(d / "added_tasks.json", added)
    return True


def load_overrides(mission: str | None = None) -> dict[str, dict]:
    """task id -> {"status", "prev", "at", "by"?}: statuses set explicitly, by the human
    with `c` (no "by") or by an agent with `spook task done/reopen` ("by": its alias)."""
    return read_json(_md(mission) / "status_overrides.json", {})


def toggle_done(task_id: str, mission: str | None = None) -> str | None:
    """Mark a task done by hand, or reopen it. Returns the new status."""
    d = _md(mission)
    with file_lock(d / "graph.lock"):
        g = read_json(d / "graph.json", {})
        task = next((t for t in g.get("tasks", []) if t["id"] == task_id), None)
        if not task:
            return None
        ov = load_overrides(mission)
        if task["status"] in ("done", "dropped"):
            mine = ov.get(task_id)
            if mine and mine["status"] == "done" and not mine.get("by"):
                ov.pop(task_id)  # Undo my own close: back to what it was.
                task["status"] = mine.get("prev") or "open"
            else:
                ov[task_id] = {"status": "open", "prev": task["status"], "at": time.time()}
                task["status"] = "open"
        else:
            ov[task_id] = {"status": "done", "prev": task["status"], "at": time.time()}
            task["status"] = "done"
        write_json(d / "status_overrides.json", ov)
        write_graph(d / "graph.json", g)
        return task["status"]


def load_added(mission: str | None = None) -> dict[str, dict]:
    """task id -> {"title", "detail", "depends_on", "added_by", "at"}: tasks put on the
    board explicitly (`spook task add`). The model can't drop or rename them."""
    return read_json(_md(mission) / "added_tasks.json", {})


def _next_task_id(d, graph: dict) -> str:
    used = [t["id"] for t in graph.get("tasks", [])]
    used += list(read_json(d / "trash.json", {})) + list(read_json(d / "added_tasks.json", {}))
    nums = [int(x[1:]) for x in used if x[:1] == "T" and x[1:].isdigit()]
    return f"T{max(nums, default=0) + 1}"


def _concern_id(g: dict, concern: str) -> str:
    """The id of the concern with this name or id, creating it if there's none."""
    g.setdefault("concerns", [])
    c = next((c for c in g["concerns"] if concern.lower() in (c["id"].lower(), c["name"].lower())), None)
    if c:
        return c["id"]
    cid = f"C{max([int(c['id'][1:]) for c in g['concerns'] if c['id'][1:].isdigit()], default=0) + 1}"
    g["concerns"].append({"id": cid, "name": concern, "description": "", "crosscutting": False})
    return cid


EDITABLE = ("title", "detail", "concern", "owners", "depends_on", "priority")
# Only people set a priority (P0 highest); the model never does.
HUMAN_ONLY = ("priority",)


def parse_priority(text) -> int | None:
    """"2", "P2" or 2 -> 2; None when it isn't a whole number from 0 up."""
    t = str(text).strip().upper().removeprefix("P")
    return int(t) if t.isdigit() else None


# When each task was added and last changed. Kept beside the graph (not in it), so the
# model never sees or rewrites it; every graph write goes through write_graph.
TIMED_FIELDS = ("title", "status", "owners", "depends_on", "detail", "concern_id", "priority")


def _task_sig(t: dict) -> str:
    return hashlib.sha1(json.dumps([t.get(f) for f in TIMED_FIELDS], sort_keys=True).encode()).hexdigest()[:16]


def load_task_times(mission: str | None = None) -> dict[str, dict]:
    """task id -> {"added": ts | None, "modified": ts | None, "sig"}. None: before spook tracked it."""
    return read_json(_md(mission) / "task_times.json", {})


def write_graph(path: Path, g: dict) -> None:
    tp = path.parent / "task_times.json"
    times = read_json(tp, None)
    if times is None:
        # First time: tasks already on the board predate tracking; a new Mission's are new.
        legacy = {t["id"] for t in read_json(path, {}).get("tasks", [])}
        times = {}
    else:
        legacy = set()
    now, changed = time.time(), False
    for t in g.get("tasks", []):
        sig, e = _task_sig(t), times.get(t["id"])
        if e is None:
            when = None if t["id"] in legacy else now
            times[t["id"]] = {"added": when, "modified": when, "sig": sig}
            changed = True
        elif e.get("sig") != sig:
            e.update(sig=sig, modified=now)
            changed = True
    if changed or not tp.exists():
        write_json(tp, times)
    write_json(path, g)


def load_edits(mission: str | None = None) -> dict[str, dict]:
    """task id -> {field: {"value", "by", "at"}}: fields set explicitly with
    `spook task update`. They win over the model until released."""
    return read_json(_md(mission) / "task_edits.json", {})


def _apply_edits(tasks: list[dict], g: dict, edits: dict) -> None:
    for t in tasks:
        for field, e in edits.get(t["id"], {}).items():
            if field == "concern":
                t["concern_id"] = _concern_id(g, e["value"])
            else:
                t[field] = e["value"]


def update_task(mission: str, task_id: str, changes: dict, release: list[str], by: str | None) -> dict | None:
    """Set fields on a task (and keep them through rebuilds), or hand them back to the
    model (release). changes: field -> value, fields from EDITABLE. Returns the task."""
    d = _md(mission)
    with file_lock(d / "graph.lock"):
        g = read_json(d / "graph.json", {})
        task = next((t for t in g.get("tasks", []) if t["id"] == task_id), None)
        if not task:
            return None
        edits = load_edits(mission)
        mine = edits.setdefault(task_id, {})
        for f in release:
            mine.pop(f, None)
            if f in HUMAN_ONLY:  # Nobody else would ever clear it.
                task.pop(f, None)
        for f, v in changes.items():
            mine[f] = {"value": v, "by": by, "at": time.time()}
        if not mine:
            edits.pop(task_id)
        _apply_edits([task], g, {task_id: {f: mine[f] for f in changes}})
        write_json(d / "task_edits.json", edits)
        write_graph(d / "graph.json", g)
        return task


def add_task(mission: str, title: str, detail: str = "", depends_on: list[str] | None = None,
             concern: str | None = None, added_by: str = "cli") -> tuple[str, list[str]]:
    """Put a task on a Mission's board now. Returns (task id, unknown dependency ids)."""
    d = _md(mission)
    with file_lock(d / "graph.lock"):
        g = read_json(d / "graph.json", {})
        g.setdefault("tasks", [])
        g.setdefault("concerns", [])
        g.setdefault("alerts", [])
        ids = {t["id"] for t in g["tasks"]}
        deps = list(dict.fromkeys(depends_on or []))
        unknown = [x for x in deps if x not in ids]
        deps = [x for x in deps if x in ids]  # A typo would otherwise stick to the task for good.
        cid = _concern_id(g, concern) if concern else "_"
        tid = _next_task_id(d, g)
        g["tasks"].append({
            "id": tid, "title": title, "status": "open", "concern_id": cid, "projects": [],
            "owners": [], "depends_on": deps, "detail": detail,
            "evidence": f"Added by {added_by} with `spook task add`.",
        })
        added = load_added(mission)
        added[tid] = {"title": title, "detail": detail, "depends_on": deps, "added_by": added_by, "at": time.time()}
        write_json(d / "added_tasks.json", added)
        write_graph(d / "graph.json", g)
    return tid, unknown


def set_task_status(task_id: str, status: str, mission: str, by: str) -> str | None:
    """An agent marks a task done or reopens it (`spook task done/reopen`). Kept like the
    human's own decisions. Returns the previous status, or None if there's no such task."""
    d = _md(mission)
    with file_lock(d / "graph.lock"):
        g = read_json(d / "graph.json", {})
        task = next((t for t in g.get("tasks", []) if t["id"] == task_id), None)
        if not task:
            return None
        prev = task["status"]
        ov = load_overrides(mission)
        ov[task_id] = {"status": status, "prev": prev, "at": time.time(), "by": by}
        task["status"] = status
        write_json(d / "status_overrides.json", ov)
        write_graph(d / "graph.json", g)
        return prev


def release_status(task_id: str, mission: str) -> bool:
    """Hand a task's status back to the model."""
    d = _md(mission)
    with file_lock(d / "graph.lock"):
        ov = load_overrides(mission)
        if ov.pop(task_id, None) is None:
            return False
        write_json(d / "status_overrides.json", ov)
        return True


def load_dismissed(mission: str | None = None) -> dict[str, dict]:
    """alert id -> {"alert": snapshot, "at"}: alerts the human dismissed."""
    return read_json(_md(mission) / "dismissed_alerts.json", {})


def _ensure_alert_ids(alerts: list[dict], taken: set[str]) -> None:
    """Give alerts without an id (or with a duplicate one) a fresh L<n> id, in place."""
    nums = [int(x[1:]) for x in taken | {a.get("id", "") for a in alerts} if x[:1] == "L" and x[1:].isdigit()]
    n = max(nums, default=0)
    seen = set()
    for a in alerts:
        if not a.get("id") or a["id"] in seen:
            n += 1
            a["id"] = f"L{n}"
        seen.add(a["id"])


def dismiss_alert(index: int, text: str, mission: str | None = None) -> str | None:
    """Dismiss the alert at this position (checked against its text, in case the graph
    changed). Returns its id."""
    d = _md(mission)
    with file_lock(d / "graph.lock"):
        g = read_json(d / "graph.json", {})
        alerts = g.get("alerts", [])
        if index >= len(alerts) or alerts[index].get("text") != text:
            return None
        dis = load_dismissed(mission)
        _ensure_alert_ids(alerts, set(dis))
        a = alerts.pop(index)
        dis[a["id"]] = {"alert": a, "at": time.time()}
        write_json(d / "dismissed_alerts.json", dis)
        write_graph(d / "graph.json", g)
        return a["id"]


def restore_alert(alert_id: str, mission: str | None = None) -> bool:
    d = _md(mission)
    with file_lock(d / "graph.lock"):
        dis = load_dismissed(mission)
        e = dis.pop(alert_id, None)
        if not e:
            return False
        g = read_json(d / "graph.json", {})
        g.setdefault("alerts", []).append(e["alert"])
        write_graph(d / "graph.json", g)
        write_json(d / "dismissed_alerts.json", dis)
        return True


def board_panes() -> set[str]:
    return set(read_json(state_dir() / "board_panes.json", {}))


# ---------------------------------------------------------------- main step

def session_path(a: dict) -> str | None:
    """The transcript path herdr reported with an agent's session, if any."""
    sess = a.get("agent_session") or {}
    return sess.get("path") or sess.get("agent_session_path") or None


def live_agents() -> list[dict]:
    """Agents herdr reports with a session id (Claude Code, and Antigravity with herdr's
    antigravity-cli integration), minus spook's own board panes."""
    panes = board_panes()
    return [a for a in herdr.agents()
            if (a.get("agent_session") or {}).get("value") and a["pane_id"] not in panes]


def mark_gone(live_all: list[dict] | None = None) -> list[str]:
    """Flag agents whose session herdr no longer has (pane, tab or workspace closed, or
    Claude exited). They stay in their Missions' graphs as "closed". Returns the aliases
    that just closed."""
    if live_all is None:
        live_all = live_agents()
    live_ids = {a["agent_session"]["value"] for a in live_all}
    # Only this herdr session's agents: another session's agents aren't in its list,
    # and they haven't closed.
    records = [(p, r) for p in (state_dir() / "agents").glob("*.json")
               if herdr.same_session((r := read_json(p, {})).get("herdr_socket"))]
    if not live_ids and any(not r.get("gone") for _, r in records):
        # herdr lists no agents at all, yet some here were open. More likely herdr is
        # starting or restarting than everything closing at once: change nothing.
        log(f"herdr ({herdr.session_socket()}) lists no agents; not marking any closed")
        return []
    closed = []
    for p, r in records:
        gone = r.get("session_id") not in live_ids
        if r.get("gone") != gone:
            r["gone"] = gone
            write_json(p, r)
            if gone:
                closed.append(r.get("alias", "?"))
    return closed


def _spook_started_panes() -> set[str]:
    """Panes of agents spook started for a task (a, or g on an unowned task), on any Mission."""
    return {p for mid in missions.all_missions() for p in read_json(_md(mid) / "launches.json", {})}


def _heirs(records: list[dict]) -> dict[str, str]:
    """workspace id -> the open agent that takes over closed agents' tasks there: the
    workspace's original agent (not one spook started), earliest first."""
    started = _spook_started_panes()
    heirs: dict[str, str] = {}
    for r in sorted((r for r in records if not r.get("gone")),
                    key=lambda r: (r.get("pane_id") in started, int(r["alias"][1:]))):
        heirs.setdefault(r.get("workspace_id"), r["alias"])
    return heirs


def _take_over(tasks: list[dict], records: list[dict]) -> dict[str, dict]:
    """Move tasks off closed agents, in place. A task keeps its open owners; if it has
    none, the closed owner's workspace heir takes it, or it becomes unowned.
    Returns task id -> {"from": [aliases], "to": alias or None} for what changed."""
    by_alias = {r["alias"]: r for r in records}
    heirs = _heirs(records)
    changed = {}
    for t in tasks:
        owners = t.get("owners", [])
        closed = [o for o in owners if by_alias.get(o, {}).get("gone")]
        if not closed:
            continue
        keep = [o for o in owners if o not in closed]
        to = None
        if not keep:
            to = heirs.get(by_alias[closed[0]].get("workspace_id"))
            keep = [to] if to else []
        t["owners"] = keep
        changed[t["id"]] = {"from": closed, "to": to}
    return changed


def load_takeovers(mission: str | None = None) -> dict[str, dict]:
    """task id -> {"from", "to", "at"}: tasks moved off agents that closed."""
    return read_json(_md(mission) / "takeovers.json", {})


def _record_takeovers(mission: str, changed: dict[str, dict]) -> None:
    if not changed:
        return
    tk = load_takeovers(mission)
    for tid, c in changed.items():
        prev = tk.get(tid, {})
        tk[tid] = {"from": sorted(set(prev.get("from", [])) | set(c["from"]), key=lambda a: int(a[1:])),
                   "to": c["to"] if c["to"] or not prev else prev.get("to"), "at": time.time()}
    write_json(_md(mission) / "takeovers.json", tk)


def reassign_closed(mission: str) -> dict[str, dict]:
    """Apply the takeover rule to a Mission's graph now (no model call)."""
    d = _md(mission)
    records = mission_records(mission)
    with file_lock(d / "graph.lock"):
        g = read_json(d / "graph.json", {})
        changed = _take_over([t for t in g.get("tasks", []) if not t.get("departed")], records)
        if changed:
            write_graph(d / "graph.json", g)
            _record_takeovers(mission, changed)
    for tid, c in changed.items():
        log(f"[{mission}] {tid}: {', '.join(c['from'])} closed -> {c['to'] or 'unowned'}")
    return changed


def process(items: list[str]) -> None:
    activity.record("sync", items=items)
    activity.trim()
    ws_labels = {w["workspace_id"]: w.get("label") or w["workspace_id"] for w in herdr.workspaces()}
    live_all = live_agents()
    missions.follow_sessions(live_all)
    on_a_mission = missions.all_member_sessions()
    live = [a for a in live_all if a["agent_session"]["value"] in on_a_mission]
    everything = "*" in items
    todo = [a for a in live if everything or a["pane_id"] in items]

    for a in todo:
        try:
            update_agent(a, ws_labels, retry=everything)
        except Exception as e:
            log(f"agent {a['pane_id']} failed: {e!r}")
            set_status(error=f"{a['pane_id']}: {e}")

    mark_gone(live_all)
    for mid in missions.all_missions():
        reassign_closed(mid)

    # Each Mission rebuilds only if its agents or membership changed (fingerprint).
    for mid in missions.all_missions():
        try:
            rebuild_graph(mid, force="full" in items, full="full" in items)
            sweep_stale(mid)
        except Exception as e:
            log(f"mission {mid} rebuild failed: {e!r}")
            set_status(error=f"{missions.info(mid)['name']}: {e}")


def _fingerprint(records: list[dict], mission: str) -> str:
    info = missions.info(mission)
    key = [(r["session_id"], r.get("updated_at"), r.get("gone")) for r in records]
    key += [sorted(missions.members(mission)), info.get("scope", "")]
    key += [sorted(summary_problems(mission).items())]
    # The human's notes and tags feed the graph, so changing them warrants a rebuild.
    key += [notes.load(mission), tags.load(mission)]
    # Answers given on the board are decisions the graph has to take in.
    key += [{q: (a.get('answer'), a.get('settled')) for q, a in questions.load(mission).items()}]
    # Which other Missions share these agents (and their scopes) decides what belongs here.
    aset = {r["alias"] for r in records}
    key += [[(o, missions.info(o).get("scope", "")) for o in _shared_missions(mission, aset)]]
    # A new graph prompt or schema (a spook update) rebuilds too, so it takes effect without waiting for agents.
    key += [hashlib.sha1((analyze.GRAPH_SYSTEM + json.dumps(analyze.GRAPH_SCHEMA, sort_keys=True)).encode()).hexdigest()]
    return hashlib.sha1(json.dumps(key, sort_keys=True).encode()).hexdigest()


MAX_ELSEWHERE = 150  # Tasks listed per other Mission, to bound the prompt.


def _shared_missions(mid: str, aliases: set[str]) -> list[str]:
    """Other Missions that have any of these agents (by alias) on them."""
    amap = read_json(state_dir() / "aliases.json", {})
    out = []
    for other in missions.all_missions():
        if other != mid and aliases & {amap.get(s) for s in missions.members(other)}:
            out.append(other)
    return out


def work_elsewhere(mid: str, aliases: set[str]) -> list[dict]:
    """For agents also on other Missions: those Missions and the tasks there that the agents own
    (or nobody owns), so this Mission's graph doesn't copy work that's tracked there."""
    out = []
    for other in _shared_missions(mid, aliases):
        info = missions.info(other)
        g = read_json(_md(other) / "graph.json", {})
        ts = [{"id": t["id"], "title": t["title"], "status": t["status"], "owners": t.get("owners", [])}
              for t in g.get("tasks", []) if not t.get("owners") or aliases & set(t.get("owners", []))]
        out.append({"mission": other, "name": info.get("name"), "scope": info.get("scope") or "(none)",
                    "tasks": ts[-MAX_ELSEWHERE:]})
    return out


def _drop_orphan_questions(g: dict, gone: set[str]) -> None:
    """Open questions only about tasks that left the board (trashed or moved) go with them."""
    keep = []
    for q in g.get("questions", []) or []:
        ids = q.get("task_ids", [])
        if q.get("status") != "answered" and ids and set(ids) <= gone:
            continue
        q["task_ids"] = [x for x in ids if x not in gone] or ids
        keep.append(q)
    g["questions"] = keep


def _split_departed(tasks: list[dict], member_aliases: set[str]) -> tuple[list[dict], list[dict]]:
    """(active, departed): departed = owned only by agents no longer on the Mission."""
    active, departed = [], []
    for t in tasks:
        owners = set(t.get("owners", []))
        if owners and not owners & member_aliases:
            departed.append({**t, "departed": True})
        else:
            t = dict(t)
            t.pop("departed", None)
            active.append(t)
    return active, departed


def _h(x) -> str:
    return hashlib.sha1(json.dumps(x, sort_keys=True, default=str).encode()).hexdigest()[:12]


def _input_digests(records: list[dict], mid: str, info: dict, elsewhere: list[dict]) -> dict:
    """A fingerprint per input item, so the next rebuild can tell the model exactly what changed."""
    return {
        "agents": {r["alias"]: _h([r.get("updated_at"), r.get("gone")]) for r in records},
        "notes": {t: _h(v) for t, v in notes.load(mid).items() if v},
        "tags": {t: _h(v) for t, v in tags.load(mid).items() if v},
        "edits": {t: _h(v) for t, v in load_edits(mid).items()},
        "statuses": {t: _h(v) for t, v in load_overrides(mid).items()},
        "added": {t: _h(v) for t, v in load_added(mid).items()},
        "answers": {q: _h([a.get("answer"), a.get("settled")]) for q, a in questions.load(mid).items()},
        "trash": {t: "" for t in load_trash(mid)},
        "dismissed_alerts": {a: "" for a in load_dismissed(mid)},
        "other_missions": {"all": _h(elsewhere)},
        "scope": {"scope": _h(info.get("scope", ""))},
        "prompt": {"graph": _h([analyze.GRAPH_SYSTEM, analyze.PATCH_RULES, analyze.GRAPH_SCHEMA,
                                analyze.GRAPH_PATCH_SCHEMA])},
    }


def _what_changed(old: dict, new: dict) -> dict:
    """{kind: [keys added, changed or removed]} between two digest sets; empty kinds left out."""
    out = {}
    for kind, cur in new.items():
        was = old.get(kind) or {}
        keys = sorted(k for k in set(cur) | set(was) if cur.get(k) != was.get(k))
        if keys:
            out[kind] = keys
    return out


FULL_EVERY = 7 * 86400  # A full rewrite at least weekly anyway, against slow drift.


def _apply_patch(prev_tasks: list[dict], prev: dict, patch: dict, reserved: list[str]) -> dict:
    """The previous graph with the model's changes applied."""
    def merge(old: list[dict], up: list[dict], rm: list[str]) -> list[dict]:
        by = {x["id"]: x for x in old}
        order = [x["id"] for x in old]
        for i in rm or []:
            by.pop(i, None)
        for x in up or []:
            if x.get("id") not in by:
                order.append(x["id"])
            by[x["id"]] = x
        return [by[i] for i in dict.fromkeys(order) if i in by]
    tasks = merge(prev_tasks, patch.get("tasks_upsert"), patch.get("tasks_remove"))
    concerns = merge(prev.get("concerns", []), patch.get("concerns_upsert"), patch.get("concerns_remove"))
    qs = merge(prev.get("questions", []) or [], patch.get("questions_upsert"), patch.get("questions_remove"))
    ids = {t["id"] for t in tasks} | set(reserved)
    for t in tasks:
        t["depends_on"] = [x for x in t.get("depends_on", []) if x in ids and x != t["id"]]
    for q in qs:
        q["task_ids"] = [x for x in q.get("task_ids", []) if x in ids]
    known = {c["id"] for c in concerns}
    for cid in dict.fromkeys(t.get("concern_id") for t in tasks):
        if cid and cid not in known:  # The model forgot to add it: a plain one, named by its id.
            concerns.append({"id": cid, "name": cid, "description": "", "crosscutting": False})
            known.add(cid)
    used = {t.get("concern_id") for t in tasks}
    return {"concerns": [c for c in concerns if c["id"] in used], "tasks": tasks, "questions": qs,
            "alerts": patch.get("alerts", []), "closed_messages": patch.get("closed_messages", [])}


def _next_id(prefix: str, ids) -> str:
    nums = [int(x[1:]) for x in ids if str(x)[:1] == prefix and str(x)[1:].isdigit()]
    return f"{prefix}{max(nums, default=0) + 1}"


CHANGE_LOG_MAX = 2000  # Lines kept in each Mission's changes.jsonl.
LOGGED_FIELDS = ("title", "status", "owners", "depends_on", "concern_id", "detail", "priority")


def _log_changes(mid: str, before: list[dict], after: list[dict], mode: str, why: dict | None) -> dict:
    """Append what a rebuild did to the board to missions/<id>/changes.jsonl; returns the entry."""
    a, b = {t["id"]: t for t in before}, {t["id"]: t for t in after}
    changed = {}
    for i in set(a) & set(b):
        fs = {}
        for f in LOGGED_FIELDS:
            if a[i].get(f) != b[i].get(f):
                fs[f] = [a[i].get(f), b[i].get(f)] if f != "detail" else None
        if fs:
            changed[i] = fs
    entry = {"at": time.time(), "mode": mode, "added": sorted(set(b) - set(a)), "removed": sorted(set(a) - set(b)),
             "changed": changed, **({"why": why} if why else {})}
    path = _md(mid) / "changes.jsonl"
    try:
        lines = path.read_text().splitlines()[-(CHANGE_LOG_MAX - 1):] if path.exists() else []
        lines.append(json.dumps(entry))
        path.write_text("\n".join(lines) + "\n")
    except OSError:
        pass
    return entry


def load_changes(mission: str | None = None, task_id: str | None = None, limit: int = 20) -> list[dict]:
    path = _md(mission) / "changes.jsonl"
    out = []
    if path.exists():
        for line in reversed(path.read_text().splitlines()):
            try:
                e = json.loads(line)
            except ValueError:
                continue
            if task_id is None or task_id in e.get("changed", {}) or task_id in e.get("added", []) \
                    or task_id in e.get("removed", []):
                out.append(e)
                if len(out) >= limit:
                    break
    return out


def rebuild_graph(mission: str | None = None, force: bool = False, full: bool = False) -> None:
    mid = mission or missions.active()
    d = _md(mid)
    info = missions.info(mid)
    records = mission_records(mid)
    gpath = d / "graph.json"
    prev = read_json(gpath, {})
    fp = _fingerprint(records, mid)
    if not force and prev.get("fingerprint") == fp:
        return
    # Membership, not summaries: a member whose current session has no transcript yet
    # (fresh after /clear) has no record but is still on the Mission.
    aliases = read_json(state_dir() / "aliases.json", {})
    member_aliases = {r["alias"] for r in records}
    member_aliases |= {aliases[s] for s in missions.members(mid) if s in aliases}
    active_prev, departed = _split_departed(prev.get("tasks", []), member_aliases)
    if not records:
        # Never empty a Mission: keep what's there, just flag tasks whose agents left.
        if prev:
            with file_lock(d / "graph.lock"):
                cur = read_json(gpath, {})
                a2, d2 = _split_departed(cur.get("tasks", []), member_aliases)
                cur.update(tasks=a2 + d2, fingerprint=fp)
                write_graph(gpath, cur)
        return
    set_status(phase=f"[{info['name']}] rebuilding task graph from {len(records)} agents")
    launches = read_json(d / "launches.json", {})
    problems = summary_problems(mid)
    agents_in = [
        {
            "id": r["alias"],
            "workspace": r["workspace"],
            "repo": r["repo"],
            "path_in_repo": r["path_in_repo"],
            "herdr_status": "closed" if r.get("gone") else r.get("agent_status"),
            "launched_for_task": (launches.get(r.get("pane_id")) or {}).get("task_id"),
            **({"summary_problem": problems[r["alias"]]} if r["alias"] in problems else {}),
            **r["record"],
        }
        for r in records
    ]
    previous = {"concerns": prev.get("concerns", []), "tasks": active_prev, "questions": prev.get("questions", []),
                "alerts": prev.get("alerts", [])} if prev else None
    trashed = [{"id": tid, "title": e["task"]["title"], "status": e["task"]["status"],
                **({"moved_to_mission": e["moved_to"]} if e.get("moved_to") else {})}
               for tid, e in load_trash(mid).items()]
    overrides = [
        {"id": tid, "status": o["status"], "set_by": o.get("by") or "the human",
         "set_at": time.strftime("%Y-%m-%d %H:%M", time.localtime(o["at"]))}
        for tid, o in load_overrides(mid).items()
    ]
    reserved = sorted({t["id"] for t in departed})
    added_in = [{"id": tid, "title": a["title"], "detail": a.get("detail", ""), "depends_on": a.get("depends_on", []),
                 "added_by": a.get("added_by")} for tid, a in load_added(mid).items() if tid not in reserved]
    edits_in = [{"id": tid, **{f: e["value"] for f, e in fields.items()},
                 "set_by": sorted({e.get("by") or "the human" for e in fields.values()})}
                for tid, fields in load_edits(mid).items() if tid not in reserved]
    dismissed_in = [{"id": aid, "text": e["alert"]["text"]} for aid, e in load_dismissed(mid).items()]
    notes_in = [{"task": tid, "at": time.strftime("%Y-%m-%d %H:%M", time.localtime(n["at"])), "text": n["text"]}
                for tid, ns in notes.load(mid).items() for n in ns]
    tags_in = {tid: ts for tid, ts in tags.load(mid).items() if ts}
    answers_in = [{"id": qid, "question": a["question"], "answer": a.get("answer", ""), "settled": a.get("settled", False),
                   "at": time.strftime("%Y-%m-%d %H:%M", time.localtime(a["at"]))}
                  for qid, a in questions.load(mid).items()]
    started = time.time()
    elsewhere = work_elsewhere(mid, {r["alias"] for r in records})
    digests = _input_digests(records, mid, info, elsewhere)
    changed = _what_changed(prev.get("input_digests") or {}, digests)
    # A patch (only what changed) unless there's nothing to patch, the rules or scope changed, or
    # it's asked for or overdue. Patches are fast and don't reword the rest of the board.
    use_full = (full or not prev or not prev.get("input_digests") or "prompt" in changed or "scope" in changed
                or time.time() - (prev.get("full_at") or 0) > FULL_EVERY)
    patch = None
    if not use_full:
        all_ids = [t["id"] for t in prev.get("tasks", [])] + list(load_trash(mid)) + list(load_added(mid)) + reserved
        patch = {"changed": {k: v for k, v in changed.items() if k != "prompt"},
                 "next_task_id": _next_id("T", all_ids),
                 "next_question_id": _next_id("Q", [q["id"] for q in prev.get("questions", []) or []]
                                              + list(questions.load(mid)))}
    out = update_graph(agents_in, previous, trashed, overrides, info.get("scope", ""), reserved,
                       f"[{info['name']}] task {'graph update' if patch else 'graph'} from {len(records)} agents",
                       added_in, edits_in, dismissed_in, notes_in, tags_in, answers_in, elsewhere,
                       [{"id": m["id"], "from": m["from"], "to": m["to"], "task": m.get("task"), "text": m["text"],
                         "left": time.strftime("%Y-%m-%d %H:%M", time.localtime(m["at"]))}
                        for m in messages.pending(mid)], patch)
    graph = _apply_patch(active_prev, prev, out, reserved) if patch else out
    graph.update(fingerprint=fp, updated_at=time.time(), input_digests=digests,
                 full_at=prev.get("full_at") if patch else time.time(),
                 swept_at=prev.get("swept_at"), stale_closed=prev.get("stale_closed") or {},
                 stale_checks=prev.get("stale_checks") or {})
    with file_lock(d / "graph.lock"):
        # The model call takes a while; apply trash/restore done meanwhile.
        trash = load_trash(mid)
        # A task added while the model ran may share an id with one the model just made up.
        fresh = {tid for tid, a in load_added(mid).items() if a["at"] >= started}
        taken = {t["id"] for t in graph["tasks"]} | set(trash) | set(load_added(mid)) | set(reserved)
        renamed = {}
        for t in graph["tasks"]:
            if t["id"] in fresh:
                n = max(int(x[1:]) for x in taken if x[:1] == "T" and x[1:].isdigit()) + 1
                renamed[t["id"]] = f"T{n}"
                t["id"] = f"T{n}"
                taken.add(t["id"])
        if renamed:
            for t in graph["tasks"]:
                t["depends_on"] = [renamed.get(x, x) for x in t.get("depends_on", [])]
            for a in graph.get("alerts", []) + graph.get("questions", []):
                a["task_ids"] = [renamed.get(x, x) for x in a.get("task_ids", [])]
        kept = []
        for t in graph["tasks"]:
            if t["id"] in trash:  # Stays off the board; keep its trash copy current.
                trash[t["id"]]["task"] = t
            elif t["id"] not in reserved:
                kept.append(t)
        out_ids = {t["id"] for t in kept}
        prev_ids = {t["id"] for t in prev.get("tasks", [])}
        for t in read_json(gpath, {}).get("tasks", []):
            if t["id"] not in prev_ids and t["id"] not in out_ids and t["id"] not in trash:
                kept.append(t)  # Restored from trash during the call.
        # Tasks of agents that left the Mission come back unchanged.
        kept += [t for t in departed if t["id"] not in trash]
        # Explicitly added tasks always stay, with their title and dependencies.
        cur_tasks = {t["id"]: t for t in read_json(gpath, {}).get("tasks", [])}
        by_id = {t["id"]: t for t in kept}
        for tid, a in load_added(mid).items():
            if tid in trash or tid in reserved:
                continue
            t = by_id.get(tid)
            if t is None:
                t = dict(cur_tasks.get(tid) or {
                    "id": tid, "status": "open", "concern_id": "_", "projects": [], "owners": [],
                    "depends_on": [], "detail": a.get("detail", ""), "evidence": f"Added by {a.get('added_by')}.",
                })
                kept.append(t)
            t["title"] = a["title"]
            t["depends_on"] = list(dict.fromkeys(a.get("depends_on", []) + t.get("depends_on", [])))
        # Fields set with `spook task update` win too. Priorities come only from there.
        for t in kept:
            for f in HUMAN_ONLY:
                t.pop(f, None)
        _apply_edits(kept, graph, load_edits(mid))
        # Dismissed alerts stay dismissed (including ones dismissed while the model ran).
        dis = load_dismissed(mid)
        # Spook's own alerts: agents it couldn't summarize, whose work may be missing here.
        graph["alerts"] = [a for a in graph.get("alerts", []) if not str(a.get("id", "")).startswith("S-")]
        for alias, why in summary_problems(mid).items():
            graph["alerts"].append({
                "id": f"S-{alias}", "severity": "warn", "agents": [alias], "task_ids": [],
                "text": f"Spook couldn't summarize {alias} ({why}), so its work may be missing or out of date "
                        "on this board. It retries on the agent's next turn; r retries now."})
        graph["alerts"] = [a for a in graph.get("alerts", []) if a.get("id") not in dis]
        _ensure_alert_ids(graph["alerts"], set(dis))
        graph["questions"] = _merge_questions(graph.get("questions") or [], prev.get("questions") or [],
                                              questions.load(mid))
        _drop_orphan_questions(graph, set(trash))
        closed = messages.close({c["id"]: c.get("reason", "") for c in graph.pop("closed_messages", None) or []}, mid)
        if closed:
            log(f"[{info['name']}] closed {len(closed)} unactionable message(s): {', '.join(closed)}")
        # Closed agents own nothing: their tasks go to the workspace's original agent.
        _record_takeovers(mid, _take_over([t for t in kept if not t.get("departed")], records))
        # The human's status decisions win; the model flags conflicts as alerts instead.
        ov = load_overrides(mid)
        # Closed by the staleness review: stays closed unless the model reopened it on new evidence
        # in this patch, or someone set its status explicitly.
        upserted = {t.get("id") for t in (out.get("tasks_upsert") or [])} if patch else set()
        sc = graph.get("stale_closed") or {}
        for t in kept:
            e = sc.get(t["id"])
            if e and t["id"] not in ov and t["id"] not in upserted:
                t["status"], t["review"] = e["status"], e["reason"]
            elif e:
                sc.pop(t["id"], None)
        for t in kept:
            if t["id"] in ov:
                t["status"] = ov[t["id"]]["status"]
        graph["tasks"] = kept
        save_trash(trash, mid)
        write_graph(gpath, graph)
    entry = _log_changes(mid, prev.get("tasks", []), graph["tasks"], "patch" if patch else "full",
                         patch["changed"] if patch else None)

    log(f"[{mid}] graph ({'patch' if patch else 'full'}): {len(entry['added'])} added, {len(entry['removed'])} removed, "
        f"{len(entry['changed'])} changed; {len(graph['tasks'])} tasks ({len(departed)} departed), "
        f"{len(graph['concerns'])} concerns, {len(graph['questions'])} questions, {len(graph['alerts'])} alerts")


MAX_DECISIONS = 100


def _merge_questions(new: list[dict], prev: list[dict], board: dict[str, dict]) -> list[dict]:
    """The model's questions, made consistent: ids for all, and the human's board answers win and
    stay. Decisions made in a conversation stay only while the model keeps them: they live on in the
    agents' records, and the model drops ones that turn out not to be real decisions."""
    prev_by = {q.get("id"): q for q in prev}
    taken = set(board) | set(prev_by)
    nums = [int(x[1:]) for x in taken | {q.get("id", "") for q in new} if str(x)[:1] == "Q" and str(x)[1:].isdigit()]
    nxt = max(nums, default=0) + 1
    seen: set[str] = set()
    out = []
    for q in new:
        if not str(q.get("id", "")).startswith("Q") or q["id"] in seen:
            q["id"] = f"Q{nxt}"
            nxt += 1
        seen.add(q["id"])
        out.append(q)
    by = {q["id"]: q for q in out}
    for qid, a in board.items():
        q = by.get(qid)
        if q is None:  # Answered on the board but gone from the model's output: keep it.
            q = {"id": qid, "text": a["question"], "asked_by": a.get("asked_by", []), "task_ids": a.get("task_ids", []),
                 "blocking": False}
            out.append(q)
            by[qid] = q
        q.update(status="answered", answer=a.get("answer", ""), answered_on="board", answered_at=a["at"],
                 settled=bool(a.get("settled")))
    now = time.time()
    for q in out:
        if q.get("status") == "answered":
            q.setdefault("answered_at", (prev_by.get(q["id"]) or {}).get("answered_at") or now)
            q.setdefault("answered_on", (prev_by.get(q["id"]) or {}).get("answered_on") or "conversation")
        else:
            for k in ("answered_at", "answered_on", "settled"):
                q.pop(k, None)
    decided = sorted((q for q in out if q.get("status") == "answered"), key=lambda q: -q["answered_at"])
    drop = {q["id"] for q in decided[MAX_DECISIONS:]}
    return [q for q in out if q["id"] not in drop]


# ---------------------------------------------------------------- branching an agent to a new Mission

# Per-task files that travel with a branched task (task id -> entry).
_TASK_KEYED = ["added_tasks.json", "task_edits.json", "task_notes.json", "task_tags.json",
               "status_overrides.json", "task_times.json", "takeovers.json"]
# Per-pane files whose entries point at a task.
_PANE_TASK = ["launches.json", "typed_prompts.json"]


def agent_sessions(mission: str, alias: str) -> list[str]:
    """The agent's session ids among the Mission's members."""
    amap = read_json(state_dir() / "aliases.json", {})
    return [sid for sid in missions.members(mission) if amap.get(sid) == alias]


def branch_plan(mission: str, alias: str) -> dict:
    """What branching this agent out would take along: {"tasks": [ids], "shared": [ids]}.
    tasks = tasks it alone owns, plus unowned tasks that depend on those (transitively);
    shared = tasks it owns with others (stay behind unless chosen)."""
    g = read_json(_md(mission) / "graph.json", {})
    tasks = [t for t in g.get("tasks", []) if not t.get("departed")]
    mine = {t["id"] for t in tasks if t.get("owners") == [alias]}
    shared = [t["id"] for t in tasks if alias in t.get("owners", []) and t.get("owners") != [alias]]
    return {"tasks": _with_unowned_dependents(tasks, mine), "shared": shared}


def _with_unowned_dependents(tasks: list[dict], ids: set[str]) -> list[str]:
    ids = set(ids)
    grew = True
    while grew:
        grew = False
        for t in tasks:
            if t["id"] not in ids and not t.get("owners") and set(t.get("depends_on", [])) & ids:
                ids.add(t["id"])
                grew = True
    return [t["id"] for t in tasks if t["id"] in ids]


def branch_agent(src: str, alias: str, name: str, scope: str = "", extra: list[str] | None = None,
                 by: str | None = None) -> tuple[str, list[str]]:
    """Move an agent out of `src` into a new Mission, taking its tasks with everything the human
    set on them (notes, tags, priorities, statuses, edits, briefs), its questions and decisions,
    and messages waiting for it. Task and question ids stay the same: the new board starts empty.
    The old board keeps the moved tasks in its Trash, marked as branched. Returns (new id, task ids)."""
    sids = agent_sessions(src, alias)
    if not sids:
        raise ValueError(f"{alias} isn't on Mission {src}")
    sd = _md(src)
    with file_lock(sd / "graph.lock"):
        g = read_json(sd / "graph.json", {})
        tasks = [t for t in g.get("tasks", []) if not t.get("departed")]
        plan = branch_plan(src, alias)
        move = set(_with_unowned_dependents(tasks, set(plan["tasks"]) | (set(extra or []) & {t["id"] for t in tasks})))
        by_id = {t["id"]: t for t in g.get("tasks", [])}
        was = missions.active()
        new = missions.create(name, scope)
        missions.set_active(was)  # Callers choose whether to show the new Mission.
        nd = _md(new)
        # Tasks: same ids; a dependency left behind becomes a line in the detail.
        out = []
        for t in g.get("tasks", []):
            if t["id"] not in move:
                continue
            t = {k: v for k, v in t.items() if k != "departed"}
            behind = [x for x in t.get("depends_on", []) if x not in move]
            t["depends_on"] = [x for x in t.get("depends_on", []) if x in move]
            if behind:
                waits = "; ".join(f"{x} ({by_id[x]['title']})" if x in by_id else x for x in behind)
                t["detail"] = (t.get("detail", "") + f"\n\nWaits on tasks on Mission '{missions.info(src)['name']}' "
                               f"({src}): {waits}").strip()
            out.append(t)
        cids = {t.get("concern_id") for t in out}
        qs = g.get("questions", []) or []
        moved_q = [q for q in qs if (q.get("task_ids") and set(q["task_ids"]) <= move)
                   or (not q.get("task_ids") and q.get("asked_by") == [alias])]
        mq = {q["id"] for q in moved_q}
        write_graph(nd / "graph.json", {
            "concerns": [c for c in g.get("concerns", []) if c["id"] in cids],
            "tasks": out, "questions": moved_q, "alerts": [],
            "branched_from": {"mission": src, "agent": alias, "at": time.time()},
        })
        # Per-task state moves with the tasks.
        for f in _TASK_KEYED:
            data = read_json(sd / f, {})
            if any(k in move for k in data):
                write_json(nd / f, {k: v for k, v in data.items() if k in move})
                write_json(sd / f, {k: v for k, v in data.items() if k not in move})
        hidden = read_json(sd / "hidden_tasks.json", [])
        if set(hidden) & move:
            write_json(nd / "hidden_tasks.json", sorted(set(hidden) & move))
            write_json(sd / "hidden_tasks.json", sorted(set(hidden) - move))
        delivered = read_json(sd / "notes_delivered.json", {})
        nd_del = {p: {k: v for k, v in ts.items() if k in move} for p, ts in delivered.items()}
        if any(nd_del.values()):
            write_json(nd / "notes_delivered.json", {p: ts for p, ts in nd_del.items() if ts})
        for f in _PANE_TASK:
            data = read_json(sd / f, {})
            mv = {p: e for p, e in data.items() if e.get("task_id") in move}
            if mv:
                write_json(nd / f, mv)
                write_json(sd / f, {p: e for p, e in data.items() if p not in mv})
        if (sd / "briefs").is_dir():
            for tid in move:
                b = sd / "briefs" / f"{tid}.md"
                if b.exists():
                    (nd / "briefs").mkdir(exist_ok=True)
                    b.rename(nd / "briefs" / b.name)
        ans = read_json(sd / "answers.json", {})
        if set(ans) & mq:
            write_json(nd / "answers.json", {k: v for k, v in ans.items() if k in mq})
            write_json(sd / "answers.json", {k: v for k, v in ans.items() if k not in mq})
        # The old board: tasks to the Trash (marked), their questions gone with them.
        trash = load_trash(src)
        for t in g.get("tasks", []):
            if t["id"] in move:
                trash[t["id"]] = {"task": t, "trashed_at": time.time(), "moved_to": new,
                                  "branched": True, **({"by": by} if by else {})}
        save_trash(trash, src)
        g["tasks"] = [t for t in g.get("tasks", []) if t["id"] not in move]
        g["questions"] = [q for q in qs if q["id"] not in mq]
        used = {t.get("concern_id") for t in g["tasks"]}
        g["concerns"] = [c for c in g.get("concerns", []) if c["id"] in used]
        write_graph(sd / "graph.json", g)
    # Messages waiting for the agent go where it goes.
    with file_lock(sd / "messages.lock"):
        msgs = read_json(sd / "messages.json", [])
        mine = [m for m in msgs if m.get("to") == alias and messages.waiting(m)]
        if mine:
            write_json(nd / "messages.json", mine)
            write_json(sd / "messages.json", [m for m in msgs if m not in mine])
    # Membership: off the old Mission, onto the new one with the same pane details.
    mem = missions.members(src)
    with missions._lock():
        nm = missions.members(new)
        for sid in sids:
            nm[sid] = dict(mem[sid])
        missions._save_members(new, nm)
    for sid in sids:
        missions.remove_agent(src, sid)
    log(f"branched {alias} from {src} to {new} ('{name}') with {len(out)} tasks, {len(moved_q)} questions")
    return new, [t["id"] for t in out]


# ---------------------------------------------------------------- staleness review

SWEEP_EVERY = 86400          # Once a day per Mission.
STALE_DAYS = 3               # Unchanged this long before a task is suspect.
RECHECK_DAYS = 3             # A task kept by a review isn't asked about again this soon (unless it changed).
MAX_REVIEW = 40              # Tasks per review call.


def stale_candidates(mid: str) -> list[dict]:
    """Open tasks that look stale, each with why: unowned and untouched, owners all closed, or
    owners finished, idle or waiting on the human while the task sat unchanged."""
    g = read_json(_md(mid) / "graph.json", {})
    times, ov, edits = load_task_times(mid), load_overrides(mid), load_edits(mid)
    checks = g.get("stale_checks") or {}
    recs = {r["alias"]: r for r in mission_records(mid)}
    now = time.time()
    out = []
    for t in g.get("tasks", []):
        if t.get("status") in ("done", "dropped") or t.get("departed") or t["id"] in ov or "status" in edits.get(t["id"], {}):
            continue
        tm = times.get(t["id"]) or {}
        idle_days = (now - (tm.get("modified") or tm.get("added") or 0)) / 86400 if (tm.get("modified") or tm.get("added")) else 99
        c = checks.get(t["id"])
        if c and c.get("sig") == tm.get("sig") and now - c["at"] < RECHECK_DAYS * 86400:
            continue
        owners = [recs.get(o) for o in t.get("owners", [])]
        why = None
        if not t.get("owners"):
            if idle_days >= STALE_DAYS:
                why = f"no owner, unchanged for {idle_days:.0f} days"
        elif all(r is None or r.get("gone") for r in owners):
            why = "every owner's pane is closed"
        elif idle_days >= 2:
            phases = {(r.get("record") or {}).get("phase") for r in owners if r}
            if phases <= {"done", "idle"}:
                why = f"owners report {'/'.join(sorted(p for p in phases if p))}, task unchanged for {idle_days:.0f} days"
            elif t["status"] == "in_progress" and phases <= {"waiting_on_user", "done", "idle"}:
                why = f"in progress, but owners are waiting on the human; unchanged for {idle_days:.0f} days"
        if why:
            out.append({**{k: t.get(k) for k in ("id", "title", "status", "owners", "detail", "depends_on")}, "why_stale": why})
    return out[:MAX_REVIEW]


def sweep_stale(mid: str, force: bool = False) -> dict:
    """Ask the model about stale-looking tasks; close the ones it finds done or dropped, with the reason.
    Closures are kept in graph["stale_closed"] (rebuilds respect them); c on the board reopens."""
    d = _md(mid)
    g = read_json(d / "graph.json", {})
    if not g or (not force and time.time() - (g.get("swept_at") or 0) < SWEEP_EVERY):
        return {}
    cands = stale_candidates(mid)
    result = {"reviewed": [c["id"] for c in cands], "closed": {}}
    if cands:
        info = missions.info(mid)
        aliases = {o for c in cands for o in c.get("owners") or []}
        owners = [{"id": r["alias"], "herdr_status": "closed" if r.get("gone") else r.get("agent_status"),
                   **{k: (r.get("record") or {}).get(k) for k in ("title", "summary", "phase", "work_items")}}
                  for r in mission_records(mid) if r["alias"] in aliases]
        ids = {c["id"] for c in cands}
        others = [{"id": t["id"], "title": t["title"], "status": t["status"]} for t in g.get("tasks", []) if t["id"] not in ids]
        ns = [{"task": tid, "text": n["text"]} for tid, nl in notes.load(mid).items() if tid in ids for n in nl]
        res = analyze.review_stale(info.get("scope", ""), cands, owners, others, ns,
                                   f"[{info['name']}] staleness review of {len(cands)} tasks")
        verdicts = {v["id"]: v for v in res.get("decisions", []) if v.get("id") in ids}
        with file_lock(d / "graph.lock"):
            g = read_json(d / "graph.json", {})
            times = load_task_times(mid)
            sc, checks = g.setdefault("stale_closed", {}), g.setdefault("stale_checks", {})
            before = [dict(t) for t in g.get("tasks", [])]
            for t in g.get("tasks", []):
                v = verdicts.get(t["id"])
                if not v:
                    continue
                if v["verdict"] in ("done", "dropped") and t["id"] not in load_overrides(mid):
                    t["status"], t["review"] = v["verdict"], v.get("reason", "")
                    sc[t["id"]] = {"status": v["verdict"], "reason": v.get("reason", ""), "at": time.time()}
                    result["closed"][t["id"]] = v["verdict"]
                else:
                    checks[t["id"]] = {"at": time.time(), "sig": (times.get(t["id"]) or {}).get("sig"),
                                       "reason": v.get("reason", "")}
            g["swept_at"] = time.time()
            write_graph(d / "graph.json", g)
        _log_changes(mid, before, g["tasks"], "review", {"reviewed": result["reviewed"]})
        log(f"[{mid}] staleness review: {len(cands)} reviewed, closed {result['closed'] or 'none'}")
    else:
        with file_lock(d / "graph.lock"):
            g = read_json(d / "graph.json", {})
            g["swept_at"] = time.time()
            write_graph(d / "graph.json", g)
    return result
