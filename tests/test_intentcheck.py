import json
import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path

from intentcheck import compare, logs, report
from intentcheck.patches import PatchError, apply_chunks, apply_unified, parse_apply_patch
from intentcheck.replay import Replayer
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
        self.assertEqual(r["prompts"], ["Fix add and add a test"])
        self.assertEqual(r["added_lines_backed_by"], {"command": 2, "edit": 3})

    def test_codex(self):
        r = self.check(FIX / "codex.jsonl", self.commit(self.PATCH))
        self.assertEqual(r["verdict"], "reproduced")
        self.assertEqual(r["prompts"], ["Fix add and add a test"])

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
        self.assertEqual(r["lines"], {"total": 4, "reproduced": 2, "percent": 50.0})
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
