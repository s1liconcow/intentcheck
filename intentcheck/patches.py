"""Pure text-patching helpers: unified diffs and Codex's apply_patch format."""

import re


class PatchError(Exception):
    pass


HUNK = re.compile(r"@@ -(\d+)(?:,(\d+))? \+(\d+)(?:,(\d+))? @@")


def apply_unified(text: str, diff: str) -> str:
    """Apply a single-file unified diff. Context and removed lines must match exactly."""
    src = text.splitlines(keepends=True)
    out, pos = [], 0
    lines = diff.splitlines(keepends=True)
    i = 0
    while i < len(lines):
        m = HUNK.match(lines[i])
        if not m:
            i += 1
            continue
        old_start, old_len = int(m[1]), int(m[2] or 1)
        new_len = int(m[4] or 1)
        start = old_start if old_len == 0 else old_start - 1
        if start < pos or start > len(src):
            raise PatchError(f"hunk out of range: {lines[i].strip()}")
        out += src[pos:start]
        pos = start
        i += 1
        while i < len(lines) and (old_len > 0 or new_len > 0):
            tag, body = lines[i][:1], lines[i][1:]
            if lines[i] in ("\n", "\r\n"):  # some writers strip the space of a blank context line
                tag, body = " ", lines[i]
            i += 1
            if i < len(lines) and lines[i].startswith("\\"):
                body = body.rstrip("\n")
                i += 1
            if tag in " -":
                if pos >= len(src) or src[pos] != body:
                    raise PatchError(f"context mismatch at line {pos + 1}")
                if tag == " ":
                    out.append(body)
                    new_len -= 1
                pos += 1
                old_len -= 1
            elif tag == "+":
                out.append(body)
                new_len -= 1
            else:
                raise PatchError(f"unexpected diff line: {lines[i - 1]!r}")
        if old_len or new_len:
            raise PatchError("truncated hunk")
    return "".join(out + src[pos:])


def parse_apply_patch(patch: str) -> list[dict]:
    """Parse '*** Begin Patch' text into [{op, path, move_to, content, chunks}]."""
    ops: list[dict] = []
    lines = patch.strip("\n").split("\n")
    try:
        start = next(i for i, l in enumerate(lines) if l.strip() == "*** Begin Patch")
    except StopIteration:
        raise PatchError("no '*** Begin Patch' marker") from None
    cur: dict | None = None
    for line in lines[start + 1 :]:
        if line.strip() == "*** End Patch":
            break
        if m := re.match(r"\*\*\* (Add|Update|Delete) File: (.+)", line):
            cur = {"op": m[1].lower(), "path": m[2].strip(), "move_to": None, "content": "", "chunks": []}
            ops.append(cur)
        elif cur is None:
            raise PatchError(f"unexpected line: {line!r}")
        elif m := re.match(r"\*\*\* Move to: (.+)", line):
            cur["move_to"] = m[1].strip()
        elif line.strip() == "*** End of File":
            if cur["chunks"]:
                cur["chunks"][-1]["eof"] = True
        elif cur["op"] == "add":
            if not line.startswith("+"):
                raise PatchError(f"add-file line without '+': {line!r}")
            cur["content"] += line[1:] + "\n"
        elif cur["op"] == "update":
            if line.startswith("@@"):
                cur["chunks"].append({"anchor": line[2:].strip(), "old": [], "new": [], "eof": False})
                continue
            if not cur["chunks"]:
                cur["chunks"].append({"anchor": "", "old": [], "new": [], "eof": False})
            tag, body = (line[0], line[1:]) if line else (" ", "")
            if tag not in " -+":
                raise PatchError(f"unexpected line: {line!r}")
            if tag in " -":
                cur["chunks"][-1]["old"].append(body)
            if tag in " +":
                cur["chunks"][-1]["new"].append(body)
    return ops


def _seek(lines: list[str], want: list[str], start: int, eof: bool) -> int:
    """Codex matches exactly first, then ignoring trailing, then surrounding whitespace."""
    if not want:
        return len(lines) if eof else start
    last = len(lines) - len(want)
    for norm in (lambda s: s, str.rstrip, str.strip):
        target = [norm(w) for w in want]
        positions = ([last] if eof and last >= start else []) + list(range(start, last + 1))
        for i in positions:
            if [norm(l) for l in lines[i : i + len(want)]] == target:
                return i
    raise PatchError(f"could not find: {want[0]!r}")


def apply_chunks(text: str, chunks: list[dict]) -> str:
    lines = text.split("\n")
    if lines and lines[-1] == "":
        lines.pop()
    pos = 0
    for c in chunks:
        if c["anchor"]:
            pos = _seek(lines, [c["anchor"]], pos, False) + 1
        if not c["old"] and not c["anchor"]:
            i = len(lines)  # a pure insertion with no context goes at the end of the file
        else:
            i = _seek(lines, c["old"], pos, c["eof"])
        lines[i : i + len(c["old"])] = c["new"]
        pos = i + len(c["new"])
    return "\n".join(lines) + "\n" if lines else ""
