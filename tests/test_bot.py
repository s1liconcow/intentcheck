import contextlib
import gzip
import http.server
import io
import json
import os
import subprocess
import sys
import threading
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).parent))
from intentcheck import bot, cli, logs, record
from test_intentcheck import FIX, FIXED, Case


class FakeGitHub:
    """The comment API of one pull request."""

    def __init__(self, status=200):
        self.comments, self.calls = [], []
        fake = self

        class Handler(http.server.BaseHTTPRequestHandler):
            def log_message(self, *_):
                pass

            def reply(self, body):
                self.send_response(status)
                self.end_headers()
                self.wfile.write(json.dumps(body).encode())

            def do_GET(self):
                page = int(self.path.rsplit("=", 1)[1])
                self.reply(fake.comments[(page - 1) * 100: page * 100])

            def do_POST(self):
                fake.calls.append(self.command)
                body = json.loads(self.rfile.read(int(self.headers["content-length"])))["body"]
                if status == 200 and self.command == "POST":
                    fake.comments.append({"id": len(fake.comments), "body": body, "user": {"type": "Bot"}})
                elif status == 200:
                    fake.comments[int(self.path.rsplit("/", 1)[1])]["body"] = body
                self.reply({})

            do_PATCH = do_POST

        self.server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        threading.Thread(target=self.server.serve_forever, daemon=True).start()
        self.url = f"http://127.0.0.1:{self.server.server_port}"


class BotCase(Case):
    def setUp(self):
        super().setUp()
        self.hub = self.dir / "hub"
        subprocess.run(["git", "init", "-q", "--bare", self.hub / "o/r"], check=True)
        self.git("remote", "add", "origin", str(self.hub / "o/r"))
        self.git("push", "-q", "origin", "main")
        self.git("checkout", "-qb", "fix/add")
        patch = mock.patch.dict(os.environ, {"XDG_CACHE_HOME": str(self.dir / "cache")})
        patch.start()
        self.addCleanup(patch.stop)
        self.rows, self.n = [], 0
        self.say("Fix add")

    def log(self, session="s1"):
        return self.dir / f"{session}.jsonl"

    def write_log(self, session="s1"):
        self.log(session).write_text("".join(json.dumps(r) + "\n" for r in self.rows))

    def ts(self):
        self.n += 1
        return f"2020-01-01T00:{self.n // 60:02}:{self.n % 60:02}.000Z"

    def say(self, text):
        self.rows.append({"type": "user", "sessionId": "s1", "cwd": str(self.repo), "timestamp": self.ts(), "message": {"content": text}})

    def call(self, name, inp, act=lambda: None, session="s1", store=None):
        """One tool call of the agent, with the hook before and after it."""
        id_ = f"t{self.n}"
        self.rows.append({"type": "assistant", "sessionId": session, "cwd": str(self.repo), "timestamp": self.ts(),
                          "message": {"content": [{"type": "tool_use", "id": id_, "name": name, "input": inp}]}})
        out = io.StringIO()

        def hook(event):
            self.write_log(session)
            data = {"session_id": session, "cwd": str(self.repo), "tool_name": name, "tool_use_id": id_, "tool_input": inp,
                    "transcript_path": str(self.log(session)), "hook_event_name": event}
            with (mock.patch("sys.stdin", io.StringIO(json.dumps(data))), contextlib.redirect_stdout(out),
                  mock.patch("sys.argv", ["record.py", *(["--upload", store] if store else [])])):
                record.main()

        hook("PreToolUse")
        act()
        self.rows.append({"type": "user", "sessionId": session, "timestamp": self.ts(), "toolUseResult": {"stdout": ""},
                          "message": {"content": [{"type": "tool_result", "tool_use_id": id_, "content": ""}]}})
        hook("PostToolUse")
        return out.getvalue()

    def edit(self, old, new, path="calc.py", **kw):
        p = self.repo / path
        self.call("Edit", {"file_path": str(p), "old_string": old, "new_string": new},
                  lambda: p.write_text(p.read_text().replace(old, new)), **kw)

    def push(self, store="origin", session="s1"):
        self.git("add", "-A")
        self.git("commit", "-qm", "work")
        return self.call("Bash", {"command": "git push -u origin HEAD"}, lambda: self.git("push", "-q", "origin", "HEAD"), session, store)

    def bot(self, hub, **inputs):
        head = self.git("rev-parse", "HEAD")
        event = {"repository": {"full_name": "o/r"}, "pull_request": {
            "number": 7, "base": {"sha": self.git("rev-parse", "main")},
            "head": {"sha": head, "ref": self.git("branch", "--show-current"), "repo": {"full_name": "o/r"}}}}
        (self.dir / "event.json").write_text(json.dumps(event))
        env = {"GITHUB_EVENT_PATH": str(self.dir / "event.json"), "GITHUB_WORKSPACE": str(self.repo), "GITHUB_API_URL": hub.url,
               "GITHUB_SERVER_URL": f"file://{self.hub}", "GITHUB_STEP_SUMMARY": str(self.dir / "summary.md"), "INPUT_GITHUB_TOKEN": "t",
               "INPUT_WAIT": "0.1", "NO_PROXY": "127.0.0.1", "no_proxy": "127.0.0.1"} | {f"INPUT_{k.upper()}": v for k, v in inputs.items()}
        out = io.StringIO()
        with mock.patch.dict(os.environ, env), contextlib.redirect_stdout(out):
            code = bot.main()
        self.addCleanup(hub.server.server_close)
        return code, out.getvalue()


class Bot(BotCase):
    def test_from_the_agents_push_to_one_comment(self):
        hub = FakeGitHub()
        self.edit("a - b", "a + b")
        self.assertEqual(self.push(), "")
        self.assertNotIn("intentcheck", self.git("for-each-ref"))
        self.assertEqual(self.git("status", "--porcelain"), "")
        code, _ = self.bot(hub, strict="true")
        self.assertEqual((code, len(hub.comments)), (0, 1))
        self.assertIn("**Reproduced.**", hub.comments[0]["body"])
        self.assertIn(self.git("rev-parse", "--short=9", "HEAD"), hub.comments[0]["body"])
        self.assertNotIn("No log was saved", hub.comments[0]["body"])

        (self.repo / "README.md").write_text("# by hand\n")
        self.git("commit", "-qam", "by hand")
        code, _ = self.bot(hub)
        self.assertEqual((code, len(hub.comments), hub.calls), (0, 1, ["POST", "PATCH"]))
        self.assertIn("**Drift found.**", hub.comments[0]["body"])
        self.assertIn("No log was saved", hub.comments[0]["body"])
        self.assertEqual(self.bot(hub, strict="true")[0], 1)
        self.assertIn("Drift found", (self.dir / "summary.md").read_text())

    def test_no_log_means_no_comment(self):
        hub = FakeGitHub()
        self.commit({"calc.py": FIXED})
        code, out = self.bot(hub)
        self.assertEqual((code, hub.comments), (0, []))
        self.assertIn("no agent log", out)
        self.assertEqual(self.bot(hub, strict="true")[0], 1)

    def test_a_read_only_token_still_gives_a_report(self):
        self.edit("a - b", "a + b")
        self.push()
        code, out = self.bot(FakeGitHub(status=403))
        self.assertEqual(code, 0)
        self.assertIn("::warning::", out)
        self.assertIn("**Reproduced.**", out)

    def test_long_reports_fit_in_a_comment(self):
        hub = FakeGitHub()
        self.edit("a - b", "a + b")
        self.push()
        self.commit({f"{'d' * 90}{i}.txt": "x\n" * 80 for i in range(12)})
        with mock.patch.object(bot, "MAX_COMMENT", 3000):
            self.bot(hub)
        self.assertLess(len(hub.comments[0]["body"]), 3100)
        self.assertIn("The rest is in the job summary", hub.comments[0]["body"])

    def test_two_sessions_from_different_checkouts(self):
        hub = FakeGitHub()
        self.edit("a - b", "a + b")
        self.push()
        elsewhere = self.dir / "other"
        subprocess.run(["git", "clone", "-q", self.hub / "o/r", elsewhere, "-b", "fix/add"], check=True)
        self.repo, self.rows = elsewhere, []
        self.git("branch", "main", "origin/main")
        self.edit("# calc", "# calculator", "README.md", session="s2")
        self.push(session="s2")
        code, out = self.bot(hub, strict="true")
        self.assertIn("**Reproduced.**", out)
        self.assertEqual(code, 0)

    def test_an_earlier_pr_in_the_same_session(self):
        hub = FakeGitHub()
        self.call("Bash", {"command": "echo one >> README.md"}, lambda: (self.repo / "README.md").write_text("# calc\none\n"))
        self.push()

        def merge():
            self.git("checkout", "-q", "main")
            self.git("merge", "-q", "--squash", "fix/add")
            self.git("commit", "-qm", "squashed")
            self.git("push", "-q", "origin", "main")
        merge()
        self.call("Bash", {"command": "git checkout main && git pull"}, lambda: None)
        self.git("checkout", "-qb", "second")
        self.call("Bash", {"command": "echo two >> README.md"}, lambda: (self.repo / "README.md").write_text("# calc\none\ntwo\n"))
        self.push()
        common = self.repo / ".git/intentcheck"
        for f in common.glob("*.jsonl"):
            f.unlink()  # the hard case: no recording to correct the first PR's command
        record.git(self.hub / "o/r", "update-ref", "-d", "refs/heads/intentcheck-logs/second")
        record.upload(str(self.repo), "origin", "s1", self.log())
        code, out = self.bot(hub, strict="true")
        self.assertIn("The replay starts after “git checkout main && git pull”", out)
        self.assertEqual(code, 0)


class Upload(BotCase):
    def stored(self, branch="intentcheck-logs/fix/add"):
        bare = self.hub / "o/r"
        names = record.git(bare, "ls-tree", "--name-only", branch).decode().split()
        return {n: record.git(bare, "show", f"{branch}:{n}") for n in names}

    def test_tokens_are_removed(self):
        key = "ghp_" + "a1" * 18
        (self.repo / ".env").write_text(f"K={key}\n")
        self.rows.append({"type": "user", "timestamp": self.ts(), "message": {"content": [
            {"type": "tool_result", "tool_use_id": "x", "content": f"API_TOKEN=hunter2hunter2 {key}"}]}})
        self.edit("a - b", f"a + b  # password = os.environ['LONG_NAME'] {key}")
        self.push()
        got = self.stored()
        text = gzip.decompress(got["s1.log.gz"]).decode()
        self.assertNotIn(key, text)
        self.assertNotIn("hunter2", text)
        self.assertIn("password = os.environ['LONG_NAME']", text)  # an edit has to stay as it was
        import base64
        files = [f for l in gzip.decompress(got["s1.recording.gz"]).splitlines() for f in json.loads(l).get("files", []) if "content" in f]
        self.assertTrue(files)
        self.assertFalse([f for f in files if key.encode() in base64.b64decode(f["content"])])

    def test_ordinary_words_are_not_tokens(self):
        for s in ("task-management-for-everyone-in-the-team", "sk-learn-contrib-something-long", "a" * 40):
            self.assertEqual(record.scrub(s), s)

    def test_sessions_add_up_without_history(self):
        self.edit("a - b", "a + b")
        self.push()
        self.edit("# calc", "# c", "README.md", session="s2")
        self.push(session="s2")
        self.assertEqual({n.split(".")[0] for n in self.stored()}, {"s1", "s2"})
        self.assertEqual(record.git(self.hub / "o/r", "rev-list", "--count", "intentcheck-logs/fix/add").strip(), b"1")

    def test_only_on_push_from_a_pr_branch(self):
        self.edit("a - b", "a + b", store="origin")
        self.call("Bash", {"command": "git status; echo push"}, store="origin")
        self.git("checkout", "-q", "main")
        self.push()
        self.assertNotIn("intentcheck", self.git("ls-remote", "origin"))

    def test_a_shared_store_keeps_repositories_apart(self):
        self.edit("a - b", "a + b")
        store = self.hub / "o/logs"
        subprocess.run(["git", "init", "-q", "--bare", store], check=True)
        self.push(store=str(store))
        self.assertIn(b"intentcheck-logs/o/r/fix/add", record.git(store, "branch"))
        hub = FakeGitHub()
        self.assertIn("**Reproduced.**", self.bot(hub, store="o/logs")[1])

    def test_a_failed_upload_is_reported_once_and_harmless(self):
        self.edit("a - b", "a + b")
        out = self.push(store=str(self.dir / "nowhere"))
        self.assertIn("could not save", json.loads(out)["systemMessage"])

    def test_public_stores_are_refused(self):
        self.git("remote", "set-url", "origin", "https://github.com/o/r")
        for private, word in ((False, "is public"), (None, "could not be checked")):
            err = io.StringIO()
            with mock.patch.object(cli, "is_private", return_value=private), contextlib.redirect_stderr(err):
                self.assertEqual(cli.main(["install", "claude", "--repo", str(self.repo), "--upload"]), 2)
            self.assertIn(word, err.getvalue())
            self.assertFalse((self.repo / ".claude").exists())

    def test_a_shared_hook_works_from_the_repository(self):
        with contextlib.redirect_stdout(io.StringIO()):
            self.assertEqual(cli.main(["install", "claude", "--repo", str(self.repo), "--shared", "--upload"]), 0)
            self.assertEqual(cli.main(["install", "claude", "--repo", str(self.repo), "--shared"]), 0)
        groups = json.loads((self.repo / ".claude/settings.json").read_text())["hooks"]["PreToolUse"]
        self.assertEqual(len(groups), 1)
        event = {"session_id": "s9", "cwd": str(self.repo), "tool_name": "Bash", "tool_use_id": "t", "hook_event_name": "PreToolUse"}
        subprocess.run(groups[0]["hooks"][0]["command"], shell=True, check=True, input=json.dumps(event).encode(),
                       env={**os.environ, "CLAUDE_PROJECT_DIR": str(self.repo)})
        self.assertTrue((self.repo / ".git/intentcheck/s9.jsonl").is_file())


class Several(Case):
    def test_claude_and_codex_on_one_pr(self):
        s = logs.load([FIX / "claude.jsonl", FIX / "codex.jsonl"])
        self.assertEqual(s.agent, "claude and codex")
        self.assertEqual(len(s.actions), sum(len(logs.load([FIX / f"{a}.jsonl"]).actions) for a in ("claude", "codex")))


if __name__ == "__main__":
    unittest.main()
