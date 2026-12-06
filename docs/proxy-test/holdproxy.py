# Minimal CONNECT proxy that waits HOLD seconds before connecting upstream (simulates a pending approval).
import asyncio, sys, time
HOLD = float(sys.argv[1]); PORT = int(sys.argv[2])
async def pipe(r, w):
    try:
        while (d := await r.read(65536)): w.write(d); await w.drain()
    except Exception: pass
    finally: w.close()
async def handle(cr, cw):
    line = await cr.readline()
    while (await cr.readline()) not in (b"\r\n", b""): pass
    host, port = line.split()[1].decode().rsplit(":", 1)
    t = time.time(); print(f"CONNECT {host}:{port} holding {HOLD}s", flush=True)
    await asyncio.sleep(HOLD)
    ur, uw = await asyncio.open_connection(host, int(port))
    cw.write(b"HTTP/1.1 200 Connection Established\r\n\r\n"); await cw.drain()
    print(f"released after {time.time()-t:.1f}s", flush=True)
    await asyncio.gather(pipe(cr, uw), pipe(ur, cw))
async def main():
    s = await asyncio.start_server(handle, "127.0.0.1", PORT)
    async with s: await s.serve_forever()
asyncio.run(main())
