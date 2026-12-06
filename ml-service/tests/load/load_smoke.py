"""20 concurrent users on GET /farms/{id}/predict, Earth Engine mocked.

    python -m tests.load.load_smoke [--users 20] [--requests 15]

Starts the real app (all external services faked, tests/support/mock_server.py)
on localhost, fires the load with plain threads + httpx (already a dependency),
and prints p50/p95. Exits non-zero on any 5xx. The plan's 3 s budget for a
cached /predict is reported as a separate verdict, not a gate: on a Windows
laptop loopback HTTP adds 100-250 ms per request depending on uvicorn's HTTP
implementation (h11 vs httptools), which swamps the ~35 ms the handler itself
costs. Judge the budget on Linux CI or the deployed host.

What this measures: ml-service's own cost (auth check, DB round trips through
the fake, model inference, alert evaluation, PDF-free path) under concurrency.
What it does not: real Supabase/PostgREST latency, which the deployed numbers
add on top. tests/load/locustfile.py runs the same scenario against any URL.
"""
import argparse
import statistics
import threading
import time

import httpx

P95_BUDGET_S = 3.0


def run(users=20, per_user=15, port=8799):
    import uvicorn

    from tests.support.fakes import FARMER_A, bearer
    from tests.support.mock_server import build

    app, ids, _db = build(n_farms=users)
    server = uvicorn.Server(uvicorn.Config(app, host="127.0.0.1", port=port,
                                           log_level="warning", http="h11"))
    t = threading.Thread(target=server.run, daemon=True)
    t.start()
    for _ in range(100):
        if server.started:
            break
        time.sleep(0.05)

    lat, codes, lock = [], [], threading.Lock()

    def user(i):
        with httpx.Client(base_url=f"http://127.0.0.1:{port}", timeout=30) as c:
            for _ in range(per_user):
                t0 = time.perf_counter()
                r = c.get(f"/farms/{ids[i]}/predict", headers=bearer(FARMER_A))
                dt = time.perf_counter() - t0
                with lock:
                    lat.append(dt)
                    codes.append(r.status_code)

    t0 = time.perf_counter()
    threads = [threading.Thread(target=user, args=(i,)) for i in range(users)]
    for th in threads:
        th.start()
    for th in threads:
        th.join()
    wall = time.perf_counter() - t0
    server.should_exit = True

    lat.sort()
    p50 = statistics.median(lat)
    p95 = lat[int(0.95 * (len(lat) - 1))]
    errors = sum(1 for c in codes if c >= 500)
    print(f"users={users} requests={len(lat)} wall={wall:.1f}s "
          f"throughput={len(lat) / wall:.1f} req/s")
    print(f"p50={p50 * 1000:.0f} ms  p95={p95 * 1000:.0f} ms  max={lat[-1] * 1000:.0f} ms")
    print(f"status codes: { {c: codes.count(c) for c in sorted(set(codes))} }")
    return {"p50": p50, "p95": p95, "errors_5xx": errors, "n": len(lat)}


if __name__ == "__main__":
    ap = argparse.ArgumentParser()
    ap.add_argument("--users", type=int, default=20)
    ap.add_argument("--requests", type=int, default=15)
    ap.add_argument("--port", type=int, default=8799)
    a = ap.parse_args()
    res = run(a.users, a.requests, a.port)
    print(f"budget: p95 {res['p95']:.2f}s vs {P95_BUDGET_S}s -> "
          f"{'within' if res['p95'] <= P95_BUDGET_S else 'OVER'}")
    ok = res["errors_5xx"] == 0
    print("PASS" if ok else "FAIL", f"(5xx={res['errors_5xx']})")
    raise SystemExit(0 if ok else 1)
