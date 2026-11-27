"""Step 1 check: confirm the environment works before touching real data.

Run:  python check_env.py
It prints library versions and machine info, writes a tiny synthetic PCAP and
parses it back with dpkt, and trains a 3-class LightGBM model on random data
using GroupKFold. No real data and no network access needed.
"""
import importlib
import os
import platform
import sys
import tempfile
import time

REQUIRED = ["numpy", "pandas", "pyarrow", "sklearn", "lightgbm", "xgboost",
            "dpkt", "scapy", "shap", "matplotlib", "joblib", "psutil", "tqdm", "yaml"]
OPTIONAL = ["torch"]


def check_imports():
    ok = True
    print("== Libraries ==")
    for name in REQUIRED + OPTIONAL:
        try:
            mod = importlib.import_module(name)
            print(f"  [ok]      {name:<11} {getattr(mod, '__version__', '?')}")
        except Exception as e:  # noqa: BLE001
            tag = "[optional]" if name in OPTIONAL else "[MISSING]"
            print(f"  {tag:<9} {name:<11} ({type(e).__name__})")
            ok = ok and name in OPTIONAL
    return ok


def check_machine():
    import psutil
    print("== Machine ==")
    print(f"  Python   {sys.version.split()[0]}  ({platform.system()} {platform.release()})")
    print(f"  CPUs     {os.cpu_count()}")
    print(f"  RAM      {psutil.virtual_memory().total / 2**30:.1f} GB")
    if sys.version_info[:2] != (3, 12):
        print("  NOTE: the plan targets Python 3.12; other 3.10+ versions should also work.")


def check_pcap_roundtrip():
    """Write 3 fake UDP packets to a PCAP, read them back, check sizes and times."""
    import dpkt
    print("== dpkt PCAP round-trip ==")
    path = os.path.join(tempfile.gettempdir(), "veriqos_check.pcap")
    with open(path, "wb") as f:
        w = dpkt.pcap.Writer(f)
        for i in range(3):
            udp = dpkt.udp.UDP(sport=50000, dport=3478, data=b"\x80" + b"\x00" * 99)
            udp.ulen = len(udp)
            ip = dpkt.ip.IP(src=b"\x0a\x00\x00\x01", dst=b"\x0a\x00\x00\x02",
                            p=dpkt.ip.IP_PROTO_UDP, data=udp)
            ip.len = len(ip)
            eth = dpkt.ethernet.Ethernet(type=dpkt.ethernet.ETH_TYPE_IP, data=ip)
            w.writepkt(bytes(eth), ts=1000.0 + 0.02 * i)
    with open(path, "rb") as f:
        rows = [(ts, len(buf)) for ts, buf in dpkt.pcap.Reader(f)]
    os.remove(path)
    gaps = [round(rows[i + 1][0] - rows[i][0], 3) for i in range(len(rows) - 1)]
    print(f"  packets read: {len(rows)}, frame sizes: {[r[1] for r in rows]}, gaps (s): {gaps}")
    return len(rows) == 3 and gaps == [0.02, 0.02]


def check_training():
    """Train LightGBM on random data with a group split (like our session split)."""
    import numpy as np
    import lightgbm as lgb
    from sklearn.model_selection import GroupKFold
    print("== LightGBM + GroupKFold on random data ==")
    rng = np.random.default_rng(42)
    X = rng.normal(size=(3000, 20))
    y = rng.integers(0, 3, size=3000)
    groups = rng.integers(0, 30, size=3000)     # 30 fake "sessions"
    tr, te = next(GroupKFold(n_splits=5).split(X, y, groups))
    assert not set(groups[tr]) & set(groups[te]), "group leak!"
    t0 = time.perf_counter()
    m = lgb.LGBMClassifier(n_estimators=50, random_state=42, verbose=-1).fit(X[tr], y[tr])
    acc = (m.predict(X[te]) == y[te]).mean()
    print(f"  trained in {time.perf_counter() - t0:.2f}s, accuracy on random labels = {acc:.2f} "
          f"(should be about 0.33, i.e. chance level)")
    return True


if __name__ == "__main__":
    results = [check_imports()]
    if not results[0]:
        sys.exit("\nMissing required libraries - run: pip install -r requirements.txt")
    check_machine()
    results.append(check_pcap_roundtrip())
    results.append(check_training())
    print("\nALL CHECKS PASSED" if all(results) else "\nSOME CHECKS FAILED - paste this output to me")
