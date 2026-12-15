"""Tiny TOML reader (python>=3.8, stdlib only): tomllib/tomli when present, else a subset parser
(tables, array tables, dotted keys, strings, numbers, bools, multi-line arrays, inline tables).
Good enough for pyproject.toml / Cargo.toml / rust-toolchain.toml inference; never raises (returns {} on failure)."""
import re


def loads(text):
    try:
        import tomllib
        return tomllib.loads(text)
    except ImportError:
        pass
    try:
        import tomli
        return tomli.loads(text)
    except ImportError:
        pass
    try:
        return _parse(text)
    except Exception:
        return {}


def _strip_comment(s):
    out, q = [], None
    i = 0
    while i < len(s):
        c = s[i]
        if q:
            if c == "\\" and q == '"':
                out.append(s[i:i + 2]); i += 2; continue
            if c == q:
                q = None
        elif c in "\"'":
            q = c
        elif c == "#":
            break
        out.append(c); i += 1
    return "".join(out).rstrip()


def _split_top(s, sep=","):
    parts, depth, q, cur = [], 0, None, []
    i = 0
    while i < len(s):
        c = s[i]
        if q:
            if c == "\\" and q == '"':
                cur.append(s[i:i + 2]); i += 2; continue
            if c == q:
                q = None
        elif c in "\"'":
            q = c
        elif c in "[{":
            depth += 1
        elif c in "]}":
            depth -= 1
        elif c == sep and depth == 0:
            parts.append("".join(cur)); cur = []; i += 1; continue
        cur.append(c); i += 1
    if "".join(cur).strip():
        parts.append("".join(cur))
    return parts


def _key(k):
    k = k.strip()
    if len(k) >= 2 and k[0] in "\"'" and k[-1] == k[0]:
        return k[1:-1]
    return k


def _dotted(s):
    parts, q, cur = [], None, []
    for c in s.strip():
        if q:
            cur.append(c)
            if c == q:
                q = None
        elif c in "\"'":
            q = c; cur.append(c)
        elif c == ".":
            parts.append(_key("".join(cur))); cur = []
        else:
            cur.append(c)
    parts.append(_key("".join(cur)))
    return parts


def _value(v):
    v = v.strip()
    if v.startswith('"""') or v.startswith("'''"):
        return v[3:-3]
    if v[:1] == '"':
        return bytes(v[1:-1], "utf-8").decode("unicode_escape") if "\\" in v else v[1:-1]
    if v[:1] == "'":
        return v[1:-1]
    if v == "true":
        return True
    if v == "false":
        return False
    if v[:1] == "[":
        return [_value(x) for x in _split_top(v[1:-1].strip())]
    if v[:1] == "{":
        d = {}
        for kv in _split_top(v[1:-1].strip()):
            k, _, val = kv.partition("=")
            _set(d, _dotted(k), _value(val))
        return d
    try:
        return int(v.replace("_", ""))
    except ValueError:
        try:
            return float(v)
        except ValueError:
            return v


def _set(d, path, val):
    for p in path[:-1]:
        d = d.setdefault(p, {})
        if isinstance(d, list):
            d = d[-1]
    d[path[-1]] = val


def _parse(text):
    root, cur = {}, None
    cur = root
    lines = text.splitlines()
    i = 0
    while i < len(lines):
        raw = _strip_comment(lines[i]); i += 1
        s = raw.strip()
        if not s:
            continue
        m = re.match(r"^\[\[(.+)\]\]$", s)
        if m:
            path = _dotted(m.group(1)); d = root
            for p in path[:-1]:
                d = d.setdefault(p, {})
                if isinstance(d, list):
                    d = d[-1]
            d.setdefault(path[-1], []).append({})
            cur = d[path[-1]][-1]; continue
        m = re.match(r"^\[(.+)\]$", s)
        if m:
            path = _dotted(m.group(1)); d = root
            for p in path:
                d = d.setdefault(p, {})
                if isinstance(d, list):
                    d = d[-1]
            cur = d; continue
        k, eq, v = s.partition("=")
        if not eq:
            continue
        v = v.strip()
        if v.startswith(('"""', "'''")) and not (len(v) >= 6 and v.endswith(v[:3])):
            buf = [v]
            while i < len(lines):
                buf.append(lines[i]); i += 1
                if buf[-1].rstrip().endswith(v[:3]):
                    break
            v = "\n".join(buf)
        else:
            depth = sum(v.count(c) for c in "[{") - sum(v.count(c) for c in "]}")
            while depth > 0 and i < len(lines):
                nxt = _strip_comment(lines[i]); i += 1
                v += " " + nxt.strip()
                depth = sum(v.count(c) for c in "[{") - sum(v.count(c) for c in "]}")
        _set(cur, _dotted(k), _value(v))
    return root
