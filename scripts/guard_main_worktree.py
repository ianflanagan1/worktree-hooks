"""Keeps agents' changes out of the main worktree of a repository on the worktree pool,
where work left uncommitted stops other sessions from landing.

As `check`, Claude Code runs it before each Write, Edit, MultiEdit, NotebookEdit and Bash call. It
refuses an edit of a file in such a worktree, and a `git commit` there, and says to take a pool
worktree.
It leaves alone:

- linked worktrees: pool worktrees, and those stack-worktrees makes;
- a repository with no commit yet, which can't have a pool worktree;
- files git ignores, and those in .git;
- the agent that runs the /ianf-commit skills, which only the user starts;
- a session the user has allowed.

It also refuses to switch a worktree that stack-worktrees made to another branch than the one it was
made for: its containers' data belongs to that branch, and pool worktrees land on it there. The
user can still switch it.

As `prompt`, Claude Code runs it on each prompt. A line of the prompt that is exactly
`allow-main-worktree`, outside anything pasted, allows the session until its process ends.

It reads a Bash command for `git commit` only, so a command or script can still change files. The
commit is then refused, unless a script makes it.

Each refusal is logged, a line of JSON each, in ~/.local/state/worktree-hooks/refusals.jsonl
(under $XDG_STATE_HOME when that's set). Refusing often means that the guidance isn't working or
that the hook stops work it should allow, so at a session's third refusal, and at every fifth
session refused within a week, it tells the user.

Usage: python3 -I guard_main_worktree.py check|prompt
"""

import json
import os
import re
import shlex
import subprocess
import sys
import time
from pathlib import Path

# In the git directory of a worktree stack-worktrees made: the branch it was made for.
MADE_FOR = "stack-worktrees-branch"  # COUPLED:stack-worktrees-branch-file: guard
POOL_FILES = (".config/pool-worktrees.toml", "pool-worktrees.toml")
# Runs the /ianf-commit skills, which Claude can't start by itself.
COMMIT_AGENT = "ianf-commit-worker"
PERMISSION = "allow-main-worktree"
SESSION_LIMIT = 3
WEEKLY_SESSIONS = 5
WEEK = 7 * 24 * 60 * 60

PUNCTUATION = ";&|()\n"
# Words that can come before a command in the same part of a shell command.
PREFIXES = {
    "if",
    "then",
    "else",
    "elif",
    "do",
    "while",
    "until",
    "!",
    "{",
    "time",
    "command",
    "env",
}
ASSIGNMENT = re.compile(r"([A-Za-z_][A-Za-z0-9_]*)=(.*)", re.DOTALL)
HEREDOC = re.compile(
    r"<<-?[ \t]*(['\"]?)(\w+)\1([^\n]*)\n.*?^\t*\2[ \t]*$", re.DOTALL | re.MULTILINE
)
VARIABLE = re.compile(r"\$(?:\{(\w+)\}|(\w+))")
PASTED = re.compile(r"<pasted_content\b.*?</pasted_content\b[^>]*>", re.DOTALL)
# git's options before the subcommand that take a value as the next word.
GIT_OPTIONS_WITH_VALUE = {"-C", "-c", "--git-dir", "--work-tree", "--namespace", "--exec-path"}


def commit_directories(command: str, cwd: Path) -> list[Path]:
    """The directory of each `git commit` in a shell command run in cwd."""
    return [directory for directory, args in _git_commands(command, cwd) if args[:1] == ["commit"]]


def branch_switches(command: str, cwd: Path) -> list[tuple[Path, str]]:
    """The directory of each `git switch`, and `git checkout` that may switch branches, in a shell
    command run in cwd, with the branch it names. `git checkout <name>` may restore a file
    instead, which only the repository can tell."""
    return [
        (directory, target)
        for directory, args in _git_commands(command, cwd)
        if (target := _switch_target(args)) is not None
    ]


def _git_commands(command: str, cwd: Path) -> list[tuple[Path, list[str]]]:
    """Each git command in a shell command run in cwd: its directory, and its words from the
    subcommand on. One whose directory can't be told, as when it's in a variable the command
    doesn't set, is left out."""
    found: list[tuple[Path, list[str]]] = []
    directory: Path | None = cwd
    outer: list[Path | None] = []
    variables = dict(os.environ)
    segment: list[str] = []
    for word in [*_words(HEREDOC.sub(r"\3", command)), "\n"]:
        if word.strip(PUNCTUATION):
            segment.append(word)
            continue
        words = _command(segment, variables)
        segment = []
        if words and words[0] in ("cd", "pushd"):
            paths = [w for w in words[1:] if not w.startswith("-")]
            directory = _within(directory, paths[0] if paths else "~", variables)
        elif (git := _git_in(words)) is not None:
            into, args = git
            where = _within(directory, into, variables)
            if where is not None:
                found.append((where, args))
        for character in word:
            if character == "(":
                outer.append(directory)
            elif character == ")" and outer:
                directory = outer.pop()
    return found


def allows(prompt: str) -> bool:
    """Whether the user's own words in a prompt allow work in main worktrees."""
    return any(line.strip() == PERMISSION for line in PASTED.sub("", prompt).splitlines())


def main(argv: list[str]) -> int:
    if len(argv) != 2 or argv[1] not in ("check", "prompt"):
        print("Usage: guard_main_worktree.py check|prompt", file=sys.stderr)
        return 1
    try:
        event = json.load(sys.stdin)
    except json.JSONDecodeError:
        return 0
    if not isinstance(event, dict):
        return 0
    session = str(event.get("session_id", ""))
    if argv[1] == "prompt":
        if allows(str(event.get("prompt", ""))):
            _allow(session)
        return 0
    if (switch := _switch_away(event)) is not None:
        _refuse_switch(*switch)
        return 0
    if event.get("agent_type") == COMMIT_AGENT or _allowed(session):
        return 0
    for target, main_worktree in _changes(event):
        if main_worktree is not None:
            _refuse(session, str(event.get("tool_name", "")), target, main_worktree)
            return 0
    return 0


def _words(command: str) -> list[str]:
    """The words of a shell command, with each run of punctuation as one. Where it can't be read
    whole, as with an apostrophe in a comment, its lines are read one by one."""
    try:
        return _split(command)
    except ValueError:
        words = []
        for line in command.splitlines():
            try:
                words += [*_split(line), "\n"]
            except ValueError:
                words.append("\n")
        return words


def _split(command: str) -> list[str]:
    lexer = shlex.shlex(command, posix=True, punctuation_chars=PUNCTUATION)
    lexer.whitespace = " \t\r"
    lexer.whitespace_split = True
    lexer.commenters = ""
    return list(lexer)


def _command(words: list[str], variables: dict[str, str]) -> list[str]:
    """The words from the command's own name on. Assignments before it, or alone, are kept in
    variables."""
    i = 0
    while i < len(words):
        if assignment := ASSIGNMENT.fullmatch(words[i]):
            variables[assignment[1]] = _expand(assignment[2], variables) or ""
        elif words[i] == "devbox" and "--" in words[i:]:
            i = words.index("--", i)
        elif words[i] not in PREFIXES and words[i] != "export":
            break
        i += 1
    return words[i:]


def _git_in(words: list[str]) -> tuple[str, list[str]] | None:
    """The directory git is told to run in, "." when it isn't told, and its words from the
    subcommand on, or None for a command that isn't git."""
    if not words or Path(words[0]).name != "git":
        return None
    directory = "."
    i = 1
    while i < len(words) and words[i].startswith("-"):
        if words[i] in GIT_OPTIONS_WITH_VALUE:
            if words[i] == "-C" and i + 1 < len(words):
                directory = words[i + 1]
            i += 1
        i += 1
    return directory, words[i:]


def _switch_target(args: list[str]) -> str | None:
    """The branch a git command switches to, or the option by which it leaves every branch, or
    None when it switches nothing."""
    if args[:1] not in (["switch"], ["checkout"]) or {"-h", "--help"} & set(args):
        return None
    if detaching := {"-d", "--detach"} & set(args):
        return detaching.pop()
    names = [arg for arg in args[1:] if arg == "-" or not arg.startswith("-")]
    if args[0] == "switch":
        return names[0] if names else args[-1] if len(args) > 1 else None
    if {"-b", "-B", "--orphan"} & set(args):
        return names[0] if names else None
    return names[0] if len(names) == 1 and "--" not in args else None


def _within(directory: Path | None, path: str, variables: dict[str, str]) -> Path | None:
    expanded = _expand(path, variables)
    if directory is None or expanded is None:
        return None
    return Path(os.path.normpath(directory / os.path.expanduser(expanded)))


def _expand(text: str, variables: dict[str, str]) -> str | None:
    """text with its variables filled in, or None when it needs one that isn't known, or a
    command's output."""
    names = [braced or bare for braced, bare in VARIABLE.findall(text)]
    if any(name not in variables for name in names):
        return None
    filled = VARIABLE.sub(lambda match: variables[match[1] or match[2]], text)
    return None if "$" in filled or "`" in filled else filled


def _changes(event: dict) -> list[tuple[Path, Path | None]]:
    """What the call would change: each file or directory, with the pool's main worktree it's in."""
    inputs = event.get("tool_input")
    if not isinstance(inputs, dict):
        return []
    cwd = Path(str(event.get("cwd", ".")))
    if event.get("tool_name") == "Bash":
        found = commit_directories(str(inputs.get("command", "")), cwd)
        return [(directory, _main_worktree(directory.resolve())) for directory in found]
    path = inputs.get("file_path") or inputs.get("notebook_path")
    if not isinstance(path, str):
        return []
    file = (cwd / os.path.expanduser(path)).resolve()
    main_worktree = _main_worktree(file.parent)
    if main_worktree is not None and _is_untracked_by_design(main_worktree, file):
        main_worktree = None
    return [(file, main_worktree)]


def _switch_away(event: dict) -> tuple[Path, str] | None:
    """The first stack worktree the call would switch away from the branch it was made for, with
    that branch."""
    inputs = event.get("tool_input")
    if event.get("tool_name") != "Bash" or not isinstance(inputs, dict):
        return None
    cwd = Path(str(event.get("cwd", ".")))
    for directory, target in branch_switches(str(inputs.get("command", "")), cwd):
        branch = _made_for(directory.resolve())
        if branch is not None and target != branch and not _is_file_only(directory, target):
            return directory, branch
    return None


def _made_for(directory: Path) -> str | None:
    """The branch the stack worktree directory is in was made for, or None when it's in none."""
    for root in (directory, *directory.parents):
        git = root / ".git"
        if git.is_dir():
            return None
        if git.is_file():
            try:
                git_directory = root / git.read_text().strip().removeprefix("gitdir: ")
                return (git_directory / MADE_FOR).read_text().strip() or None
            except OSError:
                return None
    return None


def _is_file_only(directory: Path, target: str) -> bool:
    """Whether target names a file there and no commit, so `git checkout` restores it."""
    is_commit = _git(directory, "rev-parse", "--verify", "--quiet", f"{target}^{{commit}}")
    return (directory / target).exists() and not is_commit


def _main_worktree(directory: Path) -> Path | None:
    """The main worktree directory is in, when its repository is on the pool and has a commit."""
    for root in (directory, *directory.parents):
        git = root / ".git"
        if git.is_file():
            return None
        if git.is_dir():
            on_pool = any((root / file).is_file() for file in POOL_FILES)
            return root if on_pool and _git(root, "rev-parse", "--verify", "HEAD") else None
    return None


def _is_untracked_by_design(main_worktree: Path, file: Path) -> bool:
    return (main_worktree / ".git") in file.parents or _git(
        main_worktree, "check-ignore", str(file)
    )


def _git(repo: Path, *args: str) -> bool:
    """Whether a git command succeeds."""
    return (
        subprocess.run(
            ["git", "-C", str(repo), *args], capture_output=True, stdin=subprocess.DEVNULL
        ).returncode
        == 0
    )


def _refuse_switch(worktree: Path, branch: str) -> None:
    reason = (
        f"Not switching {worktree}: stack-worktrees made it for the branch {branch}, whose data "
        "its containers hold and which pool worktrees land on there. Leave it on that branch. If "
        "the work belongs on another branch, ask the user to open a worktree for it with "
        "`stack-worktrees new <branch>`."
    )
    _deny(reason, None)


def _refuse(session: str, tool: str, target: Path, main_worktree: Path) -> None:
    now = time.time()
    recent = [entry for entry in _refusals() if entry["time"] > now - WEEK]
    _log({"time": now, "session": session, "tool": tool, "target": str(target)})
    in_session = 1 + sum(entry["session"] == session for entry in recent)
    sessions = len({entry["session"] for entry in recent} | {session})

    reason = (
        f"Not changing {target}: {main_worktree} is the main worktree of a repository on the agent "
        "worktree pool, where other sessions land, so agents work in a pool worktree. Run the "
        "ianf-use-pool-worktree skill and make the change there. If you already have uncommitted "
        "changes here, move them: `git stash push --include-untracked -- <your files>` here, then "
        "`git stash pop` in the pool worktree. To test in the project's containers, land the work, "
        "then run them in the worktree it landed on. If a pool worktree can't do it, tell the user "
        "why, and that they can allow this session with a prompt that has "
        f"{PERMISSION} on a line of its own. "
        "Don't write the file another way."
    )
    message = None
    if in_session >= SESSION_LIMIT:
        message = (
            f"guard-main-worktree has refused this session {in_session} times, last for {target}. "
            "Either Claude isn't following the guidance or the hook stops work it should allow."
        )
        reason += (
            f" This is refusal {in_session} of this session. Stop, and tell the user what you "
            "are trying to do and why a pool worktree hasn't worked."
        )
    elif in_session == 1 and sessions % WEEKLY_SESSIONS == 0:
        message = (
            f"guard-main-worktree has refused {sessions} sessions in the last 7 days. The guidance "
            f"on pool worktrees or the hook may need a change: see {_state() / 'refusals.jsonl'}."
        )
    _deny(reason, message)


def _deny(reason: str, message: str | None) -> None:
    """Refuses the call, telling Claude reason and, when there is one, the user message."""
    output: dict = {
        "hookSpecificOutput": {
            "hookEventName": "PreToolUse",
            "permissionDecision": "deny",
            "permissionDecisionReason": reason,
        }
    }
    if message is not None:
        output["systemMessage"] = message
    print(json.dumps(output))


def _state() -> Path:
    configured = os.environ.get("XDG_STATE_HOME", "")
    home = Path(configured) if configured.startswith("/") else Path.home() / ".local" / "state"
    return home / "worktree-hooks"


def _refusals() -> list[dict]:
    try:
        lines = (_state() / "refusals.jsonl").read_text().splitlines()
    except OSError:
        return []
    entries = []
    for line in lines:
        try:
            entry = json.loads(line)
        except json.JSONDecodeError:
            continue
        if isinstance(entry, dict) and isinstance(entry.get("time"), float) and "session" in entry:
            entries.append(entry)
    return entries


def _log(entry: dict) -> None:
    try:
        _state().mkdir(mode=0o700, parents=True, exist_ok=True)
        with (_state() / "refusals.jsonl").open("a") as log:
            log.write(json.dumps(entry) + "\n")
    except OSError:
        pass


def _permission_file(session: str) -> Path | None:
    """Where a session's permission is kept, or None for an id unsafe as a file name."""
    return _state() / "allowed" / session if re.fullmatch(r"[A-Za-z0-9_-]+", session) else None


def _allow(session: str) -> None:
    file = _permission_file(session)
    if file is None:
        return
    file.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    file.write_text(_claude_pid())


def _allowed(session: str) -> bool:
    file = _permission_file(session)
    try:
        return file is not None and file.read_text() == _claude_pid()
    except OSError:
        return False


def _claude_pid() -> str:
    return os.environ.get("CLAUDE_PID", "")


if __name__ == "__main__":
    raise SystemExit(main(sys.argv))
