"""Run logged shell commands with no network, no host files and no credentials."""

import os
import shutil
import signal
import subprocess
from dataclasses import dataclass
from pathlib import Path

SYSTEM = ["/usr", "/bin", "/sbin", "/lib", "/lib32", "/lib64"]
ETC = ["passwd", "group", "ssl", "alternatives", "ld.so.cache", "ld.so.conf", "ld.so.conf.d", "localtime", "mime.types"]


@dataclass
class Result:
    exit_code: int | None  # None = timed out
    output: str


class Sandbox:
    """The workspace is mounted at the path the agent used, so absolute paths still work.

    /tmp and the home directory are private to the replay and persist between commands,
    because agents often write a script to /tmp in one call and run it in the next.
    """

    def __init__(self, workspace: Path, mount: str, state: Path, timeout: int = 120, toolchains: list[str] = ()):
        if not shutil.which("bwrap"):
            raise RuntimeError("bubblewrap (bwrap) is needed to run logged commands; install it or pass --no-shell")
        self.workspace, self.mount, self.timeout = workspace, mount, timeout
        self.tmp, self.home = state / "tmp", state / "home"
        for d in (self.tmp, self.home):
            d.mkdir(parents=True, exist_ok=True)
        self.toolchains = [t for t in toolchains if Path(t).exists()]

    def run(self, command: str, cwd: str) -> Result:
        args = ["bwrap", "--unshare-all", "--die-with-parent", "--new-session", "--clearenv"]
        for p in SYSTEM:
            if os.path.islink(p):
                args += ["--symlink", os.readlink(p), p]
            elif os.path.exists(p):
                args += ["--ro-bind", p, p]
        for name in ETC:
            args += ["--ro-bind-try", f"/etc/{name}", f"/etc/{name}"]
        args += ["--proc", "/proc", "--dev", "/dev", "--bind", str(self.tmp), "/tmp", "--bind", str(self.home), "/home/agent"]
        path = ["/usr/local/sbin", "/usr/local/bin", "/usr/sbin", "/usr/bin", "/sbin", "/bin"]
        for t in self.toolchains:
            args += ["--ro-bind", t, t]
            path.insert(0, t if Path(t).name == "bin" else f"{t}/bin")
        # Last, so that a workspace under /tmp or /home is not hidden by the mounts above
        args += ["--bind", str(self.workspace), self.mount]
        env = {"HOME": "/home/agent", "PATH": ":".join(path), "LANG": "C.UTF-8", "TERM": "dumb", "USER": "agent",
               "GIT_AUTHOR_NAME": "replay", "GIT_AUTHOR_EMAIL": "replay@localhost",
               "GIT_COMMITTER_NAME": "replay", "GIT_COMMITTER_EMAIL": "replay@localhost",
               "GIT_EDITOR": "true", "GIT_TERMINAL_PROMPT": "0", "PIP_NO_INPUT": "1", "CARGO_NET_OFFLINE": "true",
               "PYTHONDONTWRITEBYTECODE": "1"}
        for t in self.toolchains:
            if Path(t).name == ".rustup":
                env["RUSTUP_HOME"] = t
        for k, v in env.items():
            args += ["--setenv", k, v]
        args += ["--chdir", cwd, "/bin/bash", "-c", command]
        proc = subprocess.Popen(args, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                                start_new_session=True)
        try:
            out, _ = proc.communicate(timeout=self.timeout)
            return Result(proc.returncode, out.decode("utf-8", "replace"))
        except subprocess.TimeoutExpired:
            os.killpg(proc.pid, signal.SIGKILL)  # the pid namespace dies with it
            out, _ = proc.communicate()
            return Result(None, out.decode("utf-8", "replace"))
