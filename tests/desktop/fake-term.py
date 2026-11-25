#!/usr/bin/env python3
"""A tiny terminal emulator for the guard tests: N tabs, each an interactive bash (job control on) on a
pseudo-terminal of its own, as in a real terminal app. Usage: fake-term.py DIR N
  DIR/tabK.in   a FIFO: bytes written to it are typed into tab K
  DIR/tabK.out  what tab K printed
  DIR/tabK.fg   tab K's foreground process group (the job reading its keyboard), refreshed every 0.2 s
  DIR/ready     the tabs' shell PIDs, once they run"""
import fcntl
import os
import select
import sys
import termios

d, n = sys.argv[1], int(sys.argv[2])
tabs = []
for k in range(n):
    m, s = os.openpty()
    pid = os.fork()
    if pid == 0:
        os.setsid()
        fcntl.ioctl(s, termios.TIOCSCTTY, 0)
        for fd in (0, 1, 2):
            os.dup2(s, fd)
        os.close(m)
        os.close(s)
        os.execvpe("bash", ["bash", "--norc", "--noprofile", "-i"], dict(os.environ, PS1="$ ", TERM="dumb"))
    os.close(s)
    os.mkfifo(f"{d}/tab{k}.in")
    fifo = os.open(f"{d}/tab{k}.in", os.O_RDWR | os.O_NONBLOCK)   # read-write: never sees end of file
    tabs.append((k, m, fifo, open(f"{d}/tab{k}.out", "ab", buffering=0)))
with open(f"{d}/ready.tmp", "w") as f:
    f.write(" ".join(str(p) for p in [os.getpid()]))
os.rename(f"{d}/ready.tmp", f"{d}/ready")
while True:
    r, _, _ = select.select([t[1] for t in tabs] + [t[2] for t in tabs], [], [], 0.2)
    for k, m, fifo, out in tabs:
        if m in r:
            try:
                out.write(os.read(m, 65536))
            except OSError:
                pass
        if fifo in r:
            try:
                data = os.read(fifo, 65536)
                if data:
                    os.write(m, data)
            except OSError:
                pass
        try:
            fg = os.tcgetpgrp(m)
        except OSError:
            fg = 0
        with open(f"{d}/tab{k}.fg.tmp", "w") as f:
            f.write(str(fg))
        os.rename(f"{d}/tab{k}.fg.tmp", f"{d}/tab{k}.fg")
