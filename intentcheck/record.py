"""Hook for Claude Code and Codex: record which files each tool call really changed.

Runs before and after every call that can write files, with the hook's JSON on stdin. It appends to
<git dir>/intentcheck/<session>.jsonl and never touches the index, the objects or the refs of the repository.
It must not disturb the agent, so it prints nothing and always exits 0.

This file is run by path from the hook, so it imports nothing from the package.
"""

import base64
import fcntl
import json
import os
import re
import shutil
import subprocess
import sys
from datetime import datetime, timezone
from pathlib import Path

MAX_FILE = 5_000_000
MATCHER = "Bash|PowerShell|Edit|MultiEdit|Write|NotebookEdit|apply_patch|mcp__.*"
EVENTS = {"claude": ["PreToolUse", "PostToolUse", "PostToolUseFailure"], "codex": ["PreToolUse", "PostToolUse"]}


def git(root, *args, env=None) -> bytes:
    clean = {k: v for k, v in os.environ.items() if not k.startswith("GIT_")}
    r = subprocess.run(["git", *args], cwd=root, env={**clean, **(env or {})}, capture_output=True, timeout=25)
    if r.returncode:
        raise RuntimeError(f"git {args[0]}: {r.stderr.decode('utf-8', 'replace').strip()[:300]}")
    return r.stdout


def find_root(event: dict) -> str:
    """The repository the session works in, even while the agent's shell is somewhere else."""
    cache = Path(os.environ.get("XDG_CACHE_HOME") or Path.home() / ".cache") / "intentcheck"
    pointer = cache / safe_name(event["session_id"])
    if pointer.is_file():
        return pointer.read_text()
    root = git(os.environ.get("CLAUDE_PROJECT_DIR") or event["cwd"], "rev-parse", "--show-toplevel").decode().rstrip("\n")
    cache.mkdir(parents=True, exist_ok=True)
    pointer.write_text(root)
    return root


def safe_name(session: str) -> str:
    return re.sub(r"[^\w-]", "_", session)[:100]


class Recorder:
    def __init__(self, event: dict):
        self.event = event
        self.root = find_root(event)
        common = Path(self.root, git(self.root, "rev-parse", "--git-common-dir").decode().rstrip("\n"))
        self.log = common / "intentcheck" / f"{safe_name(event['session_id'])}.jsonl"
        self.state_dir = self.log.with_suffix("")
        (self.state_dir / "objects").mkdir(parents=True, exist_ok=True)
        self.env = {
            "GIT_INDEX_FILE": str(self.state_dir / "index"),
            "GIT_OBJECT_DIRECTORY": str(self.state_dir / "objects"),
            "GIT_ALTERNATE_OBJECT_DIRECTORIES": str(common / "objects"),
        }

    def __call__(self) -> None:
        with open(self.state_dir / "lock", "w") as lock:
            fcntl.flock(lock, fcntl.LOCK_EX)
            state_file = self.state_dir / "state.json"
            state = json.loads(state_file.read_text()) if state_file.exists() else self.start()
            # Codex runs a patch inside a shell call as a call of its own; the log only has the outer one
            id_ = self.event.get("parent_tool_use_id") or self.event["tool_use_id"]
            tree = self.snapshot()
            files = self.changes(state["tree"], tree)
            if self.event["hook_event_name"] == "PreToolUse":
                if files:
                    # With another call still running, the change is most likely that call's
                    self.write("between", files=files, next=id_, running=state["open"])
                state["open"] = [i for i in state["open"] if i != id_] + [id_]
            else:
                others = [i for i in state["open"] if i != id_]
                self.write("effect", files=files, id=id_, tool=self.event.get("tool_name"), running=others)
                state["open"] = others
            state["tree"] = tree
            tmp = state_file.with_suffix(".tmp")
            tmp.write_text(json.dumps(state))
            tmp.replace(state_file)

    def start(self) -> dict:
        index = Path(self.root, git(self.root, "rev-parse", "--git-path", "index").decode().rstrip("\n"))
        if index.exists():
            shutil.copyfile(index, self.state_dir / "index")  # keeps git's stat cache, so big repositories stay fast
        head = git(self.root, "rev-parse", "HEAD").decode().strip()
        tree = self.snapshot()
        self.write("start", root=self.root, head=head, files=self.changes(head, tree))
        return {"tree": tree, "open": []}

    def snapshot(self) -> str:
        git(self.root, "add", "-A", ".", env=self.env)
        return git(self.root, "write-tree", env=self.env).decode().strip()

    def changes(self, a: str, b: str) -> list[dict]:
        if a == b:
            return []
        out = git(self.root, "diff-tree", "-r", "-z", "--raw", "--no-abbrev", "--no-renames", a, b, env=self.env).split(b"\0")
        files = []
        for meta, path in zip(out[::2], out[1::2]):
            _, mode, old, new, status = meta.decode().lstrip(":").split()
            f = {"path": path.decode("utf-8", "surrogateescape"), "mode": mode, "before": old, "after": new}
            if status != "D" and mode != "160000":
                if int(git(self.root, "cat-file", "-s", new, env=self.env)) > MAX_FILE:
                    f["too_big"] = True
                else:
                    f["content"] = base64.b64encode(git(self.root, "cat-file", "blob", new, env=self.env)).decode()
            files.append(f)
        return files

    def write(self, type_: str, **row) -> None:
        now = datetime.now(timezone.utc).isoformat(timespec="milliseconds").replace("+00:00", "Z")
        with open(self.log, "a") as f:
            f.write(json.dumps({"type": type_, "ts": now, **row}) + "\n")


def install(agent: str, repo: Path) -> Path:
    """Add the hook to this checkout's agent settings, leaving other hooks alone."""
    path = repo / (".claude/settings.local.json" if agent == "claude" else ".codex/hooks.json")
    settings = json.loads(path.read_text()) if path.exists() else {}
    import shlex

    command = shlex.join([sys.executable, str(Path(__file__).resolve())])
    for event in EVENTS[agent]:
        groups = settings.setdefault("hooks", {}).setdefault(event, [])
        if not any(h.get("command") == command for g in groups for h in g.get("hooks", [])):
            groups.append({"matcher": MATCHER, "hooks": [{"type": "command", "command": command, "timeout": 60}]})
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(settings, indent=2) + "\n")
    return path


def main() -> None:
    recorder = None
    try:
        event = json.load(sys.stdin)
        recorder = Recorder(event)
        recorder()
    except Exception as e:  # a broken recording must never break the session
        try:
            if recorder:
                recorder.write("error", detail=f"{type(e).__name__}: {e}"[:500])
        except Exception:
            pass


if __name__ == "__main__":
    main()
