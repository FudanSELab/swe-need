#!/usr/bin/env python3
"""reffix.py <workdir>   (author kit `reffix ..`; 11-26, user-approved)

Records corrections of the reference solution. A needed behaviour that the PR's own code gets wrong (a case it crashes on, a
step it skips) stays in the task: the author edits the PR's added lines in repo/ and runs this tool, which compares the
production files with the reference the selected units give and stores each changed added line in repo/REFERENCE_FIX.json.
materialize then applies the units with these corrections, and every host experiment (sub-task removal, mutation, subsets)
sees the corrected reference.
Only lines the PR adds may change: an edit of a base or context line is refused (the reference stays the PR's change).
Each entry needs a `why` (the requirement and the defect); fill it in the file after the run.
"""
import difflib, json, os, sys

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import pgcommon as C


def main():
    if len(sys.argv) != 2:
        print(__doc__); return 2
    W = sys.argv[1]
    task = C.Task(W)
    chain = task.chain()
    if not chain:
        print('FAILURES\n- reffix: repo/CHAIN.json missing'); return 1
    sel = {u for s in chain.get('steps') or [] for u in s.get('units') or []}
    org = {}
    try:
        ref, _ = C.apply_units(task, sel, origins=org)
    except C.ApplyError as ex:
        print('FAILURES\n- reffix: selected hunks do not apply: %s' % ex); return 1
    pr_text = {}   # (path, line) -> the PR's own text of that added line
    for p, f in C.Task(W, fixes=False).gold_files.items():
        for h in f['hunks']:
            for op, t, n in h['ops']:
                if op == '+': pr_text[(p, n)] = t
    fp = os.path.join(task.repo, C.REF_FIX)
    old = {(x['path'], int(x['line'])): x for x in (json.load(open(fp)).get('fixes') if os.path.exists(fp) else [])}
    fixes, errors, changed = dict(old), [], 0
    for p, rtxt in sorted(ref.items()):
        if rtxt is None or p not in org: continue
        path = os.path.join(task.repo, p)
        etxt = open(path, errors='replace').read() if os.path.exists(path) else ''
        if etxt == rtxt: continue
        R, E = rtxt.split('\n'), etxt.split('\n')
        O = (org[p] + [None] * len(R))[:len(R)]   # a new file's final newline leaves one empty row that no PR line owns
        assign, cur = {}, {}
        for i, n in enumerate(O):
            if n is not None: cur.setdefault(n, []).append(R[i])
        for tag, i1, i2, j1, j2 in difflib.SequenceMatcher(None, R, E, autojunk=False).get_opcodes():
            if tag == 'equal':
                for k in range(i2 - i1):
                    n = O[i1 + k]
                    if n is not None: assign.setdefault(n, []).append(E[j1 + k])
                continue
            bad = [i for i in range(i1, i2) if O[i] is None]
            if bad:
                errors.append('%s:%d edits a line the PR does not add (%r); only the PR\'s added lines can be corrected' % (p, bad[0] + 1, R[bad[0]][:80]))
                continue
            if i2 > i1: tgt = O[i1]
            elif i1 > 0 and O[i1 - 1] is not None: tgt = O[i1 - 1]
            elif i1 < len(O) and O[i1] is not None: tgt = O[i1]
            else:
                errors.append('%s: text inserted at line %d sits between base lines; put it next to a line the PR adds' % (p, i1 + 1)); continue
            for i in range(i1, i2): assign.setdefault(O[i], [])
            assign.setdefault(tgt, []).extend(E[j1:j2])
        for n in set(cur) | set(assign):
            new = assign.get(n, [])
            if new == cur.get(n, []): continue
            changed += 1
            key = (p, n)
            if new == [pr_text.get(key)]:
                fixes.pop(key, None); continue   # back to the PR's text
            fixes[key] = {'path': p, 'line': n, 'pr': pr_text.get(key), 'lines': new, 'why': (old.get(key) or {}).get('why', '')}
    if errors:
        print('FAILURES\n' + ''.join('- reffix: %s\n' % e for e in errors[:12]) + 'nothing written'); return 1
    out = sorted(fixes.values(), key=lambda x: (x['path'], x['line']))
    if out:
        json.dump({'fixes': out}, open(fp, 'w'), indent=1)
    elif os.path.exists(fp):
        os.unlink(fp)
    nlines = sum(max(1, len(x['lines'])) for x in out)
    empty = [x for x in out if not str(x.get('why') or '').strip()]
    print('reffix: %d added lines changed in this run; %d corrections (%d lines) in repo/%s%s' % (
        changed, len(out), nlines, C.REF_FIX, '' if not empty else '; fill `why` for %d of them (the requirement it serves and the PR defect)' % len(empty)))
    return 0


if __name__ == '__main__':
    sys.exit(main())
