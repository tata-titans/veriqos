"""Where kernel commands run (SPLIT-01).

The controller and the priority marker only need four things from the machine that
shapes traffic: run a command, read a small file, write a small file atomically,
and know when that machine has stopped answering. This module gives them that.

  LocalRunner   today's behaviour: subprocess / open on this machine (the default).
  ShellRunner   ONE long-lived POSIX shell on another machine, e.g. over SSH to the
                router. Every command is framed by a random end token and its exit
                code, so a `tc qdisc change` costs one round trip, not a new login.

Bounded by design:
  * every call has a deadline; on timeout the session is killed and the call
    returns rc 124 (nothing hangs the control loop);
  * a dead session is re-opened on the next call, at most once per
    `reopen_backoff_s`, so a lost router does not cause a reconnect storm;
  * commands never inherit the session's stdin (it carries the protocol), so a
    command that reads stdin cannot swallow the next command;
  * stdout and stderr stay separate (JSON from `tc -j` is not mixed with warnings).

Security: `ssh_prefix()` refuses to run without a known_hosts file and uses
StrictHostKeyChecking=yes + BatchMode (no password prompts, no trust-on-first-use).
Keys and known_hosts live OUTSIDE the git repo. Only command lines and small
state files cross the link; no packet data is ever read or sent.
"""
import os, secrets, select, shlex, subprocess, threading, time
from collections import deque

TIMEOUT_RC = 124      # same code as coreutils `timeout`
DEAD_RC = 125         # session could not be (re)opened


class Result(tuple):
    """(rc, out, err) with .ok and .msg helpers."""
    __slots__ = ()

    def __new__(cls, rc, out="", err=""):
        return super().__new__(cls, (rc, out, err))

    rc = property(lambda s: s[0])
    out = property(lambda s: s[1])
    err = property(lambda s: s[2])
    ok = property(lambda s: s[0] == 0)
    msg = property(lambda s: (s[2] or s[1]).strip())   # what to show a person on failure


class LocalRunner:
    """Run on this machine (the lab and single-box router mode)."""
    remote = False

    def run(self, argv, stdin=None, timeout=5.0):
        try:
            r = subprocess.run(list(argv), input=stdin, capture_output=True, text=True, timeout=timeout)
            return Result(r.returncode, r.stdout, r.stderr)
        except subprocess.TimeoutExpired:
            return Result(TIMEOUT_RC, "", f"timeout after {timeout} s: {argv[0]}")
        except OSError as e:
            return Result(127, "", str(e))

    def read(self, path, timeout=5.0):
        with open(path) as f:
            return f.read()

    def write(self, path, text, timeout=5.0):
        tmp = f"{path}.tmp"
        with open(tmp, "w") as f:
            f.write(text)
        os.replace(tmp, path)
        return Result(0)

    def close(self):
        pass


class ShellRunner:
    """One persistent `sh` reached through `prefix` (e.g. ssh_prefix(...) + ["sh"]).

    Thread-safe: calls are serialised with a lock (the controller's HTTP thread
    and its control loop share one session).
    """
    remote = True

    def __init__(self, prefix, reopen_backoff_s=2.0, open_timeout_s=8.0, clock=time.monotonic):
        self.prefix = list(prefix)
        self.reopen_backoff_s, self.open_timeout_s, self.clock = reopen_backoff_s, open_timeout_s, clock
        self.p = None
        self.buf = b""
        self.last_open_try = None
        self.stderr_tail = deque(maxlen=20)   # the transport's own messages (ssh errors)
        self.lock = threading.Lock()
        self.opens = 0                        # how many sessions were started (for receipts/tests)

    # ---------- session ----------
    def _alive(self):
        return self.p is not None and self.p.poll() is None

    def _drain_stderr(self, p):
        for line in iter(p.stderr.readline, b""):
            self.stderr_tail.append(line.decode(errors="replace").rstrip())
        p.stderr.close()   # EOF: the transport has exited

    def _open(self):
        now = self.clock()
        if self.last_open_try is not None and now - self.last_open_try < self.reopen_backoff_s:
            return False
        self.last_open_try = now
        self._kill()
        try:
            self.p = subprocess.Popen(self.prefix, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                                      stderr=subprocess.PIPE, bufsize=0)
        except OSError as e:
            self.stderr_tail.append(str(e))
            self.p = None
            return False
        self.opens += 1
        threading.Thread(target=self._drain_stderr, args=(self.p,), daemon=True).start()
        self.buf = b""
        # private stderr file on the far side; removed when the shell exits
        setup = ('umask 077; VQERR=$(mktemp 2>/dev/null || echo /tmp/vq-runner.$$.err); '
                 'trap \'rm -f "$VQERR"\' EXIT\n')
        try:
            self.p.stdin.write(setup.encode())
        except OSError:
            self._kill()
            return False
        r = self._call(["true"], None, self.open_timeout_s)   # proves the far side answers
        return r.ok

    def _kill(self):
        p, self.p = self.p, None
        if p is None:
            return
        for s in (p.stdin, p.stdout):
            try:
                s.close()
            except OSError:
                pass
        if p.poll() is None:
            p.kill()
        try:
            p.wait(timeout=2)
        except subprocess.TimeoutExpired:
            pass

    def close(self):
        with self.lock:
            if self._alive():
                try:
                    self.p.stdin.write(b"exit 0\n")
                    self.p.wait(timeout=2)
                except (OSError, subprocess.TimeoutExpired):
                    pass
            self._kill()

    # ---------- framing ----------
    def _call(self, argv, stdin, timeout):
        tok = "VQ" + secrets.token_hex(8)
        cmd = " ".join(shlex.quote(str(a)) for a in argv)
        if stdin is None:
            redir = " </dev/null"
            body = ""
        else:
            if not stdin.endswith("\n"):
                stdin += "\n"
            redir = f" <<'{tok}IN'"
            body = f"{stdin}{tok}IN\n"
        # stdout is framed by tok markers; stderr goes to $VQERR and is printed after the rc line
        script = (f"printf '%s\\n' '{tok}S'; {cmd}{redir} 2>\"$VQERR\"\n{body}"
                  f"__vq=$?; printf '\\n%s %d\\n' '{tok}R' \"$__vq\"; cat \"$VQERR\"; printf '\\n%s\\n' '{tok}E'\n")
        try:
            self.p.stdin.write(script.encode())
        except (OSError, ValueError):
            self._kill()
            return Result(DEAD_RC, "", self._why("session closed while sending"))
        end = f"\n{tok}E\n".encode()
        deadline = self.clock() + timeout
        fd = self.p.stdout.fileno()
        while end not in self.buf:
            left = deadline - self.clock()
            if left <= 0:
                self._kill()
                return Result(TIMEOUT_RC, "", f"timeout after {timeout} s: {cmd[:80]} (session reset)")
            r, _, _ = select.select([fd], [], [], min(left, 0.5))
            if r:
                chunk = os.read(fd, 65536)
                if not chunk:
                    self._kill()
                    return Result(DEAD_RC, "", self._why("session ended"))
                self.buf += chunk
        frame, self.buf = self.buf.split(end, 1)
        start = f"{tok}S\n".encode()
        frame = frame[frame.index(start) + len(start):]
        out, _, rest = frame.partition(f"\n{tok}R ".encode())
        rc_s, _, err = rest.partition(b"\n")
        return Result(int(rc_s), out.decode(errors="replace"), err.decode(errors="replace"))

    def _why(self, what):
        tail = "; ".join(list(self.stderr_tail)[-3:])
        return f"{what}" + (f": {tail}" if tail else "")

    # ---------- public API ----------
    def run(self, argv, stdin=None, timeout=5.0):
        with self.lock:
            if not self._alive() and not self._open():
                return Result(DEAD_RC, "", self._why("remote shell unavailable"))
            return self._call(argv, stdin, timeout)

    def read(self, path, timeout=5.0):
        r = self.run(["cat", path], timeout=timeout)
        if not r.ok:
            raise OSError(f"remote read {path}: {r.msg}")
        return r.out

    def write(self, path, text, timeout=5.0):
        """Atomic on the far side: write path.tmp, then rename (the router watchdog never sees half a line)."""
        return self.run(["sh", "-c", 'cat > "$1.tmp" && mv -f "$1.tmp" "$1"', "vq-write", path],
                        stdin=text, timeout=timeout)


def ssh_prefix(host, user="root", port=22, key=None, known_hosts=None, connect_timeout_s=3, alive_interval_s=1,
               alive_count=3):
    """argv for `ssh ... sh` with host-key verification and bounded liveness.

    A dead link is noticed by ssh after about alive_interval_s * alive_count seconds, on top of
    the per-call deadline in ShellRunner.
    """
    if not known_hosts or not os.path.isfile(known_hosts):
        raise ValueError("split mode needs a known_hosts file with the router's host key "
                         "(e.g. ssh-keyscan once over a trusted cable, then check the fingerprint)")
    argv = ["ssh", "-T", "-p", str(int(port)),
            "-o", "BatchMode=yes", "-o", "StrictHostKeyChecking=yes", f"-o", f"UserKnownHostsFile={known_hosts}",
            "-o", f"ConnectTimeout={int(connect_timeout_s)}", "-o", f"ServerAliveInterval={int(alive_interval_s)}",
            "-o", f"ServerAliveCountMax={int(alive_count)}", "-o", "IdentitiesOnly=yes"]
    if key:
        argv += ["-i", key]
    return argv + [f"{user}@{host}", "sh"]


def from_config(exec_cfg):
    """Config key "exec": null -> LocalRunner; {"ssh": {...}} -> ShellRunner over ssh; [argv] -> ShellRunner(argv)."""
    if not exec_cfg:
        return LocalRunner()
    if isinstance(exec_cfg, list):
        return ShellRunner(exec_cfg)
    if isinstance(exec_cfg, dict) and "ssh" in exec_cfg:
        s = dict(exec_cfg["ssh"])
        return ShellRunner(ssh_prefix(**s))
    raise ValueError(f"exec: expected null, a list or {{'ssh': {{...}}}}, got {exec_cfg!r}")
