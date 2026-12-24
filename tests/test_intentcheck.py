import base64
import json
import os
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

from intentcheck import cli, compare, intent, logs, record, report
from intentcheck.patches import PatchError, apply_chunks, apply_unified, parse_apply_patch
from intentcheck.replay import Replayer, load_recording
from intentcheck.sandbox import Sandbox

FIX = Path(__file__).parent / "fixtures"
CALC, FIXED = "def add(a, b):\n    return a - b\n", "def add(a, b):\n    return a + b\n"
TEST = "from calc import add\nassert add(1, 2) == 3\n"


def claude(*calls, cwd="/repo"):
    """A minimal Claude log: (tool, input, toolUseResult, is_error)."""
    rows = [{"type": "user", "timestamp": "0", "cwd": cwd, "message": {"role": "user", "content": "do it"}}]
    for i, (name, inp, res, err) in enumerate(calls):
        rows.append({"type": "assistant", "timestamp": f"{i + 1}a", "cwd": cwd,
                     "message": {"content": [{"type": "tool_use", "id": f"t{i}", "name": name, "input": inp}]}})
        rows.append({"type": "user", "timestamp": f"{i + 1}b", "cwd": cwd, "toolUseResult": res,
                     "message": {"content": [{"type": "tool_result", "tool_use_id": f"t{i}", "is_error": err,
                                              "content": "Exit code 1" if err else "ok"}]}})
    return rows


class Case(unittest.TestCase):
    def setUp(self):
        self.dir = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.dir, ignore_errors=True)
        self.repo = self.dir / "repo"
        self.repo.mkdir()
        self.git("init", "-q", "-b", "main")
        self.base = self.commit({"calc.py": CALC, "README.md": "# calc\n"})

    def git(self, *a):
        return subprocess.run(["git", "-c", "user.name=t", "-c", "user.email=t@t", *a], cwd=self.repo, check=True,
                              capture_output=True, text=True).stdout.strip()

    def commit(self, files):
        for name, text in files.items():
            p = self.repo / name
            if text is None:
                p.unlink()
                continue
            p.parent.mkdir(parents=True, exist_ok=True)
            p.write_text(text)
        self.git("add", "-A")
        self.git("commit", "-qm", "edit intentcheck")
        return self.git("rev-parse", "HEAD")

    def check(self, log, head, **kw):
        if isinstance(log, list):
            f = self.dir / "log.jsonl"
            f.write_text("".join(json.dumps(r) + "\n" for r in log))
            log = f
        s = logs.load([log])
        rep = Replayer(s, self.repo, self.base, Path(tempfile.mkdtemp(dir=self.dir)),
                       pr_paths=compare.pr_paths(self.repo, self.base, head), timeout=20, **kw).run()
        r = report.build(s, rep, compare.compare(rep, self.repo, self.base, head), self.base, head)
        report.markdown(r)
        return r


class RealFormats(Case):
    PATCH = {"calc.py": FIXED, "test_calc.py": TEST, "README.md": "# calculator\n", "sub/note.txt": "hi\n"}

    def test_claude(self):
        r = self.check(FIX / "claude.jsonl", self.commit(self.PATCH))
        self.assertEqual(r["verdict"], "reproduced")
        self.assertEqual([p["text"] for p in r["requests"]], ["Fix add and add a test"])
        self.assertEqual(r["added_lines_backed_by"], {"command": 2, "edit": 3})

    def test_codex(self):
        r = self.check(FIX / "codex.jsonl", self.commit(self.PATCH))
        self.assertEqual(r["verdict"], "reproduced")
        self.assertEqual([p["text"] for p in r["requests"]], ["Fix add and add a test"])

    def test_codex_without_completion_events(self):
        rows = [json.loads(l) for l in (FIX / "codex.jsonl").read_text().splitlines()]
        rows = [r for r in rows if r["payload"].get("type") != "item_completed"]
        r = self.check(rows, self.commit(self.PATCH))
        self.assertEqual(r["verdict"], "reproduced")


class Drift(Case):
    EDIT = ("Edit", {"file_path": "/repo/calc.py", "old_string": "a - b", "new_string": "a + b"},
            {"originalFile": CALC, "oldString": "a - b", "newString": "a + b"}, False)

    def test_hand_edit_after_the_session(self):
        r = self.check(claude(self.EDIT), self.commit({"calc.py": FIXED + "\nprint('by hand')\n"}))
        self.assertEqual(r["verdict"], "drift")
        self.assertEqual(r["lines"], {"total": 4, "reproduced": 2, "recorded": 0, "percent": 50.0})
        self.assertIn("by hand", r["files"][0]["drift"])

    def test_file_the_session_never_touched(self):
        r = self.check(claude(self.EDIT), self.commit({"calc.py": FIXED, "extra.py": "x = 1\n"}))
        self.assertEqual({f["path"]: f["status"] for f in r["files"]}, {"calc.py": "match", "extra.py": "missing"})

    def test_logged_change_missing_from_the_pr(self):
        w = ("Write", {"file_path": "/repo/calc.py", "content": FIXED + "x = 1\n"}, {}, False)
        r = self.check(claude(w), self.commit({"calc.py": FIXED}))
        self.assertEqual(r["verdict"], "drift")
        self.assertIn("-x = 1", r["files"][0]["drift"])

    def test_unlogged_change_between_edits_is_not_credited(self):
        seen = "import os\n" + CALC
        e = ("Edit", self.EDIT[1], {"originalFile": seen, "oldString": "a - b", "newString": "a + b"}, False)
        r = self.check(claude(e), self.commit({"calc.py": "import os\n" + FIXED}))
        self.assertEqual(r["verdict"], "drift")
        self.assertEqual(r["files"][0]["status"], "unlogged")
        self.assertEqual(r["lines"]["reproduced"], 2)
        self.assertEqual(r["unlogged_changes"][0]["path"], "calc.py")

    def test_failed_edit_is_not_applied(self):
        bad = ("Write", {"file_path": "/repo/calc.py", "content": "boom"}, "Error: denied", True)
        r = self.check(claude(bad, self.EDIT), self.commit({"calc.py": FIXED}))
        self.assertEqual(r["verdict"], "reproduced")

    def test_edits_only_mode_does_not_credit_commands(self):
        b = ("Bash", {"command": "sed -i s/-/+/ calc.py"}, {"stdout": ""}, False)
        head = self.commit({"calc.py": FIXED})
        self.assertEqual(self.check(claude(b), head)["verdict"], "reproduced")
        self.assertEqual(self.check(claude(b), head, shell=False)["verdict"], "drift")

    def test_the_answer_is_not_reachable_from_the_replay(self):
        head = self.commit({"calc.py": FIXED})
        b = ("Bash", {"command": f"git checkout {head} -- . ; git fetch origin; git checkout {head}"}, {"stdout": ""}, True)
        self.assertEqual(self.check(claude(b), head)["lines"]["reproduced"], 0)

    def test_directory_carries_over_when_the_log_has_none(self):
        rows = claude(("Bash", {"command": "mkdir -p d && cd d"}, {"stdout": ""}, False),
                      ("Bash", {"command": "echo hi > f"}, {"stdout": ""}, False),
                      ("Bash", {"command": "cd /repo && echo hi > g"}, {"stdout": ""}, False),
                      ("Bash", {"command": "echo hi > h"}, {"stdout": ""}, False))
        for r in rows:
            r.pop("cwd")
        r = self.check(rows, self.commit({"d/f": "hi\n", "g": "hi\n", "h": "hi\n"}), mount="/repo")
        self.assertEqual(r["verdict"], "reproduced")


class Recording(Case):
    def hook(self, event, id_, cwd=None, **extra):
        payload = {"session_id": "s1", "cwd": str(cwd or self.repo), "hook_event_name": event, "tool_name": "Bash",
                   "tool_use_id": id_, "tool_input": {}, **extra}
        env = {**os.environ, "XDG_CACHE_HOME": str(self.dir / "cache")}
        r = subprocess.run([sys.executable, record.__file__], input=json.dumps(payload), text=True, capture_output=True, env=env)
        self.assertEqual((r.returncode, r.stdout, r.stderr), (0, "", ""))

    def rows(self):
        return load_recording(self.repo / ".git/intentcheck/s1.jsonl")

    def bash(self, i, command, exit_code=0):
        return ("Bash", {"command": command}, {"stdout": ""}, bool(exit_code))

    def test_result_that_can_not_be_reproduced(self):
        (self.repo / ".gitignore").write_text("secret\n")
        self.base = self.commit({})
        self.hook("PreToolUse", "t0")
        (self.repo / "pkg.lock").write_text("v1\n")
        (self.repo / "secret").write_text("x")
        self.hook("PostToolUse", "t0", cwd="/")  # the agent's shell may have left the repository
        self.assertNotIn("secret", json.dumps(self.rows()))
        log = claude(self.bash(0, "curl -sf https://example.com -o pkg.lock"))
        head = self.commit({})
        self.assertEqual(self.check(log, head)["verdict"], "drift")
        r = self.check(log, head, recording=self.rows())
        self.assertEqual((r["verdict"], r["lines"]["reproduced"], r["lines"]["recorded"]), ("recorded", 0, 1))
        self.assertEqual(r["steps"][0]["recorded"], ["pkg.lock"])

    def test_change_between_calls_is_reported(self):
        self.hook("PreToolUse", "t0")
        (self.repo / "a").write_text("a\n")
        self.hook("PostToolUse", "t0")
        (self.repo / "hand").write_text("h\n")
        self.hook("PreToolUse", "t1")
        self.hook("PostToolUse", "t1")
        r = self.check(claude(self.bash(0, "echo a > a"), self.bash(1, "ls")), self.commit({}), recording=self.rows())
        self.assertEqual({f["path"]: f["status"] for f in r["files"]}, {"a": "match", "hand": "unlogged"})
        self.assertEqual(r["verdict"], "drift")

    def test_uncommitted_work_from_before_the_session(self):
        (self.repo / "wip").write_text("w\n")
        self.hook("PreToolUse", "t0")
        self.hook("PostToolUse", "t0")
        r = self.check(claude(self.bash(0, "ls")), self.commit({}), recording=self.rows())
        self.assertEqual(r["files"][0]["status"], "unlogged")

    def test_background_command_is_credited_late(self):
        self.hook("PreToolUse", "t0")
        self.hook("PreToolUse", "t1")
        (self.repo / "out").write_text("o\n")
        self.hook("PreToolUse", "t2")
        r = self.check(claude(self.bash(0, "false", 1), self.bash(1, "true"), self.bash(2, "true")), self.commit({}),
                       recording=self.rows())
        self.assertEqual(r["verdict"], "recorded")

    def test_call_missing_from_the_log(self):
        self.hook("PreToolUse", "gone")
        (self.repo / "a").write_text("a\n")
        self.hook("PostToolUse", "gone")
        r = self.check(claude(self.bash(0, "ls")), self.commit({}), recording=self.rows())
        self.assertEqual(r["files"][0]["status"], "unlogged")
        self.assertIn("not in the log", r["unlogged_changes"][0]["detail"])

    def test_rerun_side_effects_are_undone(self):
        self.hook("PreToolUse", "t0")
        self.hook("PostToolUse", "t0")
        r = self.check(claude(self.bash(0, "rm calc.py; echo x > junk")), self.commit({"n": "n\n"}), recording=self.rows())
        self.assertEqual([f["path"] for f in r["files"]], ["n"])
        self.assertEqual(r["steps"][0]["recorded"], ["calc.py", "junk"])

    def test_repository_is_left_alone(self):
        (self.repo / "new").write_text("n\n")
        before = (self.git("status", "--porcelain"), self.git("count-objects"), (self.repo / ".git/index").read_bytes())
        self.hook("PreToolUse", "t0")
        self.assertEqual(before, (self.git("status", "--porcelain"), self.git("count-objects"), (self.repo / ".git/index").read_bytes()))

    def test_hostile_paths_are_refused(self):
        evil = base64.b64encode(b"evil").decode()
        files = [{"path": p, "mode": "100644", "content": evil} for p in ("../out", "/abs", ".git/config", "d/.GIT/hooks/x")]
        rows = [{"type": "effect", "id": "t0", "ts": "1", "files": files}]
        self.check(claude(self.bash(0, "ls")), self.commit({"n": "n\n"}), recording=rows)
        self.assertEqual([p for p in self.dir.rglob("*") if p.is_file() and p.read_bytes() == b"evil"], [])

    def test_hook_outside_a_repository_is_silent(self):
        self.hook("PreToolUse", "t0", cwd=self.dir)

    def test_install_keeps_other_hooks_and_runs_once(self):
        f = self.repo / ".claude/settings.local.json"
        f.parent.mkdir()
        f.write_text(json.dumps({"model": "m", "hooks": {"PreToolUse": [{"matcher": "Bash", "hooks": []}]}}))
        record.install("claude", self.repo)
        once = f.read_text()
        record.install("claude", self.repo)
        self.assertEqual(once, f.read_text())
        s = json.loads(once)
        self.assertEqual((s["model"], len(s["hooks"]["PreToolUse"]), len(s["hooks"]["PostToolUseFailure"])), ("m", 2, 1))


def verdict(id_, verdict_, request=None, quote=None, extras=()):
    return {"id": id_, "verdict": verdict_, "request": request, "quote": quote, "reason": "r", "extras": list(extras)}


class Intent(Case):
    CASE = {"requests": [{"id": "R1", "kind": "message", "text": "Fix the  \u2018add\u2019 function"}],
            "hunks": [{"id": f"H{i}", "path": "f", "start": 10, "end": 20, "from_session": True, "note": "", "agent_said": "",
                       "diff": "x"} for i in (1, 2, 3)]}

    def test_links_without_a_real_quote_are_thrown_out(self):
        r = intent.settle(self.CASE, [{"missing": [{"request": "R1", "quote": "add tests", "what": "tests"}], "hunks": [
            verdict("H1", "requested", "R1", "fix the 'add' function."), verdict("H2", "requested", "R1", "refactor it"),
            verdict("H9", "requested", "R1", "fix")]}])
        self.assertEqual([h["verdict"] for h in r["hunks"]], ["requested", "unclear", "unclear"])
        self.assertEqual(r["missing"], [])

    def test_short_or_foreign_quotes_do_not_count(self):
        r = intent.settle(self.CASE, [{"missing": [], "hunks": [
            verdict("H1", "supporting", "R1", " "), verdict("H2", "supporting", "R7", "fix the"), verdict("H3", "supporting")]}])
        self.assertEqual({h["verdict"] for h in r["hunks"]}, {"unclear"})

    def test_extras_must_lie_in_the_hunk(self):
        e = lambda a, b: {"start": a, "end": b, "reason": "r"}
        r = intent.settle(self.CASE, [{"missing": [], "hunks": [verdict("H1", "unrequested", extras=[e(12, 13), e(1, 5)])]}])
        self.assertEqual(r["hunks"][0]["extras"], [e(12, 13)])

    def test_missing_needs_every_batch_to_agree(self):
        m = {"request": "R1", "quote": "fix the", "what": "w"}
        self.assertEqual(intent.settle(self.CASE, [{"missing": [m], "hunks": []}, {"missing": [], "hunks": []}])["missing"], [])
        self.assertEqual(intent.settle(self.CASE, [{"missing": [m], "hunks": []}] * 2)["missing"], [m])
        other = {"request": "R1", "quote": "'add' function", "what": "w"}
        self.assertEqual(intent.settle(self.CASE, [{"missing": [m, other], "hunks": []}, {"missing": [other], "hunks": []}])["missing"], [other])

    def test_report_text_can_not_add_markup_or_mentions(self):
        out = intent.plain("</details> @someone [x](http://y) `z`\nnext")
        self.assertNotIn("</details>", out)
        self.assertNotIn("@someone", out)
        self.assertNotIn("\n", out)

    def test_malformed_verdicts_are_refused(self):
        for text in ("[]", '{"hunks": []}', '{"hunks": [{"id": "H1", "verdict": "fine"}], "missing": []}'):
            with self.assertRaises(ValueError):
                intent.read_answer(text)

    def test_the_replay_is_reported_when_judging_fails(self):
        import contextlib
        import io
        head = self.commit({"calc.py": FIXED})
        f, bad, out = self.dir / "log.jsonl", self.dir / "bad.json", io.StringIO()
        f.write_text("".join(json.dumps(r) + "\n" for r in claude(Drift.EDIT)))
        bad.write_text("[]")
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(io.StringIO()):
            code = cli.main(["check", str(f), "--repo", str(self.repo), "--base", self.base, "--head", head, "--intent-answer", str(bad)])
        self.assertEqual(code, 2)
        self.assertIn("calc.py", out.getvalue())

    def test_split_covers_every_line_once(self):
        n = 741
        body = "".join(f"+{'' if i % 50 == 0 else i}\n" for i in range(1, n + 1))
        parts = intent.split(f"@@ -0,0 +1,{n} @@\n{body}")
        self.assertEqual("\n".join(p[0].split("\n", 1)[1] for p in parts) + "\n", body)
        self.assertEqual([p[1] for p in parts], [1 + sum(q[2] for q in parts[:i]) for i in range(len(parts))])
        self.assertEqual(sum(p[2] for p in parts), n)

    def test_hunks_know_their_action_and_request(self):
        rows = claude(Drift.EDIT)
        rows.insert(1, {"type": "assistant", "timestamp": "0b", "message": {"content": [{"type": "text", "text": "Fixing add."}]}})
        head = self.commit({"calc.py": FIXED, "other.py": "x\n"})
        f = self.dir / "log.jsonl"
        f.write_text("".join(json.dumps(r) + "\n" for r in rows))
        s = logs.load([f])
        rep = Replayer(s, self.repo, self.base, Path(tempfile.mkdtemp(dir=self.dir))).run()
        case = intent.collect(s, rep, compare.compare(rep, self.repo, self.base, head), self.base, head)
        self.assertEqual([(h["path"], h["after_request"], h["from_session"], h["agent_said"]) for h in case["hunks"]],
                         [("calc.py", "R1", True, "Fixing add."), ("other.py", None, False, "")])

    def test_what_counts_as_a_request(self):
        user = lambda ts, text, **kw: {"type": "user", "timestamp": ts, "message": {"content": text}, **kw}
        rows = [user("0", "Do A<system-reminder>x</system-reminder>"), user("1", "Stop hook feedback:\ncommit"),
                user("2", "This session is being continued from a previous conversation that ran out"), user("3", "x", isMeta=True)]
        for i, (tool, res, content, err) in enumerate([
                ("ExitPlanMode", {"plan": "Plan B"}, "approved", False), ("ExitPlanMode", {"plan": "no"}, "rejected, the user said:\nuse C", True),
                ("AskUserQuestion", {"answers": {"Which?": "D"}}, "ok", False), ("Edit", "Error", "rejected, the user said:\nnot there", True)]):
            rows += [{"type": "assistant", "timestamp": f"{i + 4}a", "message": {"content": [{"type": "tool_use", "id": f"q{i}", "name": tool, "input": {}}]}},
                     {"type": "user", "timestamp": f"{i + 4}b", "toolUseResult": res,
                      "message": {"content": [{"type": "tool_result", "tool_use_id": f"q{i}", "is_error": err, "content": content}]}}]
        f = self.dir / "log.jsonl"
        f.write_text("".join(json.dumps(r) + "\n" for r in rows))
        self.assertEqual([(p["kind"], p["text"]) for p in logs.load([f]).prompts],
                         [("message", "Do A"), ("plan", "Plan B"), ("message", "use C"), ("answer", "Which?\n-> D"), ("message", "not there")])


class ClaudeCall(unittest.TestCase):
    """The real SDK against a local server that plays the API."""

    def ask(self, *replies):
        try:
            import anthropic
        except ImportError:
            self.skipTest("the Anthropic SDK is not installed")
        import http.server
        import threading

        seen, replies = [], list(replies)

        class Handler(http.server.BaseHTTPRequestHandler):
            def log_message(self, *_):
                pass

            def do_POST(self):
                seen.append(json.loads(self.rfile.read(int(self.headers["content-length"]))))
                stop, text = replies.pop(0)
                msg = {"id": "m", "type": "message", "role": "assistant", "model": "x", "content": [], "stop_reason": None,
                       "stop_sequence": None, "usage": {"input_tokens": 1, "output_tokens": 1}}
                events = [{"type": "message_start", "message": msg},
                          {"type": "content_block_start", "index": 0, "content_block": {"type": "text", "text": ""}},
                          {"type": "content_block_delta", "index": 0, "delta": {"type": "text_delta", "text": text}},
                          {"type": "content_block_stop", "index": 0},
                          {"type": "message_delta", "delta": {"stop_reason": stop, "stop_sequence": None}, "usage": {"output_tokens": 1}},
                          {"type": "message_stop"}]
                self.send_response(200)
                self.send_header("content-type", "text/event-stream")
                self.end_headers()
                for e in events:
                    self.wfile.write(f"event: {e['type']}\ndata: {json.dumps(e)}\n\n".encode())

        server = http.server.HTTPServer(("127.0.0.1", 0), Handler)
        threading.Thread(target=server.serve_forever, daemon=True).start()
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)
        client = anthropic.Anthropic(api_key="test", base_url=f"http://127.0.0.1:{server.server_port}",
                                     http_client=anthropic.DefaultHttpxClient(trust_env=False))
        return intent._ask(client, "hello", "claude-opus-5-6", "medium"), seen

    def test_retries_a_schema_failure_once(self):
        got, seen = self.ask(("schema_enforcement_failed", "{"), ("end_turn", '{"hunks": [], "missing": []}'))
        self.assertEqual(got, {"hunks": [], "missing": []})
        self.assertEqual((len(seen), seen[0]["output_config"]["effort"], seen[0]["fallbacks"]), (2, "medium", "default"))

    def test_refusal_and_cut_off_are_errors(self):
        for stop in ("refusal", "max_tokens"):
            with self.assertRaisesRegex(RuntimeError, stop):
                self.ask((stop, "{"))


class Isolation(Case):
    def box(self, timeout=20):
        work = self.dir / "w"
        work.mkdir(exist_ok=True)
        return Sandbox(work, "/repo", self.dir / "s", timeout)

    def test_no_host_files_env_or_network(self):
        secret = self.dir / "secret"
        secret.write_text("x")
        r = self.box().run(f"cat {secret}; ls /root; env; (echo > /dev/tcp/1.1.1.1/53) 2>&1", "/repo")
        self.assertNotIn("HTTPS_PROXY", r.output)
        self.assertEqual(r.output.count("No such file"), 2)
        self.assertRegex(r.output, "unreachable|not known|refused")

    def test_timeout_kills_children(self):
        self.assertIsNone(self.box(1).run("sleep 60 & sleep 60", "/repo").exit_code)

    def test_edit_through_a_planted_symlink_stays_inside(self):
        outside = self.dir / "outside"
        outside.mkdir()
        head = self.commit({"calc.py": FIXED})
        r = self.check(claude(("Bash", {"command": f"ln -s {outside} link"}, {"stdout": ""}, False),
                              ("Write", {"file_path": "/repo/link/f", "content": "x"}, {}, False)), head)
        self.assertEqual(list(outside.iterdir()), [])
        self.assertEqual(r["steps"][1]["status"], "skipped")


class Patches(unittest.TestCase):
    def test_unified(self):
        self.assertEqual(apply_unified("a\nb\nc\n", "@@ -2 +2,2 @@\n-b\n+B\n+B2\n"), "a\nB\nB2\nc\n")
        self.assertEqual(apply_unified("a", "@@ -1 +1 @@\n-a\n\\ No newline at end of file\n+b\n"), "b\n")
        self.assertEqual(apply_unified("a\n", "@@ -1,0 +2 @@\n+b\n"), "a\nb\n")
        with self.assertRaises(PatchError):
            apply_unified("a\n", "@@ -1 +1 @@\n-x\n+b\n")

    def test_apply_patch(self):
        ops = parse_apply_patch("*** Begin Patch\n*** Update File: f\n@@ def g\n-  x\n+  y\n*** Delete File: h\n*** End Patch")
        self.assertEqual([o["op"] for o in ops], ["update", "delete"])
        self.assertEqual(apply_chunks("  x\ndef g\n  x\n", ops[0]["chunks"]), "  x\ndef g\n  y\n")

    def test_redaction(self):
        self.assertNotIn("abcdefgh12", report.redact("curl -H 'Authorization: abcdefgh1234'; ghp_abcdefgh1234567890"))


if __name__ == "__main__":
    unittest.main()
