"""Rebuild a patch by replaying a session's actions on top of the base commit."""

import base64
import json
import os
import subprocess
from dataclasses import dataclass, field
from pathlib import Path, PurePosixPath

from .logs import Action, Session
from .patches import PatchError, apply_chunks, apply_unified
from .sandbox import Sandbox

# How a line in the rebuilt tree is backed, strongest first
TAG = "intentcheck:"  # marks our commits, so a base commit titled "edit ..." is not taken for one
EDIT = "edit"  # the full text is in the log
COMMAND = "command"  # produced by re-running a logged command
RECORDED = "recorded"  # a logged command's effect as the hook saw it; re-running did not give the same
SNAPSHOT = "snapshot"  # only seen in a file state the log recorded; no logged action produced it


@dataclass
class Step:
    id: str
    kind: str
    status: str  # applied | reproduced | recorded | differs | failed | skipped
    detail: str = ""
    prompt: int | None = None
    command: str = ""
    changed: list[str] = field(default_factory=list)
    recorded: list[str] = field(default_factory=list)  # files set from the recording, as the re-run got them wrong


@dataclass
class Replay:
    steps: list[Step]
    tree: str
    shadow: "Shadow"
    unlogged: list[dict]  # {path, step, detail}


def git(*args, cwd=None, env=None, check=True, text=True, input=None):
    r = subprocess.run(["git", *args], cwd=cwd, env={**os.environ, **(env or {})}, capture_output=True, input=input)
    if check and r.returncode:
        raise RuntimeError(f"git {' '.join(args[:3])} failed: {r.stderr.decode('utf-8', 'replace').strip()}")
    return r.stdout.decode("utf-8", "replace") if text else r.stdout


class Shadow:
    """Our own history of the workspace, one commit per action, out of the agent's reach.

    Objects come from the original repository, never from the workspace: a replayed command could plant
    forged objects there, and git does not check an object's hash when it reads it.
    """

    def __init__(self, gitdir: Path, work: Path, objects: Path, base: str):
        self.work = work
        git("init", "-q", "--bare", str(gitdir))
        (gitdir / "objects/info/alternates").write_text(f"{objects}\n")
        self.env = {
            "GIT_CONFIG_NOSYSTEM": "1", "GIT_DIR": str(gitdir), "GIT_WORK_TREE": str(work), "GIT_CONFIG_GLOBAL": "/dev/null",
            "GIT_AUTHOR_NAME": "x", "GIT_AUTHOR_EMAIL": "x", "GIT_COMMITTER_NAME": "x", "GIT_COMMITTER_EMAIL": "x",
        }
        self("config", "core.bare", "false")
        self.head = base
        self("read-tree", base)
        self.tree = self("rev-parse", f"{base}^{{tree}}").strip()

    def __call__(self, *args, **kw):
        return git(*args, cwd=self.work, env=self.env, **kw)

    def commit(self, label: str, force: list[str] = ()) -> list[str]:
        """Record the workspace; returns the paths that changed since the last call."""
        self("add", "-A", ".")
        present = [f for f in force if os.path.lexists(self.work / f)]
        if present:
            self("add", "-f", "--", *present)
        tree = self("write-tree").strip()
        if tree == self.tree:
            return []
        changed = [p for p in self("diff", "--name-only", "-z", "--no-renames", self.tree, tree).split("\0") if p]
        self.head = self("commit-tree", tree, "-p", self.head, "-m", label).strip()
        self.tree = tree
        return changed


def make_workspace(repo: Path, base: str, work: Path) -> None:
    """A clone holding only the base commit's history, so replay can't fetch the answer."""
    git("init", "-q", "-b", "main", str(work))
    git("fetch", "-q", "--no-tags", str(repo.resolve()), base, cwd=work)
    git("reset", "-q", "--hard", base, cwd=work)
    git("update-ref", "refs/remotes/origin/main", base, cwd=work)
    git("remote", "add", "origin", "https://replay.invalid/repo.git", cwd=work)


class Replayer:
    def __init__(self, session: Session, repo: Path, base: str, state: Path, mount: str | None = None,
                 shell: bool = True, timeout: int = 120, toolchains: list[str] = (), pr_paths: list[str] = (), recording: list[dict] = ()):
        self.s, self.pr_paths, self.recording = session, list(pr_paths), list(recording)
        root = mount or session.cwd
        if not root:
            raise ValueError("the log does not record the repository's path; pass --mount")
        self.mount = PurePosixPath(root)
        if str(self.mount) in ("/", "/usr", "/etc", "/proc", "/dev", "/bin", "/lib") or not self.mount.is_absolute():
            raise ValueError(f"unusable repository path in the log: {root}")
        self.work = state / "work"
        base = git("rev-parse", f"{base}^{{commit}}", cwd=repo).strip()
        make_workspace(repo, base, self.work)
        objects = repo / git("rev-parse", "--git-common-dir", cwd=repo).strip() / "objects"
        self.shadow = Shadow(state / "shadow.git", self.work, objects.resolve(), base)
        self.sandbox = Sandbox(self.work, str(self.mount), state, timeout, toolchains) if shell else None
        self.shell_cwd = str(self.mount)
        self.unlogged: list[dict] = []

    # -- paths ---------------------------------------------------------------

    def locate(self, path: str, cwd: str | None) -> Path | None:
        """Map a logged path to the workspace or the private /tmp; None if it is elsewhere."""
        p = PurePosixPath(os.path.normpath(PurePosixPath(cwd or self.mount) / path))
        for root, real in [(self.mount, self.work)] + ([(PurePosixPath("/tmp"), self.sandbox.tmp)] if self.sandbox else []):
            if p.is_relative_to(root):
                target = real / p.relative_to(root)
                # A replayed command may have planted a symlink; never write through one that leaves
                if target != real and not target.parent.resolve().is_relative_to(real.resolve()):
                    return None
                return target
        return None

    # -- actions -------------------------------------------------------------

    def run(self, progress=lambda *_: None) -> Replay:
        known = {a.id for a in self.s.actions}
        effects: dict[str, list[dict]] = {}
        loose = []  # recorded changes that belong to no logged action
        first = min((r["ts"] for r in self.recording if r["type"] == "start"), default="")
        for row in self.recording:
            running = [i for i in row.get("running", []) if i in known]
            if row["type"] == "effect" and row["id"] in known:
                effects.setdefault(row["id"], []).append(row)
            elif row["type"] == "between" and running:  # a background command's work, seen late
                loose.append((row["ts"], RECORDED, running[-1], row["files"], ""))
            elif row.get("files"):
                why = {"start": "changed before the session started and was not committed",
                       "between": "changed between two logged actions, not by the agent",
                       "effect": "changed by a tool call that is not in the log"}[row["type"]]
                loose.append((row["ts"] if row["ts"] != first else "", SNAPSHOT, row.get("next") or row.get("id") or "start",
                              row["files"], why))
        loose.sort(key=lambda x: x[0])

        steps = []
        for i, a in enumerate(self.s.actions):
            progress(i, len(self.s.actions), a)
            # A change found just before a call is stamped with that call's id, which orders it exactly
            while loose and (loose[0][2] == a.id or loose[0][0] <= a.ts):
                self.adopt_loose(*loose.pop(0))
            before = self.shadow.tree
            step = {"edit": self.edit, "shell": self.shell}.get(a.kind, self.unsupported)(a)
            step.prompt = a.prompt
            step.changed += self.shadow.commit(f"{TAG}{EDIT if a.kind == 'edit' else COMMAND} {a.id}", self.pr_paths)
            if a.id in effects:
                self.settle(step, before, effects[a.id])
            if a.note:
                step.detail = "; ".join(filter(None, [step.detail, a.note]))
            steps.append(step)
        for item in loose:
            self.adopt_loose(*item)
        return Replay(steps, self.shadow.tree, self.shadow, self.unlogged)

    # -- recordings ----------------------------------------------------------

    def settle(self, step: Step, before: str, rows: list[dict]) -> None:
        """Make the workspace match what the action did in the session."""
        recorded = {f["path"]: f for row in rows for f in row["files"]}
        if not any(row.get("running") for row in rows):
            for path in step.changed:
                if path not in recorded:  # the re-run changed a file that the original run did not
                    self.restore(path, before)
        self.adopt(recorded.values())
        fixed = self.shadow.commit(f"{TAG}{RECORDED} {step.id}", self.pr_paths)
        if fixed:
            step.status = "recorded"
            step.recorded = fixed
            step.changed = sorted({*step.changed, *fixed})

    def adopt_loose(self, _ts: str, kind: str, id_: str, files: list[dict], why: str) -> None:
        self.adopt(files)
        for path in self.shadow.commit(f"{TAG}{kind} {id_}", self.pr_paths):
            if kind == SNAPSHOT:
                self.unlogged.append({"path": path, "step": id_, "detail": why})

    def adopt(self, files) -> None:
        for f in files:
            target = self.inside(f["path"])
            if target is None or f.get("too_big") or f["mode"] == "160000":
                continue
            data = base64.b64decode(f["content"]) if "content" in f else None
            put(target, data, f["mode"])

    def restore(self, path: str, tree: str) -> None:
        target = self.inside(path)
        entry = self.shadow("ls-tree", tree, "--", path).split()
        if target is None:
            return
        put(target, self.shadow("cat-file", "blob", entry[2], text=False) if entry else None, entry[0] if entry else "")

    def inside(self, path: str) -> Path | None:
        """A recorded path in the workspace; recordings are untrusted, so .git and escapes are refused."""
        parts = PurePosixPath(path).parts
        if not parts or path.startswith("/") or ".." in parts or any(p.lower() == ".git" for p in parts):
            return None
        return self.locate(path, str(self.mount))

    def unsupported(self, a: Action) -> Step:
        return Step(a.id, a.kind, "skipped", "this tool can't be replayed")

    def edit(self, a: Action) -> Step:
        if not a.ok:
            return Step(a.id, "edit", "skipped", "the edit failed in the session too")
        problems, outside = [], []
        for op in a.ops:
            target = self.locate(op["path"], a.cwd)
            if target is None:
                outside.append(op["path"])
                continue
            try:
                self.apply(op, target, a)
            except (PatchError, OSError, UnicodeDecodeError) as e:
                problems.append(f"{self.rel(target)}: {e}")
        if problems:
            return Step(a.id, "edit", "failed", "; ".join(problems))
        if a.ops and len(outside) == len(a.ops):
            return Step(a.id, "edit", "skipped", f"outside the repository: {', '.join(outside)}")
        return Step(a.id, "edit", "applied")

    def rel(self, target: Path) -> str:
        return str(target.relative_to(self.work)) if target.is_relative_to(self.work) else str(target.name)

    def apply(self, op: dict, target: Path, a: Action) -> None:
        if target.is_symlink():
            raise PatchError("is a symlink")
        now = read(target) if target.exists() else None
        if "before" in op and op["before"] != now and not same_text(op["before"], now):
            # The agent saw a different file than we have. Something we did not reproduce changed it.
            # Adopt what the log recorded, but keep those lines marked as unexplained.
            write(target, op["before"], like=now)
            if target.is_relative_to(self.work):
                changed = self.shadow.commit(f"{TAG}{SNAPSHOT} {a.id}", self.pr_paths)
                if changed:
                    self.unlogged.append({"path": self.rel(target), "step": a.id,
                                          "detail": "changed between two logged actions by something that was not reproduced"})
            now = read(target) if target.exists() else None
        kind = op["op"]
        if kind == "write":
            write(target, op["content"], like=now)
            return
        if kind == "delete":
            target.unlink()
            return
        if kind == "replace" and not op["old"] and now is None:
            write(target, op["new"])
            return
        if now is None:
            raise PatchError("file does not exist at this point in the replay")
        crlf = "\r\n" in now
        text = now.replace("\r\n", "\n") if crlf else now
        if kind == "replace":
            n = text.count(op["old"])
            if n == 0:
                raise PatchError("the text to replace is not in the file")
            if n > 1 and not op["all"]:
                raise PatchError(f"the text to replace appears {n} times")
            old = op["old"]
            if not op["new"] and not old.endswith("\n") and old + "\n" in text:
                old += "\n"  # Claude Code drops the line too when an edit empties it
            text = text.replace(old, op["new"]) if op["all"] else text.replace(old, op["new"], 1)
        elif kind == "diff":
            text = apply_unified(text, op["diff"])
        else:
            text = apply_chunks(text, op["chunks"])
        dest = target
        if op.get("move_to"):
            dest = self.locate(op["move_to"], a.cwd)
            if dest is None:
                raise PatchError("moved outside the repository")
            target.unlink()
        write(dest, text, crlf=crlf)

    def shell(self, a: Action) -> Step:
        step = Step(a.id, "shell", "skipped", command=a.command)
        if not a.ok:
            return step
        if self.sandbox is None:
            step.detail = "commands are turned off"
            return step
        cwd = a.cwd or self.shell_cwd
        where = self.locate(cwd, None)
        if where is None or not where.is_dir():
            cwd = str(self.mount)
        # When the log has no directory per call, carry the shell's directory from one to the next
        marker = "/tmp/.intentcheck-cwd"
        wrapped = f"trap 'pwd > {marker}' EXIT\n{a.command}"
        r = self.sandbox.run(wrapped, cwd)
        real_marker = self.sandbox.tmp / ".intentcheck-cwd"
        if real_marker.is_file() and not real_marker.is_symlink():
            here = real_marker.read_text().strip()
            if here and self.locate(here, None):
                self.shell_cwd = here
            real_marker.unlink()
        if r.exit_code is None:
            step.status, step.detail = "failed", "timed out"
        elif a.background:
            step.status, step.detail = "differs", "ran in the background in the session"
        elif a.exit_code is not None and r.exit_code != a.exit_code:
            step.status = "differs"
            step.detail = f"exit code {r.exit_code}, was {a.exit_code}: {last_line(r.output)}"
        elif a.output is not None and normal(a.output) != normal(r.output):
            step.status, step.detail = "differs", "same exit code, different output"
        else:
            step.status = "reproduced"
        return step


def load_recording(path: Path) -> list[dict]:
    rows = [json.loads(l) for l in path.read_text().splitlines() if l.strip()]
    return [r for r in rows if r.get("type") in ("start", "between", "effect", "error")]


def put(p: Path, data: bytes | None, mode: str) -> None:
    if p.is_symlink() or p.is_file():
        p.unlink()
    if data is None or p.is_dir():
        return
    p.parent.mkdir(parents=True, exist_ok=True)
    if mode == "120000":
        os.symlink(data, p)
        return
    p.write_bytes(data)
    p.chmod(0o755 if mode == "100755" else 0o644)


def read(p: Path) -> str:
    return p.read_bytes().decode("utf-8")


def write(p: Path, text: str | None, like: str | None = None, crlf: bool = False) -> None:
    if text is None:
        p.unlink(missing_ok=True)
        return
    if (crlf or (like and "\r\n" in like)) and "\r\n" not in text:
        text = text.replace("\n", "\r\n")
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_bytes(text.encode("utf-8"))


def same_text(a: str | None, b: str | None) -> bool:
    return a is not None and b is not None and a.replace("\r\n", "\n") == b.replace("\r\n", "\n")


def normal(s: str) -> str:
    return "\n".join(l.rstrip() for l in s.strip().splitlines())


def last_line(s: str) -> str:
    lines = [l for l in s.strip().splitlines() if l.strip()]
    return lines[-1][:160] if lines else "no output"
