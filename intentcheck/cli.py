import argparse
import json
import shutil
import sys
import tempfile
import traceback
from pathlib import Path

from . import compare, intent, logs, record, report
from .replay import Replayer, git, load_recording


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(prog="intentcheck")
    sub = ap.add_subparsers(dest="cmd", required=True)
    c = sub.add_parser("check", help="replay a session and compare it with a patch")
    c.add_argument("logs", nargs="+", type=Path, help="session .jsonl file(s) or a directory of them")
    c.add_argument("--repo", type=Path, default=Path("."), help="local clone holding both commits")
    c.add_argument("--base", required=True, help="commit the session started from, or a branch to take the merge base with")
    c.add_argument("--head", required=True, help="last commit of the PR")
    c.add_argument("--recording", action="append", type=Path, default=[], metavar="FILE",
                   help="recording made by the hook (default: the one in --repo for this session, if any)")
    c.add_argument("--mount", help="path the agent's checkout had, if the log does not say")
    c.add_argument("--no-shell", action="store_true", help="do not re-run commands")
    c.add_argument("--timeout", type=int, default=120, help="seconds per command (default: 120)")
    c.add_argument("--toolchain", action="append", default=[], metavar="DIR",
                   help="extra read-only directory for the sandbox, its bin/ goes on PATH (repeatable)")
    c.add_argument("--intent", action="store_true", help="have Claude check each change against what the user asked for")
    c.add_argument("--model", default="claude-opus-5-6", help="model for --intent (default: %(default)s)")
    c.add_argument("--effort", default="medium", choices=["low", "medium", "high", "xhigh", "max"], help="effort for --intent")
    c.add_argument("--intent-prompt", type=Path, metavar="FILE", help="write what the model would be asked, and don't ask it")
    c.add_argument("--intent-answer", type=Path, metavar="FILE", help="use verdicts from this file, in the same JSON format")
    c.add_argument("--json", type=Path, help="also write the full result here")
    c.add_argument("--keep", type=Path, help="keep the rebuilt workspace in this new directory")
    c.add_argument("-v", "--verbose", action="store_true")
    i = sub.add_parser("install", help="record sessions in this checkout from now on")
    i.add_argument("agent", choices=["claude", "codex"])
    i.add_argument("--repo", type=Path, default=Path("."))
    a = ap.parse_args(argv)
    try:
        if a.cmd == "install":
            print(f"Added the recording hook to {record.install(a.agent, a.repo)}")
            if a.agent == "codex":
                print("Codex runs it once you trust the project and approve the hook with /hooks.")
            return 0
        return check(a)
    except (ValueError, RuntimeError, OSError) as e:
        print(f"intentcheck: {e}", file=sys.stderr)
        return 2
    except Exception:  # a crash must not look like drift, which is exit code 1
        traceback.print_exc()
        return 2


def check(a) -> int:
    if a.keep and a.keep.exists():
        raise ValueError(f"--keep: {a.keep} already exists")
    state = a.keep.resolve() if a.keep else Path(tempfile.mkdtemp(prefix="intentcheck-"))
    state.mkdir(parents=True, exist_ok=True)
    try:
        session = logs.load(a.logs)
        head = git("rev-parse", f"{a.head}^{{commit}}", cwd=a.repo).strip()
        base = git("merge-base", a.base, head, cwd=a.repo).strip()
        found = a.repo / git("rev-parse", "--git-common-dir", cwd=a.repo).strip() / "intentcheck" / f"{record.safe_name(session.id)}.jsonl"
        recordings = a.recording or ([found] if session.id and found.is_file() else [])
        recording = [row for f in recordings for row in load_recording(f)]
        session.warnings += [f"the recording has a gap: {r['detail']}" for r in recording if r["type"] == "error"]

        def progress(i, n, act):
            if a.verbose:
                print(f"[{i + 1}/{n}] {act.kind} {report.redact(report.one_line(act.command)) or act.id}", file=sys.stderr)

        replay = Replayer(session, a.repo, base, state, a.mount, not a.no_shell, a.timeout, a.toolchain,
                          compare.pr_paths(a.repo, base, head), recording).run(progress)
        files = compare.compare(replay, a.repo, base, head)
        result = report.build(session, replay, files, base, head)
        failed = None
        if a.intent or a.intent_prompt or a.intent_answer:
            case = intent.collect(session, replay, files, base, head)
            if a.intent_prompt:
                a.intent_prompt.write_text("\n\n=====\n\n".join([intent.SYSTEM] + [intent.prompt(case, b) for b in intent.batches(case)]))
            try:
                if a.intent_answer:
                    result["intent"] = intent.settle(case, [intent.read_answer(a.intent_answer.read_text())])
                    result["intent"]["judge"] = f"the file {a.intent_answer.name}"
                elif a.intent and not a.intent_prompt:
                    result["intent"] = intent.settle(case, intent.ask_claude(case, a.model, a.effort) if case["requests"] else [])
                    result["intent"]["judge"] = a.model
            except (ValueError, RuntimeError, OSError) as e:  # the replay is still worth reporting
                failed = e
    finally:
        if not a.keep:
            shutil.rmtree(state, ignore_errors=True)
    if a.json:
        a.json.write_text(json.dumps(result, indent=1))
    print(report.markdown(result))
    if "intent" in result:
        print(intent.markdown(result["intent"]))
    if failed:
        raise RuntimeError(f"the changes were not checked against the requests: {failed}")
    return 1 if result["verdict"] == "drift" else 0


if __name__ == "__main__":
    sys.exit(main())
