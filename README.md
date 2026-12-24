# IntentCheck

Replays a coding agent's session log on a PR's base commit and compares the result with the PR.
If they match, the logged actions produce the patch. If not, the report shows the lines the log does not explain.

It proves where a patch came from. It does not prove that the patch does what was asked, and it trusts the log:
someone who can edit the log can make a false one that replays cleanly.

## Use

Needs Linux, Python 3.11+, git and [bubblewrap](https://github.com/containers/bubblewrap).

    python3 -m intentcheck.cli SESSION.jsonl --repo CLONE --base main --head PR_HEAD_SHA

- Claude Code logs are in `~/.claude/projects/`, Codex logs in `~/.codex/sessions/`. Pass several files, or a
  directory, when one PR came from several sessions of the same agent.
- `--toolchain DIR` makes a toolchain visible to replayed commands, such as `~/.cargo/bin` and `~/.rustup`.
- `--no-shell` replays file edits only. `--json FILE` writes every step and line attribution.
- Exit code: 0 reproduced, 1 drift, 2 could not run.

## How it works

1. `logs.py` turns either log format into prompts and ordered actions. Failed or denied actions are dropped.
2. `replay.py` checks out the base commit alone, so the PR's commits can't leak in, and applies each action.
   Edits come from the log. Shell commands are re-run, and the files they change are recorded.
3. `sandbox.py` runs those commands with no network, no host files and no environment variables, at the path the
   agent used.
4. `compare.py` diffs the rebuilt tree with the PR and attributes each added line to an action and a prompt.

Claude Code logs often record a file as it was before an edit. When that differs from the replay, something
unlogged or unreproduced changed the file. Replay continues from the recorded version, and those lines are
reported, not counted as reproduced.

## Known gaps

- Commands that need the network fail, so generated files such as a new `Cargo.lock` show as drift.
- Different tool versions can give different output, for example from a formatter.
- MCP tools, notebook edits and input typed into a running command are not replayed.
- Logs can contain secrets. Reports redact common token formats, which is not a guarantee.

## Tests

    python3 -m unittest

The logs in `tests/fixtures` were written by the real CLIs (Claude Code 2.1.357, Codex 0.180.0) driven by a
scripted model, then trimmed.
