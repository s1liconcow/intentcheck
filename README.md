# IntentCheck

Replays a coding agent's session log on a PR's base commit and compares the result with the PR.
If they match, the logged actions produce the patch. If not, the report shows the lines the log does not explain.

It proves where a patch came from. It does not prove that the patch does what was asked, and it trusts the log:
someone who can edit the log can make a false one that replays cleanly.

## Use

Needs Linux, Python 3.11+, git and [bubblewrap](https://github.com/containers/bubblewrap).

    python3 -m intentcheck.cli check SESSION.jsonl --repo CLONE --base main --head PR_HEAD_SHA

- Claude Code logs are in `~/.claude/projects/`, Codex logs in `~/.codex/sessions/`. Pass several files, or a
  directory, when one PR came from several sessions of the same agent.
- `--toolchain DIR` makes a toolchain visible to replayed commands, such as `~/.cargo/bin` and `~/.rustup`.
- `--no-shell` replays file edits only. `--json FILE` writes every step and line attribution.
- Exit code: 0 the patch matches, 1 drift, 2 could not run.

### Record sessions

Some commands can't be reproduced later, such as a download or anything that uses the time. Install a hook so that
their results are recorded while the agent works:

    python3 -m intentcheck.cli install claude --repo CHECKOUT    # or codex

It adds the hook to `.claude/settings.local.json` or `.codex/hooks.json`. Codex runs it only in a trusted project,
after you approve it with `/hooks`. The recording goes to `.git/intentcheck/SESSION_ID.jsonl`, which git never commits
or pushes. `check` uses it when it is in `--repo`; otherwise pass `--recording FILE`.

The hook compares the files before and after each tool call, so it also catches changes made between calls, such as a
hand edit, and work that was uncommitted when the session began. Files ignored by git are not recorded. The recording
holds the full text of changed files, so treat it like the code itself.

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

With a recording, each action is still re-run first. Where the result differs, the recorded files are used and those
lines are counted apart, as "recorded" and not as "reproduced".

## Known gaps

- Without a recording, commands that need the network fail, so files such as a new `Cargo.lock` show as drift. So does
  a formatter of another version, and anything done by MCP tools or notebook edits.
- A recording is only as trustworthy as the machine it was made on.
- Files over 5 MB are not recorded. When several commands run at once, a change can be credited to the wrong one.
- Network responses, environment variables and tool versions are not recorded, only the files that result.
- Logs can contain secrets. Reports redact common token formats, which is not a guarantee.

## Tests

    python3 -m unittest

The logs in `tests/fixtures` were written by the real CLIs (Claude Code 2.1.357, Codex 0.180.0) driven by a
scripted model, then trimmed.
