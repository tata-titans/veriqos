"""Open the lab controller's dashboard from the Mac (lab mode only; live-up already forwards port 8080).

    sudo python3 tools/ns_forward.py [--ns vq-rtr] [--listen 0.0.0.0:8080] [--to 127.0.0.1:8080]

Listens in this machine's normal network and, for each browser connection, opens a connection INSIDE the
lab namespace (setns on a helper thread) and copies bytes both ways. Changes no interface, route or rule.
Stop with Ctrl-C. Linux, Python >= 3.12 (os.setns).
"""
import argparse, os, socket, threading


def connect_in_ns(ns, host, port):
    box = {}
    def worker():
        fd = os.open(f"/run/netns/{ns}", os.O_RDONLY)
        try:
            os.setns(fd, os.CLONE_NEWNET)          # only this helper thread moves into the namespace
            box["s"] = socket.create_connection((host, port), timeout=5)
        except OSError as e:
            box["e"] = e
        finally:
            os.close(fd)
    t = threading.Thread(target=worker); t.start(); t.join()
    if "e" in box:
        raise box["e"]
    return box["s"]


def pipe(a, b):
    try:
        while True:
            d = a.recv(65536)
            if not d:
                break
            b.sendall(d)
    except OSError:
        pass
    finally:
        for s in (a, b):
            try:
                s.shutdown(socket.SHUT_RDWR)
            except OSError:
                pass


def main():
    p = argparse.ArgumentParser()
    p.add_argument("--ns", default="vq-rtr")
    p.add_argument("--listen", default="0.0.0.0:8080")
    p.add_argument("--to", default="127.0.0.1:8080")
    a = p.parse_args()
    lh, lp = a.listen.rsplit(":", 1); th, tp = a.to.rsplit(":", 1)
    srv = socket.socket(); srv.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    srv.bind((lh, int(lp))); srv.listen(32)
    print(f"forwarding {a.listen} -> {a.ns}:{a.to} (Ctrl-C to stop)", flush=True)
    while True:
        c, _ = srv.accept()
        try:
            u = connect_in_ns(a.ns, th, int(tp))
        except OSError:
            c.close(); continue
        threading.Thread(target=pipe, args=(c, u), daemon=True).start()
        threading.Thread(target=pipe, args=(u, c), daemon=True).start()


if __name__ == "__main__":
    main()
