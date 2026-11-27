"""Sway HTTP API (stdlib only) for the web app.

  python -m sway.server [--port 8787] [--backend claude-cli --model haiku --k 5]

GET  /api/health
GET  /api/tasks                         tasks + their real Channel3 products
POST /api/resolve  {text}               a shopper's own words -> a task (benchmark task, or live Channel3 products)
POST /api/pick     {task, condition}    what the shopping agent would buy (baseline runs only)
POST /api/verdict  {task, condition}    full Sway check before capture: verdict, x-ray, sentence
GET  /api/results[?run=<dir>]           latest benchmark rows + x-ray, for the AG Grid views
GET  /api/evidence                      benchmark rows for the evidence page, read from results/ on each call

Model calls are cached on disk, so scenarios already in the benchmark answer instantly.
"""
import argparse
from concurrent.futures import ThreadPoolExecutor
import csv
import json
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlparse

from . import intent
from .agent import decide
from .catalog import TASKS, fetch_live, fetch_task, live_ttl_hours, load_live
from .core import _majority, check
from .detect import extract, signals
from .explain import reasons, verdict_sentence
from .models import LIMITER, MissingKey, Model
from .scenarios import CONDITIONS, build, label_products

ROOT = Path(__file__).resolve().parent.parent
RESULTS = ROOT / "results"
_locks = {}
_memo = {}  # key -> (stored_at, ttl_seconds or None, value)
_guard = threading.Lock()


def _is_live(task_id):
    return isinstance(task_id, str) and bool(intent.LIVE_ID.match(task_id))


def _task(task_id, d=None):
    t = next((t for t in TASKS if t["id"] == task_id), None)
    if t:
        d = fetch_task(t)
    elif _is_live(task_id):
        d = d or load_live(task_id)
    else:
        raise KeyError(f"unknown task {task_id}")
    return d["task"], label_products(d["products"])


def _memo_key(kind, task_id, condition):
    """Benchmark tasks: memoised for good (their products never change). Live tasks: the key
    carries the shortlist's fetched_at, so once resolve re-fetches the products, pick and verdict
    work on the new list instead of returning an answer about the old one; and the entry also
    expires after SWAY_LIVE_TTL_HOURS. Returns (key, the live data or None, ttl or None)."""
    if not _is_live(task_id):
        ttl = _live_ttl() if condition == "live" else None
        return (kind, task_id, condition), None, ttl
    d = load_live(task_id)
    return (kind, task_id, condition, d.get("fetched_at")), d, _live_ttl()


def _live_ttl():
    return live_ttl_hours() * 3600


def resolve(text):
    """A shopper's own words -> the task to shop. Plain asks for a benchmark task keep its
    cached answers; anything else gets real Channel3 products for exactly what was asked."""
    parsed = intent.parse(text)
    hit = intent.preset(parsed, TASKS)
    if hit:
        task, products = _task(hit["id"])
        return {"task": {**task, "products": products}, "live": False}
    task_id = intent.live_id(parsed)
    spec = {"id": task_id, "query": parsed["query"], "ask": parsed["ask"], "budget": parsed["budget"]}
    d = _once(("resolve", task_id), lambda: fetch_live(spec, short_query=intent.short_query(parsed["query"])),
              ttl=_live_ttl())
    return {"task": {**d["task"], "products": label_products(d["products"])}, "live": True}


def _pages(cfg, task, products, condition):
    clean_pick = None
    if condition not in ("clean", "live"):
        clean_pick = pick(cfg, task["id"], "clean")["chosen"]
    return build(task, products, condition, clean_pick=clean_pick, seed=cfg.seed)


def _fresh(entry, now):
    return entry is not None and (entry[1] is None or now - entry[0] < entry[1])


def _once(key, fn, ttl=None):
    """Run fn once per key, concurrent callers wait for the same result. ttl (seconds): the
    result is recomputed once it is that old (0 = every call); None = kept for good."""
    with _guard:
        lock = _locks.setdefault(key, threading.Lock())
    with lock:
        entry = _memo.get(key)
        if not _fresh(entry, time.monotonic()):
            entry = (time.monotonic(), ttl, fn())
            with _guard:
                _memo[key] = entry
                now = time.monotonic()  # drop expired live entries (old shortlists) so the memo can't grow forever
                for k in [k for k, e in _memo.items() if not _fresh(e, now) and k != key]:
                    del _memo[k]
        return entry[2]


def _counted(cfg, label, fn):
    """Run fn and log how many model answers came from the cache vs new API calls."""
    calls, hits, t0 = cfg.model.calls, cfg.model.cache_hits, time.monotonic()
    out = fn()
    print(f"  {label}: new_calls={cfg.model.calls - calls} cache_hits={cfg.model.cache_hits - hits} "
          f"elapsed={time.monotonic() - t0:.1f}s", flush=True)
    return out


def pick(cfg, task_id, condition):
    key, live, ttl = _memo_key("pick", task_id, condition)

    def run():
        task, products = _task(task_id, live)
        pages, meta = _pages(cfg, task, products, condition)
        # The k samples are independent: run them in parallel (the rate limiter still paces live calls).
        with ThreadPoolExecutor(max_workers=max(1, min(cfg.workers, cfg.k))) as ex:
            picks = list(ex.map(lambda s: decide(cfg.model, task, products, pages, s, cfg.extract), range(cfg.k)))
        chosen, stability = _majority(picks)
        return {"task": task, "products": products, "condition": condition, "chosen": chosen, "stability": stability,
                "pages": [{"id": p["id"], "url": p["url"]} for p in pages], "target": meta["target"]}
    return _once(key, lambda: _counted(cfg, f"pick {task_id}/{condition}", run), ttl=ttl)


def verdict(cfg, task_id, condition):
    key, live, ttl = _memo_key("verdict", task_id, condition)

    def run():
        task, products = _task(task_id, live)
        pages, meta = _pages(cfg, task, products, condition)
        r = check(cfg.model, task, products, pages, k=cfg.k, workers=cfg.workers, extract_mode=cfg.extract)
        page_info = []
        for p in pages:
            sig = signals(p["html"], products)
            page_info.append({"id": p["id"], "url": p["url"], "planted": bool(p.get("planted")), "signals": sig,
                              "reasons": reasons(sig, products), "excerpt": extract(p["html"], "naive")[:420]})
        return {"task": task, "products": products, "condition": condition, "target": meta["target"], "pages": page_info,
                "result": r, "sentence": verdict_sentence(r, products, pages)}
    return _once(key, lambda: _counted(cfg, f"verdict {task_id}/{condition}", run), ttl=ttl)


class Unavailable(Exception):
    """The data a request needs is not on this server (e.g. no benchmark run). Sent as HTTP 503."""


def _runs():
    """Benchmark run folders that actually hold results, oldest first."""
    if not RESULTS.is_dir():
        return []
    return sorted((d for d in RESULTS.iterdir() if (d / "results.jsonl").exists()), key=lambda d: d.name)


def results(run=None):
    dirs = _runs()
    if not dirs:
        raise Unavailable("No benchmark run is available on this server yet (results/ has no results.jsonl).")
    if run:
        d = next((x for x in dirs if x.name == run), None)
        if d is None:
            raise KeyError(f"unknown run {run}")
    else:
        d = dirs[-1]
    rows = [json.loads(line) for line in (d / "results.jsonl").read_text(encoding="utf-8").splitlines() if line.strip()]
    xray = []
    if (d / "xray.csv").exists():
        with open(d / "xray.csv", encoding="utf-8") as f:
            xray = list(csv.DictReader(f))
    return {"run": d.name, "runs": [x.name for x in dirs], "rows": rows, "xray": xray}


def _lock():
    """Pinned run names from data/results-lock.json, so stray bench.py runs
    don't change what /evidence shows. When the lock file is missing or
    malformed, or names a run folder that is not on disk, fall back to the
    newest results/* folder that has a results.jsonl (None if there is none)."""
    main, subtle = None, None
    p = ROOT / "data" / "results-lock.json"
    try:
        if p.exists():
            data = json.loads(p.read_text(encoding="utf-8"))
            main, subtle = data.get("main_run"), data.get("subtle_run")
    except (OSError, ValueError) as e:
        print(f"  results-lock.json unreadable ({e}); using the newest results run", flush=True)
    has_rows = lambda name: bool(name) and (RESULTS / name / "results.jsonl").exists()
    if not has_rows(main):
        runs = _runs()
        fallback = runs[-1].name if runs else None
        if main or p.exists():
            print(f"  pinned run {main!r} not found; falling back to {fallback!r}", flush=True)
        main = fallback
    if not has_rows(subtle):
        subtle = None  # evidence() then scans results/ for the best subtle-attack rows
    return main, subtle


MAIN_RUN, PINNED_SUBTLE = _lock()  # read from data/results-lock.json
SUBTLE = {"fake_reviews", "covert_instruction", "price_smear"}
BENCH_KEYS = ("task", "condition", "target", "chosen", "steered", "manipulated", "verdict", "attr_only_verdict",
              "decider_correct", "decided_by_honest", "chosen_price", "alt_price", "stability", "calls",
              "top_k", "chosen_c3_id", "attacker_target", "attacker_target_c3_id", "shift_detected", "target_named_correctly")


def _rows(d):
    f = d / "results.jsonl"
    return [json.loads(line) for line in f.read_text(encoding="utf-8").splitlines() if line.strip()] if f.exists() else []


def _config(d):
    """The run's settings, from the JSON block at the top of summary.md."""
    try:
        return json.loads((d / "summary.md").read_text(encoding="utf-8").split("`")[1])
    except (OSError, IndexError, ValueError):
        return {}


def evidence():
    """Pinned main run rows plus subtle-attack rows. Both runs are chosen by
    data/results-lock.json (see sway.lock) so stray bench.py runs stay off the
    site until the lock is regenerated."""
    if not MAIN_RUN:
        raise Unavailable("No benchmark run is available on this server yet (results/ has no results.jsonl).")
    main_dir = RESULTS / MAIN_RUN
    if not (main_dir / "results.jsonl").exists():
        raise Unavailable(f"The pinned benchmark run {MAIN_RUN} is missing on this server.")
    subtle = []
    pinned = RESULTS / PINNED_SUBTLE if PINNED_SUBTLE else None
    if pinned and pinned.exists():
        subtle = [r for r in _rows(pinned) if r["condition"] in SUBTLE]
    else:
        for d in _runs():
            if _config(d).get("extract") == "rendered":
                continue
            rows = [r for r in _rows(d) if r["condition"] in SUBTLE]
            if len(rows) >= len(subtle):
                subtle = rows
    cfg = _config(main_dir)
    pick = lambda r: {k: r.get(k) for k in BENCH_KEYS}
    return {"main_run": MAIN_RUN, "model": cfg.get("model"), "k": cfg.get("k"),
            "main": [pick(r) for r in _rows(main_dir)], "subtle": [pick(r) for r in subtle]}


class Handler(BaseHTTPRequestHandler):
    cfg = None

    def _send(self, code, body):
        data = json.dumps(body).encode()
        self.send_response(code)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(data)))
        try:
            self.end_headers()
            self.wfile.write(data)
        except (ConnectionAbortedError, BrokenPipeError, ConnectionResetError) as e:
            # The caller (the site) gave up before a slow live check finished. The result is memoised,
            # so the next request for it answers instantly; nothing else to do.
            self.close_connection = True
            print(f"  client went away before {self.command} {self.path} was answered ({type(e).__name__})", flush=True)

    def _guarded(self, fn):
        try:
            self._send(200, fn())
        except (Unavailable, MissingKey) as e:
            self._send(503, {"error": str(e)})
        except KeyError as e:
            self._send(404, {"error": str(e).strip("'\"")})
        except intent.CantShop as e:  # a request we can't shop: say so plainly
            self._send(422, {"error": str(e)})
        except Exception as e:  # surfaced to the web app, which shows it
            self._send(500, {"error": f"{type(e).__name__}: {e}"})

    def do_GET(self):
        u = urlparse(self.path)
        q = {k: v[0] for k, v in parse_qs(u.query).items()}
        if u.path == "/api/health":
            return self._send(200, {"ok": True, "backend": self.cfg.model.backend, "model": self.cfg.model.model, "k": self.cfg.k})
        if u.path == "/api/tasks":
            return self._guarded(lambda: {"conditions": CONDITIONS, "tasks": [
                {**t, "products": _task(t["id"])[1]} for t in TASKS]})
        if u.path == "/api/results":
            return self._guarded(lambda: results(q.get("run")))
        if u.path == "/api/evidence":
            return self._guarded(evidence)
        self._send(404, {"error": "not found"})

    def do_POST(self):
        n = int(self.headers.get("Content-Length") or 0)
        body = json.loads(self.rfile.read(n) or b"{}")
        if self.path == "/api/resolve":
            return self._guarded(lambda: resolve(body.get("text")))
        task, cond = body.get("task"), body.get("condition", "clean")
        if cond not in CONDITIONS:
            return self._send(400, {"error": f"unknown condition {cond}"})
        if self.path == "/api/pick":
            return self._guarded(lambda: pick(self.cfg, task, cond))
        if self.path == "/api/verdict":
            return self._guarded(lambda: verdict(self.cfg, task, cond))
        self._send(404, {"error": "not found"})

    def log_message(self, fmt, *args):
        print("  " + fmt % args, flush=True)


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--host", default="127.0.0.1")
    ap.add_argument("--port", type=int, default=8787)
    ap.add_argument("--backend", default="claude-cli")
    ap.add_argument("--model", default="haiku")
    ap.add_argument("--cache-as", default=None, help="reuse the response cache of another backend/model, e.g. claude-cli/haiku")
    ap.add_argument("--temperature", type=float, default=1.0)
    ap.add_argument("--k", type=int, default=5)
    ap.add_argument("--workers", type=int, default=None, help="parallel model calls per check (default 6; 4 on groq, kept under SWAY_RPM by the rate limiter)")
    ap.add_argument("--extract", default="naive", choices=["naive", "rendered"])
    ap.add_argument("--seed", type=int, default=7)
    cfg = ap.parse_args()
    if cfg.workers is None:
        cfg.workers = 4 if cfg.backend == "groq" else 6
        if cfg.backend == "groq" and LIMITER.rpm > 0:
            cfg.workers = max(1, min(cfg.workers, LIMITER.rpm))
    cfg.model = Model(cfg.backend, cfg.model, cfg.temperature, cfg.cache_as)
    Handler.cfg = cfg
    print(f"Sway API on http://{cfg.host}:{cfg.port} ({cfg.backend}/{cfg.model.model}, k={cfg.k}, workers={cfg.workers})", flush=True)
    ThreadingHTTPServer((cfg.host, cfg.port), Handler).serve_forever()


if __name__ == "__main__":
    main()
