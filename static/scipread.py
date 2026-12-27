"""Minimal protobuf reader of SCIP indexes (no dependencies).  Roles: Definition=1 Import=2 WriteAccess=4 ReadAccess=8 Generated=16 Test=32."""


def _varint(b, i):
    r = s = 0
    while True:
        c = b[i]; i += 1
        r |= (c & 0x7f) << s
        if c < 0x80: return r, i
        s += 7


def _fields(b):
    i, n = 0, len(b)
    while i < n:
        k, i = _varint(b, i)
        f, w = k >> 3, k & 7
        if w == 0: v, i = _varint(b, i)
        elif w == 2:
            l, i = _varint(b, i); v = b[i:i + l]; i += l
        elif w == 1: v = b[i:i + 8]; i += 8
        elif w == 5: v = b[i:i + 4]; i += 4
        else: raise ValueError('wire type %d' % w)
        yield f, w, v


def _packed(b):
    out, i = [], 0
    while i < len(b):
        v, i = _varint(b, i); out.append(v)
    return out


def read_index(path):
    """-> {relative_path: {'occ': [(line, c0, c1, symbol, roles, enclosing|None)], 'syms': {symbol: {'impl': [syms], 'kind': int, 'name': str}}}}"""
    data = open(path, 'rb').read()
    docs = {}
    for f, w, v in _fields(data):
        if f != 2: continue
        rel, occs, syms = None, [], {}
        for f2, w2, v2 in _fields(v):
            if f2 == 1: rel = v2.decode('utf8', 'replace')
            elif f2 == 2:
                rng, sym, roles, enc = [], '', 0, None
                for f3, w3, v3 in _fields(v2):
                    if f3 == 1: rng = _packed(v3) if w3 == 2 else [v3]
                    elif f3 == 2: sym = v3.decode('utf8', 'replace')
                    elif f3 == 3: roles = v3
                    elif f3 == 7: enc = _packed(v3)
                    elif f3 in (8, 9):   # typed ranges (newer indexers, e.g. scip-go 0.2.x): single-line {line, start, end}, multi-line {sl, sc, el, ec}
                        d = {a: b for a, _, b in _fields(v3)}
                        rng = [d.get(1, 0), d.get(2, 0), d.get(1, 0), d.get(3, 0)] if f3 == 8 else [d.get(1, 0), d.get(2, 0), d.get(3, 0), d.get(4, 0)]
                if len(rng) == 3: rng = [rng[0], rng[1], rng[0], rng[2]]
                if len(rng) == 4: occs.append((rng[0], rng[1], rng[2], rng[3], sym, roles, enc))
            elif f2 == 3:
                s, impl, kind, name = '', [], 0, ''
                for f3, w3, v3 in _fields(v2):
                    if f3 == 1: s = v3.decode('utf8', 'replace')
                    elif f3 == 4:
                        rs, isimpl, isdef = '', False, False
                        for f4, w4, v4 in _fields(v3):
                            if f4 == 1: rs = v4.decode('utf8', 'replace')
                            elif f4 == 3 and v4: isimpl = True
                        if isimpl: impl.append(rs)
                    elif f3 == 5: kind = v3
                    elif f3 == 6: name = v3.decode('utf8', 'replace')
                syms[s] = {'impl': impl, 'kind': kind, 'name': name}
        if rel is not None:
            if rel in docs:
                docs[rel]['occ'] += occs; docs[rel]['syms'].update(syms)
            else:
                docs[rel] = {'occ': occs, 'syms': syms}
    return docs
