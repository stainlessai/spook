"""spook <command>

  hook                 herdr event hook: queue the pane if its agent is on a Mission
  closed               herdr event hook (pane/tab/workspace closed): mark agents that are gone
  sync                 re-check every agent on a Mission and rebuild graphs
  track   [opts]       add agents to the active Mission (or --mission ID)
  untrack [opts]       remove them
                       opts: --pane ID | --workspace ID (default: current workspace)
  mission list
  mission new NAME [--scope TEXT]   prints the new Mission's id
  mission use ID       show this Mission on this workspace's board (each herdr workspace
                       remembers its own; outside herdr, sets the default)
  mission rename ID NEW_NAME
  mission scope ID TEXT
                       Missions are named by id (M1, M2, ...; see `mission list`), never by name.
  task add TITLE [--detail TEXT] [--depends T3,T4] [--concern NAME] [--mission ID]
                       put a task on the board. Without --mission: every Mission the
                       calling agent's pane is on. The model keeps it (same id and title).
  task done TASK [--mission ID]    mark a task done; the model keeps it done
  task reopen TASK [--mission ID]  reopen a done task
  task update TASK [--title T] [--detail T] [--status S] [--concern NAME] [--owners A1,A2]
                   [--depends T3,T4 | --add-depends T5 | --remove-depends T3]
                   [--priority N] [--release FIELD,...] [--mission ID]
                       set fields; the model keeps them until released (--release hands
                       title, detail, status, concern, owners or depends back to the model,
                       and clears priority). Priority: 0 (P0) is highest and means drop
                       everything; use it rarely. Then 1, 2, ... Only people and agents set it.
  task trash TASK [--mission ID]
                       take a task off a board that it doesn't belong on (the analysis won't
                       bring it back; the human can restore it from the Trash tab)
  task move TASK --to MISSION [--same-as TASK | --new] [--mission ID]
                       move a task to the Mission it belongs on. --same-as names the task
                       already tracking it there; --new adds it even if a similar one exists
  mission branch AGENT NAME [--scope TEXT] [--with T5,T6] [--mission ID]
                       move an agent out to a new Mission, taking the tasks it alone owns
                       (and unowned ones that depend on them) with their notes, tags,
                       priorities and statuses, plus its questions and decisions. --with
                       brings tasks it shares with other agents too
  task list [--mission ID]
                       the Mission's tasks: id, status, priority, owners, title, dependencies
  tell AGENT TEXT [--task TASK] [--mission ID]
                       leave a message for another agent (A4). Not sent: the human sees it
                       on the board and delivers it (g types it into the agent, unsent).
  agents [--mission ID]
                       the Mission's agents: id, status, workspace, what they're doing
  guide                for agents: what spook is and how to use it (read this first)
  install-cli [--keys | --no-keys] [--sidebar | --no-sidebar] [--claude-md | --no-claude-md]
                       put a `spook` command in ~/.local/bin so agents can run it. Then
                       (each asked, or set by its flag) bind prefix+shift+s to the board and
                       add the sidebar 👻 in herdr's config (validated by herdr, backed up),
                       and add a one-line pointer to `spook guide` to ~/.claude/CLAUDE.md
  open                 dock the board on the right of the current tab (or close it)
  questions [--all] [--mission ID]
                       what agents asked the human and are waiting on (Q1, Q2, ...); --all
                       adds the decisions
  decisions [--mission ID]
                       the human's decisions: questions agents asked, and the answers
  models               which model each kind of call uses (agent summaries, task graphs,
                       chat), and the providers in config.toml
  models test [ROLE | PROVIDER:MODEL ...]
                       send each a tiny structured request and report whether it works
                       (default: every model the roles use)
  board                run the board UI in this terminal
  detail               the board's detail, popped out (z on the board opens it)
  status               Missions, their agents and graph counts, worker state
"""

from __future__ import annotations

import json
import os
import sys
import time

from . import herdr, herdr_config, messages, missions
from .paths import load_config, log, read_json, session_name, state_dir
from .analyze import STATUS
from .worker import (
    FINISHED, mark_gone, reassign_closed, add_task, enqueue, live_agents, mission_records, rebuild_graph, release_status, run_worker,
    parse_priority, set_task_status, update_task,
)


def _context() -> dict:
    try:
        return json.loads(os.environ.get("HERDR_PLUGIN_CONTEXT_JSON") or "{}")
    except json.JSONDecodeError:
        return {}


def _opt(argv: list[str], name: str) -> str | None:
    return argv[argv.index(name) + 1] if name in argv and argv.index(name) + 1 < len(argv) else None


def _mission_arg(argv: list[str]) -> str:
    given = _opt(argv, "--mission")
    if not given:
        return missions.active()
    return _mission_id(given)


def _mission_id(given: str) -> str:
    mid = missions.find(given)
    if not mid:
        known = ", ".join(f"{m} ({i['name']})" for m, i in missions.all_missions().items())
        sys.exit(f"no Mission with id {given!r}. Use an id from `spook mission list`: {known}")
    return mid


def cmd_hook() -> None:
    try:
        ev = json.loads(os.environ.get("HERDR_PLUGIN_EVENT_JSON") or "{}")
    except json.JSONDecodeError:
        return
    data = ev.get("data") if isinstance(ev.get("data"), dict) else ev
    status = str(data.get("agent_status") or "").lower()
    pane = data.get("pane_id")
    if status not in FINISHED or not pane:
        return
    # Cheap check first: panes of known members (a /clear keeps the pane, so this
    # also catches a new session that the sync will then follow).
    if pane not in missions.all_member_panes():
        return
    enqueue(pane)
    run_worker()


def cmd_closed() -> None:
    # Cheap: one `herdr agent list`, no model calls. The graph learns about it at the next rebuild.
    # The event can arrive before herdr drops the agent from its list: look again briefly.
    for _ in range(3):
        gone = mark_gone()
        if gone:
            break
        time.sleep(1)
    if gone:
        log(f"agents closed: {', '.join(gone)}")
        for mid in missions.all_missions():
            reassign_closed(mid)


def cmd_sync() -> None:
    enqueue("*")
    if not run_worker():
        print("spook: analysis already running; queued a full sync.")


def cmd_track(on: bool, argv: list[str]) -> None:
    mid = _mission_arg(argv)
    pane = _opt(argv, "--pane")
    ws = _opt(argv, "--workspace") or _context().get("workspace_id") or os.environ.get("HERDR_WORKSPACE_ID")
    agents = live_agents()
    chosen = [a for a in agents if a["pane_id"] == pane] if pane else [a for a in agents if a["workspace_id"] == ws]
    if not chosen:
        sys.exit("no Claude agents found for that pane/workspace")
    name = missions.info(mid)["name"]
    for a in chosen:
        if on:
            missions.add_agent(mid, a)
        else:
            missions.remove_agent(mid, a["agent_session"]["value"])
    msg = f"{'Added' if on else 'Removed'} {len(chosen)} agent(s) {'to' if on else 'from'} Mission '{name}'"
    print(msg)
    log(msg)
    if on:
        enqueue("*")
        run_worker()
    else:
        rebuild_graph(mid)


def cmd_mission_branch(alias: str, name: str, argv: list[str]) -> None:
    from .worker import agent_sessions, branch_agent, branch_plan
    if not name:
        sys.exit("the new Mission needs a name")
    if _opt(argv, "--mission"):
        src = _mission_arg(argv)
    else:
        on = [m for m in missions.all_missions() if agent_sessions(m, alias)]
        if not on:
            sys.exit(f"{alias} isn't on any Mission")
        if len(on) > 1:
            sys.exit(f"{alias} is on several Missions ({', '.join(on)}); pass --mission ID for the one to leave")
        src = on[0]
    if not agent_sessions(src, alias):
        sys.exit(f"{alias} isn't on Mission {src}")
    plan = branch_plan(src, alias)
    extra = _ids(_opt(argv, "--with"))
    bad = [x for x in extra if x not in plan["shared"]]
    if bad:
        sys.exit(f"--with takes tasks {alias} shares with other agents on {src}: "
                 f"{', '.join(plan['shared']) or '(none)'}; not {', '.join(bad)}")
    _, caller = _caller()
    new, moved = branch_agent(src, alias, name, _opt(argv, "--scope") or "", extra,
                              None if caller == "the human" else caller)
    left = [x for x in plan["shared"] if x not in extra]
    msg = (f"Branched {alias} from '{missions.info(src)['name']}' ({src}) to new Mission '{name}' ({new}), "
           f"with {len(moved)} task{'s' * (len(moved) != 1)}: {', '.join(moved) or '(none)'}")
    print(msg + (f". Shared tasks left behind: {', '.join(left)}" if left else ""))
    log(msg)
    enqueue("*")


def cmd_mission(argv: list[str]) -> None:
    sub = argv[0] if argv else "list"
    if sub == "list":
        act = missions.active()
        for mid, m in missions.all_missions().items():
            n = len(missions.members(mid))
            print(f"{'*' if mid == act else ' '} {mid}  {m['name']}  ({n} agents)"
                  + (f"\n    scope: {m['scope']}" if m.get("scope") else ""))
    elif sub == "branch" and len(argv) > 2 and not argv[1].startswith("--"):
        cmd_mission_branch(argv[1].strip().upper(), argv[2].strip(), argv[3:])
    elif sub == "new" and len(argv) > 1:
        mid = missions.create(argv[1], _opt(argv, "--scope") or "")
        print(f"Created and switched to Mission '{argv[1]}' ({mid})")
    elif sub in ("use", "rename", "scope") and len(argv) > 1:
        mid = _mission_id(argv[1])
        if sub == "use":
            missions.set_active(mid)
            ws = missions.current_workspace()
            print(f"{'This workspace' if ws else 'The default'} now shows Mission "
                  f"'{missions.info(mid)['name']}' ({mid})")
            return
        elif sub == "rename" and len(argv) > 2:
            missions.update(mid, name=argv[2])
        elif sub == "scope" and len(argv) > 2:
            missions.update(mid, scope=" ".join(argv[2:]))
        else:
            sys.exit(__doc__)
        print("ok")
    else:
        sys.exit(__doc__)


def _caller() -> tuple[list[str], str]:
    """(Missions the calling pane's agent is on, its alias or "the human")."""
    pane = os.environ.get("HERDR_PANE_ID")
    hits, alias = [], "the human"
    for mid in missions.all_missions():
        for sid, m in missions.members(mid).items():
            if pane and m.get("pane_id") == pane:
                hits.append(mid)
                alias = read_json(state_dir() / "agents" / f"{sid}.json", {}).get("alias") or alias
    return hits, alias


def _target_missions(argv: list[str]) -> tuple[list[str], str]:
    hits, alias = _caller()
    if _opt(argv, "--mission"):
        return [_mission_arg(argv)], alias
    if hits:
        return hits, alias
    if os.environ.get("HERDR_PANE_ID"):
        known = ", ".join(f"{m} ({i['name']})" for m, i in missions.all_missions().items())
        sys.exit(f"This pane's agent isn't on a Mission. Pass --mission ID (one of: {known}).")
    return [missions.active()], alias


def cmd_task(argv: list[str]) -> None:
    sub = argv[0] if argv else ""
    if sub == "add" and len(argv) > 1 and not argv[1].startswith("--"):
        title = argv[1].strip()
        if not title:
            sys.exit("the title can't be empty")
        deps = [x.strip().upper() for x in (_opt(argv, "--depends") or "").split(",") if x.strip()]
        mids, alias = _target_missions(argv)
        for mid in mids:
            tid, unknown = add_task(mid, title, _opt(argv, "--detail") or "", deps, _opt(argv, "--concern"), alias)
            msg = f"Added {tid} to Mission '{missions.info(mid)['name']}': {title}"
            if unknown:
                msg += f"  (ignored dependencies not on this board: {', '.join(unknown)})"
            print(msg)
            log(msg)
        print(WHO_SEES)
    elif sub in ("done", "reopen") and len(argv) > 1 and not argv[1].startswith("--"):
        tid = argv[1].strip().upper()
        mids, alias = _target_missions(argv)
        hits = 0
        for mid in mids:
            # Run outside an agent's pane, it's the human's own decision (like c on the board).
            prev = set_task_status(tid, "done" if sub == "done" else "open", mid,
                                   None if alias == "the human" else alias)
            if prev is None:
                continue
            hits += 1
            msg = f"{tid} on Mission '{missions.info(mid)['name']}': {prev} -> {'done' if sub == 'done' else 'open'}"
            print(msg)
            log(f"{msg} (by {alias})")
        if not hits:
            sys.exit(f"no task {tid} on " + ", ".join(f"'{missions.info(m)['name']}'" for m in mids))
        print(WHO_SEES)
    elif sub in ("trash", "move") and len(argv) > 1 and not argv[1].startswith("--"):
        cmd_task_trash_move(sub, argv[1].strip().upper(), argv[2:])
    elif sub == "update" and len(argv) > 1 and not argv[1].startswith("--"):
        cmd_task_update(argv[1].strip().upper(), argv[2:])
    elif sub == "list":
        mids, _ = _target_missions(argv)
        for mid in mids:
            g = read_json(missions.mission_dir(mid) / "graph.json", {})
            print(f"# {missions.info(mid)['name']}")
            for t in g.get("tasks", []):
                deps = f"  <- {', '.join(t['depends_on'])}" if t.get("depends_on") else ""
                p = f"P{t['priority']}" if t.get("priority") is not None else "-"
                print(f"{t['id']:>5}  {t['status']:<11} {p:<4} {','.join(t.get('owners', [])) or '-':<8} {t['title']}{deps}")
    else:
        sys.exit(__doc__)


def _words(s: str) -> set[str]:
    return {w for w in "".join(c.lower() if c.isalnum() else " " for c in s).split() if len(w) > 2}


def cmd_task_trash_move(sub: str, tid: str, argv: list[str]) -> None:
    """Take a task off a board (trash), or move it to another Mission's board."""
    from .worker import trash_task
    mids, alias = _target_missions(argv)
    hits = [m for m in mids if any(t["id"] == tid for t in
                                   read_json(missions.mission_dir(m) / "graph.json", {}).get("tasks", []))]
    if not hits:
        sys.exit(f"no task {tid} on " + ", ".join(f"'{missions.info(m)['name']}' ({m})" for m in mids))
    if len(hits) > 1:
        sys.exit(f"{tid} is on several of your Missions ({', '.join(hits)}); pass --mission ID")
    src = hits[0]
    task = next(t for t in read_json(missions.mission_dir(src) / "graph.json", {})["tasks"] if t["id"] == tid)
    by = None if alias == "the human" else alias
    name = lambda m: f"'{missions.info(m)['name']}' ({m})"
    if sub == "trash":
        trash_task(tid, src, by=by)
        msg = f"Trashed {tid} on {name(src)}: {task['title']}"
        print(msg + ". spook's analysis won't bring it back; the human can restore it from the Trash tab.")
        log(f"{msg} (by {alias})")
        return
    dest = _opt(argv, "--to")
    if not dest:
        sys.exit("say where: spook task move T11 --to M1 [--same-as T77 | --new]")
    dest = _mission_id(dest)
    if dest == src:
        sys.exit(f"{tid} is already on {name(dest)}")
    dg = read_json(missions.mission_dir(dest) / "graph.json", {})
    same = (_opt(argv, "--same-as") or "").strip().upper()
    if same:
        target = next((t for t in dg.get("tasks", []) if t["id"] == same), None)
        if not target:
            sys.exit(f"no task {same} on {name(dest)}")
        trash_task(tid, src, by=by, moved_to=dest)
        msg = f"Moved {tid} off {name(src)}: it's {same} on {name(dest)} ({target['title']})"
    else:
        mine = _words(task["title"])
        close = [t for t in dg.get("tasks", []) if mine and len(mine & _words(t["title"])) / len(mine) >= 0.5]
        if close and "--new" not in argv:
            print(f"{name(dest)} may already have this task:")
            for t in close[:5]:
                print(f"  {t['id']:>5}  {t['status']:<11} {t['title']}")
            sys.stdout.flush()
            sys.exit(f"If one of them is it: spook task move {tid} --to {dest} --same-as <id>. "
                     f"Otherwise add it there anyway: spook task move {tid} --to {dest} --new")
        new_id, _ = add_task(dest, task["title"], task.get("detail", ""), [], None, alias)
        trash_task(tid, src, by=by, moved_to=dest)
        msg = f"Moved {tid} from {name(src)} to {name(dest)} as {new_id}: {task['title']}"
    print(msg)
    log(f"{msg} (by {alias})")
    print(WHO_SEES)


# Agents tend to guess what happens next ("others will see it at the next snapshot").
WHO_SEES = ("The board shows this now, and spook's analysis keeps it. Other agents are not "
            "notified. If one needs to know, leave it a message: spook tell A4 \"...\" [--task T7] "
            "(the human delivers it). `spook agents` lists the agents.")


def _ids(v: str | None) -> list[str]:
    return list(dict.fromkeys(x.strip().upper() for x in (v or "").split(",") if x.strip()))


def cmd_task_update(tid: str, argv: list[str]) -> None:
    fields = {"--title": "title", "--detail": "detail", "--concern": "concern"}
    release = [x.strip().lower() for x in (_opt(argv, "--release") or "").split(",") if x.strip()]
    release = ["depends_on" if x in ("depends", "depends_on") else x for x in release]
    bad = [x for x in release if x not in ("title", "detail", "status", "concern", "owners", "depends_on", "priority")]
    if bad:
        sys.exit(f"can't release {', '.join(bad)}: use title, detail, status, concern, owners, depends or priority")
    prio = _opt(argv, "--priority")
    if prio is not None:
        prio = parse_priority(prio)
        if prio is None:
            sys.exit("priority must be a whole number from 0 (P0, highest) up, e.g. 2 or P2")
    status = _opt(argv, "--status")
    if status and status not in STATUS:
        sys.exit(f"status must be one of: {', '.join(STATUS)}")
    mids, alias = _target_missions(argv)
    by = None if alias == "the human" else alias
    hits = 0
    for mid in mids:
        g = read_json(missions.mission_dir(mid) / "graph.json", {})
        by_id = {t["id"]: t for t in g.get("tasks", [])}
        task = by_id.get(tid)
        if not task:
            continue
        hits += 1
        changes = {f: _opt(argv, flag).strip() for flag, f in fields.items() if _opt(argv, flag) is not None}
        if changes.get("title") == "":
            sys.exit("the title can't be empty")
        notes = []
        deps = None
        if _opt(argv, "--depends") is not None:
            deps = _ids(_opt(argv, "--depends"))
        if _opt(argv, "--add-depends") or _opt(argv, "--remove-depends"):
            base = deps if deps is not None else list(task.get("depends_on", []))
            drop = set(_ids(_opt(argv, "--remove-depends")))
            deps = [x for x in base + _ids(_opt(argv, "--add-depends")) if x not in drop]
        if deps is not None:
            unknown = [x for x in deps if x not in by_id or x == tid]
            if unknown:
                notes.append(f"ignored dependencies not on this board: {', '.join(unknown)}")
            changes["depends_on"] = list(dict.fromkeys(x for x in deps if x in by_id and x != tid))
        if prio is not None:
            changes["priority"] = prio
        if _opt(argv, "--owners") is not None:
            known = {r["alias"] for r in mission_records(mid)}
            owners = _ids(_opt(argv, "--owners"))
            unknown = [x for x in owners if x not in known]
            if unknown:
                notes.append(f"ignored agents not on this Mission: {', '.join(unknown)}")
            if owners and len(unknown) == len(owners):
                notes.append("owners left unchanged")
            else:  # An empty --owners "" clears them on purpose.
                changes["owners"] = [x for x in owners if x in known]
        name = missions.info(mid)["name"]
        if not changes and not status and not release:
            sys.exit(f"{tid}: nothing changed" + "".join(f"  ({n})" for n in notes) if notes else __doc__)
        if changes or [x for x in release if x != "status"]:
            update_task(mid, tid, changes, [x for x in release if x != "status"], by)
        if "status" in release:
            release_status(tid, mid)
        if status:
            set_task_status(tid, status, mid, by)
        what = [f"{f}" for f in changes] + (["status"] if status else [])
        msg = f"{tid} on Mission '{name}': " + ", ".join(
            ([f"set {', '.join(what)}"] if what else []) + ([f"released {', '.join(release)}"] if release else []))
        print(msg + "".join(f"  ({n})" for n in notes))
        log(f"{msg} (by {alias})")
    if not hits:
        sys.exit(f"no task {tid} on " + ", ".join(f"'{missions.info(m)['name']}'" for m in mids))
    print(WHO_SEES)


def cmd_tell(argv: list[str]) -> None:
    if len(argv) < 2 or argv[0].startswith("--") or argv[1].startswith("--"):
        sys.exit(__doc__)
    to, text = argv[0].strip().upper(), argv[1].strip()
    if not text:
        sys.exit("the message can't be empty")
    task = (_opt(argv, "--task") or "").strip().upper() or None
    hits, sender = _caller()
    if _opt(argv, "--mission"):
        mids = [_mission_arg(argv)]
    else:
        mids = [m for m in (hits or [missions.active()])
                if to in {r["alias"] for r in mission_records(m)}]
    if not mids:
        sys.exit(f"{to} isn't on any of your Missions. `spook agents` lists the agents you can message.")
    if to == sender:
        sys.exit("that's you")
    for mid in mids:
        recs = {r["alias"]: r for r in mission_records(mid)}
        if to not in recs:
            sys.exit(f"{to} isn't on Mission '{missions.info(mid)['name']}'. `spook agents` lists its agents.")
        g = read_json(missions.mission_dir(mid) / "graph.json", {})
        if task and task not in {t["id"] for t in g.get("tasks", [])}:
            sys.exit(f"no task {task} on Mission '{missions.info(mid)['name']}'")
        messages.add(mid, sender, to, text, task)
        note = "  (its pane is closed; the human would have to start a new agent)" if recs[to].get("gone") else ""
        print(f"Queued for {to} on Mission '{missions.info(mid)['name']}'.{note}")
        log(f"message {sender} -> {to} on {mid}" + (f" about {task}" if task else ""))
    print(f"{to} hasn't seen it yet: the human sees it on the board and delivers it when ready "
          f"(typed into {to}'s input, not sent). Don't wait on a reply in this turn.")


def cmd_agents(argv: list[str]) -> None:
    mids, me = _target_missions(argv)
    for mid in mids:
        print(f"# {missions.info(mid)['name']} ({mid})")
        for r in mission_records(mid):
            rec = r.get("record") or {}
            state = "closed" if r.get("gone") else (r.get("agent_status") or "?")
            you = "  (you)" if r["alias"] == me else ""
            print(f"{r['alias']:>4}  {state:<8} {r.get('workspace', ''):<20} {rec.get('title', '')}{you}")


GUIDE = """# spook: a guide for coding agents

spook is a task board for a human running several coding agents at once (you are
one of them), usually in herdr panes. It watches the agents' conversations and
keeps a task graph per Mission: tasks, who owns them, what depends on what, and
alerts for the human. The human reads it in a terminal UI. You use the `spook`
command; there is no file format or API to learn, and nothing to set up.

## Ids
- Tasks are T1, T2, ...; agents are A1, A2, ... (you are one); Missions are M1, M2, ...
- A Mission is one effort with its own agents and board. Commands without
  --mission act on every Mission your pane is on, so you usually don't pick one.

{context}
## Look around
  spook task list                  tasks: id, status, priority, owners, title, dependencies
  spook agents                     the other agents and what they're doing
  spook decisions                  what the human already decided (answers to agents' questions)
  spook questions                  what agents asked the human that's still open
  spook mission list               the Missions
Check `spook decisions` before asking the human something: it may be decided already.

## Add work
One task per concrete step someone has to do; a short imperative title; the
how-to (commands, files, checks) in --detail. Wire up order with --depends.
  spook task add "Apply the IAM change in prod" --depends T3 --detail "terraform apply in infra/prod; check ..."
  spook task add "..." --concern "Prod rollout"      groups related tasks under a theme
Each add prints the new id; use it in later --depends. Check `spook task list`
first and don't duplicate a task that's already there.

## Keep it current
  spook task done T7               when you finish a task (spook task reopen T7 to undo)
  spook task update T7 --status blocked --add-depends T12 --owners A3
  spook task update T7 --priority 1    0 (P0) = drop everything, rare; then 1, 2, ...
  spook task update T7 --release status   hand a field back to spook's analysis
What you set sticks: spook's analysis keeps it until released.

## Wrong board?
A task on a Mission it doesn't belong to (e.g. work tracked on another of your Missions):
  spook task move T11 --to M1 --same-as T77   it's T77 there; take it off this board
  spook task move T11 --to M1                 add it there, take it off here
  spook task trash T11                        it belongs nowhere

## Talk to other agents
  spook tell A4 "the API now needs X" --task T7
Messages aren't sent; the human sees them on the board and delivers them.
Nobody else is notified of anything you do with spook.

## Don't
- Don't make tasks about the board itself (adding tasks, messages, status changes).
- Don't track your own minor steps; tasks are for work others should see or that
  outlives this conversation.

`spook --help` lists every command and option.
"""


def cmd_guide() -> None:
    hits, alias = _caller()
    if hits:
        names = ", ".join(f"{m} ({missions.info(m)['name']})" for m in hits)
        ctx = f"## You\nYou are {alias}, on {names}. Your commands act there.\n"
    elif os.environ.get("HERDR_PANE_ID"):
        ctx = ("## You\nYour pane isn't on a Mission yet, so pass --mission ID (see `spook mission list`) "
               "or ask the human to add you (w on the board).\n")
    else:
        ctx = f"## You\nYou're not in a herdr pane; commands act on the active Mission ({missions.active()}).\n"
    if session_name() != "default":
        ctx += (f"This is herdr session '{session_name()}': its Missions, tasks and agents are separate "
                "from other herdr sessions'.\n")
    print(GUIDE.replace("{context}", ctx))


POINTER_MARK = "<!-- spook -->"
POINTER = ("- spook: the human may track this work on a spook task board. If they mention spook, "
           "a Mission, or ids like T12/A3/M1, run `spook guide` before anything else. " + POINTER_MARK)


def _add_pointer(path: str) -> None:
    text = open(path).read() if os.path.exists(path) else ""
    if POINTER_MARK in text:
        print(f"{path} already points to `spook guide`")
        return
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "a") as f:
        f.write(("" if not text or text.endswith("\n\n") else "\n" if text.endswith("\n") else "\n\n")
                + "## Task board\n" + POINTER + "\n")
    print(f"Added a pointer to `spook guide` to {path}")


def cmd_install_cli(argv: list[str]) -> None:
    root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    target = os.path.expanduser("~/.local/bin/spook")
    if os.path.exists(target) and "spook" not in open(target, errors="replace").read():
        sys.exit(f"{target} exists and isn't spook's; not touching it")
    os.makedirs(os.path.dirname(target), exist_ok=True)
    with open(target, "w") as f:
        f.write(f'#!/usr/bin/env bash\n# spook CLI (written by `spook install-cli`)\nexec bash "{root}/bin/spook" "$@"\n')
    os.chmod(target, 0o755)
    print(f"Wrote {target}")
    if os.path.dirname(target) not in os.environ.get("PATH", "").split(":"):
        print("~/.local/bin isn't on your PATH; add it so agents can run `spook`.")
    edits = []
    if _ask(argv, "keys", f"\nBind {herdr_config.DEFAULT_KEY} to open and close the board in herdr's config "
                          f"({herdr_config.config_path()})?"):
        edits.append(("keybinding", herdr_config.add_key))
    if _ask(argv, "sidebar", "\nShow a 👻 in herdr's sidebar next to workspaces with a board open "
                             "(adds $spook to the sidebar's Space rows)?"):
        edits.append(("sidebar ghost", herdr_config.add_sidebar))
    if edits:
        _herdr_config_step(edits)  # One write, one backup.
    md = os.path.expanduser("~/.claude/CLAUDE.md")
    if _ask(argv, "claude-md", f"\nSo agents know about spook, add this line to {md}?\n  {POINTER}"):
        _add_pointer(md)


def _ask(argv: list[str], flag: str, question: str) -> bool:
    """--FLAG says yes, --no-FLAG says no; otherwise ask, or (no terminal) skip and say how."""
    if f"--no-{flag}" in argv:
        return False
    if f"--{flag}" in argv:
        return True
    if not sys.stdin.isatty():
        print(f"Skipped: {question.strip().splitlines()[0]} Run `spook install-cli --{flag}` to do it.")
        return False
    print(question)
    return input("[y/N] ").strip().lower() in ("y", "yes")


def _herdr_config_step(edits: list) -> None:
    try:
        done, manual = herdr_config.apply(edits)
    except herdr_config.Unsafe as e:
        done, manual = [], [str(e)]
    if done:
        print("Updated herdr's config: " + "; ".join(done))
    already = [n for n, _ in edits if n not in done and not any(m.startswith(n) for m in manual)]
    if already and not any(m.startswith("herdr ") for m in manual):
        print(f"herdr's config already has: {', '.join(already)}.")
    for m in manual:
        print(f"Not changed automatically. {m}")


def cmd_status() -> None:
    print(f"herdr session: {session_name()}  (each herdr session has its own Missions and agents)")
    print(f"state: {state_dir()}")
    act = missions.active()
    for mid, m in missions.all_missions().items():
        g = read_json(missions.mission_dir(mid) / "graph.json", {})
        open_ = len([t for t in g.get("tasks", []) if t["status"] not in ("done", "dropped")])
        print(f"{'*' if mid == act else ' '} {mid} {m['name']}: {len(missions.members(mid))} agents, "
              f"{len(g.get('tasks', []))} tasks ({open_} open), {len(g.get('alerts', []))} alerts")
    try:
        from . import llm
        print("models: " + ", ".join(f"{r} {llm.target(r).label}" for r in llm.ROLES) + "  (spook models)")
    except Exception as e:
        print(f"models: config.toml error: {e}")
    print(f"worker: {read_json(state_dir() / 'status.json', {})}")


def cmd_questions(argv: list[str], decided_only: bool) -> None:
    from . import questions
    mids, _ = _target_missions(argv)
    for mid in mids:
        g = read_json(missions.mission_dir(mid) / "graph.json", {})
        open_ = [] if decided_only else questions.open_questions(g)
        decided = questions.decisions(g) if decided_only or "--all" in argv else []
        print(f"# {missions.info(mid)['name']} ({mid})")
        if not open_ and not decided:
            print("No decisions yet." if decided_only else "No open questions.")
        for q in sorted(open_, key=lambda q: (not q.get("blocking"), q["id"])):
            waits = f"  [waits: {', '.join(q['task_ids'])}]" if q.get("task_ids") else ""
            print(f"{q['id']:>4}  {'blocking' if q.get('blocking') else 'open':<8}  "
                  f"asked by {', '.join(q.get('asked_by', [])) or '?'}: {q.get('text', '')}{waits}")
        for q in decided:
            ans = "(settled without an answer)" if q.get("settled") and not q.get("answer") else q.get("answer", "")
            print(f"{q['id']:>4}  decided   {q.get('text', '')}\n        → {ans}")


def cmd_models(argv: list[str]) -> None:
    from . import llm
    from .paths import config_dir
    path = config_dir() / "config.toml"
    print(f"config: {path}" + ("" if path.exists() else "  (not created: the defaults below apply)"))
    try:
        cfg = load_config()
        provs = llm.providers(cfg)
    except Exception as e:  # A TOML syntax error or a bad provider type.
        sys.exit(f"config.toml: {e}")
    if argv[:1] == ["test"]:
        wanted = argv[1:] or list(llm.ROLES)
        seen = set()
        bad = 0
        for w in wanted:
            try:
                t = llm.target(w, cfg) if w in llm.ROLES else llm.target("test", cfg, override=w)
            except llm.ConfigError as e:
                print(f"✗ {e}")
                bad += 1
                continue
            if t.label in seen:
                continue
            seen.add(t.label)
            print(f"… {t.label} ({t.type})", end="", flush=True)
            ok, report = llm.test(t, int(t.cfg.get("timeout_seconds", cfg["claude_timeout_seconds"])))
            bad += not ok
            print(f"\r{'✓' if ok else '✗'} {t.label} ({t.type}): {report}")
        sys.exit(1 if bad else 0)
    rows = []
    for role, what in (("agent", "per-agent summaries"), ("graph", "Mission task graphs"), ("chat", "the Chat tab")):
        try:
            t = llm.target(role, cfg)
            ctx = t.context_chars()
            rows.append((role, t.label, t.type, f"{ctx:,} chars" if ctx else "-", what))
        except llm.ConfigError as e:
            rows.append((role, "ERROR", "", "", str(e)))
    w = [max(len(r[i]) for r in rows + [("role", "model", "provider type", "input limit", "")]) for i in range(4)]
    print()
    print(f"{'role':<{w[0]}}  {'model':<{w[1]}}  {'provider type':<{w[2]}}  {'input limit':<{w[3]}}  used for")
    for r in rows:
        print(f"{r[0]:<{w[0]}}  {r[1]:<{w[1]}}  {r[2]:<{w[2]}}  {r[3]:<{w[3]}}  {r[4]}")
    print("\nproviders:")
    for name, p in provs.items():
        where = p.get("base_url") or {"claude-cli": "the claude command (headless Claude Code)",
                                       "anthropic": "the Claude API", "openai": "https://api.openai.com/v1",
                                       "ollama": "http://localhost:11434"}[p["type"]]
        extra = f", key from ${p['api_key_env']}" if p.get("api_key_env") else ""
        print(f"  {name:<12} {p['type']:<11} {where}{extra}{'  (built in)' if name in llm.BUILTIN and name not in (cfg.get('providers') or {}) else ''}")
    print("\nSet them in config.toml: [providers.NAME] (type, base_url, ...) and [models] agent/graph/chat = "
          "\"provider:model\". `spook models test` checks they work.")


# Background work (hooks, sync, the worker) covers every Mission; the rest acts on the workspace's.
UNPINNED = {"hook", "closed", "sync", "open", "board", "detail", "install-cli"}


def main(argv: list[str]) -> None:
    cmd = argv[0] if argv else "board"
    if cmd not in UNPINNED and os.environ.get("HERDR_WORKSPACE_ID"):
        missions.use_workspace(os.environ["HERDR_WORKSPACE_ID"])
    if cmd == "hook":
        cmd_hook()
    elif cmd == "closed":
        cmd_closed()
    elif cmd == "sync":
        cmd_sync()
    elif cmd in ("track", "untrack"):
        cmd_track(cmd == "track", argv[1:])
    elif cmd == "mission":
        cmd_mission(argv[1:])
    elif cmd == "task":
        cmd_task(argv[1:])
    elif cmd == "tell":
        cmd_tell(argv[1:])
    elif cmd == "agents":
        cmd_agents(argv[1:])
    elif cmd == "install-cli":
        cmd_install_cli(argv[1:])
    elif cmd == "guide":
        cmd_guide()
    elif cmd == "open":
        herdr.toggle_board()
    elif cmd == "board":
        from .tui import run
        run()
    elif cmd == "detail":
        from .popout import run_reader
        run_reader()
    elif cmd == "status":
        cmd_status()
    elif cmd == "models":
        cmd_models(argv[1:])
    elif cmd == "questions":
        cmd_questions(argv[1:], decided_only=False)
    elif cmd == "decisions":
        cmd_questions(argv[1:], decided_only=True)
    else:
        print(__doc__)
        sys.exit(2)


if __name__ == "__main__":
    main(sys.argv[1:])
