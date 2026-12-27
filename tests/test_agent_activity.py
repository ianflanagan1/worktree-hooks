"""Behaviour of recording whether a Claude Code session is busy in a worktree."""

import json
import subprocess
import sys
from pathlib import Path

import agent_activity
import pytest

SCRIPT = Path(__file__).parent.parent / "scripts" / "agent_activity.py"


@pytest.fixture
def repo(tmp_path: Path) -> Path:
    repo = tmp_path / "repo"
    subprocess.run(["git", "init", "--quiet", str(repo)], check=True)
    return repo


@pytest.fixture
def env(tmp_path: Path) -> dict[str, str]:
    """What Claude Code runs a hook with, but for a home directory of the test's own."""
    return {"PATH": "/usr/bin:/bin", "CLAUDE_PID": "4242", "HOME": str(tmp_path / "home")}


def hook(state: str, event: dict, env: dict[str, str]) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [sys.executable, "-I", str(SCRIPT), state],
        input=json.dumps(event),
        capture_output=True,
        text=True,
        env=env,
    )


def sessions(git_dir: Path) -> dict[str, dict]:
    directory = git_dir / "claude-sessions"
    return {f.stem: json.loads(f.read_text()) for f in sorted(directory.glob("*.json"))}


def user_records(env: dict[str, str]) -> dict[str, dict]:
    directory = Path(env["HOME"]) / ".local" / "state" / "claude-sessions"
    return {f.stem: json.loads(f.read_text()) for f in sorted(directory.glob("*.json"))}


SHELL = {
    "id": "b1",
    "type": "shell",
    "status": "running",
    "description": "Run the tests",
    "command": "TOKEN=secret task test",
}
AGENT = {
    "id": "a1",
    "type": "subagent",
    "status": "running",
    "description": "Review the diff",
    "agent_type": "general-purpose",
}
SHELL_RECORDED = {"id": "b1", "type": "shell", "description": "Run the tests"}
AGENT_RECORDED = {"id": "a1", "type": "subagent", "description": "Review the diff"}


# --- What is recorded


def test_a_busy_or_idle_session_is_recorded_with_claudes_pid():
    assert agent_activity.record("busy", 123) == {"pid": 123, "state": "busy"}
    assert agent_activity.record("idle", 123) == {"pid": 123, "state": "idle"}


def test_a_session_id_names_its_file_only_when_it_is_safe_as_a_file_name():
    assert agent_activity.file_name("c645eb2c-332b-4405") == "c645eb2c-332b-4405.json"
    assert agent_activity.file_name("../escape") is None
    assert agent_activity.file_name("") is None


# --- The hook, run as Claude Code runs it


def test_each_event_records_the_sessions_state_in_the_worktrees_git_directory(repo, env):
    event = {"session_id": "s1", "cwd": str(repo)}
    hook("idle", event, env)
    assert sessions(repo / ".git") == {"s1": {"pid": 4242, "state": "idle"}}
    hook("busy", event, env)
    assert sessions(repo / ".git") == {"s1": {"pid": 4242, "state": "busy"}}


def test_the_session_ending_removes_its_records(repo, env):
    event = {"session_id": "s1", "cwd": str(repo)}
    hook("busy", event, env)
    hook("end", event, env)
    assert sessions(repo / ".git") == {}
    assert user_records(env) == {}


def stop(repo: Path, env: dict[str, str], *tasks: dict) -> None:
    hook("idle", {"session_id": "s1", "cwd": str(repo), "background_tasks": list(tasks)}, env)


def test_a_turn_ending_with_background_work_running_is_recorded_as_background(repo, env):
    stop(repo, env, SHELL)
    assert sessions(repo / ".git") == {"s1": {"pid": 4242, "state": "background"}}


def test_a_turn_ending_with_nothing_left_running_is_recorded_as_idle(repo, env):
    stop(repo, env, SHELL)
    stop(repo, env)
    assert sessions(repo / ".git") == {"s1": {"pid": 4242, "state": "idle"}}
    assert user_records(env) == {"s1": {"pid": 4242, "state": "idle", "background": []}}


def test_the_users_record_says_what_is_running_but_not_its_command(repo, env):
    stop(repo, env, SHELL, AGENT)
    assert user_records(env) == {
        "s1": {"pid": 4242, "state": "background", "background": [SHELL_RECORDED, AGENT_RECORDED]}
    }


def test_only_the_tasks_still_running_stay_recorded(repo, env):
    stop(repo, env, SHELL, AGENT)
    stop(repo, env, AGENT)
    assert user_records(env)["s1"]["background"] == [AGENT_RECORDED]


def test_a_session_mid_turn_is_busy_and_keeps_the_tasks_last_known_to_be_running(repo, env):
    stop(repo, env, SHELL)
    hook("busy", {"session_id": "s1", "cwd": str(repo)}, env)
    assert sessions(repo / ".git") == {"s1": {"pid": 4242, "state": "busy"}}
    assert user_records(env) == {
        "s1": {"pid": 4242, "state": "busy", "background": [SHELL_RECORDED]}
    }


def test_a_session_resumed_in_another_process_has_none_of_the_earlier_ones_tasks(repo, env):
    stop(repo, env, SHELL)
    resumed = {"session_id": "s1", "cwd": str(repo), "source": "resume"}
    hook("idle", resumed, env | {"CLAUDE_PID": "5353"})
    assert user_records(env) == {"s1": {"pid": 5353, "state": "idle", "background": []}}


def test_a_compaction_leaves_the_state_as_it_was(repo, env):
    event = {"session_id": "s1", "cwd": str(repo)}
    hook("busy", event, env)
    hook("idle", event | {"hook_event_name": "SessionStart", "source": "compact"}, env)
    assert sessions(repo / ".git") == {"s1": {"pid": 4242, "state": "busy"}}
    assert user_records(env)["s1"]["state"] == "busy"


def test_background_work_that_is_not_as_expected_is_skipped(repo, env):
    stop(repo, env, SHELL, "odd", {"type": "shell"}, {"id": "m1", "description": 3})
    assert user_records(env)["s1"]["background"] == [
        SHELL_RECORDED,
        {"id": "m1", "type": "", "description": ""},
    ]


def test_the_users_record_is_in_xdg_state_home_when_set(repo, env, tmp_path):
    event = {"session_id": "s1", "cwd": str(repo)}
    hook("busy", event, env | {"XDG_STATE_HOME": str(tmp_path / "state")})
    assert (tmp_path / "state" / "claude-sessions" / "s1.json").exists()
    assert user_records(env) == {}


def test_the_users_record_is_readable_only_by_them(repo, env):
    stop(repo, env, SHELL)
    directory = Path(env["HOME"]) / ".local" / "state" / "claude-sessions"
    assert directory.stat().st_mode & 0o077 == 0


def test_a_linked_worktree_records_in_its_own_git_directory(repo, env, tmp_path):
    subprocess.run(["git", "-C", str(repo), "commit", "--quiet", "--allow-empty", "--message", "i"],
                   check=True, env={"PATH": "/usr/bin:/bin", "GIT_AUTHOR_NAME": "t",
                   "GIT_AUTHOR_EMAIL": "t@e", "GIT_COMMITTER_NAME": "t",
                   "GIT_COMMITTER_EMAIL": "t@e", "HOME": str(tmp_path)})  # fmt: skip
    wt = tmp_path / "wt"
    subprocess.run(
        ["git", "-C", str(repo), "worktree", "add", "--quiet", "--detach", str(wt)], check=True
    )
    hook("busy", {"session_id": "s1", "cwd": str(wt)}, env)
    assert list(sessions(repo / ".git" / "worktrees" / "wt")) == ["s1"]
    assert sessions(repo / ".git") == {}


def test_outside_a_repository_only_the_users_record_is_kept(tmp_path, env):
    result = hook("busy", {"session_id": "s1", "cwd": str(tmp_path)}, env)
    assert (result.returncode, result.stdout, result.stderr) == (0, "", "")
    assert user_records(env) == {"s1": {"pid": 4242, "state": "busy", "background": []}}


def test_a_record_that_cannot_be_written_does_not_stop_the_session(repo, env, tmp_path):
    (tmp_path / "file").write_text("")
    event = {"session_id": "s1", "cwd": str(repo)}
    result = hook("busy", event, env | {"XDG_STATE_HOME": str(tmp_path / "file")})
    assert (result.returncode, result.stdout, result.stderr) == (0, "", "")
    assert list(sessions(repo / ".git")) == ["s1"]


def test_input_that_is_not_an_event_is_ignored(repo):
    result = subprocess.run(
        [sys.executable, "-I", str(SCRIPT), "busy"], input="not json", capture_output=True,
        text=True,
    )  # fmt: skip
    assert result.returncode == 0
