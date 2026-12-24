"""Hook for Claude Code and Codex: record which files each tool call really changed.

Runs before and after every call that can write files, with the hook's JSON on stdin. It appends to
<git dir>/intentcheck/<session>.jsonl and never touches the index, the objects or the refs of the repository.
It must not disturb the agent, so it always exits 0, and speaks up only when an upload failed.

With --upload STORE it also saves the session's log and recording to a branch of STORE whenever the agent pushes,
so that the PR bot can find them.

This file is run by path from the hook, and may be a copy inside another repository, so it imports nothing from
the package.
"""

import base64
import fcntl
import gzip
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
from datetime import datetime, timezone
from pathlib import Path

MAX_FILE = 5_000_000
MATCHER = "Bash|PowerShell|Edit|MultiEdit|Write|NotebookEdit|apply_patch|mcp__.*"
EVENTS = {"claude": ["PreToolUse", "PostToolUse", "PostToolUseFailure"], "codex": ["PreToolUse", "PostToolUse"]}


LOG_BRANCH = "intentcheck-logs/"
PUSH = re.compile(r"\bgit\b[^|;&\n]*\spush\b|\bgh\s+pr\s+create\b")
# Tokens with a known shape. Edits must stay exact to be replayable, so a looser pattern is only used on output
TOKEN = re.compile(r"\bsk-(?:(?:ant|proj|svcacct|admin)-[\w-]{16,}|[A-Za-z0-9]{32,})|\bgh[pousr]_\w{16,}|github_pat_\w{16,}|AKIA[0-9A-Z]{16}|xox[abprs]-[\w-]{10,}"
                   r"|eyJ[\w-]{10,}\.[\w-]{10,}\.[\w-]+|-----BEGIN [A-Z ]*PRIVATE KEY-----.*?-----END [A-Z ]*PRIVATE KEY-----", re.S)
ASSIGNED = re.compile(r"(?i)((?:token|secret|password|passwd|api_?key|authorization|bearer)[\"']?\s*[=: ]\s*[\"']?)[^\s\"'\\]{8,}")
OUTPUT_KEYS = {"stdout", "stderr", "output", "aggregated_output", "formatted_output"}


def git(root, *args, env=None, input=None) -> bytes:
    clean = {k: v for k, v in os.environ.items() if not k.startswith("GIT_")}
    r = subprocess.run(["git", *args], cwd=root, env={**clean, "GIT_TERMINAL_PROMPT": "0", **(env or {})}, input=input,
                       capture_output=True, timeout=25)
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


# --- Uploading -------------------------------------------------------------


def scrub(value, output=False):
    """Remove tokens from a log row or a recording row."""
    if isinstance(value, dict):
        if isinstance(value.get("content"), str) and "before" in value and "after" in value:  # a recorded file
            data = base64.b64decode(value["content"]).decode("utf-8", "surrogateescape")
            clean = TOKEN.sub("[redacted]", data)
            return value if clean == data else {**value, "content": base64.b64encode(clean.encode("utf-8", "surrogateescape")).decode()}
        output = output or value.get("type") == "tool_result"
        return {k: scrub(v, output or k in OUTPUT_KEYS) for k, v in value.items()}
    if isinstance(value, list):
        return [scrub(v, output) for v in value]
    if isinstance(value, str):
        value = TOKEN.sub("[redacted]", value)
        return ASSIGNED.sub(r"\1[redacted]", value) if output else value
    return value


def scrub_lines(files: list[Path]) -> bytes:
    out = []
    for f in files:
        for line in f.read_text(encoding="utf-8", errors="replace").splitlines():
            try:
                out.append(json.dumps(scrub(json.loads(line)), ensure_ascii=False))
            except ValueError:
                continue  # a line that is still being written
    return gzip.compress("\n".join(out + [""]).encode("utf-8", "replace"), mtime=0)


def slug(url: str) -> str:
    parts = url.rstrip("/").removesuffix(".git").replace(":", "/").split("/")
    return "/".join(parts[-2:])


def log_branch(store: str, repo_slug: str, branch: str) -> str:
    """Where the logs of a PR branch are kept. A store shared by several repositories keeps them apart."""
    return LOG_BRANCH + (branch if store == "origin" else f"{repo_slug}/{branch}")


def store_url(store: str) -> str:
    return f"https://github.com/{store}" if re.fullmatch(r"[\w.-]+/[\w.-]+", store) and not Path(store).exists() else store


def upload(root: str, store: str, session: str, transcript: Path) -> str | None:
    """Save a session's log and recording for the PR bot. Returns the branch, or None when there is nothing to do."""
    try:
        branch = git(root, "symbolic-ref", "--short", "HEAD").decode().strip()
    except RuntimeError:
        return None  # not on a branch, so there is no PR branch to file it under
    if branch in ("main", "master") or branch.startswith(LOG_BRANCH):
        return None
    common = Path(root, git(root, "rev-parse", "--git-common-dir").decode().rstrip("\n"))
    origin = git(root, "remote", "get-url", "--push", "origin").decode().strip()
    url = origin if store == "origin" else store_url(store)
    if Path(root, url).is_dir():
        url = str(Path(root, url).resolve())
    ref, name = "refs/heads/" + log_branch(store, slug(origin), branch), safe_name(session)
    parts = transcript.with_suffix("")
    files = {f"{name}.log.gz": scrub_lines([transcript] + (sorted(parts.rglob("*.jsonl")) if parts.is_dir() else []))}
    recording = common / "intentcheck" / f"{name}.jsonl"
    if recording.is_file():
        files[f"{name}.recording.gz"] = scrub_lines([recording])
    meta = {"session": session, "root": root, "branch": branch, "head": git(root, "rev-parse", "HEAD").decode().strip()}
    files[f"{name}.json"] = json.dumps(meta).encode()
    with tempfile.TemporaryDirectory(prefix="intentcheck-") as tmp:
        # In a repository of its own: a push from the user's would add a remote-tracking branch there
        git(tmp, "init", "-q", "--bare")
        for entry in git(root, "config", "--local", "--includes", "--null", "--list").decode().split("\0"):
            key, _, value = entry.partition("\n")
            if key.startswith(("credential.", "http.", "url.", "core.sshcommand")):
                git(tmp, "config", "--add", key, value)
        who = {f"GIT_{r}_{k}": v for r in ("AUTHOR", "COMMITTER") for k, v in (("NAME", "IntentCheck"), ("EMAIL", "intentcheck@localhost"))}
        for attempt in range(3):
            old = git(tmp, "ls-remote", url, ref).decode().split("\t")[0]
            if old:
                git(tmp, "fetch", "-q", "--no-tags", url, ref)
            git(tmp, "read-tree", *(["FETCH_HEAD"] if old else ["--empty"]))
            for path, data in files.items():
                blob = git(tmp, "hash-object", "-w", "--stdin", input=data).decode().strip()
                git(tmp, "update-index", "--add", "--cacheinfo", f"100644,{blob},{path}")
            # One commit without history, so that a deleted log is really gone
            commit = git(tmp, "commit-tree", git(tmp, "write-tree").decode().strip(), "-m", "Agent session logs", env=who).decode().strip()
            try:
                git(tmp, "push", "-q", "--no-verify", f"--force-with-lease={ref}:{old}", url, f"{commit}:{ref}")
                return ref.removeprefix("refs/heads/")
            except RuntimeError:  # another session may have saved its log at the same moment
                if attempt == 2:
                    raise
    return None


# --- Installing ------------------------------------------------------------


def install(agent: str, repo: Path, store: str | None = None, shared: bool = False) -> Path:
    """Add the hook to this checkout's agent settings, leaving other hooks alone.

    shared puts a copy of the hook and its settings where they can be committed, for teammates and cloud sessions.
    """
    import shlex

    folder = ".claude" if agent == "claude" else ".codex"
    path = repo / folder / ("hooks.json" if agent == "codex" else "settings.json" if shared else "settings.local.json")
    settings = json.loads(path.read_text()) if path.exists() else {}
    if shared:
        copy = repo / folder / "hooks" / "intentcheck.py"
        copy.parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(__file__, copy)
        root = '"$CLAUDE_PROJECT_DIR"' if agent == "claude" else '"$(git rev-parse --show-toplevel)"'
        command = f"python3 {root}/{folder}/hooks/intentcheck.py"
    else:
        command = shlex.join([sys.executable, str(Path(__file__).resolve())])
    ours = re.compile(re.escape(command) + r"( --upload \S+)?")
    command += f" --upload {shlex.quote(store)}" if store else ""
    for event in EVENTS[agent]:
        groups = settings.setdefault("hooks", {}).setdefault(event, [])
        for g in list(groups):  # replace what an earlier install wrote
            kept = [h for h in g.get("hooks", []) if not ours.fullmatch(h.get("command", ""))]
            if not kept and g.get("hooks"):
                groups.remove(g)
            elif kept:
                g["hooks"] = kept
        groups.append({"matcher": MATCHER, "hooks": [{"type": "command", "command": command, "timeout": 60}]})
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(settings, indent=2) + "\n")
    return path


def main() -> None:
    store = sys.argv[2] if sys.argv[1:2] == ["--upload"] and len(sys.argv) == 3 else None
    recorder = event = None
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
    try:
        command = (event.get("tool_input") or {}).get("command") if store else None
        if recorder and PUSH.search(" ".join(command) if isinstance(command, list) else command or ""):
            # Before the push, so that the bot finds the log, and after it for work done in the same command
            upload(recorder.root, store, event["session_id"], Path(event["transcript_path"]))
    except Exception as e:
        if event.get("hook_event_name") != "PreToolUse":
            print(json.dumps({"systemMessage": f"IntentCheck could not save this session's log: {e}"[:400]}))


if __name__ == "__main__":
    main()
