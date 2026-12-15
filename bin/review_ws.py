#!/usr/bin/env python3
"""review_ws.py <workdir> [review|fairness <solve run dir>]: build the reviewer's workspace in the v3 judge layout.

<workdir>/review_ws/ (review) or <workdir>/fair_ws/ (fairness) holds:
  repo/        review: the task repository with the reference applied (symlink to <workdir>/repo)
               fairness: the base repository (what the solver started from)
  base/        review only: the base repository without the reference (git archive of HEAD)
  problem.md, CHAIN.json, lang_notes.md (the section of this task's language)
  observation.txt  review: units of the reference in existing files that no test notices (unit_observation of the newest full host check)
  tests/<path> the hidden tests at their repository paths
  run_ref_tests.sh            review: run the tests on the reference
  run_tests_in.sh <dir>       review: copy the tests into <dir> (a full repository copy) and run them there
  solver.patch, failing.txt, run_solver_tests.sh    fairness: the solver's change, its failing tests, a run on its tree
"""
import json, os, re, shutil, subprocess, sys
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import pgcommon as C

PG = os.environ.get('PG_ROOT', os.path.dirname(os.path.dirname(os.path.abspath(__file__))))


def lang_section(lang):
    notes = open(os.path.join(PG, 'prompts', 'lang_notes.md')).read()
    m = re.search(r'^## %s\n(.*?)(?=^## |\Z)' % re.escape(lang), notes, re.S | re.M)
    body = '\n'.join(l for l in m.group(1).strip().split('\n') if not l.startswith('- Running:')) if m else ''   # the author's runner line
    return '## %s\n%s' % (lang, body) if m else ''


_TID_B = re.compile(r'\[((?:S\d+|E2E|KEEP)\.R\d+)\]')
# 11-30 (fastapi15800w, boa4836w): Python and Rust tests carry the id in the function name (`def test_S1_R1_...`, `fn s1_r1_...`,
# pgcommon.ids_of); matching only the bracket form saw no ids there, so every changed test file counted as a helper and each
# re-review fell back to full
_TID_U = re.compile(r'\b(?:def|fn)\s+(?:test_)?(S\d+|E2E|KEEP)_R(\d+)(?![0-9])', re.I)
_TID_N = re.compile(r'(?<![A-Za-z0-9])(?:test_)?(S\d+|E2E|KEEP)_R(\d+)(?![0-9])', re.I)


class _Tid:
    """requirement ids a line or file declares: `[S1.R1]` titles (Go, JS/TS) or Python/Rust test function names -> 'S1.R1'"""
    def findall(self, s):
        return _TID_B.findall(s) + ['%s.R%s' % (a.upper(), b) for a, b in _TID_U.findall(s)]


TID = _Tid()


def ids_named(s):
    """requirement ids in a test name of any language (a reviewer's `test` field)"""
    return re.findall(r'(?:S\d+|E2E|KEEP)\.R\d+', s) + ['%s.R%s' % (a.upper(), b) for a, b in _TID_N.findall(s)]


def _files(d):
    return {os.path.relpath(os.path.join(r, f), d) for r, _, fs in os.walk(d) for f in fs} if os.path.isdir(d) else set()


def _read(p):
    try: return open(p, errors='replace').read()
    except Exception: return None


def _reqs(cj):
    try: ch = json.load(open(cj))
    except Exception: return {}
    rs = [r for st in ch.get('steps') or [] for r in st.get('requirements') or []] + list(ch.get('e2e') or []) + list(ch.get('keep') or [])
    return {r.get('id'): json.dumps(r, sort_keys=True) for r in rs if isinstance(r, dict) and r.get('id')}


DECL = re.compile(r'^\s*(?:export\s+)?(?:async\s+)?(?:function\*?|const|let|var|def|func|fn|class|type|interface)\s+([A-Za-z_$][\w$]*)')


def users_of(lines, changed):
    """11-30 (valibot802v): a helper added or changed above the first test concerns only the tests that use it; -> their ids, or
    an empty set when the change declares no name (an import or a setup line, which concerns the whole file)"""
    names = {m.group(1) for l in changed for m in [DECL.match(l)] if m}
    if not names: return set()
    out, cur = set(), []
    for l in lines:
        t = TID.findall(l)
        if t: cur = t
        if cur and not DECL.match(l) and any(re.search(r'(?<![\w$])%s(?![\w$])' % re.escape(n), l) for n in names): out |= set(cur)
    return out


def derivations_of(W):
    """test id -> the derivation text of its latest review (reviews/auditN.json, oldest first)"""
    out = {}
    d = os.path.join(W, 'reviews')
    fs = sorted((f for f in os.listdir(d) if re.match(r'audit\d+\.json$', f)), key=lambda f: int(re.sub(r'\D', '', f))) if os.path.isdir(d) else []
    for f in fs:
        try: rv = json.load(open(os.path.join(d, f)))
        except Exception: continue
        cur = {}
        for x in rv.get('derivations') or []:
            if not isinstance(x, dict): continue
            for i in ids_named(str(x.get('test', ''))):
                cur[i] = cur.get(i, '') + ' ' + json.dumps(x, ensure_ascii=False)
        out.update(cur)
    return out


def rests_on(chain, sent):
    """the derivation quotes the sentence: a shared run of 5 words, or a backticked name of it"""
    w = lambda t: re.findall(r"[a-z0-9_$]+", t.lower())
    a, b = w(sent), ' '.join(w(chain))
    if any(' '.join(a[k:k + 5]) in b for k in range(max(1, len(a) - 4))): return True
    return any(n in chain for n in re.findall(r'`([^`]+)`', sent))


def scope_of(prev, out):
    """11-30 (user): the tests and requirements that changed since the last review -> (mode, reason, ids, files, added sentences)"""
    import difflib, stmtlock
    if not os.path.isdir(os.path.join(prev, 'tests')): return 'full', 'no earlier review', [], [], []
    P0 = stmtlock.segments(_read(os.path.join(prev, 'problem.md')) or ''); P1 = stmtlock.segments(_read(os.path.join(out, 'problem.md')) or '')
    lost = [x for x in P0 if x not in set(P1)]
    added = [x for x in P1 if x not in set(P0)]
    resting = set()
    if lost:   # 11-30 (user): after a trim or tidy, review the tests whose earlier derivations rest on a lost sentence
        der = derivations_of(os.path.dirname(prev))
        all_now = {i for f in _files(os.path.join(out, 'tests')) for i in TID.findall(_read(os.path.join(out, 'tests', f)) or '')}
        if not der:
            return 'full', 'problem.md lost or reworded %d sentences and no test id has an earlier derivation' % len(lost), [], [], []
        resting = {i for i, ch in der.items() if any(rests_on(ch, x) for x in lost)}
        # 11-30 (fastapi15800w): ids added by a test round after the last audit carry no derivation; review them in scope rather than
        # sending all 30 tests back to a full review for one trimmed sentence
        resting |= all_now - set(der)
    T0, T1 = os.path.join(prev, 'tests'), os.path.join(out, 'tests')
    cur_ids = {}; ids = set(); files = []; helpers = []
    for f in sorted(_files(T1)):
        cur_ids[f] = TID.findall(_read(os.path.join(T1, f)) or '')
    for f in sorted(_files(T0) | _files(T1)):
        a = (_read(os.path.join(T0, f)) or '').splitlines() if f in _files(T0) else None
        b = (_read(os.path.join(T1, f)) or '').splitlines() if f in _files(T1) else None
        if a == b: continue
        files.append(f)
        if b is None: continue   # a removed file needs no review
        if a is None or not cur_ids.get(f):
            if cur_ids.get(f): ids |= set(cur_ids[f])
            else: helpers.append(f)
            continue
        for tag, i1, i2, j1, j2 in difflib.SequenceMatcher(None, a, b, autojunk=False).get_opcodes():
            if tag == 'equal': continue
            hit = set(TID.findall('\n'.join(b[j1:max(j2, j1 + 1)])))
            if not hit:   # the change sits inside a test: the nearest id above it names that test
                above = [TID.findall(l) for l in b[:j1]]
                above = [x for x in above if x]
                hit = set(above[-1]) if above else users_of(b, b[j1:max(j2, j1 + 1)]) or set(cur_ids[f])   # above the first test: a helper
            ids |= hit
    for h in helpers:   # a changed helper file: every test file that names it
        stem = os.path.splitext(os.path.basename(h))[0]
        users = [f for f in cur_ids if cur_ids[f] and stem in (_read(os.path.join(T1, f)) or '')]
        if not users: return 'full', 'helper %s changed and no test file names it' % h, [], [], []
        for f in users: ids |= set(cur_ids[f])
    r0, r1 = _reqs(os.path.join(prev, 'CHAIN.json')), _reqs(os.path.join(out, 'CHAIN.json'))
    ids |= {i for i in r1 if r0.get(i) != r1[i]}
    all_ids = {i for v in cur_ids.values() for i in v}
    ids = (ids | resting) & all_ids
    # 12-01 (owner, B): new test ids (a coverage round, a split test) are reviewed in scope; only earlier ids that changed count toward
    # the full-review share (skrub1995w 18 of 20 went full while 3 of them were new)
    old_ids = {i for f in _files(T0) for i in TID.findall(_read(os.path.join(T0, f)) or '')}
    base = old_ids & all_ids
    if base and len(ids & base) > 0.6 * len(base):
        return 'full', '%d of %d earlier test ids changed' % (len(ids & base), len(base)), [], [], []
    return 'scoped', '%d of %d test ids changed, new or resting on %d lost sentences' % (len(ids), len(all_ids), len(lost)), sorted(ids), files, added


def write_scope(W, out):
    prev = os.path.join(W, 'reviewed_last')
    mode, why, ids, files, added = scope_of(prev, out) if not os.path.exists(os.path.join(W, 'REVIEW_FULL')) else ('full', 'operator: REVIEW_FULL', [], [], [])
    try: pr = json.load(open(os.path.join(prev, 'review.json')))
    except Exception: pr = {}
    json.dump({'mode': mode, 'reason': why, 'ids': ids, 'files': files, 'added_sentences': added}, open(os.path.join(out, 'SCOPE.json'), 'w'), indent=1)
    if os.path.isdir(prev):   # 11-30 (user): only the first full review lists uncovered behaviour
        open(os.path.join(out, 'UNCOVERED_CLOSED'), 'w').write('The first full review listed the uncovered behaviour of this task; list under `uncovered` only its items whose test is still missing.\n')
    if mode != 'scoped': return
    reattack = (not os.path.exists(os.path.join(prev, 'shortcut.patch'))
                and os.path.exists(os.path.join(prev, 'shortcut_killed_r1.patch')))
    if os.path.exists(os.path.join(prev, 'shortcut.patch')): shutil.copy(os.path.join(prev, 'shortcut.patch'), os.path.join(out, 'prev_shortcut.patch'))
    d = []
    for f in files:
        a = (_read(os.path.join(prev, 'tests', f)) or '').splitlines(True); b = (_read(os.path.join(out, 'tests', f)) or '').splitlines(True)
        d += difflib_unified(a, b, f)
    d += difflib_unified((_read(os.path.join(prev, 'problem.md')) or '').splitlines(True), (_read(os.path.join(out, 'problem.md')) or '').splitlines(True), 'problem.md')
    d += difflib_unified((_read(os.path.join(prev, 'CHAIN.json')) or '').splitlines(True), (_read(os.path.join(out, 'CHAIN.json')) or '').splitlines(True), 'CHAIN.json')
    open(os.path.join(out, 'scope.diff'), 'w').write(''.join(d))
    sent = [x for x in pr.get('uncovered') or [] if isinstance(x, dict)]
    md = ['# Scoped review', '', 'An earlier full review judged every other test of this task; `../reviewed_last/` holds the version it read and its review.json.',
          'Review these test ids (one `derivations` entry each): ' + (', '.join(ids) or 'none'), '',
          'Changed test files: ' + (', '.join(files) or 'none'), '', 'Sentences problem.md gained since then:'] + ['- ' + x for x in added or ['none']]
    md += ['', 'Behaviour the earlier review listed as uncovered (sent to the author when that review had rounds left):'] + \
          ['- %s (test: %s)' % (x.get('behaviour'), x.get('test')) for x in sent] + ([] if sent else ['- none'])
    # 11-30 (gogit1731v): an unfair item whose tests stayed unchanged (the author answered it elsewhere, or not at all) falls outside the
    # changed ids; the scoped review judges each earlier unfair item again so none is dropped silently
    unf = [x for x in pr.get('unfair') or [] if isinstance(x, dict)]
    md += ['', 'Assertions the earlier review judged unfair. Judge each again in this version and list it under `unfair` while it still holds '
               '(it holds unless the tests, problem.md or CHAIN.json changed so a solver can derive it):'] + \
          ['- %s [%s]: %s' % (x.get('test'), x.get('kind') or 'unfair', str(x.get('detail') or x.get('evidence') or '')[:400]) for x in unf] + ([] if unf else ['- none'])
    md += ['', '`scope.diff` shows every change since that review.']
    if reattack:
        md += ['', 'IMPORTANT (fresh shortcut re-attack): The previous shortcut was killed by strengthened tests (`prev_shortcut.patch` is intentionally omitted). '
                   'In step 3 you MUST construct a fresh minimal shortcut against the current tests and save it as `shortcut.patch`.']
    open(os.path.join(out, 'SCOPE.md'), 'w').write('\n'.join(md) + '\n')


def difflib_unified(a, b, name):
    import difflib
    return list(difflib.unified_diff(a, b, 'reviewed/' + name, 'now/' + name, n=3))


def main():
    W = os.path.abspath(sys.argv[1]); mode = sys.argv[2] if len(sys.argv) > 2 else 'review'
    task = C.Task(W)
    out = os.path.join(W, 'review_ws' if mode == 'review' else 'fair_ws')
    if os.path.exists(out): subprocess.call(['rm', '-rf', out])
    os.makedirs(os.path.join(out, 'tests'))
    run_tree = '%s/bin/pgrun.sh run_tree.py %s' % (PG, W)
    tests = task.overlay_files()
    for f in tests:
        if f.endswith(('CHAIN.json', 'problem.md', 'check.json')): continue
        dst = os.path.join(out, 'tests', f); os.makedirs(os.path.dirname(dst), exist_ok=True)
        shutil.copy(os.path.join(task.repo, f), dst)
    for f in ('problem.md', 'CHAIN.json'): shutil.copy(os.path.join(task.repo, f), os.path.join(out, f))
    if mode != 'review':   # v3 10-12: judge against the statement the solver saw, never a later edit
        rd0 = re.sub(r'_rg\d+x*$', '', os.path.abspath(sys.argv[3]))   # 11-16: a regrade dir (<run>_rgN) takes the statement of its run
        seen = os.path.join(os.path.abspath(sys.argv[3]), 'problem_seen.md')
        if not os.path.exists(seen): seen = os.path.join(rd0, 'problem_seen.md')
        if os.path.exists(seen): shutil.copy(seen, os.path.join(out, 'problem.md'))
        else: print('note: %s missing (solve predates 11-12); fair_ws/problem.md is the current statement' % seen, file=sys.stderr)
    open(os.path.join(out, 'lang_notes.md'), 'w').write(lang_section(task.env['lang'] if task.env['lang'] in ('go', 'rust', 'python', 'typescript', 'javascript') else task.lang))
    copy_tests = 'cd "$(dirname "$0")/tests" && find . -type f | while read -r f; do mkdir -p "$D/$(dirname "$f")"; cp --remove-destination "$f" "$D/$f"; done'
    if mode == 'review':
        os.symlink(task.repo, os.path.join(out, 'repo'))
        lines = []
        for cj in sorted((os.path.join(W, f) for f in os.listdir(W) if f.startswith('check_') and f.endswith('.json')), key=os.path.getmtime, reverse=True):
            try: uo = json.load(open(cj)).get('unit_observation')
            except Exception: uo = None
            if uo is not None:
                lines = ['%s %s rows %s (%s)' % (x['unit'], x['path'], '-'.join(map(str, x.get('rows') or [])), x.get('step')) for x in uo.get('unobserved') or []]
                break
        open(os.path.join(out, 'observation.txt'), 'w').write('\n'.join(lines) + ('\n' if lines else ''))
        os.makedirs(os.path.join(out, 'base'))
        subprocess.check_call('git -C %s archive HEAD | tar -x -C %s' % (task.repo, os.path.join(out, 'base')), shell=True)
        # 11-30 (gogit2097w): the checks build the reference as the gold variant (Go: goimports drops an import a reference fix left unused);
        # running the live tree as written failed to build there, and two reviewers reported a broken reference the checks never see
        open(os.path.join(out, 'run_ref_tests.sh'), 'w').write('#!/bin/bash\n# run the hidden tests on the reference, built the way the checks build it\nexec %s --variant gold\n' % run_tree)
        write_scope(W, out)
        open(os.path.join(out, 'run_tests_in.sh'), 'w').write('#!/bin/bash\n# usage: run_tests_in.sh <dir>  (a full repository copy, e.g. cp -r base /tmp/x); copies the hidden tests in and runs them\nset -e\nD=$(cd "$1" && pwd)\n(%s)\nexec %s "$D"\n' % (copy_tests, run_tree))
    else:
        rd = os.path.abspath(sys.argv[3])
        os.makedirs(os.path.join(out, 'repo'))
        subprocess.check_call('git -C %s archive HEAD | tar -x -C %s' % (task.repo, os.path.join(out, 'repo')), shell=True)
        sp = os.path.join(rd, 'solver.patch')
        if not os.path.exists(sp): sp = os.path.join(re.sub(r'_rg\d+x*$', '', rd), 'solver.patch')
        shutil.copy(sp, os.path.join(out, 'solver.patch'))
        g = json.load(open(os.path.join(rd, 'grade.json')))
        open(os.path.join(out, 'failing.txt'), 'w').write('\n'.join(g.get('failing') or []) + '\n')
        open(os.path.join(out, 'run_solver_tests.sh'), 'w').write(
            '#!/bin/bash\n# run the hidden tests on the solver tree (base + solver.patch)\nset -e\nH=$(cd "$(dirname "$0")" && pwd); T=$(mktemp -d %s/tmp/fairtree-XXXX)\ncp -r "$H/repo/." "$T/"\n(cd "$T" && git init -q && git apply --whitespace=nowarn "$H/solver.patch")\nD=$T; (%s)\n%s "$T"; rc=$?; rm -rf "$T"; exit $rc\n' % (PG, copy_tests, run_tree))
    for f in os.listdir(out):
        if f.endswith('.sh'): os.chmod(os.path.join(out, f), 0o755)
    print(out)


if __name__ == '__main__':
    main()
