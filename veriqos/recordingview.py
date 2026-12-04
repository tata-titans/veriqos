"""Dataset recording view: what ml/record_session.py is doing right now, for the dashboard's /dataset page.

The recorder is a separate process (run with sudo in a terminal on the gateway). It writes its state to
<state_dir>/recording.json about every 2 s (ml/record_session.py LiveStatus). This module only reads that file:
the dashboard cannot start, stop or steer a recording. Nothing here touches shaping or the controller lock.
"""
from __future__ import annotations

import json
import os
import time

LIVE_FILE = "recording.json"
STALE_S = 15.0          # the recorder rewrites the file every ~2 s while it runs; silence this long = it died
ENDED = ("finished", "stopped")


def read(state_dir, now=None):
    """-> (http status, body). Body always has `state`: none | live | stale | ended | error."""
    now = time.time() if now is None else now
    path = os.path.join(state_dir or "", LIVE_FILE)
    try:
        with open(path) as fh:
            doc = json.load(fh)
        if not isinstance(doc, dict):
            raise ValueError("not an object")
    except FileNotFoundError:
        return 200, {"t": now, "state": "none"}
    except (OSError, ValueError) as e:
        return 200, {"t": now, "state": "error", "error": f"cannot read {LIVE_FILE}: {e}"}
    age = now - float(doc.get("updated") or 0)
    if doc.get("phase") in ENDED:
        state = "ended"
    elif age > STALE_S:
        state = "stale"          # killed, crashed or the terminal closed: the page must not say "recording"
    else:
        state = "live"
    doc.update(t=now, state=state, age_s=round(age, 1))
    return 200, doc
