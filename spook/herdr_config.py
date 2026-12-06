"""Set up herdr's config.toml for spook: a key to open the board, and the sidebar ghost.

herdr has no command to change config values, so spook edits the file itself, and
only in ways it can verify:
- It adds text, never rewrites what's there, and parses the result to check that
  exactly the intended change was made.
- herdr validates the new file (`herdr config check`, pointed at a temporary copy)
  before it replaces the real one.
- The old file is kept as a backup, and herdr reloads its config afterwards.
When an edit isn't safe (an unusual layout), spook prints what to add instead.
"""

from __future__ import annotations

import os
import re
import shutil
import subprocess
import tempfile
import time
import tomllib
from pathlib import Path

from .herdr import _bin

OPEN_ACTION = "spook.open"
DEFAULT_KEY = "prefix+shift+s"
TOKEN = "$spook"

KEY_BLOCK = f'''
[[keys.command]]
key = "{DEFAULT_KEY}"
type = "plugin_action"
command = "{OPEN_ACTION}"
description = "spook board"
'''

# herdr's default Space rows, plus the ghost after the workspace name.
SIDEBAR_ROWS = '''rows = [
  ["state_icon", "workspace", "$spook"],
  ["branch", "git_status"],
]'''
SIDEBAR_BLOCK = f"\n[ui.sidebar.spaces]\n{SIDEBAR_ROWS}\n"


class Unsafe(Exception):
    """The edit can't be made automatically; the message says what to do by hand."""


def config_path() -> Path:
    if os.environ.get("HERDR_CONFIG_PATH"):
        return Path(os.environ["HERDR_CONFIG_PATH"])
    base = os.environ.get("XDG_CONFIG_HOME") or str(Path.home() / ".config")
    return Path(base) / "herdr" / "config.toml"


def _parse(text: str) -> dict:
    try:
        return tomllib.loads(text)
    except tomllib.TOMLDecodeError as e:
        raise Unsafe(f"your herdr config doesn't parse ({e}); fix it first") from e


# ---------------------------------------------------------------- keybinding

def _key_commands(cfg: dict) -> list[dict]:
    keys = cfg.get("keys") or {}
    cmds = keys.get("command") if isinstance(keys, dict) else None
    return cmds if isinstance(cmds, list) else []


def key_status(cfg: dict) -> str | None:
    """The key already bound to the board, if any."""
    return next((c.get("key") for c in _key_commands(cfg)
                 if isinstance(c, dict) and c.get("command") == OPEN_ACTION), None) or None


def add_key(text: str) -> str:
    cfg = _parse(text)
    if key_status(cfg):
        return text
    taken = next((c for c in _key_commands(cfg) if isinstance(c, dict) and c.get("key") == DEFAULT_KEY), None)
    if taken:
        raise Unsafe(f"{DEFAULT_KEY} is already bound (to {taken.get('command')!r}). Bind the board to "
                     f"another key: a [[keys.command]] entry with type = \"plugin_action\" and "
                     f"command = \"{OPEN_ACTION}\".")
    new = text.rstrip("\n") + "\n" + KEY_BLOCK
    after = _parse(new)
    if key_status(after) != DEFAULT_KEY or len(_key_commands(after)) != len(_key_commands(cfg)) + 1:
        raise Unsafe("adding the keybinding didn't produce the expected config")
    return new


# ---------------------------------------------------------------- sidebar ghost

def _spaces(cfg: dict):
    ui = cfg.get("ui") if isinstance(cfg.get("ui"), dict) else {}
    sb = ui.get("sidebar") if isinstance(ui.get("sidebar"), dict) else {}
    return sb.get("spaces")


def _has_token(rows) -> bool:
    for row in rows or []:
        for tok in row if isinstance(row, list) else []:
            if tok == TOKEN or (isinstance(tok, dict) and tok.get("token") == TOKEN):
                return True
    return False


def sidebar_status(cfg: dict) -> bool:
    spaces = _spaces(cfg)
    return isinstance(spaces, dict) and _has_token(spaces.get("rows"))


_HEADER = re.compile(r"^[ \t]*\[[ \t]*ui[ \t]*\.[ \t]*sidebar[ \t]*\.[ \t]*spaces[ \t]*\][ \t]*(#.*)?$", re.M)
# A table header line ([name] or [[name]]); unlike a row of an array, it has no quotes or commas.
_NEXT_HEADER = re.compile(r"^[ \t]*\[\[?[ \t]*[A-Za-z0-9_.\- \t]+\]\]?[ \t]*(#.*)?$", re.M)
_PLAIN_ROW = re.compile(r'^\s*"[^"\\]*"(\s*,\s*"[^"\\]*")*\s*,?\s*$')


def add_sidebar(text: str) -> str:
    cfg = _parse(text)
    if sidebar_status(cfg):
        return text
    spaces = _spaces(cfg)
    by_hand = (f"Add \"{TOKEN}\" to a row under [ui.sidebar.spaces] in {config_path()}, e.g.\n"
               f"[ui.sidebar.spaces]\n{SIDEBAR_ROWS}")
    header = _HEADER.search(text)
    if spaces is None:
        if header:
            raise Unsafe(by_hand)
        new = text.rstrip("\n") + "\n" + SIDEBAR_BLOCK
        expect_rows = None
    elif not isinstance(spaces, dict) or not header:
        raise Unsafe(by_hand)  # Defined some other way (dotted keys, inline table).
    elif "rows" not in spaces:
        # A [ui.sidebar.spaces] table with other settings (e.g. row_gap): add rows to it.
        new = text[:header.end()] + "\n" + SIDEBAR_ROWS + text[header.end():]
        expect_rows = None
    else:
        # Their own layout: append the token to the first row, if it's a plain list of names.
        body_end = (_NEXT_HEADER.search(text, header.end()) or re.compile(r"\Z").search(text)).start()
        body = text[header.end():body_end]
        m = re.search(r"^[ \t]*rows[ \t]*=[ \t]*\[\s*\[([^\[\]]*)\]", body, re.M)
        if not m or not _PLAIN_ROW.match(m.group(1)):
            raise Unsafe(by_hand)
        inner = m.group(1).rstrip()
        sep = "" if inner.endswith(",") else ", "
        at = header.end() + m.start(1) + len(inner)
        new = text[:at] + f'{sep}"{TOKEN}"' + text[at:]
        rows = spaces["rows"]
        expect_rows = [rows[0] + [TOKEN]] + rows[1:]
    after = _spaces(_parse(new))
    want = expect_rows if expect_rows is not None else _parse(SIDEBAR_BLOCK)["ui"]["sidebar"]["spaces"]["rows"]
    if not isinstance(after, dict) or after.get("rows") != want or \
            {k: v for k, v in after.items() if k != "rows"} != {k: v for k, v in (spaces or {}).items() if k != "rows"}:
        raise Unsafe(by_hand)
    return new


# ---------------------------------------------------------------- applying

def _herdr_check(path: Path) -> str | None:
    """None if herdr accepts the config at path, else its diagnostics."""
    try:
        p = subprocess.run([_bin(), "config", "check"], capture_output=True, text=True, timeout=20,
                           env={**os.environ, "HERDR_CONFIG_PATH": str(path)})
    except (OSError, subprocess.TimeoutExpired) as e:
        return f"couldn't run herdr config check: {e}"
    out = (p.stdout + p.stderr).strip()
    return None if p.returncode == 0 and "issues" not in out else out or f"exit {p.returncode}"


def apply(edits: list) -> tuple[list[str], list[str]]:
    """Run each edit (text -> text) on herdr's config; write once if anything changed and
    herdr accepts the result. Returns (what changed, what to do by hand)."""
    path = config_path()
    if path.is_symlink():
        path = path.resolve()  # Edit the file a dotfiles link points to; keep the link.
    text = path.read_text() if path.exists() else ""
    _parse(text)
    if path.exists() and (problem := _herdr_check(path)):
        return [], [f"herdr already reports problems in {path}; fix those first (nothing was changed):\n{problem}"]
    done, manual = [], []
    new = text
    for name, fn in edits:
        try:
            out = fn(new)
        except Unsafe as e:
            manual.append(f"{name}: {e}")
            continue
        if out != new:
            done.append(name)
            new = out
    if not done:
        return done, manual
    path.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.NamedTemporaryFile("w", suffix=".toml", dir=path.parent, delete=False) as f:
        f.write(new)
        tmp = Path(f.name)
    problem = _herdr_check(tmp)
    if problem:
        tmp.unlink()
        return [], manual + [f"herdr rejected the change, so {path} is unchanged:\n{problem}"]
    if path.exists():
        backup = path.with_name(f"{path.name}.bak-spook-{time.strftime('%Y%m%d-%H%M%S')}")
        shutil.copy2(path, backup)
        done.append(f"backup: {backup}")
    os.replace(tmp, path)
    subprocess.run([_bin(), "server", "reload-config"], capture_output=True, timeout=20)
    return done, manual
