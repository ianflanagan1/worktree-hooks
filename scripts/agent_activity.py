"""Records whether a Claude Code session is busy in a worktree, for tools such as repo-fix that
must not change files under it, and what it has running in the background, for claude-sessions.

Claude Code runs it on SessionStart (idle), UserPromptSubmit (busy), Stop (idle) and SessionEnd
(end), with the event as JSON on stdin. It keeps one file per session in the git directory of
the worktree the session is in, `<git-dir>/claude-sessions/<session id>.json`:

    {"pid": 4242, "state": "busy"}

and one for the user, wherever the session is, in a repository or not,
`~/.local/state/claude-sessions/<session id>.json`, under $XDG_STATE_HOME when that's set:

    {"pid": 4242, "state": "background",
     "background": [{"id": "b1", "type": "shell", "description": "Run the tests"}]}

An idle session with work still running in the background is recorded as background: Claude Code
resumes it by itself when the work finishes. What's running is Claude Code's own list, which it
gives with Stop. Between those, the last list from the same process stands, so interrupting a
turn, which fires no Stop, doesn't lose it.

SessionStart also fires when a conversation is compacted, which can be in the middle of a turn, so
that one changes nothing.

The pid is Claude Code's own, from CLAUDE_PID, so a reader can tell a session that crashed
without ending. It never stops the session: any failure leaves nothing recorded.

Usage: python3 -I agent_activity.py busy|idle|end
"""

import json
import os
import re
import subprocess
import sys
from pathlib import Path

# repo-tools reads the session records this writes in git directories, and claude-sessions the
# user's records: their directory and JSON fields.
# COUPLED:claude-sessions: agent-activity. COUPLED:session-background: writer
SESSIONS = "claude-sessions"
STATES = ("busy", "idle")
BACKGROUND = "background"
END = "end"
# The source of a SessionStart that isn't the session starting, but its conversation compacted.
COMPACT = "compact"


def record(state: str, pid: int) -> dict:
    """What a session's file in the git directory holds."""
    return {"pid": pid, "state": state}


def user_record(state: str, pid: int, tasks: list[dict]) -> dict:
    """What a session's file for the user holds."""
    return {**record(state, pid), "background": tasks}


def task(entry: dict) -> dict:
    """A running task as recorded. Its command is left out, as it can hold a secret."""
    return {
        "id": entry["id"],
        "type": _text(entry, "type"),
        "description": _text(entry, "description"),
    }


def state_of(state: str, tasks: list[dict]) -> str:
    """The state to record for a session told to be state, with tasks running."""
    return BACKGROUND if state == "idle" and tasks else state


def running(event: dict, earlier: object, pid: int) -> list[dict]:
    """The tasks running in the background: those the event lists, else those in earlier, the
    user's record so far, when this same process wrote it. Tasks end with their process."""
    listed = event.get("background_tasks")
    if not isinstance(listed, list) and isinstance(earlier, dict) and earlier.get("pid") == pid:
        listed = earlier.get("background")
    if not isinstance(listed, list):
        return []
    return [task(t) for t in listed if isinstance(t, dict) and isinstance(t.get("id"), str)]


def file_name(session: str) -> str | None:
    """The file a session's record goes in, or None for an id unsafe as a file name."""
    return f"{session}.json" if re.fullmatch(r"[A-Za-z0-9_-]+", session) else None


def main(argv: list[str]) -> int:
    if len(argv) != 2 or argv[1] not in (*STATES, END):
        print("Usage: agent_activity.py busy|idle|end", file=sys.stderr)
        return 0
    try:
        event = json.load(sys.stdin)
    except json.JSONDecodeError:
        return 0
    if not isinstance(event, dict) or event.get("source") == COMPACT:
        return 0
    name = file_name(str(event.get("session_id", "")))
    if name is None:
        return 0
    git_dir = _git_dir(Path(str(event.get("cwd", "."))))
    in_worktree = git_dir / SESSIONS / name if git_dir is not None else None
    for_user = _state_home() / SESSIONS / name

    if argv[1] == END:
        _remove(for_user)
        if in_worktree is not None:
            _remove(in_worktree)
        return 0
    claude_pid = os.environ.get("CLAUDE_PID", "")
    pid = int(claude_pid) if claude_pid.isdigit() else os.getppid()
    tasks = running(event, _read(for_user), pid)
    state = state_of(argv[1], tasks)
    if in_worktree is not None:
        _write(in_worktree, record(state, pid))
    _write(for_user, user_record(state, pid, tasks))
    return 0


def _text(entry: dict, key: str) -> str:
    value = entry.get(key)
    return value if isinstance(value, str) else ""


def _state_home() -> Path:
    """Where the user's programs keep their state, as the XDG base directories say."""
    configured = os.environ.get("XDG_STATE_HOME", "")
    return Path(configured) if configured.startswith("/") else Path.home() / ".local" / "state"


def _read(file: Path) -> object:
    try:
        return json.loads(file.read_text())
    except (OSError, ValueError):
        return None


def _write(file: Path, content: dict) -> None:
    """Replaces file whole, so a reader never sees part of it."""
    partial = file.with_suffix(".tmp")
    try:
        file.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        partial.write_text(json.dumps(content))
        partial.replace(file)
    except OSError:
        pass


def _remove(file: Path) -> None:
    try:
        file.unlink(missing_ok=True)
    except OSError:
        pass


def _git_dir(cwd: Path) -> Path | None:
    try:
        result = subprocess.run(
            ["git", "-C", str(cwd), "rev-parse", "--absolute-git-dir"],
            capture_output=True,
            text=True,
            stdin=subprocess.DEVNULL,
        )
    except OSError:
        return None
    return Path(result.stdout.strip()) if result.returncode == 0 else None


if __name__ == "__main__":
    raise SystemExit(main(sys.argv))
