"""Running log of print jobs, persisted to data/print-log.jsonl (last 500 jobs).

Only print jobs go in here: labels printed from the web UI and barcodes sent to the API to print.
Previews, Bluetooth scans and status checks are not logged.
"""
import datetime
import itertools
import json
import os
from pathlib import Path
import queue
import threading

KEEP = 500
DATA_DIR = Path(os.environ.get("DATA_DIR", Path(__file__).parent / "data"))
LOG_PATH = DATA_DIR / "print-log.jsonl"

entries: list[dict] = []      # newest first
subs: list[queue.Queue] = []
lock = threading.Lock()
_line_count = 0


def _load() -> int:
    global _line_count
    if not LOG_PATH.exists():
        return 0
    loaded: list[dict] = []
    max_id = 0
    try:
        with LOG_PATH.open("r", encoding="utf-8") as f:
            for line in f:
                line = line.strip()
                if not line:
                    continue
                try:
                    e = json.loads(line)
                except json.JSONDecodeError:
                    continue
                if isinstance(e, dict):
                    loaded.append(e)
                    eid = e.get("id")
                    if isinstance(eid, int) and eid > max_id:
                        max_id = eid
    except OSError:
        return 0
    _line_count = len(loaded)
    if len(loaded) > KEEP:
        loaded = loaded[-KEEP:]
    entries[:] = list(reversed(loaded))
    return max_id


ids = itertools.count(_load() + 1)


def _rewrite_locked() -> None:
    global _line_count
    DATA_DIR.mkdir(parents=True, exist_ok=True)
    tmp = LOG_PATH.with_suffix(".jsonl.tmp")
    ordered = list(reversed(entries))
    with tmp.open("w", encoding="utf-8") as f:
        for item in ordered:
            f.write(json.dumps(item) + "\n")
    os.replace(tmp, LOG_PATH)
    _line_count = len(ordered)


def _append_locked(payload: str) -> None:
    global _line_count
    try:
        DATA_DIR.mkdir(parents=True, exist_ok=True)
        with LOG_PATH.open("a", encoding="utf-8") as f:
            f.write(payload + "\n")
        _line_count += 1
        if _line_count > KEEP + 100:
            _rewrite_locked()
    except OSError:
        pass


def add(source: str, job: dict, ok: bool, result: str, ms: int | None) -> dict:
    with lock:
        e = {
            "id": next(ids),
            "time": datetime.datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
            "source": source,
            "code": job.get("code", ""),
            "type": job.get("type", ""),
            "template": job.get("template") or "barcode",
            "width_mm": job.get("width_mm"),
            "length_mm": job.get("length_mm"),
            "dry_run": bool(job.get("dry_run")),
            "ok": ok,
            "result": result,
            "ms": ms,
        }
        payload = json.dumps(e)
        entries.insert(0, e)
        del entries[KEEP:]
        _append_locked(payload)
        for q in subs:
            q.put(payload)
    return e


def recent(limit: int = KEEP) -> list[dict]:
    with lock:
        return [dict(e) for e in entries[:limit]]


def clear() -> int:
    global _line_count
    with lock:
        n = len(entries)
        entries.clear()
        _line_count = 0
        try:
            if LOG_PATH.exists():
                LOG_PATH.unlink()
        except OSError:
            pass
    return n


def sse():
    q: queue.Queue = queue.Queue()
    with lock:
        subs.append(q)
    try:
        yield ": connected\n\n"
        while True:
            try:
                yield "data: " + q.get(timeout=2) + "\n\n"
            except queue.Empty:
                yield ": ping\n\n"
    finally:
        with lock:
            subs.remove(q)
