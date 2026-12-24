"""The whole check: replay the sessions, compare with the patch, and optionally judge intent."""

import re
import shutil
import sys
import tempfile
from dataclasses import dataclass, field, replace
from datetime import datetime, timezone
from pathlib import Path

from . import compare, intent, logs, record, report
from .replay import Replayer, git, load_recording

# Commands after which a checkout holds someone else's newer work, so what came before may belong to another PR
MOVED = re.compile(r"\bgit\b[^|;&\n]*\s(pull|merge|rebase|reset\s+--hard)\b|\bgit\b[^|;&\n]*\s(checkout|switch)\b[^|;&\n]*(\borigin/|\bmain\b|\bmaster\b|FETCH_HEAD)")


@dataclass
class Options:
    mount: str | None = None
    shell: bool = True
    timeout: int = 120
    toolchains: list[str] = field(default_factory=list)
    intent: bool = False
    model: str = "claude-opus-5-6"
    effort: str = "medium"
    intent_prompt: Path | None = None
    intent_answer: Path | None = None
    keep: Path | None = None
    verbose: bool = False


def run(paths: list[Path], repo: Path, base: str, head: str, recordings: list[Path] = (), o: Options = Options()) -> dict:
    """The report as a dict. If only the judging failed, the rest is there and "intent_error" says why."""
    if o.keep and o.keep.exists():
        raise ValueError(f"--keep: {o.keep} already exists")
    session = logs.load(paths)
    head = git("rev-parse", f"{head}^{{commit}}", cwd=repo).strip()
    base = git("merge-base", base, head, cwd=repo).strip()
    found = repo / git("rev-parse", "--git-common-dir", cwd=repo).strip() / "intentcheck" / f"{record.safe_name(session.id)}.jsonl"
    recordings = recordings or ([found] if session.id and found.is_file() else [])
    recording = [row for f in recordings for row in load_recording(f)]
    session.warnings += [f"the recording has a gap: {r['detail']}" for r in recording if r["type"] == "error"]
    states = []

    def attempt(session, recording):
        state = Path(tempfile.mkdtemp(prefix="intentcheck-"))
        states.append(state)

        def progress(i, n, act):
            if o.verbose:
                print(f"[{i + 1}/{n}] {act.kind} {report.redact(report.one_line(act.command)) or act.id}", file=sys.stderr)

        r = Replayer(session, repo, base, state, o.mount, o.shell, o.timeout, o.toolchains, compare.pr_paths(repo, base, head),
                     recording).run(progress)
        files = compare.compare(r, repo, base, head)
        return session, r, files, report.build(session, r, files, base, head)

    try:
        best = attempt(session, recording)
        cut = later_start(session, repo, base, head) if best[3]["verdict"] == "drift" else None
        if cut is not None:
            again = attempt(*from_action(session, recording, cut))
            score = lambda t: (t[3]["verdict"] != "drift", t[3]["lines"]["reproduced"] + t[3]["lines"]["recorded"])
            if score(again) > score(best):
                best = again
                command = report.one_line(session.actions[cut].command)
                best[3]["notes"] = [f"The replay starts after “{command}”. The {cut + 1} actions up to there were left out, "
                                    "because the patch is reproduced better without them."]
        session, replayed, files, result = best
        if o.keep:
            shutil.copytree(replayed.shadow.work, o.keep, symlinks=True)
        if o.intent or o.intent_prompt or o.intent_answer:
            case = intent.collect(session, replayed, files, base, head)
            if o.intent_prompt:
                o.intent_prompt.write_text("\n\n=====\n\n".join([intent.SYSTEM] + [intent.prompt(case, b) for b in intent.batches(case)]))
            try:
                if o.intent_answer:
                    result["intent"] = intent.settle(case, [intent.read_answer(o.intent_answer.read_text())])
                    result["intent"]["judge"] = f"the file {o.intent_answer.name}"
                elif o.intent and not o.intent_prompt:
                    result["intent"] = intent.settle(case, intent.ask_claude(case, o.model, o.effort) if case["requests"] else [])
                    result["intent"]["judge"] = o.model
            except (ValueError, RuntimeError, OSError) as e:  # the replay is still worth reporting
                result["intent_error"] = f"the changes were not checked against the requests: {e}"
        return result
    finally:
        for state in states:
            shutil.rmtree(state, ignore_errors=True)


def markdown(result: dict, max_drift_lines: int = 60) -> str:
    out = report.markdown(result, max_drift_lines)
    if "intent" in result:
        out += "\n" + intent.markdown(result["intent"])
    if "intent_error" in result:
        out += "\n" + report.plain(result["intent_error"]) + "\n"
    return out


def later_start(session: logs.Session, repo: Path, base: str, head: str) -> int | None:
    """The last action before the patch's first commit that moved the checkout to newer work, if there is one.

    One session can work on several PRs. The edits for an earlier one are already in the base commit.
    """
    dates = git("log", "--format=%at", f"{base}..{head}", cwd=repo).split()
    if not dates:
        return None
    first = datetime.fromtimestamp(min(map(int, dates)) + 1, timezone.utc).strftime("%Y-%m-%dT%H:%M:%S")
    moves = [i for i, a in enumerate(session.actions) if a.kind == "shell" and a.ok and a.ts[:19] <= first and MOVED.search(a.command)]
    return moves[-1] if moves and moves[-1] + 1 < len(session.actions) else None


def from_action(session: logs.Session, recording: list[dict], cut: int) -> tuple[logs.Session, list[dict]]:
    dropped = {a.id for a in session.actions[: cut + 1]}
    since = session.actions[cut].ts
    rows = [r for r in recording if r["type"] != "start" and r["ts"] >= since and r.get("id") not in dropped and r.get("next") not in dropped]
    return replace(session, actions=session.actions[cut + 1:]), rows
