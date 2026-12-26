"""Shared TypeScript / JavaScript lexical scanning helpers (comments, strings, templates, regex, balanced brackets)."""

from __future__ import annotations

import re

_REGEX_PREV_KEYWORDS = frozenset({"return", "throw", "case", "typeof", "void", "delete", "await", "in", "of", "yield", "else", "do"})
_REGEX_PREV_PUNCT = frozenset({"(", ",", "=", ":", "[", "!", "&", "|", "?", "{", "}", ";", "~", "^", "+", "-", "*", "%", "<", ">"})


def _is_regex_start(text: str, slash_idx: int) -> bool:
    """Heuristic: `/` starts a JS regex literal when preceded by an operator/delimiter/keyword, not a value."""
    if slash_idx + 1 >= len(text) or text[slash_idx + 1] in ("/", "*"):
        return False
    j = slash_idx - 1
    while j >= 0 and text[j].isspace():
        j -= 1
    if j < 0:
        return True
    prev = text[j]
    if prev in _REGEX_PREV_PUNCT:
        return True
    m_kw = re.search(r"([A-Za-z_$][\w$]*)$", text[max(0, j - 16) : j + 1])
    if m_kw and m_kw.group(1) in _REGEX_PREV_KEYWORDS:
        return True
    return False


def _skip_regex_literal(text: str, slash_idx: int) -> int:
    """Return index of closing `/` of a JS regex literal, or `slash_idx` if unclosed on same line."""
    i = slash_idx + 1
    n = len(text)
    in_class = False
    while i < n and text[i] != "\n":
        ch = text[i]
        if ch == "\\" and i + 1 < n:
            i += 2
            continue
        if ch == "[":
            in_class = True
        elif ch == "]":
            in_class = False
        elif ch == "/" and not in_class:
            return i
        i += 1
    return slash_idx


def strip_ts_comments(src: str) -> str:
    """Replace comments with spaces while preserving newlines, regex literals, strings, and template `${...}` nesting."""
    out: list[str] = []
    i = 0
    n = len(src)
    in_str: str | None = None
    tmpl_brace_stack: list[int] = []

    while i < n:
        ch = src[i]
        if in_str is not None:
            if ch == "\\" and i + 1 < n:
                out.append(ch)
                out.append(src[i + 1])
                i += 2
                continue
            if in_str == "`" and ch == "$" and i + 1 < n and src[i + 1] == "{":
                out.append("${")
                tmpl_brace_stack.append(0)
                in_str = None
                i += 2
                continue
            out.append(ch)
            if ch == in_str:
                in_str = None
            i += 1
            continue

        if tmpl_brace_stack:
            if ch == "{":
                tmpl_brace_stack[-1] += 1
                out.append(ch)
                i += 1
                continue
            if ch == "}":
                if tmpl_brace_stack[-1] == 0:
                    tmpl_brace_stack.pop()
                    in_str = "`"
                    out.append(ch)
                    i += 1
                    continue
                tmpl_brace_stack[-1] -= 1
                out.append(ch)
                i += 1
                continue

        if ch in ("'", '"', "`"):
            in_str = ch
            out.append(ch)
            i += 1
            continue

        if ch == "/" and i + 1 < n and src[i + 1] == "/":
            while i < n and src[i] != "\n":
                out.append(" ")
                i += 1
            continue

        if ch == "/" and i + 1 < n and src[i + 1] == "*":
            out.append("  ")
            i += 2
            while i < n and not (src[i] == "*" and i + 1 < n and src[i + 1] == "/"):
                out.append("\n" if src[i] == "\n" else " ")
                i += 1
            if i < n:
                out.append("  ")
                i += 2
            continue

        if ch == "/" and _is_regex_start(src, i):
            end_rx = _skip_regex_literal(src, i)
            if end_rx > i:
                out.append(src[i : end_rx + 1])
                i = end_rx + 1
                continue

        out.append(ch)
        i += 1

    return "".join(out)


def compute_ts_string_spans(text: str) -> list[tuple[int, int]]:
    """Return sorted [(start, end)] intervals of all string, template-text, and regex literals.

    Inside template literals `` `...${expr}...` ``, only the literal text chunks are recorded as spans;
    expressions inside `${...}` remain code (with their own nested strings/regex tracked normally).
    """
    spans: list[tuple[int, int]] = []
    i = 0
    n = len(text)
    tmpl_brace_stack: list[int] = []
    in_tmpl = False
    tmpl_seg_start = 0

    while i < n:
        ch = text[i]
        if in_tmpl:
            if ch == "\\" and i + 1 < n:
                i += 2
                continue
            if ch == "$" and i + 1 < n and text[i + 1] == "{":
                if i > tmpl_seg_start:
                    spans.append((tmpl_seg_start, i - 1))
                tmpl_brace_stack.append(0)
                in_tmpl = False
                i += 2
                continue
            if ch == "`":
                spans.append((tmpl_seg_start, i))
                in_tmpl = False
                i += 1
                continue
            i += 1
            continue

        if tmpl_brace_stack:
            if ch == "{":
                tmpl_brace_stack[-1] += 1
                i += 1
                continue
            if ch == "}":
                if tmpl_brace_stack[-1] == 0:
                    tmpl_brace_stack.pop()
                    in_tmpl = True
                    tmpl_seg_start = i + 1
                    i += 1
                    continue
                tmpl_brace_stack[-1] -= 1
                i += 1
                continue

        if ch in ("'", '"'):
            quote = ch
            start = i
            i += 1
            while i < n:
                c = text[i]
                if c == "\\" and i + 1 < n:
                    i += 2
                    continue
                if c == quote:
                    spans.append((start, i))
                    i += 1
                    break
                i += 1
            continue

        if ch == "`":
            in_tmpl = True
            tmpl_seg_start = i
            i += 1
            continue

        if ch == "/" and _is_regex_start(text, i):
            end_rx = _skip_regex_literal(text, i)
            if end_rx > i:
                spans.append((i, end_rx))
                i = end_rx + 1
                continue

        i += 1

    return spans


def in_ts_spans(pos: int, spans: list[tuple[int, int]]) -> bool:
    lo, hi = 0, len(spans) - 1
    while lo <= hi:
        mid = (lo + hi) // 2
        s, e = spans[mid]
        if pos < s:
            hi = mid - 1
        elif pos > e:
            lo = mid + 1
        else:
            return True
    return False


def extract_balanced(text: str, open_idx: int, open_ch: str, close_ch: str) -> tuple[str | None, int]:
    """Extract balanced `(open_ch ... close_ch)` substring, respecting strings, template `${...}`, and regex literals."""
    if open_idx < 0 or open_idx >= len(text) or text[open_idx] != open_ch:
        return None, open_idx
    depth = 0
    in_str: str | None = None
    tmpl_brace_stack: list[int] = []
    i = open_idx
    n = len(text)
    while i < n:
        ch = text[i]
        if in_str is not None:
            if ch == "\\" and i + 1 < n:
                i += 2
                continue
            if in_str == "`" and ch == "$" and i + 1 < n and text[i + 1] == "{":
                tmpl_brace_stack.append(0)
                in_str = None
                i += 2
                continue
            if ch == in_str:
                in_str = None
            i += 1
            continue

        if tmpl_brace_stack:
            if ch == "{":
                tmpl_brace_stack[-1] += 1
                i += 1
                continue
            if ch == "}":
                if tmpl_brace_stack[-1] == 0:
                    tmpl_brace_stack.pop()
                    in_str = "`"
                    i += 1
                    continue
                tmpl_brace_stack[-1] -= 1
                i += 1
                continue

        if ch in ("'", '"', "`"):
            in_str = ch
            i += 1
            continue
        if ch == "/" and _is_regex_start(text, i):
            end_rx = _skip_regex_literal(text, i)
            if end_rx > i:
                i = end_rx + 1
                continue
        if ch == open_ch:
            depth += 1
        elif ch == close_ch:
            if close_ch == ">" and i > 0 and text[i - 1] == "=":
                i += 1
                continue
            depth -= 1
            if depth == 0:
                return text[open_idx + 1 : i], i
        i += 1
    return None, n


def _split_top_level(text: str, seps: set[str]) -> list[str]:
    """Split text at top-level separators, respecting brackets, strings, template `${...}`, and regex literals."""
    chunks: list[str] = []
    cur: list[str] = []
    depth = 0
    in_str: str | None = None
    tmpl_brace_stack: list[int] = []
    i = 0
    n = len(text)
    while i < n:
        ch = text[i]
        if in_str is not None:
            cur.append(ch)
            if ch == "\\" and i + 1 < n:
                cur.append(text[i + 1])
                i += 2
                continue
            if in_str == "`" and ch == "$" and i + 1 < n and text[i + 1] == "{":
                cur.append("{")
                tmpl_brace_stack.append(0)
                in_str = None
                i += 2
                continue
            if ch == in_str:
                in_str = None
            i += 1
            continue

        if tmpl_brace_stack:
            if ch == "{":
                tmpl_brace_stack[-1] += 1
                cur.append(ch)
                i += 1
                continue
            if ch == "}":
                if tmpl_brace_stack[-1] == 0:
                    tmpl_brace_stack.pop()
                    in_str = "`"
                    cur.append(ch)
                    i += 1
                    continue
                tmpl_brace_stack[-1] -= 1
                cur.append(ch)
                i += 1
                continue

        if ch in ("'", '"', "`"):
            in_str = ch
            cur.append(ch)
            i += 1
            continue
        if ch == "/" and _is_regex_start(text, i):
            end_rx = _skip_regex_literal(text, i)
            if end_rx > i:
                cur.append(text[i : end_rx + 1])
                i = end_rx + 1
                continue
        if ch in ("{", "(", "[", "<"):
            depth += 1
        elif ch in ("}", ")", "]", ">"):
            if ch == ">" and i > 0 and text[i - 1] == "=":
                pass
            elif depth > 0:
                depth -= 1
        if depth == 0 and not tmpl_brace_stack and ch in seps:
            chunks.append("".join(cur))
            cur = []
        else:
            cur.append(ch)
        i += 1
    if cur:
        chunks.append("".join(cur))
    return chunks
