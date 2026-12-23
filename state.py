"""Tiny JSON state file (selected printer + API key). No database.

data/state.json is created on demand with 0600 permissions and is gitignored.
"""
import json
import os
import secrets
import threading

BASE = os.path.dirname(os.path.abspath(__file__))
DATA_DIR = os.environ.get("DATA_DIR", os.path.join(BASE, "data"))
STATE_FILE = os.path.join(DATA_DIR, "state.json")
_lock = threading.RLock()


def load() -> dict:
    with _lock:
        try:
            with open(STATE_FILE, encoding="utf-8") as f:
                data = json.load(f)
            return data if isinstance(data, dict) else {}
        except (OSError, ValueError):
            return {}


def save(data: dict) -> None:
    with _lock:
        os.makedirs(DATA_DIR, mode=0o700, exist_ok=True)
        tmp = STATE_FILE + ".tmp"
        fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            json.dump(data, f, indent=2)
            f.write("\n")
        os.chmod(tmp, 0o600)
        os.replace(tmp, STATE_FILE)


def printer() -> dict | None:
    p = load().get("printer")
    return p if isinstance(p, dict) and p.get("address") else None


def set_printer(p: dict | None) -> None:
    with _lock:
        data = load()
        if p is None:
            data.pop("printer", None)
        else:
            data["printer"] = p
        save(data)


def api_key() -> str | None:
    k = load().get("api_key")
    return k if isinstance(k, str) and k else None


def generate_api_key() -> str:
    with _lock:
        data = load()
        data["api_key"] = secrets.token_urlsafe(32)
        save(data)
        return data["api_key"]


def revoke_api_key() -> None:
    with _lock:
        data = load()
        data.pop("api_key", None)
        save(data)


def check_api_key(candidate: str | None) -> bool:
    key = api_key()
    if not key or not candidate:
        return False
    return secrets.compare_digest(key, candidate)


def ignored() -> list[str]:
    vals = load().get("ignored")
    if not isinstance(vals, list):
        return []
    return sorted({str(a).strip().upper() for a in vals if str(a).strip()})


def ignore_device(address: str) -> None:
    addr = (address or "").strip().upper()
    if not addr:
        return
    with _lock:
        data = load()
        cur = set(ignored())
        cur.add(addr)
        data["ignored"] = sorted(cur)
        save(data)


def unignore_device(address: str) -> None:
    addr = (address or "").strip().upper()
    if not addr:
        return
    with _lock:
        data = load()
        cur = set(ignored())
        cur.discard(addr)
        data["ignored"] = sorted(cur)
        save(data)


def show_all() -> bool:
    return bool(load().get("show_all_devices", False))


def set_show_all(on: bool) -> bool:
    with _lock:
        data = load()
        data["show_all_devices"] = bool(on)
        save(data)
        return data["show_all_devices"]
