"""Chat with a Mission's board.

Each question goes to the model with the board as context: the task graph, every
agent's summary, the human's notes, tags and decisions, and the chat so far. When the
summaries aren't enough (or the human asks), the model can ask to read specific agents'
conversations; spook digests those transcripts and asks again. Messages between agents
are left out, as in every other analysis call.

The model can't run anything, but it can change the board when the human asks: its answer
carries `actions` (tag, status, priority, note, dependencies, trash), which spook applies
the way the board's own keys do, so they stick through re-analysis. Trash waits for the
human to confirm. It can't message or type to agents.

missions/<id>/chat.json: [{"role": "user"|"assistant"|"error", "text", "at", "read": [alias], "cost",
  "changes": [str], "skipped": [str], "trash": [task id], "trash_state": "asking"|"done"|"declined"}]
"""

from __future__ import annotations

import json
import time
from pathlib import Path

from . import activity, analyze, llm, missions, notes, tags
from .paths import file_lock, load_config, read_json, write_json, state_dir
from .transcript import digest_lines, find_transcript, fit_budget, read_new_lines

HISTORY_TURNS = 20     # earlier turns sent with each question
MAX_READ = 2           # agent conversations read per question

SYSTEM = """You answer the human's questions about their spook board: a task graph built from \
the coding agents they run (each agent is an alias like A3), for one Mission.

You get the board (tasks, alerts, concerns), each agent's status record, the human's notes, \
tags and explicit decisions, and the chat so far. Rules:
- Answer only from what you're given. Cite task ids (T12) and agents (A3).
- Say plainly when the board doesn't know something (e.g. a deploy nobody reported), and what \
would settle it: which agent to ask, or what the human could check.
- You can change the board when the human asks you to (or agrees to a change you suggested), \
through `actions`, one per task and change:
  - `tag` / `untag`: value is one word (letters, digits, - . _). Reuse existing tags' spelling.
  - `status`: value is open, in_progress, blocked, done or dropped.
  - `priority`: value is 0, 1, 2... (0 = P0, drop everything), or "" to clear it.
  - `note`: value is the note text, written as the human's note on the task.
  - `add_depends` / `remove_depends`: value is comma-separated task ids this task waits on.
  - `trash`: removes the task from the board (value ""). When asked, put it in `actions` right \
away: spook shows the human a confirm dialog before trashing, so don't ask for confirmation in \
your answer. Mention any side effect worth knowing (e.g. other tasks depend on it).
- Only change what the human asked for; never as a side effect of answering a question. If it's \
unclear which tasks they mean, ask instead of guessing. Bulk requests are fine: one action per task.
- What you set sticks through spook's re-analysis, like the human's own edits. spook lists every \
change under your answer, so mention them briefly; don't claim a change you didn't put in `actions`.
- You can't add tasks, or message, start or type to agents. Suggest it instead: `g` jumps to an \
agent and types a prompt; agents add tasks with `spook task add`.
- A task's `priority` is set by people: 0 (P0) is the highest (drop everything), then 1, 2, ...; \
tasks without one come after. Weigh it when asked what matters or what's next.
- Be brief and concrete. Markdown is fine: short lists, no big headings.
- If answering properly needs an agent's actual conversation (the human asks for detail, or the \
records don't cover it but an agent's conversation likely does), list those agents in \
`read_agents` (at most 2) and keep `answer` to one line saying what you'll check; spook then \
gives you their conversations, and leave `actions` empty. Otherwise leave `read_agents` empty."""

OPS = ["tag", "untag", "status", "priority", "note", "add_depends", "remove_depends", "trash"]

SCHEMA = {
    "type": "object",
    "properties": {
        "answer": {"type": "string"},
        "read_agents": {"type": "array", "items": {"type": "string"}},
        "actions": {"type": "array", "items": {
            "type": "object",
            "properties": {"op": {"type": "string", "enum": OPS}, "task": {"type": "string"},
                           "value": {"type": "string"}},
            "required": ["op", "task", "value"],
        }},
    },
    "required": ["answer", "read_agents", "actions"],
}


def _path(mission: str | None = None) -> Path:
    return missions.mission_dir(mission) / "chat.json"


def load(mission: str | None = None) -> list[dict]:
    return read_json(_path(mission), [])


def _append(mission: str, entry: dict) -> None:
    with file_lock(missions.mission_dir(mission) / "chat.lock"):
        log = load(mission)
        entry.setdefault("at", time.time())
        log.append(entry)
        write_json(_path(mission), log)


def clear(mission: str | None = None) -> None:
    with file_lock(missions.mission_dir(mission) / "chat.lock"):
        write_json(_path(mission), [])


def _agents(mission: str) -> dict[str, dict]:
    """alias -> agent file, for this Mission's members."""
    out = {}
    for sid in missions.members(mission):
        r = read_json(state_dir() / "agents" / f"{sid}.json", {})
        if r.get("alias"):
            out[r["alias"]] = r
    return out


def board_context(mission: str) -> str:
    from .worker import load_edits, load_overrides, load_trash  # Avoid an import cycle at load time.
    d = missions.mission_dir(mission)
    info = missions.info(mission)
    g = read_json(d / "graph.json", {})
    agents = [{"id": a, "workspace": r.get("workspace"), "repo": r.get("repo"), "cwd": r.get("cwd"),
               "herdr_status": "closed" if r.get("gone") else r.get("agent_status"), **(r.get("record") or {})}
              for a, r in sorted(_agents(mission).items(), key=lambda kv: int(kv[0][1:]))]
    when = lambda ts: time.strftime("%Y-%m-%d %H:%M", time.localtime(ts)) if ts else None
    parts = [
        f"# Mission: {info['name']}",
        info.get("scope") or "(no scope)",
        f"# Board (graph updated {when(g.get('updated_at'))})",
        json.dumps({k: g.get(k, []) for k in ("concerns", "tasks", "questions", "alerts")}, indent=1),
        "# Agents",
        json.dumps(agents, indent=1),
        "# The human's notes on tasks",
        json.dumps({tid: [{"at": when(n["at"]), "text": n["text"]} for n in ns]
                    for tid, ns in notes.load(mission).items() if ns}, indent=1),
        "# The human's tags (labels only)",
        json.dumps(tags.load(mission)),
        "# Statuses set explicitly (by the human, or an agent via spook task done/reopen)",
        json.dumps({tid: {"status": o["status"], "by": o.get("by") or "the human", "at": when(o["at"])}
                    for tid, o in load_overrides(mission).items()}),
        "# Fields set explicitly with spook task update",
        json.dumps({tid: {f: e["value"] for f, e in fs.items()} for tid, fs in load_edits(mission).items()}),
        "# Trash (removed from the board by the human)",
        json.dumps({tid: e["task"]["title"] for tid, e in load_trash(mission).items()}),
    ]
    return "\n\n".join(parts)


def agent_conversation(rec: dict, budget: int) -> str:
    """A digest of an agent's whole conversation, trimmed to budget (start and most recent end)."""
    p = rec.get("transcript") and Path(rec["transcript"])
    if not p or not p.exists():
        p = find_transcript(rec.get("session_id", ""), rec.get("cwd"))
    if not p:
        return "(transcript not found)"
    lines, _ = read_new_lines(p, 0)
    digest, _ = digest_lines([line for line, _ in lines])
    return fit_budget(digest, budget) if digest else "(empty)"


def _history(log: list[dict]) -> str:
    turns = [e for e in log if e["role"] in ("user", "assistant")][-HISTORY_TURNS:]
    return "\n\n".join(f"{'HUMAN' if e['role'] == 'user' else 'YOU'}: {e['text']}" for e in turns) or "(none)"


def add_question(mission: str, question: str) -> None:
    """Record the human's question (shown right away); answer() then answers it."""
    _append(mission, {"role": "user", "text": question})


def ask(mission: str, question: str, progress=lambda msg: None) -> dict:
    add_question(mission, question)
    return answer(mission, progress)


def answer(mission: str, progress=lambda msg: None) -> dict:
    """Answer the chat's latest question. Appends the answer (or the error) and returns it."""
    cfg = load_config()
    name = missions.info(mission)["name"]
    log = load(mission)
    question = log[-1]["text"] if log and log[-1]["role"] == "user" else ""
    history = _history(log[:-1])
    try:
        base = "\n\n".join([board_context(mission), "# Chat so far", history, "# Question", question])
        out = analyze.model_json("chat", SYSTEM, base, SCHEMA, f"[{name}] chat")
        cost = analyze.last_call_cost
        known = _agents(mission)
        want = [a.strip().upper() for a in out.get("read_agents", [])]
        want = [a for a in dict.fromkeys(want) if a in known][:MAX_READ]
        if want:
            progress(f"reading {', '.join(want)}'s conversation{'s' * (len(want) > 1)}")
            convs = "\n\n".join(f"## {a}\n{agent_conversation(known[a], llm.input_budget('chat', cfg['chat_transcript_chars'], share=0.3))}" for a in want)
            prompt = "\n\n".join([base, "# Agent conversations you asked to read (digests: user asks, agent "
                                  "replies, commands run, files edited)", convs,
                                  "Now answer the question. Leave read_agents empty."])
            out = analyze.model_json("chat", SYSTEM, prompt, SCHEMA, f"[{name}] chat: reading {', '.join(want)}")
            cost += analyze.last_call_cost
        entry = {"role": "assistant", "text": out.get("answer", "").strip() or "(no answer)", "read": want,
                 "cost": round(cost, 4), "call": analyze.last_call_id}
        changes, skipped, trash = apply_actions(mission, out.get("actions") or [])
        if changes:
            entry["changes"] = changes
            activity.record("call_changes", id=analyze.last_call_id, changes=changes)
        if skipped:
            entry["skipped"] = skipped
        if trash:
            entry.update(trash=trash, trash_state="asking")
    except Exception as e:
        entry = {"role": "error", "text": str(e)}
    _append(mission, entry)
    return entry


def apply_actions(mission: str, actions: list[dict]) -> tuple[list[str], list[str], list[str]]:
    """Apply the model's board changes. Returns (what changed, what was skipped and why,
    task ids to trash once the human confirms)."""
    from .worker import parse_priority, set_task_status, update_task  # Avoid an import cycle.
    from .analyze import STATUS
    changes, skipped, trash = [], [], []
    d = missions.mission_dir(mission)
    for a in actions:
        op, tid, value = a.get("op"), (a.get("task") or "").strip().upper(), (a.get("value") or "").strip()
        by_id = {t["id"]: t for t in read_json(d / "graph.json", {}).get("tasks", [])}
        task = by_id.get(tid)
        if not task:
            skipped.append(f"{op} {tid}: no such task on this board")
            continue
        if op == "tag":
            tag = tags.add(tid, value, mission)
            (changes.append(f"tagged {tid} `{tag}`") if tag
             else skipped.append(f"tag {tid} `{value}`: a tag is one word (letters, digits, - . _)"))
        elif op == "untag":
            cur = next((t for t in tags.for_task(tid, mission) if t.lower() == value.lstrip("#").lower()), None)
            if cur:
                tags.remove(tid, cur, mission)
                changes.append(f"removed tag `{cur}` from {tid}")
            else:
                skipped.append(f"untag {tid} `{value}`: it doesn't have that tag")
        elif op == "status":
            if value not in STATUS:
                skipped.append(f"status {tid} `{value}`: not a status")
            elif task["status"] == value:
                skipped.append(f"{tid} is already {value}")
            else:
                set_task_status(tid, value, mission, None)
                changes.append(f"{tid} {task['status']} → {value}")
        elif op == "priority":
            if value.lower() in ("", "none", "clear"):
                update_task(mission, tid, {}, ["priority"], None)
                changes.append(f"cleared {tid}'s priority")
            elif (p := parse_priority(value)) is not None:
                update_task(mission, tid, {"priority": p}, [], None)
                changes.append(f"{tid} priority P{p}")
            else:
                skipped.append(f"priority {tid} `{value}`: use 0, 1, 2...")
        elif op == "note":
            if value:
                notes.add(tid, value, mission)
                changes.append(f"note on {tid}: {value}")
            else:
                skipped.append(f"note on {tid}: empty")
        elif op in ("add_depends", "remove_depends"):
            ids = [x.strip().upper() for x in value.replace(" ", ",").split(",") if x.strip()]
            bad = [x for x in ids if x not in by_id or x == tid]
            ids = [x for x in ids if x not in bad]
            deps = list(task.get("depends_on", []))
            new = (list(dict.fromkeys(deps + ids)) if op == "add_depends" else [x for x in deps if x not in ids])
            if bad:
                skipped.append(f"{op} {tid}: {', '.join(bad)} not on this board")
            if new != deps:
                update_task(mission, tid, {"depends_on": new}, [], None)
                verb = "now depends on" if op == "add_depends" else "no longer depends on"
                changes.append(f"{tid} {verb} {', '.join(ids)}")
            elif ids:
                skipped.append(f"{op} {tid} {', '.join(ids)}: no change")
        elif op == "trash":
            if tid not in trash:
                trash.append(tid)
        else:
            skipped.append(f"{op} {tid}: unknown change")
    return changes, skipped, trash


def resolve_trash(mission: str, at: float, ok: bool) -> list[str]:
    """The human answered the trash confirm for the chat entry at `at`. Returns what was trashed."""
    from .worker import trash_task
    with file_lock(missions.mission_dir(mission) / "chat.lock"):
        log = load(mission)
        entry = next((e for e in log if e.get("at") == at and e.get("trash_state") == "asking"), None)
        if not entry:
            return []
        done = [tid for tid in entry["trash"] if ok and trash_task(tid, mission)]
        entry["trash_state"] = "done" if ok else "declined"
        if done:
            entry.setdefault("changes", []).extend(f"trashed {tid}" for tid in done)
        write_json(_path(mission), log)
    if done and entry.get("call"):
        activity.record("call_changes", id=entry["call"], changes=[f"trashed {tid}" for tid in done])
    return done
