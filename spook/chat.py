"""Chat with a Mission's board.

Each question goes to the model with the board as context: the task graph, every
agent's summary, the human's notes, tags and decisions, and the chat so far. When the
summaries aren't enough (or the human asks), the model can ask to read specific agents'
conversations; spook digests those transcripts and asks again. No tools: the model
can't run anything or change the board. Messages between agents are left out, as in
every other analysis call.

missions/<id>/chat.json: [{"role": "user"|"assistant"|"error", "text", "at", "read": [alias], "cost"}]
"""

from __future__ import annotations

import json
import time
from pathlib import Path

from . import analyze, missions, notes, tags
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
- You can't take actions. You may suggest them: `c` marks a task done, `g` jumps to an agent \
and types a prompt, `n` adds a note, `spook task add/update` from an agent.
- A task's `priority` is set by people: 0 (P0) is the highest (drop everything), then 1, 2, ...; \
tasks without one come after. Weigh it when asked what matters or what's next.
- Be brief and concrete. Markdown is fine: short lists, no big headings.
- If answering properly needs an agent's actual conversation (the human asks for detail, or the \
records don't cover it but an agent's conversation likely does), list those agents in \
`read_agents` (at most 2) and keep `answer` to one line saying what you'll check; spook then \
gives you their conversations. Otherwise leave `read_agents` empty."""

SCHEMA = {
    "type": "object",
    "properties": {
        "answer": {"type": "string"},
        "read_agents": {"type": "array", "items": {"type": "string"}},
    },
    "required": ["answer", "read_agents"],
}


def _path(mission: str | None = None) -> Path:
    return missions.mission_dir(mission) / "chat.json"


def load(mission: str | None = None) -> list[dict]:
    return read_json(_path(mission), [])


def _append(mission: str, entry: dict) -> None:
    with file_lock(missions.mission_dir(mission) / "chat.lock"):
        log = load(mission)
        log.append({"at": time.time(), **entry})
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
        json.dumps({k: g.get(k, []) for k in ("concerns", "tasks", "alerts")}, indent=1),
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
        out = analyze.claude_json(SYSTEM, base, SCHEMA, cfg["chat_model"], f"[{name}] chat")
        cost = analyze.last_call_cost
        known = _agents(mission)
        want = [a.strip().upper() for a in out.get("read_agents", [])]
        want = [a for a in dict.fromkeys(want) if a in known][:MAX_READ]
        if want:
            progress(f"reading {', '.join(want)}'s conversation{'s' * (len(want) > 1)}")
            convs = "\n\n".join(f"## {a}\n{agent_conversation(known[a], cfg['chat_transcript_chars'])}" for a in want)
            prompt = "\n\n".join([base, "# Agent conversations you asked to read (digests: user asks, agent "
                                  "replies, commands run, files edited)", convs,
                                  "Now answer the question. Leave read_agents empty."])
            out = analyze.claude_json(SYSTEM, prompt, SCHEMA, cfg["chat_model"], f"[{name}] chat: reading {', '.join(want)}")
            cost += analyze.last_call_cost
        entry = {"role": "assistant", "text": out.get("answer", "").strip() or "(no answer)", "read": want,
                 "cost": round(cost, 4)}
    except Exception as e:
        entry = {"role": "error", "text": str(e)}
    _append(mission, entry)
    return entry
