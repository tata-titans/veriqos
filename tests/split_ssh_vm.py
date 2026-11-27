"""SPLIT-01: ShellRunner against a REAL sshd (and dash / BusyBox ash), inside the Ubuntu VM.

    sudo python3 tests/split_ssh_vm.py NEW_RESULT_DIR

Starts a throw-away sshd on 127.0.0.1:2222 with its own host key, client key and known_hosts, all in
NEW_RESULT_DIR (deleted keys never enter git). No interface, route, firewall or qdisc is changed; the
only kernel read is `tc qdisc show dev lo`. The sshd is stopped at the end. Results: NEW_RESULT_DIR/result.txt
"""
import os, pwd, signal, subprocess, sys, time

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(ROOT, "veriqos"))
import runner as R  # noqa: E402

out = os.path.abspath(sys.argv[1])
os.makedirs(out, exist_ok=False)
user = os.environ.get("SUDO_USER", "ubuntu")
pw = pwd.getpwnam(user)
res, fails = [], 0


def check(name, cond, detail=""):
    global fails
    res.append(f"{'PASS' if cond else 'FAIL'} {name} {detail}".rstrip())
    fails += 0 if cond else 1


def sh(*a):
    subprocess.run(a, check=True, capture_output=True)


hk, ck = os.path.join(out, "host_ed25519"), os.path.join(out, "client_ed25519")
sh("ssh-keygen", "-q", "-t", "ed25519", "-N", "", "-f", hk)
sh("ssh-keygen", "-q", "-t", "ed25519", "-N", "", "-f", ck)
auth = os.path.join(out, "authorized_keys")
with open(ck + ".pub") as f, open(auth, "w") as g:
    g.write(f.read())
kh = os.path.join(out, "known_hosts")
with open(hk + ".pub") as f, open(kh, "w") as g:
    g.write("[127.0.0.1]:2222 " + " ".join(f.read().split()[:2]) + "\n")
for p in (ck, auth, kh, out):
    os.chown(p, pw.pw_uid, pw.pw_gid)
os.chmod(out, 0o700)
cfg = os.path.join(out, "sshd_config")
with open(cfg, "w") as f:
    f.write(f"Port 2222\nListenAddress 127.0.0.1\nHostKey {hk}\nAuthorizedKeysFile {auth}\nPasswordAuthentication no\n"
            f"KbdInteractiveAuthentication no\nUsePAM yes\nPidFile {out}/sshd.pid\nStrictModes no\nAllowUsers {user}\n")
os.makedirs("/run/sshd", exist_ok=True)
sshd = subprocess.Popen(["/usr/sbin/sshd", "-D", "-e", "-f", cfg], stderr=open(os.path.join(out, "sshd.log"), "w"))
time.sleep(0.8)


def as_user():
    os.setgid(pw.pw_gid); os.setuid(pw.pw_uid)


class UserShellRunner(R.ShellRunner):
    """Same class, but the ssh client runs as the normal user (keys belong to them)."""
    def _open(self):
        real = subprocess.Popen
        def popen(argv, **kw):
            return real(argv, preexec_fn=as_user, **kw)
        subprocess.Popen = popen
        try:
            return super()._open()
        finally:
            subprocess.Popen = real


try:
    prefix = R.ssh_prefix("127.0.0.1", user=user, port=2222, key=ck, known_hosts=kh)
    r = UserShellRunner(prefix, reopen_backoff_s=0.5)
    t0 = time.monotonic(); x = r.run(["echo", "hello"]); t_first = time.monotonic() - t0
    check("first call over real sshd", x.out == "hello\n", f"({t_first*1000:.0f} ms incl. login)")
    t0 = time.monotonic()
    for i in range(100):
        r.run(["true"])
    per = (time.monotonic() - t0) / 100
    check("persistent session: 100 calls, one login", r.opens == 1, f"({per*1000:.2f} ms/call)")
    x = r.run(["readlink", "-f", "/bin/sh"])
    check("far-side shell", x.ok, x.out.strip())
    x = r.run(["tc", "qdisc", "show", "dev", "lo"])
    check("tc read through runner", x.ok and "qdisc" in x.out, x.out.strip()[:60])
    x = r.run(["tc", "-j", "qdisc", "show", "dev", "no-such-dev"])
    check("remote failure surfaced", not x.ok and x.err.strip() != "", x.msg[:60])
    hb = f"/tmp/vq-split-test-{os.getpid()}"
    check("atomic write", r.write(hb, "41 19000 3600").ok)
    check("read back", r.read(hb) == "41 19000 3600\n")
    r.run(["rm", "-f", hb])
    x = r.run(["sleep", "5"], timeout=0.5)
    check("timeout -> rc 124", x.rc == R.TIMEOUT_RC)
    check("recovers after timeout", r.run(["echo", "ok"]).out == "ok\n", f"(opens={r.opens})")
    # transport loss: kill this connection's sshd child; next call must fail bounded, then reconnect
    # every descendant of OUR test sshd (never the system sshd that carries multipass exec)
    tree = [l.split() for l in subprocess.run(["ps", "-eo", "pid=,ppid="], capture_output=True,
                                                text=True).stdout.splitlines()]
    kids, todo = [], [sshd.pid]
    while todo:
        p = todo.pop()
        for pid, ppid in tree:
            if int(ppid) == p:
                kids.append(int(pid)); todo.append(int(pid))
    for c in kids:
        try:
            os.kill(c, signal.SIGKILL)
        except ProcessLookupError:
            pass
    res.append(f"INFO killed {len(kids)} sshd connection processes")
    t0 = time.monotonic(); x = r.run(["echo", "x"], timeout=3); dt = time.monotonic() - t0
    check("dropped connection detected, bounded", x.rc in (R.DEAD_RC, R.TIMEOUT_RC) and dt < 3.5, f"rc={x.rc} in {dt:.2f} s")
    time.sleep(0.6)
    check("reconnects after drop", r.run(["echo", "back"]).out == "back\n", f"(opens={r.opens})")
    # wrong host key must be refused (no trust-on-first-use)
    bad = os.path.join(out, "bad_known_hosts")
    with open(bad, "w") as f:
        f.write("[127.0.0.1]:2222 ssh-ed25519 AAAAC3NzaC1lZDI1NTE5AAAAIIrxv1vF0D6r3ojnKz3m9o5S4c3cBqgS1k5q0mKkU2bH\n")
    os.chown(bad, pw.pw_uid, pw.pw_gid)
    rb = UserShellRunner(R.ssh_prefix("127.0.0.1", user=user, port=2222, key=ck, known_hosts=bad))
    x = rb.run(["echo", "should-not-run"])
    check("wrong host key refused", x.rc == R.DEAD_RC and "should-not-run" not in x.out, x.msg[:80])
    rb.close()
    r.close()
    for name, pre in (("dash", ["dash"]), ("busybox ash", ["busybox", "sh"])):
        if subprocess.run(["sh", "-c", f"command -v {pre[0]}"], capture_output=True).returncode:
            res.append(f"SKIP {name}: not installed")
            continue
        s = R.ShellRunner(pre)
        txt = "a 'b' $c\nVQ0IN\n"
        ok = (s.run(["printf", "%s", "x y"]).out == "x y" and s.run(["cat"], stdin=txt).out == txt
              and s.run(["sh", "-c", "echo e >&2; exit 4"]) == (4, "", "e\n") and s.run(["cat"]).out == "")
        check(f"framing under {name}", ok)
        s.close()
except Exception as e:                  # record, do not hide
    check("no exception", False, repr(e))
finally:
    sshd.terminate(); sshd.wait(timeout=5)
    for p in (hk, ck):
        if os.path.exists(p):
            os.remove(p)                   # private keys are not kept with the results

res.append(f"sshd stopped: {sshd.poll() is not None}; port 2222 free: "
           f"{subprocess.run(['sh','-c','ss -ltn | grep -q :2222'], capture_output=True).returncode != 0}")
res.append(f"TOTAL: {'PASS' if fails == 0 else f'{fails} FAIL'}")
open(os.path.join(out, "result.txt"), "w").write("\n".join(res) + "\n")
print("\n".join(res))
sys.exit(1 if fails else 0)
