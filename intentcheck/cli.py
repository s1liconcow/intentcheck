import argparse
import json
import os
import shutil
import sys
import tempfile
from pathlib import Path

from . import compare, logs, report
from .replay import Replayer, git


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(prog="intentcheck", description="Replay an agent session and compare it with a patch.")
    ap.add_argument("logs", nargs="+", type=Path, help="session .jsonl file(s) or a directory of them")
    ap.add_argument("--repo", type=Path, default=Path("."), help="local clone holding both commits")
    ap.add_argument("--base", required=True, help="commit the session started from, or a branch to take the merge base with")
    ap.add_argument("--head", required=True, help="last commit of the PR")
    ap.add_argument("--mount", help="path the agent's checkout had, if the log does not say")
    ap.add_argument("--no-shell", action="store_true", help="replay edits only")
    ap.add_argument("--timeout", type=int, default=120, help="seconds per command (default: 120)")
    ap.add_argument("--toolchain", action="append", default=[], metavar="DIR",
                    help="extra read-only directory for the sandbox, its bin/ goes on PATH (repeatable)")
    ap.add_argument("--json", type=Path, help="also write the full result here")
    ap.add_argument("--keep", type=Path, help="keep the rebuilt workspace in this new directory")
    ap.add_argument("-v", "--verbose", action="store_true")
    a = ap.parse_args(argv)

    if a.keep and a.keep.exists():
        ap.error(f"--keep: {a.keep} already exists")
    state = a.keep.resolve() if a.keep else Path(tempfile.mkdtemp(prefix="intentcheck-"))
    state.mkdir(parents=True, exist_ok=True)
    try:
        session = logs.load(a.logs)
        head = git("rev-parse", f"{a.head}^{{commit}}", cwd=a.repo).strip()
        base = git("merge-base", a.base, head, cwd=a.repo).strip()

        def progress(i, n, act):
            if a.verbose:
                print(f"[{i + 1}/{n}] {act.kind} {report.redact(report.one_line(act.command)) or act.id}", file=sys.stderr)

        paths = compare.pr_paths(a.repo, base, head)
        replay = Replayer(session, a.repo, base, state, a.mount, not a.no_shell, a.timeout, a.toolchain, paths).run(progress)
        result = report.build(session, replay, compare.compare(replay, a.repo, base, head), base, head)
    except (ValueError, RuntimeError, OSError) as e:
        print(f"intentcheck: {e}", file=sys.stderr)
        return 2
    finally:
        if not a.keep:
            shutil.rmtree(state, ignore_errors=True)
    if a.json:
        a.json.write_text(json.dumps(result, indent=1))
    print(report.markdown(result))
    return 0 if result["verdict"] == "reproduced" else 1


if __name__ == "__main__":
    sys.exit(main())
