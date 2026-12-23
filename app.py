#!/usr/bin/env python3
"""Barcode Labeller: Flask app that prints barcode labels on the DYMO MobileLabeler over Bluetooth.

No login on the web UI. No database: the selected printer and the API key live in data/state.json,
and the running log of print jobs is kept in memory only.

Pages:  / (Print, redirects to /discover until a printer is selected), /discover, /api, /logs
API:    GET /api/health, GET /api/status, POST /api/print   (status and print need the API key)
"""
import base64
import io
import os
import platform
import threading
import time

from flask import (Flask, Response, flash, jsonify, redirect, render_template,
    send_from_directory, request,
                   url_for)

import bluetooth_mgr as bt
import dymo_label as dl
import runlog
import state

app = Flask(__name__)
app.secret_key = os.environ.get("SECRET_KEY") or os.urandom(24)  # only for flash messages
app.config["TEMPLATES_AUTO_RELOAD"] = os.environ.get("AUTO_RELOAD", "1") != "0"


APP_META = {
    "version": os.environ.get("APP_VERSION") or "dev",
    "arch": os.environ.get("BUILD_ARCH") if os.environ.get("BUILD_ARCH") not in (None, "", "unknown") else platform.machine(),
    "build_host": os.environ.get("BUILD_HOST") or "",
    "build_time": os.environ.get("BUILD_TIME") or "",
}

WIDTHS = (24, 19, 12, 9, 6)
TYPES = ("code128", "code39", "ean13", "ean8", "upca", "itf")
DEFAULTS = {"width_mm": 24, "type": "code128", "quiet_mm": 2.0, "module_mm": 0.25}
print_lock = threading.Lock()


class BadInput(ValueError):
    pass


# --- helpers -----------------------------------------------------------------
def _num(src, key, default, lo, hi):
    v = src.get(key, None)
    if v is None or (isinstance(v, str) and v.strip() == ""):
        return default
    try:
        v = float(v)
    except (TypeError, ValueError):
        raise BadInput(f"{key} must be a number.")
    if not (lo <= v <= hi):
        raise BadInput(f"{key} must be between {lo:g} and {hi:g}.")
    return v


def _bool(v) -> bool:
    if isinstance(v, bool):
        return v
    return str(v).strip().lower() in ("1", "true", "yes", "on")


def parse_job(src) -> dict:
    code = src.get("code", src.get("value", ""))
    code = "" if code is None else str(code).strip()
    if not code:
        raise BadInput("Enter a barcode value.")
    if len(code) > 80:
        raise BadInput("Barcode value is too long (max 80 characters).")
    raw_width = src.get("width_mm")
    if raw_width in (None, ""):
        raw_width = src.get("width")
    try:
        width = int(raw_width if raw_width not in (None, "") else DEFAULTS["width_mm"])
    except (TypeError, ValueError):
        raise BadInput("width_mm must be a number.")
    if width not in WIDTHS:
        raise BadInput("width_mm must be one of 24, 19, 12, 9, 6.")
    btype = str(src.get("type") or src.get("barcode_type") or DEFAULTS["type"]).lower()
    if btype not in TYPES:
        raise BadInput("type must be one of " + ", ".join(TYPES) + ".")
    caption = src.get("caption")
    if caption is None or str(caption).strip() == "":
        caption = src.get("text")
    text = None if caption is None or str(caption).strip() == "" else str(caption).strip()[:80]
    no_text = _bool(src.get("no_text", src.get("no_caption", False)))
    quiet_key = next((k for k in ("quiet_mm", "margin_mm", "margins", "margin") if src.get(k) not in (None, "")), "quiet_mm")
    len_key = next((k for k in ("length_mm", "length") if src.get(k) not in (None, "")), "length_mm")
    return {
        "code": code,
        "width_mm": width,
        "type": btype,
        "text": text,
        "no_text": no_text,
        "quiet_mm": _num(src, quiet_key, DEFAULTS["quiet_mm"], 1.0, 20.0),
        "module_mm": _num(src, "module_mm", DEFAULTS["module_mm"], 0.1, 1.0),
        "length_mm": _num(src, len_key, None, 5.0, 300.0),
        "dry_run": _bool(src.get("dry_run", False)),
    }


def render(job: dict):
    try:
        label = dl.render_label(job["code"], job["type"], job["width_mm"], job["length_mm"],
                                job["text"], not job["no_text"],
                                quiet_mm=job["quiet_mm"], module_mm=job["module_mm"])
    except BadInput:
        raise
    except Exception as exc:  # python-barcode raises on invalid characters / wrong length
        raise BadInput(f"Cannot make a {job['type']} barcode from '{job['code']}': {exc}")
    lines = label.size[1]
    info = {
        "width_mm": job["width_mm"],
        "dots_across": label.size[0],
        "lines": lines,
        "length_mm": round(lines / dl.DPI * 25.4, 1),
    }
    return label, info


def png_bytes(label, width_mm: int) -> bytes:
    """Preview PNG rotated so the label reads left to right, scaled 2x (same as print_barcode.py)."""
    lines = label.size[1]
    img = label.rotate(-90, expand=True).resize((lines * 2, dl.TAPES[width_mm][0] * 2))
    buf = io.BytesIO()
    img.save(buf, "PNG")
    return buf.getvalue()


def form_values(src=None) -> dict:
    src = src or {}
    g = lambda k, d="": src.get(k, d) if hasattr(src, "get") else d
    return {
        "code": g("code"),
        "width_mm": int(g("width_mm") or 24) if str(g("width_mm") or "24").isdigit() else 24,
        "type": g("type") or "code128",
        "text": g("text"),
        "no_text": _bool(g("no_text", False)),
        "quiet_mm": g("quiet_mm") or "2.0",
        "module_mm": g("module_mm") or "0.25",
        "length_mm": g("length_mm"),
    }


def do_print(job: dict, source: str):
    """Render, send to the printer (unless dry_run), and add the job to the running log."""
    t0 = time.monotonic()
    label, info = render(job)
    payload = dl.encode(label, job["width_mm"])
    info["payload_bytes"] = len(payload)
    job = dict(job, length_mm=info["length_mm"])
    if job["dry_run"]:
        return info, {"dry_run": True}, label
    printer = state.printer()
    if not printer:
        raise bt.BluetoothError("No printer selected. Use Discover & Pair first.")
    with print_lock:
        reply = dl.send_live(printer["address"], payload)
    return info, reply, label


@app.context_processor
def inject():
    return {"nav_printer": state.printer(), "widths": WIDTHS, "types": TYPES, "app_meta": APP_META}


# --- Print page ---------------------------------------------------------------

@app.route("/favicon.ico")
def favicon_ico():
    return send_from_directory(app.static_folder, "favicon.ico", mimetype="image/x-icon")


@app.route("/apple-touch-icon.png")
def apple_touch_icon():
    return send_from_directory(app.static_folder, "icons/apple-touch-icon.png", mimetype="image/png")


@app.route("/manifest.webmanifest")
def web_manifest():
    return send_from_directory(app.static_folder, "manifest.webmanifest", mimetype="application/manifest+json")


@app.route("/")
@app.route("/print", methods=["GET", "POST"])
def print_page():
    if not state.printer():
        return redirect(url_for("discover"))
    ctx = {"page": "print", "form": form_values(), "preview": None, "result": None, "error": None}
    if request.method == "POST":
        ctx["form"] = form_values(request.form)
        action = request.form.get("action", "preview")
        try:
            job = parse_job(request.form)
            if action == "print":
                t0 = time.monotonic()
                try:
                    info, reply, label = do_print(job, "UI")
                except (dl.PrinterError, bt.BluetoothError) as exc:
                    runlog.add("UI", job, False, str(exc), int(round((time.monotonic() - t0) * 1000)))
                    raise
                runlog.add("UI", dict(job, length_mm=info["length_mm"]), True, "printed",
                           int(round((time.monotonic() - t0) * 1000)))
                ctx["result"] = {"ok": True, "info": info, "reply": reply}
                ctx["preview"] = {"png": base64.b64encode(png_bytes(label, job["width_mm"])).decode(), "info": info}
            else:
                label, info = render(job)
                ctx["preview"] = {"png": base64.b64encode(png_bytes(label, job["width_mm"])).decode(), "info": info}
        except BadInput as exc:
            ctx["error"] = str(exc)
        except (dl.PrinterError, bt.BluetoothError) as exc:
            ctx["error"] = str(exc)
            try:
                label, info = render(parse_job(request.form))
                ctx["preview"] = {"png": base64.b64encode(png_bytes(label, job["width_mm"])).decode(), "info": info}
            except Exception:
                pass
    if request.method == "POST" and request.headers.get("X-Requested-With") == "fetch":
        if ctx["error"]:
            return jsonify(ok=False, message=ctx["error"], category="danger"), 400
        if ctx["result"]:
            inf = ctx["result"]["info"]
            msg = f"Printed {ctx['form']['code']}: {inf['length_mm']} mm long on {inf['width_mm']} mm tape."
            return jsonify(ok=True, message=msg, category="success", info=inf)
        return jsonify(ok=True, message="Preview updated.", category="info")
    ctx["recent"] = runlog.recent(10)
    return render_template("print.html", **ctx)


@app.route("/preview", methods=["GET", "POST"])
def preview():
    """Label preview as PNG (nothing is printed). Dimensions are in the X-Label-* headers."""
    src = request.form if request.method == "POST" else request.args
    try:
        job = parse_job(src)
        label, info = render(job)
    except BadInput as exc:
        return jsonify(ok=False, error=str(exc)), 400
    resp = Response(png_bytes(label, job["width_mm"]), mimetype="image/png")
    resp.headers["X-Label-Length-Mm"] = str(info["length_mm"])
    resp.headers["X-Label-Lines"] = str(info["lines"])
    resp.headers["X-Label-Dots"] = str(info["dots_across"])
    resp.headers["Cache-Control"] = "no-store"
    return resp


# --- Discover & Pair ----------------------------------------------------------
def _annotate_devices(devices: list[dict], show_all: bool) -> tuple[list[dict], int]:
    ign = set(state.ignored())
    out = []
    hidden = 0
    for d in devices:
        item = dict(d)
        is_ign = (item.get("address") or "").upper() in ign
        item["ignored"] = is_ign
        if is_ign and not show_all:
            hidden += 1
            continue
        out.append(item)
    return out, hidden


@app.route("/discover")
def discover():
    devices, error, hidden = [], None, 0
    show_all = state.show_all()
    try:
        raw = bt.list_devices(0)["devices"]
        devices, hidden = _annotate_devices(raw, show_all)
    except bt.BluetoothError as exc:
        error = str(exc)
    return render_template("discover.html", page="discover", devices=devices, error=error,
                           selected=state.printer(), scanned=False,
                           show_all=show_all, hidden_count=hidden)


@app.route("/discover/scan", methods=["POST"])
def discover_scan():
    try:
        seconds = float(request.form.get("seconds", 8))
    except ValueError:
        seconds = 8
    seconds = min(max(seconds, 3), 20)
    show_all = state.show_all()
    devices, error, hidden = [], None, 0
    try:
        raw = bt.list_devices(seconds)["devices"]
        devices, hidden = _annotate_devices(raw, show_all)
    except bt.BluetoothError as exc:
        error = str(exc)
    if request.headers.get("X-Requested-With") == "fetch":
        return jsonify(ok=error is None, error=error, devices=devices,
                       show_all=show_all, hidden_count=hidden)
    return render_template("discover.html", page="discover", devices=devices, error=error,
                           selected=state.printer(), scanned=True,
                           show_all=show_all, hidden_count=hidden)


@app.route("/discover/show-all", methods=["POST"])
def discover_show_all():
    new_val = state.set_show_all(not state.show_all())
    if request.headers.get("X-Requested-With") == "fetch":
        return jsonify(ok=True, show_all=new_val)
    return redirect(url_for("discover"))


@app.route("/discover/ignore", methods=["POST"])
def discover_ignore():
    address = (request.form.get("address") or "").strip().upper()
    name = (request.form.get("name") or address).strip()
    if address:
        state.ignore_device(address)
    if request.headers.get("X-Requested-With") == "fetch":
        return jsonify(ok=True, address=address, ignored=True)
    flash(f"Ignored {name} ({address}).", "info")
    return redirect(url_for("discover"))


@app.route("/discover/unignore", methods=["POST"])
def discover_unignore():
    address = (request.form.get("address") or "").strip().upper()
    name = (request.form.get("name") or address).strip()
    if address:
        state.unignore_device(address)
    if request.headers.get("X-Requested-With") == "fetch":
        return jsonify(ok=True, address=address, ignored=False)
    flash(f"Restored {name} ({address}) to discovery.", "info")
    return redirect(url_for("discover"))


@app.route("/discover/pair", methods=["POST"])
def discover_pair():
    address = (request.form.get("address") or "").strip().upper()
    name = (request.form.get("name") or "").strip()
    try:
        res = bt.pair_and_trust(address)
    except bt.BluetoothError as exc:
        flash(str(exc), "danger")
        return redirect(url_for("discover"))
    state.set_printer({"name": res["name"] or name or address, "address": res["address"],
                       "paired": res["paired"], "trusted": res["trusted"]})
    flash(f"Paired and selected {res['name'] or name or address} ({res['address']}).", "success")
    return redirect(url_for("print_page"))


@app.route("/discover/forget", methods=["POST"])
def discover_forget():
    cur = state.printer()
    if cur and cur.get("address"):
        try:
            bt.unpair_device(cur["address"])
        except bt.BluetoothError as exc:
            flash(str(exc), "danger")
            return redirect(url_for("discover"))
    state.set_printer(None)
    if cur:
        flash(f"Cleared and unpaired {cur.get('name') or cur['address']} ({cur['address']}).", "info")
    else:
        flash("Printer selection cleared.", "info")
    return redirect(url_for("discover"))


@app.route("/discover/unpair", methods=["POST"])
def discover_unpair():
    address = (request.form.get("address") or "").strip().upper()
    name = (request.form.get("name") or address).strip()
    try:
        bt.unpair_device(address)
    except bt.BluetoothError as exc:
        flash(str(exc), "danger")
        return redirect(url_for("discover"))
    cur = state.printer()
    if cur and (cur.get("address") or "").upper() == address:
        state.set_printer(None)
    flash(f"Unpaired {name} ({address}) from Bluetooth.", "info")
    return redirect(url_for("discover"))


@app.route("/printer/status", methods=["POST"])
def printer_status():
    printer = state.printer()
    address = (request.form.get("address") or (printer or {}).get("address") or "").strip()
    if not address:
        return jsonify(ok=False, error="No printer selected."), 400
    try:
        st = dl.check_status(address)
        return jsonify(ok=True, address=address, **st)
    except dl.PrinterError as exc:
        return jsonify(ok=False, address=address, error=str(exc)), 502


# --- API page + key management (web UI, no login) -----------------------------
@app.route("/api", methods=["GET"])
def api_page():
    return render_template("api.html", page="api", key=state.api_key(), host=request.host)


@app.route("/api/key/generate", methods=["POST"])
def api_key_generate():
    state.generate_api_key()
    flash("New API key generated. Copy it into the sending system; any old key no longer works.", "success")
    return redirect(url_for("api_page"))


@app.route("/api/key/revoke", methods=["POST"])
def api_key_revoke():
    state.revoke_api_key()
    flash("API key revoked. The print API now refuses all requests.", "info")
    return redirect(url_for("api_page"))


# --- Running log --------------------------------------------------------------
@app.route("/logs")
def logs():
    return render_template("logs.html", page="logs", entries=runlog.recent(), keep=runlog.KEEP)


@app.route("/logs/clear", methods=["POST"])
def logs_clear():
    runlog.clear()
    return redirect(url_for("logs"))


@app.route("/api/log")
def api_log():
    return jsonify(runlog.recent())


@app.route("/stream")
def stream():
    return Response(runlog.sse(), mimetype="text/event-stream",
                    headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"})


# --- API endpoints ------------------------------------------------------------
def _request_key() -> str | None:
    k = request.headers.get("X-API-Key")
    if k:
        return k.strip()
    auth = request.headers.get("Authorization", "")
    if auth.lower().startswith("bearer "):
        return auth[7:].strip()
    return None


def _need_key():
    if not state.check_api_key(_request_key()):
        return jsonify(ok=False, error="Missing or invalid API key."), 401
    return None


@app.route("/api/health")
def api_health():
    return jsonify(ok=True, app="Barcode Labeller", version=APP_META["version"],
                   arch=APP_META["arch"], build_host=APP_META["build_host"],
                   build_time=APP_META["build_time"],
                   printer_selected=bool(state.printer()),
                   api_key_set=bool(state.api_key()))


@app.route("/api/status")
def api_status():
    denied = _need_key()
    if denied:
        return denied
    printer = state.printer()
    out = {"ok": True, "printer": printer}
    if printer and _bool(request.args.get("check", True)):
        try:
            out["live"] = dict(ok=True, **dl.check_status(printer["address"]))
        except dl.PrinterError as exc:
            out["live"] = {"ok": False, "error": str(exc)}
    out["recent_jobs"] = runlog.recent(10)
    return jsonify(out)


@app.route("/api/print", methods=["POST"])
def api_print():
    denied = _need_key()
    if denied:
        return denied
    t0 = time.monotonic()
    job = {"dry_run": False}
    body = request.get_json(silent=True)
    if not isinstance(body, dict):
        body = request.form.to_dict() if request.form else None
    if not isinstance(body, dict):
        return jsonify(ok=False, error="Send a JSON body, e.g. {\"code\": \"TEST-1234\"}."), 400
    try:
        job = parse_job(body)
        info, reply, _ = do_print(job, "API")
    except BadInput as exc:
        return jsonify(ok=False, error=str(exc)), 400
    except (dl.PrinterError, bt.BluetoothError) as exc:
        if not job["dry_run"]:
            runlog.add("API", job, False, str(exc), int(round((time.monotonic() - t0) * 1000)))
        return jsonify(ok=False, error=str(exc)), 502
    if not job["dry_run"]:
        runlog.add("API", dict(job, length_mm=info["length_mm"]), True, "printed",
                   int(round((time.monotonic() - t0) * 1000)))
    return jsonify(ok=True, dry_run=job["dry_run"], code=job["code"], type=job["type"],
                   caption=None if job["no_text"] else (job["text"] or job["code"]),
                   label=info, printer=reply)


if __name__ == "__main__":
    # Bind to localhost by default; override with BIND env var.
    address = os.environ.get("BIND", "127.0.0.1")
    port = int(os.environ.get("PORT", 8096))
    print(f"Serving on {address}:{port}")
    app.run(host=address, port=port, threaded=True)
