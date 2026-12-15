#!/usr/bin/env python3
"""polyglot env CLI (runs on the server; python>=3.8, stdlib only).

  env.py base <lang|all>                      build base image(s)
  env.py build <repo> <commit> [--merge M]    image polyglot/<slug>:<short7>  -> JSON {image,build_s,size_mb,...}; with --merge, Go/Rust
                                              images also hold the merge commit's modules/crates (12-01, task2579w)
  env.py deps <image> <repo> <merge> [--tag T]   add the merge commit's Go modules / Rust crates to an existing image (layer, same tag
                                              unless --tag; re-stash it afterwards: imgstore.sh stash)
  env.py worktree <repo> <commit> <dir>       materialize a clean worktree (git archive)
  env.py partial <repo> <base> <merge> <dir> [--fraction .5]   base + test changes + part of production hunks
  env.py check <image> <worktree>             build_check -> {ok, steps, diagnostics}
  env.py test  <image> <worktree> [--select ID ...] [--repeat N]   per-test results
  env.py eval  <image> <worktree> [--select ...]  check + test, outcome in build_failed|tests_failed|ok
Every run: docker run --rm --network none --label polyglot=1; results in $PG_HOME/runs/<ts>-<kind>/result.json
"""
import argparse, json, os, re, shlex, shutil, subprocess, sys, tempfile, time, uuid

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
import profiles as P, adapters as A, autoprofile as AP

HOME = os.environ.get("PG_HOME", HERE)
CACHE = os.path.join(HOME, "cache")
RUNS = os.path.join(HOME, "runs")
PROXY = os.environ.get("PG_PROXY", "")
LIMITS = ["--cpus", os.environ.get("PG_CPUS", "8"), "--memory", os.environ.get("PG_MEM", "16g"), "--pids-limit", "4096"]
_dcfg = os.environ.get("PG_DOCKER_CONFIG")
if not _dcfg and os.path.isfile(os.path.join(os.path.dirname(HERE), "tools", "docker", "config.json")):
    _dcfg = os.path.join(os.path.dirname(HERE), "tools", "docker")
if _dcfg:
    os.environ.setdefault("DOCKER_CONFIG", _dcfg)

# ------------------------------------------------------------------ image store
# Task images can optionally live as `docker save | pigz` tarballs in PG_IMGSTORE (<store>/<repo_tag>.tar.gz + .id)
# and be loaded on demand before a container needs them. Base images (polyglot/base-*) are loaded on demand, never evicted.
IMGSTORE = os.environ.get("PG_IMGSTORE", os.path.join(os.path.dirname(HERE), "images"))
IMG_KEEP = int(os.environ.get("PG_IMG_KEEP", "5"))             # 12-05: keep enough active-author images resident to stop .load.lock thrashing
IMG_LEASE_S = float(os.environ.get("PG_IMG_LEASE_S", "900"))    # 12-05: 15m lease matches author check cadence (prevents evict->reload convoys)
ROOT_MINFREE_GB = float(os.environ.get("PG_ROOT_MINFREE_GB", "15"))   # 12-05 (20 made solves die at 18-19 GB; eviction uses 20 via autocap): 15 GB safety floor on shared / (prevents 1h freezes when colleagues/containers fluctuate)
IMG_CAP_GB = float(os.environ.get("PG_IMG_CAP_GB", "60"))       # 12-05: virtual-size cap (~35 GB real on shared /) balances 22-pipeline working set vs 25-35 GB free /
SCRATCH = os.environ.get("PG_TMP") or os.path.join(os.path.dirname(HERE), "tmp")   # sda: per-run container /tmp and Go caches
CTR_BIND = os.environ.get("PG_CTR_BIND", "1") != "0"           # 0: old behaviour (scratch and caches in the container layer)
MAX_CONTAINERS = int(os.environ.get("PG_MAX_CONTAINERS", "18")) # 12-04: scaled for 36-core CPU & 32-pipeline throughput with /dev/shm RAM scratch
PRIO_CONTAINERS = int(os.environ.get("PG_PRIO_CONTAINERS", "6"))  # 12-04: fast-lane slots for solve/grade/review (PG_CTR_PRIORITY=1; total 24)
SHM_ROOT = os.environ.get("PG_SHM_ROOT", "/dev/shm/pg_rt")        # 12-02: RAM-backed scratch for wt/ctr/active gocache (zero sda I/O, zero / usage)
SHM_MINFREE_GB = float(os.environ.get("PG_SHM_MINFREE_GB", "20")) # keep >=20 GB free on /dev/shm (63 GB)
SHM_IMGCACHE_GB = float(os.environ.get("PG_SHM_IMGCACHE_GB", "8"))   # 12-05 21:00: 26 left only ~8 GB of real page cache (Shmem 40 GB), so sda re-read hot repo files at 500 IOPS  # 12-05: 26 GB LRU RAM cache for active .tar.gz tarballs (fits 5.3 GB goose & 3.6 GB pup; 0 sda reload I/O)
SHM_IMGCACHE_MAX_GB = float(os.environ.get("PG_SHM_IMGCACHE_MAX_GB", "6.0"))
MEM_MINAVAIL_GB = float(os.environ.get("PG_MEM_MINAVAIL_GB", "30"))  # keep >=30 GB MemAvailable on host (125 GB)


def _mem_avail_gb():
    try:
        m = re.search(r"MemAvailable:\s+(\d+)", open("/proc/meminfo").read())
        return int(m.group(1)) / (1024 * 1024) if m else 0.0
    except OSError:
        return 0.0


def _shm_ok(extra_gb=0.0):
    if not SHM_ROOT or SHM_ROOT == "0":
        return False
    try:
        return shutil.disk_usage("/dev/shm").free / 2 ** 30 >= (SHM_MINFREE_GB + extra_gb) and _mem_avail_gb() >= (MEM_MINAVAIL_GB + extra_gb)
    except OSError:
        return False


def fast_tmp_dir(sub="wt"):
    """Return a RAM-backed scratch dir under /dev/shm/pg_rt/<sub> when headroom allows, else SCRATCH/<sub>."""
    if _shm_ok():
        d = os.path.join(SHM_ROOT, sub)
        os.makedirs(d, exist_ok=True)
        return d
    d = os.path.join(SCRATCH, sub) if sub != "wt" else SCRATCH
    os.makedirs(d, exist_ok=True)
    return d


def _log(*a):
    print("[imgstore]", *a, file=sys.stderr, flush=True)


def store_file(image):
    return os.path.join(IMGSTORE, image.replace("/", "_").replace(":", "_") + ".tar.gz")


def _read(p):
    try:
        return open(p).read().strip() or None
    except OSError:
        return None


def local_id(image):
    r = sh(["docker", "image", "inspect", "-f", "{{.Id}}", image])
    v = r.stdout.strip()
    return v if r.returncode == 0 and v.startswith("sha256:") else None


def image_id(image):
    """the store id of an image loaded from the store (or only in the store: it is loaded before it runs), else docker's id"""
    loc = local_id(image); f = store_file(image)
    sid, lid = _read(f + ".id"), _read(f + ".localid")
    if sid and ((loc is None and os.path.exists(f)) or (loc is not None and loc == lid)):
        return sid
    return loc


def image_available(image):
    return bool(local_id(image)) or os.path.exists(store_file(image))


def store_images(prefix):
    """image names in the store whose name starts with prefix ('polyglot/<slug>')"""
    pre = prefix.replace("/", "_") + "_"
    out = []
    for f in sorted(os.listdir(IMGSTORE)) if os.path.isdir(IMGSTORE) else []:
        if f.startswith(pre) and f.endswith(".tar.gz"):
            out.append(prefix + ":" + f[len(pre):-len(".tar.gz")])
    return out


def _lease(image):
    p = store_file(image)[:-len(".tar.gz")] + ".lease"
    try:
        open(p, "a").close(); os.utime(p, None)
    except OSError:
        pass


def _lease_age(image):
    try:
        return time.time() - os.path.getmtime(store_file(image)[:-len(".tar.gz")] + ".lease")
    except OSError:
        return 1e12


def stash_image(image, allow_existing=False):
    """make sure the store holds this image (save it when missing); True when it does"""
    f = store_file(image); loc = local_id(image)
    if not loc:
        return os.path.exists(f)
    if os.path.exists(f):
        lid = _read(f + ".localid")
        if lid == loc:
            return True
        if allow_existing and os.path.getsize(f) > 1024 and os.path.exists(f + ".id"):
            _log("image %s already archived in store (localid drift %s vs %s); allowing eviction" % (image, str(lid)[:19], str(loc)[:19]))
            return True
        return False   # an image loaded before the store recorded it (or rebuilt under the same tag) is not proven stashed
    part = f + ".part"
    r = subprocess.run("docker save %s | pigz -1 > %s && pigz -t %s" % (shlex.quote(image), shlex.quote(part), shlex.quote(part)), shell=True,
                       stdout=subprocess.PIPE, stderr=subprocess.STDOUT, universal_newlines=True)
    if r.returncode or local_id(image) != loc:
        try: os.remove(part)
        except OSError: pass
        _log("stash %s failed: %s" % (image, r.stdout[-300:])); return False
    os.replace(part, f)
    open(f + ".id", "w").write(loc + "\n"); open(f + ".localid", "w").write(loc + "\n")
    open(f + ".inspect.json", "w").write(sh(["docker", "image", "inspect", image]).stdout)
    _log("stashed %s (%d MB)" % (image, os.path.getsize(f) >> 20)); return True


def _parse_docker_size(s):
    m = re.match(r"([0-9.]+)\s*(B|kB|KB|MB|GB|TB)", (s or "").strip())
    if not m:
        return 0
    v, u = float(m.group(1)), m.group(2)
    return int(v * {"B": 1, "kB": 1000, "KB": 1000, "MB": 10**6, "GB": 10**9, "TB": 10**12}[u])


def reap_exited_containers(min_age_s=600):
    """Automatically remove stale exited or stuck-created polyglot containers (pg_* / pgs_*) so dead containers never pin task images."""
    from datetime import datetime, timezone
    rows = (sh(["docker", "ps", "-a", "--filter", "status=exited", "--format", "{{.Names}}\t{{.Image}}"]).stdout.splitlines()
            + sh(["docker", "ps", "-a", "--filter", "status=created", "--format", "{{.Names}}\t{{.Image}}"]).stdout.splitlines())
    cands = []
    for ln in rows:
        if "\t" not in ln:
            continue
        name, img = ln.split("\t", 1)
        if img.startswith("polyglot/") and (name.startswith("pg_") or name.startswith("pgs_")):
            cands.append(name)
    if not cands:
        return 0
    now = time.time()
    stale = []
    insp = sh(["docker", "inspect", "--format", "{{.Name}}\t{{.State.Status}}\t{{.State.FinishedAt}}\t{{.Created}}"] + cands).stdout.splitlines()
    for ln in insp:
        parts = ln.split("\t")
        if len(parts) < 4:
            continue
        cname, st, fin, cre = parts[0].lstrip("/"), parts[1], parts[2], parts[3]
        ref_t = cre if st == "created" or fin.startswith("0001-") else fin
        try:
            # Strip fractional seconds beyond microseconds (Docker emits 9-digit nanoseconds)
            f_clean = re.sub(r"(\.\d{6})\d+", r"\1", ref_t.strip()).replace("Z", "+00:00")
            ts = datetime.fromisoformat(f_clean).timestamp()
            if now - ts >= min_age_s:
                stale.append(cname)
        except Exception:
            pass
    if not stale:
        return 0
    r = sh(["docker", "rm"] + stale)
    if r.returncode == 0:
        _log("reaped %d exited/created polyglot containers (>%ds): %s" % (len(stale), min_age_s, ", ".join(stale[:6]) + ("..." if len(stale) > 6 else "")))
        return len(stale)
    return 0


def _active_task_images():
    """Return images belonging to currently running check/solve/review processes so eviction never thrashes active working sets."""
    pg_root = os.path.dirname(HERE)
    tasks_dir = os.path.join(pg_root, "tasks")
    if not os.path.isdir(tasks_dir):
        return set()
    out = sh(["ps", "-eo", "args"]).stdout
    tids = set()
    pat = re.compile(re.escape(tasks_dir) + r"/([^\s/]+)")
    for ln in out.splitlines():
        if ("check.py" in ln or "check.pyc" in ln or "solve.py" in ln or "shortcut_gate.py" in ln or "run_tree.py" in ln) and tasks_dir in ln:
            m = pat.search(ln)
            if m:
                tids.add(m.group(1))
    imgs = set()
    for tid in tids:
        ef = os.path.join(tasks_dir, tid, "ENV.json")
        try:
            img = json.load(open(ef)).get("image")
            if img:
                imgs.add(img)
        except Exception:
            pass
    return imgs


def evict_images(protect=(), need=0):
    """remove idle polyglot task images while more than IMG_KEEP idle ones are loaded, loaded task images exceed IMG_CAP_GB, or
    the root disk lacks need + ROOT_MINFREE_GB.  Idle: no container (running or stopped) uses it and it was not ensured within
    IMG_LEASE_S.  When root disk is short or over IMG_CAP_GB, unused zero-container images older than 120 s are also eligible so
    large images cannot starve shared /.  Every removed image is in the store first.  Base and non-polyglot images stay."""
    reap_exited_containers(min_age_s=int(os.environ.get("PG_EXITED_CTR_AGE_S", "600")))
    rows = sh(["docker", "images", "--format", "{{.Repository}}:{{.Tag}}\t{{.Size}}"]).stdout.splitlines()
    sizes = {}
    for ln in rows:
        if "\t" not in ln:
            continue
        name, sz = ln.split("\t", 1)
        if name.startswith("polyglot/") and not name.startswith("polyglot/base-") and not name.endswith(":<none>"):
            sizes[name] = _parse_docker_size(sz)
    imgs = list(sizes)
    used = set(sh(["docker", "ps", "-a", "--format", "{{.Image}}"]).stdout.split())
    active_imgs = _active_task_images()
    hard_prot = set(protect)
    soft_prot = hard_prot | active_imgs
    unused = [i for i in imgs if i not in used and i not in soft_prot]
    idle = sorted((i for i in unused if _lease_age(i) > IMG_LEASE_S), key=_lease_age, reverse=True)
    total_b = [sum(sizes.values())]
    short = lambda: shutil.disk_usage("/").free < need + ROOT_MINFREE_GB * 2 ** 30
    over_cap = lambda: IMG_CAP_GB > 0 and total_b[0] > IMG_CAP_GB * 10**9
    n = len(idle); removed = []
    for i in idle:
        if n <= IMG_KEEP and not short() and not over_cap():
            break
        if not stash_image(i, allow_existing=True):
            continue
        if sh(["docker", "rmi", i]).returncode == 0:
            n -= 1; removed.append(i); total_b[0] = max(0, total_b[0] - sizes.get(i, 0))
            _log("evicted %s (%.1f GB free on /, pg_imgs=%.1f GB)" % (i, shutil.disk_usage("/").free / 2 ** 30, total_b[0] / 10**9))
    if short() or over_cap():
        min_age = 120 if short() else 180
        leased_unused = sorted((i for i in unused if i not in removed and min_age < _lease_age(i) <= IMG_LEASE_S), key=_lease_age, reverse=True)
        for i in leased_unused:
            if not short() and not over_cap():
                break
            if not stash_image(i, allow_existing=True):
                continue
            if sh(["docker", "rmi", i]).returncode == 0:
                removed.append(i); total_b[0] = max(0, total_b[0] - sizes.get(i, 0))
                _log("evicted leased-unused %s under cap/root pressure (%.1f GB free on /, pg_imgs=%.1f GB)" % (i, shutil.disk_usage("/").free / 2 ** 30, total_b[0] / 10**9))
    # Emergency root-space fallback: only if / is still below ROOT_MINFREE_GB, evict non-running active-task images oldest first
    if short():
        emerg = sorted((i for i in imgs if i not in used and i not in hard_prot and i not in removed and _lease_age(i) > 120), key=_lease_age, reverse=True)
        for i in emerg:
            if not short():
                break
            if not stash_image(i, allow_existing=True):
                continue
            if sh(["docker", "rmi", i]).returncode == 0:
                removed.append(i); total_b[0] = max(0, total_b[0] - sizes.get(i, 0))
                _log("evicted emergency %s under root pressure (%.1f GB free on /, pg_imgs=%.1f GB)" % (i, shutil.disk_usage("/").free / 2 ** 30, total_b[0] / 10**9))
    return removed


def _need_bytes(image, f):
    try:
        return int(json.load(open(f + ".inspect.json"))[0]["Size"])
    except Exception:
        return 3 * os.path.getsize(f)


def _shm_imgcache_prepare(f):
    """Return (cached_path_if_hit, cache_dest_if_should_populate) inside /dev/shm/pg_rt/imgcache (LRU capped at SHM_IMGCACHE_GB)."""
    if not SHM_ROOT or SHM_ROOT == "0" or SHM_IMGCACHE_GB <= 0:
        return None, None
    try:
        fsize = os.path.getsize(f)
    except OSError:
        return None, None
    cdir = os.path.join(SHM_ROOT, "imgcache")
    cf = os.path.join(cdir, os.path.basename(f))
    try:
        if os.path.isfile(cf) and os.path.getsize(cf) == fsize:
            os.utime(cf, None)
            return cf, None
    except OSError:
        pass
    fsize_gb = fsize / 2 ** 30
    if fsize_gb > SHM_IMGCACHE_MAX_GB:
        return None, None
    try:
        os.makedirs(cdir, exist_ok=True)
        entries = []
        total = 0
        for name in os.listdir(cdir):
            p = os.path.join(cdir, name)
            if name.endswith(".part"):
                try:
                    if time.time() - os.path.getmtime(p) > 1800:
                        os.remove(p)
                except OSError:
                    pass
                continue
            if os.path.isfile(p):
                try:
                    st = os.stat(p)
                    entries.append((st.st_mtime, st.st_size, p))
                    total += st.st_size
                except OSError:
                    pass
        cap_b = int(SHM_IMGCACHE_GB * 2 ** 30)
        entries.sort()
        while entries and (total + fsize > cap_b or not _shm_ok(extra_gb=fsize_gb + 1.0)):
            _mt, sz, p = entries.pop(0)
            try:
                os.remove(p)
                total = max(0, total - sz)
            except OSError:
                pass
        if total + fsize <= cap_b and _shm_ok(extra_gb=fsize_gb + 1.0):
            return None, cf
    except OSError:
        pass
    return None, None


def ensure_image(image):
    """load image from the store unless docker has it (evicting idle task images first); marks it in use. -> True when present"""
    if local_id(image):
        _lease(image); return True
    f = store_file(image)
    if not os.path.exists(f):
        return False
    import fcntl
    t0 = time.time(); said = False
    while True:
        with open(os.path.join(IMGSTORE, ".load.lock"), "a") as lk:
            fcntl.flock(lk, fcntl.LOCK_EX)
            if local_id(image):
                _lease(image); return True
            need = _need_bytes(image, f)
            evict_images(protect={image}, need=need)
            free = shutil.disk_usage("/").free
            ok_space = free >= need + ROOT_MINFREE_GB * 2 ** 30
            timed_out = time.time() - t0 > float(os.environ.get("PG_IMG_WAIT_S", "600"))
            if not ok_space and timed_out:
                _log("load deferred for %s after %.0f s (%.1f GB free on /, %.1f GB needed with reserve)"
                     % (image, time.time() - t0, free / 2 ** 30, need / 2 ** 30 + ROOT_MINFREE_GB))
                return False
            if ok_space:
                t1 = time.time()
                hit, dest = _shm_imgcache_prepare(f)
                src = hit or f
                if dest:
                    part = "%s.%d.part" % (dest, os.getpid())
                    cmd = ["bash", "-o", "pipefail", "-c",
                           "tee %s < %s | pigz -dc | docker load -q" % (shlex.quote(part), shlex.quote(f))]
                    r = subprocess.run(cmd, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, universal_newlines=True)
                    try:
                        if r.returncode == 0 and os.path.isfile(part) and os.path.getsize(part) == os.path.getsize(f):
                            os.replace(part, dest)
                        else:
                            os.remove(part)
                    except OSError:
                        pass
                else:
                    r = subprocess.run("pigz -dc %s | docker load -q" % shlex.quote(src), shell=True, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, universal_newlines=True)
                loc = local_id(image)
                if not loc:
                    if hit:
                        try: os.remove(hit)
                        except OSError: pass
                    _log("load %s failed: %s" % (image, r.stdout[-300:])); return False
                open(f + ".localid", "w").write(loc + "\n")
                tag_src = " [shm-hit]" if hit else (" [shm-cached]" if dest else "")
                _log("loaded %s in %.0f s%s (%.1f GB free on /)" % (image, time.time() - t1, tag_src, shutil.disk_usage("/").free / 2 ** 30))
                _lease(image)
                return True
            if not said:
                _log("waiting for %.1f GB on / to load %s" % (need / 2 ** 30 + ROOT_MINFREE_GB, image)); said = True
        time.sleep(15)


def rm_tree(path):
    """remove a host directory that containers wrote into as root (per-run scratch)"""
    if not os.path.isdir(path):
        return
    shutil.rmtree(path, ignore_errors=True)
    if os.path.isdir(path):
        sh(["docker", "run", "--rm", "--network", "none", "--label", "polyglot=1", "-v", "%s:/x" % os.path.abspath(path), "--entrypoint", "sh",
            "polyglot/base-py:latest", "-c", "rm -rf /x/* /x/.[!.]* /x/..?* 2>/dev/null; true"])
        shutil.rmtree(path, ignore_errors=True)


def _go_cache_path(image):
    try:
        envs = json.load(open(store_file(image) + ".inspect.json"))[0]["Config"]["Env"]
    except Exception:
        envs = sh(["docker", "image", "inspect", "-f", "{{range .Config.Env}}{{println .}}{{end}}", image]).stdout.split()
    for e in envs:
        if e.startswith("GOCACHE="):
            return e.split("=", 1)[1]
    return "/root/.cache/go-build"


def _copy_pristine(pr, dst, locked=False):
    """12-05: copy a pristine Go cache dir (~10^5 small files on the HDD) into dst.  One cp -a from sda per Go solve was the main random-IO
    load on sda; keep one RAM mirror per image in /dev/shm/pg_rt/gocache/<image>.pristine (made once under the image's cache lock) and copy
    from it.  cache_cap sweeps mirrors unused for an hour or when /dev/shm runs short."""
    src = pr
    if _shm_ok(extra_gb=4.0):
        shm_gc = os.path.join(SHM_ROOT, "gocache"); os.makedirs(shm_gc, exist_ok=True)
        m = os.path.join(shm_gc, os.path.basename(pr))

        def make():
            part = tempfile.mkdtemp(prefix=os.path.basename(pr)[:-len(".pristine")] + ".copy.mirror.", dir=shm_gc)
            if sh(["cp", "-a", pr + "/.", part + "/"]).returncode == 0:
                os.rename(part, m)
            else:
                rm_tree(part)
        if not os.path.isdir(m):
            if locked:                  # the caller holds this image's cache lock (flock on a second fd would block on itself)
                make()
            else:
                import fcntl
                with open(pr[:-len(".pristine")] + ".lock", "a") as lk:
                    fcntl.flock(lk, fcntl.LOCK_EX)
                    if not os.path.isdir(m):
                        make()
        if os.path.isdir(m):
            try: os.utime(m, None)
            except OSError: pass
            src = m
    return sh(["cp", "-a", src + "/.", dst + "/"]).returncode == 0


def go_cache(image, kind="shared"):
    """Copy of a Go image's build cache.  kind 'pristine': the image's own cache (seeded once on sda); 'shared': one cache per image that
    every check/test container of the image mounts (placed in /dev/shm/pg_rt/gocache when RAM headroom allows, else sda).
    -> (host dir, container path) or None when the image is not a Go image"""
    try:
        if profile_of_image(image).get("lang") != "go":
            return None
    except BaseException:
        return None
    sda_root = os.path.join(SCRATCH, "gocache"); os.makedirs(sda_root, exist_ok=True)
    slug_img = re.sub(r"[^\w.-]", "_", image)
    sda_base = os.path.join(sda_root, slug_img)
    gp = _go_cache_path(image)
    if kind == "shared" and _shm_ok(extra_gb=4.0):
        shm_gc = os.path.join(SHM_ROOT, "gocache"); os.makedirs(shm_gc, exist_ok=True)
        want = os.path.join(shm_gc, slug_img + ".shared")
        if os.path.isdir(want):
            try: os.utime(want, None)
            except OSError: pass
            return want, gp
        target_root = shm_gc
    else:
        want = sda_base + "." + kind
        if os.path.isdir(want):
            try: os.utime(want, None)
            except OSError: pass
            return want, gp
        target_root = sda_root
    import fcntl
    with open(sda_base + ".lock", "a") as lk:
        fcntl.flock(lk, fcntl.LOCK_EX)
        if os.path.isdir(want):
            return want, gp
        pr = sda_base + ".pristine"
        if not os.path.isdir(pr):
            part = tempfile.mkdtemp(prefix=slug_img + ".seed.", dir=sda_root)
            r = sh(["docker", "run", "--rm", "--network", "none", "--label", "polyglot=1", "-v", "%s:/seed" % part, "--entrypoint", "sh", image,
                    "-c", "[ -d %s ] && cp -a %s/. /seed/; chmod 0777 /seed" % (shlex.quote(gp), shlex.quote(gp))])
            if r.returncode:
                rm_tree(part); _log("go cache seed of %s failed: %s" % (image, r.stdout[-300:])); return None
            os.rename(part, pr)
        if kind == "shared":
            part = tempfile.mkdtemp(prefix=slug_img + ".copy.", dir=target_root)
            if not _copy_pristine(pr, part, locked=True):
                rm_tree(part); return None
            os.chmod(part, 0o777); os.rename(part, want)
    return want, gp


def scratch_mounts(image, name, cache="shared"):
    """docker -v arguments that put the container's /tmp (per run) and the Go build cache in /dev/shm (fallback sda); -> (args, per-run dirs to remove)"""
    if not CTR_BIND:
        return [], []
    d = fast_tmp_dir("ctr")
    t = tempfile.mkdtemp(prefix=name + ".", dir=d); os.chmod(t, 0o1777)
    args, rm = ["-v", "%s:/tmp" % t], [t]
    if cache == "shared":
        g = go_cache(image, "shared")
        if g:
            args += ["-v", "%s:%s" % g]
    elif cache == "private":     # the solver: its own copy of the image's cache (the shared one holds compiled gold and test code)
        g = go_cache(image, "pristine")
        if g:
            c = tempfile.mkdtemp(prefix=name + ".gocache.", dir=d)
            if _copy_pristine(g[0], c):
                os.chmod(c, 0o777); args += ["-v", "%s:%s" % (c, g[1])]
            rm.append(c)
    return args, rm


def sh(cmd, **kw):
    return subprocess.run(cmd, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, universal_newlines=True, **kw)


def slug(repo):
    return repo.replace("/", "-").lower()


def tag(repo, commit):
    return "polyglot/%s:%s" % (slug(repo), commit[:7])


def gitdir(repo):
    return os.path.join(CACHE, repo.replace("/", "__") + ".git")


def lang_of(repo):
    return P.PROFILES[repo]["lang"]


AUTO_DIR = os.path.join(HOME, "profiles_auto")


def get_profile(repo, commit, merge=None, lang=None):
    """hand-written profile (override) else inferred one; -> (profile, source)."""
    if repo in P.PROFILES:
        return P.PROFILES[repo], "hand"
    return AP.infer(repo, commit, gitdir(repo), merge, lang), "auto"


def supports_test_runner(profile):
    command = profile.get("test")
    return isinstance(command, str) and bool(command.strip()) and not re.search(
        r"no (?:supported )?test runner detected|\bexit\s+98\b", command, re.I)


def profile_of_image(image, *, load_if_missing=True):
    """hand-written by repo slug (old images carry no label), else the inferred profile stored in the pg.profile label."""
    try:
        return P.PROFILES[repo_of_image(image)]
    except SystemExit:
        pass
    jf = os.path.join(AUTO_DIR, image.split("/", 1)[1].replace(":", "-") + ".json")   # editable copy wins over the immutable label
    if os.path.exists(jf):
        return json.load(open(jf))
    r = sh(["docker", "image", "inspect", "-f", "{{index .Config.Labels \"pg.profile\"}}", image])
    try:
        return json.loads(r.stdout.strip())
    except ValueError:
        pass
    # 12-02: an image that is only in the store: its label from the inspect record saved with it, else load it
    try:
        return json.loads(json.load(open(store_file(image) + ".inspect.json"))[0]["Config"]["Labels"]["pg.profile"])
    except Exception:
        pass
    if load_if_missing and ensure_image(image):
        try:
            return json.loads(sh(["docker", "image", "inspect", "-f", "{{index .Config.Labels \"pg.profile\"}}", image]).stdout.strip())
        except ValueError:
            pass
    raise SystemExit("no profile for image " + image)


def repo_of_image(image):
    name = image.split("/", 1)[1].split(":")[0]
    for r in P.PROFILES:
        if slug(r) == name:
            return r
    raise SystemExit("unknown image " + image)


# ------------------------------------------------------------------ build
SHIP = os.environ.get("PG_SHIP", "")  # optional remote ship command (e.g. "ssh host") for build-here / docker-load-there


def ship(image):
    """docker save | gzip | <PG_SHIP> docker load  (all layers of the image, incl. base)."""
    cmd = "docker save %s | gzip -1 | %s 'gunzip | docker load'" % (image, SHIP)
    return subprocess.run(cmd, shell=True, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, universal_newlines=True).returncode


def docker_build(ctx, image, dockerfile, extra=()):
    args = ["docker", "build", "--label", "polyglot=1", "-t", image, "-f", dockerfile]
    if not SHIP:
        args += ["--network", "host"]
    for k in ("http_proxy", "https_proxy", "HTTP_PROXY", "HTTPS_PROXY"):   # empty PROXY = explicitly no proxy (overrides docker client config)
        args += ["--build-arg", "%s=%s" % (k, PROXY)]
    args += list(extra) + [ctx]
    t = time.time()
    r = sh(args)
    return r.returncode, time.time() - t, r.stdout


def cmd_base(lang):
    keys = ["node", "go", "rs", "py"] if lang == "all" else [P.LANG_BASE.get(lang, lang)]
    out = {}
    for k in keys:
        frm, name = P.BASES[k]
        d = tempfile.mkdtemp(prefix="pgbase")
        df = "FROM %s\nARG http_proxy\nARG https_proxy\nARG HTTP_PROXY\nARG HTTPS_PROXY\nENV DEBIAN_FRONTEND=noninteractive %s\nRUN %s\n" % (frm, P.BASE_ENV[k], P.BASE_SETUP[k])
        if k == "rs" and P.CARGO_CONFIG.strip():
            df += "RUN printf %s > /usr/local/cargo/config.toml\n" % shlex.quote(P.CARGO_CONFIG).replace("\n", "\\n")
        if k == "rs":
            asset = os.path.join(HOME, "assets", "nextest.tgz")
            if not os.path.exists(asset):
                os.makedirs(os.path.dirname(asset), exist_ok=True)
                subprocess.check_call(["curl"] + (["-x", os.environ["PG_ASSET_PROXY"]] if os.environ.get("PG_ASSET_PROXY") else []) + ["-LsSf", "-m", "300", "-o", asset, "https://get.nexte.st/latest/linux"])
            shutil.copy(asset, os.path.join(d, "nextest.tgz"))
            df = df.replace("RUN ", "COPY nextest.tgz /tmp/nextest.tgz\nRUN ", 1)
        if k in ("node18", "node22", "node24"):
            major = k[4:]
            node_dist = os.environ.get("PG_NODE_DIST_URL", "https://cdn.npmmirror.com/binaries/node" if os.environ.get("PG_MIRROR_REGION") == "cn" else "https://nodejs.org/dist").rstrip("/")
            idx = json.loads(subprocess.run(["curl", "-s", "-m", "60", "%s/index.json" % node_dist], stdout=subprocess.PIPE,
                                            env={x: y for x, y in os.environ.items() if not x.lower().endswith("_proxy")}).stdout)
            ver = next(x["version"] for x in idx if x["version"].startswith("v%s." % major) and "linux-x64" in x["files"])
            asset = os.path.join(HOME, "assets", "node-%s-linux-x64.tar.gz" % ver)
            if not os.path.exists(asset):
                os.makedirs(os.path.dirname(asset), exist_ok=True)
                subprocess.check_call(["curl", "-LsSf", "-m", "600", "-o", asset, "%s/%s/node-%s-linux-x64.tar.gz" % (node_dist, ver, ver)],
                                      env={x: y for x, y in os.environ.items() if not x.lower().endswith("_proxy")})
            shutil.copy(asset, os.path.join(d, "node.tar.gz"))
            df = df.replace("RUN ", "COPY node.tar.gz /tmp/node.tar.gz\nRUN ", 1)
        open(os.path.join(d, "Dockerfile"), "w").write(df)
        rc, dt, log = docker_build(d, "polyglot/" + name, os.path.join(d, "Dockerfile"))
        out[name] = {"rc": rc, "build_s": round(dt, 1), "tail": log[-600:] if rc else ""}
        if rc == 0 and SHIP:
            out[name]["ship_rc"] = ship("polyglot/" + name)
        shutil.rmtree(d, ignore_errors=True)
    print(json.dumps(out, indent=1))


DEP_FILES = {"go": re.compile(r"(^|/)(go\.mod|go\.sum|go\.work|go\.work\.sum)$"), "rs": re.compile(r"(^|/)(Cargo\.toml|Cargo\.lock|\.cargo/config(\.toml)?)$")}


def merge_dep_lines(g, full, mfull, prof, ctx, online=""):
    """12-01 (task2579w): a PR that bumps Go modules or Rust crates builds offline only when the image holds the merge commit's versions
    too.  Writes the merge's manifests to <ctx>/pgmerge (Rust: plus empty .rs files so every target exists) and returns the Dockerfile
    lines that download them (go mod download / cargo fetch) into the image's module cache; [] when the manifests are unchanged."""
    lang = prof["lang"]
    if lang not in DEP_FILES or not mfull:
        return []
    names = sh(["git", "--git-dir", g, "diff", "--name-only", full, mfull]).stdout.split()
    if not any(DEP_FILES[lang].search(n) for n in names):
        return []
    d = os.path.join(ctx, "pgmerge")
    for n in sh(["git", "--git-dir", g, "ls-tree", "-r", "--name-only", mfull]).stdout.split("\n"):
        if not n or "/testdata/" in "/" + n:
            continue
        keep = DEP_FILES[lang].search(n)
        if not keep and not (lang == "rs" and n.endswith(".rs")):
            continue
        p = os.path.join(d, n)
        os.makedirs(os.path.dirname(p), exist_ok=True)
        with open(p, "wb") as fh:
            if keep:
                fh.write(subprocess.run(["git", "--git-dir", g, "show", "%s:%s" % (mfull, n)], stdout=subprocess.PIPE).stdout)
    wd = "/tmp/pgmerge/" + prof["workdir"][len("/src"):].strip("/")
    if lang == "go":
        run = ("cd /tmp/pgmerge && for d in $(find . -name go.mod -exec dirname {} \\;); do (cd $d && %s GOFLAGS=-mod=mod go mod download) "
               "|| echo pgmerge: go mod download failed in $d; done" % online)
    else:
        run = "cd %s && (%s cargo fetch || echo pgmerge: cargo fetch failed)" % (wd, online)
        # 12-01 (oxvg233w): fetched crates were compiled again in every check variant (a dozen rustc lightningcss at once); compile
        # them once into the image's target dir from the merge manifests (registry artifacts are keyed by crate, features and profile)
        if prof.get("warm"):
            run += " && (%s)" % prof["warm"].replace("cd /src", "cd %s && export CARGO_TARGET_DIR=/src/target" % wd, 1)
    return ["COPY pgmerge/ /tmp/pgmerge/", "RUN %s; rm -rf /tmp/pgmerge" % run]


def cmd_deps(image, repo, merge, tag=None):
    """layer the merge commit's dependencies onto an existing image (env.py build --merge does it for new images)"""
    g = gitdir(repo)
    prof = profile_of_image(image)
    mfull = sh(["git", "--git-dir", g, "rev-parse", merge]).stdout.strip()
    full = sh(["docker", "image", "inspect", "-f", "{{range .Config.Env}}{{println .}}{{end}}", image]).stdout
    m = re.search(r"^PG_COMMIT=(\w+)$", full, re.M)
    if not m:
        raise SystemExit("image %s has no PG_COMMIT" % image)
    ctx = tempfile.mkdtemp(prefix="pgctx")
    # network on for this layer only; the image's GOSUMDB stays (GOSUMDB=off refuses the toolchain switch GOTOOLCHAIN=auto makes)
    online = "CARGO_NET_OFFLINE=false" if prof["lang"] == "rs" else re.search(r"GOPROXY=\S+", P.BASE_ENV["go"]).group(0)
    lines = merge_dep_lines(g, m.group(1), mfull, prof, ctx, online)
    if not lines:
        shutil.rmtree(ctx, ignore_errors=True)
        print(json.dumps({"image": image, "deps": "unchanged manifests: nothing to add"}))
        return 0
    df = os.path.join(ctx, "Dockerfile")
    open(df, "w").write("\n".join(["FROM " + image] + lines) + "\n")
    rc, dt, log = docker_build(ctx, tag or image, df)
    shutil.rmtree(ctx, ignore_errors=True)
    print(json.dumps({"image": tag or image, "rc": rc, "build_s": round(dt, 1), "tail": log[-1500:] if rc else "",
                      "notes": [l for l in log.splitlines() if "pgmerge:" in l and "echo" not in l][:10]}))
    return rc


def cmd_build(repo, commit, merge=None, lang=None, archive_build=None):
    g = gitdir(repo)
    full = sh(["git", "--git-dir", g, "rev-parse", commit]).stdout.strip()
    mfull = sh(["git", "--git-dir", g, "rev-parse", merge]).stdout.strip() if merge else None
    prof, src_kind = get_profile(repo, full, mfull, lang)
    image = tag(repo, full)
    bkey = prof.get("base_key") or P.LANG_BASE[prof["lang"]]
    base = "polyglot/" + P.BASES[bkey][1]
    if archive_build is None and sh(["docker", "image", "inspect", base]).returncode and not ensure_image(base):
        cmd_base(bkey)
    ctx = tempfile.mkdtemp(prefix="pgctx")
    src = os.path.join(ctx, "src"); os.makedirs(src)
    ar = subprocess.Popen(["git", "--git-dir", g, "archive", full], stdout=subprocess.PIPE)
    subprocess.check_call(["tar", "-x", "-C", src], stdin=ar.stdout); ar.wait()
    pg = os.path.join(ctx, "pg"); os.makedirs(pg)
    for f in os.listdir(os.path.join(HERE, "docker")):
        sf = os.path.join(HERE, "docker", f)
        if os.path.isfile(sf):
            shutil.copy(sf, pg)
    open(os.path.join(pg, "nextest.toml"), "w").write(P.NEXTEST_TOML)
    if prof.get("constraints"):
        open(os.path.join(pg, "constraints.txt"), "w").write(prof["constraints"] + "\n")
    files = sh(["git", "--git-dir", g, "ls-tree", "-r", "--name-only", full]).stdout
    open(os.path.join(pg, "manifest.txt"), "w").write(files)
    benv = P.BASE_ENV[bkey]
    if prof["lang"] in ("ts", "js") and os.environ.get("PG_NPM_REGISTRY"):
        benv = re.sub(r"npm_config_registry=\S+", "npm_config_registry=" + shlex.quote(os.environ["PG_NPM_REGISTRY"]), benv)
    lines = ["FROM " + base, "ARG http_proxy", "ARG https_proxy", "ARG HTTP_PROXY", "ARG HTTPS_PROXY",
             "ENV " + benv,   # re-applied so mirror changes need no base rebuild
             "WORKDIR /src", "COPY src/ /src/", "COPY pg/ /opt/pg/",
             "RUN chmod +x /opt/pg/run.sh"]
    if prof["lang"] == "py":   # pip >= 26.2 keeps PIP_CONSTRAINT (lock pins) out of build isolation (old pins broke hatchling builds)
        lines.append("RUN pip install -q --no-cache-dir 'pip>=26.2'")
    if prof["lang"] == "py" and os.environ.get("PG_PIP_PRIOR_TO"):
        # Without a lockfile, pip may pick releases newer than the PR; PG_PIP_PRIOR_TO sets the merge-date cutoff.
        dated_idx = os.environ.get("PG_PIP_DATED_INDEX", "https://mirrors.ustc.edu.cn/pypi/simple" if os.environ.get("PG_MIRROR_REGION") == "cn" else "https://pypi.org/simple")
        lines.append("ENV PIP_UPLOADED_PRIOR_TO=" + shlex.quote(os.environ["PG_PIP_PRIOR_TO"]) + " PIP_INDEX_URL=" + shlex.quote(dated_idx))
    if prof.get("env"):   # build-time too (e.g. GOTOOLCHAIN=auto lets go.mod pick a newer toolchain during `go mod download`)
        lines.append("ENV " + " ".join("%s=%s" % (k, shlex.quote(v)) for k, v in prof["env"].items()))
    if prof.get("apt"):
        lines.append("RUN " + P.APT % prof["apt"])
    lines.append("RUN " + prof["install"])
    lines += merge_dep_lines(g, full, mfull, prof, ctx)
    if prof.get("warm"):
        lines.append("RUN " + prof["warm"])
    env = {"PG_WORKDIR": prof["workdir"], "PG_REPO": repo, "PG_COMMIT": full}
    lang = prof["lang"]
    env.update(prof.get("env", {}))
    if lang == "go":
        env["GOPROXY"] = "off"
    if lang == "rs":
        env["CARGO_NET_OFFLINE"] = "true"
    if lang == "py":
        env["PIP_NO_INDEX"] = "1"
    lines.append("ENV " + " ".join("%s=%s" % (k, shlex.quote(v)) for k, v in env.items()))
    lines.append("LABEL polyglot=1")
    if src_kind == "auto":
        os.makedirs(AUTO_DIR, exist_ok=True)
        pj = json.dumps(prof, sort_keys=True)
        open(os.path.join(AUTO_DIR, image.split("/")[1].replace(":", "-") + ".json"), "w").write(json.dumps(prof, indent=1, sort_keys=True))
        lines.append("LABEL pg.auto=1 pg.profile=%s" % shlex.quote(pj))
    df = os.path.join(ctx, "Dockerfile")
    open(df, "w").write("\n".join(lines) + "\n")
    if archive_build is None:
        rc, dt, log = docker_build(ctx, image, df)
    else:
        rc, dt, log = archive_build(ctx, image, df, base, prof["lang"])
    res = {"image": image, "rc": rc, "build_s": round(dt, 1), "profile": src_kind}
    if rc == 0 and archive_build is None:
        res["size_mb"] = round(int(sh(["docker", "image", "inspect", "-f", "{{.Size}}", image]).stdout.strip()) / 1e6)
        stash_image(image)
        if SHIP:
            t = time.time(); res["ship_rc"] = ship(image); res["ship_s"] = round(time.time() - t, 1)
    elif rc != 0:
        res["tail"] = log[-1500:]
    shutil.rmtree(ctx, ignore_errors=True)
    os.makedirs(RUNS, exist_ok=True)
    open(os.path.join(RUNS, "build-%s.log" % image.split("/")[1].replace(":", "-")), "w").write(log)
    print(json.dumps(res))
    return rc


# ------------------------------------------------------------------ worktrees
def cmd_worktree(repo, commit, d):
    os.makedirs(d, exist_ok=True)
    ar = subprocess.Popen(["git", "--git-dir", gitdir(repo), "archive", commit], stdout=subprocess.PIPE)
    subprocess.check_call(["tar", "-x", "-C", d], stdin=ar.stdout)
    ar.wait()
    print(d)


TEST_RE = re.compile(r"(^|/)(tests?|__tests__|spec|testdata|fixtures)(/|$)|(^|/)test_[^/]*$|_test\.(go|py|rs|ts|js)$|\.(test|spec)(-d)?\.[cm]?[jt]sx?$|(^|/)conftest\.py$")
CODE_RE = re.compile(r"\.(ts|tsx|js|mjs|cjs|go|py|rs|pest|toml|json|yml|yaml)$")


def split_diff(text):
    """-> list of (path, header_lines, [hunk_text...])"""
    files, cur = [], None
    for ln in text.splitlines(keepends=True):
        if ln.startswith("diff --git "):
            m = re.match(r"diff --git a/(.*) b/(.*)\n", ln)
            cur = {"path": m.group(2), "hdr": [ln], "hunks": [], "binary": False}
            files.append(cur)
        elif cur is None:
            continue
        elif ln.startswith("@@"):
            cur["hunks"].append([ln])
        elif cur["hunks"]:
            cur["hunks"][-1].append(ln)
        else:
            if ln.startswith("Binary files") or ln.startswith("GIT binary patch"):
                cur["binary"] = True
            cur["hdr"].append(ln)
    return files


def cmd_partial(repo, base, merge, d, fraction=0.5):
    g = gitdir(repo)
    diff = sh(["git", "--git-dir", g, "diff", "--no-color", "-U3", base, merge]).stdout
    files = split_diff(diff)
    cmd_worktree(repo, base, d)
    keep, prod_total, prod_kept, test_files = [], 0, 0, 0
    prod = [(f, i) for f in files if not TEST_RE.search(f["path"]) and CODE_RE.search(f["path"]) and not f["binary"] and f["path"] not in ("package-lock.json", "Cargo.lock", "pnpm-lock.yaml")
            for i in range(len(f["hunks"]))]
    n_keep = int(len(prod) * fraction)
    chosen = set()
    stride = max(1, len(prod) // max(1, n_keep)) if n_keep else 0
    if n_keep:
        for k in range(0, len(prod), stride):
            if len(chosen) < n_keep:
                chosen.add((prod[k][0]["path"], prod[k][1]))
    out = []
    for f in files:
        if f["binary"] or not f["hunks"]:
            continue
        if TEST_RE.search(f["path"]):
            hs = f["hunks"]; test_files += 1
        else:
            hs = [h for i, h in enumerate(f["hunks"]) if (f["path"], i) in chosen]
        if hs:
            out.append("".join(f["hdr"]) + "".join("".join(h) for h in hs))
    patch = "".join(out)
    pf = os.path.join(d, ".pg_partial.patch")
    open(pf, "w").write(patch)
    r = sh(["git", "apply", "--recount", "--whitespace=nowarn", pf], cwd=d)
    os.remove(pf)
    info = {"worktree": d, "production_hunks_total": len(prod), "production_hunks_applied": len(chosen),
            "test_files_applied": test_files, "apply_rc": r.returncode, "apply_log": r.stdout[-500:]}
    print(json.dumps(info))


# ------------------------------------------------------------------ run
def _acquire_container_slot():
    """Global flock slot pool across all pipelines/authors/solvers/reviewers.
    Caps simultaneous polyglot/* containers so spinning /dev/sda and / image space stay healthy."""
    if MAX_CONTAINERS <= 0:
        return None
    import fcntl
    sdir = os.path.join(SCRATCH, ".ctr_slots")
    os.makedirs(sdir, exist_ok=True)
    prio = os.environ.get("PG_CTR_PRIORITY", "") == "1"
    order = (list(range(MAX_CONTAINERS, MAX_CONTAINERS + max(0, PRIO_CONTAINERS))) + list(range(MAX_CONTAINERS))) if prio else list(range(MAX_CONTAINERS))
    while True:
        for i in order:
            p = os.path.join(sdir, "slot_%d.lock" % i)
            fd = open(p, "a+")
            try:
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                return fd
            except BlockingIOError:
                fd.close()
        time.sleep(2)


def root_disk_ready():
    return shutil.disk_usage("/").free >= ROOT_MINFREE_GB * 2 ** 30


def docker_run(image, wt, phase, env, timeout):
    out_base = fast_tmp_dir("out") if _shm_ok() else os.path.join(RUNS)
    os.makedirs(out_base, exist_ok=True)
    outd = tempfile.mkdtemp(prefix="pgout", dir=out_base)
    name = "pg_%s" % uuid.uuid4().hex[:10]
    unavailable = {"rc": 125, "out": outd, "runtime_s": 0, "timed_out": False,
                   "runner_log": "image could not be loaded: " + image}
    disk_blocked = dict(unavailable, runner_log="project container deferred: root disk below %.1f GiB free" % ROOT_MINFREE_GB)
    if not ensure_image(image):   # Load before taking a container slot.
        return unavailable
    if not root_disk_ready():
        return disk_blocked
    slot = _acquire_container_slot()
    scratch = []
    try:
        if not root_disk_ready():
            return disk_blocked
        if not ensure_image(image):   # Refresh the lease after waiting.
            return unavailable
        mounts, scratch = scratch_mounts(image, name)   # 12-02: /tmp and the Go build cache on sda, not in the layer on the root disk
        if not root_disk_ready():
            return disk_blocked
        args = ["docker", "run", "--rm", "--network", "none", "--label", "polyglot=1", "--name", name] + LIMITS
        run_sh = os.path.join(HOME, "docker", "run.sh")
        if os.path.isfile(run_sh):
            args += ["-v", "%s:/opt/pg/run.sh:ro" % os.path.abspath(run_sh)]
        jsimport = os.path.join(HOME, "docker", "jsimport.mjs")
        if phase in ("check", "both") and "/opt/pg/jsimport.mjs" in env.get("PG_CHECKCMD", "") and os.path.isfile(jsimport):
            args += ["-v", "%s:/opt/pg/jsimport.mjs:ro" % os.path.abspath(jsimport)]
        args += ["-v", "%s:/mnt/wt:ro" % os.path.abspath(wt), "-v", "%s:/out" % outd,
                 "-e", "PG_UID=%d" % os.getuid(), "-e", "PG_GID=%d" % os.getgid()] + mounts
        for k, v in env.items():
            args += ["-e", "%s=%s" % (k, v)]
        # the container ends itself even when the caller dies first (an author session cut at its turn limit left
        # variant runs looping for hours; LESSONS 47, 56)
        # 12-02: the bound /tmp is emptied inside the container (its files are root's); rm_tree covers a killed run
        if phase == "both":
            both_sh = ('/opt/pg/run.sh check; rc=$?; ok=1; '
                       'for f in /out/check_*.rc; do [ -f "$f" ] && [ "$(cat "$f" 2>/dev/null)" = "0" ] || ok=0; done; '
                       'if [ "$ok" = "1" ] || [ "${PG_TESTS_IF_UNBUILT:-1}" = "1" ]; then '
                       '  touch /out/ran_tests; cd "$PG_WORKDIR" && eval "$PG_TESTCMD" > /out/test.log 2>&1; rc=$?; echo $rc > /out/test.rc; '
                       '  [ -n "$PG_UID" ] && chown -R "$PG_UID:${PG_GID:-$PG_UID}" /out 2>/dev/null; '
                       'fi; '
                       'rm -rf /tmp/* /tmp/.[!.]* /tmp/..?* 2>/dev/null; exit $rc')
            run = ["sh", "-c", both_sh]
        else:
            run = ["sh", "-c", '/opt/pg/run.sh "$0"; rc=$?; rm -rf /tmp/* /tmp/.[!.]* /tmp/..?* 2>/dev/null; exit $rc', phase] if scratch else ["/opt/pg/run.sh", phase]
        args += [image] + (["timeout", "-k", "10", str(int(timeout) + 30)] if timeout else []) + run
        t = time.time()
        timed_out = False
        try:
            r = sh(args, timeout=timeout)
            rc, log = r.returncode, r.stdout
        except subprocess.TimeoutExpired:
            sh(["docker", "rm", "-f", name]); rc, log, timed_out = 124, "", True
        return {"rc": rc, "out": outd, "runtime_s": round(time.time() - t, 1), "timed_out": timed_out, "runner_log": log[-2000:]}
    finally:
        for s in scratch:
            rm_tree(s)
        if slot is not None:
            try:
                slot.close()
            except OSError:
                pass


INFRA_PATTERNS = ("Too many open files in system", "Cannot allocate memory", "No space left on device", "Resource temporarily unavailable")
TSC_RE = re.compile(r"^(.+?)\((\d+),(\d+)\): (?:error|warning) (TS\d+): (.*)$")
GEN_RE = re.compile(r"^(?:\.?/)?(.+?):(\d+):(?:(\d+):)? (.*)$")


def parse_diags(step, text):
    ds = []
    for ln in text.splitlines():
        m = TSC_RE.match(ln)
        if m:
            ds.append({"file": m.group(1), "line": int(m.group(2)), "code": m.group(4), "msg": m.group(5)[:300]}); continue
        m = re.match(r'\s*File "(.+?)", line (\d+)', ln)
        if m:
            ds.append({"file": m.group(1), "line": int(m.group(2)), "code": "", "msg": "python compile error"}); continue
        m = GEN_RE.match(ln)
        if m and not ln.startswith("#"):
            ds.append({"file": m.group(1), "line": int(m.group(2)), "code": "", "msg": m.group(4)[:300]})
    return ds[:200]


def check_script(prof):
    steps = prof["check"]
    if steps == "py":
        pk = " ".join(prof["pkgs"])
        steps = [("compileall", "python -m compileall -q %s" % pk),
                 ("import", "python /opt/pg/pyimport.py %s" % pk),
                 ("pyflakes", "python -m pyflakes %s > /tmp/pf.txt 2>&1; grep -E \"undefined name '|undefined local variable\" /tmp/pf.txt; test $? -ne 0" % pk)]
    elif prof["lang"] == "rs":
        steps = [(n, c + " --message-format=short") for n, c in steps]
    s = "step(){ n=$1; shift; ( eval \"$*\" ) > /out/check_$n.log 2>&1; echo $? > /out/check_$n.rc; }\n"
    s += "".join("step %s %s\n" % (n, shlex.quote(c)) for n, c in steps)
    return s, [n for n, _ in steps]


def do_check(image, wt, timeout=1800, baseline=None):
    prof = profile_of_image(image)
    script, names = check_script(prof)
    r = docker_run(image, wt, "check", {"PG_CHECKCMD": script, "PG_WORKDIR": prof["workdir"]}, timeout)
    steps, diags = [], []
    for n in names:
        rcf = os.path.join(r["out"], "check_%s.rc" % n)
        lg = os.path.join(r["out"], "check_%s.log" % n)
        rc = int(open(rcf).read().strip()) if os.path.exists(rcf) else None
        text = open(lg, errors="replace").read() if os.path.exists(lg) else ""
        steps.append({"name": n, "rc": rc, "log": lg})
        if rc != 0:
            if n == "import":
                try:
                    diags += [dict(d, step=n) for d in json.loads(text.strip().splitlines()[-1])]
                except Exception:
                    diags.append({"step": n, "msg": text[-300:]})
            else:
                diags += [dict(d, step=n) for d in parse_diags(n, text)]
                if not any(d.get("step") == n for d in diags):
                    diags.append({"step": n, "file": "", "line": 0, "code": "", "msg": text[-300:]})
    ok = all(s["rc"] == 0 for s in steps) and not r["timed_out"]
    res = {"kind": "check", "image": image, "ok": ok, "steps": steps, "diagnostics": diags,
           "runtime_s": r["runtime_s"], "timed_out": r["timed_out"], "out_dir": r["out"]}
    if baseline:
        bd = json.load(open(baseline))
        key = lambda d: (d.get("step"), d.get("file"), (d.get("msg") or "").split("\n")[0])
        seen = {key(d) for d in bd.get("diagnostics", [])}
        res["new_diagnostics"] = [d for d in diags if key(d) not in seen]
        res["ok_vs_baseline"] = not res["new_diagnostics"] and not r["timed_out"]
    json.dump(res, open(os.path.join(r["out"], "result.json"), "w"), indent=1)
    return res


def do_test(image, wt, select=None, repeat=1, timeout=3600, scoped=False, extra=None, envs=None):
    prof = profile_of_image(image)
    if select:
        sel = A.select_args(prof["select"], select)
    elif scoped and prof.get("scoped_sel"):
        sel = prof["scoped_sel"]       # slow suites: dirs/packages touched by the PR
    else:
        sel = prof.get("full_sel", "")
    cmd = prof["test"].replace("$PG_EXTRA", prof.get("test_extra", "") if extra is None else extra).replace("$PG_SEL", sel)
    tenv = dict(prof.get("test_env", {})); tenv.update(envs or {})
    runs = []
    for _ in range(repeat):
        for attempt in range(3):   # shared host: retry transient infra failures (system-wide fd/memory exhaustion)
            r = docker_run(image, wt, "test", dict(tenv, PG_TESTCMD=cmd, PG_WORKDIR=prof["workdir"]), timeout)
            lg = os.path.join(r["out"], "test.log")
            tail = open(lg, errors="replace").read()[-20000:] if os.path.exists(lg) else ""
            if not any(p in tail for p in INFRA_PATTERNS):
                break
            time.sleep(20)
        r["infra_retries"] = attempt
        tests, err = A.PARSERS[prof["adapter"]](r["out"])
        excl = set(prof.get("offline_excluded", []))   # deterministic network-only failures found by the offline probe
        if tests and excl:
            tests = {k: ("skipped" if (k in excl and v in ("failed", "error")) else v) for k, v in tests.items()}
        if tests is not None and select:
            flt = A.select_filter(select)
            tests = {k: v for k, v in tests.items() if flt(k)}
        runs.append((r, tests, err))
    r, tests, err = runs[0]
    flaky = []
    if repeat > 1:
        ks = set()
        for _, t, _ in runs:
            ks |= set((t or {}).keys())
        flaky = sorted(k for k in ks if len({(t or {}).get(k) for _, t, _ in runs}) > 1)
    counts = {}
    for v in (tests or {}).values():
        counts[v] = counts.get(v, 0) + 1
    rcs = [x[0]["rc"] for x in runs]
    res = {"kind": "test", "image": image, "rc": r["rc"], "runtime_s": [x[0]["runtime_s"] for x in runs],
           "timed_out": r["timed_out"], "report_error": err, "counts": counts, "flaky": flaky,
           "tests": tests or {}, "log": os.path.join(r["out"], "test.log"), "out_dir": r["out"],
           "infra_retries": [x[0].get("infra_retries", 0) for x in runs],
           "test_build_error": bool(err) or counts.get("error", 0) > 0}
    json.dump(res, open(os.path.join(r["out"], "result.json"), "w"), indent=1)
    return res


def do_eval(image, wt, select=None, timeout=3600, baseline=None, scoped=False, extra=None, envs=None):
    c = do_check(image, wt, baseline=baseline)
    t = do_test(image, wt, select, 1, timeout, scoped, extra, envs)
    if not c.get("ok_vs_baseline", c["ok"]):
        outcome = "build_failed"
    elif t["test_build_error"] and not t["tests"]:
        outcome = "build_failed"
    elif t["counts"].get("failed", 0) or t["counts"].get("error", 0):
        outcome = "tests_failed"
    else:
        outcome = "ok"
    return {"outcome": outcome, "check_ok": c["ok"], "n_diagnostics": len(c["diagnostics"]),
            "counts": t["counts"], "check": c, "test": t}


def brief(res):
    r = dict(res)
    if "tests" in r:
        r["tests"] = "<%d tests; see out_dir/result.json>" % len(r["tests"])
    if "check" in r:
        r["check"] = dict(r["check"], diagnostics=r["check"]["diagnostics"][:5], new_diagnostics=r["check"].get("new_diagnostics", [])[:5])
        r["test"] = brief(r["test"])
    if "diagnostics" in r:
        r["n_diagnostics"] = len(r["diagnostics"]); r["diagnostics"] = r["diagnostics"][:10]
    return r


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sp = ap.add_subparsers(dest="cmd", required=True)
    a = sp.add_parser("base"); a.add_argument("lang")
    a = sp.add_parser("build"); a.add_argument("repo"); a.add_argument("commit"); a.add_argument("--merge", help="merge commit: used by auto profiles to pick workspace/scoped selection"); a.add_argument("--lang")
    a = sp.add_parser("deps"); a.add_argument("image"); a.add_argument("repo"); a.add_argument("merge"); a.add_argument("--tag")
    a = sp.add_parser("profile"); a.add_argument("repo"); a.add_argument("commit"); a.add_argument("--merge"); a.add_argument("--lang")
    a = sp.add_parser("worktree"); a.add_argument("repo"); a.add_argument("commit"); a.add_argument("dir")
    a = sp.add_parser("partial"); [a.add_argument(x) for x in ("repo", "base", "merge", "dir")]; a.add_argument("--fraction", type=float, default=0.5)
    for n in ("check", "test", "eval"):
        a = sp.add_parser(n); a.add_argument("image"); a.add_argument("worktree")
        a.add_argument("--json", action="store_true", help="print full result")
        if n != "test":
            a.add_argument("--baseline", help="result.json of a check on the base worktree: only NEW diagnostics count (ok_vs_baseline)")
        if n != "check":
            a.add_argument("--scoped", action="store_true", help="auto profiles: run only the PR-touched dirs/packages (profile.scoped_sel)")
            a.add_argument("--extra", help="override profile.test_extra for this run (e.g. -short, -m 'not network')")
            a.add_argument("--env", nargs="*", default=[], help="K=V passed to the test container (profile.test_env is applied first)")
            a.add_argument("--select", nargs="*")
            a.add_argument("--timeout", type=int, default=3600)
        if n == "test":
            a.add_argument("--repeat", type=int, default=1)
    x = ap.parse_args()
    os.makedirs(RUNS, exist_ok=True)
    if x.cmd == "base": return cmd_base(x.lang)
    if x.cmd == "build": return cmd_build(x.repo, x.commit, x.merge, x.lang)
    if x.cmd == "deps": return cmd_deps(x.image, x.repo, x.merge, x.tag)
    if x.cmd == "profile": print(json.dumps(get_profile(x.repo, x.commit, x.merge, x.lang)[0], indent=1)); return 0
    if x.cmd == "worktree": return cmd_worktree(x.repo, x.commit, x.dir)
    if x.cmd == "partial": return cmd_partial(x.repo, x.base, x.merge, x.dir, x.fraction)
    if x.cmd == "check": res = do_check(x.image, x.worktree, baseline=x.baseline)
    if x.cmd == "test": res = do_test(x.image, x.worktree, x.select, x.repeat, x.timeout, x.scoped, x.extra, dict(e.split('=', 1) for e in x.env))
    if x.cmd == "eval": res = do_eval(x.image, x.worktree, x.select, x.timeout, x.baseline, x.scoped, x.extra, dict(e.split('=', 1) for e in x.env))
    print(json.dumps(res if x.json else brief(res), indent=1))


if __name__ == "__main__":
    sys.exit(main() or 0)
