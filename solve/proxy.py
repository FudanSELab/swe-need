#!/usr/bin/env python3
"""Allow-list forward proxy for solver containers: HTTPS CONNECT to the model endpoint only. Logs host:port and byte counts (no payloads)."""
import asyncio, os, sys, time

ALLOW = {(h.split(':')[0].lower(), int(h.split(':')[1])) for h in os.environ.get('PG_ALLOW', 'api.anthropic.com:443').split(',')}


def log(*a):
    print(time.strftime('%H:%M:%S'), *a, flush=True)


async def pipe(r, w, counter, i):
    try:
        while True:
            b = await r.read(65536)
            if not b:
                break
            counter[i] += len(b)
            w.write(b)
            await w.drain()
    except Exception:
        pass
    finally:
        try:
            w.close()
        except Exception:
            pass


async def handle(r, w):
    peer = w.get_extra_info('peername')
    try:
        line = (await asyncio.wait_for(r.readline(), 15)).decode('latin1').split()
        while True:
            h = await asyncio.wait_for(r.readline(), 15)
            if h in (b'\r\n', b'\n', b''):
                break
        if len(line) < 2 or line[0].upper() != 'CONNECT':
            log('DENY non-CONNECT', ' '.join(line[:2]))
            w.write(b'HTTP/1.1 403 Forbidden\r\nContent-Length: 0\r\n\r\n'); await w.drain(); w.close(); return
        host, _, port = line[1].rpartition(':')
        key = (host.lower(), int(port or 0))
        if key not in ALLOW:
            log('DENY', line[1])
            w.write(b'HTTP/1.1 403 Forbidden\r\nContent-Length: 0\r\n\r\n'); await w.drain(); w.close(); return
        ur, uw = await asyncio.wait_for(asyncio.open_connection(host, key[1]), 15)
        w.write(b'HTTP/1.1 200 Connection established\r\n\r\n'); await w.drain()
        cnt = [0, 0]
        await asyncio.gather(pipe(r, uw, cnt, 0), pipe(ur, w, cnt, 1))
        log('ALLOW', line[1], 'up', cnt[0], 'down', cnt[1])
    except Exception as e:
        log('ERR', repr(e)[:120])
        try:
            w.close()
        except Exception:
            pass


async def main():
    srv = await asyncio.start_server(handle, '0.0.0.0', 3128)
    log('listening 3128 allow', sorted(ALLOW))
    async with srv:
        await srv.serve_forever()

asyncio.run(main())
