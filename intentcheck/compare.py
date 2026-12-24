"""Compare the rebuilt tree with the PR, line by line, and say what backs each line."""

import re
from collections import Counter
from dataclasses import dataclass, field
from pathlib import Path

from .replay import TAG, Replay, git


@dataclass
class FileResult:
    path: str
    status: str  # match | recorded | unlogged | differs | missing
    added: int = 0  # lines the PR adds / removes
    removed: int = 0
    explained: int = 0  # of added + removed, how many the replay reproduced
    recorded: int = 0  # added lines known only from the hook's recording
    backing: dict = field(default_factory=dict)  # added lines by edit / command / recorded / snapshot
    hunks: list[dict] = field(default_factory=list)  # {start, lines, step, backing, prompt}
    drift: str = ""  # diff from the rebuilt file to the PR's file


HUNK = re.compile(r"@@ -(\d+)(?:,(\d+))? \+(\d+)(?:,(\d+))? @@")


def changed_lines(run, a: str, b: str, path: str) -> tuple[set[int], set[int], bool]:
    """Line numbers removed from a, line numbers added in b, and whether the file is binary."""
    out = run("diff", "-U0", "--no-renames", "--no-color", "--no-ext-diff", a, b, "--", path)
    old, new = set(), set()
    for line in out.splitlines():
        if m := HUNK.match(line):
            old |= set(range(int(m[1]), int(m[1]) + int(m[2] or 1)))
            new |= set(range(int(m[3]), int(m[3]) + int(m[4] or 1)))
    return old, new, "\nBinary files " in out


def compare(replay: Replay, repo: Path, base: str, head: str) -> list[FileResult]:
    sh = replay.shadow
    git("fetch", "-q", "--no-tags", str(repo.resolve()), head, cwd=sh.work, env=sh.env)
    prompts = {s.id: s.prompt for s in replay.steps}
    results = []
    for path in pr_paths(repo, base, head):
        pr_old, pr_new, binary = changed_lines(sh, base, head, path)
        r = FileResult(path, "match", len(pr_new), len(pr_old))
        blob = lambda rev: sh("ls-tree", rev, "--", path).split("\t")[0]
        same = blob(replay.tree) == blob(head)
        if binary:
            r.added = r.removed = 0
        if same:
            r.explained = r.added + r.removed
        else:
            r.status = "missing" if blob(replay.tree) == blob(base) else "differs"
            if not binary:
                # A PR line is reproduced if the rebuilt file has it too, and a removal if it is gone there too
                still_there, unexplained = changed_lines(sh, replay.tree, head, path)[:2]
                kept = Counter(_lines(sh, replay.tree, path, still_there))
                missed_removals = 0
                for text in _lines(sh, base, path, pr_old):
                    if kept[text] > 0:
                        kept[text] -= 1
                        missed_removals += 1
                r.explained = len(pr_new - unexplained) + len(pr_old) - missed_removals
                r.drift = sh("diff", "--no-renames", "--no-color", "--no-ext-diff", replay.tree, head, "--", path)
        if not binary and pr_new:
            _blame(sh, replay, head, path, pr_new, prompts, r)
            snap, r.recorded = r.backing.get("snapshot", 0), r.backing.get("recorded", 0)
            r.explained = max(0, r.explained - snap - r.recorded)
            if r.status == "match" and (snap or r.recorded):
                r.status = "unlogged" if snap else "recorded"
        results.append(r)
    return results


def _lines(sh, rev: str, path: str, numbers: set[int]) -> list[str]:
    if not numbers:
        return []
    text = sh("show", f"{rev}:{path}").split("\n")
    return [text[n - 1] for n in sorted(numbers) if n <= len(text)]


def _blame(sh, replay: Replay, head: str, path: str, pr_new: set[int], prompts: dict, r: FileResult) -> None:
    """Attribute each added line to the action that wrote it."""
    # The PR's version goes on top of the rebuilt history, so whatever it changes shows up as unexplained
    tip = sh("commit-tree", f"{head}^{{tree}}", "-p", sh.head, "-m", f"{TAG}unexplained -").strip()
    out = sh("blame", "--line-porcelain", tip, "--", path)
    sha, line = "", 0
    owner: dict[int, str] = {}
    for row in out.splitlines():
        if m := re.match(r"([0-9a-f]{40}) \d+ (\d+)", row):
            sha, line = m[1], int(m[2])
        elif row.startswith("summary ") and line in pr_new:
            owner[line] = row[8:]
    backing: Counter = Counter()
    for n in sorted(pr_new):
        label = owner.get(n, "")
        # Not ours: an old line that the PR's diff happens to show as added, such as a moved brace
        kind, _, step = label.removeprefix(TAG).partition(" ") if label.startswith(TAG) else ("base", "", "-")
        backing[kind] += 1
        last = r.hunks[-1] if r.hunks else None
        if last and last["step"] == step and last["backing"] == kind and last["start"] + last["lines"] == n:
            last["lines"] += 1
        else:
            r.hunks.append({"start": n, "lines": 1, "step": step, "backing": kind, "prompt": prompts.get(step)})
    r.backing = dict(backing)


def pr_paths(repo: Path, base: str, head: str) -> list[str]:
    return [p for p in git("diff", "--name-only", "-z", "--no-renames", base, head, cwd=repo).split("\0") if p]
