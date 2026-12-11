"""The analysis prompts and schemas, and the call that sends them to the configured model (llm.py)."""

from __future__ import annotations

import json
import os
import time

from . import activity, llm
from .paths import load_config, log

STATUS = ["open", "in_progress", "blocked", "done", "dropped"]

AGENT_SCHEMA = {
    "type": "object",
    "properties": {
        "title": {"type": "string", "description": "Short name for what this conversation is about"},
        "goal": {"type": "string", "description": "The user's overall objective in one sentence"},
        "summary": {"type": "string", "description": "3-6 sentences: where things stand right now"},
        "phase": {
            "type": "string",
            "enum": ["investigating", "implementing", "testing", "waiting_on_user", "waiting_on_other_work", "done", "idle"],
        },
        "work_items": {
            "type": "array",
            "items": {
                "type": "object",
                "properties": {
                    "key": {"type": "string", "description": "Stable kebab-case slug; reuse existing keys"},
                    "title": {"type": "string"},
                    "status": {"type": "string", "enum": STATUS},
                    "projects": {"type": "array", "items": {"type": "string"}},
                    "detail": {"type": "string"},
                    "needs": {
                        "type": "array",
                        "items": {"type": "string"},
                        "description": "Changes or answers required from OTHER projects/repos/services",
                    },
                    "provides": {
                        "type": "array",
                        "items": {"type": "string"},
                        "description": "Changes made here that other projects may depend on or be affected by",
                    },
                },
                "required": ["key", "title", "status", "projects", "detail", "needs", "provides"],
            },
        },
        "questions": {
            "type": "array",
            "description": "Real decisions this agent asked the human for (choices, tradeoffs, risky approvals); not requests, check-ins or offers",
            "items": {
                "type": "object",
                "properties": {
                    "key": {"type": "string", "description": "Stable kebab-case slug; reuse existing keys"},
                    "text": {"type": "string", "description": "The question in one sentence, with the options if it offered any"},
                    "blocking": {"type": "boolean", "description": "The agent can't go on (with that work) until it's answered"},
                    "status": {"type": "string", "enum": ["open", "answered"]},
                    "answer": {"type": "string", "description": "The human's decision, briefly; empty while open"},
                    "work_item_keys": {"type": "array", "items": {"type": "string"}},
                },
                "required": ["key", "text", "blocking", "status", "answer", "work_item_keys"],
            },
        },
    },
    "required": ["title", "goal", "summary", "phase", "work_items", "questions"],
}

GRAPH_SCHEMA = {
    "type": "object",
    "properties": {
        "concerns": {
            "type": "array",
            "description": "Themes that group tasks, especially ones spanning several projects",
            "items": {
                "type": "object",
                "properties": {
                    "id": {"type": "string"},
                    "name": {"type": "string"},
                    "description": {"type": "string"},
                    "crosscutting": {"type": "boolean"},
                },
                "required": ["id", "name", "description", "crosscutting"],
            },
        },
        "tasks": {
            "type": "array",
            "items": {
                "type": "object",
                "properties": {
                    "id": {"type": "string", "description": "Stable short id like T12; reuse previous ids"},
                    "title": {"type": "string"},
                    "status": {"type": "string", "enum": STATUS},
                    "concern_id": {"type": "string"},
                    "projects": {"type": "array", "items": {"type": "string"}},
                    "owners": {
                        "type": "array",
                        "items": {"type": "string"},
                        "description": "Agent ids (A1, A2…) doing this work; empty if nobody is on it yet",
                    },
                    "depends_on": {"type": "array", "items": {"type": "string"}, "description": "Task ids"},
                    "detail": {"type": "string"},
                    "evidence": {"type": "string", "description": "Which agent said what that supports this task/dependency"},
                },
                "required": ["id", "title", "status", "concern_id", "projects", "owners", "depends_on", "detail", "evidence"],
            },
        },
        "questions": {
            "type": "array",
            "description": "Questions agents asked the human, open or answered (answered ones are the human's decisions)",
            "items": {
                "type": "object",
                "properties": {
                    "id": {"type": "string", "description": "Stable short id like Q3; reuse the previous question's id for the same question"},
                    "text": {"type": "string"},
                    "asked_by": {"type": "array", "items": {"type": "string"}, "description": "Agent ids"},
                    "task_ids": {"type": "array", "items": {"type": "string"}, "description": "Tasks waiting on the answer"},
                    "blocking": {"type": "boolean"},
                    "status": {"type": "string", "enum": ["open", "answered"]},
                    "answer": {"type": "string", "description": "The decision; empty while open"},
                },
                "required": ["id", "text", "asked_by", "task_ids", "blocking", "status", "answer"],
            },
        },
        "closed_messages": {
            "type": "array",
            "description": "Waiting messages not worth delivering (acknowledgements, thanks, stale news); empty if none",
            "items": {
                "type": "object",
                "properties": {
                    "id": {"type": "string", "description": "The message id"},
                    "reason": {"type": "string", "description": "Why, in a few words"},
                },
                "required": ["id", "reason"],
            },
        },
        "alerts": {
            "type": "array",
            "description": "Few and important: only what the human must act on soon that the tasks don't already show. Usually empty or a handful.",
            "items": {
                "type": "object",
                "properties": {
                    "id": {"type": "string", "description": "Stable short id like L4; reuse the previous alert's id for the same issue"},
                    "severity": {"type": "string", "enum": ["warn", "critical"]},
                    "text": {"type": "string"},
                    "agents": {"type": "array", "items": {"type": "string"}},
                    "task_ids": {"type": "array", "items": {"type": "string"}},
                },
                "required": ["id", "severity", "text", "agents", "task_ids"],
            },
        },
    },
    "required": ["concerns", "tasks", "questions", "alerts", "closed_messages"],
}

AGENT_SYSTEM = """You maintain a running status record for ONE coding-agent conversation, \
so that a human juggling many agents across many repositories can coordinate them.

You get the previous record (may be empty) and a digest of the conversation's NEW messages. \
Return the updated record. Rules:
- Keep work item keys stable; update status as work progresses; add items for new issues that came up.
- Name projects by repository or service (e.g. "infra/terraform", "billing-api", "web-app"), not by file.
- `needs` = anything this work requires from a DIFFERENT project/repo/service/team. `provides` = changes made here \
that something elsewhere may depend on or be broken by (APIs, schemas, IAM, configs, env vars, contracts). \
These two fields drive cross-project dependency tracking, so be specific and concrete.
- Only record what the conversation supports. Do not invent work.
- Drop items that are fully irrelevant now; keep finished ones as done.
- `questions` = decisions this agent asked the human for: a real decision only the human can make, one that shapes the work: a choice between \
approaches or designs, a tradeoff, a product or scope call, or approval of something risky or hard \
to undo (a prod deploy, deleting data, a breaking change). Not questions: requests for the human to \
do something or check something ("Will you run the k3s tests?", "Can you confirm it in a browser?", \
"Please review the doc") — that's work, which belongs in tasks; go-ahead check-ins with no real \
alternative ("Shall I continue?", "Should I commit?", "Want me to release it?"); offers of optional \
extra work ("Want me to also add tests?"); status or timing questions ("When should this ship?" \
unless it's a real tradeoff); minor details the agent can reasonably pick itself; rhetorical \
questions, questions the agent answers itself, and questions to other agents (those are `needs`). \
When in doubt, leave it out: the human wants few questions, each worth deciding. Write each as \
one sentence with the options it gave. `blocking` = the agent stopped or can't finish that work \
until it's answered. When a later message from the human answers or decides it (even implicitly, \
e.g. by telling the agent to go ahead one way), set status "answered" and `answer` to the decision \
in a few words. Keep answered questions; they're the human's decisions. Drop an open question the \
agent later answered itself or that no longer matters, and drop any question (open or answered) that \
isn't a real decision by the rule above.
- Acting on the spook task board itself is not a work item: closing or reopening a spook task \
(ids like T3), reporting a task's status, or telling another agent that a task is done or a dependency \
is met. Record it as a status change and a note on the item it concerns."""

GRAPH_SYSTEM = """You are the coordinator for a human running several coding agents at once, \
each in its own directory, on problems with crosscutting concerns.

You get the Mission's scope, each agent's status record and the previous task graph. \
Produce the updated graph:
- Agents can work on several things. Include only work relevant to the Mission scope and \
ignore the rest of an agent's work. When there is a scope, include work only if it clearly fits \
it; leave it out when in doubt. If there is no scope, include everything (except as below).
- "Work tracked on the agents' other Missions" lists, for agents that are on other Missions too, \
those Missions (name, scope) and the tasks there. That work belongs there: leave it off this \
board unless it clearly fits this Mission's scope, even when the other Mission has no scope. \
Drop a previous task here that duplicates one tracked elsewhere and doesn't clearly fit this \
scope. The same goes for questions and alerts about such work.
- Merge work items from different agents that are the same underlying work into one task.
- Group tasks into concerns. A concern is crosscutting when it spans more than one project.
- Add `depends_on` edges when one task cannot finish until another does, including when one agent's \
`needs` matches another agent's `provides`, or when a change in one project forces a change elsewhere.
- Edges point from a release to what it ships: a release, merge or deploy task depends on the work \
it carries, never the reverse. Work that "arrives with", "ships in" or "goes out with" a release must \
be ready (built, decided, configured) before that release, so the release task gets the edge.
- When a `need` has no task or owner anywhere, create an unowned task for it.
- Alerts are FEW and IMPORTANT. The tasks already show status, owners, dependencies and what \
waits on whom, so never raise an alert that restates a task: if the issue is (or can be) a task, \
put it in that task (its status, owners, dependencies, or a line in its detail such as "waiting \
on the human's go-ahead") instead. Raise an alert only when the human must act soon and the task \
list wouldn't make that obvious:
  - a security exposure (a leaked or burned secret, credentials in git): critical;
  - an action about to hit production or live shared infrastructure that looks unsafe or unreviewed;
  - two agents making conflicting changes, or one agent's change that will break another agent's \
work and it probably doesn't know;
  - agents blocked on each other (a deadlock), or a P0/P1 task (see priority below) that is \
unowned, blocked or stuck;
  - an agent contradicting the human's note, or working on a task explicitly set done or dropped.
  Not alerts: an unowned task, work waiting on the human's decision, deploy or approval, a change \
not yet verified or tested, follow-ups, open questions, runbook or doc gaps, progress summaries. \
Those belong in the tasks. Keep at most 5 alerts per Mission, the most important; one alert per \
issue, short, naming what to do. Drop previous alerts that no longer meet this bar.
- An agent with `summary_problem` has no usable status record right now (spook couldn't read it): \
keep its tasks from the previous graph as they are; don't drop or reassign them for lack of evidence. \
Spook raises its own alert about it, so don't.
- An agent whose `herdr_status` is "closed" is gone: don't make it an owner. Spook hands its tasks \
to another open agent itself, so keep the owners you're given in the previous graph.
- An agent with `launched_for_task` was started by the human specifically for that task id: \
make it an owner of that task (keep the id) unless its record clearly shows it went elsewhere.
- Never create a task whose subject is the board itself: adding a task to it (e.g. `spook task add`), \
leaving a message for another agent (`spook tell`), closing, reopening or updating another task, \
or telling an agent about a task's status. Apply it to the task it concerns (status, plus a note in \
its detail such as "closed by A5; A1 notified").
- Tasks in "Trash" were removed from the board by the human. Do not output them and do not recreate \
them under another id. Create a new task only for work that is clearly different from them.
- "Statuses set explicitly" are decisions, made by the human or by an agent with `spook task done` \
or `spook task reopen` (see `set_by`): keep each task at that status. If an agent's record clearly \
shows new work on such a task after it was set (e.g. work continuing on a closed task), do not \
change the status; raise a warn alert naming the task and the agent instead.
- "Tasks added explicitly" were put on the board on purpose, by the human or an agent. Output \
every one with its id and title unchanged. You may set its concern, owners, status and further \
dependencies from the records, and merge other agents' matching work into it rather than \
creating a duplicate.
- "Task fields set explicitly" were set by the human or an agent with `spook task update`. Keep \
each listed field at that value (`concern` is a concern name). Other fields of those tasks are yours.
- A task's `priority` (0 = P0, the highest and rarely used: drop everything; then 1, 2, ...) is \
set only by the human or an agent with `spook task update`; you never set or change it. Use it to \
judge what matters: raise an alert when a P0 or P1 task has no owner, is blocked, or waits on \
unfinished work nobody is moving.
- "Notes from the human" are the human's comments on a task: authoritative context. Use them \
for that task's status, owners, dependencies, detail and alerts, and for related tasks they \
mention (newest note wins when they disagree). They don't override trash, explicit statuses, \
explicitly added tasks or explicitly set fields. Raise an alert when an agent's record \
contradicts a note (e.g. an agent doing what a note says not to do).
- "Tags" are the human's own labels for sorting and filtering the board. Treat them as a weak \
hint at most: never derive a status, owner, dependency, concern or alert from a tag alone, and \
don't mention tags in task text.
- `questions` are the decisions the agents asked the human for (from each record's `questions`), \
relevant to the Mission. Only real decisions: a real decision only the human can make, one that shapes the work: a choice between \
approaches or designs, a tradeoff, a product or scope call, or approval of something risky or hard \
to undo (a prod deploy, deleting data, a breaking change). Not questions: requests for the human to \
do something or check something ("Will you run the k3s tests?", "Can you confirm it in a browser?", \
"Please review the doc") — that's work, which belongs in tasks; go-ahead check-ins with no real \
alternative ("Shall I continue?", "Should I commit?", "Want me to release it?"); offers of optional \
extra work ("Want me to also add tests?"); status or timing questions ("When should this ship?" \
unless it's a real tradeoff); minor details the agent can reasonably pick itself; rhetorical \
questions, questions the agent answers itself, and questions to other agents (those are `needs`). \
When in doubt, leave it out: the human wants few questions, each worth deciding. Drop previous questions, open or \
answered, that aren't real decisions (unless answered on the board). Merge the same question asked by several agents into one (`asked_by` lists them). Link the \
tasks that wait on the answer in `task_ids`, and keep such tasks' status honest (e.g. "blocked", with \
"waiting on the human's answer to Q3" in the detail). Give each a stable id (Q1, Q2, ...): reuse the \
previous question's id for the same question, never reuse an id for a different one. A question \
answered in an agent's conversation is "answered" with the decision in `answer`. Keep answered \
questions from the previous graph: they're the human's decisions, and a decision is context for \
every task it touches. Questions are not alerts; never raise an alert for an open question.
- "Answers from the human on the board" are the human's decisions, as authoritative as notes: \
output each of those questions as answered with that answer (same id), and apply the decision to \
the tasks it concerns. One marked `settled` was closed by the human without an answer: output it \
as answered with an empty answer.
- "Messages waiting for delivery" are notes agents left each other with `spook tell`; the human \
delivers each by hand. In `closed_messages`, list the ones not worth delivering, each with a short \
reason: nothing for the recipient to act on or learn (acknowledgements, thanks, "got it", \
"will do"), news the recipient already has or that's already on the board, or overtaken by events \
(the work is done, the question was answered). Keep a message that asks for something, hands over \
information the recipient needs, or that you're unsure about. Don't change tasks because of a message.
- Give each alert a stable id (L1, L2, ...): reuse the previous alert's id when it's about the same \
issue, and use a new id only for a new issue. "Alerts dismissed by the human" were read and set \
aside: don't output them or raise the same issue again under another id, unless something materially \
new has happened since (then write a new alert saying what changed). Never reuse a dismissed id.
- Reuse previous task and concern ids for the same work, and never reuse a trashed task's id. \
Only claim what the records support."""


last_call_id: str | None = None  # The latest call's activity id, to flag an unusable answer.
last_call_cost: float = 0.0


def model_json(role: str, system: str, prompt: str, schema: dict, label: str) -> dict:
    """Ask the model configured for role (agent, graph or chat; see llm.py) and return its JSON
    answer. Every call is logged in Activity; failures raise RuntimeError with the reason."""
    global last_call_id, last_call_cost
    cfg = load_config()
    t0 = time.time()
    try:
        t = llm.target(role, cfg)
    except llm.ConfigError as e:
        last_call_id = activity.record("call_start", label=label, model=llm.spec(role, cfg), pid=os.getpid(),
                                       chars=len(prompt))
        activity.record("call_end", id=last_call_id, ok=False, duration_ms=0, error=f"config.toml: {e}")
        raise RuntimeError(f"config.toml: {e}") from None
    call_id = last_call_id = activity.record("call_start", label=label, model=t.label, pid=os.getpid(),
                                             chars=len(prompt))
    timeout = int(t.cfg.get("timeout_seconds", cfg["claude_timeout_seconds"]))
    try:
        data, usage = llm.call(t, system, prompt, schema, timeout)
    except llm.CallError as e:
        activity.record("call_end", id=call_id, ok=False, duration_ms=int((time.time() - t0) * 1000), error=str(e))
        raise RuntimeError(str(e)) from None
    ms = usage.get("duration_ms") or int((time.time() - t0) * 1000)
    activity.record("call_end", id=call_id, ok=True, duration_ms=ms, cost=usage.get("cost"),
                    tokens_in=usage.get("tokens_in"), tokens_out=usage.get("tokens_out"))
    last_call_cost = usage.get("cost") or 0.0
    log(f"{t.label} [{label}]: {ms}ms ${last_call_cost:.4f}")
    return data


def update_agent_record(previous: dict | None, meta: dict, digest: str, first_ask: str | None, label: str) -> dict:
    parts = [
        "# Agent",
        json.dumps(meta, indent=2),
        "# Previous record",
        json.dumps(previous, indent=2) if previous else "(none — first look at this conversation)",
    ]
    if first_ask:
        parts += ["# The conversation's first user message", first_ask]
    parts += ["# New conversation since the previous record", digest]
    return model_json("agent", AGENT_SYSTEM, "\n\n".join(parts), AGENT_SCHEMA, label)


_P = GRAPH_SCHEMA["properties"]
GRAPH_PATCH_SCHEMA = {
    "type": "object",
    "properties": {
        "tasks_upsert": {"type": "array", "items": _P["tasks"]["items"],
                         "description": "New tasks, and the full new version of each task that must change; nothing else"},
        "tasks_remove": {"type": "array", "items": {"type": "string"}, "description": "Ids of tasks to take off the board"},
        "concerns_upsert": {"type": "array", "items": _P["concerns"]["items"],
                            "description": "New concerns, and ones whose name or description must change"},
        "concerns_remove": {"type": "array", "items": {"type": "string"}},
        "questions_upsert": {"type": "array", "items": _P["questions"]["items"],
                             "description": "New questions, and ones whose status, answer or links change"},
        "questions_remove": {"type": "array", "items": {"type": "string"}},
        "alerts": _P["alerts"],
        "closed_messages": _P["closed_messages"],
    },
    "required": ["tasks_upsert", "tasks_remove", "concerns_upsert", "concerns_remove", "questions_upsert",
                 "questions_remove", "alerts", "closed_messages"],
}

PATCH_RULES = """

You are updating the previous graph, not rewriting it. Output only changes:
- "What changed since the previous graph" says which agents' records and which of the human's \
inputs are new. Change only tasks, concerns and questions those changes affect. Everything you \
don't mention stays exactly as it is.
- `tasks_upsert`: each new task, and the complete new version of each task that must change (same \
id). Never reword, regroup or re-describe a task without new information that calls for it: a stable \
board matters more than polished wording.
- `tasks_remove`: tasks that should leave the board (merged into another, out of scope, never real). \
A finished task is not removed: upsert it with status "done".
- New ids: tasks from the given next free task id upward, questions likewise, concerns with a new \
short id. Never give a new task an id that's on the board, reserved or in the trash.
- `alerts` is the complete current list (it's short): keep the previous alerts that still apply.
- Empty lists are the normal answer when nothing needs changing."""


def update_graph(agent_records: list[dict], previous: dict | None, trashed: list[dict],
                 overrides: list[dict], scope: str, reserved_ids: list[str], label: str,
                 added: list[dict] | None = None, edits: list[dict] | None = None,
                 dismissed: list[dict] | None = None, notes: list[dict] | None = None,
                 tags: dict[str, list[str]] | None = None, answers: list[dict] | None = None,
                 elsewhere: list[dict] | None = None, waiting_msgs: list[dict] | None = None,
                 patch: dict | None = None) -> dict:
    """The whole graph, or with `patch` ({changed, next_task_id, next_question_id}) only the changes."""
    prompt = "\n\n".join(([
        "# What changed since the previous graph (update only what these affect)",
        json.dumps(patch["changed"], indent=2),
        "# Next free ids",
        f"task {patch['next_task_id']}, question {patch['next_question_id']}",
    ] if patch else []) + [
        "# Mission scope",
        scope.strip() or "(none: include all of the agents' work)",
        "# Agents",
        json.dumps(agent_records, indent=2),
        "# Previous graph",
        json.dumps(previous, indent=2) if previous else "(none)",
        "# Trash (removed from the board by the human; do not recreate)",
        json.dumps(trashed, indent=2) if trashed else "(empty)",
        "# Alerts dismissed by the human (don't raise again unless something materially new happened)",
        json.dumps(dismissed, indent=2) if dismissed else "(none)",
        "# Statuses set explicitly (keep these)",
        json.dumps(overrides, indent=2) if overrides else "(none)",
        "# Tasks added explicitly (keep every one)",
        json.dumps(added, indent=2) if added else "(none)",
        "# Task fields set explicitly (keep these values)",
        json.dumps(edits, indent=2) if edits else "(none)",
        "# Notes from the human, by task",
        json.dumps(notes, indent=2) if notes else "(none)",
        "# Tags the human put on tasks (organizing labels only)",
        json.dumps(tags, indent=2) if tags else "(none)",
        "# Answers from the human on the board (decisions; keep these questions answered)",
        json.dumps(answers, indent=2) if answers else "(none)",
        "# Messages waiting for delivery (close the unactionable ones in closed_messages)",
        json.dumps(waiting_msgs, indent=2) if waiting_msgs else "(none)",
        "# Work tracked on the agents' other Missions (belongs there; see the rules)",
        json.dumps(elsewhere, indent=2) if elsewhere else "(none)",
        "# Reserved task ids (in use elsewhere on this Mission; never output or reuse)",
        ", ".join(reserved_ids) if reserved_ids else "(none)",
    ])
    if patch:
        return model_json("graph", GRAPH_SYSTEM + PATCH_RULES, prompt, GRAPH_PATCH_SCHEMA, label)
    return model_json("graph", GRAPH_SYSTEM, prompt, GRAPH_SCHEMA, label)


STALE_SYSTEM = """You review a task board for a human running several coding agents. Each task \
listed here looks stale: nobody seems to be working on it, or its owner seems finished or stuck. \
Using the owners' current records and the human's notes, decide each one:
- "done": the work was clearly finished (an agent says so, or it shipped).
- "dropped": it was clearly abandoned, superseded by another task, or no longer relevant.
- "keep": it's still real work someone should do, or you're not sure. When in doubt, keep.
Give a short reason that cites the evidence (which agent said what, or which task replaced it). \
Never close a task only because it's old or unowned."""

STALE_SCHEMA = {
    "type": "object",
    "properties": {
        "decisions": {
            "type": "array",
            "items": {
                "type": "object",
                "properties": {
                    "id": {"type": "string"},
                    "verdict": {"type": "string", "enum": ["keep", "done", "dropped"]},
                    "reason": {"type": "string"},
                },
                "required": ["id", "verdict", "reason"],
            },
        },
    },
    "required": ["decisions"],
}


def review_stale(scope: str, candidates: list[dict], owners: list[dict], other_tasks: list[dict],
                 notes: list[dict], label: str) -> dict:
    prompt = "\n\n".join([
        "# Mission scope", scope.strip() or "(none)",
        "# Tasks to review (with why each looks stale)", json.dumps(candidates, indent=2),
        "# Their owners' current records", json.dumps(owners, indent=2) if owners else "(none: unowned)",
        "# The rest of the board (titles and statuses, to spot replacements)", json.dumps(other_tasks),
        "# Notes from the human on these tasks", json.dumps(notes, indent=2) if notes else "(none)",
    ])
    return model_json("graph", STALE_SYSTEM, prompt, STALE_SCHEMA, label)
