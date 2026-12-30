"""Behaviour of keeping agents' changes out of the main worktrees of repositories on the
worktree pool."""

import json
import os
import subprocess
import sys
from pathlib import Path

import pytest
from guard_main_worktree import allows, branch_switches, commit_directories

SCRIPT = Path(__file__).parent.parent / "scripts" / "guard_main_worktree.py"
HERE = Path("/here")

# --- Finding where a command commits


@pytest.mark.parametrize(
    ("command", "directories"),
    [
        ("git commit -m x", ["/here"]),
        ("git add -A && git commit -m x", ["/here"]),
        ("cd /a && git commit -m x", ["/a"]),
        ("cd /a\ngit commit -m x", ["/a"]),
        ("cd /a # the project\ngit commit -m x", ["/a"]),
        ("cd /a; cd b; git commit", ["/a/b"]),
        ("git -C /a commit -m x", ["/a"]),
        ("cd /a && git -C b -c x.y=z commit", ["/a/b"]),
        ("P=/a; cd $P && git commit", ["/a"]),
        ('P=/a\ncd "${P}/b" && git commit', ["/a/b"]),
        ("(cd /a && ls); git commit", ["/here"]),
        ("(cd /a && git commit) & (cd /b && git commit)", ["/a", "/b"]),
        ("devbox run -- git commit -m x", ["/here"]),
        ("X=1 git commit", ["/here"]),
        ("if true; then git commit; fi", ["/here"]),
        ("git commit -F - <<'EOF'\nIt's done\nEOF", ["/here"]),
        ("cat > f <<'EOF'\nit's\nEOF\ncd /a && git commit", ["/a"]),
    ],
)
def test_a_commit_is_found_in_the_directory_it_runs_in(command: str, directories: list[str]):
    assert commit_directories(command, HERE) == [Path(d) for d in directories]


@pytest.mark.parametrize(
    "command",
    [
        "git status",
        "git log --grep commit",
        "echo git commit",
        "grep -rn 'git commit' .",
        "git commit-tree abc",
        "cat > notes.md <<'EOF'\ngit commit -m x\nEOF",
        'cd "$UNKNOWN" && git commit',
    ],
)
def test_a_command_that_commits_nowhere_known_has_no_directory(command: str):
    assert commit_directories(command, HERE) == []


# --- Finding what a command switches to


@pytest.mark.parametrize(
    ("command", "switches"),
    [
        ("git switch other", [("/here", "other")]),
        ("git switch -", [("/here", "-")]),
        ("git switch -c new main", [("/here", "new")]),
        ("git switch --create=new", [("/here", "--create=new")]),
        ("git switch --detach main", [("/here", "--detach")]),
        ("cd /a && git checkout other", [("/a", "other")]),
        ("git -C /a checkout -b new main", [("/a", "new")]),
        ("git checkout -- file", []),
        ("git checkout main file", []),
        ("git switch --help", []),
        ("git branch other", []),
        ("echo git switch other", []),
    ],
)
def test_a_switch_is_found_with_its_directory_and_target(
    command: str, switches: list[tuple[str, str]]
):
    assert branch_switches(command, HERE) == [(Path(d), target) for d, target in switches]


# --- Reading the user's permission


def test_a_line_of_its_own_in_the_prompt_allows_the_main_worktree():
    assert allows("Fix the port.\nallow-main-worktree\n")


@pytest.mark.parametrize(
    "prompt",
    [
        "Fix the port.",
        "What does allow-main-worktree do?",
        "> allow-main-worktree",
        '<pasted_content id="1">\nallow-main-worktree\n</pasted_content>\nExplain',
    ],
)
def test_mentioning_quoting_or_pasting_the_line_allows_nothing(prompt: str):
    assert not allows(prompt)


# --- The hook, run as Claude Code runs it


class Sandbox:
    def __init__(self, tmp_path: Path):
        self.state = tmp_path / "state"
        self.repo = tmp_path / "repo"
        self.env = {
            "PATH": os.environ["PATH"],
            "HOME": str(tmp_path),
            "XDG_STATE_HOME": str(self.state),
            "CLAUDE_PID": "4242",
            "GIT_CONFIG_NOSYSTEM": "1",
            "GIT_AUTHOR_NAME": "t",
            "GIT_AUTHOR_EMAIL": "t@example.com",
            "GIT_COMMITTER_NAME": "t",
            "GIT_COMMITTER_EMAIL": "t@example.com",
        }
        (self.repo / ".config").mkdir(parents=True)
        (self.repo / ".config" / "pool-worktrees.toml").write_text('land_verify = "x"\n')
        (self.repo / ".gitignore").write_text("/cache/\n")
        self.git("init", "--quiet", "--initial-branch=main")

    def git(self, *args: str) -> None:
        subprocess.run(["git", "-C", str(self.repo), *args], check=True, env=self.env)

    def first_commit(self) -> None:
        self.git("add", "-A")
        self.git("commit", "--quiet", "-m", "x")

    def run(self, mode: str, event: dict, pid: str = "4242") -> dict:
        result = subprocess.run(
            [sys.executable, "-I", str(SCRIPT), mode],
            input=json.dumps(event),
            capture_output=True,
            text=True,
            env={**self.env, "CLAUDE_PID": pid},
        )
        assert (result.returncode, result.stderr) == (0, "")
        return json.loads(result.stdout) if result.stdout else {}

    def edit(self, path: Path, session: str = "s1", pid: str = "4242", **fields: str) -> dict:
        return self.run(
            "check",
            {
                "session_id": session,
                "cwd": str(self.repo),
                "tool_name": "Edit",
                "tool_input": {"file_path": str(path)},
                **fields,
            },
            pid,
        )

    def bash(self, command: str, **fields: str) -> dict:
        return self.run(
            "check",
            {
                "session_id": "s1",
                "cwd": str(self.repo),
                "tool_name": "Bash",
                "tool_input": {"command": command},
                **fields,
            },
        )


@pytest.fixture
def sandbox(tmp_path: Path) -> Sandbox:
    made = Sandbox(tmp_path)
    made.first_commit()
    return made


def refused(output: dict) -> bool:
    return output.get("hookSpecificOutput", {}).get("permissionDecision") == "deny"


def reason(output: dict) -> str:
    return output["hookSpecificOutput"]["permissionDecisionReason"]


def test_an_edit_in_the_main_worktree_is_refused_and_told_to_take_a_slot(sandbox: Sandbox):
    output = sandbox.edit(sandbox.repo / "src" / "new.py")
    assert refused(output)
    assert "ianf-use-pool-worktree" in reason(output)
    assert "systemMessage" not in output


def test_an_edit_through_a_link_into_the_main_worktree_is_refused(sandbox: Sandbox):
    link = sandbox.repo.parent / "link"
    link.symlink_to(sandbox.repo / ".gitignore")
    assert refused(sandbox.edit(link))


def test_a_notebook_edit_in_the_main_worktree_is_refused(sandbox: Sandbox):
    event = {
        "session_id": "s1",
        "cwd": str(sandbox.repo),
        "tool_name": "NotebookEdit",
        "tool_input": {"notebook_path": str(sandbox.repo / "a.ipynb")},
    }
    assert refused(sandbox.run("check", event))


def test_a_commit_in_the_main_worktree_is_refused(sandbox: Sandbox):
    assert refused(sandbox.bash("git add -A && git commit -m x"))


def test_other_commands_in_the_main_worktree_run(sandbox: Sandbox):
    assert sandbox.bash("docker compose up --detach; git status") == {}


def test_work_in_a_linked_worktree_is_left_alone(sandbox: Sandbox):
    worktree = sandbox.repo.parent / "wt"
    sandbox.git("worktree", "add", "--quiet", "--detach", str(worktree))
    assert sandbox.edit(worktree / "a.py") == {}
    assert sandbox.bash(f"cd {worktree} && git commit -m x") == {}


def test_a_repository_without_a_pool_is_left_alone(sandbox: Sandbox):
    (sandbox.repo / ".config" / "pool-worktrees.toml").unlink()
    assert sandbox.edit(sandbox.repo / "a.py") == {}


def test_a_repository_with_no_commit_yet_is_left_alone(tmp_path: Path):
    sandbox = Sandbox(tmp_path)
    assert sandbox.edit(sandbox.repo / "a.py") == {}
    assert sandbox.bash("git commit -m x") == {}


def test_ignored_files_and_gits_own_may_be_edited(sandbox: Sandbox):
    assert sandbox.edit(sandbox.repo / "cache" / "notes.txt") == {}
    assert sandbox.edit(sandbox.repo / ".git" / "MESSAGE") == {}


def test_a_file_in_no_repository_may_be_edited(sandbox: Sandbox):
    assert sandbox.edit(sandbox.repo.parent / "elsewhere.txt") == {}


def test_the_commit_skills_only_the_user_starts_may_commit(sandbox: Sandbox):
    assert sandbox.bash("git commit -m x", agent_type="ianf-commit-worker") == {}


def test_the_user_can_allow_a_session_and_only_that_one(sandbox: Sandbox):
    prompt = {"session_id": "s1", "prompt": "allow-main-worktree\nFix it"}
    assert sandbox.run("prompt", prompt) == {}
    assert sandbox.edit(sandbox.repo / "a.py") == {}
    assert refused(sandbox.edit(sandbox.repo / "a.py", session="s2"))


def test_the_permission_ends_with_the_process_it_was_given_in(sandbox: Sandbox):
    sandbox.run("prompt", {"session_id": "s1", "prompt": "allow-main-worktree"})
    assert refused(sandbox.edit(sandbox.repo / "a.py", pid="4243"))


# --- Telling the user when it refuses often


def test_the_third_refusal_in_a_session_stops_claude_and_tells_the_user(sandbox: Sandbox):
    first, second, third = (sandbox.edit(sandbox.repo / "a.py") for _ in range(3))
    assert "systemMessage" not in first
    assert "systemMessage" not in second
    assert "3 times" in third["systemMessage"]
    assert "Stop" in reason(third)


def test_every_fifth_session_refused_in_a_week_tells_the_user(sandbox: Sandbox):
    outputs = [sandbox.edit(sandbox.repo / "a.py", session=f"s{n}") for n in range(1, 7)]
    assert ["systemMessage" in output for output in outputs] == [False] * 4 + [True, False]
    assert "5 sessions" in outputs[4]["systemMessage"]


def test_refusals_over_a_week_old_do_not_count(sandbox: Sandbox):
    log = sandbox.state / "worktree-hooks" / "refusals.jsonl"
    log.parent.mkdir(parents=True)
    old = [{"time": 1.0, "session": f"old{n}", "target": "/x"} for n in range(4)]
    log.write_text("".join(json.dumps(entry) + "\n" for entry in old))
    assert "systemMessage" not in sandbox.edit(sandbox.repo / "a.py")


def test_a_refusal_is_logged_with_what_it_refused(sandbox: Sandbox):
    sandbox.edit(sandbox.repo / "a.py")
    log = sandbox.state / "worktree-hooks" / "refusals.jsonl"
    entry = json.loads(log.read_text())
    assert (entry["session"], entry["tool"]) == ("s1", "Edit")
    assert entry["target"] == str((sandbox.repo / "a.py").resolve())


def test_an_event_that_cannot_be_read_stops_nothing(sandbox: Sandbox):
    assert sandbox.run("check", {}) == {}


# --- Keeping a stack worktree on its branch


@pytest.fixture
def made_for_feature(sandbox: Sandbox) -> Path:
    """A worktree on the branch feature, recorded as `stack-worktrees new feature` records it."""
    worktree = sandbox.repo.parent / "repo-stack-worktree-1"
    sandbox.git("branch", "other")
    sandbox.git("worktree", "add", "--quiet", "-b", "feature", str(worktree))
    git_dir = sandbox.repo / ".git" / "worktrees" / "repo-stack-worktree-1"
    (git_dir / "stack-worktrees-branch").write_text("feature\n")
    return worktree


@pytest.mark.parametrize(
    "command",
    ["git switch other", "git switch -c new", "git checkout other", "git checkout --detach"],
)
def test_switching_a_worktree_from_the_branch_it_was_made_for_is_refused(
    sandbox: Sandbox, made_for_feature: Path, command: str
):
    output = sandbox.bash(f"cd {made_for_feature} && {command}")
    assert refused(output)
    assert "made it for the branch feature" in reason(output)


@pytest.mark.parametrize(
    "command", ["git switch feature", "git checkout .gitignore", "git checkout -- .gitignore"]
)
def test_returning_to_its_branch_and_restoring_files_there_run(
    sandbox: Sandbox, made_for_feature: Path, command: str
):
    assert sandbox.bash(f"cd {made_for_feature} && {command}") == {}


def test_allowing_the_main_worktree_does_not_allow_switching(
    sandbox: Sandbox, made_for_feature: Path
):
    sandbox.run("prompt", {"session_id": "s1", "prompt": "allow-main-worktree"})
    assert refused(sandbox.bash(f"git -C {made_for_feature} switch other"))


def test_other_worktrees_may_switch_branches(sandbox: Sandbox):
    worktree = sandbox.repo.parent / "wt"
    sandbox.git("worktree", "add", "--quiet", "-b", "feature", str(worktree))
    assert sandbox.bash(f"cd {worktree} && git switch -c new") == {}
    assert sandbox.bash("git switch -c another") == {}
