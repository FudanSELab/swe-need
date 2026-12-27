"""stmtlock.py: strict statement locking after initial verification passes.

problem.md is locked as <W>/problem.locked.md once the first complete task version passes host checks.
Subsequent rounds may only remove sentences or clauses (recorded in <W>/statement_ledger.json) or
restore a previously removed ledger sentence verbatim. Additions and rewordings are rejected and reverted.

Comparison unit: a segment is one sentence of a prose line, or one heading or list item; whitespace and
list markers are normalised. A clause deletion keeps the segment as an in-order subsequence of a locked
segment's words while preserving every negation.
"""
import json, re, time
from pathlib import Path


def segments(text):
    out = []
    for line in (text or '').splitlines():
        line = re.sub(r'^\s*(?:[-*+]|\d+[.)])\s+', '', line).strip()
        if not line:
            continue
        for s in re.split(r'(?<=[.!?:;])\s+(?=[`"(\[A-Z0-9])', line):
            s = re.sub(r'\s+', ' ', s).strip()
            if s:
                out.append(s)
    return out


def _words(t):
    return [w.strip('.,;:!?') for w in t.split() if w.strip('.,;:!?')]


def _subseq(short, long):
    it = iter(_words(long))
    return all(w in it for w in _words(short))


def _within(seg, pool):
    return seg in pool or any(_subseq(seg, p) for p in pool)


NEG = {'not', 'no', 'never', 'cannot', 'nor', 'none', 'without'}


def _neg(t):
    return sum(1 for w in _words(t.lower()) if w in NEG or w.endswith("n't"))


def _neg_kept(short, long):
    """Ensure clause deletions never drop a negation while keeping the negated phrase."""
    S, L = _words(short.lower()), _words(long.lower())
    kept, j = set(), 0
    for w in S:
        while j < len(L) and L[j] != w: j += 1
        if j == len(L): return False
        kept.add(j); j += 1
    for i, w in enumerate(L):
        if i not in kept and (w in NEG or w.endswith("n't")) and i + 1 < len(L) and i + 1 in kept:
            return False
    return True


def check(prev, new, mode='fn', ledger=()):
    """Verify every segment of new is unchanged from prev, a negation-preserving subsequence of prev,
       or a verbatim restored ledger segment.
       returns (ok, bad_new_segments, removed_prev_segments, restored_ledger_segments)"""
    P, N, L = segments(prev), segments(new), list(ledger)
    Ps, Ns = set(P), set(N)
    removed = [p for p in P if p not in Ns]
    restored, bad = [], []
    for n in N:
        if n in Ps:
            continue
        if n in L:
            restored.append(n); continue
        if not any(_subseq(n, p) and _neg_kept(n, p) for p in P):
            bad.append(n)
    return not bad, bad, removed, restored


def _norm(t):
    return re.sub(r'\s+', ' ', t or '').strip().lower()


class Lock:
    def __init__(self, W):
        self.W = Path(W); self.locked = self.W / 'problem.locked.md'; self.ledger_f = self.W / 'statement_ledger.json'
        self.pm = self.W / 'repo' / 'problem.md'

    def active(self):
        return self.locked.exists()

    def stmt_map(self):
        try: return json.loads((self.W / 'stmt_ws' / 'repo' / 'STATEMENT_MAP.json').read_text())
        except Exception: return {}

    def create(self):
        if self.active() or not self.pm.exists():
            return False
        self.locked.write_text(self.pm.read_text())
        self.ledger_f.write_text('[]')
        return True

    def ledger(self):
        try:
            return json.loads(self.ledger_f.read_text())
        except Exception:
            return []

    def ledger_open(self):
        return [x['segment'] for x in self.ledger() if not x.get('restored')]

    def sync(self):
        # after the host restores an older problem.md (a reverted round): ledger entries present again are closed
        cur = set(segments(self.pm.read_text())) if self.pm.exists() else set()
        lg = self.ledger(); t = time.strftime('%m-%d %H:%M')
        for x in lg:
            if not x.get('restored') and x['segment'] in cur:
                x['restored'] = 'revert %s' % t
        self.ledger_f.write_text(json.dumps(lg, indent=1, ensure_ascii=False))

    def note(self, removed, restored, by):
        lg = self.ledger(); t = time.strftime('%m-%d %H:%M')
        for r in restored:
            for x in lg:
                if x['segment'] == r and not x.get('restored'):
                    x['restored'] = '%s %s' % (by, t); break
        for r in removed:
            if r not in restored and not any(_subseq(r, x) for x in restored):   # a shortened form a restore replaced
                lg.append({'segment': r, 'removed_by': by, 't': t})
        self.ledger_f.write_text(json.dumps(lg, indent=1, ensure_ascii=False))

    def guard(self, prev, mode, by):
        """After a session: keep a legal removal or verbatim ledger restore, restore prev otherwise.
           returns (ok, message for the author or '')"""
        if not self.active() or not self.pm.exists() or prev is None:
            return True, ''
        new = self.pm.read_text()
        if new == prev:
            return True, ''
        ok, bad, removed, restored = check(prev, new, mode, self.ledger_open())
        if ok and mode == 'fn':
            # Frame and interface sentences (not mapped to a single obligation) are cut only during review pruning.
            vals = [_norm(v) for v in self.stmt_map().values() if v]
            if vals:
                frame = [p for p in removed if not any(_norm(p) in v or v in _norm(p) for v in vals)]
                if frame:
                    ok, bad = False, ['(deleted) ' + p for p in frame]
        if ok:
            self.note(removed, restored, by)
            return True, ''
        self.pm.write_text(prev)
        return False, ('problem.md is fixed since the first version passed the host check, and the host has restored it: a round may '
                       'delete sentences or clauses of it (keeping every negation of a sentence it shortens; a repair round deletes only the sentence of a requirement it drops or restates, never the context, entry, signature or option sentences) or restore, word for word, '
                       'a sentence an earlier round deleted (the statement ledger); it may not add or reword text. '
                       'These parts of your edit were not allowed:\n%s\n'
                       'Make the tests agree with problem.md instead: relax an assertion to a property every implementation problem.md '
                       'allows meets, or drop it (and drop a requirement from CHAIN.json once no test checks it); every `statement:` '
                       'basis quotes problem.md as it now stands.\n\n' % '\n'.join('- ' + b[:300] for b in bad[:12]))
