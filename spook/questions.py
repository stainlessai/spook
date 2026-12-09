"""Questions agents asked the human, and the human's decisions.

The analysis finds the questions: each agent's summary lists what it asked the human and
whether the human answered in its conversation, and the graph merges them into the
Mission's questions (Q1, Q2, ...), open or answered. Answered ones are the decisions.

The human can also answer on the board. Those answers are kept here, given to the graph
model as settled, and delivered by `g`: typed into the asking agent's input box, never sent.

missions/<id>/answers.json:
  {qid: {"question", "asked_by": [A1], "answer", "at", "settled": bool, "delivered": {alias: ts}}}
`settled` means the human closed the question without an answer here (answered elsewhere,
or no longer relevant).
"""

from __future__ import annotations

import time

from . import missions
from .paths import file_lock, read_json, write_json

MAX_CHARS = 1500


def _path(mission: str | None = None):
    return missions.mission_dir(mission) / "answers.json"


def load(mission: str | None = None) -> dict[str, dict]:
    return read_json(_path(mission), {})


def answer(q: dict, text: str, mission: str | None = None) -> None:
    """Record the human's answer to question q (a graph question)."""
    text = " ".join(text.split())[:MAX_CHARS]  # One line: it's typed into an input box.
    with file_lock(missions.mission_dir(mission) / "answers.lock"):
        d = load(mission)
        d[q["id"]] = {"question": q.get("text", ""), "asked_by": q.get("asked_by", []), "task_ids": q.get("task_ids", []),
                      "answer": text, "settled": not text, "at": time.time(), "delivered": {}}
        write_json(_path(mission), d)


def reopen(qid: str, mission: str | None = None) -> bool:
    """Take back an answer or a settle made on the board."""
    with file_lock(missions.mission_dir(mission) / "answers.lock"):
        d = load(mission)
        if d.pop(qid, None) is None:
            return False
        write_json(_path(mission), d)
    return True


def undelivered(alias: str, mission: str | None = None) -> dict[str, dict]:
    """Board answers to questions `alias` asked that haven't been typed into it yet."""
    return {qid: a for qid, a in load(mission).items()
            if a.get("answer") and alias in a.get("asked_by", []) and alias not in a.get("delivered", {})}


def mark_delivered(alias: str, qids: list[str], mission: str | None = None) -> None:
    if not qids:
        return
    with file_lock(missions.mission_dir(mission) / "answers.lock"):
        d = load(mission)
        for qid in qids:
            if qid in d:
                d[qid].setdefault("delivered", {})[alias] = time.time()
        write_json(_path(mission), d)


def as_prompt(answers: dict[str, dict]) -> str:
    """Board answers as one line to append to a typed prompt."""
    if not answers:
        return ""
    parts = [f"you asked \"{a['question']}\": {a['answer']}" for a in answers.values()]
    return " Answers to your questions: " + "; ".join(parts) + "."


def decisions(graph: dict) -> list[dict]:
    """The Mission's answered questions, newest first."""
    qs = [q for q in graph.get("questions", []) if q.get("status") == "answered"]
    return sorted(qs, key=lambda q: -(q.get("answered_at") or 0))


def open_questions(graph: dict) -> list[dict]:
    return [q for q in graph.get("questions", []) if q.get("status") != "answered"]
