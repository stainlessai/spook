"""Find an agent's transcript and turn new JSONL lines into a compact digest.

Supported agents:
- Claude Code: ~/.claude/projects/<cwd slug>/<session id>.jsonl
- Antigravity CLI (agy): ~/.gemini/antigravity-cli/brain/<conversation id>/
  .system_generated/logs/transcript_full.jsonl, one line per step. herdr learns
  the conversation id from its antigravity-cli integration.

Transcripts are mostly API request blobs, tool output and thinking. The digest
keeps what a coordinator needs: what the user asked, what the agent said, and
which files and commands it touched.
"""

from __future__ import annotations

import json
import os
import re
from pathlib import Path

PROJECTS = Path.home() / ".claude" / "projects"
AGY_BRAIN = Path(os.environ.get("ANTIGRAVITY_CLI_DIR") or Path.home() / ".gemini" / "antigravity-cli") / "brain"

_REMINDER = re.compile(r"<system-reminder>.*?</system-reminder>", re.S)
_TAGS = re.compile(r"<(local-command-stdout|local-command-stderr)>.*?</\1>", re.S)

USER_MAX = 2000
ASSISTANT_MAX = 2500
CMD_MAX = 200


def find_transcript(session_id: str, cwd: str | None, hint: str | None = None) -> Path | None:
    """hint: a transcript path herdr reported for the session, used when it exists."""
    if not session_id:
        return None
    if hint and Path(hint).is_file():
        return Path(hint)
    agy = AGY_BRAIN / session_id / ".system_generated" / "logs" / "transcript_full.jsonl"
    if agy.exists():
        return agy
    if cwd:
        slug = re.sub(r"[^A-Za-z0-9]", "-", cwd)
        p = PROJECTS / slug / f"{session_id}.jsonl"
        if p.exists():
            return p
    # The session may have started in another directory.
    hits = list(PROJECTS.glob(f"*/{session_id}.jsonl"))
    return max(hits, key=lambda p: p.stat().st_mtime) if hits else None


def _clip(s: str, n: int) -> str:
    s = s.strip()
    return s if len(s) <= n else s[: n - 20] + f" …[+{len(s) - n} chars]"


def _tool_line(block: dict) -> str | None:
    name = block.get("name", "?")
    inp = block.get("input") or {}
    if name in ("Edit", "Write", "MultiEdit", "NotebookEdit"):
        return f"[edit] {inp.get('file_path') or inp.get('notebook_path')}"
    if name == "Bash":
        return f"[bash] {_clip(str(inp.get('command', '')), CMD_MAX)}"
    if name in ("Agent", "Task"):
        return f"[subagent] {_clip(str(inp.get('description') or inp.get('prompt', '')), CMD_MAX)}"
    if name in ("Read", "Grep", "Glob", "LS"):
        return None  # Reads are noise for coordination.
    return f"[tool] {name}"


_AGY_REQUEST = re.compile(r"<USER_REQUEST>\s*(.*?)\s*</USER_REQUEST>", re.S)
_AGY_FILE_ARGS = ("TargetFile", "AbsolutePath", "FilePath", "File", "Path")


def _agy_tool_line(call: dict) -> str | None:
    name = call.get("name", "?")
    args = call.get("args") or {}
    if isinstance(args, str):
        try:
            args = json.loads(args)
        except json.JSONDecodeError:
            args = {}
    if name == "run_command":
        return f"[bash] {_clip(str(args.get('CommandLine', '')), CMD_MAX)}"
    if name in ("write_file", "edit_file"):
        f = next((args[k] for k in _AGY_FILE_ARGS if args.get(k)), None)
        return f"[edit] {f or '?'}"
    if name in ("invoke_subagent", "define_subagent"):
        what = next((str(v) for k, v in args.items() if k.lower() in ("prompt", "task", "description", "name")), "")
        return f"[subagent] {_clip(what, CMD_MAX)}"
    if name in ("read_file", "search_web", "swarm_read_board", "swarm_wait", "manage_task", "schedule"):
        return None  # Reads and housekeeping are noise for coordination.
    return f"[tool] {name}"


def _agy_digest(d: dict, out: list[str]) -> None:
    """One Antigravity step: user input, the model's reply and tool calls. Tool output,
    system messages and background-task notices are left out."""
    t = d.get("type")
    stamp = (d.get("created_at") or "")[:16].replace("T", " ")
    if t == "USER_INPUT" and d.get("source") == "USER_EXPLICIT":
        text = d.get("content") or ""
        m = _AGY_REQUEST.search(text)
        text = (m.group(1) if m else text).strip()
        if text:
            out.append(f"\n## USER {stamp}\n{_clip(text, USER_MAX)}")
    elif t == "PLANNER_RESPONSE":
        if (d.get("content") or "").strip():
            out.append(f"AGENT: {_clip(d['content'], ASSISTANT_MAX)}")
        for call in d.get("tool_calls") or []:
            line = _agy_tool_line(call)
            if line:
                out.append(line)


def digest_lines(lines: list[str]) -> tuple[list[str], str | None]:
    """Return (digest lines, latest ai-title if any). Lines may come from any
    supported agent's transcript."""
    out: list[str] = []
    title = None
    for raw in lines:
        try:
            d = json.loads(raw)
        except json.JSONDecodeError:
            continue
        if not isinstance(d, dict):
            continue
        if "step_index" in d:  # Antigravity
            _agy_digest(d, out)
            continue
        t = d.get("type")
        if t == "ai-title":
            title = d.get("aiTitle") or title
            continue
        if t not in ("user", "assistant") or d.get("isSidechain") or d.get("isMeta"):
            continue
        content = (d.get("message") or {}).get("content")
        stamp = (d.get("timestamp") or "")[:16].replace("T", " ")
        if t == "user":
            if isinstance(content, str):
                text = content
            elif isinstance(content, list):
                # Lists are tool results, except for pasted text and images.
                text = "\n".join(b.get("text", "") for b in content if b.get("type") == "text")
            else:
                text = ""
            text = _TAGS.sub("", _REMINDER.sub("", text)).strip()
            if text:
                out.append(f"\n## USER {stamp}\n{_clip(text, USER_MAX)}")
        else:
            for b in content or []:
                if b.get("type") == "text" and b.get("text", "").strip():
                    out.append(f"AGENT: {_clip(b['text'], ASSISTANT_MAX)}")
                elif b.get("type") == "tool_use":
                    line = _tool_line(b)
                    if line:
                        out.append(line)
    return out, title


def read_new(path: Path, offset: int) -> tuple[list[str], int]:
    """Read complete lines after offset. Returns (lines, new offset)."""
    size = path.stat().st_size
    if size < offset:  # Truncated or replaced: start over.
        offset = 0
    if size == offset:
        return [], offset
    with path.open("rb") as f:
        f.seek(offset)
        data = f.read()
    end = data.rfind(b"\n")
    if end < 0:
        return [], offset
    chunk = data[: end + 1]
    return chunk.decode("utf-8", "replace").splitlines(), offset + len(chunk)


def read_new_lines(path: Path, offset: int) -> tuple[list[tuple[str, int]], int]:
    """Like read_new, but each line comes with the byte offset just past it, so a
    reader can save its progress partway. Splits on newlines only."""
    size = path.stat().st_size
    if size < offset:  # Truncated or replaced: start over.
        offset = 0
    if size == offset:
        return [], offset
    with path.open("rb") as f:
        f.seek(offset)
        data = f.read()
    end = data.rfind(b"\n")
    if end < 0:
        return [], offset
    out, pos = [], offset
    for raw in data[: end + 1].split(b"\n")[:-1]:
        pos += len(raw) + 1
        out.append((raw.decode("utf-8", "replace"), pos))
    return out, pos


def fit_budget(lines: list[str], budget: int) -> str:
    """Keep the start (the original ask) and as much of the end as fits."""
    text = "\n".join(lines)
    if len(text) <= budget:
        return text
    head = budget // 8
    tail = budget - head
    return text[:head] + "\n\n[… middle of conversation omitted …]\n\n" + text[-tail:]
