import argparse
import json
import sys
import traceback
import urllib.error
import urllib.request
from pathlib import Path

from . import check, logs, record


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
    i.add_argument("--shared", action="store_true", help="write files to commit, so that teammates and cloud sessions record too")
    i.add_argument("--upload", action="store_true", help="save the session's log for the PR bot whenever the agent pushes")
    u = sub.add_parser("upload", help="save a session's log for the PR bot now, filed under the current branch")
    u.add_argument("log", type=Path, help="the session's .jsonl file")
    u.add_argument("--repo", type=Path, default=Path("."))
    for p in (i, u):
        p.add_argument("--store", default="origin", metavar="OWNER/REPO", help="repository to save logs in (default: the PR's own)")
        p.add_argument("--allow-public", action="store_true", help="save logs even if anyone may be able to read them")
    a = ap.parse_args(argv)
    try:
        if a.cmd == "check":
            return run_check(a)
        upload = a.cmd == "upload" or a.upload
        if upload and not a.allow_public:
            allowed(a.store, a.repo)
        if a.cmd == "upload":
            root = record.git(a.repo, "rev-parse", "--show-toplevel").decode().strip()
            branch = record.upload(root, a.store, logs.load([a.log]).id or a.log.stem, a.log)
            print(f"Saved to {branch}" if branch else "Nothing saved: check out the PR's branch first")
            return 0 if branch else 2
        print(f"Added the recording hook to {record.install(a.agent, a.repo, a.store if upload else None, a.shared)}")
        if a.agent == "codex":
            print("Codex runs it once you trust the project and approve the hook with /hooks.")
        return 0
    except (ValueError, RuntimeError, OSError) as e:
        print(f"intentcheck: {e}", file=sys.stderr)
        return 2
    except Exception:  # a crash must not look like drift, which is exit code 1
        traceback.print_exc()
        return 2


def run_check(a) -> int:
    o = check.Options(a.mount, not a.no_shell, a.timeout, a.toolchain, a.intent, a.model, a.effort, a.intent_prompt, a.intent_answer,
                      a.keep, a.verbose)
    result = check.run(a.logs, a.repo, a.base, a.head, a.recording, o)
    if a.json:
        a.json.write_text(json.dumps(result, indent=1))
    print(check.markdown(result))
    if "intent_error" in result:
        return 2
    return 1 if result["verdict"] == "drift" else 0


def allowed(store: str, repo: Path) -> None:
    """Session logs hold prompts and command output, so refuse to put them where anyone can read them."""
    url = record.git(repo, "remote", "get-url", "origin").decode().strip() if store == "origin" else record.store_url(store)
    if Path(url).exists():
        return
    private = is_private(url)
    if private:
        return
    raise ValueError(f"{url} " + ("is public" if private is False else "may be public, its visibility could not be checked")
                     + ", and anyone who can read it could read the session logs. Give --store OWNER/PRIVATE_REPO, or --allow-public")


def is_private(url: str) -> bool | None:
    if "github.com" not in url:
        return None
    request = urllib.request.Request(f"https://api.github.com/repos/{record.slug(url)}", headers={"User-Agent": "intentcheck"})
    try:
        with urllib.request.urlopen(request, timeout=15) as r:
            return json.load(r)["private"]
    except urllib.error.HTTPError as e:
        return True if e.code == 404 else None  # without credentials a private repository looks missing
    except (OSError, ValueError, KeyError):
        return None


if __name__ == "__main__":
    sys.exit(main())
