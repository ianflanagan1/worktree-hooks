# worktree-hooks

A Claude Code plugin that makes parallel worktrees safe to work in, when several sessions run side by side in worktrees of one repository.

| Hook | When | What |
|---|---|---|
| `SessionStart`, `UserPromptSubmit`, `Stop`, `SessionEnd` | as a session starts, takes a prompt, finishes its turn and ends | Records whether the session is busy, idle, or idle with work still running in the background, in the git directory of the worktree it's in. [repo-fix](../../cli/repo-tools) leaves a worktree alone while a session is busy there or has work in the background, so it never commits, rebases or merges under Claude's feet. Also records what's running for [claude-sessions](../../cli/claude-sessions) to show. |
| `PreToolUse` on `Bash` | before each shell command | Refuses a `git worktree remove` that would lose work: commits on no branch, which git doesn't check for, or, with `--force`, uncommitted changes. It's the check `stack-worktrees rm` makes, for a removal that skips it. |
| `PreToolUse` on the edit tools and `Bash`, `UserPromptSubmit` | before each edit and shell command, and on each prompt | Refuses an edit or a `git commit` in the main worktree of a repository on the [worktree pool](../../go/pool-worktrees), where work left behind stops other sessions from landing, and says to take a pool worktree. See [Main worktrees](#main-worktrees). Also refuses to switch a worktree [stack-worktrees](../../cli/stack-worktrees) made to another branch than the one it was made for. See [One branch, one worktree](#one-branch-one-worktree). |

Claude Code's own `ExitWorktree` already refuses to remove a worktree with uncommitted files or unmerged commits, so it needs no hook.

## Main worktrees

`guard_main_worktree.py` covers a repository with a `.config/pool-worktrees.toml` or `pool-worktrees.toml`. It leaves alone:

- linked worktrees: pool worktrees, and the ones [stack-worktrees](../../cli/stack-worktrees) makes;
- a repository with no commit yet, which can't have a pool worktree;
- files git ignores, and those in `.git`;
- the `/ianf-commit` skills, which only the user can start;
- a session the user has allowed.

To allow a session, send it a prompt with this on a line of its own. It lasts until the session's process ends, and a pasted or quoted line doesn't count:

```
allow-main-worktree
```

Every refusal is logged in `~/.local/state/worktree-hooks/refusals.jsonl` (under `$XDG_STATE_HOME` when that's set), with its time, session, tool and target. A few are normal. Many mean that the guidance isn't working, or that the hook stops work it should allow, so the hook tells the user at a session's third refusal, when it also tells Claude to stop, and at every fifth session refused within 7 days.

It reads shell commands for `git commit` only, so a command can still change files in a main worktree; the commit is then refused. It can't see a commit that a script makes, or one in a directory it can't work out, such as a variable set by a loop. A task that changes other repositories must use their pool worktrees itself, as php-preset-ianf-strict-2's `projects:update` does.

## One branch, one worktree

`stack-worktrees new <branch>` makes a worktree for one branch, and records the branch in the worktree's git directory. `guard_main_worktree.py` refuses a `git switch`, or a `git checkout` of a branch, that Claude runs there for any other branch: the containers' data belongs to the first one, and pool worktrees working for it can't land while no checkout has it. Switching back to the recorded branch, and restoring files with `git checkout`, are allowed. Only you can switch such a worktree, in your own terminal; `allow-main-worktree` doesn't change that.

## What's recorded

One file per session, `<git-dir>/claude-sessions/<session id>.json`, where `<git-dir>` is the worktree's own (`.git/worktrees/<name>/` for a linked worktree):

```json
{"pid": 4242, "state": "busy"}
```

`state` is one of:

| State | Meaning |
|---|---|
| `busy` | In the middle of a turn |
| `background` | Its turn has ended, but work it started in the background, such as a shell command or a subagent, is still running. Claude Code resumes it by itself when the work finishes, so treat it as busy |
| `idle` | Its turn has ended and nothing is running |

A second file, `~/.local/state/claude-sessions/<session id>.json` (under `$XDG_STATE_HOME` when that's set), holds the same with what's running, for every session, in a repository or not:

```json
{"pid": 4242, "state": "background", "background": [{"id": "b1", "type": "shell", "description": "Run the tests"}]}
```

What's running is the list Claude Code gives the `Stop` hook as `background_tasks`, without each command, which can hold a secret. Until the next `Stop` the last list from the same process stands.

`SessionStart` also fires when Claude Code compacts the conversation, often in the middle of a turn, so that one changes nothing.

The pid is Claude Code's own, from `CLAUDE_PID`, so a reader can ignore the file of a session that crashed without ending. A reader should also ignore the session it runs in, named by `CLAUDE_CODE_SESSION_ID`: repo-fix run by Claude would otherwise leave its own worktree alone.

Three limits: a turn you interrupt doesn't fire `Stop`, so the session stays busy, and what that turn started in the background isn't listed, until its next turn ends; a session that moves to another worktree mid-session leaves its record in the first until it ends; and background work that never ends, such as a dev server, keeps the session's state at `background`. All err on the side of leaving a worktree alone.

## Install

Point hooks in `~/.claude/settings.json` at the scripts in a clone, as `hooks/hooks.json` lists them, with `$HOME/projects/claude/worktree-hooks` for `${CLAUDE_PLUGIN_ROOT}`. Changes to the scripts then apply at once. Run `devbox install` in the clone and replace `python3` with `"$HOME/projects/claude/worktree-hooks/.devbox/nix/profile/default/bin/python3"`, so the hooks run on the devbox's Python 3.13 without `devbox run`'s startup time on every call.

Or install it as a plugin:

```
/plugin marketplace add ~/projects/claude/worktree-hooks
/plugin install worktree-hooks@worktree-hooks
```

Claude Code runs a cached copy, so after changing a hook bump `version` in `.claude-plugin/plugin.json`, then run `/plugin marketplace update worktree-hooks` and `/plugin update worktree-hooks@worktree-hooks`.

As a plugin, it needs `git` and a `python3` of 3.13 or later on `PATH`; the macOS system one is too old. The scripts use only the standard library and never stop a session: a failure records nothing.

## Development

```sh
devbox run -- task check   # ruff, then pytest
```

## License

MIT
