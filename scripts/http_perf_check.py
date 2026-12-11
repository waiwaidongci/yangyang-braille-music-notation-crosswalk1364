"""HTTP-level P95 sanity check for 2x20 order reads under concurrent prints."""
import json, sys, tempfile, threading, time
from concurrent.futures import ThreadPoolExecutor
from http.client import HTTPConnection
from pathlib import Path

sys.path.insert(0, "/workspace")
from service.application import Application
from service.domain import workflow
from service.http_api import ApiServer

tmp = tempfile.mkdtemp(prefix="ro-http-perf-")
app = Application(Path(tmp) / "p.db", workflow.configure, workflow.ACTIONS,
                  workflow.REPLAY_ACTIONS, workflow.READ_ACTIONS)
server = ApiServer(("127.0.0.1", 0), app)
t = threading.Thread(target=server.serve_forever, daemon=True)
t.start()
host, port = server.server_address


def post(action, body, key=None):
    conn = HTTPConnection(host, port, timeout=10)
    headers = {"Content-Type": "application/json"}
    if key:
        headers["Idempotency-Key"] = key
    conn.request("POST", f"/v1/actions/{action}", json.dumps(body).encode(), headers)
    r = conn.getresponse()
    payload = json.loads(r.read())
    conn.close()
    return r.status, payload


cells = [chr(0x2801 + i) for i in range(24)]
locs = [f"es/pitch/cells/{c}" for c in cells]
packages = [{"package_id": f"pkg{i}", "revision": i + 1, "letters": ["A", "B"],
             "release_date": "2026-12-11",
             "clears": [{"location": loc, "meaning": f"m{j}"} for j, loc in enumerate(locs)]}
            for i in range(6)]
classes = [{"class_id": f"c{i}", "students": 8 + i, "start_date": "2026-12-11",
            "end_date": "2026-12-15", "suspended_editions": [1, 2, 3, 4, 5],
            "spots": [{"position": "pitch", "language": "es", "cells": cells[i * 4 + s],
                       "max_encounters": 4} for s in range(4)]} for i in range(6)]
payload = {"order_id": "RO-HTTPPERF", "scope": "spanish-score", "today": "2026-12-11",
           "days": ["2026-12-11", "2026-12-12", "2026-12-13", "2026-12-14", "2026-12-15"],
           "reveal_date": "2026-12-13",
           "letters": {"A": [f"pkg{i}" for i in range(6)], "B": [f"pkg{i}" for i in range(6)]},
           "packages": packages, "classes": classes, "prefer": "classes"}
status, body = post("issue-resumption-order", payload)
assert status == 200, body
signed = body["result"]["daily_packages"]["A"]
print("signed prefix:", signed)

stop = threading.Event()


def printer():
    for d, pid in enumerate(signed[:2]):
        post("print-correction-package",
             {"order_id": "RO-HTTPPERF", "package_id": pid, "day_index": d})
        time.sleep(0.005)
    while not stop.is_set():
        post("print-correction-package",
             {"order_id": "RO-HTTPPERF", "package_id": signed[0], "day_index": 0})
        time.sleep(0.002)


pt = threading.Thread(target=printer, daemon=True)
pt.start()
lat = []
lock = threading.Lock()


def reader():
    for _ in range(20):
        t0 = time.perf_counter()
        status, body = post("read-resumption-order", {"order_id": "RO-HTTPPERF"})
        dt = time.perf_counter() - t0
        assert status == 200 and body["result"]["order_id"] == "RO-HTTPPERF"
        with lock:
            lat.append(dt)


with ThreadPoolExecutor(max_workers=2) as pool:
    list(pool.map(lambda _: reader(), range(2)))
stop.set()
pt.join(2)
server.shutdown()
server.server_close()
lat.sort()
p95 = lat[int(round(0.95 * len(lat))) - 1]
print(f"HTTP 40 reads: p50={lat[len(lat)//2]*1000:.2f}ms p95={p95*1000:.2f}ms max={max(lat)*1000:.2f}ms")
assert p95 <= 0.080, p95
print("HTTP PERF OK")
