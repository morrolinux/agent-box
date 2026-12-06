#!/usr/bin/python3 -I
"""agent-box approval proxy.

Runs as root inside the box, listening on 127.0.0.1:3128. The agent reaches the outside only
through here (HTTPS_PROXY/HTTP_PROXY; nftables rejects everything else it sends). Each new
destination is held until you answer a popup in the terminal, so the agent's own timeouts don't
run out while you read it: the TCP connection to the proxy is already open, and Node waits up to
300 s for the answer to CONNECT (undici headersTimeout), Bun longer. Hence the 270 s default.

The popup is prompt.py, opened in the box's tmux with display-popup. It talks to this process
over a unix socket in /run/agent-box (root only), so the agent can't answer for you.
"""
import asyncio
import json
import os
import re
import sys
import time
import urllib.parse

LISTEN_HOST, LISTEN_PORT = "127.0.0.1", 3128
RUN_DIR = "/run/agent-box"
CTL_SOCK = f"{RUN_DIR}/ctl.sock"
TMUX_SOCK = f"{RUN_DIR}/tmux.sock"
ALLOW_FILE = "/etc/agent-box/allow/hosts"  # a volume: "always" answers survive restarts
LOG_FILE = "/var/log/agent-box-proxy.log"
PROMPT = ["python3", "-I", "/usr/local/lib/agent-box/prompt.py"]

TIMEOUT = int(os.environ.get("APPROVAL_TIMEOUT", "270"))
ALLOW_ALL = os.environ.get("ALLOW_ALL") == "1"
# no terminal (e.g. podman-compose run -T): nobody can answer, so deny at once instead of waiting
NO_PROMPT = os.environ.get("AGENT_BOX_NO_PROMPT") == "1"

always: set[str] = set()
session: set[str] = set()  # "allow until this box exits"
pending: dict[str, "Pending"] = {}  # "host:port" -> waiting request(s) for that destination
prompts_connected = 0
popup_started_at = 0.0
ids = iter(range(1, 1 << 62))
VALID_HOST = re.compile(r"^[a-z0-9._-]{1,253}$|^[0-9a-f:.]{2,45}$")


class Pending:
    def __init__(self, host, port, client):
        self.id = next(ids)
        self.host, self.port = host, port
        self.client = client  # (pid, comm, cmdline) of the first requester, or None
        self.count = 1
        self.deadline = time.monotonic() + TIMEOUT
        self.future = asyncio.get_running_loop().create_future()


def log(msg):
    with open(LOG_FILE, "a") as f:
        f.write(f"{time.strftime('%Y-%m-%d %H:%M:%S')} {msg}\n")


def load_always():
    try:
        with open(ALLOW_FILE) as f:
            always.update(line.strip() for line in f if line.strip() and not line.startswith("#"))
    except FileNotFoundError:
        pass


def save_always(key):
    always.add(key)
    os.makedirs(os.path.dirname(ALLOW_FILE), exist_ok=True)
    with open(ALLOW_FILE, "a") as f:
        f.write(key + "\n")


# --- which process is asking -------------------------------------------------------------

def _socket_inode(peer_port):
    """Inode of the client's end of a connection from 127.0.0.1:peer_port to the proxy."""
    want_local = f":{peer_port:04X}"
    want_remote = f":{LISTEN_PORT:04X}"
    for table in ("/proc/net/tcp", "/proc/net/tcp6"):
        try:
            with open(table) as f:
                next(f)
                for line in f:
                    fields = line.split()
                    if fields[1].endswith(want_local) and fields[2].endswith(want_remote):
                        return fields[9]
        except FileNotFoundError:
            pass
    return None


def find_client(peer_port):
    inode = _socket_inode(peer_port)
    if not inode:
        return None
    target = f"socket:[{inode}]"
    for pid in filter(str.isdigit, os.listdir("/proc")):
        try:
            fds = os.listdir(f"/proc/{pid}/fd")
        except OSError:
            continue
        for fd in fds:
            try:
                if os.readlink(f"/proc/{pid}/fd/{fd}") == target:
                    with open(f"/proc/{pid}/comm") as f:
                        comm = f.read().strip()
                    with open(f"/proc/{pid}/cmdline", "rb") as f:
                        cmd = f.read().rstrip(b"\0").replace(b"\0", b" ").decode(errors="replace")
                    return int(pid), comm, cmd
            except OSError:
                continue
    return None


# --- approval ------------------------------------------------------------------------------

async def decide(host, port, peer_port):
    """Returns "allow", "deny" or "timeout"."""
    key = f"{host}:{port}"
    if ALLOW_ALL or key in always or key in session:
        return "allow"
    if NO_PROMPT:
        return "deny"
    p = pending.get(key)
    if p:
        p.count += 1
    else:
        client = await asyncio.get_running_loop().run_in_executor(None, find_client, peer_port)
        p = pending[key] = Pending(host, port, client)
        ensure_popup()
    try:
        return await asyncio.wait_for(asyncio.shield(p.future), max(0, p.deadline - time.monotonic()))
    except asyncio.TimeoutError:
        if pending.get(key) is p:
            del pending[key]
            log(f"timeout {key}")
        return "timeout"


def answer(req_id, decision):
    for key, p in list(pending.items()):
        if p.id == req_id:
            del pending[key]
            if decision == "always":
                save_always(key)
            elif decision == "session":
                session.add(key)
            result = "deny" if decision == "deny" else "allow"
            if not p.future.done():
                p.future.set_result(result)
            who = f"{p.client[1]} (pid {p.client[0]})" if p.client else "?"
            log(f"{decision} {key} x{p.count} from {who}: {p.client[2] if p.client else ''}")
            return True
    return False


def ensure_popup():
    """Open the popup unless one is already showing (or being opened)."""
    global popup_started_at
    if not pending or prompts_connected or time.monotonic() - popup_started_at < 5:
        return
    popup_started_at = time.monotonic()
    asyncio.ensure_future(_open_popup())


async def _tmux(*args):
    proc = await asyncio.create_subprocess_exec(
        "tmux", "-S", TMUX_SOCK, *args,
        stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE)
    out, err = await proc.communicate()
    return proc.returncode, out.decode(errors="replace"), err.decode(errors="replace").strip()


async def _open_popup():
    # As wide as the terminal (minus a margin) and as tall as the longest waiting command needs,
    # so the whole command is visible; prompt.py fills whatever size it gets.
    rc, out, _ = await _tmux("display-message", "-p", "#{client_width} #{client_height}")
    try:
        cw, ch = map(int, out.split())
    except ValueError:
        cw, ch = 80, 24
    width = max(40, cw - 4)
    text_w = max(10, width - 2 - 12)  # borders, label column
    longest = max((len(p.client[2]) for p in pending.values() if p.client), default=0)
    cmd_rows = max(1, -(-longest // text_w))
    height = max(10, min(cmd_rows + 7 + 2, ch - 2))
    rc, _, err = await _tmux("display-popup", "-E", "-w", str(width), "-h", str(height),
                             "-T", " agent-box: network request ", *PROMPT)
    if rc:
        log(f"display-popup failed ({rc}): {err}")


async def popup_watchdog():
    # reopen the popup if it closed (or never opened) while requests are still waiting
    while True:
        await asyncio.sleep(1)
        ensure_popup()


async def ctl_client(reader, writer):
    """One prompt.py instance: it polls for the oldest waiting request and sends answers."""
    global prompts_connected, popup_started_at
    prompts_connected += 1
    try:
        while line := await reader.readline():
            msg = json.loads(line)
            if msg.get("op") == "next":
                reply = {"req": None, "queued": 0}
                if pending:
                    p = min(pending.values(), key=lambda p: p.id)
                    reply = {"queued": len(pending) - 1, "req": {
                        "id": p.id, "host": p.host, "port": p.port, "count": p.count,
                        "pid": p.client[0] if p.client else None,
                        "comm": p.client[1] if p.client else None,
                        "cmd": p.client[2] if p.client else None,
                        "left": max(0, int(p.deadline - time.monotonic()))}}
            elif msg.get("op") == "answer" and msg.get("decision") in ("once", "session", "always", "deny"):
                reply = {"ok": answer(msg.get("id"), msg["decision"])}
            else:
                reply = {"error": "bad request"}
            writer.write(json.dumps(reply).encode() + b"\n")
            await writer.drain()
    except (ConnectionError, json.JSONDecodeError):
        pass
    finally:
        prompts_connected -= 1
        popup_started_at = 0.0
        writer.close()


# --- proxying ------------------------------------------------------------------------------

async def pipe(reader, writer):
    try:
        while data := await reader.read(65536):
            writer.write(data)
            await writer.drain()
    except (ConnectionError, OSError):
        pass
    finally:
        try:
            writer.close()
        except Exception:
            pass


def reply(writer, status, reason, why=""):
    body = f"agent-box: {reason}{': ' + why if why else ''}\n".encode()
    writer.write(f"HTTP/1.1 {status} {reason}\r\nContent-Type: text/plain\r\n"
                 f"Content-Length: {len(body)}\r\nX-Agent-Box: {why or reason}\r\n"
                 f"Connection: close\r\n\r\n".encode() + body)


def split_host_port(hostport, default_port):
    if hostport.startswith("["):  # [ipv6]:port
        host, _, rest = hostport[1:].partition("]")
        port = rest.lstrip(":") or default_port
    else:
        host, sep, port = hostport.rpartition(":")
        if not sep:
            host, port = hostport, default_port
    return host.lower(), int(port)


async def handle(reader, writer):
    peer_port = writer.get_extra_info("peername")[1]
    try:
        head = await asyncio.wait_for(reader.readuntil(b"\r\n\r\n"), 30)
    except (asyncio.TimeoutError, asyncio.IncompleteReadError, asyncio.LimitOverrunError, ConnectionError):
        writer.close()
        return
    lines = head.decode("latin-1").split("\r\n")
    try:
        method, target, version = lines[0].split(" ", 2)
        if method == "CONNECT":
            host, port = split_host_port(target, 443)
            path = None
        else:
            url = urllib.parse.urlsplit(target)
            if url.scheme != "http" or not url.hostname:
                raise ValueError("only http:// URLs and CONNECT are proxied")
            host, port = url.hostname.lower(), url.port or 80
            path = urllib.parse.urlunsplit(("", "", url.path or "/", url.query, ""))
        if not VALID_HOST.match(host) or not 0 < port < 65536:
            raise ValueError(f"invalid destination {target!r}")
    except ValueError as e:
        reply(writer, 400, "Bad Request", str(e))
        writer.close()
        return

    verdict = await decide(host, port, peer_port)
    if verdict != "allow":
        why = "denied by user" if verdict == "deny" else f"no answer within {TIMEOUT}s"
        if NO_PROMPT and verdict == "deny":
            why = "no terminal to ask in (set ALLOW_ALL=1 for unattended runs)"
        reply(writer, 403, "Forbidden", why)
        writer.close()
        return

    try:
        up_reader, up_writer = await asyncio.wait_for(asyncio.open_connection(host, port), 30)
    except (OSError, asyncio.TimeoutError) as e:
        reply(writer, 502, "Bad Gateway", f"cannot reach {host}:{port}: {e}")
        writer.close()
        return

    if method == "CONNECT":
        writer.write(b"HTTP/1.1 200 Connection Established\r\n\r\n")
        await writer.drain()
    else:
        # plain HTTP: origin-form request line, hop-by-hop headers dropped, one request per connection
        hop = ("proxy-connection", "proxy-authorization", "connection", "keep-alive")
        headers = [h for h in lines[1:] if h and h.split(":", 1)[0].strip().lower() not in hop]
        up_writer.write(f"{method} {path} {version}\r\n".encode("latin-1")
                        + "".join(h + "\r\n" for h in headers).encode("latin-1")
                        + b"Connection: close\r\n\r\n")
    await asyncio.gather(pipe(reader, up_writer), pipe(up_reader, writer))


async def main():
    os.umask(0o077)  # log and allow list: root only (the agent can't read what you approved)
    os.makedirs(RUN_DIR, mode=0o700, exist_ok=True)
    os.chmod(RUN_DIR, 0o700)
    load_always()
    try:
        os.unlink(CTL_SOCK)
    except FileNotFoundError:
        pass
    ctl = await asyncio.start_unix_server(ctl_client, CTL_SOCK)
    os.chmod(CTL_SOCK, 0o600)
    srv = await asyncio.start_server(handle, LISTEN_HOST, LISTEN_PORT, limit=65536)
    log(f"listening on {LISTEN_HOST}:{LISTEN_PORT}, timeout {TIMEOUT}s"
        + (", ALLOW_ALL" if ALLOW_ALL else "") + (", no prompt" if NO_PROMPT else ""))
    asyncio.ensure_future(popup_watchdog())
    async with srv, ctl:
        await asyncio.gather(srv.serve_forever(), ctl.serve_forever())


if __name__ == "__main__":
    try:
        asyncio.run(main())
    except Exception as e:
        print(f"agent-box proxy: {e}", file=sys.stderr)
        raise
