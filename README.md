<p align="center">
  <img src="assets/spook-ghost.svg" alt="spook" width="128" height="128">
</p>

<h1 align="center">spook</h1>

A [herdr](https://herdr.dev) plugin for people running many coding agents at
once on work that cuts across projects.

Spook reads the conversations of the agents you choose (Claude Code and
Antigravity CLI) and summarizes each one. It groups them into **Missions**, and builds a task board
per Mission with concerns, tasks, dependencies and alerts. The board docks on
the right of your herdr tab.

It watches. It never types into an existing agent's pane, changes your repos
or pops up notifications. The one exception is starting a new agent for an
unowned task, which happens only after you confirm it (see below).

## What you get

- **Tasks:** work grouped into concerns, with crosscutting ones (spanning more
  than one project) marked. Each task shows its status, projects, owning
  agent, what it waits on, what it blocks and the evidence for it.
  Completed tasks stay on the board with a green ✓ until you hide them.
- **Alerts:** few and important: only what needs you soon that the tasks
  don't already show (at most 5 per Mission). Anything a task can carry
  (unowned work, waiting on your decision, untested changes) stays in the task.
  - leaked or burned secrets (critical)
  - an unsafe or unreviewed action about to hit production or live infrastructure
  - two agents changing the same thing, or a change that breaks another agent's work
  - agents blocked on each other; a P0 or P1 task that is unowned, blocked or stuck
  - an agent contradicting your note, or working on a task you closed
- **Questions for you:** what the agents asked you and are waiting on,
  blocking ones first, each with the tasks that wait on it. Answer here or in
  the agent's pane; answered ones become **Decisions**.
- **Agents:** each agent's goal, current summary, work items, what it needs
  from other projects, what it provides to them, and its questions for you.
- **Activity:** every background analysis call, live, with timing, cost,
  errors and the queue.
- **Trash:** tasks you took off the board. Restore them, or delete them for
  good.

## How it works

```
agent finishes a turn
  → herdr fires pane.agent_status_changed
  → spook hook: is this agent on a Mission? queue the pane
  → worker (one at a time; bursts are batched):
      1. read only the new lines of that agent's transcript
         (Claude Code: ~/.claude/projects/<dir>/<session-id>.jsonl;
          Antigravity: ~/.gemini/antigravity-cli/brain/<id>/.system_generated/logs/transcript_full.jsonl)
      2. digest them: user asks, agent replies, files edited, commands run
      3. model call → update that agent's summary
      4. model call → update the task graph of each Mission the agent is on:
         only the changes, given what changed since the last update
         (by default headless Claude Code, `claude -p`; see "Models and providers")
      5. once a day per Mission: a staleness review of tasks nobody seems to be on
  → the board picks up the change within a second
```

- Graph updates are patches: the model is told which agents and which of your
  inputs changed, and returns only the tasks, concerns and questions those
  affect. The rest of the board stays exactly as it was, so tasks don't get
  reworded between updates, and an update takes seconds instead of minutes. A
  full rewrite happens when there's no board yet, when spook's rules or the
  Mission's scope change, at least weekly, and when you press `r`.
- The staleness review asks the model, once a day, about open tasks with no
  owner and no change for 3 days, tasks whose owners' panes all closed, and
  tasks sitting unchanged while their owners are finished or waiting on you.
  It closes only what the evidence shows is done or abandoned, and the task's
  detail says why (`c` reopens). It never closes a task just for being old.
- Open tasks nobody is on (no owner, or every owner's pane closed) that haven't
  changed for 3 days move to a collapsed **Unattended** group at the bottom of
  the Tasks tab. They're still real work: `a` starts an agent on one, and any
  update moves a task back.
- Each Mission's `changes.jsonl` logs what every update did to each task;
  a task's detail shows its recent changes.
- Herdr reports each agent's Claude session id, and spook uses it to find the
  agent's transcript file.
- Transcripts are mostly tool output. The digest drops that and is typically
  under 3% of the file's size.
- On first contact with a long conversation, spook reads only its 3 most
  recent chunks, plus the conversation's first message for context.
- By default, analysis runs through headless Claude Code (`claude -p`) with no
  tools and no saved session. Each call can only read the text it's given and
  return JSON. Other providers, local models included, get the same text and
  return the same JSON (see "Models and providers").
- A long read is done in parts, and spook saves its place after each one.
- Now and then the model returns an empty summary (e.g. every field "x").
  Spook rejects it and tries once more. If that fails too, it keeps the
  agent's previous summary and its place in the transcript, so the lines are
  read again on the agent's next turn. After 3 failed syncs on the same lines
  it waits for new ones, or for `r`. Meanwhile the agent shows "no summary" on
  the Agents tab, the status line counts it, and an alert on the Mission says
  its work may be missing. The rejected calls show as failed in Activity.

## Requirements

- herdr ≥ 0.9
- [uv](https://docs.astral.sh/uv/) (installs Python 3.11+ and Textual on
  first run)
- Claude Code (`claude`) logged in: by default spook's own analysis runs
  through it, whichever agents you watch. Or configure another provider, such
  as a local model (see "Models and providers")
- macOS or Linux

## Install

```sh
git clone <this repo> spook
herdr plugin link ./spook
spook/bin/spook install-cli
```

`install-cli` sets up the rest, asking before each step:

1. A `spook` command in `~/.local/bin`, so you and your agents can run it from
   any directory.
2. A key in herdr's config to open and close the board: `prefix+shift+s`
   (`prefix+s` is taken by herdr's settings).
3. A 👻 in herdr's sidebar next to each workspace with a board open.
4. A one-line pointer to `spook guide` in `~/.claude/CLAUDE.md` (see "Set up
   your agents").

Flags answer the questions instead: `--keys`/`--no-keys`,
`--sidebar`/`--no-sidebar`, `--claude-md`/`--no-claude-md`. Run it again any
time; steps that are already done are left alone.

Steps 2 and 3 edit herdr's `config.toml` (`~/.config/herdr/config.toml`, or
`$HERDR_CONFIG_PATH`). spook only adds to it:
- herdr validates the result (`herdr config check`) before it replaces the
  file.
- The old file is kept as `config.toml.bak-spook-<time>`.
- herdr reloads its config afterwards.
- If the edit isn't safe, e.g. your Space rows use styled tokens, spook
  changes nothing and prints what to add.

By hand, the same two changes are:

```toml
[[keys.command]]
key = "prefix+shift+s"
type = "plugin_action"
command = "spook.open"
description = "spook board"

[ui.sidebar.spaces]          # herdr's default Space rows, plus the ghost
rows = [
  ["state_icon", "workspace", "$spook"],
  ["branch", "git_status"],
]
```

then `herdr server reload-config`. An open board refreshes the ghost every 20
seconds and clears it when it closes; if a board dies without cleaning up, the
ghost lapses within a minute.

### Set up your agents

Spook builds the board by reading the conversations of **Claude Code** and
**Antigravity CLI** agents. Any agent that can run shell commands can also
*use* the board: add and finish tasks, update them, and leave messages with the
`spook` command (see "Adding tasks from an agent"). Set up each kind of agent
you run.

Every agent uses the `spook` command that `install-cli` puts in
`~/.local/bin` (see Install).

Agents learn the rest from `spook guide`, an introduction written for them:
what spook is, the ids, which Missions the calling agent is on, and how to add,
update and finish tasks and leave messages. An agent told to "add spook tasks
for every step" reads it and gets on with it, instead of asking what spook is.
Task briefs (from `a` and `g`) mention it too. So each agent's rules file only
needs a one-line pointer to the guide, and the guide stays current as spook
changes.

#### Claude Code

`install-cli` offers to add the pointer to `~/.claude/CLAUDE.md`
(`--claude-md` adds it without asking, `--no-claude-md` skips it):

```markdown
- spook: the human may track this work on a spook task board. If they mention spook, a Mission, or ids like T12/A3/M1, run `spook guide` before anything else.
```

The pointer only makes agents use spook when you bring it up. To have them
add and close tasks on their own, also put something like this in a
`CLAUDE.md` they read:

```markdown
## Task board
This work is tracked on a spook board. When something needs doing that isn't
part of your current task (often in another project), add it with
`spook task add "TITLE" [--depends T3,T4] [--concern NAME] [--detail TEXT]`
instead of only mentioning it. When you finish a task on the board, run
`spook task done ID`; when a task's status, dependencies or owners change,
update it with `spook task update ID --status blocked --add-depends T5 ...`.
`spook task list` shows the current tasks. Other agents aren't told about
any of this; if one needs to know something, leave it a message with
`spook tell A4 "..." [--task T7]` (`spook agents` lists them). The human
delivers it, so don't wait for a reply in the same turn.
```

#### Antigravity CLI (`agy`)

Spook reads `agy` conversations like Claude's, once herdr can tell it which
conversation runs in each pane. On the board, Antigravity agents are marked
`(agy)`.

1. Install herdr's Antigravity integration, then restart `agy` in its panes:

   ```sh
   herdr integration install antigravity-cli
   ```

   It adds a hook that reports each conversation to herdr when `agy` gets a
   prompt. Until an `agy` pane has had a prompt, it doesn't show in `w`.
   `herdr integration uninstall antigravity-cli` removes it.
2. Add the same pointer line to Antigravity's global rules file,
   `~/.gemini/GEMINI.md` (or a project's `GEMINI.md` or `AGENTS.md`).
3. Let its sandbox reach spook. `agy` runs shell commands in a sandbox that
   only allows its own project folder, so `spook` fails there with
   "Operation not permitted". Add three folders to its workspace:

   | Folder | What spook needs it for |
   |---|---|
   | your spook checkout (where `bin/spook` is) | the program |
   | `~/.local/state/herdr/plugins/spook` | the board: tasks, notes, messages (see "State") |
   | `~/.local/state/spook` | a one-line file saying where the board folder is |

   Start `agy` with `--add-dir` for each, e.g. as an alias in your shell profile:

   ```sh
   alias agy='agy --add-dir "$HOME/path/to/spook" --add-dir "$HOME/.local/state/herdr/plugins/spook" --add-dir "$HOME/.local/state/spook"'
   ```

   Approving a sandbox bypass for one command also works, but then every
   spook command asks again.

#### Other agents

Spook doesn't read their conversations yet, so they aren't summarized and
can't join a Mission. They can still use the board with the `spook` command.

- Put the pointer line in the rules file the agent reads, e.g. `AGENTS.md`
  (Codex reads `~/.codex/AGENTS.md`).
- If it runs commands in a sandbox, allow the three folders above.

## Use

1. Press your key (or run `herdr plugin action invoke spook.open`). The board
   docks on the right of the current tab. Press it again to close it.
2. Press `w`, tick the agents to put on the current Mission, then press `s`.
   The first analysis starts right away. Follow it in the status bar or the
   Activity tab.
3. After that, spook updates whenever one of those agents finishes a turn.
4. Press `m` for the Missions tab, where you create Missions and switch between
   them.

Keys that change something ask first: `c`, `t`, `u`, `x`, `X`, `r`, `g`, `a`,
`q`/`esc` and Mission delete. Cancel has focus, so a stray Enter does
nothing, and `esc` cancels. `n`, `#` and `p` open an editor with Save and
Cancel instead. Keys that only change the view (`s`, `d`, `o`, `v`, `z`, `y`, `?`, `shift+↑`/`shift+↓`,
arrows, tabs) don't ask.

| Key | Action |
| --- | --- |
| `?` | Open the Help tab (again to go back) |
| `v` | Show or hide the detail pane on every tab that has one; the list takes the whole tab (remembered) |
| `z` | Pop the detail out into a large window for reading: in herdr it covers the whole tab and puts the layout back when it closes (outside herdr, the whole board). It stays current as the board updates; `esc` or `q` closes it. Works with the detail pane hidden |
| `y` | Copy the detail for what's selected (as markdown). Or drag over text in the detail or the pop-out: it's copied when you let go (`ctrl+c` copies it too) |
| `m` | Go to the Missions tab |
| `enter` | Missions tab: show the selected Mission on this workspace's board |
| `n` | Missions tab: new Mission (on the Tasks tab, `n` is notes; on a question, answer it) |
| `e` | Missions tab: edit the selected Mission's name and scope |
| `delete` | Missions tab: delete the selected Mission (asks first) |
| `w` | Choose the agents on this Mission (`space` toggles, `s` saves, `esc` cancels) |
| `r` | Re-analyze every agent on a Mission now |
| `g` | Jump to the agent behind the selected task, question or row. A dialog shows the prompt it would type (never sent): type it and jump, just jump, or cancel. On an unowned task, offers to start one |
| `b` | Agents tab: branch the selected agent out to a new Mission, with its tasks |
| `a` | Start an agent for the selected task |
| `c` | Mark the selected task done by hand, or reopen a done task (again to undo). On an alert: dismiss it. On a question: settle it without an answer; on a decision you made here: reopen it |
| `n` | Add or delete notes on the selected task |
| `p` | Set the selected task's priority (P0 highest; empty clears it) |
| `s` | Cycle the task sort: by concern; by status (blocked, unowned, in progress, waiting on dependencies, open, done, dropped); by priority (P0, P1, ..., then none); as a dependency tree (each task with the tasks it depends on beneath it); by your tags (a task with several tags shows under each, untagged ones last); by owner agent (a task with several owners shows under each, unowned ones last); or by when tasks were added or last modified (newest first, grouped Today, Yesterday, Earlier this week, Earlier). Except in those two, higher priorities come first within a group |
| `shift+↑` `shift+↓` | On a group header (concern view): move the group up or down. Kept per Mission; unplaced groups come after, by name (Phase 2 before Phase 10). `shift+↑` twice on the top group resets the order |
| `#` | Tag the task: one-word tags of your own, with existing tags suggested as you type |
| `f` | Show only the tasks with one of your tags, or untagged ones (`f` again to change or clear) |
| `x` | Hide the selected completed task (on a hidden one: unhide it) |
| `d` | Show or hide hidden tasks |
| `/` | Search: filter tasks as you type, keeping the tree (enter keeps it, esc clears) |
| `o` | Open only: hide or show every done and dropped task (remembered) |
| `t` | Move the selected task to the Trash tab (on the Messages tab: discard the message) |
| `u` | Trash tab: restore the selected task to the board. On a dismissed alert: restore it |
| `X` | Trash tab: delete the selected task permanently (asks first) |

All commands, with short descriptions, are in the **Help** tab (`?` opens
it and goes back). The bottom bar points there.

### herdr sessions

Each herdr session (`herdr --session NAME`) has its own spook: its own
Missions, boards, agent ids, notes and chat, and only that session's agents.
The default session (plain `herdr`) keeps its state in herdr's plugin state
directory; a named session keeps its own in `sessions/NAME/` inside it, and
starts with an empty Mission. When you're not in the default session, the
board's status line starts with `[NAME]`, and `spook status` names the
session.

An agent is only marked closed by spook running in its own session, so
starting or using another session never touches this one's agents or tasks.

### Missions

A Mission groups the agents working toward one goal, such as "Prod migration"
or "Security review". It holds:

- **Agents:** chosen one by one with `w`. An agent can be on several Missions.
  It's summarized once, and each Mission uses that summary.
- **Scope:** a short description. The Mission's task graph includes only the
  agents' work that fits it, so an agent working on two things shows up on two
  Missions without mixing them; when unsure, work is left out. With no scope,
  everything is included. Either way, work already tracked on another of the
  agent's Missions stays there unless it clearly fits this one. An agent can
  fix a board itself with `spook task move T11 --to M1 [--same-as T77]` or
  `spook task trash T11`.
- **Branching an agent out:** `b` on the Agents tab moves the selected agent to
  a new Mission (you give its name and scope). It takes the tasks it alone
  owns, and unowned tasks that depend on them, with your notes, tags,
  priorities, statuses, questions and decisions; task ids stay the same. Tick
  shared tasks to bring them too. The agent leaves the old Mission, whose Trash
  keeps the moved tasks marked as branched. From the CLI:
  `spook mission branch A2 "Name" --scope "..." [--with T5,T6]`.
- **Its own task graph and your decisions:** notes, trash, manual statuses,
  hidden tasks and briefs. They belong to that Mission only.

Each Mission has an id: M1, M2 and so on, in creation order and never reused. The command line always refers to
Missions by id (`--mission M2`, `mission use M2`), never by name,
since names can change and needn't be unique. `spook mission list` shows them. Missions created before ids
looked like this are renamed once, automatically. Their folder keeps a link
under the old name, so brief paths agents already have still work.

The board shows one Mission at a time. The status line starts with its name.
The **Missions** tab lists them all, with agents, open tasks, alerts and when
each was last updated. Selecting one shows its scope, its agents (and which
other Missions they're on) and its concerns. `w` on that tab edits the
selected Mission's agents.

- **Agents that leave a Mission:** if you remove an agent, its tasks stay on
  the Mission under "Agents removed from this Mission", with your notes and
  statuses still attached. They return to normal if you add the agent back.
  Spook never empties a Mission on its own.
- **New sessions in the same pane:** after `/clear`, or restarting Claude in a
  pane, the new session takes the old one's place on its Missions and keeps
  its alias.
- **New agents aren't added automatically.** Add them with `w`. Agents you
  start from the board with `a` join the current Mission.
- **Each herdr workspace shows its own Mission.** A board shows the Mission
  chosen for its workspace, so boards in different workspaces can show
  different Missions; switching (`enter` on the Missions tab) changes only this
  workspace's. A workspace's first board shows the Mission most of its agents
  are on, else the last one you chose. `spook mission use M3` run in a herdr
  pane does the same for that pane's workspace.
- **Deleting a Mission** (Missions tab, `delete`) asks first. Its folder moves to
  `missions/_deleted/` in the state directory, so it can be recovered by hand.

Upgrading from 1.0: the first run moves your existing board into a Mission
called "Default". It adds the agents from the workspaces you were tracking,
and keeps all your data.

### Questions and decisions

Agents often stop to ask you something: which option to take, whether to go
ahead, a detail only you know. Spook collects those questions from every agent
on the Mission into **Questions for you**, at the top of the Tasks tab:

- Each question gets an id (Q1, Q2, ...) and lists who asked it and which tasks
  wait on it. Blocking ones come first, and the status line counts them.
- The same question from two agents is one question.
- Offers aren't questions: "Want me to also add tests?" isn't listed.

Answer a question either way:

- **In the agent's pane**, as usual. Spook notices the reply on the agent's
  next turn.
- **On the board:** `n` on the question. `g` on it then types your answer into
  the agent that asked, without sending it.

`c` on a question settles it without an answer (answered elsewhere, or moot).
`c` on a decision you made on the board reopens it.

Answered questions move to **Decisions** (collapsed under Questions), newest
first. Decisions are settled for the analysis, like your notes: it applies them
to the tasks they concern. Task briefs list the decisions and open questions
for their task, and agents can read them with `spook decisions` before asking
you again.

### Dismissing alerts

Press `c` (or `t`) on an alert to dismiss it. It moves to a collapsed
**Dismissed** group under Alerts, and from then on:

- Alerts have stable ids (L1, L2, ...). The model reuses an alert's id for
  the same issue, and spook drops dismissed ids after every rebuild.
- The model gets the list of dismissed alerts and is told not to raise them
  again under another id, unless something materially new has happened (then
  it writes a new alert saying what changed).

Press `u` on a dismissed alert to bring it back.

### When an agent closes

When an agent's pane closes (or its tab or workspace, or Claude exits), spook
notices right away and marks it **closed**: greyed out at the bottom of the
Agents tab, and counted separately in the status line. Its summary stays as
history, but it owns nothing anymore:

- A task that has other open owners just drops it.
- Otherwise the task goes to the workspace's **original agent**: the earliest
  open agent there that spook didn't start itself with `a` or `g`. If all of
  them were started by spook, the earliest of those.
- With no open agent in that workspace, the task becomes unowned (so `g`
  offers to start one).

The task's details say who took it over from whom. The model is told closed
agents own nothing, and spook reapplies this after every rebuild.

### Marking tasks done by hand

Press `c` to mark a task done, for example when the work happened outside the
Mission's agents. On a done task, `c` reopens it. Pressing `c` again undoes your
change. Tasks you set this way show "(you)".

Your status decisions win. The model is told about them and keeps them. If an
agent later works on a task you closed, the model raises an alert and leaves
the status alone. Only you change it back.

Agents can do the same with `spook task done ID` and `spook task reopen ID`
(see below). Those tasks show the agent's id, e.g. "(A4)", instead of "(you)".

### Notes

Press `n` on a task to comment on it, e.g. "use the staging bucket, not
prod" or "blocked until the vendor replies". Notes are for the analysis and
for the agents:

- **The analysis:** adding or deleting a note starts a rebuild when you close
  the notes popup. The graph model treats your notes as authoritative context
  for that task's status, owners, dependencies, detail and alerts, and raises
  an alert when an agent's work contradicts one. Notes don't override trash,
  statuses set with `c`, or tasks and fields set explicitly.

- **Starting an agent with `a`:** the brief includes a "Notes from the human"
  section.
- **Jumping to an agent with `g`:** spook refreshes the task's brief and opens
  a dialog showing the one-line prompt it would type into the agent's input
  box. The prompt points the agent at the task and at any notes it hasn't seen
  on its tasks. Choose **Type prompt & jump**, **Just jump** (focus the pane,
  type nothing) or **Cancel**. Cancel has focus, so a stray Enter does
  nothing, and `esc` cancels too. The prompt is never sent.
  - If the agent is busy, the dialog says so and offers only Just jump.
  - If spook typed a prompt there since the agent's last turn, the dialog
    warns that typing adds this one after it, but still lets you type it.
  - On the Agents and Messages tabs, the prompt covers only what's waiting:
    unseen notes and messages.

Note text goes to the graph model, which writes the task details, so a note's
wording can show up there.

Known gap: switching to an agent's tab yourself doesn't deliver notes. Use `g`.

### Tags

Press `#` on a task to tag it with single words of your own, like `urgent` or
`infra`. As you type, existing tags are listed below the input (most used
first, from every Mission); press ↓ and enter to reuse one. Typing a tag that
exists with different capitals reuses it as is. Press ↑ to reach the task's
tags and delete to remove one. Tags show after the task's title and in its
details. The graph model sees tags too, but only as your organizing labels:
it doesn't infer statuses, owners or dependencies from them.

To focus on one tag, press `f` and pick it (or "Untagged"). The board then
shows only those tasks, and alerts about them, in whichever sort you're
using. The status line shows the filter. Press `f` again and pick "All tasks"
to clear it. Switching Missions clears it too. `s` also cycles to a view
grouped by tag.

### Priority

Press `p` on a task to give it a priority: a whole number, where 0 (P0) is
the highest and means drop everything. Use it rarely. After that come 1, 2
and so on, with no upper limit. Leave the box empty to clear it. Agents can
set it too, with `spook task update T7 --priority 1`.

- The badge sits after the task's id. P0 is white on red, P1 is yellow and
  lower priorities are dim. The status line counts open P0 tasks in red.
- Every sort orders tasks by priority within a group, and `s` also cycles to
  a view grouped by priority, with unprioritized tasks last.
- Only people and agents set priorities. The graph model sees them and may
  raise an alert when a P0 or P1 task has no owner or is stuck, but it never
  sets or changes one. The chat sees them too.
- The task's details show the priority and who set it.

### Hiding, trash and delete

- **Hide** (`x`) is for completed tasks you don't need to see. It's a display
  setting only. The model is unaffected, and a hidden task reappears if it
  reopens.
- **Trash** (`t`) takes any task off the board without losing it. The model is
  told what's in the trash and asked not to recreate those tasks. If it outputs
  one anyway, spook keeps it in the trash and updates the trash copy. Restore
  it with `u`.
- **Delete forever** (`X`) works only in the Trash tab. It removes the task
  from the trash, so the model is no longer told about it. If agents keep
  working on it, it may come back as a new task.
| `q` | Close the board |

### Adding tasks from an agent

Agents can put a task on the board themselves, so you can just tell one
"add a spook task for that":

```sh
spook task add "Rotate the staging keys" --depends T3 --concern billing-api --detail "after the cutover"
spook task done T7                      # mark it done (spook task reopen T7 to undo)
spook task update T7 --status blocked --add-depends T12 --owners A3
spook task update T7 --priority 1       # P1; 0 (P0) is the highest
spook task update T7 --release status   # hand a field back to the model
spook task list                         # ids, statuses, priorities, owners, dependencies
spook task move T11 --to M1 [--same-as T77 | --new]   # move a task to the Mission it belongs on
spook task trash T11                    # take a task off a board it doesn't belong on
```

- Without `--mission`, the task goes on every Mission the calling agent's pane
  is on. Spook knows the pane from herdr's `HERDR_PANE_ID`. From a pane whose
  agent is on no Mission, it refuses and asks for `--mission ID`. Outside
  herdr, it uses the active Mission.
- The task shows up on the board right away. The model can give it owners, a
  status, a concern and more dependencies, but it can't drop it, rename it or
  remove the dependencies it was added with. Dependency ids that aren't on
  the board are ignored, with a warning.
- Trash, restore and delete forever work as for any task.
- `spook task done` and `spook task reopen` work on any task on the agent's
  Missions. They count like your own `c`: the model keeps the status and
  raises an alert if later work contradicts it. The board shows who set it,
  and `c` on the board overrides an agent's choice.
- `spook task update ID` sets any of `--title`, `--detail`, `--status`,
  `--concern`, `--owners`, `--priority` and the dependencies (`--depends`
  replaces them, `--add-depends` and `--remove-depends` adjust them). Like a manual status,
  the model keeps what was set, and the task's details on the board say who
  set it. `--release title,depends,...` hands fields back to the model
  (`--release priority` clears the priority).
  Unknown task or agent ids are ignored, with a warning.

To give your agents the `spook` command and tell them about it, see
[Set up your agents](#set-up-your-agents).

### Messages between agents

Spook never sends anything to an agent by itself, so an agent that needs
another one to know something leaves a message:

```sh
spook agents                                   # who's on the Mission
spook tell A4 "Is port 80 still needed on the ALB?" --task T32
```

The message waits in the **Messages** tab (its label shows how many are
waiting), with ✉ counts on the recipient in the Agents tab and on the task.
Press `g` on the message, or on the recipient, and spook types it into that
agent's input box along with anything else it hasn't seen. It's typed, not
sent: you read it and press Enter. Delivered messages stay in the tab, marked
✓; `g` on one types it in again. `t` on a message discards it. Messages are one line each.

Spook's task-graph analysis reads the waiting messages and closes the ones
with nothing to act on: acknowledgements, thanks, progress FYIs, news already on
the board. Closed messages stay in the tab, greyed and marked –, with the
reason; `g` on one delivers it anyway.

### Chat

The **Chat** tab answers questions about the current Mission's board, e.g.
"are all items deployed to dev?", "what's blocking T7?", "what is A3 waiting
on from me?". Type in the box at the bottom and press Enter.

- Each question goes to the model with the board as context. That covers
  tasks, alerts, every agent's summary, your notes, tags and explicit
  decisions, and the chat so far.
- Answers cite task ids and agents, and say when the board doesn't know
  something, such as a deploy nobody reported.
- For detail, ask it to check an agent ("look at A3's conversation"). It can
  also decide to do this when the summaries don't cover the question. Spook
  then gives it a digest of up to 2 agents' conversations and asks again; the
  answer says whose it read.
- It can change the board when you ask, e.g. "tag everything about the prod
  deploy `release`", "mark T7 done", "T12 waits on T9", "make T4 P1":
  - Tags, statuses, priorities, notes and dependencies change right away.
    They stick through re-analysis like your own edits, and each change is
    listed under the answer and in Activity.
  - Trash asks you first (Cancel is the default).
  - It only acts when asked, never as a side effect of a question.
- It can't run anything, add tasks, or message or type to agents. It may
  suggest keys or commands for you to use.
- Each Mission keeps its own chat. `ctrl+l` clears it, after a confirm.
- A question costs about $0.05–0.15 on a ~10-agent Mission, and more when
  it reads a conversation. Each call shows in Activity as `[Mission] chat`.
  Messages between agents are left out.

### Starting an agent for an unowned task

Press `a` on a task, or `g` on a task nobody owns. A popup shows:

- **Directory:** guessed from the task's projects and the repos this
  Mission's agents use. You can edit it.
- **Where:** a new tab in any workspace, or a new workspace.
- **Prompt:** an editable prompt pointing the new agent at a brief file.

Nothing happens until you press **Start agent**. Spook then:

1. Writes the brief to `briefs/<task>.md` in its state directory. The brief
   holds the task, what it waits on, what waits on it, related alerts, and
   related agents' summaries, needs and provides.
2. Opens the tab or workspace and starts `claude` in it.
3. Types the prompt into Claude's input box **without sending it**. Review it
   and press Enter yourself.

If Claude stops on a startup question, such as whether to trust a folder
it hasn't seen, spook switches you to that tab. It waits up to 3 minutes for
you to answer and only types once Claude is ready. It never types into a
dialog. The new agent joins the current Mission. Spook records which task it
was started for, so the graph makes it the task's owner after its first turn.

There are also herdr actions: **add this workspace's agents to the active
Mission**, **remove this workspace's agents from the active Mission** and
**re-analyze now**.

From a shell:

```sh
bin/spook status                        # Missions, agents, graph counts, worker state
bin/spook sync                          # same as r
bin/spook mission list                  # ids, names, agent counts
bin/spook mission new "Security review" --scope "audit findings and fixes"   # prints its id
bin/spook mission use M2
bin/spook track --workspace w3          # add that workspace's agents to the active Mission
bin/spook track --pane w3:p2 --mission M2
bin/spook task add "Update the client" --depends T4 --mission M2
bin/spook install-cli                   # `spook` in ~/.local/bin; herdr key and sidebar ghost; CLAUDE.md pointer
bin/spook models                        # which model each role uses; `models test` checks them
bin/spook questions [--all]             # what agents asked you that's open (--all: and decisions)
bin/spook decisions                     # your decisions: the questions you've answered
bin/spook guide                         # what agents read to learn spook
```

## Configuration

Optional. Create `config.toml` in the plugin's config directory
(`herdr plugin config-dir spook`, usually `~/.config/herdr/plugins/config/spook/`):

```toml
digest_budget_chars = 120000    # max new conversation per call (~30k tokens)
max_backfill_chunks = 3         # chunks read on first contact with a long conversation
debounce_seconds = 3            # batch turn-ends that arrive together
chat_transcript_chars = 80000   # how much of an agent's conversation the chat gets when it reads one
strip_api_key = true            # claude provider: unset ANTHROPIC_API_KEY so claude uses your claude.ai login
claude_timeout_seconds = 600    # per call, for every provider (or timeout_seconds on a provider)
```

Set `strip_api_key = false` if you want Claude Code's calls billed to the API
key in your environment instead.

### Models and providers

spook makes three kinds of call, each sent to a model you choose:

| Role | What it does |
| --- | --- |
| `agent` | Summarizes one agent's latest turn. The most frequent call, and the simplest |
| `graph` | Rebuilds a Mission's task graph from every agent's summary. The hardest; use your strongest model |
| `chat` | Answers questions in the Chat tab |

By default all three use Sonnet through headless Claude Code (`claude -p`). To use
something else, name providers and point roles at them as `provider:model`:

```toml
[providers.ollama]              # a local model server
type = "ollama"
num_ctx = 32768                 # the window to ask for (Ollama's own default is small)

[providers.openai]
type = "openai"
api_key_env = "OPENAI_API_KEY"  # the variable holding the key, never the key itself

[models]
agent = "ollama:qwen2.5:32b"    # summaries stay on your machine
graph = "claude:sonnet"         # `claude` is built in: headless Claude Code
chat  = "openai:gpt-5.4-mini"
# default = "..."               # for any role not listed
```

Provider types:

| `type` | Talks to | Settings |
| --- | --- | --- |
| `claude-cli` | Claude Code (`claude -p`), with no tools. Built in as `claude` | `command` |
| `anthropic` | the Claude API through the Anthropic SDK | `api_key_env` (else the SDK's own: `ANTHROPIC_API_KEY` or `ant auth login`), `base_url`, `max_tokens`, `effort` |
| `openai` | any OpenAI-style chat API: OpenAI, LM Studio, llama.cpp, vLLM, OpenRouter, Groq, … | `base_url` (default OpenAI's), `api_key_env`, `headers`, `options` (sent with each request), `json_mode` |
| `ollama` | Ollama's own API | `base_url` (default `http://localhost:11434`), `num_ctx`, `options`, `keep_alive` |

Every provider also takes `context_chars` (the most input one call may send),
`timeout_seconds`, and `input_price`/`output_price` in USD per million tokens
so Activity can show costs (Claude Code reports its own; Claude API prices are
built in; Ollama counts as free).

- **Structured answers.** Each call asks for JSON that matches a schema, using the
  provider's structured-output support where it has it. `openai` servers that
  don't support schemas are asked for plain JSON instead (`json_mode` picks one:
  `schema`, `object` or `prompt`). spook checks every answer against the schema,
  and an answer that doesn't fit fails like any other call.
- **Small windows.** For a model with a known window (Ollama's `num_ctx`, or
  `context_chars`), spook reads conversations in smaller parts. A call that still
  wouldn't fit, such as a big Mission's task graph on a small model, fails with a
  message in Activity instead of being cut short. Ollama cuts input silently when
  its window is full, so spook also checks the token counts it reports.
- **Check your setup** with `spook models`, which shows the model each role uses,
  and `spook models test`, which sends each one a tiny request.
  `spook models test ollama:qwen2.5:14b` tries a model before you switch to it.

Agents spook starts for you (`a`, `g`) are still Claude Code; choosing what it
starts comes later.

## Cost and privacy

- Each finished turn of an agent on a Mission costs one summary call, plus one
  graph call per Mission it's on, of roughly 15–45 seconds each. Chat questions
  are one call each (two when it reads an agent's conversation). The Activity tab shows API-rate cost per call. With
  your claude.ai login, the calls count against your plan rather than being
  billed.
- Conversations of agents on a Mission, and the messages they leave each
  other, are sent to the providers you configure: by default Claude, the same service that produced them. With a
  local provider such as Ollama they never leave your machine. Agents on no
  Mission are never read.

## State

The board holds no state, so closing it loses nothing. Everything lives in
herdr's plugin state directory (`~/.local/state/herdr/plugins/spook/`), one
state per herdr session (see "herdr sessions"):

Shared:

| File | What |
| --- | --- |
| `missions.json` | Missions (name, scope) and the last one chosen |
| `workspace_missions.json` | Which Mission each herdr workspace's board shows |
| `agents/<session>.json` | Per-agent summary and transcript read position |
| `aliases.json` | Agent ids (A1, A2…), shared by all Missions |
| `activity.jsonl` | Background call log (trimmed to 2000 lines) |
| `queue.json`, `status.json` | Worker queue and state |
| `spook.log` | Debug log |
| `board_prefs.json` | Board display preferences (the task sort) |

Per Mission, in `missions/<id>/`:

| File | What |
| --- | --- |
| `agents.json` | The agents on this Mission |
| `graph.json` | Concerns, tasks, questions (and decisions), alerts |
| `task_times.json` | When each task was added and last modified (title, status, owners, dependencies, detail, concern or priority changed), for the added and modified sorts. Tasks already on the board when this was introduced have no times until they next change |
| `hidden_tasks.json` | Completed tasks you hid with `x` |
| `concern_order.json` | The group order you set with `shift+↑`/`shift+↓` (display only) |
| `added_tasks.json` | Tasks added with `spook task add` (kept by the model) |
| `task_tags.json` | Your tags on tasks (`#`) |
| `dismissed_alerts.json` | Alerts you dismissed, with a copy of each |
| `takeovers.json` | Tasks moved off agents that closed, and to whom |
| `messages.json` | Messages agents left for each other with `spook tell`, and when you delivered them |
| `chat.json` | The Chat tab's conversation for this Mission |
| `answers.json` | Your answers to agents' questions given on the board, and which agents got them |
| `task_edits.json` | Task fields set with `spook task update` or `p` (kept by the model until released), including priorities |
| `trash.json` | Trashed tasks, with a snapshot of each |
| `status_overrides.json` | Statuses set by hand: by you with `c`, or by an agent with `spook task done/reopen` |
| `task_notes.json` | Your notes on tasks |
| `notes_delivered.json` | Which agent pane has been pointed at which notes |
| `briefs/<task>.md` | Briefs handed to agents |
| `launches.json` | Which pane was started for which task |

A read position only advances after that agent's summary is saved. If herdr
stops mid-analysis, the next sync redoes that chunk.

To start over, delete the directory. `herdr plugin unlink spook` leaves it in
place.

## Troubleshooting

- **Nothing happens.** Check that the agent is on a Mission (`bin/spook
  status`, or `w` on the board). Then check the Activity tab for failed calls, and `herdr plugin
  log list --plugin spook` for hook errors.
- **"Credit balance is too low" in Activity.** An `ANTHROPIC_API_KEY` without
  credit is being used. Keep `strip_api_key = true`, or top up the key.
- **"No summary" on an agent.** Spook couldn't get a usable summary of its
  latest work (see "How it works"). Press `r` to retry now. The agent's detail
  shows why, and Activity shows the rejected calls.
- **"Operation not permitted" when an agent runs `spook`.** The agent runs
  commands in a sandbox. See "Antigravity CLI" under "Set up your agents".
- **An agent is missing from the picker.** Only Claude Code and Antigravity
  panes that herdr reports with a session id can be added. See `herdr agent
  list`. For `agy`, install herdr's integration (see "Antigravity CLI") and
  give the agent a prompt.

## Layout

```
herdr-plugin.toml   manifest: startup sync, event hook, actions, board pane
bin/spook           launcher (uv run python -m spook)
assets/             the spook ghost logo (SVG)
spook/
  __main__.py       CLI: hook, sync, track, untrack, mission, open, board, status
  missions.py       Missions: registry, membership, session following, migration
  worker.py         queue, locking, per-agent updates, graph rebuild
  transcript.py     find transcripts (Claude Code, Antigravity), digest new lines
  analyze.py        prompts and JSON schemas for summaries and graphs
  llm.py            model providers: Claude Code, Claude API, OpenAI-style, Ollama
  activity.py       background call log
  launch.py         start an agent for a task; briefs; deliver notes on g
  notes.py          task notes and their delivery to agents
  chat.py           the Chat tab: questions about the board, reading agents on request, board changes
  herdr.py          herdr CLI/socket helpers, docking, sidebar ghost
  herdr_config.py   install-cli's edits to herdr's config.toml (key, sidebar)
  tui.py            the Textual board
```

## License

[Apache License 2.0](LICENSE)
