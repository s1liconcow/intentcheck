"""The PR bot: runs inside a GitHub Action, checks the pull request, and keeps one comment up to date."""

import base64
import json
import os
import sys
import tempfile
import time
import urllib.error
import urllib.request
from pathlib import Path

from . import check, record

MARKER = "<!-- intentcheck -->"
MAX_COMMENT = 60_000  # GitHub allows 65,536 characters


def main() -> int:
    env = os.environ
    event = json.loads(Path(env["GITHUB_EVENT_PATH"]).read_text())
    pr = event.get("pull_request")
    if not pr:
        print("::error::IntentCheck only runs on pull_request events")
        return 2
    strict = flag("STRICT")
    with tempfile.TemporaryDirectory(prefix="intentcheck-logs-") as tmp:
        try:
            sessions = wait_for_logs(pr, Path(tmp), float(env.get("INPUT_WAIT") or 60))
            result = run(pr, sessions, Path(env["GITHUB_WORKSPACE"])) if sessions else None
            text = check.markdown(result) if result else no_log(pr)
            code = 0 if result and result["verdict"] != "drift" and "intent_error" not in result else 1
        except (RuntimeError, ValueError, OSError) as e:
            result, code = None, 2
            text = f"## IntentCheck\n\nThe check could not run: {check.report.plain(str(e))}\n"
            print(f"::error::IntentCheck: {' '.join(str(e).split())}")
    commit = f"\n<sub>Checked commit {pr['head']['sha'][:9]}.</sub>\n"
    text += commit
    if env.get("GITHUB_STEP_SUMMARY"):
        with open(env["GITHUB_STEP_SUMMARY"], "a") as f:
            f.write(text + "\n")
    print(text)
    if result and len(text) > MAX_COMMENT:
        text = check.markdown(result, max_drift_lines=8) + commit
    if len(text) > MAX_COMMENT:
        text = text[:MAX_COMMENT].rsplit("\n", 1)[0] + "\n\nThe rest is in the job summary.\n" + commit
    # A PR without a log gets no comment of its own, or every hand-written PR would have one
    comment(event["repository"]["full_name"], pr["number"], text, create=bool(result) or code == 2)
    return code if strict or code == 2 else 0


def flag(name: str) -> bool:
    return os.environ.get(f"INPUT_{name}", "").lower() == "true"


# --- Logs ------------------------------------------------------------------


def wait_for_logs(pr: dict, tmp: Path, seconds: float) -> list[dict]:
    """The PR's sessions. The agent's hook may still be uploading while the first job starts."""
    deadline = time.monotonic() + seconds
    while True:
        sessions = fetch_logs(pr, tmp)
        if any(s["head"] == pr["head"]["sha"] for s in sessions) or time.monotonic() >= deadline:
            return sessions
        time.sleep(min(10, max(0.1, deadline - time.monotonic())))


def fetch_logs(pr: dict, tmp: Path) -> list[dict]:
    if not pr["head"]["repo"]:  # the fork was deleted
        return []
    source = pr["head"]["repo"]["full_name"]
    store = os.environ.get("INPUT_STORE") or "origin"
    token = os.environ.get("INPUT_STORE_TOKEN") or os.environ.get("INPUT_GITHUB_TOKEN")
    server = os.environ.get("GITHUB_SERVER_URL", "https://github.com")
    url = f"{server}/{source if store == 'origin' else store}"
    ref = "refs/heads/" + record.log_branch(store, source, pr["head"]["ref"])
    env = {}
    if token:  # in the environment, not on the command line, where other processes could read it
        basic = base64.b64encode(f"x-access-token:{token}".encode()).decode()
        env = {"GIT_CONFIG_COUNT": "1", "GIT_CONFIG_KEY_0": f"http.{server}/.extraheader", "GIT_CONFIG_VALUE_0": f"AUTHORIZATION: basic {basic}"}
    bare = tmp / "store.git"
    if not bare.exists():
        record.git(tmp, "init", "-q", "--bare", str(bare))
    if not record.git(bare, "ls-remote", url, ref, env=env).strip():
        return []
    record.git(bare, "fetch", "-q", "--no-tags", "--depth=1", url, f"+{ref}:refs/heads/logs", env=env)
    names = record.git(bare, "ls-tree", "--name-only", "logs").decode().splitlines()
    sessions = []
    for name in sorted(n for n in names if n.endswith(".json")):
        s = json.loads(record.git(bare, "show", f"logs:{name}"))
        stem = name.removesuffix(".json")
        for kind in ("log", "recording"):
            if f"{stem}.{kind}.gz" in names:
                s[kind] = tmp / f"{stem}.{kind}.jsonl"
                s[kind].write_bytes(unpack(record.git(bare, "show", f"logs:{stem}.{kind}.gz")))
        if "log" in s:
            sessions.append(s)
    return sessions


def unpack(data: bytes, limit: int = 1_000_000_000) -> bytes:
    import zlib

    d = zlib.decompressobj(wbits=31)
    out = d.decompress(data, limit)
    if d.unconsumed_tail:
        raise ValueError("a session log is over 1 GB")
    return out


# --- The check -------------------------------------------------------------


def run(pr: dict, sessions: list[dict], repo: Path) -> dict:
    env = os.environ
    root = sessions[0]["root"]
    for s in sessions[1:]:  # replay happens at one path, so sessions from other checkouts are moved there
        if s["root"] != root:
            for f in (s["log"], s.get("recording")):
                if f:
                    f.write_text(f.read_text().replace(s["root"], root))
    o = check.Options(mount=root, toolchains=env.get("INPUT_TOOLCHAIN", "").split(), intent=flag("INTENT"),
                      timeout=int(env.get("INPUT_TIMEOUT") or 120))
    if env.get("INPUT_MODEL"):
        o.model = env["INPUT_MODEL"]
    result = check.run([s["log"] for s in sessions], repo, pr["base"]["sha"], pr["head"]["sha"],
                       [s["recording"] for s in sessions if "recording" in s], o)
    if not any(s["head"] == pr["head"]["sha"] for s in sessions):
        result.setdefault("notes", []).append(
            f"No log was saved at the PR's last commit, {pr['head']['sha'][:9]}. If an agent made it, its last work may be missing here.")
    return result


def no_log(pr: dict) -> str:
    return (f"## IntentCheck\n\nThere is no agent log for `{pr['head']['ref'].replace('`', '')}`, so there was nothing to replay. "
            "If an agent wrote this, save its log with `intentcheck upload` and run this job again.\n")


# --- GitHub ----------------------------------------------------------------


def api(method: str, path: str, body: dict | None = None):
    request = urllib.request.Request(
        os.environ.get("GITHUB_API_URL", "https://api.github.com") + path, method=method,
        data=json.dumps(body).encode() if body else None,
        headers={"Authorization": f"Bearer {os.environ.get('INPUT_GITHUB_TOKEN', '')}", "Accept": "application/vnd.github+json",
                 "User-Agent": "intentcheck", "Content-Type": "application/json"})
    with urllib.request.urlopen(request, timeout=30) as r:
        return json.load(r)


def comment(repo: str, number: int, text: str, create: bool) -> None:
    body = {"body": f"{MARKER}\n{text}"}
    try:
        page, mine = 1, None
        while mine is None:
            rows = api("GET", f"/repos/{repo}/issues/{number}/comments?per_page=100&page={page}")
            mine = next((c for c in rows if c["body"].startswith(MARKER) and c["user"]["type"] == "Bot"), None)
            if len(rows) < 100:
                break
            page += 1
        if mine:
            api("PATCH", f"/repos/{repo}/issues/comments/{mine['id']}", body)
        elif create:
            api("POST", f"/repos/{repo}/issues/{number}/comments", body)
    except (urllib.error.URLError, OSError) as e:
        # A PR from a fork gets a read-only token. The report is in the job summary either way
        hint = " The job needs `pull-requests: write`." if getattr(e, "code", 0) == 403 else ""
        print(f"::warning::IntentCheck could not comment on the PR ({e}).{hint}")


if __name__ == "__main__":
    sys.exit(main())
