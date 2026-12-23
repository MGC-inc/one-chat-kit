"""agent.yaml without installing anything.

With PyYAML installed it is used as is. Without it, this reads and writes the part of YAML the kit's own files use:
nested maps and lists, [a, b] and {a: b}, quoted text, comments, and the block texts | and >. Anything else is an error
with its line, never a silent guess.
"""
from __future__ import annotations

import json
import os
import re
from typing import Any, List, Tuple

try:
    if os.environ.get("ONE_CHAT_NO_PYYAML"):
        raise ImportError
    import yaml as _real
except ImportError:
    _real = None

YAMLError = _real.YAMLError if _real else ValueError
_KEY = re.compile(r"""^("(?:[^"\\]|\\.)*"|'(?:[^']|'')*'|[^\s#\[\]{},"'&*!|>%@`-][^#]*?|-[^\s][^#]*?)\s*:(?:\s+|$)""")


def safe_load(text: str) -> Any:
    if _real:
        return _real.safe_load(text)
    return _Reader(text).read()


def safe_dump(data: Any, sort_keys: bool = False, allow_unicode: bool = True, **_: Any) -> str:
    if _real:
        return _real.safe_dump(data, sort_keys=sort_keys, allow_unicode=allow_unicode)
    return "\n".join(_dump(data, 0)) + "\n"


# ---------------------------------------------------------------- reading
def _strip_comment(line: str) -> str:
    quote = ""
    for i, c in enumerate(line):
        if quote:
            if c == quote and not (quote == '"' and line[i - 1] == "\\"):
                quote = ""
        elif c in "\"'" and (i == 0 or line[i - 1] in " [{,:"):
            quote = c
        elif c == "#" and (i == 0 or line[i - 1] in " \t"):
            return line[:i].rstrip()
    return line.rstrip()


def _scalar(raw: str) -> Any:
    raw = raw.strip()
    if raw[:1] == '"':
        return json.loads(raw, strict=False)
    if raw[:1] == "'":
        return raw[1:-1].replace("''", "'")
    if raw in ("", "~", "null", "Null", "NULL"):
        return None
    if raw in ("true", "True", "TRUE"):
        return True
    if raw in ("false", "False", "FALSE"):
        return False
    if re.fullmatch(r"[-+]?(0|[1-9]\d*)", raw):
        return int(raw)
    if re.fullmatch(r"[-+]?\d+\.\d*", raw):
        return float(raw)
    return raw


def _fold(parts: List[str], newline: str = "\n") -> str:
    """Wrapped lines become one; an empty line is a real line break."""
    out = parts[0]
    broke = False
    for part in parts[1:]:
        if not part:
            out, broke = out + newline, True
        else:
            out, broke = out + ("" if broke else " ") + part, False
    return out


class _Flow:
    """[a, b] and {a: b}, nested."""

    def __init__(self, text: str):
        self.t, self.i = text, 0

    def space(self) -> None:
        while self.i < len(self.t) and self.t[self.i] in " \n\t":
            self.i += 1

    def value(self) -> Any:
        self.space()
        c = self.t[self.i:self.i + 1]
        if c == "[":
            self.i += 1
            out: List[Any] = []
            while True:
                self.space()
                if self.t[self.i] == "]":
                    self.i += 1
                    return out
                out.append(self.value())
                self.comma("]")
        if c == "{":
            self.i += 1
            found = {}
            while True:
                self.space()
                if self.t[self.i] == "}":
                    self.i += 1
                    return found
                key = self.word(":")
                self.space()
                if self.t[self.i] != ":":
                    raise ValueError(f"':' missing in {self.t!r}")
                self.i += 1
                found[key] = self.value()
                self.comma("}")
        return self.word("")

    def comma(self, end: str) -> None:
        self.space()
        if self.t[self.i] == ",":
            self.i += 1
        elif self.t[self.i] != end:
            raise ValueError(f"',' missing in {self.t!r}")

    def word(self, stop: str) -> Any:
        quoted = re.compile(r'"(?:[^"\\]|\\.)*"|\'(?:[^\']|\'\')*\'').match(self.t, self.i)
        if quoted:
            self.i = quoted.end()
            return _scalar(quoted.group())
        start = self.i
        while self.i < len(self.t) and self.t[self.i] not in ",]}":
            if self.t[self.i] == ":" and self.t[self.i + 1:self.i + 2] in (" ", "", "\n"):
                break
            self.i += 1
        return _scalar(self.t[start:self.i])


class _Reader:
    def __init__(self, text: str):
        self.raw = text.splitlines()
        self.n = 0

    def fail(self, why: str) -> None:
        raise ValueError(f"line {self.n + 1}: {why}: {self.raw[self.n] if self.n < len(self.raw) else ''}")

    def peek(self) -> Tuple[int, str]:
        while self.n < len(self.raw):
            line = _strip_comment(self.raw[self.n])
            if line.strip() and line.strip() != "---":
                return len(line) - len(line.lstrip()), line.strip()
            self.n += 1
        return -1, ""

    def read(self) -> Any:
        indent, line = self.peek()
        if indent < 0:
            return None
        value = self.block(indent)
        if self.peek()[0] >= 0:
            self.fail("unexpected indentation")
        return value

    def block(self, indent: int) -> Any:
        line = self.peek()[1]
        if line == "-" or line.startswith("- "):
            return self.items(indent)
        if _KEY.match(line):
            return self.mapping(indent)
        self.n += 1
        return self.inline(line, indent - 1)

    def items(self, indent: int) -> List[Any]:
        out = []
        while True:
            at, line = self.peek()
            if at != indent or not (line == "-" or line.startswith("- ")):
                return out
            rest = line[1:].strip()
            if not rest:
                self.n += 1
                inner = self.peek()[0]
                out.append(self.block(inner) if inner > indent else None)
            elif _KEY.match(rest) and rest[0] not in "[{":
                # "- key: value": the rest of the map is indented to where the key starts
                raw = self.raw[self.n]
                self.raw[self.n] = raw.replace("-", " ", 1)
                out.append(self.mapping(self.peek()[0]))
            else:
                self.n += 1
                out.append(self.inline(rest, indent))

    def mapping(self, indent: int) -> dict:
        out: dict = {}
        while True:
            at, line = self.peek()
            if at != indent or line.startswith("- "):
                if at > indent:
                    self.fail("unexpected indentation")
                return out
            match = _KEY.match(line)
            if not match:
                self.fail("'key: value' expected")
            key, rest = _scalar(match.group(1)), line[match.end():].strip()
            self.n += 1
            if rest:
                out[key] = self.inline(rest, indent)
                continue
            inner, following = self.peek()
            same = inner == indent and (following == "-" or following.startswith("- "))
            out[key] = self.block(inner) if inner > indent or same else None

    def inline(self, rest: str, indent: int) -> Any:
        """A value that starts on the key's own line; it may go on below, further in."""
        if re.fullmatch(r"[|>][-+]?", rest):
            return self.text(rest, indent)
        if rest[0] in "&*!%@`":
            self.n -= 1
            self.fail("not supported here")
        if rest[0] in "[{":
            while True:
                try:
                    flow = _Flow(rest)
                    value = flow.value()
                    if flow.t[flow.i:].strip():
                        raise ValueError(f"text after the value: {rest!r}")
                    return value
                except IndexError:   # not closed yet: take the next line too
                    if self.peek()[0] < 0:
                        raise ValueError(f"not closed: {rest!r}")
                    rest += " " + self.peek()[1]
                    self.n += 1
        parts = [rest]
        if rest[0] in "\"'":
            closed = re.compile(r'"(?:[^"\\]|\\.)*"$|\'(?:[^\']|\'\')*\'$')
            while not closed.match(" ".join(parts)) and self.n < len(self.raw):
                parts.append(self.raw[self.n].strip())
                self.n += 1
            return _scalar(_fold(parts, "\\n" if rest[0] == '"' else "\n"))
        while True:
            before = self.n
            if self.peek()[0] <= indent:
                break
            parts += [""] * sum(not l.strip() for l in self.raw[before:self.n])
            parts.append(self.peek()[1])
            self.n += 1
        return _scalar(rest) if len(parts) == 1 else _fold(parts)

    def text(self, style: str, indent: int) -> str:
        lines: List[str] = []
        while self.n < len(self.raw):
            line = self.raw[self.n]
            if line.strip() and len(line) - len(line.lstrip()) <= indent:
                break
            lines.append(line)
            self.n += 1
        depth = min((len(l) - len(l.lstrip()) for l in lines if l.strip()), default=0)
        lines = [l[depth:].rstrip("\r") for l in lines]
        while lines and not lines[-1].strip():
            lines.pop()
        if style[0] == "|":
            body = "\n".join(lines)
        else:
            body = ""
            for i, l in enumerate(lines):
                body += ("" if i == 0 or body.endswith("\n") else (" " if l else "")) + (l or "\n")
        return body if style.endswith("-") or not body else body + "\n"


# ---------------------------------------------------------------- writing
def _word(value: Any) -> str:
    if value is None:
        return "null"
    if isinstance(value, bool):
        return "true" if value else "false"
    if isinstance(value, (int, float)):
        return str(value)
    text = str(value)
    plain = re.fullmatch(r"[^\s\-?:,\[\]{}#&*!|>'\"%@`=][^\n\t]*", text) and text == text.strip()
    if plain and ": " not in text and " #" not in text and not text.endswith(":") and _scalar(text) == text \
            and not re.match(r"(?i)(yes|no|on|off|y|n)$|[\d.+-]", text):
        return text
    return json.dumps(text, ensure_ascii=False)


def _dump(data: Any, depth: int) -> List[str]:
    pad = "  " * depth
    if isinstance(data, dict) and data:
        out = []
        for key, value in data.items():
            if isinstance(value, (dict, list)) and value:
                out += [f"{pad}{_word(key)}:", *_dump(value, depth + 1)]
            elif isinstance(value, str) and "\n" in value.strip("\n") and not re.search(r"[ \t]\n|\t|^\s|\n\n$", value):
                style = "|" if value.endswith("\n") else "|-"
                out += [f"{pad}{_word(key)}: {style}", *[f"{pad}  {l}" if l else "" for l in value.rstrip("\n").split("\n")]]
            else:
                out.append(f"{pad}{_word(key)}: {_dump(value, 0)[0]}")
        return out
    if isinstance(data, list) and data:
        out = []
        for value in data:
            if isinstance(value, (dict, list)) and value:
                inner = _dump(value, depth + 1)
                out += [f"{pad}- {inner[0].strip()}", *inner[1:]]
            else:
                out.append(f"{pad}- {_dump(value, 0)[0]}")
        return out
    return [pad + ("{}" if data == {} and isinstance(data, dict) else "[]" if isinstance(data, list) else _word(data))]
