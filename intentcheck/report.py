"""Turn a comparison into a verdict, JSON and Markdown."""

import re
from collections import Counter
from dataclasses import asdict

from .compare import FileResult
from .logs import Session
from .replay import Replay

SECRET = re.compile(
    r"(\bsk-[A-Za-z0-9_-]{8,}|gh[pousr]_\w{16,}|github_pat_\w{16,}|AKIA[0-9A-Z]{16}|xox[abprs]-[\w-]{10,}|eyJ[\w-]{10,}\.[\w.-]+"
    r"|(?i:(?:token|secret|password|passwd|api_?key|authorization|bearer)\b[\"']?\s*[=: ]\s*[\"']?)[^\s\"']{8,})"
)


def redact(s: str) -> str:
    return SECRET.sub("[redacted]", s)


def build(session: Session, replay: Replay, files: list[FileResult], base: str, head: str) -> dict:
    total = sum(f.added + f.removed for f in files)
    explained = sum(f.explained for f in files)
    backing: Counter = Counter()
    for f in files:
        backing.update(f.backing)
    statuses = {f.status for f in files}
    verdict = "reproduced" if statuses <= {"match"} else "recorded" if statuses <= {"match", "recorded"} else "drift"
    return {
        "verdict": verdict,
        "base": base, "head": head, "agent": session.agent, "session": session.id,
        "lines": {"total": total, "reproduced": explained, "recorded": sum(f.recorded for f in files),
                  "percent": round(100 * explained / total, 1) if total else 100.0},
        "added_lines_backed_by": dict(backing),
        "files": [asdict(f) for f in files],
        "unlogged_changes": replay.unlogged,
        "steps": [dict(asdict(s), command=redact(s.command), detail=redact(s.detail)) for s in replay.steps],
        "requests": [dict(p, text=redact(p["text"])) for p in session.prompts],
        "warnings": session.warnings,
    }


STATUS = {"match": "✅ reproduced", "recorded": "☑️ matches the recording", "unlogged": "⚠️ partly changed outside the logged actions",
          "differs": "❌ differs", "missing": "❌ no logged change"}


def markdown(r: dict, max_drift_lines: int = 60) -> str:
    n = r["lines"]
    files_ok = sum(f["status"] == "match" for f in r["files"])
    out = ["## IntentCheck", ""]
    if r["verdict"] == "reproduced":
        out.append(f"**Reproduced.** Replaying the {r['agent']} session on `{r['base'][:9]}` gives exactly this patch "
                   f"({len(r['files'])} files, {n['total']} changed lines).")
    elif r["verdict"] == "recorded":
        out.append(f"**Matches the session.** Replaying the {r['agent']} session on `{r['base'][:9]}` reproduces {n['reproduced']} of "
                   f"{n['total']} changed lines. The other {n['recorded']} match what the hook recorded for logged commands "
                   "that gave a different result when re-run.")
    else:
        out.append(f"**Drift found.** Replaying the {r['agent']} session on `{r['base'][:9]}` reproduces "
                   f"{n['reproduced']} of {n['total']} changed lines ({n['percent']}%) and {files_ok} of {len(r['files'])} files."
                   + (f" Another {n['recorded']} lines match the hook's recording." if n["recorded"] else ""))
    out += ["", "| File | Result | Lines reproduced |", "|---|---|---|"]
    for f in sorted(r["files"], key=lambda f: f["status"] == "match"):
        t = f["added"] + f["removed"]
        out.append(f"| `{f['path']}` | {STATUS[f['status']]} | {f['explained']}/{t} |" if t else
                   f"| `{f['path']}` | {STATUS[f['status']]} | binary |")
    b = r["added_lines_backed_by"]
    names = {"edit": "a logged edit", "command": "a re-run command", "recorded": "a recorded command result", "snapshot": "a change outside the logged actions",
             "unexplained": "nothing in the log", "base": "text already in the base"}
    if b:
        out += ["", "Added lines come from: " + ", ".join(f"{names[k]} ({b[k]})" for k in names if b.get(k)) + "."]
    used = [s for s in r["steps"] if s["status"] == "recorded"]
    if used:
        out += ["", "### Results taken from the recording"]
        out += [f"- `{one_line(s['command']) or s['id']}`: {', '.join(f'`{c}`' for c in s['recorded'][:5])}"
                + (f" and {len(s['recorded']) - 5} more" if len(s["recorded"]) > 5 else "") for s in used[:20]]
    drift = [f for f in r["files"] if f["drift"]]
    if drift:
        out += ["", "### Where the PR differs from the session", "`+` is in the PR but not in the replay, `-` is the reverse."]
        for f in drift:
            body = [l for l in f["drift"].splitlines() if not re.match(r"(diff --git|index |--- |\+\+\+ |new file|deleted file)", l)]
            more = len(body) - max_drift_lines
            shown = redact("\n".join(body[:max_drift_lines]))
            fence = "`" * max(3, 1 + max((len(m) for m in re.findall(r"`+", shown)), default=0))
            out += ["", f"**`{f['path']}`**", f"{fence}diff", shown, fence]
            if more > 0:
                out.append(f"…and {more} more lines.")
    if r.get("notes") or r["warnings"]:
        out += ["", "### Notes"] + [f"- {plain(w)}" for w in (r.get("notes", []) + r["warnings"])[:20]]
    failed = [s for s in r["steps"] if s["status"] == "failed"]
    differs = [s for s in r["steps"] if s["status"] == "differs"]
    if failed or r["unlogged_changes"]:
        out += ["", "### What could not be replayed"]
        out += [f"- `{one_line(s['command']) or s['id']}`: {plain(s['detail'])}" for s in failed[:20]]
        out += [f"- `{u['path']}` {plain(u['detail'])}" for u in r["unlogged_changes"][:20]]
    counts = Counter(s["status"] for s in r["steps"])
    out += ["", f"<sub>{len(r['steps'])} logged actions: " + ", ".join(f"{v} {k}" for k, v in counts.most_common())
            + (f". Commands that ran differently: {len(differs)}" if differs else "") + ".</sub>", ""]
    return "\n".join(out)


def one_line(s: str) -> str:
    s = " ".join(s.split()).replace("`", "'")
    return s if len(s) <= 90 else s[:89] + "…"


def plain(s: str) -> str:
    """Model and log text on one line, unable to add markup or notify anyone when posted."""
    s = " ".join(redact(s).split())
    s = s if len(s) <= 300 else s[:299] + "\u2026"
    return re.sub(r"([<>\[\]*_`|\\])", r"\\\1", s).replace("@", "@\u200b")
