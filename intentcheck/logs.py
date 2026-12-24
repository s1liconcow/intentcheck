"""Read Claude Code and Codex session logs into one ordered list of actions."""

import json
import re
from dataclasses import dataclass, field
from pathlib import Path


@dataclass
class Action:
    id: str
    kind: str  # edit | shell | unsupported
    ts: str = ""
    cwd: str | None = None  # None when the log does not say; replay then tracks it
    ok: bool = True
    prompt: int | None = None  # index into Session.prompts
    subagent: bool = False
    # edit: every op is {op: write|replace|diff|chunks|delete, path, ..., before?}
    # 'before' is present only when the log recorded the file as it was; None = did not exist
    ops: list[dict] = field(default_factory=list)
    # shell
    command: str = ""
    output: str | None = None
    exit_code: int | None = None
    background: bool = False
    note: str = ""
    why: str = ""  # the last thing the agent said before acting


@dataclass
class Session:
    agent: str
    id: str = ""
    cwd: str | None = None
    # What the user asked for: {ts, text, kind: message | plan | answer}
    prompts: list[dict] = field(default_factory=list)
    said: list[dict] = field(default_factory=list)  # the agent's own words: {ts, text}
    actions: list[Action] = field(default_factory=list)
    warnings: list[str] = field(default_factory=list)


def load(paths: list[Path]) -> Session:
    """Load the sessions behind one patch. One session can be split over files (subagent transcripts, resumed parts)."""
    files: list[Path] = []
    for p in paths:
        p = Path(p)
        if p.is_dir():
            files += sorted(p.rglob("*.jsonl"))
        else:
            files.append(p)
            files += sorted(p.with_suffix("").rglob("*.jsonl")) if p.with_suffix("").is_dir() else []
    if not files:
        raise ValueError("no .jsonl log files found")
    by_agent: dict[str, list[dict]] = {"claude": [], "codex": []}
    warnings: list[str] = []
    for f in dict.fromkeys(files):
        rows: list[dict] = []
        with open(f, encoding="utf-8") as fh:
            for n, line in enumerate(fh, 1):
                if not line.strip():
                    continue
                try:
                    row = json.loads(line)
                except json.JSONDecodeError:
                    warnings.append(f"{f.name}:{n} is not valid JSON and was skipped")
                    continue
                if isinstance(row, dict):
                    rows.append(row)
        if any(r.get("type") == "session_meta" for r in rows):
            by_agent["codex"] += rows
        elif any(isinstance(r.get("message"), dict) for r in rows):
            by_agent["claude"] += rows
    found = [parse(by_agent[k]) for k, parse in (("claude", _claude), ("codex", _codex)) if by_agent[k]]
    if not found:
        raise ValueError("not a Claude Code or Codex session log")
    s = found[0]
    for other in found[1:]:  # one PR, worked on with both
        s.agent += f" and {other.agent}"
        s.cwd = s.cwd or other.cwd
        s.prompts += other.prompts
        s.said += other.said
        s.actions += other.actions
        s.warnings += other.warnings
    s.warnings = warnings + s.warnings
    # A stable sort keeps file order for rows without a timestamp
    s.prompts.sort(key=lambda p: p["ts"])
    s.said.sort(key=lambda p: p["ts"])
    s.actions.sort(key=lambda a: a.ts)
    for a in s.actions:
        earlier = [i for i, p in enumerate(s.prompts) if p["ts"] <= a.ts]
        a.prompt = earlier[-1] if earlier else None
        a.why = next((t["text"] for t in reversed(s.said) if t["ts"] <= a.ts), "")
    return s


# --- Claude Code -----------------------------------------------------------

# Text in the user's slot that the user did not write: tool notices, hook output, and the summary
# the agent writes of its own earlier work when a conversation gets too long
NOT_A_PROMPT = re.compile(
    r"^\s*<(task-notification|system-reminder|local-command|command-name|command-message|bash-)|^\[Request interrupted"
    r"|^\w+ hook feedback:|^This session is being continued from a previous conversation"
)
REMINDER = re.compile(r"<system-reminder>.*?</system-reminder>", re.S)


def _text(content) -> str:
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        return "\n".join(
            c.get("text", "") if c.get("type") in ("text", "input_text", "output_text") else ""
            for c in content
            if isinstance(c, dict)
        )
    return ""


def _claude(rows: list[dict]) -> Session:
    s = Session("claude")
    results: dict[str, tuple[dict, dict]] = {}
    calls: list[tuple[dict, dict]] = []
    seen: set[str] = set()
    for r in rows:
        msg = r.get("message")
        if r.get("type") not in ("user", "assistant") or not isinstance(msg, dict):
            continue
        s.id = s.id or r.get("sessionId", "")
        s.cwd = s.cwd or r.get("cwd")
        content = msg.get("content")
        blocks = content if isinstance(content, list) else []
        for b in blocks:
            if b.get("type") == "tool_use" and b["id"] not in seen:
                seen.add(b["id"])
                calls.append((r, b))
            elif b.get("type") == "tool_result":
                results.setdefault(b["tool_use_id"], (r, b))
        has_result = any(b.get("type") == "tool_result" for b in blocks)
        if r.get("isSidechain") or r.get("isMeta") or r.get("isCompactSummary"):
            continue
        text = REMINDER.sub("", _text(content)).strip()
        if r["type"] == "assistant":
            if text:
                s.said.append({"ts": r.get("timestamp", ""), "text": text})
        elif not has_result and text and not NOT_A_PROMPT.match(text):
            s.prompts.append({"ts": r.get("timestamp", ""), "text": text, "kind": "message"})
    for r, b in calls:
        name, inp = b["name"], b.get("input") or {}
        if not r.get("isSidechain"):
            _claude_decision(s, name, inp, *results.get(b["id"], ({}, None)))
        if name not in ("Edit", "MultiEdit", "Write", "NotebookEdit", "Bash"):
            if name.startswith("mcp__") or name == "PowerShell":
                a = Action(b["id"], "unsupported", r.get("timestamp", ""), r.get("cwd"), note=name)
                s.actions.append(a)
            continue
        rr, rb = results.get(b["id"], ({}, None))
        res = rr.get("toolUseResult")
        meta = res if isinstance(res, dict) else {}
        # The result's time is when the effect landed, which is what orders parallel calls
        a = Action(b["id"], "edit", rr.get("timestamp") or r.get("timestamp", ""), r.get("cwd"))
        a.subagent = bool(r.get("isSidechain"))
        a.ok = rb is not None and not rb.get("is_error")
        if rb is None:
            a.note = "no result recorded"
        if name == "Bash":
            a.kind = "shell"
            a.command = inp.get("command", "")
            a.background = bool(inp.get("run_in_background"))
            a.output = meta["stdout"] if "stdout" in meta else (_text(rb.get("content")) if rb else None)
            if rb is not None:
                m = re.match(r"(?:Error: )?Exit code (\d+)", _text(rb.get("content")))
                a.exit_code = int(m[1]) if m else (None if rb.get("is_error") else 0)
                if a.exit_code is None:
                    a.note = "denied, interrupted or failed before running"
                else:
                    a.ok = True  # it ran; a failing command can still change files
        elif name == "NotebookEdit":
            a.kind, a.note = "unsupported", "NotebookEdit"
        else:
            path = inp.get("file_path", "")
            known = {"before": meta["originalFile"]} if "originalFile" in meta else {}
            if meta.get("originalFile") is None and meta.get("type") != "create":
                known = {}  # large files are logged without their content
            if name == "Write":
                a.ops = [{"op": "write", "path": path, "content": meta.get("content", inp.get("content", "")), **known}]
            else:
                edits = inp.get("edits") or [inp]
                if len(edits) == 1 and "newString" in meta:  # what was applied, after any user tweak
                    edits = [{"old_string": meta["oldString"], "new_string": meta["newString"],
                              "replace_all": meta.get("replaceAll", False)}]
                a.ops = [
                    {"op": "replace", "path": path, "old": e.get("old_string", ""), "new": e.get("new_string", ""),
                     "all": bool(e.get("replace_all")), **(known if i == 0 else {})}
                    for i, e in enumerate(edits)
                ]
            if meta.get("userModified"):
                a.note = "the user changed this edit before accepting it"
        s.actions.append(a)
    return s


def _claude_decision(s: Session, name: str, inp: dict, row: dict, result: dict | None) -> None:
    """A plan the user approved, their answer to a question, or what they said when rejecting a call."""
    if result is None:
        return
    ts, res, text = row.get("timestamp", ""), row.get("toolUseResult"), _text(result.get("content")).strip()
    res = res if isinstance(res, dict) else {}
    if name == "AskUserQuestion":
        answers = res.get("answers")
        if isinstance(answers, dict) and answers:
            s.prompts.append({"ts": ts, "kind": "answer", "text": "\n".join(f"{q}\n-> {a}" for q, a in answers.items())})
    elif name == "ExitPlanMode" and not result.get("is_error"):
        plan = res.get("plan") or inp.get("plan")
        if plan:
            s.prompts.append({"ts": ts, "kind": "plan", "text": plan})
    elif result.get("is_error") and "the user said:" in text:
        said = text.split("the user said:", 1)[1].strip()
        if said:
            s.prompts.append({"ts": ts, "kind": "message", "text": said})


# --- Codex -----------------------------------------------------------------

EXIT = re.compile(r"(?:Process exited with code|Exit code:) (-?\d+)")


HEREDOC = re.compile(r"""\s*(?:cd\s+(\S+)\s*&&\s*)?apply_patch\s*<<\s*['"]?(\w+)['"]?\n(.*)\n\2\s*$""", re.S)


def _codex(rows: list[dict]) -> Session:
    s = Session("codex")
    outputs: dict[str, tuple[str, str]] = {}
    calls: list[tuple[str, str | None, dict]] = []
    done: dict[str, tuple[str, dict]] = {}
    prompts_ev, prompts_msg = [], []
    turn_cwd = None
    for r in rows:
        p, ts = r.get("payload"), r.get("timestamp", "")
        if not isinstance(p, dict):
            continue
        t = p.get("type")
        if r["type"] == "session_meta":
            s.id = s.id or p.get("id", "")
            s.cwd = s.cwd or p.get("cwd")
            turn_cwd = p.get("cwd") or turn_cwd
        elif r["type"] == "turn_context":
            turn_cwd = p.get("cwd") or turn_cwd
        elif t in ("function_call", "custom_tool_call", "local_shell_call"):
            calls.append((ts, turn_cwd, p))
        elif t in ("function_call_output", "custom_tool_call_output"):
            o = p.get("output")
            if isinstance(o, dict):
                o = o.get("content")
            outputs[p["call_id"]] = (ts, o if isinstance(o, str) else _text(o))
        elif t == "item_completed" and isinstance(p.get("item"), dict):
            item = p["item"]
            if item.get("type") in ("CommandExecution", "FileChange"):
                done[item["id"]] = (ts, item)
            elif item.get("type") == "UserMessage":
                prompts_ev.append({"ts": ts, "text": _text(item.get("content")).strip(), "kind": "message"})
        elif t in ("exec_command_end", "patch_apply_end"):
            item = dict(p, type="CommandExecution" if t == "exec_command_end" else "FileChange")
            item.setdefault("status", "completed" if p.get("success", True) else "failed")
            done[p["call_id"]] = (ts, item)
        elif t == "user_message":
            prompts_ev.append({"ts": ts, "text": p.get("message", "").strip(), "kind": "message"})
        elif t == "message" and p.get("role") == "user":
            text = _text(p.get("content")).strip()
            if text and not text.startswith(("<", "# AGENTS.md")):
                prompts_msg.append({"ts": ts, "text": text, "kind": "message"})
        elif t == "message" and p.get("role") == "assistant":
            text = _text(p.get("content")).strip()
            if text:
                s.said.append({"ts": ts, "text": text})
    s.prompts = [p for i, p in enumerate(prompts_ev or prompts_msg)
                 if p["text"] and (i == 0 or p["text"] != (prompts_ev or prompts_msg)[i - 1]["text"])]

    # Completed items say what really happened, so they win over the request
    for id_, (ts, item) in done.items():
        if item["type"] == "FileChange":
            a = Action(id_, "edit", ts, ok=item.get("status") == "completed")
            for path, c in (item.get("changes") or {}).items():
                kind = c.get("type")
                if kind == "add":
                    a.ops.append({"op": "write", "path": path, "content": c.get("content", "")})
                elif kind == "delete":
                    a.ops.append({"op": "delete", "path": path})
                else:
                    a.ops.append({"op": "diff", "path": path, "diff": c.get("unified_diff", ""),
                                  "move_to": c.get("move_path")})
        else:
            a = Action(id_, "shell", ts, item.get("cwd", "").removeprefix("file://") or None)
            a.command = _command(item.get("command"))
            a.output, a.exit_code = item.get("aggregated_output"), item.get("exit_code")
            a.ok = a.exit_code is not None and a.exit_code >= 0  # -1: never started
        s.actions.append(a)
    for ts, cwd, p in calls:
        id_, name = p.get("call_id") or p.get("id"), p.get("name")
        if id_ in done:
            continue
        ts_out, out = outputs.get(id_, (ts, None))
        a = Action(id_, "shell", ts_out, cwd, output=out)
        if p["type"] == "custom_tool_call" and name == "apply_patch":
            _patch_action(a, p.get("input", ""), out)
        elif p["type"] == "local_shell_call":
            act = p.get("action") or {}
            a.command, a.cwd = _command(act.get("command")), act.get("working_directory") or cwd
        elif name in ("shell", "shell_command", "exec_command", "container.exec"):
            try:
                args = json.loads(p.get("arguments") or "{}")
            except json.JSONDecodeError:
                args = {}
            cmd = args.get("cmd") or args.get("command")
            if isinstance(cmd, list) and cmd[:1] == ["apply_patch"]:
                _patch_action(a, cmd[-1], out)
            a.command = _command(cmd)
            a.cwd = _join(cwd, args.get("workdir"))
            if m := HEREDOC.match(a.command):  # Codex runs this form itself; there is no such program
                a.cwd = _join(a.cwd, m[1])
                _patch_action(a, m[3], out)
        elif name == "write_stdin" and '"chars"' in (p.get("arguments") or ""):
            try:
                if not json.loads(p["arguments"]).get("chars"):
                    continue  # an empty write only polls for output
            except json.JSONDecodeError:
                pass
            a.kind, a.note = "unsupported", "typed input into a running command"
        elif name and name.startswith("mcp__"):
            a.kind, a.note = "unsupported", name
        else:
            continue
        if a.kind == "shell":
            m = EXIT.search(out or "")
            if not m:
                m = re.search(r'"exit_code":\s*(-?\d+)', out or "")
            a.exit_code = int(m[1]) if m else None
            a.ok = m is not None
            if not m:
                a.note = "denied, interrupted or failed before running"
        s.actions.append(a)
    return s


def _patch_action(a: Action, patch: str, out: str | None) -> None:
    from .patches import PatchError, parse_apply_patch

    a.kind = "edit"
    m = EXIT.search(out or "")
    a.ok = (m[1] == "0") if m else ("Success" in (out or "") or '"exit_code":0' in (out or ""))
    try:
        for o in parse_apply_patch(patch):
            if o["op"] == "add":
                a.ops.append({"op": "write", "path": o["path"], "content": o["content"]})
            elif o["op"] == "delete":
                a.ops.append({"op": "delete", "path": o["path"]})
            else:
                a.ops.append({"op": "chunks", "path": o["path"], "chunks": o["chunks"], "move_to": o["move_to"]})
    except PatchError as e:
        a.ok, a.note = False, f"unreadable patch: {e}"


def _command(cmd) -> str:
    if isinstance(cmd, list):
        if len(cmd) == 3 and re.search(r"(^|/)(ba|z|da)?sh$", cmd[0]) and cmd[1] in ("-lc", "-c"):
            return cmd[2]
        import shlex

        return shlex.join(cmd)
    return cmd or ""


def _join(base: str | None, sub: str | None) -> str | None:
    if not sub:
        return base
    return str(Path(base or "/") / sub)
