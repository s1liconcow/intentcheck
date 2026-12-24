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

### Check changes against the requests

`--intent` asks Claude, for each change in the patch, which request in the session calls for it:

    pip install 'intentcheck[judge] @ git+https://github.com/s1liconcow/intentcheck'
    ant auth login   # or set ANTHROPIC_API_KEY, ant CLI: https://platform.claude.com/docs/en/cli-sdks-libraries/cli/quickstart
    intentcheck check SESSION.jsonl --repo CLONE --base main --head PR_HEAD_SHA --intent

- Requests are the user's messages, plans they approved, and their answers to the agent's questions. The agent's own
  text is shown to the model as explanation, never as a request.
- Each change is marked requested, supporting, unrequested or unclear. The report also lists things that were asked for
  and are not in the patch.
- A link must quote the user's words. The quote is looked up in the log, and a link whose quote is not there becomes
  "unclear". This rules out invented requests, not poor judgement: a real quote can still be a bad reason.
- The verdicts do not change the exit code. If the model can't be reached, the replay report is still printed and the
  exit code is 2.
- The requests, the patch and parts of the agent's text are sent to the Claude API. Common token formats are redacted
  first, which is not a guarantee. The default model, `claude-opus-5-6`, needs 30-day data retention; `--model` picks
  another. If the model declines a request, the API may answer with a fallback model.
- `--intent-prompt FILE` writes exactly what would be sent, without sending it. `--intent-answer FILE` uses verdicts
  from a file instead, in the format of `SCHEMA` in `intent.py`.

## How it works

1. `logs.py` turns either log format into prompts and ordered actions. Failed or denied actions are dropped.
2. `replay.py` checks out the base commit alone, so the PR's commits can't leak in, and applies each action.
   Edits come from the log. Shell commands are re-run, and the files they change are recorded.
3. `sandbox.py` runs those commands with no network, no host files and no environment variables, at the path the
   agent used.
4. `compare.py` diffs the rebuilt tree with the PR and attributes each added line to an action and a prompt.
5. `intent.py`, with `--intent`, has a model link each change to a request, and checks its quotes.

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
- When a log was cut short or its start was summarized, the original request may be missing, and changes made for it
  can't be linked.
- How often the model judges correctly has not been measured.
- Logs can contain secrets. Reports redact common token formats, which is not a guarantee.

## Tests

    python3 -m unittest    # the tests of the Claude call are skipped unless the `anthropic` package is installed

The logs in `tests/fixtures` were written by the real CLIs (Claude Code 2.1.357, Codex 0.180.0) driven by a
scripted model, then trimmed.
