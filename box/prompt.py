#!/usr/bin/python3 -I
"""agent-box approval popup: runs inside `tmux display-popup`, opened by proxy.py.

Shows the oldest waiting request and reads one key. Keeps going while requests are queued,
then exits, which closes the popup. No key within the time limit = deny (decided by the proxy).
"""
import json
import os
import select
import socket
import sys
import termios
import time
import tty

CTL_SOCK = "/run/agent-box/ctl.sock"
KEYS = {"o": "once", "s": "session", "a": "always", "d": "deny", "\x03": "deny"}
# the popup can appear while you're typing to the agent: ignore keys for a moment after each
# new request, so an "o" or "a" in the middle of a word doesn't answer it
GRACE = 1.0

BOLD, DIM, RED, GREEN, YELLOW, CYAN, RESET = (
    "\x1b[1m", "\x1b[2m", "\x1b[31m", "\x1b[32m", "\x1b[33m", "\x1b[36m", "\x1b[0m")


def clean(text):
    # the command line and host come from the agent: no control characters may reach the terminal,
    # or it could move the cursor and paint a different host over the real one
    return "".join(c if c.isprintable() else "?" for c in text)


def fit(text, width):
    text = clean(text)
    return text if len(text) <= width else text[: max(0, width - 1)] + "…"


def wrap(text, width, lines):
    text = clean(text)
    out = [text[i:i + width] for i in range(0, len(text), width)][:lines] or [""]
    if len(text) > width * lines:
        out[-1] = out[-1][:-1] + "…"
    return out


LABEL = 11  # " process   ": the column where values start


def draw(req, queued):
    cols, rows = os.get_terminal_size()
    w = max(10, cols - LABEL - 1)
    # rows besides the command: process, blank, to, blank, keys, blank, timer
    cmd_rows = max(1, rows - 7)
    out = ["\x1b[H\x1b[2J"]
    if req["pid"]:
        who = f"{BOLD}{fit(req['comm'], w - 14)}{RESET} {DIM}(pid {req['pid']}){RESET}"
        cmd = wrap(req["cmd"] or "", w, cmd_rows)  # the whole command, as far as the popup allows
    else:
        who, cmd = f"{DIM}unknown{RESET}", [""]
    many = f"  {DIM}({req['count']} connections){RESET}" if req["count"] > 1 else ""
    out.append(f" {DIM}process {RESET}  {who}\n")
    out.append(f" {DIM}command {RESET}  {cmd[0]}\n")
    out.extend(" " * LABEL + line + "\n" for line in cmd[1:])
    out.append(f"\n {DIM}to      {RESET}  {BOLD}{CYAN}{fit(req['host'], w - 8)}{RESET}:{req['port']}{many}\n\n")
    out.append(f" {GREEN}[o]{RESET} once  {GREEN}[s]{RESET} this session  "
               f"{YELLOW}[a]{RESET} always  {RED}[d]{RESET} deny\n\n")
    m, s = divmod(req["left"], 60)
    tail = f"+{queued} queued" if queued else ""
    left = f" {DIM}expires in{RESET} {BOLD}{m}:{s:02d}{RESET} {DIM}(then denied){RESET}"
    left_len = len(f" expires in {m}:{s:02d} (then denied)")  # visible width, without the colours
    # never fill the last column: the line would wrap and scroll the whole popup up by one
    out.append(left + " " * max(1, cols - left_len - len(tail) - 2) + f"{DIM}{tail}{RESET}")
    # raw mode: no output processing, so every line feed needs its carriage return
    sys.stdout.write("".join(out).replace("\n", "\r\n"))
    sys.stdout.flush()


def main():
    conn = socket.socket(socket.AF_UNIX)
    conn.connect(CTL_SOCK)
    f = conn.makefile("rw")

    def call(**msg):
        f.write(json.dumps(msg) + "\n")
        f.flush()
        return json.loads(f.readline())

    fd = sys.stdin.fileno()
    saved = termios.tcgetattr(fd)
    tty.setraw(fd)
    sys.stdout.write("\x1b[?25l")  # hide the cursor
    shown, shown_at = None, 0.0
    try:
        while True:
            r = call(op="next")
            req = r["req"]
            if not req:
                return
            if req["id"] != shown:
                shown, shown_at = req["id"], time.monotonic()
                termios.tcflush(fd, termios.TCIFLUSH)
            draw(req, r["queued"])
            ready, _, _ = select.select([fd], [], [], 1)
            if not ready:
                continue
            key = os.read(fd, 16).decode(errors="ignore")[:1].lower()
            if time.monotonic() - shown_at < GRACE:
                continue
            if key in KEYS:
                call(op="answer", id=req["id"], decision=KEYS[key])
    finally:
        sys.stdout.write("\x1b[?25h")
        termios.tcsetattr(fd, termios.TCSADRAIN, saved)


if __name__ == "__main__":
    main()
