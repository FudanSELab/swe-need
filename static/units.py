"""Cut the production diff of a PR into hunk units (one per hunk; a new/deleted file = one unit, long new files and long hunks
are cut at declarations like v3 prep.py; 12-01: hunks that also remove lines and pure removals too)."""
import re, subprocess
from common import excluded, lang_of_path
from tsdefs import COMMENT
import tsdefs

IMPORTISH = {'import_statement', 'import_declaration', 'use_declaration', 'package_clause', 'import_from_statement',
             'future_import_statement', 'comment', 'line_comment', 'block_comment', 'extern_crate_declaration', 'mod_item_decl',
             'shebang', 'hash_bang_line', 'expression_statement_str'}
CONTAINERS = {'class', 'struct', 'impl', 'trait', 'interface', 'enum', 'mod'}
SPLIT_FILE_MIN, SPLIT_HUNK_MIN, SPLIT_CLASS_MIN, SMALL = 80, 40, 60, 6


def git(gd, *args, binary=False, check=True):
    r = subprocess.run(['git', '--git-dir', gd] + list(args), capture_output=True, text=not binary)
    if check and r.returncode: raise RuntimeError('git %s: %s' % (args[:2], r.stderr[:300]))
    return r.stdout


def parse_diff(raw):
    """-> list of file dicts {path, old_path, status, hunks:[{added:[new line nos], removed:int, lo, hi, text, new_lines:{no:text}}]}"""
    files = []
    for block in filter(None, re.split(r'(?m)^(?=diff --git )', raw)):
        m = re.match(r'diff --git a/(\S+) b/(\S+)', block)
        if not m: continue
        f = {'path': m.group(2), 'old_path': m.group(1), 'status': 'M', 'hunks': [], 'binary': 'Binary files' in block or 'GIT binary patch' in block}
        if re.search(r'^new file mode', block, re.M): f['status'] = 'A'
        elif re.search(r'^deleted file mode', block, re.M): f['status'] = 'D'
        elif re.search(r'^rename from', block, re.M): f['status'] = 'R'
        parts = re.split(r'(?m)^(?=@@ )', block)
        for p in parts[1:]:
            hm = re.match(r'@@ -(\d+)(?:,(\d+))? \+(\d+)(?:,(\d+))? @@', p)
            if not hm: continue
            nl = int(hm.group(3)); cnt = int(hm.group(4) if hm.group(4) is not None else 1)
            added, removed, newtxt, ln, del_at, oln, del_old = [], 0, {}, nl, [], int(hm.group(1)), []
            for l in p.split('\n')[1:]:
                if l.startswith('+'): added.append(ln); newtxt[ln] = l[1:]; ln += 1
                elif l.startswith('-'): removed += 1; del_at.append(ln); del_old.append(oln); oln += 1
                elif l.startswith('\\'): pass
                else: ln += 1; oln += 1
            f['hunks'].append({'added': added, 'removed': removed, 'lo': nl, 'hi': nl + max(cnt, 1) - 1, 'text': p.rstrip('\n'), 'new_lines': newtxt,
                               'old_lo': int(hm.group(1)), 'del_at': del_at, 'del_old': del_old})
        files.append(f)
    return files


def _nonblank(lines, lo, hi): return sum(1 for i in range(lo, hi + 1) if lines[i].strip()) if lines else hi - lo + 1


def _fold(chunks, lines):
    """chunks: list of [lo, hi] (0-based inclusive, contiguous); fold tiny ones into the next, a tiny last into the previous"""
    out = []
    for lo, hi in chunks:
        if out and _nonblank(lines, out[-1][0], out[-1][1]) < SMALL: out[-1][1] = hi
        else: out.append([lo, hi])
    if len(out) > 1 and _nonblank(lines, out[-1][0], out[-1][1]) < SMALL:
        lo, hi = out.pop(); out[-1][1] = hi
    return out


def _comment_up(lines, lo, floor):
    while lo - 1 >= floor and lines[lo - 1].strip().startswith(COMMENT + ('@',)): lo -= 1
    return lo


def split_new_file(info):
    """0-based inclusive part ranges of a new code file, plus the head range; or None"""
    lines = info['lines']
    top = info['top']
    i = 0
    while i < len(top) and (top[i][2] in IMPORTISH or not top[i][3]): i += 1
    if i >= len(top): return None
    head_end = top[i][0] - 1
    # leading comments of the first declaration belong to it
    k = i
    while k - 1 >= 0 and top[k - 1][2] in ('comment', 'line_comment', 'block_comment'): k -= 1
    head_end = top[k][0] - 1
    chunks, last = [], head_end
    for (s, e, t, named) in top[i:]:
        if not named: continue
        if t in ('comment', 'line_comment', 'block_comment') and chunks and False: pass
        chunks.append([s, e])
    # comments directly above a declaration join it
    merged = []
    for s, e in chunks:
        if merged and lines[merged[-1][1]].strip().startswith(COMMENT) and merged[-1][1] - merged[-1][0] < 6 and all(lines[j].strip().startswith(COMMENT) or not lines[j].strip() for j in range(merged[-1][0], merged[-1][1] + 1)):
            merged[-1][1] = e
        else: merged.append([s, e])
    # make contiguous: gaps (blank lines) attach to previous chunk
    for j in range(len(merged) - 1): merged[j][1] = merged[j + 1][0] - 1
    last = len(lines) - 1
    while last > 0 and not lines[last].strip(): last -= 1
    merged[-1][1] = max(last, top[-1][1])
    merged[0][0] = head_end + 1
    parts = _fold(merged, lines)
    return {'head': (0, head_end), 'parts': [tuple(p) for p in parts]}


def split_members(info, lo, hi):
    """a container def spanning >= SPLIT_CLASS_MIN lines inside [lo, hi] -> member ranges, or None"""
    defs = info['defs']; lines = info['lines']
    cont = [d for d in defs if d.kind in CONTAINERS and d.start >= lo and d.end <= hi and d.end - d.start + 1 >= SPLIT_CLASS_MIN
            and d.start - lo <= 3]
    if len(cont) != 1: return None
    c = cont[0]
    kids = sorted([d for d in defs if d.parent == c.idx and d.kind in ('function', 'method', 'field', 'const', 'type', 'struct', 'class', 'enum', 'interface')], key=lambda d: d.start)
    kids = [d for d in kids if d.start > c.start]
    if len(kids) < 2: return None
    starts = []
    for k, d in enumerate(kids):
        s = _comment_up(lines, d.start, (kids[k - 1].end + 1) if k else c.start + 1)
        starts.append(s)
    chunks = []
    for k in range(len(kids)):
        a = lo if k == 0 else starts[k]
        b = (starts[k + 1] - 1) if k + 1 < len(kids) else hi
        chunks.append([a, b])
    chunks = _fold(chunks, lines)
    return [tuple(x) for x in chunks] if len(chunks) >= 2 else None


def split_hunk(info, added0):
    """outermost defs wholly inside the added lines (0-based rows of the file `info` parses) -> part ranges, or None.  Called with the
    removed rows of the base file for a pure removal (12-01)"""
    defs = info['defs']; lines = info['lines']
    aset = set(added0); lo, hi = min(aset), max(aset)
    inside = [d for d in defs if d.kind != 'field' and d.start >= lo and d.end <= hi and all(j in aset for j in range(d.start, d.end + 1))]
    outer = [d for d in inside if d.parent is None or defs[d.parent] not in inside]
    outer.sort(key=lambda d: d.start)
    if len(outer) < 2: return None
    chunks = []
    for k, d in enumerate(outer):
        s = _comment_up(lines, d.start, max(lo, (outer[k - 1].end + 1) if k else lo))
        s = max(s, lo)
        chunks.append([lo if k == 0 else s, d.end])
    for k in range(len(chunks) - 1): chunks[k][1] = chunks[k + 1][0] - 1
    chunks[-1][1] = hi
    chunks = _fold(chunks, lines)
    return [tuple(x) for x in chunks] if len(chunks) >= 2 else None


def merge_overloads(info, parts):
    """adjacent parts whose first definition is the same function/method name (TS overload signatures + implementation) are one unit"""
    defs = info['defs']
    def key(lo, hi):
        ds = [d for d in defs if lo <= d.start <= hi and d.kind in ('function', 'method')]
        if not ds: return None
        d = min(ds, key=lambda d: (d.qual.count('.'), d.start))
        return d.qual
    out = []
    for lo, hi in parts:
        k = key(lo, hi)
        if out and k is not None and out[-1][2] == k: out[-1][1] = hi
        else: out.append([lo, hi, k])
    return [(a, b) for a, b, _ in out]


def _part_text(h, ls, rm):
    """diff lines of a hunk part: its added rows (new-file line numbers ls) and its removed lines (indices rm among the hunk's removals)"""
    out, ln, k = [], h['lo'], -1
    for l in h['text'].split('\n')[1:]:
        if l.startswith('+'):
            if ln in ls: out.append(l)
            ln += 1
        elif l.startswith('-'):
            k += 1
            if k in rm: out.append(l)
        elif not l.startswith('\\'): ln += 1
    return ''.join(x + '\n' for x in out)


def _owner(parts, row):
    """index of the part whose 0-based row range holds row (rows before the first part go to it, rows after the last to the last)"""
    for k, (lo, hi) in enumerate(parts):
        if row <= hi: return k
    return len(parts) - 1


def build_units(gd, base, merge, wt, log=print):
    """wt: checked-out merge worktree.  Returns (units, files_info, renames)"""
    raw = git(gd, 'diff', '-M', '--no-color', base, merge)
    files = parse_diff(raw)
    units, renames, infos = [], {}, {}
    for f in files:
        p = f['path']
        if f['status'] == 'R': renames[p] = f['old_path']
        if excluded(p) or excluded(f['old_path']) and f['status'] != 'D' and False: continue
        if excluded(p): continue
        lg = lang_of_path(p)
        info = None
        if lg and f['status'] != 'D':
            try: info = tsdefs.parse_file(lg, p, open(wt + '/' + p, 'rb').read())
            except Exception as e: log('parse fail %s %s' % (p, e))
        infos[p] = info
        def mk(kind, added, removed, text, anchor, extra=None, del_at=()):
            u = {'id': 'U%03d' % (len(units) + 1), 'path': p, 'old_path': f['old_path'], 'status': f['status'], 'kind': kind, 'lang': lg,
                 'code': bool(lg), 'added': sorted(added), 'del_at': sorted(set(del_at)), 'removed': removed, 'changed': len(added) + removed, 'anchor': anchor, 'text': text}
            if extra: u.update(extra)
            units.append(u)
        if f['binary']:
            mk('binary', [], 0, '(binary)', [0, 0]); continue
        if f['status'] == 'D' or (not f['hunks']):
            mk('delete' if f['status'] == 'D' else 'rename', [], sum(h['removed'] for h in f['hunks']), ''.join(h['text'] + '\n' for h in f['hunks'])[:4000] or '(rename)', [0, 0])
            continue
        if f['status'] == 'A' and info and len(f['hunks']) == 1 and len(f['hunks'][0]['added']) >= SPLIT_FILE_MIN:
            sp = split_new_file(info)
            parts = []
            if sp:
                for lo, hi in sp['parts']:
                    sub = split_members(info, lo, hi) if hi - lo + 1 >= SPLIT_CLASS_MIN else None
                    parts += list(sub) if sub else [(lo, hi)]
                parts = merge_overloads(info, parts)
            if sp and len(parts) >= 2:
                # re-cover: members start after the container's opening; keep the opening with the first member
                for k, (lo, hi) in enumerate(parts):
                    ls = list(range(lo + 1, hi + 2))
                    mk('filepart', ls, 0, ''.join('+' + info['lines'][i - 1] + '\n' for i in ls), [lo + 1, hi + 1], {'part': k, 'head_lines': [1, sp['head'][1] + 1]})
                continue
        for h in f['hunks']:
            ps = rps = None
            if info and f['status'] != 'A' and len(h['added']) >= SPLIT_HUNK_MIN:
                ps = split_hunk(info, [a - 1 for a in h['added']])
                if ps:
                    ps = merge_overloads(info, ps)
                    if len(ps) < 2: ps = None
            elif lg and f['status'] != 'A' and not h['added'] and h['removed'] >= SPLIT_HUNK_MIN:
                # 12-01 (boa5040w, gogit2081w): a pure removal is cut at the top-level declarations it removes from the base file
                try:
                    binfo = tsdefs.parse_file(lg, f['old_path'], git(gd, 'show', '%s:%s' % (base, f['old_path']), binary=True))
                    rps = split_hunk(binfo, [o - 1 for o in h['del_old']])
                except Exception as e: log('parse fail %s %s' % (f['old_path'], e))
            if ps:
                # 12-01 (boa5040w): a hunk that also removes lines is cut the same way; each removed line goes with the part around its position
                rm_of = {}
                for k, at in enumerate(h['del_at']): rm_of.setdefault(_owner(ps, at - 1), []).append(k)
                for k, (lo, hi) in enumerate(ps):
                    ls = [a for a in h['added'] if lo <= a - 1 <= hi]
                    rm = rm_of.get(k, [])
                    if not h['removed']:
                        mk('hunkpart', ls, 0, ''.join('+' + h['new_lines'][a] + '\n' for a in ls), [ls[0], ls[-1]], {'part': k, 'hunk_lo': h['lo']})
                    else:
                        mk('hunkpart', ls, len(rm), _part_text(h, set(ls), set(rm)), [ls[0], ls[-1]], {'part': k, 'hunk_lo': h['lo'], 'rm': rm},
                           del_at=[h['del_at'][i] for i in rm])
            elif rps:
                for k, (lo, hi) in enumerate(rps):
                    rm = [i for i, o in enumerate(h['del_old']) if lo <= o - 1 <= hi]
                    if rm: mk('hunkpart', [], len(rm), _part_text(h, set(), set(rm)), [h['lo'], h['hi']], {'part': k, 'hunk_lo': h['lo'], 'rm': rm},
                              del_at=[h['del_at'][i] for i in rm])
            else:
                mk('file' if f['status'] == 'A' else 'hunk', h['added'], h['removed'], h['text'], [h['lo'], h['hi']], del_at=h['del_at'])
    return units, infos, renames
