"""Where spook keeps its state and config, and small JSON/locking helpers."""

from __future__ import annotations

import fcntl
import json
import os
import tempfile
import time
import tomllib
from contextlib import contextmanager
from pathlib import Path

_POINTER = Path.home() / ".local" / "state" / "spook" / "state_dir.txt"
_FALLBACK = Path.home() / ".local" / "state" / "spook"


def _base_dir() -> Path:
    """HERDR_PLUGIN_STATE_DIR when herdr launched us; otherwise the last one herdr gave us."""
    env = os.environ.get("HERDR_PLUGIN_STATE_DIR")
    if env:
        p = Path(env)
        _POINTER.parent.mkdir(parents=True, exist_ok=True)
        if not _POINTER.exists() or _POINTER.read_text().strip() != str(p):
            _POINTER.write_text(str(p))
    elif _POINTER.exists():
        p = Path(_POINTER.read_text().strip())
    else:
        p = _FALLBACK
    return p


def session_name() -> str:
    """The herdr session this process belongs to: "default", or the NAME of
    `herdr --session NAME`. Each session has its own spook state."""
    from .herdr import DEFAULT_SOCKET, session_socket  # herdr.py imports nothing from spook
    sock = Path(session_socket())
    if sock == Path(os.path.realpath(DEFAULT_SOCKET)):
        return "default"
    if sock.parent.parent.name == "sessions":  # ~/.config/herdr/sessions/NAME/herdr.sock
        return sock.parent.name
    return "".join(c if c.isalnum() or c in "-_." else "_" for c in str(sock.parent)).strip("_") or "default"


def state_dir() -> Path:
    """Where this herdr session's state lives. The default session uses herdr's plugin
    state dir itself; a named session (`herdr --session NAME`) uses sessions/NAME inside
    it, so each session has its own Missions, boards and agents. SPOOK_STATE_DIR
    overrides all of this (tests)."""
    if os.environ.get("SPOOK_STATE_DIR"):
        p = Path(os.environ["SPOOK_STATE_DIR"])
    else:
        p = _base_dir()
        name = session_name()
        if name != "default":
            p = p / "sessions" / name
    p.mkdir(parents=True, exist_ok=True)
    (p / "agents").mkdir(exist_ok=True)
    return p


def config_dir() -> Path:
    env = os.environ.get("HERDR_PLUGIN_CONFIG_DIR")
    p = Path(env) if env else (Path(os.environ["SPOOK_STATE_DIR"]) if os.environ.get("SPOOK_STATE_DIR")
                               else _base_dir())  # One config for every session.
    p.mkdir(parents=True, exist_ok=True)
    return p


DEFAULT_CONFIG = {
    # Model for per-agent summaries (runs once per finished turn per tracked agent).
    "agent_model": "sonnet",
    # Model for the cross-agent task/dependency graph.
    "graph_model": "sonnet",
    # Model for the Chat tab, and how much of an agent's conversation it gets when it
    # asks to read one.
    "chat_model": "sonnet",
    "chat_transcript_chars": 80_000,
    # Max characters of new conversation sent per analysis call.
    "digest_budget_chars": 120_000,
    # On first contact with a long conversation, how many budget-sized chunks
    # (most recent) to roll through. Older history is skipped.
    "max_backfill_chunks": 3,
    # Seconds to wait after an event so bursts of turn-ends are batched.
    "debounce_seconds": 3,
    # Unset ANTHROPIC_API_KEY for claude -p so it uses your claude.ai login.
    "strip_api_key": True,
    "claude_timeout_seconds": 600,
}


def load_config() -> dict:
    cfg = dict(DEFAULT_CONFIG)
    path = config_dir() / "config.toml"
    if path.exists():
        with path.open("rb") as f:
            cfg.update(tomllib.load(f))
    return cfg


def read_json(path: Path, default):
    try:
        return json.loads(path.read_text())
    except (FileNotFoundError, json.JSONDecodeError):
        return default


def write_json(path: Path, data) -> None:
    """Atomic write so the board never reads a half-written file."""
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=path.parent, prefix=f".{path.name}.")
    with os.fdopen(fd, "w") as f:
        json.dump(data, f, indent=2, ensure_ascii=False)
    os.replace(tmp, path)


@contextmanager
def file_lock(path: Path, blocking: bool = True):
    """Yields True if the lock was taken, False if non-blocking and already held."""
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("a+") as f:
        try:
            fcntl.flock(f, fcntl.LOCK_EX | (0 if blocking else fcntl.LOCK_NB))
        except BlockingIOError:
            yield False
            return
        try:
            yield True
        finally:
            fcntl.flock(f, fcntl.LOCK_UN)


def log(msg: str) -> None:
    line = f"{time.strftime('%Y-%m-%d %H:%M:%S')} [{os.getpid()}] {msg}\n"
    with (state_dir() / "spook.log").open("a") as f:
        f.write(line)
