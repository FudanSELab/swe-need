#!/usr/bin/env python3
"""polyglot pipeline for one task (port of v3/pipeline.py and v3/run_task.sh; messages, round limits and turn budgets as in v3).

usage: pipeline.py <workdir> <lang> [--from author|audit|hostfix|fairfix|fairness|falsepass|testfix|testreview|testrevert|finalize] [--review <json>] [--report <json>] [--run <rid>] [--label <decision> [--pass-at-1 n/m]]
The scheduler bin/next_step.py says which stage comes next; PIPELINE.md describes the whole flow (11-16).
Stages and decisions (writes <workdir>/PIPELINE_STATUS.json, appends to <PG_ROOT>/tasks/batch_summary.jsonl):
  1 author   author.sh (150 turns) -> host materialize + check, up to two bounded resumes (30, 20 turns) with the failures
             (v3 run_task.sh); API drop -> one 80-turn continuation                       -> REJECT_CHECKS / READY_FOR_REVIEW
  2 audit    the derivability audit runs as a Claude reviewer with prompts/review.md (outside this script, on the
             workspace built by review_ws.py); --from audit --review <file> applies its verdict: REJECT -> REJECT_REVIEW; shortcut_skips >= half the sub-tasks -> REJECT_SHALLOW;
             zero unfair -> READY (solve next); unfair -> bounded resume with only the unfair items (30 turns) and two
             45-turn retries of remaining host failures, up to four repairs (11-12 user: also when the count does not fall)
             -> READY_FOR_REVIEW; still unfair after four repairs -> REJECT_UNFAIR
  3 hostfix  <workdir>/host_fix.txt + fixed suffix, 45 turns, then two 45-turn retries        -> REJECT_CHECKS / READY_FOR_REVIEW
  4 fairfix  <workdir>/resume_fair.msg, 25 turns, then two 45-turn retries                    -> REJECT_CHECKS / READY_FOR_REVIEW
  5 after solves (11-16): failing patches -> fairness line (prompts/fairness.md) -> --from fairness --run <rid> --review <json>:
             all fair -> recorded; unfair on a run a test round flipped -> testrevert; other unfair -> fairfix (message built
             like the audit's) and fresh solves; passing patches -> false-pass screen
             (falsepass_ws.py + prompts/falsepass.md, Claude reviewer) -> --from falsepass --report <json>: FALSE_PASS probes become
             test_fix.txt -> testfix (snapshot, baseline host check, tests-only resume, judged by regressions against the baseline,
             problem.md restored if edited)                                                    -> TESTFIX_REVIEW / reverted
             -> review of the new tests only (prompts/newtests_review.md on review_ws + testfix_pre/) -> --from testreview --review
             <json>: unfair -> one repair round, still unfair -> revert; none -> regrade every solve (<run>_rgN), newly failing
             runs go to the fairness line                                                      -> previous decision, regrade in status
             fairness line finds a flipped solve's new failures unfair -> --from testrevert --why <file>: restore the snapshot
  2b minimise (v3 REVIEW_UNIT step 5 / MINIMIZE, 11-12) the first review with zero unfair items lists `minimise` facts
             (REMOVE with evidence; 11-25: deletions only): snapshot, one resume that deletes from problem.md and moves the bases,
             tests unchanged -> READY (12-01 user: no fresh review after a trim the review proposed; fptrim keeps it);
             the fresh review (fptrim) keeps it on zero unfair, otherwise repairs follow the audit
             rule above (at most four repairs); REJECT, a stall or broken checks restore the snapshot -> READY
  11-30 (user) cost: re-reviews after a repair, coverage or fairness round read only the tests that changed since the last review
             (review_ws.py SCOPE.json; a statement that lost or reworded sentences gets a full review); an audit with unfair and
             uncovered items sends both in one author round; the last trim before the first solve also tidies problem.md once (tidy()).
  12-01 (user) difficulty probe: next_step.py solves p1 when the task first reaches READY_FOR_REVIEW (no audit yet). A passing p1
             goes to the false-pass screen; --from falsepass on a probe report: none confirmed -> REJECT_EASY; confirmed -> the testfix
             route (decision_before READY_FOR_REVIEW, no fptrim, not counted in FP_MAX), then the first audit. Probe runs are left out
             of regrades after the first audit and never go to the fairness line; the label comes from N_SOLVES (2) normal solves.
  11-25 statement lock (bin/stmtlock.py, PIPELINE.md section 7): the author's first version that passes the host check is
             fixed as problem.locked.md; trimming rounds (resume_min*) may only delete (ledger statement_ledger.json), every other
             round may only restore ledger sentences; resume() undoes anything else. A confirmed false pass with `trim` items
             -> --from fptrim (deletions, review, fresh solves). Minimise applies REMOVE items only.
"""
import json, os, re, shutil, subprocess, sys, time
from pathlib import Path
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import grades as G
import stmtlock

PG = Path(os.environ.get('PG_ROOT', Path(__file__).resolve().parent.parent)); BIN = PG / 'bin'; KIT = PG / 'authorkit'
PY = os.environ.get('PG_PYTHON', sys.executable)
# Turn budgets for multi-language builds and full verification checks.
T_AUTHOR, T_RESUME1, T_RESUME2, T_RETRY, T_AUDIT, T_HOST, T_FAIR, T_API = 130, 50, 50, 50, 90, 80, 60, 90
T_MIN = 60
T_STMT, T_STMT_FIX = 60, 30   # 11-26 statement writer (prompts/statement.md)
RUN = '%s/materialize .., %s/check .. --draft --quick and the full %s/check .. --draft --json check.json' % (KIT, KIT, KIT)
PROSE_GATES = ('statement', 'statement_mood', 'statement_names_tested', 'statement_names_few',
               'statement_numbers_tested', 'statement_transcription',
               'statement_not_restated', 'statement_evidence')   # rules only the statement writer can meet in problem.md


def sh(cmd, timeout=None):
    try: return subprocess.run(cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE, universal_newlines=True, timeout=timeout)
    except subprocess.TimeoutExpired as e:   # 12-01: TimeoutExpired carries bytes even in text mode (oxvg229w crashed on str + bytes)
        d = lambda b: (b.decode('utf-8', 'replace') if isinstance(b, bytes) else b) or ''
        return subprocess.CompletedProcess(cmd, 124, d(e.stdout), d(e.stderr))


PROBE_RE = re.compile(r'p\d+$')   # 12-01: difficulty probe runs (next_step.py)
COV_MAX = 25   # 11-30: uncovered items per round (6 before); the first full review's list goes back at once
FP_MAX = 3   # user 11-25: at most three false-pass rounds per task (screen -> tests -> trim -> fresh solve)
# Retry and repair ceilings to avoid runaway token usage on dead-end tasks.
HOST_ROUNDS = 3     # bounded resumes after authoring / statement writer; no_progress stops dead ends
RETRY_ROUNDS = 2    # bounded resumes with the host's remaining failures inside a stage
REPAIR_MAX = 3      # unfair repairs before REJECT_UNFAIR; trim repairs before the trim is reverted
# 12-01 shortcut gate: the host reruns the review's shortcut.patch (bin/shortcut_gate.py: base + patch + hidden tests through run_tree.py)
# and rejects the task as shallow when the shortcut passes at least SC_PASS of the tests with fewer than
# max(SC_LINES, SC_RATIO x the reference's effective lines) effective lines, whatever the review says about skips or stated rules.
# The self-reported fields let boa4836w (34-line polyfill, 25/25, a post-trim REJECT that only reverted the trim) and psd579w (69 lines)
# reach the solver, and exempted opa9128w audit2 (32 lines, passes_all=false). Thresholds from the 12-01 replay (stage L1).
SC_PASS, SC_LINES, SC_RATIO = 0.9, 50, 0.10
FAIR_MAX = int(os.environ.get('PG_FAIR_MAX', '5'))
FAIR_SINCE = os.environ.get('PG_FAIR_SINCE', '12-05')   # MM-DD of the v2 reset; earlier fairness rounds ran on other statements   # 12-05: judged solves with unfair failures before REJECT_UNFAIR
# 12-05 v2 (user approved): problem.md final at lock; later rounds change tests only; review checks bases; no minimise
V2 = os.environ.get('PG_V2', '1') != '0'
# 12-05 (claude, user: a shortcut that breaks the statement means weak tests, not a shallow task): up to SC_FIX_MAX test-strengthening
# rounds while each round kills the current shortcut; only a shortcut the review says meets the statement rejects as shallow at once
SC_FIX_MAX = int(os.environ.get('PG_SC_FIX_MAX', '2'))   # 12-05 user: a shortcut that truly does the task means the task is shallow; two fresh-shortcut rounds at most


INFRA_RE = re.compile(r'\[imgstore\] load \S+ failed[^\n]*|\[imgstore\] (?:load deferred|waiting for)[^\n]*|Cannot connect to the Docker daemon[^\n]*|No such image[^\n]*|no space left on device[^\n]*')


class ShortcutUnavailable(Exception):
    pass

class Task:
    def __init__(self, W, lang):
        self.W = Path(W).resolve(); self.lang = lang; self.id = self.W.name
        f = self.W / 'PIPELINE_STATUS.json'
        self.st = json.loads(f.read_text()) if f.exists() else {'task': self.id, 'stages': []}
        self.lock = stmtlock.Lock(self.W); self.lock_note = ''   # 11-25: problem.md fixed after the first host pass (stmtlock.py)

    def log(self, stage, **kw):
        kw.update(stage=stage, t=time.strftime('%m-%d %H:%M'))
        self.st['stages'].append(kw)
        (self.W / 'PIPELINE_STATUS.json').write_text(json.dumps(self.st, indent=1))
        print(json.dumps(kw), flush=True)

    def finish(self, decision, **kw):
        self.st.pop('running', None)
        self.st.update(decision=decision, **kw)
        (self.W / 'PIPELINE_STATUS.json').write_text(json.dumps(self.st, indent=1))
        with open(PG / 'tasks' / 'batch_summary.jsonl', 'a') as f:
            f.write(json.dumps({'task': self.id, 'decision': decision, 't': time.strftime('%m-%d %H:%M'), **kw}) + '\n')
        print('DECISION', decision, kw.get('reason', ''), flush=True)
        return decision

    def host_check(self, tag, draft=False, no_mut=None):
        m = sh([str(BIN / 'pgrun.sh'), 'materialize.py', str(self.W)], timeout=1800)
        (self.W / ('mat_%s.txt' % tag)).write_text(m.stdout[-6000:] + m.stderr[-2000:])
        if m.returncode:
            failures = dict(line[2:].split(': ', 1) for line in m.stdout.splitlines()
                            if line.startswith('- ') and ': ' in line)
            if not failures:
                failures['materialize_unavailable'] = (m.stderr or m.stdout)[-800:] or 'materialize returned no report'
            summary = 'check: SKIPPED | 0/0 checks\nMaterialize did not pass (rc=%s).\n' % m.returncode
            (self.W / ('check_%s.txt' % tag)).write_text(summary)
            (self.W / ('check_%s.json' % tag)).write_text(json.dumps(
                {'passed': False, 'skipped': 'materialize', 'failures': failures, 'n_variants': 0}))
            return False, m.stdout, summary
        # After statement lock (audit_fix/shortcut_fix/minimise/fairfix/testfix), skip heavy mutation/stub variants
        # since reference code is unchanged and independent review evaluates test strength directly.
        if no_mut is None: no_mut = (not draft) and self.lock.active()
        cmd = [str(BIN / 'pgrun.sh'), 'check.py', str(self.W), '--json', str(self.W / ('check_%s.json' % tag))]
        if draft: cmd.append('--draft')
        if no_mut: cmd.append('--no-mut')
        c = sh(cmd, timeout=6000)   # 11-12: fastapi's full check (80 variants of a slow suite) ran past 2400 s and left no output
        # 12-05 (claude, goose819w): an image that could not be loaded (root disk full, evicted mid-run) leaves the reference run with no
        # test results; that is the host's failure, so wait for disk and rerun the check instead of sending the author a fake failure list
        for k in range(2):
            if c.returncode == 0 or not INFRA_RE.search(c.stdout + c.stderr) or 'produced no test results' not in c.stdout: break
            self.log('infra_recheck', tag=tag, attempt=k + 1, tail=INFRA_RE.search(c.stdout + c.stderr).group(0)[:160])
            t0 = time.time()
            while time.time() - t0 < 3600 and shutil.disk_usage('/').free < 20 * 2**30: time.sleep(60)
            c = sh(cmd, timeout=6000)
        (self.W / ('check_%s.txt' % tag)).write_text(c.stdout[-6000:] + ('\n[stderr]\n' + c.stderr[-3000:] if c.returncode and c.stderr.strip() else ''))
        return m.returncode == 0 and c.returncode == 0, m.stdout, c.stdout

    def api_dropped(self, tag):
        # the model endpoint sometimes drops a session mid-run ("API Error: Stream idle timeout"); that is not a verdict on the task
        try: return 'API Error' in str(json.loads((self.W / ('%s.json' % tag)).read_text()).get('result', ''))[:200]
        except Exception: return False

    def hit_max_turns(self, tag):
        # Under strict independent reviews (many unfair or uncovered items), a repair session can hit error_max_turns
        # before applying edits; detect it so resume() grants one bounded continuation instead of checking unchanged files.
        try:
            d = json.loads((self.W / ('%s.json' % tag)).read_text())
            return d.get('subtype') == 'error_max_turns' or d.get('terminal_reason') == 'max_turns'
        except Exception:
            return False

    def rejected(self, tag):
        """-> the author's REJECT line of session <tag>, or None. 12-01 (wazero1996w): the verdict line may open the final message as well as
        close it; an opening REJECT used to be missed, so a rejected task went through host checks and two resumes into REJECT_CHECKS"""
        try: r = [l.strip() for l in str(json.loads((self.W / ('%s.json' % tag)).read_text()).get('result', '')).splitlines() if l.strip()]
        except Exception: return None
        for l in (r[-1:] + r[:1]):
            if l.startswith('REJECT'): return l
        return None

    def resume(self, tag, message, turns, check=True):
        (self.W / ('%s.msg' % tag)).write_text(message)
        pm = self.W / 'repo' / 'problem.md'; prev = pm.read_text() if pm.exists() else None
        sh([str(BIN / 'resume.sh'), str(self.W), str(self.W / ('%s.msg' % tag)), str(self.W / tag), str(turns)], timeout=8000)
        for k in range(2):
            if not self.api_dropped(tag): break
            time.sleep(120)
            cont = tag + '_cont%d' % (k + 1)
            (self.W / ('%s.msg' % cont)).write_text('The connection to the model dropped in the middle of your work. Continue where you stopped and finish the previous request:\n\n' + message)
            sh([str(BIN / 'resume.sh'), str(self.W), str(self.W / ('%s.msg' % cont)), str(self.W / tag), str(turns)], timeout=8000)
        if self.hit_max_turns(tag) and tag.startswith(('resume_audit', 'resume_scfix', 'resume_cov', 'resume_fair', 'resume_testfix', 'resume_min')):
            cont = tag + '_maxturns1'
            (self.W / ('%s.msg' % cont)).write_text(
                'Your previous session hit the turn limit before finishing all requested edits. Continue from the current files on disk, '
                'finish applying the remaining fixes, run the required materialize and check commands until they pass, and finish with the DONE line.')
            self.log('resume_max_turns_cont', tag=tag, extra_turns=50)
            sh([str(BIN / 'resume.sh'), str(self.W), str(self.W / ('%s.msg' % cont)), str(self.W / tag), '50'], timeout=8000)
        # 11-25 statement lock: a trimming round (resume_min*, not resume_minfix*) may only delete; every other round may only
        # restore ledger sentences; anything else is undone here and the author is told on the next retry
        mode = 'shrink' if tag.startswith('resume_min') and not tag.startswith('resume_minfix') else 'fn'
        # test rounds keep problem.md byte for byte (_keep_statement), so the lock does not judge them
        lok, note = (True, '') if tag.startswith('resume_testfix') else self.lock.guard(prev, mode, tag)
        if not lok:
            self.lock_note = note
            self.log('statement_lock', tag=tag, mode=mode, restored=True)
        if mode != 'shrink':   # 11-26: a trimming round only deletes; after the lock undid it, its basis edits must not add sentences
            self.sync_statement(tag)   # 11-26: requirements moved to the statement go to its writer
        if not check:   # 11-26: the caller runs its own full check next (testfix), so a second one here only costs time
            return None
        # before the statement writer has run (no problem.md yet) the author's work is checked in draft mode
        ok, _, _ = self.host_check(tag, draft=not (self.W / 'repo' / 'problem.md').exists())
        return ok

    def _check_state(self, tag):
        """Return (checks passed, failing gate names) of check_<tag>.txt, or None when that check printed no
        summary (aborted, timed out, disk full: a pipeline failure, never counted as the author's lack of progress)"""
        f = self.W / ('check_%s.txt' % tag)
        t = f.read_text(errors='replace') if f.exists() else ''
        m = re.search(r'^check: \w+ \| (\d+)/(\d+) checks', t, re.M)
        if not m: return None
        names = {l[2:].split(':')[0].strip() for l in t.splitlines() if l.startswith('- ')}
        mt = self.W / ('mat_%s.txt' % tag)
        names |= {'materialize ' + l[2:].split(':')[0].strip() for l in (mt.read_text(errors='replace').splitlines() if mt.exists() else []) if l.startswith('- ')}
        return int(m.group(1)), names

    def _no_progress(self, prev, cur):
        """12-01 owner: stop retrying when a repair round fixed nothing: no more checks pass and every failure of the previous
        round still fails"""
        return bool(prev and cur and cur[0] <= prev[0] and prev[1] and prev[1] <= cur[1])

    def retry_failures(self, tag, ok):
        # like run_task after authoring: up to two bounded resumes with the host's remaining failures
        initial_tag = tag
        prev = None
        for k in range(1, RETRY_ROUNDS + 1):
            if ok: break
            cur = self._check_state(tag)
            if self._no_progress(prev, cur):
                self.log('no_progress', tag=tag, passed=cur[0], failing=sorted(cur[1])[:8])
                return False
            prev = cur or prev
            txt = self.W / ('check_%s.txt' % tag)
            fails = [l for l in txt.read_text().splitlines() if l.startswith('- ')] if txt.exists() else []
            mt = self.W / ('mat_%s.txt' % tag)
            fails = [l for l in (mt.read_text().splitlines() if mt.exists() else []) if l.startswith('- ')] + fails
            if not fails:   # the check could not run at all -- say what is missing
                raw = txt.read_text()[-600:] if txt.exists() else ''
                missing = [n for n in ('repo/CHAIN.json', 'repo/problem.md') if not (self.W / n).exists()]
                fails = ['- the full check could not run; missing: %s; output tail: %s' % (missing or 'nothing', raw.strip() or 'empty')]
            prose = [f for f in fails if f[2:].split(':')[0] in PROSE_GATES]
            if prose and self.stmt_fix('%s_stmt%d' % (tag, k), prose):
                fails = [f for f in fails if f not in prose]
                if not fails:
                    ok, _, _ = self.host_check('%s_stmt%d' % (tag, k)); tag = '%s_stmt%d' % (tag, k); continue
            fmsg = self.lock_note + ('The host full check still reports these failures. Continue from the current files, fix them and run the full '
                    'check until it passes; finish with the DONE line, or REJECT with the reason:\n\n' + '\n'.join(f[:900] for f in fails[:15]))
            rtag = '%s_retry%d' % (initial_tag, k)
            reports = [self.W / ('%s_%s.txt' % (prefix, rtag)) for prefix in ('check', 'mat')]
            before = {p: p.stat().st_mtime_ns for p in reports if p.is_file()}
            self.lock_note = ''
            ok = self.resume(rtag, fmsg, T_RETRY)
            self.log('retry_' + tag, round=k, passed=ok, failing=len(fails))
            if any(p.is_file() and p.stat().st_mtime_ns != before.get(p) for p in reports):
                tag = rtag
            else:
                prev = None
        return ok

    # ---------------------------------------------------------------- stage 1 (v3 run_task.sh)
    def author(self):
        r = sh([str(BIN / 'author.sh'), str(self.W), self.lang, str(T_AUTHOR)], timeout=6 * 3600)
        self.log('author', out=r.stdout.strip()[-200:])
        return self.post_author()

    def post_author(self, wait_pid=None):
        # 11-26: --from postauthor --wait-pid <author.sh pid> takes over an authoring session started by an older pipeline process
        while wait_pid and os.path.exists('/proc/%s' % wait_pid): time.sleep(60)
        if wait_pid: self.log('author', out='taken over after pid %s' % wait_pid)
        if self.api_dropped('author1'):
            time.sleep(120)
            ok = self.resume('resume_api', 'Continue the task from the original instructions and finish with the DONE line as soon as the full check passes, or REJECT with the reason.', T_API)
            self.log('author_api_resume', passed=ok)
        if (self.W / 'repo' / 'problem.md').exists():   # 12-02: stalled after statement_written -> preserve problem.md and resume full checks
            return self.statement_stage(self.st.get('draft_tag') or 'host1')
        for n in range(1, HOST_ROUNDS + 1):
            session = 'author1' if n == 1 else 'resume%d' % (n - 1)
            rj = self.rejected(session)
            if rj and not any((self.W / p).exists() for p in ('repo/CHAIN.json', 'CHAIN.json')):
                return self.finish('REJECT_AUTHOR', reason=rj[:300])
            ok, mout, cout = self.host_check('host%d' % n, draft=True)
            self.log('host_check', round=n, draft=True, passed=ok, head=(cout.splitlines() or [''])[0][:160])
            if ok:
                if (self.W / 'HOLD_BEFORE_STATEMENT').exists():   # 11-26 user: look at the chain and requirements before the statement is written
                    self.st['draft_tag'] = 'host%d' % n
                    return self.finish('HOLD_STATEMENT', reason='draft check passed; --from statement writes problem.md')
                return self.statement_stage('host%d' % n)
            # 12-01: the session that produced this tree (author1, then resume<n-1>) may end with REJECT; take it at every round
            if rj:
                return self.finish('REJECT_AUTHOR', reason=rj[:300])
            if n == HOST_ROUNDS:
                return self.finish('REJECT_CHECKS', reason='host checks failing after %d resumes' % (HOST_ROUNDS - 1))
            if n >= 2 and self._no_progress(self._check_state('host%d' % (n - 1)), self._check_state('host%d' % n)):   # 12-01 owner
                return self.finish('REJECT_CHECKS', reason='no progress: resume %d fixed none of the failing host checks' % (n - 1))
            mat = [l for l in mout.splitlines() if l.startswith('- ')]
            chk = [l[:700] for l in re.split(r'^check: ', cout, flags=re.M)[0].splitlines() if l.startswith('- ')]
            notests = 'no benchmark test files found' in cout or 'produced no test results' in cout
            head = ('Your benchmark tests are missing or did not run, so almost every check fails for that one reason. Do this first, before '
                    'anything else: write the benchmark test files now (JS/TS *.test.js|*.spec.ts, Python test_*.py, Rust tests/*.rs, Go *_test.go; '
                    'each title starts with its [Sk.Rn] id), one or more tests for every requirement in CHAIN.json, then run %s and fix what '
                    'it reports. Do not re-explore the repository; CHAIN.json and the materialized reference already hold what you need.\n\n' % RUN) if notests else ''
            msg = (head + 'The host verification of your task reports failures. Continue from the current files and fix them.\n\n' +
                   ''.join('- materialize: %s\n' % l[2:] for l in mat) + '\n'.join(chk) +
                   '\n\nRun %s, and finish with the DONE line as soon as the full run passes (or REJECT with the reason).' % RUN)
            (self.W / ('resume%d.msg' % n)).write_text(msg)
            sh([str(BIN / 'resume.sh'), str(self.W), str(self.W / ('resume%d.msg' % n)), str(self.W / ('resume%d' % n)), str(T_RESUME1 if n == 1 else T_RESUME2)], timeout=8000)

    # ---------------------------------------------------------------- 1b statement writer (11-26 user)
    # The author (session 1) writes CHAIN.json (requirements, bases, `public`, `standards`) and the tests, checking against the draft
    # statement (check.py --draft). A second session in <W>/stmt_ws, which holds only the base tree and INPUT.md (the goal, `public` and the
    # `statement` requirements), writes problem.md; it never sees the tests, the reference or the hidden requirements.
    def _chain(self):
        return json.loads((self.W / 'repo' / 'CHAIN.json').read_text())

    @staticmethod
    def _n(x): return re.sub(r'\s+', ' ', x or '').strip().lower()

    def _stmt_reqs(self, ch):
        out = []
        for st in ch.get('steps') or []:
            out += [(st.get('title') or st.get('id'), r) for r in st.get('requirements') or []]
        out += [('The whole feature', r) for r in ch.get('e2e') or []]
        return [(t, r) for t, r in out if isinstance(r, dict) and str(r.get('basis') or '').strip().startswith('statement')]

    def pending(self):
        """statement requirements problem.md does not hold and `public` names it does not give in backticks"""
        ch = self._chain(); pm = self.W / 'repo' / 'problem.md'; pt = pm.read_text() if pm.exists() else ''
        reqs = [(t, r) for t, r in self._stmt_reqs(ch)
                if not (str(r['basis']).partition(':')[2].strip() and self._n(str(r['basis']).partition(':')[2]) in self._n(pt))]
        pub = [p for p in ch.get('public') or [] if isinstance(p, dict) and p.get('name') and '`%s`' % str(p['name']).strip() not in pt]
        return ch, reqs, pub

    def _input(self, ch, reqs, pub, add):
        fmt_pub = lambda P: '\n'.join('- `%s`%s: %s' % (p['name'], (' (in `%s`)' % p['module']) if p.get('module') else '', p.get('what', '')) for p in P) or '- none'
        out = ['# Feature', str(ch.get('feature') or ''), '', '# Language', self.lang, '']
        stds = [str(x.get('document') or '') if isinstance(x, dict) else str(x) for x in ch.get('standards') or []]
        if stds and not add:   # 11-26 (statemachine575s): the request names the standards the feature follows; their details stay derivable
            out += ['# Standards', '\n'.join('- ' + d for d in dict.fromkeys(re.sub(r',? section .*$', '', x).strip() for x in stds) if d), '']
        if add:
            out += ['# Add', 'problem.md already exists and stays word for word. Add sentences for the interface facts and requirements below only, '
                    'and add their ids to STATEMENT_MAP.json (keep its other entries); map an interface fact as `public:<name>`.', '', '## Interface facts', fmt_pub(pub), '', '## Requirements']
        else:
            out += ['# Interface facts', fmt_pub(ch.get('public') or []), '', '# Requirements']
        last = None
        for t, r in reqs:
            if t != last: out += ['', '## ' + str(t)]; last = t
            # 11-26 (valibot802s S2.R1): the author's drafted sentence (a `statement:` basis) can hold details its short text drops
            # ("respectively"), so the writer gets that sentence when there is one
            b = str(r.get('basis') or '')
            d = str(r.get('drafted') or '') or (b.split(':', 1)[1].strip() if b.startswith('statement:') else '')
            out.append('- %s: %s' % (r.get('id'), d if len(d.split()) >= 4 else str(r.get('text') or '').strip()))
        (self.W / 'stmt_ws' / 'INPUT.md').write_text('\n'.join(out) + '\n')

    def _stmt_ws(self):
        ws = self.W / 'stmt_ws'
        if not (ws / 'repo').exists():
            (ws / 'repo').mkdir(parents=True)
            r = subprocess.run('git -C %s archive HEAD | tar -x -C %s' % (str(self.W / 'repo'), str(ws / 'repo')), shell=True)
            if r.returncode: return None
        return ws

    def _merge(self, ids, tag, allowed_lock, pub=()):
        """copy the writer's problem.md into the task and fill the `statement:` bases; -> list of problems for the writer"""
        ws = self.W / 'stmt_ws'; src = ws / 'repo' / 'problem.md'
        if not src.exists(): return ['problem.md is missing']
        try: mp = json.loads((ws / 'repo' / 'STATEMENT_MAP.json').read_text())
        except Exception as e: return ['STATEMENT_MAP.json is missing or not valid JSON (%s)' % str(e)[:80]]
        pm = self.W / 'repo' / 'problem.md'; prev = pm.read_text() if pm.exists() else None
        new = src.read_text()
        if allowed_lock and self.lock.active():
            pm.write_text(new)
            # 11-30 (gogit1731v): interface facts the author adds after the lock need their sentence too; the guard allowed only requirement
            # sentences, so every added `public` name was undone and from_entry kept failing.  A sentence mapped to `public:<name>`, or any
            # mapped sentence naming a pending public name in backticks, is allowed.
            allowed = [str(mp.get(i) or '') for i in ids] + [str(v) for k, v in mp.items()
                                                               if any(k == 'public:' + n or '`%s`' % n in str(v) for n in pub)]
            ok, note = self.lock.guard(prev, 'fn', tag, allowed=allowed)
            if not ok: return ['problem.md is fixed: keep every existing sentence word for word and only add sentences for the listed ids. ' + note[:600]]
        else:
            pm.write_text(new)
        ch = self._chain(); probs = []; pt = self._n(pm.read_text())
        byid = {r.get('id'): r for _, r in self._stmt_reqs(ch)}
        for i in ids:
            sent = str(mp.get(i) or '').strip()
            if not sent: probs.append('%s has no entry in STATEMENT_MAP.json' % i); continue
            if self._n(sent) not in pt: probs.append('%s: the mapped sentence is not in problem.md exactly: %s' % (i, sent[:200])); continue
            if i in byid:
                b = str(byid[i].get('basis') or '')   # 11-26: keep the author's drafted sentence; a rewrite of the statement starts from it again
                if 'drafted' not in byid[i] and b.startswith('statement:') and len(b.split()) >= 5: byid[i]['drafted'] = b.split(':', 1)[1].strip()
                byid[i]['basis'] = 'statement: ' + sent
        for p in ch.get('public') or []:
            if isinstance(p, dict) and p.get('name') and '`%s`' % str(p['name']).strip() not in pm.read_text():
                probs.append('interface fact `%s` is not named in backticks in problem.md' % p['name'])
        (self.W / 'repo' / 'CHAIN.json').write_text(json.dumps(ch, indent=1, ensure_ascii=False))
        return probs

    def _stmt_run(self, tag, msg=None, turns=T_STMT):
        ws = self.W / 'stmt_ws'
        if msg is None:
            r = sh([str(BIN / 'author.sh'), str(ws), self.lang, str(turns), str(PG / 'prompts' / 'statement.md')], timeout=3 * 3600)
        else:
            (ws / ('%s.msg' % tag)).write_text(msg)
            r = sh([str(BIN / 'resume.sh'), str(ws), str(ws / ('%s.msg' % tag)), str(ws / tag), str(turns)], timeout=3 * 3600)
        self.log('statement_writer', tag=tag, out=(r.stdout or '').strip()[-160:])

    def _stmt_round(self, tag, ids, first, add, msg=None, pub=()):
        if first: self._stmt_run(tag)
        else:
            pm = self.W / 'repo' / 'problem.md'
            if pm.exists(): (self.W / 'stmt_ws' / 'repo' / 'problem.md').write_text(pm.read_text())   # deletions made by trimming rounds
            self._stmt_run(tag, msg)
        for k in (1, 2):
            probs = self._merge(ids, tag, add, pub)
            if not probs: return True
            self._stmt_run('%s_fix%d' % (tag, k), 'The host found these problems. Fix them in problem.md and STATEMENT_MAP.json, then finish with the DONE line:\n'
                           + '\n'.join('- ' + x for x in probs[:15]), T_STMT_FIX)
        probs = self._merge(ids, tag, add, pub)
        self.log('statement_merge', tag=tag, problems=probs[:5])
        return not probs

    def statement_stage(self, draft_tag):
        pm = self.W / 'repo' / 'problem.md'
        if not pm.exists() or not (self.W / 'stmt_ws' / 'author1.json').exists():
            ws = self._stmt_ws()
            if ws is None: return self.finish('REJECT_CHECKS', reason='could not build the statement writer workspace')
            ch, reqs, pub = self.pending()
            self._input(ch, reqs, pub, add=False)
            ok = self._stmt_round('stmt1', [r.get('id') for _, r in reqs], first=True, add=False)
            self.log('statement_written', ok=ok, words=self._words(), statement_reqs=len(reqs), public=len(ch.get('public') or []))
        else:
            self.sync_statement('stmt_resume', locked=False)
        for n in range(1, HOST_ROUNDS + 1):
            ok, mout, cout = self.host_check('full%d' % n)
            self.log('host_check', round=n, full=True, passed=ok, head=(cout.splitlines() or [''])[0][:160])
            if ok: return self.locked_ready()
            if n == HOST_ROUNDS: return self.finish('REJECT_CHECKS', reason='host checks failing after the statement writer and the author fixed them')
            if n >= 3 and self._no_progress(self._check_state('full%d' % (n - 1)), self._check_state('full%d' % n)):
                return self.finish('REJECT_CHECKS', reason='no progress: full round %d fixed none of the failing host checks' % (n - 1))
            try: fl = json.loads((self.W / ('check_full%d.json' % n)).read_text()).get('failures') or {}
            except Exception: fl = {}
            lines = ['- %s: %s' % (k, v) for k, v in fl.items()]
            # 12-02: route strictly by gate responsibility (PROSE_GATES -> statement writer; code/test/chain gates -> author + sync_statement).
            # On round 1, call_order_stated also goes to stmt_fix first in case the writer dropped input order from INPUT.md.
            stmt_keys = set(PROSE_GATES) | ({'call_order_stated'} if n == 1 else set())
            to_stmt = [l for k, l in zip(fl, lines) if k in stmt_keys]
            to_author = [l for k, l in zip(fl, lines) if k not in PROSE_GATES and not (n == 1 and k == 'call_order_stated')] \
                        + ['- materialize: ' + l[2:] for l in mout.splitlines() if l.startswith('- ')]
            if not fl and not to_author and not to_stmt:
                to_author = ['- the full check could not run; output tail: ' + cout[-500:]]
            if to_stmt: self.stmt_fix('stmtfix%d' % n, to_stmt)
            if to_author:
                msg = ('The host verification of your task, now with the problem.md its writer produced, reports failures. Continue from the current files and '
                       'fix them in the tests, CHAIN.json or the interface facts; you do not edit problem.md (a requirement or interface fact you add goes to its writer):\n\n'
                       + '\n'.join(x[:700] for x in to_author) + '\n\nRun %s, and finish with the DONE line as soon as the full run passes (or REJECT with the reason).' % RUN)
                (self.W / ('resume_full%d.msg' % n)).write_text(msg)
                sh([str(BIN / 'resume.sh'), str(self.W), str(self.W / ('resume_full%d.msg' % n)), str(self.W / ('resume_full%d' % n)), str(T_RESUME1)], timeout=8000)
                self.sync_statement('resume_full%d' % n, locked=False)

    def stmt_fix(self, tag, fails):
        """prose failures of problem.md go back to its writer"""
        if not (self.W / 'stmt_ws' / 'author1.json').exists(): return
        pm = self.W / 'repo' / 'problem.md'
        if pm.exists(): (self.W / 'stmt_ws' / 'repo' / 'problem.md').write_text(pm.read_text())
        ids = [r.get('id') for _, r in self._stmt_reqs(self._chain())]
        msg = ('The host check of problem.md reports these problems. Fix them by editing problem.md (and STATEMENT_MAP.json for every sentence you change), '
               'keeping every requirement and interface fact stated, then finish with the DONE line:\n' + '\n'.join(f[:700] for f in fails[:12]))
        self._stmt_run(tag, msg, T_STMT_FIX)
        probs = self._merge(ids, tag, self.lock.active())
        self.log('statement_fix', tag=tag, problems=probs[:5])
        return not probs

    def sync_statement(self, tag, locked=True):
        """requirements or interface facts the author added to the statement since problem.md was written go to its writer"""
        if not (self.W / 'stmt_ws' / 'author1.json').exists(): return
        if V2 and self.lock.active(): return   # v2: problem.md is final once locked
        try: ch, reqs, pub = self.pending()
        except Exception: return
        if not reqs and not pub: return
        self._input(ch, reqs, pub, add=True)
        ok = self._stmt_round(tag + '_stmtadd', [r.get('id') for _, r in reqs], first=False, add=locked and self.lock.active(),
                              msg='The task changed: ../INPUT.md now lists, under "Add", interface facts and requirements problem.md does not state yet. '
                                  'Add a sentence for each to problem.md, keep every existing sentence word for word, add their ids to STATEMENT_MAP.json '
                                  '(an interface fact as `public:<name>`), '
                                  'and finish with the DONE line. When problem.md already states an item, in any wording, map its id to that existing '
                                  'sentence and add nothing for it.',   # 11-26 (valibot802t): a re-listed requirement was stated a second time
                              pub=[str(p.get('name')).strip() for p in pub])
        self.log('statement_sync', tag=tag, added_reqs=[r.get('id') for _, r in reqs], added_public=[p.get('name') for p in pub], ok=ok)

    # ---------------------------------------------------------------- stage 2 (v3 derivability audit gate)
    def unfair_msg(self, rv, extra='', who='A derivability audit of your task'):
        # only the unfair items go back: strength is guarded mechanically (mutation_kill, stub_kill), and the audit's
        # "assert more / state more" suggestions add new pins and push problem.md toward a checklist.
        # 11-16: one message for the audit and the post-solve fairness judge (resume_fair.msg used to be written by hand)
        fixes = ['%s%s:\n  problem: %s\n  fix: %s' % (
                 x.get('test'), ' [needed behaviour: keep the requirement; narrow the assertion to what its basis fixes]' if x.get('kind') == 'needed' else
                 ' [free choice]' if x.get('kind') == 'free_choice' else '',
                 x.get('detail') or x.get('evidence'),
                 x.get('fix') or x.get('evidence'))
                 for x in rv.get('unfair') or []]
        if V2:
            return (who + ' found assertions that check more than the task fixes. The tests examine the requirements in CHAIN.json, above all the '
               'hidden ones (basis repo/domain), which problem.md deliberately does not state. Continue from the current files and change tests '
               'only: relax each listed assertion to what its requirement\'s basis (problem.md, the cited base code or specification) does fix '
               '(observable state, properties, sets; list real free choices under `free_choices`), keep the requirement and keep testing it; '
               'delete an assertion only when nothing derivable is left of it, and a requirement only when no test can check anything '
               'derivable of it. problem.md is final: never edit it, never add `public` entries, never change a requirement\'s basis to '
               '`statement`.\n\n' + '\n'.join('- ' + f for f in fixes[:35]) +
               '\n\nApply the same fix pattern to any sibling test or helper carrying the same detail, and leave every other test byte for '
               'byte as it is so the re-review stays scoped.' + extra +
               '\n\nThen run %s, and finish with the DONE line as soon as the full run passes.' % RUN)
        return (who + ' found assertions a solver cannot derive from problem.md and the repository. '
               'Continue from the current files and apply every concrete `fix` method listed below. For each item, follow its `fix` '
               'directly (delete or relax pinned free-choice assertions to check observable state/properties/sets and list under `free_choices`; '
               'for needed behaviour, keep the behavioral test and update its requirement in `CHAIN.json` to a `statement` basis with `why_stated`, '
               'or add interface facts under `public` so the statement writer adds its sentence). You do not edit problem.md yourself except '
               'to delete the sentence of a requirement you drop (the context, entry, signature and option sentences stay: the solver sees only '
               'problem.md, never CHAIN.json or its `public` list), or to restore word for word a sentence an earlier trimming round '
               'deleted (listed below when there is one) when the assertion rests on it.\n\n' + '\n'.join('- ' + f for f in fixes[:35]) +
               self.ledger_text() +
               '\n\nAlso apply the same fix pattern to any sibling test or helper explicitly carrying the same hidden detail, and leave '
               'every other test and helper byte for byte as it is so the re-review stays scoped (12-01).' + extra +
               '\n\nStatement: ' + str(rv.get('statement', ''))[:600] +
               '\n\nThen run %s, and finish with the DONE line as soon as the full run passes.' % RUN)

    def repeat_text(self, rv, hist):
        """12-01 (owner, C): a free-choice assertion the previous review also judged unfair was not fixed by a rewrite (oxvg128w S5.R6
        four rounds, obsidian1132w S2.R6 six); the next repair drops it instead of trying another rewrite. Needed behaviour keeps its test."""
        import review_ws as RW
        if len(hist) < 2: return ''
        try: prv = json.loads(Path(hist[-2]['file']).read_text())
        except Exception: return ''
        ids = lambda items: set(RW.ids_named(' '.join(str(x.get('test', '')) for x in items if isinstance(x, dict))))
        # only narrow items (one or two tests): a broad item ("every test uses a hand-made stub", opa9242w 12 ids) is a fixture
        # problem that a rewrite can fix, and dropping its tests would empty the task
        cur = [x for x in rv.get('unfair') or [] if isinstance(x, dict) and x.get('kind') != 'needed' and 0 < len(ids([x])) <= 2]
        rep = sorted(ids(cur) & ids(prv.get('unfair') or []))
        if not rep: return ''
        self.log('repeat_unfair', ids=rep)
        return ('\n\nThe previous review judged these same tests unfair and the last repair did not resolve them: %s. Do not rewrite them '
                'again. Delete each such assertion and keep the requirement, testing it instead through what its basis does fix; delete a '
                'test only when nothing derivable is left of it, and a requirement only when no test can check anything derivable of it. '
                'problem.md is final: never edit it.' % ', '.join(rep))

    def ledger_text(self):
        lg = self.lock.ledger_open() if self.lock.active() else []
        return ('\n\nSentences earlier trimming rounds deleted from problem.md (restore one only word for word, and only when an item above rests on it):\n'
                + '\n'.join('- ' + x[:400] for x in lg)) if lg else ''

    # -------- 2b minimise (v3 REVIEW_UNIT step 5 + MINIMIZE_DEVICE): one round that deletes from problem.md what is derivable
    def _chain_reqs(self):
        try: ch = json.loads((self.W / 'repo' / 'CHAIN.json').read_text())
        except Exception: return {}
        return {r.get('id'): r for r in [r for st in ch.get('steps') or [] for r in st.get('requirements') or []] + list(ch.get('e2e') or []) + list(ch.get('keep') or [])}

    def with_full_minimise(self, rv, hist):
        # 11-30 (valibot802v): a scoped review judges only the sentences gained since the last review, so the REMOVE items of the latest
        # full review (left unapplied while it had unfair items) come along; minimise_items drops those whose sentence is gone
        full = [h for h in hist if h.get('scope', 'full') == 'full' and h.get('file')]
        try: old = json.loads(Path(full[-1]['file']).read_text()).get('minimise') or [] if full else []
        except Exception: old = []
        seen = {self._n(str(x.get('sentence'))) for x in rv.get('minimise') or []}
        return dict(rv, minimise=list(rv.get('minimise') or []) + [x for x in old if self._n(str(x.get('sentence'))) not in seen])

    def minimise_items(self, rv):
        # REMOVE items with evidence; a cited base path:line must exist in the base
        out = []
        # 12-01 (effect9752w): a sentence a repair or fairness round restored or added was needed by a failing solve or an unfair
        # assertion; a later trim removed both such sentences again and the next solve was a false pass on exactly them. Those stay.
        keep = []
        try: keep += [x.get('segment') for x in json.loads((self.W / 'statement_ledger.json').read_text()) if x.get('restored')]
        except Exception: pass
        try: keep += [x.get('segment') for x in json.loads((self.W / 'statement_added.json').read_text())]
        except Exception: pass
        keep = [self._n(k) for k in keep if k]
        for x in rv.get('minimise') or []:
            d, sent, ev = str(x.get('decision') or '').upper(), str(x.get('sentence') or '').strip(), str(x.get('evidence') or '').strip()
            if d != 'REMOVE' or not sent or not ev: continue   # 11-25 lock: GENERALISE rewrites are no longer applied
            ns = self._n(sent.strip('"').rstrip('.'))
            if any(ns and (ns in k or k in ns) for k in keep): continue
            try: cur = self._n((self.W / 'repo' / 'problem.md').read_text())
            except Exception: cur = ''
            if self._n(sent.strip('"').rstrip('.')) not in cur: continue   # 11-30: the sentence is gone (an earlier review's item)
            bad = False
            for path, k in re.findall(r'(?:base/)?([\w./-]+\.\w+):(\d+)', ev):
                g = sh(['git', '-C', str(self.W / 'repo'), 'show', 'HEAD:' + path])
                if g.returncode != 0 or not 1 <= int(k) <= len(g.stdout.splitlines()): bad = True
            if bad: continue
            out.append({'decision': d, 'sentence': sent[:600], 'evidence': ev[:500], 'tests': [str(t) for t in x.get('tests') or []][:8],
                        'rewrite': str(x.get('rewrite') or '')[:400]})
        return out

    def _tree(self, op):
        return self._snap(op, self.W / 'premin.tgz')   # 11-16: one snapshot routine (handles files the reference deletes)

    def _words(self):
        try: return len((self.W / 'repo' / 'problem.md').read_text().split())
        except Exception: return None

    trim_intro = ('A review of your task marked facts in problem.md that a solver can work out from the base, the domain or another sentence, '
                  'and facts no test needs. Continue from the current files and trim problem.md so that the solver has to read the base and infer:\n')

    def minimise(self, rv, source='review'):
        items = self.minimise_items(rv)
        self.log('minimise_candidates', reported=len(rv.get('minimise') or []), usable=len(items))
        # 11-30 (user): the last trim before the first solve also tidies the statement once (tidy(): duplicates merged, rules grouped)
        do_tidy = source == 'review' and not self.st.get('tidy') and (self.W / 'stmt_ws' / 'author1.json').exists()
        if not (items or do_tidy) or not self._tree('save'): return None
        w0 = self._words()
        pm = self.W / 'repo' / 'problem.md'; t0 = pm.read_text() if pm.exists() else None
        if not items:
            self.tidy()
            if not pm.exists() or pm.read_text() == t0: return None   # nothing changed: the reviewed version goes to the solver
            self.st['minimise'] = {'state': 'review_pending', 'rounds': [], 'items': [], 'words_before': w0, 'words_after': self._words(), 'source': source}
            return self.min_done(w0, 'tidied problem.md')
        lst = '\n'.join('- %s: %s\n  evidence: %s%s%s' % (i['decision'], i['sentence'], i['evidence'],
                        ('\n  tests resting on it: ' + ', '.join(i['tests'])) if i['tests'] else '', '') for i in items)
        msg = (self.trim_intro +
               '1. Delete each sentence or clause below from problem.md. Keep every other word of problem.md as it is: this round only deletes '
               '(the host undoes any added or reworded text), and the host records each deletion so that a later repair can restore it.\n'
               '2. Keep the remaining text grammatical by deleting whole clauses, not by rewording.\n'
               '3. Update CHAIN.json: a requirement whose basis quoted a removed sentence gets the basis `repo: <path:line>` or `domain: <reason>` '
               'with that evidence and loses its why_stated, so that no test rests on nothing; every `statement:` basis quotes the new problem.md verbatim.\n'
               '4. A rule that makes the code reject or flag an input stays stated unless base code applies the same check to the same kind of '
               'input or another problem.md sentence fixes it; evidence must be in the base repository; a borderline fact becomes the goal it serves rather than staying verbatim.\n'
               '5. Keep the reference and the tests as they are. When the host check reports a value the tests expect that neither problem.md '
               'nor a cited base line shows, keep that fact stated.\n\n' + lst +
               '\n\nThen run %s, and finish with the DONE line as soon as the full run passes.' % RUN)
        ok = self.resume('resume_min', msg, T_MIN)
        ok = self.retry_failures('resume_min', ok)
        self.st['minimise'] = {'state': 'review_pending', 'rounds': [], 'items': items, 'words_before': w0, 'words_after': self._words(), 'source': source}
        self.log('minimise', passed=ok, items=len(items), words_before=w0, words_after=self._words())
        if not ok: return self.revert_min('minimise round broke host checks')
        if do_tidy: self.tidy()
        self.st['minimise']['words_after'] = self._words()
        if pm.exists() and pm.read_text() == t0:   # 11-26: the round deleted nothing (the lock undid a reworded edit); the reviewed
            return self.revert_min('problem.md unchanged by the trim round')   # version and its solves stand, no fresh review or solve
        return self.min_done(w0, 'minimised problem.md (%d items)' % len(items))

    def min_done(self, w0, what):
        # 12-01 (user, proposal 2): minimise is part of the last review. That review lists its REMOVE items only after re-deriving every
        # test resting on them from the remaining text (prompts/review.md step 4), so a trim after the review goes to the solver
        # without a fresh review: of 23 fresh reviews after such a trim (11-12..11-30), 20 found nothing, and the post-solve fairness
        # line restores a ledger sentence a failing solve shows was needed. A trim after a false pass (fptrim) is still reviewed.
        mn = self.st['minimise']
        if mn.get('source') != 'review':
            return self.finish('READY_FOR_REVIEW', reason='%s %s -> %s words; fresh review next' % (what, w0, self._words()))
        mn['state'] = 'kept'; mn['unreviewed'] = True; mn['words_final'] = self._words()
        return self.finish('READY', reason='%s %s -> %s words; minimise kept without a fresh review' % (what, w0, mn['words_final']))

    # -------- 2c tidy (11-30 user): problem.md is built sentence by sentence (the lock lets rounds only delete or restore, sync only
    # appends), so it collects duplicates and loose order. Once, in the last trim before the first solve, its writer rewrites it for
    # order and duplicates; the host keeps the result only when it adds no word, name, value or negation, every requirement still maps
    # to a sentence and the host check passes. The fresh full review that follows every trim judges the tidied text.
    TIDY_MSG = ('problem.md grew sentence by sentence over several rounds. Rewrite it once so that it reads as one issue and says exactly '
                'what it says now:\n'
                '1. Merge sentences that state the same fact, in any wording, into one sentence; keep every distinct fact, value, name and negation.\n'
                '2. Order it in the layout of your instructions: the title; the context with its "Currently" gap; the request that names the '
                'standards and the new entries; the rules grouped by topic, one paragraph or list per topic; last, the sentence that the '
                'existing behaviour keeps working.\n'
                '3. Use only words that problem.md already holds, apart from short joining words (and, or, both, each, also, its, their); '
                'add no fact, name, value or example.\n'
                '4. Make the new text no longer than the current one.\n'
                '5. Update STATEMENT_MAP.json so that every id maps to the sentence of the new problem.md that states it, copied exactly.\n'
                'Then finish with the DONE line.')
    JOIN = set('a an the and or both each also its their this that these those it is are be as of to in on for with by from at when then '
               'which who whose one same either neither any every all'.split())

    @staticmethod
    def tidy_guard(before, after, join=JOIN):
        """-> reasons the tidied text is not kept (empty: keep it)"""
        W_ = lambda t: [w.strip('.,;:!?()[]"\'*').lower() for w in t.split()]
        probs = []
        if len(after.split()) > len(before.split()): probs.append('longer: %d > %d words' % (len(after.split()), len(before.split())))
        tick = lambda t: set(re.findall(r'`([^`]+)`', t))
        if tick(after) - tick(before): probs.append('new code names: %s' % sorted(tick(after) - tick(before))[:8])
        lit = lambda t: set(re.findall(r'\d+(?:\.\d+)?', t)) | set(re.findall(r'"[^"]+"', t))
        if lit(after) - lit(before): probs.append('new values: %s' % sorted(lit(after) - lit(before))[:8])
        new = {w for w in W_(after) if w} - {w for w in W_(before) if w} - join
        if new: probs.append('new words: %s' % sorted(new)[:12])
        # 12-01: no fresh review reads the tidied text (min_done), so it keeps every content word of the old text somewhere
        lost = {w for w in W_(before) if w} - {w for w in W_(after) if w} - join
        if lost: probs.append('words dropped: %s' % sorted(lost)[:12])
        neg = lambda t: {(a, b) for a, b in zip(W_(t), W_(t)[1:]) if a in stmtlock.NEG or a.endswith("n't")}
        if neg(before) - neg(after): probs.append('negations dropped: %s' % sorted(' '.join(x) for x in neg(before) - neg(after))[:6])
        return probs

    def tidy(self):
        ws = self.W / 'stmt_ws'; pm = self.W / 'repo' / 'problem.md'; mp = ws / 'repo' / 'STATEMENT_MAP.json'; cj = self.W / 'repo' / 'CHAIN.json'
        if not (ws / 'author1.json').exists() or not pm.exists(): return False
        before = pm.read_text(); mp0 = mp.read_text() if mp.exists() else None; cj0 = cj.read_text()
        (self.W / 'problem.pretidy.md').write_text(before)
        (ws / 'repo' / 'problem.md').write_text(before)
        ch = self._chain(); self._input(ch, self._stmt_reqs(ch), [], add=False)   # 11-30: every requirement id the map must keep (INPUT.md held only the last "Add" list)
        self._stmt_run('stmt_tidy', self.TIDY_MSG, T_STMT_FIX)
        src = ws / 'repo' / 'problem.md'; after = src.read_text() if src.exists() else before
        ids = [r.get('id') for _, r in self._stmt_reqs(self._chain())]
        probs = self.tidy_guard(before, after) if after != before else ['unchanged']
        if not probs:   # writes problem.md and fills the `statement:` bases from STATEMENT_MAP.json
            probs = self._merge(ids, 'stmt_tidy', False)
        if probs and probs != ['unchanged']:   # 11-30 (valibot802v: a merged sentence lost one id in the map): one fix round, as for the writer's other rounds
            pm.write_text(before); cj.write_text(cj0)
            self._stmt_run('stmt_tidy_fix1', 'The host found these problems. Fix them in problem.md and STATEMENT_MAP.json, keeping to the same rules, '
                           'then finish with the DONE line:\n' + '\n'.join('- ' + x for x in probs[:12]), T_STMT_FIX)
            after = src.read_text() if src.exists() else before
            probs = self.tidy_guard(before, after) if after != before else ['unchanged']
            if not probs: probs = self._merge(ids, 'stmt_tidy_fix1', False)
        if not probs:
            ok, _, cout = self.host_check('tidy')
            if not ok: probs = ['host check: ' + (cout.splitlines() or [''])[0][:200]]
        if probs:   # keep the version before the tidy
            pm.write_text(before); src.write_text(before); cj.write_text(cj0)
            if mp0 is not None: mp.write_text(mp0)
        elif self.lock.active():   # the rewritten sentences go to the ledger, so a repair can restore one word for word
            P1 = set(stmtlock.segments(after))
            self.lock.note([p for p in stmtlock.segments(before) if p not in P1], [], 'tidy')
        self.st['tidy'] = {'kept': not probs, 'words_before': len(before.split()), 'words_after': self._words(), 'problems': probs[:5]}
        self.log('tidy', **self.st['tidy'])
        return not probs

    def revert_min(self, why):
        self._tree('restore')
        if self.lock.active():   # 11-25: the deleted sentences are back in problem.md, so their ledger entries close
            self.lock.sync()
        ok, _, _ = self.host_check('unmin')
        self.st.setdefault('minimise', {})['state'] = 'reverted'
        self.log('minimise_revert', why=why, passed=ok)
        if not ok: return self.finish('REJECT_CHECKS', reason='restored pre-minimise version fails host checks (%s)' % why)
        return self.finish('READY', reason='minimise reverted (%s); the reviewed version before it stands' % why)

    def audit_after_min(self, rv, mn, ws=None):
        # the minimised task goes through the v3 audit rule again: repair while the unfair count falls, at most four repairs;
        # a REJECT, a stall or broken host checks restores the reviewed version from before the round
        unfair = rv.get('unfair') or []
        # 12-01 (boa4836w audit3): a post-trim REJECT only reverted the trim and the task went on to the solver; a shallow shortcut
        # rejects the task before any revert (the trim cannot make the tests deeper)
        why = self.shallow_reason(rv, ws)
        if why:
            mn['state'] = 'rejected'
            return self.finish('REJECT_SHALLOW', reason=why)
        if rv.get('verdict') == 'REJECT':
            return self.revert_min('review of the minimised task: REJECT')
        if not unfair:
            mn['state'] = 'kept'; mn['words_final'] = self._words()
            if mn.get('source') == 'falsepass':   # 11-25: a trimmed statement needs fresh solves
                self.st['resolve_after'] = time.time()
            return self.finish('READY', reason='minimise kept: problem.md %s -> %s words' % (mn.get('words_before'), mn['words_final']))
        prev = mn['rounds'][-1] if mn['rounds'] else None
        mn['rounds'].append(len(unfair))
        if len(mn['rounds']) > REPAIR_MAX:   # user 11-12: no stop on a non-falling count, four repairs at most
            return self.revert_min('%d unfair after %d repairs (previous %s)' % (len(unfair), len(mn['rounds']) - 1, prev))
        extra = ('\n\nThe previous round took these facts out of problem.md or rewrote them:\n' +
                 '\n'.join('- %s: %s' % (i['decision'], i['sentence'][:300]) for i in mn.get('items') or []) +
                 '\nWhen an item above rests on one of them, restore that sentence word for word (and return its requirement to a statement basis) '
                 'or relax the assertion as described.')
        mn['state'] = 'review_pending'
        tag = 'resume_minfix%d' % len(mn['rounds'])
        ok = self.resume(tag, self.unfair_msg(rv, extra), T_AUDIT)
        ok = self.retry_failures(tag, ok)
        self.log('minimise_fix', round=len(mn['rounds']), passed=ok, unfair=len(unfair))
        if not ok: return self.revert_min('repair after minimise broke host checks')
        return self.finish('READY_FOR_REVIEW', reason='repair %d after minimise (%d unfair)' % (len(mn['rounds']), len(unfair)))

    def save_reviewed(self, ws):
        # 11-30: the state this review judged becomes the base of the next scoped review (review_ws.py SCOPE.json)
        import shutil
        rl = self.W / 'reviewed_last'; prev_sc = rl / 'shortcut.patch'
        keep_sc = prev_sc.read_bytes() if prev_sc.exists() else None
        sh(['rm', '-rf', str(rl)]); rl.mkdir()
        if (ws / 'tests').exists(): shutil.copytree(str(ws / 'tests'), str(rl / 'tests'))
        for f in ('problem.md', 'CHAIN.json', 'review.json'):
            if (ws / f).exists(): shutil.copy(str(ws / f), str(rl / f))
        if (ws / 'shortcut.patch').exists(): shutil.copy(str(ws / 'shortcut.patch'), str(rl / 'shortcut.patch'))
        elif keep_sc is not None: (rl / 'shortcut.patch').write_bytes(keep_sc)

    def shortcut_gate(self, ws):
        """12-01: rerun the review's shortcut on the host (bin/shortcut_gate.py) -> its measurement, or None when there is no patch"""
        p = Path(ws) / 'shortcut.patch' if ws else None
        if p is None or not p.exists(): p = self.W / 'reviewed_last' / 'shortcut.patch'   # a scoped review that kept the previous one
        if not p.exists(): return None
        for _ in range(2):
            r = sh([str(BIN / 'pgrun.sh'), 'shortcut_gate.py', str(self.W), str(p)], timeout=4000)
            try: m = json.loads(r.stdout.strip().splitlines()[-1])
            except (ValueError, IndexError): m = None
            if not isinstance(m, dict):
                m = {'error': 'shortcut_gate.py printed no result (rc %s): %s' % (r.returncode, (r.stderr or r.stdout)[-300:])}
            error = m.get('error') or ''
            if not error or error.startswith('shortcut.patch does not apply:'):
                break
        return m

    def review_unavailable(self, error, hist, hist_f, review_file=None):
        hist[-1]['not_counted'] = True
        hist_f.write_text(json.dumps(hist, indent=1))
        reason = str(error)[:500]
        if reason.startswith('shortcut.patch does not apply:'):
            self.st.pop('review_infra', None)
            stale = self.W / 'reviewed_last' / 'shortcut.patch'
            if stale.is_file():
                stale.replace(stale.with_name('shortcut_unapplied_%d.patch' % hist[-1]['round']))
            return self.finish('REVIEW_INCOMPLETE', reason=reason)
        attempts = (self.st.get('review_infra') or {}).get('attempts', 0) + 1
        self.st['review_infra'] = {'attempts': attempts, 'retry_after': time.time() + min(900, 60 * attempts)}
        if review_file:
            self.st['review_infra']['review'] = str(Path(review_file).resolve())
        return self.finish('REVIEW_INFRA', reason=reason)

    def shallow_reason(self, rv, ws):
        """-> why the task is shallow (REJECT_SHALLOW), or None: the host-measured gate first, then the review's own fields (11-25)"""
        if getattr(self, '_shallow', (None,))[0] is rv: return self._shallow[1]   # audit() and audit_after_min() share one verdict
        why = self._shallow_why(rv, ws)
        self._shallow = (rv, why)
        return why

    def _shallow_why(self, rv, ws):
        m = self.shortcut_gate(ws)
        if m is not None:
            keep = ('passed', 'total', 'pass_frac', 'effective_lines', 'effective_lines_file', 'gold_effective_lines', 'ratio', 'built', 'prod_files', 'error', 'seconds')
            self.st['shortcut_gate'] = {k: m.get(k) for k in keep if k in m}
            if m.get('error'):
                raise ShortcutUnavailable(str(m['error']))
            lim = min(120, max(SC_LINES, SC_RATIO * (m.get('gold_effective_lines') or 0)))
            shallow = not m.get('error') and bool(m.get('total')) and m['pass_frac'] >= SC_PASS and m['effective_lines'] < lim
            self.log('shortcut_gate', shallow=shallow, limit=round(lim), **self.st['shortcut_gate'])
            if shallow:
                skips = sorted({x for x in rv.get('shortcut_skips') or [] if isinstance(x, str)})
                return ('host rerun of the review\'s shortcut: %d effective lines (limit %d = min(120, max(%d, %.2f x %s reference lines))) pass %d of %d tests; '
                        'the review reported %s lines, skips %s' % (m['effective_lines'], lim, SC_LINES, SC_RATIO, m.get('gold_effective_lines'),
                                                                    m['passed'], m['total'], rv.get('shortcut_lines'), skips))
        # 11-25: a passing shortcut that skips half or more of the sub-tasks means the chain lives only in the reference's helpers
        # (mathjs2994r7: 12 lines in one method passed every test of a 4-step chain); decided here so a lenient ACCEPT cannot pass it
        try:
            nst = len(json.loads((self.W / 'repo' / 'CHAIN.json').read_text()).get('steps') or [])
        except Exception:
            nst = 0
        skips = [x for x in (rv.get('shortcut_skips') or []) if isinstance(x, str)]
        if nst and rv.get('shortcut_passes_all', True) is not False and rv.get('shortcut_meets_statement', True) is not False and 2 * len(set(skips)) >= nst:   # 11-25: a partial shortcut (failing some tests), or one that breaks a stated rule (weak tests, left to the false-pass screen), rejects nothing
            return 'a %s-line shortcut passes every test and skips %s of %d sub-tasks' % (rv.get('shortcut_lines'), sorted(set(skips)), nst)
        return None

    def audit(self, review_file):
        rv = json.loads(Path(review_file).read_text())
        # 11-26 (valibot802s): the review wrote one derivation for "[S3.R1]-[S3.R7]" and never examined the tuple assertion of S3.R2; a
        # review that leaves a test id without a derivation of its own is sent back before it counts as a round
        ws = Path(review_file).parent; tdir = ws / 'tests'
        ttxt = '\n'.join(p.read_text(errors='replace') for p in tdir.rglob('*') if p.is_file()) if tdir.exists() else ''
        import review_ws as RW   # 11-30: Python/Rust ids live in function names (`test_S1_R1_...`); RW reads both forms
        ids = set(RW.TID.findall(ttxt))
        # 11-30 (user): a re-review after a repair, coverage or fairness round reads only the tests that changed since the last review
        # (review_ws.py writes SCOPE.json); its derivations cover the ids in scope
        try: scope = json.loads((ws / 'SCOPE.json').read_text())
        except Exception: scope = {'mode': 'full'}
        if scope.get('mode') == 'scoped': ids &= set(scope.get('ids') or [])
        named = set(RW.ids_named(' '.join(str(x.get('test', '')) for x in rv.get('derivations') or [] if isinstance(x, dict))))
        if ids and ids - named:
            return self.finish('REVIEW_INCOMPLETE', reason='derivations name no entry for: %s -- rerun the review; every test id%s needs its own '
                               'derivation entry' % (', '.join(sorted(ids - named)), ' in SCOPE.json' if scope.get('mode') == 'scoped' else ''))
        self.save_reviewed(ws)
        self.close_probe()
        hist_f = self.W / 'audit_history.json'
        hist = json.loads(hist_f.read_text()) if hist_f.exists() else []
        unfair = rv.get('unfair') or []
        rnd = len(hist) + 1
        keep = self.W / 'reviews' / ('audit%d.json' % rnd)   # 11-25: review_ws is rebuilt each round; keep every round's full review
        keep.parent.mkdir(exist_ok=True); keep.write_text(Path(review_file).read_text())
        hist.append({'round': rnd, 'verdict': rv.get('verdict'), 'unfair': len(unfair),
                     'weak': len(rv.get('weak') or []), 'file': str(keep), 'scope': scope.get('mode', 'full')})
        if scope.get('mode') == 'scoped':
            hist[-1]['scope_ids'] = sorted(scope.get('ids') or [])
        hist_f.write_text(json.dumps(hist, indent=1))
        self.log('audit', round=rnd, verdict=rv.get('verdict'), unfair=len(unfair), weak=len(rv.get('weak') or []), minimise=len(rv.get('minimise') or []), leaks=len(rv.get('leaks') or []),
                 scope=scope.get('mode', 'full'), scope_ids=len(scope.get('ids') or []) if scope.get('mode') == 'scoped' else None, scope_reason=scope.get('reason'))
        if rv.get('leaks') or scope.get('mode') != 'scoped':   # 11-16: keep the latest list for next_step.py and the final label
            new = [{'where': str(x.get('where'))[:200], 'gives_away': str(x.get('gives_away'))[:300]} for x in rv.get('leaks') or []]
            # 11-30: a scoped review looks only at what changed, so its leaks add to the full review's list
            self.st['leaks'] = (self.st.get('leaks') or []) + new if scope.get('mode') == 'scoped' else new
            if not self.st['leaks']: self.st.pop('leaks')
        cov = [x for x in rv.get('uncovered') or [] if isinstance(x, dict)][:COV_MAX]
        # 11-30 (user): only the first full review collects uncovered behaviour; a later full review re-samples the same space and finds
        # new items each time (valibot802t 4,4,7,6,1,5,3,1,4; statemachine575s 6-10), so its new items are recorded, not sent back.
        # Scoped reviews re-list items of the first list that are still missing.
        if cov and scope.get('mode', 'full') == 'full' and any(h.get('scope', 'full') == 'full' for h in hist[:-1]):
            self.log('uncovered_ignored', items=len(cov), why='coverage list closed after the first full review')
            cov = []
        # Defer uncovered items to falsepass (UNCOVERED.json) even when unfair > 0,
        # so audit_fix focuses strictly on driving unfair -> 0 without mixing unrelated edits.
        send_cov = False
        if cov:
            self.st['uncovered_open'] = cov
            self.log('uncovered_deferred', items=len(cov))
        # 12-01: the shallow check (host-measured shortcut, then the review's fields) comes before every REJECT and revert, the
        # post-trim path included
        mn = self.st.get('minimise')
        try:
            why = self.shallow_reason(rv, ws)
        except ShortcutUnavailable as exc:
            return self.review_unavailable(exc, hist, hist_f, review_file)
        self.st.pop('review_infra', None)
        self.st.pop('shortcut_reattack', None)
        if why and V2 and unfair:   # v2: repair fairness first; the next (scoped) review re-runs the shortcut on the repaired tests
            self.log('shortcut_deferred', reason=why)
            why = None
        if why:
            sg_cur = self.st.get('shortcut_gate') or {}
            can_scfix = (
                not (mn and mn.get('state') == 'review_pending')
                and rv.get('verdict') != 'REJECT'
                and rv.get('shortcut_meets_statement') is False
                and self.st.get('shortcut_fixes', 0) < SC_FIX_MAX
            )
            if can_scfix:
                self.st['shortcut_fixes'] = self.st.get('shortcut_fixes', 0) + 1
                weak_txt = '\n'.join('- %s\n  fix: %s' % (x.get('what'), x.get('fix')) for x in (rv.get('weak') or [])[:10] if isinstance(x, dict))
                skips_txt = ', '.join(sorted({x for x in rv.get('shortcut_skips') or [] if isinstance(x, str)})) or 'none listed'
                sc_head = (
                    'The review constructed a short shortcut (%s effective lines vs %s reference lines) that passed %s/%s of your tests '
                    'while skipping real required behaviour (skips: %s).\n\nReview summary:\n%s\n\n'
                    'Weaknesses that let the shortcut pass:\n%s\n\n'
                    'Strengthen your benchmark tests (without modifying problem.md or pinning internal implementation details) '
                    'by adding behavioral assertions that exercise the skipped requirements so any partial shortcut fails while '
                    'the reference passes. The host reruns this shortcut on your updated tests; the task passes only when the shortcut '
                    'fails more than %d%% of all tests (it now passes %s/%s), so apply the patch to a scratch copy of the base and check.%s'
                    % (sg_cur.get('effective_lines'), sg_cur.get('gold_effective_lines'), sg_cur.get('passed'), sg_cur.get('total'),
                       skips_txt, str(rv.get('summary') or '')[:1200], weak_txt or '- strengthen assertions on skipped sub-tasks',
                       round((1 - SC_PASS) * 100), sg_cur.get('passed'), sg_cur.get('total'),
                       ' Also fix any unfair assertions listed below.' if unfair else '')
                )
                # 12-05 (claude): show the shortcut itself, so the new tests target the stated behaviour it gets wrong
                scp = Path(ws) / 'shortcut.patch' if ws else None
                if scp is None or not scp.exists(): scp = self.W / 'reviewed_last' / 'shortcut.patch'
                sc_txt = scp.read_text(errors='replace') if scp.exists() else ''
                if sc_txt and len(sc_txt.splitlines()) <= 250:
                    sc_head += ('\n\nThe shortcut patch (applied to the base, it passes your tests although problem.md asks for more):\n'
                                '```diff\n%s\n```\nFor each sub-task it skips or gets wrong, add tests that drive the stated behaviour through the '
                                'existing entry points, with inputs where this patch gives a different observable result than the reference. '
                                'Each new assertion must follow from problem.md and the repository; do not assert anything only this one patch '
                                'happens to get wrong.' % sc_txt.rstrip())
                sc_msg = (self.unfair_msg(rv, '\n\n' + sc_head) if unfair
                          else sc_head + '\n\nThen run %s, and finish with the DONE line as soon as the full run passes.' % RUN)
                sc_tag = 'resume_scfix%d' % rnd
                sc_ok = self.resume(sc_tag, sc_msg, T_AUDIT)
                sc_ok = self.retry_failures(sc_tag, sc_ok)
                if sc_ok:
                    m2 = self.shortcut_gate(ws)
                    if m2 and m2.get('error'):
                        return self.review_unavailable(m2['error'], hist, hist_f)
                    killed = bool(m2 and not m2.get('error') and m2.get('total') and m2.get('pass_frac', 1.0) < SC_PASS)
                    self.log('shortcut_fix', round=rnd, passed_checks=True, shortcut_killed=killed,
                             shortcut_passed=(m2 or {}).get('passed'), shortcut_total=(m2 or {}).get('total'))
                    # 12-05 (claude): a partly killed shortcut (some new tests fail it, still >= SC_PASS) gets up to two
                    # in-place follow-ups with the host's count, instead of a reject after one round (meriyah323w 11/12, adaptix399w 10/11)
                    prev_fail = -1
                    def _rejected(tag):   # 12-05: the fixer's REJECT (e.g. "REJECT shallow: ...") ends the follow-ups
                        try: return str(json.loads((self.W / (tag + '.json')).read_text()).get('result') or '').lstrip().startswith('REJECT')
                        except Exception: return False
                    for more in range(1, 3):
                        if killed or not m2 or m2.get('error') or not m2.get('total'): break
                        if _rejected(sc_tag if more == 1 else '%s_more%d' % (sc_tag, more - 1)): break
                        cur_fail = m2['total'] - m2.get('passed', 0)
                        if cur_fail <= prev_fail: break   # the follow-up added no failing test: stop
                        prev_fail = cur_fail
                        need = int(m2['total'] * (1 - SC_PASS)) + 1
                        mmsg = ('The host reran the shortcut patch from the previous message on your updated tests: it still passes %s of %s. '
                                'The task passes only when it fails more than %d%% of all tests, i.e. at least %d failing tests. Apply the patch to '
                                'a scratch copy of the base, run your tests on it, and add stated-behaviour tests (derivable from problem.md and the '
                                'repository, passing on the reference) where it gives a different observable result, until at least %d fail. '
                                'Then run %s, and finish with the DONE line when the full run passes.'
                                % (m2.get('passed'), m2['total'], round((1 - SC_PASS) * 100), need, need, RUN))
                        mtag = '%s_more%d' % (sc_tag, more)
                        if not self.retry_failures(mtag, self.resume(mtag, mmsg, T_AUDIT)): break
                        m2 = self.shortcut_gate(ws)
                        if m2 and m2.get('error'):
                            return self.review_unavailable(m2['error'], hist, hist_f)
                        killed = bool(m2 and m2.get('total') and m2.get('pass_frac', 1.0) < SC_PASS)
                        self.log('shortcut_fix_more', round=rnd, more=more, shortcut_killed=killed,
                                 shortcut_passed=(m2 or {}).get('passed'), shortcut_total=(m2 or {}).get('total'))
                    if killed:
                        # Archive the killed Round-1 shortcut so Round 2 has no prev_shortcut.patch
                        # and the independent reviewer must construct a fresh shortcut attack against the strengthened tests.
                        old_sc = self.W / 'reviewed_last' / 'shortcut.patch'
                        if old_sc.exists():
                            old_sc.replace(self.W / 'reviewed_last' / 'shortcut_killed_r1.patch')
                        self.st['shortcut_reattack'] = True
                        return self.finish('READY_FOR_REVIEW', reason='shortcut_fix killed %s-line shortcut (%s/%s); fresh shortcut re-attack next' % (
                            sg_cur.get('effective_lines'), m2.get('passed'), m2.get('total')))
                else:
                    self.log('shortcut_fix', round=rnd, passed_checks=False, shortcut_killed=False)
            if mn and mn.get('state') == 'review_pending': mn['state'] = 'rejected'
            return self.finish('REJECT_SHALLOW', reason=why)
        if mn and mn.get('state') == 'review_pending':
            return self.audit_after_min(rv, mn, ws)
        if rv.get('verdict') == 'REJECT':
            return self.finish('REJECT_REVIEW', reason=str(rv.get('summary', ''))[:400])
        if not unfair:
            if not mn and not V2:
                d = self.minimise(self.with_full_minimise(rv, hist) if scope.get('mode') == 'scoped' else rv)
                if d: return d
            return self.finish('READY')   # weak items are advice; strength is gated mechanically
        phase = []
        for entry in reversed(hist[:-1]):
            if entry.get('round', 0) < self.st.get('audit_repair_from', 0):
                break
            if entry.get('not_counted'):
                continue
            if entry.get('verdict') in ('ACCEPT', 'FIX') and entry.get('unfair') == 0:
                break
            if entry.get('unfair'):
                phase.append(entry)
        repairs = len(phase)
        previous = phase[0] if phase else {}
        same_scope = previous.get('scope', 'full') == hist[-1].get('scope', 'full')
        same_ids = hist[-1].get('scope', 'full') == 'full' or previous.get('scope_ids') == hist[-1].get('scope_ids')
        prev = previous.get('unfair') if same_scope and same_ids else None
        if repairs >= REPAIR_MAX:   # cap at REPAIR_MAX to stop runaway multi-round repair loops
            return self.finish('REJECT_UNFAIR', reason='audit still finds %d unfair assertions after %d repairs (previous round %s)' % (len(unfair), repairs, prev))
        if repairs >= 2 and ((prev is not None and len(unfair) >= prev and len(unfair) > 3) or len(unfair) >= 15):
            return self.finish('REJECT_UNFAIR', reason='early stop: %d unfair assertions remain after %d repairs (previous round %s)' % (len(unfair), repairs, prev))
        # 11-30 (user): one author round fixes the unfair items and covers the uncovered ones together, so one review follows instead
        # of two; when the joint round breaks the host check, the reviewed version comes back and the unfair items go alone
        tag = 'resume_audit%d' % rnd
        rep = self.repeat_text(rv, hist)
        cv = self.cov_open(cov) if send_cov else None
        if cv and not self._snap('save', cv[1]): cv = None
        pre_audit = cv[1] if cv else (self.W / ('preaudit%d.tgz' % rnd))
        if not cv and not self._snap('save', pre_audit): pre_audit = None
        ok = self.resume(tag, self.unfair_msg(rv, rep + (self.cov_text(cov, joint=True) if cv else '')), T_AUDIT)
        ok = self.retry_failures(tag, ok)
        if cv:
            self.log('coverage', items=len(cov), passed=ok, joint=True)
            if not ok:
                self._snap('restore', cv[1])
                if self.lock.active(): self.lock.sync()
                self.st['coverage']['state'] = 'reverted'
                tag += '_plain'
                ok = self.resume(tag, self.unfair_msg(rv, rep), T_AUDIT)
                ok = self.retry_failures(tag, ok)
            else:
                self.st['coverage']['state'] = 'done'
        # 12-04: prevent zero-diff audit_fix loops (e.g. session exhausted turns before editing) from re-entering review unchanged
        if ok and pre_audit and pre_audit.exists() and not self._changed_since(pre_audit):
            nodiff_tag = tag + '_nodiff'
            nodiff_msg = (
                'Zero task files changed in the previous repair round compared to the reviewed version, so all %d unfair items '
                'are still present. You must edit the flagged test files / CHAIN.json now to resolve the unfair items below, '
                'then run %s and finish with DONE:\n\n' % (len(unfair), RUN)
            ) + self.unfair_msg(rv, rep)
            ok = self.resume(nodiff_tag, nodiff_msg, T_AUDIT)
            ok = self.retry_failures(nodiff_tag, ok)
            self.log('audit_fix_nodiff_retry', round=rnd, passed=ok, changed=len(self._changed_since(pre_audit)))
        self.log('audit_fix', round=rnd, passed=ok, joint_coverage=bool(cv) and self.st['coverage'].get('state') == 'done')
        if not ok:
            return self.finish('REJECT_CHECKS', reason='audit fixes broke host checks')
        return self.finish('READY_FOR_REVIEW', reason='repair %d (%d unfair%s); scoped review next' % (rnd, len(unfair), ', %d uncovered covered' % len(cov) if cv and self.st['coverage'].get('state') == 'done' else ''))

    def audited(self):
        return any(x.get('stage') == 'audit' for x in self.st.get('stages') or [])

    def close_probe(self):
        # 12-01: the first audit closes the difficulty probe; a testfix round the probe caused returned to READY_FOR_REVIEW, and later
        # rounds (after the normal solves) must return to their own decision, so its decision_before goes
        if self.audited(): return
        pr = self.st.get('probe')
        if pr is None and (PG / 'solves' / self.id / 'p1').is_dir():
            ld = G.latest_grade_dir(str(PG / 'solves' / self.id), 'p1')
            v = json.loads(Path(ld, 'grade.json').read_text()).get('verdict') if ld else None
            self.st['probe'] = pr = {'run': 'p1', 'verdict': v or 'NO_RESULT', 'result': 'failed', 'done': True}
        tf = self.st.get('testfix') or {}
        if tf.pop('probe', None): tf.pop('decision_before', None)

    def cov_open(self, items):
        rounds = self.st.setdefault('coverage_rounds', [self.st['coverage']] if self.st.get('coverage') else [])   # 11-26 (user): up to three
        self.st['coverage'] = {'items': len(items), 'round': len(rounds) + 1}; rounds.append(self.st['coverage'])
        return rounds, self.W / ('precov.tgz' if len(rounds) == 1 else 'precov%d.tgz' % len(rounds))

    @staticmethod
    def cov_text(items, joint=False):
        lst = '\n'.join('- %s (reference: %s)\n  test: %s\n  basis: %s' % (x.get('behaviour'), x.get('where'), x.get('test'), x.get('basis')) for x in items)
        return (('\n\nThe same review also found behaviour of the reference that the feature needs and no test checks. Cover each item in this round as well:\n'
                 if joint else 'A review of your task found behaviour of the reference that the feature needs and no test checks. Continue from the current '
                 'files and cover each item:\n') + lst + '\n\n'
                '1. Add a test for each through the entry the other tests use, and a requirement for it in CHAIN.json.\n'
                '2. Check what every correct implementation shares (the values the result accepts or rejects, what a round trip returns), '
                'never the form or the names the reference chose.\n'
                '3. Give each requirement its basis: a problem.md sentence, a base line or the domain when one of them fixes the behaviour; '
                'otherwise a `statement` basis whose why_stated is the goal in one sentence (what a caller observes, never how the code '
                'achieves it): the writer of problem.md then adds that sentence. You do not edit problem.md yourself.\n'
                '4. Keep the %s as they are. When the reference gets an item wrong (it crashes, skips the case or returns a wrong value), '
                'correct the PR\'s added lines in the production files, run %s/reffix .. and give each correction its `why` in repo/REFERENCE_FIX.json; the test '
                'checks the correct behaviour.' % ('tests no item of this message names' if joint else 'other tests', KIT))

    def coverage(self, items):
        # 11-26: a review that finds behaviour the feature needs and no test checks sends it back once; the author adds the tests,
        # and a behaviour nothing supplies gets a statement basis whose goal sentence the writer adds. Broken checks restore the
        # reviewed version and the review is processed as if nothing were uncovered.
        rounds, tgz = self.cov_open(items)
        if not self._snap('save', tgz): return None
        msg = self.cov_text(items) + '\n\nThen run %s, and finish with the DONE line as soon as the full run passes.' % RUN
        tag = 'resume_cov' if len(rounds) == 1 else 'resume_cov%d' % len(rounds)
        ok = self.resume(tag, msg, T_AUDIT)
        ok = self.retry_failures(tag, ok)
        self.log('coverage', items=len(items), passed=ok)
        if not ok:
            self._snap('restore', tgz)
            if self.lock.active(): self.lock.sync()
            self.st['coverage']['state'] = 'reverted'
            return None
        self.st['coverage']['state'] = 'done'
        # the review that sent the coverage round had no unfair item, so a trim it was checking stands; the sentences the round added
        # get their own trim after the next review (11-26 valibot802s: four added sentences, one implied by an existing sentence)
        mn = self.st.pop('minimise', None)
        if mn:
            if mn.get('state') == 'review_pending': mn['state'] = 'kept'
            self.st.setdefault('minimise_hist', []).append(mn)
        return self.finish('READY_FOR_REVIEW', reason='coverage round: %d needed behaviours tested; fresh review next' % len(items))

    def hostfix(self):
        msg = (self.W / 'host_fix.txt').read_text() + '\n\nThen run %s, and finish with the DONE line as soon as the full run passes.' % RUN
        ok = self.resume('resume_host', msg, T_HOST)
        self.log('host_fix', passed=ok)
        ok = self.retry_failures('resume_host', ok)
        if ok and not (self.W / 'repo' / 'problem.md').exists():   # 11-26: a fix before the statement exists goes on to its writer (or the hold)
            if (self.W / 'HOLD_BEFORE_STATEMENT').exists():
                self.st['draft_tag'] = 'resume_host'
                return self.finish('HOLD_STATEMENT', reason='host fixes pass the draft check; --from statement writes problem.md')
            return self.statement_stage('resume_host')
        return self.finish('READY_FOR_REVIEW' if ok else 'REJECT_CHECKS', reason='' if ok else 'host fixes broke host checks')

    # ---------------------------------------------------------------- 5 testfix / testreview / falsepass (11-16)
    # Targeted test strengthening after solves. Passing patches go through the false-pass screen (prompts/falsepass.md on the
    # workspace of falsepass_ws.py); its FALSE_PASS probes become test_fix.txt. Failing patches keep the fairness line
    # (prompts/fairness.md). A testfix round only adds tests: the host judges it by regressions against the check run on the
    # snapshot before the round, so gates the task predates are not sent back (11-16: statemachine575p's hostfix rewrote
    # problem.md and the existing tests to pass gates added after it was built); problem.md is restored if the session edits it.
    @staticmethod
    def fail_keys(mout, cout):
        lines = [l for l in mout.splitlines() if l.startswith('- ')] + \
                [l for l in re.split(r'^check: ', cout, flags=re.M)[0].splitlines() if l.startswith('- ')]
        keys = {}
        for l in lines:
            m = re.match(r'- ([A-Za-z0-9_]+)', l)
            if m: keys.setdefault(m.group(1), l[:900])
        return keys

    def _snap(self, op, tgz):
        R = str(self.W / 'repo')
        if op == 'save':
            fl = [f for f in sh(['git', '-C', R, 'ls-files', '-m', '-o', '--exclude-standard']).stdout.split('\n') if f.strip()]
            gone = [f for f in fl if not os.path.lexists(os.path.join(R, f))]   # files the reference deletes (11-16 jaq218p)
            Path(str(tgz) + '.deleted').write_text(''.join(f + '\n' for f in gone))
            return sh(['tar', 'czf', str(tgz), '-C', R] + [f for f in fl if f not in gone]).returncode == 0
        sh(['git', '-C', R, 'checkout', 'HEAD', '--', '.']); sh(['git', '-C', R, 'clean', '-fdq'])
        ok = sh(['tar', 'xzf', str(tgz), '-C', R]).returncode == 0
        dl = Path(str(tgz) + '.deleted')
        for f in (dl.read_text().split('\n') if dl.exists() else []):
            if f.strip() and os.path.lexists(os.path.join(R, f)): os.remove(os.path.join(R, f))
        return ok

    def _changed_since(self, tgz):
        # files of the task (modified or untracked against the base commit) that differ from the snapshot, ignoring check output
        R = self.W / 'repo'
        now = {f for f in sh(['git', '-C', str(R), 'ls-files', '-m', '-o', '--exclude-standard']).stdout.split('\n') if f.strip()}
        then = {f for f in sh(['tar', 'tzf', str(tgz)]).stdout.split('\n') if f.strip() and not f.endswith('/')}
        out = []
        for f in sorted((now | then) - {'check.json'}):
            a = sh(['tar', 'xzf', str(tgz), '-O', f]).stdout if f in then else None
            b = (R / f).read_text(errors='replace') if (R / f).is_file() else None
            if a != b: out.append(f)
        return out

    def _baseline_keys(self, tgz, n):
        # failing checks of the state before this test round: park the current files, check the snapshot, put the files back
        cur = self.W / ('testfix%d_cur.tgz' % n)
        self._snap('save', cur); self._snap('restore', tgz)
        ok0, m0, c0 = self.host_check('testfix%d_base' % n)
        self._snap('restore', cur)
        for f in (cur, Path(str(cur) + '.deleted')):
            if f.exists(): f.unlink()
        return set(self.fail_keys(m0, c0))

    def _keep_statement(self, tgz):
        old = sh(['tar', 'xzf', str(tgz), '-O', 'problem.md']).stdout
        p = self.W / 'repo' / 'problem.md'
        if old and p.read_text() != old:
            p.write_text(old)
            return True
        return False

    TESTFIX_SCOPE = ('\n\nScope of this request: add tests (and test helpers) for the cases above, and change an existing test only where '
                     'the request says so. Copy every input value exactly as given (all digits). Keep problem.md, the reference code and '
                     'the other tests as they are; you may add requirement entries to CHAIN.json for new tests, with a basis as the authoring instructions '
                     'define it (a sentence already in problem.md, a repo line or a domain reason). The reference must pass each new test and the base must fail it by assertion, except a case that checks a base convention the base '
                     'already meets, which goes into the keep unit and passes on the base. The host judges this round '
                     'only by checks that passed before it, so leave any other check failure alone.')

    def testfix(self, msg_file='test_fix.txt'):
        tf = self.st.setdefault('testfix', {'rounds': 0})
        tf['rounds'] += 1; n = tf['rounds']
        if msg_file == 'test_fix.txt':   # a new request (falsepass or a host-written test_fix.txt)
            tf['request_start'] = n; tf['flipped_req'] = []
        tgz = self.W / ('pretestfix%d.tgz' % n)
        tf.setdefault('decision_before', self.st.get('decision'))
        if not self._snap('save', tgz):   # keep the task's verdict; the operator fixes the snapshot and reruns
            tf['rounds'] -= 1
            return self.finish(tf['decision_before'] or 'READY', reason='testfix: snapshot failed, nothing changed')
        # 11-26: the baseline check runs only when the new tests' check fails (it used to run first every round: ~25 min each on just3247l)
        base_keys = None
        msg = (self.W / msg_file).read_text() + self.TESTFIX_SCOPE + '\n\nThen run %s, and finish with the DONE line.' % RUN
        tag = 'resume_testfix%d' % n
        self.resume(tag, msg, T_HOST, check=False)
        regress = {}
        for k in range(3):
            restored = self._keep_statement(tgz)
            okk, mo, co = self.host_check('%s_v%d' % (tag, k))
            fk = {} if okk else self.fail_keys(mo, co)
            if fk and base_keys is None:
                base_keys = self._baseline_keys(tgz, n)
            regress = {a: b for a, b in fk.items() if a not in (base_keys or set())}
            self.log('testfix', round=n, attempt=k, regressions=sorted(regress), baseline_failing=sorted(base_keys or []), statement_restored=restored)
            if not regress or k == 2: break
            fmsg = (('problem.md was edited in the last round and has been restored; it is outside this request.\n\n' if restored else '') +
                    'The host check reports these failures that did not occur before your change. Fix them without editing problem.md '
                    'or the reference, then finish with the DONE line:\n\n' + '\n'.join(regress.values()))
            self.resume('%s_retry%d' % (tag, k + 1), fmsg, T_RETRY, check=False)
        if regress:
            self._snap('restore', tgz)
            self.log('testfix_revert', round=n)
            return self.finish(tf.get('decision_before') or 'READY', reason='testfix round %d reverted: %s' % (n, ', '.join(sorted(regress))))
        if not self._changed_since(tgz):
            self.log('testfix_noop', round=n)
            return self.finish(tf.get('decision_before') or 'READY', reason='testfix round %d changed no file (check resume_testfix%d.err)' % (n, n))
        pre = self.W / 'testfix_pre'
        sh(['rm', '-rf', str(pre)]); pre.mkdir()
        sh(['tar', 'xzf', str(tgz), '-C', str(pre)])
        tf['state'] = 'review_pending'; tf['snapshot'] = tgz.name
        return self.finish('TESTFIX_REVIEW', reason='round %d: new tests in; review only the diff against testfix_pre/' % n)

    def testreview(self, review_file):
        # review of the new and changed tests only (prompts/newtests_review.md): unfair -> one more testfix round with the
        # items (at most two rounds per request); none -> regrade every solve of the task with the new tests
        rv = json.loads(Path(review_file).read_text())
        tf = self.st.setdefault('testfix', {'rounds': 0})
        unfair = rv.get('unfair') or []
        self.log('testreview', round=tf.get('rounds'), unfair=len(unfair), weak=len(rv.get('weak') or []))
        if unfair:
            if tf.get('rounds', 0) - tf.get('request_start', 1) >= 1:   # the request and one repair round
                self._snap('restore', self.W / ('pretestfix%d.tgz' % tf.get('request_start', 1)))
                return self.finish(tf.get('decision_before') or 'READY', reason='new tests still unfair after two rounds; reverted')
            (self.W / 'test_fix_unfair.txt').write_text(
                'A review of the tests you just added or changed found assertions a solver cannot derive from problem.md and the repository. '
                'Make each one accept every implementation that problem.md and the repository allow, or drop it:\n\n' +
                '\n'.join('- %s: %s (reviewer suggests: %s)' % (x.get('test'), x.get('detail'), x.get('fix')) for x in unfair))
            return self.testfix('test_fix_unfair.txt')
        tf['state'] = 'accepted'
        return self.regrade()

    def regrade(self):
        tf = self.st['testfix']
        sd = PG / 'solves' / self.id
        k = max(tf.get('regrades', 0), G.next_round(str(sd)) - 1) + 1; tf['regrades'] = k   # 11-16: above every earlier round's dirs
        runs = sorted(r.name for r in sd.iterdir() if r.is_dir() and '_rg' not in r.name and (r / 'solver.patch').exists()
                      and (not PROBE_RE.match(r.name) or not self.audited())) if sd.exists() else []   # 12-01: probe runs only before the first audit
        rows = {}
        for r in runs:
            ld = G.latest_grade_dir(str(sd), r)   # 11-16: the latest non-voided grade, not the first _rg dir
            before = json.loads(Path(ld, 'grade.json').read_text()).get('verdict') if ld else None
            rid = '%s_rg%d' % (r, k)
            while (sd / rid).exists(): rid += 'x'
            sh([PY, str(PG / 'solve' / 'solve.py'), 'grade', str(self.W), '--run-id', rid,
                '--patch', str(sd / r / 'solver.patch')], timeout=3600)
            try: g = json.loads((sd / rid / 'grade.json').read_text())
            except Exception: g = {}
            rows[r] = {'before': before, 'after': g.get('verdict'), 'run_id': rid, 'failing': (g.get('failing') or [])[:10]}
        tf.setdefault('regrade', []).append(rows)
        # 11-25: a run counts as flipped by this request while it fails and passed before the request's first regrade
        flipped = [r for r, x in rows.items() if (x['before'] == 'SOLVED' or r in (tf.get('flipped_req') or [])) and x['after'] != 'SOLVED']
        tf['flipped_req'] = sorted(set(tf.get('flipped_req') or []) | set(flipped))
        tf['pending_fairness'] = [rows[r]['run_id'] for r in flipped if not PROBE_RE.match(r)]   # next_step.py sends these to the fairness judge
        # 12-01: a probe run the new tests flipped is not judged; the first (full) audit reads every test next
        self.log('regrade', k=k, runs=len(rows), solved_before=sum(x['before'] == 'SOLVED' for x in rows.values()),
                 solved_after=sum(x['after'] == 'SOLVED' for x in rows.values()), newly_failing=flipped)
        # newly failing runs go to the fairness line (prompts/fairness.md on review_ws.py <W> fairness solves/<task>/<rid>)
        return self.finish(tf.get('decision_before') or 'READY', reason='tests strengthened; regrade %d: %s newly failing (fairness next)' % (k, flipped or 'none'))

    def testrevert(self, why_file):
        # the fairness line found the new tests unfair for a solver they flipped (11-16 mathjs2994p: the tests pinned the
        # reference's orientation of a 1-D replacement while the base unsqueezes it as a column): restore the snapshot taken
        # before the request and the verdicts before the regrade
        tf = self.st.setdefault('testfix', {})
        k = tf.get('request_start', 1)
        self._snap('restore', self.W / ('pretestfix%d.tgz' % k))
        ok, _, _ = self.host_check('testrevert%d' % k)
        tf['state'] = 'reverted'; tf['revert_reason'] = Path(why_file).read_text()[:600]
        if tf.get('regrade'):
            tf['regrade'][-1] = {r: dict(x, voided=True) for r, x in tf['regrade'][-1].items()}
            for x in tf['regrade'][-1].values():   # mark the dirs so latest_grade_dir skips them
                d = PG / 'solves' / self.id / x['run_id']
                if d.is_dir(): (d / 'VOIDED').write_text(tf['revert_reason'][:200])
        self.log('testrevert', request=k, host_check=ok)
        return self.finish(tf.get('decision_before') or 'READY', reason='new tests reverted (fairness line: unfair for a flipped solve); verdicts before the round stand')

    def falsepass(self, report_file):
        # the false-pass screen's verdicts (prompts/falsepass.md): FALSE_PASS groups with probes -> test_fix.txt -> testfix
        raw_txt = Path(report_file).read_text()
        rp = json.loads(raw_txt)
        if rp.get('runs') and all(PROBE_RE.match(str(r)) for r in rp['runs']) and not self.audited():
            return self.probe_falsepass(rp, report_file)
        fp, gb = self.fp_groups(rp)
        cases_run = int(rp.get('cases_run') or 0)
        inc_prev = sum(1 for x in self.st.get('stages') or [] if x.get('stage') == 'falsepass_incomplete')
        if rp.get('runs') and not fp and cases_run < 20 and inc_prev < 2:
            bad = Path(str(report_file) + '.incomplete%d' % (inc_prev + 1))
            try: Path(report_file).replace(bad)
            except OSError: pass
            self.log('falsepass_incomplete', cases_run=cases_run, runs=rp.get('runs'), saved=str(bad))
            return self.finish(self.st.get('decision') or 'READY',
                               reason='falsepass screen incomplete: cases_run=%d (< 20) with 0 FALSE_PASS; rerun dynamic probes' % cases_run)
        rdir = self.W / 'reviews'; rdir.mkdir(exist_ok=True)
        (rdir / ('falsepass%d.json' % (len(list(rdir.glob('falsepass*.json'))) + 1))).write_text(raw_txt)
        prev_screened = set((self.st.get('falsepass') or {}).get('screened') or [])
        self.st['falsepass'] = {'report': str(report_file), 'false_pass': len(fp), 'gold_bug': len(gb),
                                'cases_run': cases_run,
                                'screened': sorted(prev_screened | set(rp.get('runs') or [])),   # next_step.py screens each passing run once
                                'runs': sorted({r for g in fp for r in g.get('runs') or []}),
                                'gold_bugs': [str(g.get('evidence') or g.get('clause'))[:300] for g in gb]}
        trim = [x for x in rp.get('trim') or [] if str(x.get('decision', 'REMOVE')).upper() == 'REMOVE']
        n_fp = len({tuple(x.get('screened') or x.get('runs') or []) for x in self.st.get('stages') or [] if x.get('stage') == 'falsepass' and not x.get('probe')}
                   | {tuple(sorted(rp.get('runs') or []))})   # rounds = distinct screened run sets, this one included (a re-applied report counts once)
        if fp and trim and self.lock.active() and n_fp < FP_MAX:   # 11-25 user: a false pass strengthens the tests and trims the statement;
            # the FP_MAX-th round (user 11-25: at most 3) only strengthens the tests, so no fresh solve follows it
            self.st['fp_trim'] = [dict(x, decision='REMOVE') for x in trim]
        self.log('falsepass', false_pass=len(fp), gold_bug=len(gb), cases_run=cases_run, runs=self.st['falsepass']['runs'], screened=self.st['falsepass']['screened'], trim=len(trim) if fp else 0)
        if not fp:
            return self.finish(self.st.get('decision') or 'READY', reason='false-pass screen: none confirmed' + ('; %d gold bugs recorded' % len(gb) if gb else ''))
        return self.fp_testfix(fp, gb)

    @staticmethod
    def fp_groups(rp):
        # 11-16 acceptance rule (replaces the operator's manual triage): a FALSE_PASS group becomes a test only with
        # confidence high/medium; low or medium-low groups are kept in the report as UNSPECIFIED
        groups = rp.get('groups') or []
        fp = [g for g in groups if str(g.get('verdict')).upper() == 'FALSE_PASS' and g.get('probes')
              and str(g.get('confidence', 'medium')).lower() in ('high', 'medium-high', 'medium')]
        return fp, [g for g in groups if str(g.get('verdict')).upper() == 'GOLD_BUG']

    def probe_falsepass(self, rp, report_file):
        # 12-01 (user): p1 passed every test before any audit. No confirmed false pass -> the task is too easy (REJECT_EASY); a confirmed
        # one strengthens the tests through the usual testfix route and the task goes on to its first audit. No trim here: the audit
        # proposes its own; the round is not one of the FP_MAX false-pass rounds.
        fp, gb = self.fp_groups(rp)
        runs = sorted(rp.get('runs') or [])
        self.st['probe'] = {'run': ','.join(runs), 'verdict': 'SOLVED', 'result': 'false_pass' if fp else 'easy', 'done': True,
                            'report': str(report_file), 'false_pass': len(fp), 'gold_bug': len(gb),
                            'gold_bugs': [str(g.get('evidence') or g.get('clause'))[:300] for g in gb]}
        self.log('falsepass', probe=True, false_pass=len(fp), gold_bug=len(gb), runs=runs, screened=runs, trim=0)
        if not fp:
            # 12-02 user: keep solved-fair tasks instead of REJECT_EASY; proceed to the audit
            return self.finish('READY_FOR_REVIEW', reason='difficulty probe %s passed every test before the audit; false-pass screen: none confirmed (proceeding to audit)' % ','.join(runs))
        tf = self.st.setdefault('testfix', {'rounds': 0})
        tf['decision_before'] = 'READY_FOR_REVIEW'; tf['probe'] = True   # close_probe() drops both at the first audit
        return self.fp_testfix(fp, gb)

    def fp_testfix(self, fp, gb):
        items = []
        for g in fp:
            pr = '\n'.join('    input: %s\n    reference result: %s' % (p.get('input'), p.get('expected')) for p in g.get('probes')[:4])
            items.append('- Rule: "%s"\n  An implementation that passes every current test breaks it on these inputs (the reference gives the results shown):\n%s' % (g.get('clause'), pr))
        (self.W / 'test_fix.txt').write_text(
            'Host verification ran the solvers\' passing implementations against the reference on many inputs and found stated rules '
            'that the current tests do not check. Add tests through the public entry points the existing tests use, one or more per item, '
            'that check the results the reference gives on these inputs (compute expected values the way the existing tests do; do not '
            'compare against a copy of the reference algorithm). Where a result is an approximate number or an error measure, assert '
            'a one-sided bound with margin that other implementations allowed by problem.md also meet, never a narrow band around '
            'the reference value. Assert only the result each item names, not other behaviour of the reference on that input.\n\n'
            + '\n'.join(items)
            + ('\n\nThe reference is known to be wrong or arbitrary in these places; no new assertion may depend on them:\n'
               + '\n'.join('- %s' % str(g.get('evidence') or g.get('clause'))[:300] for g in gb) if gb else ''))
        return self.testfix()

    def fairness(self, run_id, review_file):
        # 11-16: apply the post-solve fairness judge (prompts/fairness.md) to one failing run.
        # all fair -> recorded; unfair on a run a test round just flipped -> that round's tests are at fault: testrevert;
        # unfair otherwise -> fairfix with the unfair items (the same message as the audit repair), then review and fresh solves
        rv = json.loads(Path(review_file).read_text()); dec0 = self.st.get('decision')
        unfair = [t for t in rv.get('tests') or [] if str(t.get('verdict')).upper() == 'UNFAIR']
        infra = [t for t in rv.get('tests') or [] if str(t.get('verdict')).upper() == 'INFRA']
        self.st.setdefault('fairness', {})[run_id] = {'all_fair': not unfair, 'unfair': [str(t.get('test')) for t in unfair], 'file': str(review_file)}
        tf = self.st.get('testfix') or {}
        flipped = run_id in (tf.get('pending_fairness') or [])
        if flipped: tf['pending_fairness'].remove(run_id)
        self.log('fairness', run=run_id, unfair=len(unfair), flipped_by_test_round=flipped)
        if infra and not unfair:   # 11-16 happydom m2: a flaky grade goes back to grading, never to a test repair
            sd = PG / 'solves' / self.id; base = re.sub(r'_rg\d+x*$', '', run_id)
            n_infra = sum(1 for x in self.st.get('stages') or [] if x.get('stage') == 'fairness_infra_regrade'
                          and re.sub(r'_rg\d+x*$', '', str(x.get('run'))) == base and str(x.get('t', '')) >= FAIR_SINCE)
            if n_infra >= 4:   # 12-05: opencli2394w regraded 51x, boa4836w 4x on the same environment failure: stop and say so
                return self.finish('REJECT_INFRA', reason='grading environment failed %d times for solve %s: %s' % (
                    n_infra, base, '; '.join(str(t.get('evidence', ''))[:160] for t in infra[:1])))
            rid = '%s_rg%d' % (base, G.next_round(str(sd)))
            sh([PY, str(PG / 'solve' / 'solve.py'), 'grade', str(self.W), '--run-id', rid,
                '--patch', str(sd / base / 'solver.patch')], timeout=3600)
            self.st['fairness'].pop(run_id, None)   # the new grade is judged afresh by next_step.py
            self.log('fairness_infra_regrade', run=run_id, regrade=rid, infra=[str(t.get('test')) for t in infra])
            return self.finish(self.st.get('decision') or 'READY', reason='fairness %s: %d infra failures; regraded as %s' % (run_id, len(infra), rid))
        if not unfair:
            return self.finish(self.st.get('decision') or 'READY', reason='fairness %s: all failures fair' % run_id)
        if flipped:
            # 11-25 user: only the unfair new assertions go; the fair ones that caught the false pass stay. A repair round of the
            # same request relaxes or drops them, then the new-tests review and a regrade; the whole request is reverted only
            # when two repair rounds have not made the new tests fair
            why = self.W / ('revert_why_%s.txt' % run_id)
            why.write_text('fairness judge on %s (flipped by the new tests): ' % run_id + '; '.join('%s: %s' % (t.get('test'), t.get('evidence')) for t in unfair)[:1500])
            tf['pending_fairness'] = []   # the regrade after the repair sends the runs still failing back to the judge
            if tf.get('rounds', 0) - tf.get('request_start', 1) >= 2:
                return self.testrevert(str(why))
            (self.W / 'test_fix_unfair.txt').write_text(
                'A fairness judge read a solver run that passed before your new tests and fails them now, and found these failures '
                'unfair: a correct implementation that problem.md and the repository allow fails them. Make each listed assertion accept '
                'every such implementation (assert the resulting state or a property) or drop it. Keep every other new test as it is, '
                'and keep problem.md as it is:\n\n' +
                '\n'.join('- %s: %s' % (t.get('test'), t.get('evidence')) for t in unfair))
            self.log('fairness_testrepair', run=run_id, unfair=[str(t.get('test')) for t in unfair])
            return self.testfix('test_fix_unfair.txt')
        prev = [x.get('unfair') for x in self.st.get('stages') or [] if x.get('stage') == 'fairness' and x.get('unfair')
                and str(x.get('t', '')) >= FAIR_SINCE]   # 12-05: rounds judged before the v2 reset (old statement/tests) do not count (effect9752w)
        n_fair = len(prev)
        shrinking = len(prev) >= 2 and prev[-1] < min(prev[:-1])   # 12-05: opencli1951w 25,5,9,4,2 was converging when the flat cap stopped it
        if n_fair >= FAIR_MAX + (3 if shrinking else 0):   # 12-05: each new solve picks another free choice the tests still pin (jaq196w 5x5, effect10082w): stop
            return self.finish('REJECT_UNFAIR', reason='fairness did not converge: %d judged solves still had unfair failures (last %s: %d)' % (n_fair, run_id, len(unfair)))
        (self.W / 'resume_fair.msg').write_text(self.unfair_msg(
            {'unfair': [{'test': t.get('test'), 'detail': t.get('evidence'), 'fix': t.get('evidence')} for t in unfair]},
            who='A fairness judge of the solver runs of your task'))
        snap = self.W / 'prefairfix.tgz'; self._snap('save', snap)
        d = self.fairfix()
        changed = self._changed_since(snap)
        if changed:   # the tests or problem.md changed: earlier solves no longer count (v3: re-solve after a fairness fix)
            self.st['resolve_after'] = time.time()
        self.log('fairfix_effect', changed=len(changed), resolve=bool(changed))
        if self.st.get('decision', '').startswith('REJECT'):
            return self.finish(self.st['decision'], reason=self.st.get('reason', 'fairness fixes broke host checks'))
        if not changed:
            return self.finish('REJECT_UNFAIR', reason='fairfix after %s changed no file; unfair assertions remain' % run_id)
        return self.finish(self.st.get('decision') or d, reason='fairfix after %s: %d files changed; fresh solves next' % (run_id, len(changed)))

    def fptrim(self):
        # 11-25: after the false-pass round is settled (next_step.py), trim problem.md with the screen's REMOVE items
        items = self.st.pop('fp_trim', None) or []
        self.trim_intro = ('Host verification found that solvers passed every test without meeting the stated rules, and marked facts in '
                           'problem.md that a solver can work out from the base, the domain or another sentence, or that no test needs. '
                           'Continue from the current files and trim problem.md so that the solver has to read the base and infer:\n')
        d = self.minimise({'minimise': items}, source='falsepass')
        return d or self.finish(self.st.get('decision') or 'READY', reason='fptrim: no usable item')

    def finalize(self, label, pass_at_1=None, inherited=None):
        if pass_at_1:   # 12-01: n/m over the current generation (N_SOLVES = 2); n_solves keeps later steps of this task at m
            self.st['pass_at_1'] = pass_at_1; self.st['n_solves'] = int(pass_at_1.split('/')[1])
        if inherited:
            jf = self.st.setdefault('fairness', {})
            for item in inherited.split(','):
                if '=' in item:
                    k, src = item.split('=', 1)
                    jf.setdefault(k, {'all_fair': True, 'unfair': [], 'inherited_from': src})
        return self.finish(label, reason='next_step.py: every current solve graded, screened and judged' + (' (pass@1 %s)' % pass_at_1 if pass_at_1 else ''))

    def cont(self):
        # a session that ended at its turn limit: continue it (v3 API-drop message), then host check and bounded retries
        ok = self.resume('resume_cont', 'Continue the task from the original instructions and finish with the DONE line as soon as the full check passes, or REJECT with the reason.', T_API)
        self.log('continue', passed=ok)
        ok = self.retry_failures('resume_cont', ok)
        if ok: return self.locked_ready()
        return self.finish('REJECT_CHECKS', reason='host checks failing after continuation and retries')

    def locked_ready(self):
        # 11-25: the first version that passes the host check fixes problem.md (later rounds only trim or restore)
        if self.lock.create():
            self.log('statement_locked', words=self._words())
        return self.finish('READY_FOR_REVIEW')

    def fairfix(self):
        ok = self.resume('resume_fair', (self.W / 'resume_fair.msg').read_text(), T_FAIR)
        ok = self.retry_failures('resume_fair', ok)
        return self.finish('READY_FOR_REVIEW' if ok else 'REJECT_CHECKS', reason='' if ok else 'fairness fixes broke host checks')


if __name__ == '__main__':
    import fcntl
    W, lang = sys.argv[1], sys.argv[2]
    lock = open(Path(W) / '.pipeline.lock', 'a')
    try:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError:
        sys.exit('pipeline already running for ' + W)
    start = sys.argv[sys.argv.index('--from') + 1] if '--from' in sys.argv else 'author'
    t = Task(W, lang)
    # 11-16: mark the stage as running at once, so next_step.py waits instead of reading a status written before the stage
    t.st['running'] = {'stage': start, 'pid': os.getpid(), 't': time.strftime('%m-%d %H:%M')}
    (t.W / 'PIPELINE_STATUS.json').write_text(json.dumps(t.st, indent=1))
    if start == 'author': t.author()
    elif start == 'postauthor': t.post_author(sys.argv[sys.argv.index('--wait-pid') + 1] if '--wait-pid' in sys.argv else None)
    elif start == 'statement': t.statement_stage(t.st.get('draft_tag') or 'host1')
    elif start == 'audit': t.audit(sys.argv[sys.argv.index('--review') + 1])
    elif start == 'hostfix': t.hostfix()
    elif start == 'fairfix': t.fairfix()
    elif start == 'continue': t.cont()
    elif start == 'testfix': t.testfix()
    elif start == 'testreview': t.testreview(sys.argv[sys.argv.index('--review') + 1])
    elif start == 'testrevert': t.testrevert(sys.argv[sys.argv.index('--why') + 1])
    elif start == 'falsepass': t.falsepass(sys.argv[sys.argv.index('--report') + 1])
    elif start == 'fairness': t.fairness(sys.argv[sys.argv.index('--run') + 1], sys.argv[sys.argv.index('--review') + 1])
    elif start == 'fptrim': t.fptrim()
    elif start == 'revertmin': t.revert_min(sys.argv[sys.argv.index('--why') + 1])   # operator: undo a trim round (e.g. one that changed nothing)
    elif start == 'finalize':
        t.finalize(sys.argv[sys.argv.index('--label') + 1],
                   sys.argv[sys.argv.index('--pass-at-1') + 1] if '--pass-at-1' in sys.argv else None,
                   sys.argv[sys.argv.index('--inherited') + 1] if '--inherited' in sys.argv else None)
    elif start == 'tidy':   # operator (11-30): rerun the statement tidy once more; the decision stays and a changed statement gets a fresh review
        t.st.pop('tidy', None); t0 = (t.W / 'repo' / 'problem.md').read_text(); t.tidy()
        ch = (t.W / 'repo' / 'problem.md').read_text() != t0
        t.finish('READY_FOR_REVIEW' if ch else (t.st.get('decision') or 'READY'), reason='tidy rerun: %s' % ('kept, fresh review next' if ch else 'not kept'))
