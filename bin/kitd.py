#!/usr/bin/env python3
"""kitd.py <task work dir> <socket path>: the author-facing verification kit as a host-side service (11-30).

Authors kept reverse-engineering the kit bytecode inside their sandbox (gogit2100w: 107 of 354 tool calls marshal/dis/strings on
check.pyc, sm571w 90/311, task2897w 40/240) even after every failure became reproducible with `run --variant`.  isolate.sh now mounts
authorkit_client (wrappers + rule pages, no code) over authorkit inside the sandbox; the wrappers send their command here and this
process, outside the sandbox, runs the real kit and streams the output back.
Protocol: one JSON line {"tool", "args", "cwd"}; reply = the command's merged stdout/stderr, then b"\\n\\0PGKIT-EXIT:<rc>\\n"."""
import json, os, re, select, signal, socket, socketserver, subprocess, sys, threading

PG = os.environ.get('PG_ROOT', os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
KIT = PG + '/authorkit'
TOOLS = {'check', 'run', 'materialize', 'reffix'}
WD = os.path.realpath(sys.argv[1]); SOCK = sys.argv[2]
TASK = WD if os.path.exists(os.path.join(WD, 'STATIC.json')) else os.path.dirname(WD)   # stmt_ws sessions run inside the task dir
def _priv():
    return os.path.realpath(os.path.join(WD, '.authortmp'))     # isolate.sh binds this over $PG/tmp (may symlink into /dev/shm/pg_rt/authortmp)
_LOCK = threading.Lock()
_ACTIVE = set()


def _kill_proc_group(p):
    if p is None or p.poll() is not None:
        return
    ctrs = []
    try:
        out = subprocess.check_output(['ps', '-g', str(p.pid), '-o', 'args='], text=True, stderr=subprocess.DEVNULL)
        ctrs = re.findall(r'--name\s+(pg_[0-9a-f]+)', out)
    except Exception:
        pass
    try:
        os.killpg(p.pid, signal.SIGTERM)
    except OSError:
        try: p.terminate()
        except OSError: pass
    try:
        p.wait(timeout=5)
    except subprocess.TimeoutExpired:
        try: os.killpg(p.pid, signal.SIGKILL)
        except OSError:
            try: p.kill()
            except OSError: pass
    if ctrs:
        env = dict(os.environ)
        dcfg = os.environ.get('PG_DOCKER_CONFIG') or os.environ.get('DOCKER_CONFIG')
        if not dcfg and os.path.isfile(os.path.join(PG, 'tools', 'docker', 'config.json')):
            dcfg = os.path.join(PG, 'tools', 'docker')
        if dcfg:
            env['DOCKER_CONFIG'] = dcfg
        subprocess.run(['docker', 'rm', '-f'] + list(dict.fromkeys(ctrs)),
                       stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, env=env)


def _kill_all_active():
    with _LOCK:
        procs = list(_ACTIVE)
    for p in procs:
        _kill_proc_group(p)


def host_path(a):
    """the sandbox's $PG/tmp and /tmp are this session's .authortmp on the host"""
    priv = _priv()
    if a == PG + '/tmp' or a.startswith(PG + '/tmp/'): return priv + a[len(PG + '/tmp'):]
    st = os.path.join(priv, 'systmp')
    if os.path.isdir(st) and (a == '/tmp' or a.startswith('/tmp/')): return st + a[len('/tmp'):]
    return a


class H(socketserver.StreamRequestHandler):
    def handle(self):
        p = None
        try:
            req = json.loads(self.rfile.readline().decode() or '{}')
            raw_args = []
            for x in req.get('args') or []:
                s = str(x)
                if s.startswith('-') and '=' in s:
                    k, v = s.split('=', 1); raw_args.append(k + '=' + host_path(v))
                else:
                    raw_args.append(host_path(s))
            tool, args, cwd = req.get('tool'), raw_args, host_path(str(req.get('cwd') or WD))
            cwd = os.path.realpath(cwd)
            if tool not in TOOLS: raise ValueError('unknown tool %r' % tool)
            if not (cwd == TASK or cwd.startswith(TASK + '/')): cwd = WD
            # the service runs outside the sandbox: a path argument may name only this task, the session's tmp or /tmp
            for x in args:
                val = x.split('=', 1)[1] if x.startswith('-') and '=' in x else x
                if val.startswith('-') or ('/' not in val and val not in ('.', '..')): continue
                r = os.path.realpath(os.path.join(cwd, val))
                if not any(r == d or r.startswith(d + '/') for d in (TASK, _priv(), '/tmp')):
                    raise ValueError('%s is outside this task (allowed: the task directory, /tmp)' % x)
            p = subprocess.Popen([os.path.join(KIT, tool)] + args, cwd=cwd, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                                 stdin=subprocess.DEVNULL, start_new_session=True)
            with _LOCK:
                _ACTIVE.add(p)
            sock = self.connection
            while True:
                rlist, _, _ = select.select([p.stdout, sock], [], [], 5.0)
                if sock in rlist:
                    try:
                        if sock.recv(1, socket.MSG_PEEK) == b'':
                            return   # client closed / timed out -> finally kills p's process group
                    except OSError:
                        return
                if p.stdout in rlist:
                    chunk = p.stdout.read1(65536)
                    if not chunk:
                        break
                    self.wfile.write(chunk); self.wfile.flush()
            rc = p.wait()
        except (BrokenPipeError, ConnectionResetError):
            return
        except Exception as e:
            try: self.wfile.write(('kit service error: %s\n' % e).encode())
            except OSError: pass
            rc = 2
        finally:
            if p is not None:
                _kill_proc_group(p)
                with _LOCK:
                    _ACTIVE.discard(p)
        try: self.wfile.write(b'\n\0PGKIT-EXIT:%d\n' % rc); self.wfile.flush()
        except (BrokenPipeError, ConnectionResetError): pass


class S(socketserver.ThreadingMixIn, socketserver.UnixStreamServer):
    daemon_threads = True


if __name__ == '__main__':
    if os.path.exists(SOCK): os.unlink(SOCK)
    srv = S(SOCK, H)
    os.chmod(SOCK, 0o600)
    def _on_sig(signum, frame):
        _kill_all_active()
        os._exit(0)
    signal.signal(signal.SIGTERM, _on_sig)
    signal.signal(signal.SIGINT, _on_sig)
    try: srv.serve_forever()
    finally:
        _kill_all_active()
        try: os.unlink(SOCK)
        except OSError: pass
