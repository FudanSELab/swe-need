#!/usr/bin/env python3
"""client of the verification kit service: `<tool> args...` runs on the host and prints its output (see kitd.py)"""
import json, os, socket, sys
tool = sys.argv[1]
s = socket.socket(socket.AF_UNIX); s.connect(os.environ.get('PG_KITSOCK') or sys.exit('PG_KITSOCK is not set'))
s.sendall((json.dumps({'tool': tool, 'args': sys.argv[2:], 'cwd': os.getcwd()}) + '\n').encode())
out, rc, tail = sys.stdout.buffer, 2, b''
M = b'\n\0PGKIT-EXIT:'
try:
  while True:
    b = s.recv(65536)
    if not b: break
    tail += b
    i = tail.find(M)
    if i >= 0:
        out.write(tail[:i]); rc = int(tail[i + len(M):].split(b'\n')[0] or 2); tail = b''; break
    keep = len(M) + 8
    if len(tail) > keep: out.write(tail[:-keep]); tail = tail[-keep:]
    out.flush()
except BrokenPipeError:
  os.dup2(os.open(os.devnull, os.O_WRONLY), sys.stdout.fileno()); sys.exit(rc)
try:
    out.write(tail); out.flush()
except BrokenPipeError:
    os.dup2(os.open(os.devnull, os.O_WRONLY), sys.stdout.fileno())
sys.exit(rc)
