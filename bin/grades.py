"""grades.py: which grade of a solve counts (11-16).

solves/<task>/<run>/grade.json is the original grade; each test round regrades into <run>_rg<k>[x...]. The latest grade is the
newest grade.json (by mtime) among those dirs, skipping dirs marked VOIDED (a reverted test round).
"""
import os, re


def grade_dirs(sd, run):
    out = [os.path.join(sd, run)]
    for d in os.listdir(sd):
        if d.startswith(run + '_rg') and re.fullmatch(r'_rg\d+x*', d[len(run):]):
            out.append(os.path.join(sd, d))
    return [d for d in out if os.path.exists(os.path.join(d, 'grade.json')) and not os.path.exists(os.path.join(d, 'VOIDED'))]


def latest_grade_dir(sd, run):
    ds = grade_dirs(sd, run)
    return max(ds, key=lambda d: os.path.getmtime(os.path.join(d, 'grade.json'))) if ds else None


def next_round(sd):
    ks = [int(m.group(1)) for d in os.listdir(sd) for m in [re.search(r'_rg(\d+)x*$', d)] if m] if os.path.isdir(sd) else []
    return max(ks + [0]) + 1
