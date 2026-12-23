#!/usr/bin/env python3
"""Barcode Labeller: Flask app that prints barcode labels on the DYMO MobileLabeler over Bluetooth.

No login on the web UI. No database: the selected printer and the API key live in data/state.json,
and the running log of print jobs is kept in memory only.

Pages:  / (Print, redirects to /discover until a printer is selected), /dashboard, /discover, /api, /logs
API:    GET /api/health, GET /api/status, POST /api/print   (status and print need the API key)
"""
import base64
import datetime
import io
import math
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
TEMPLATES = dl.TEMPLATES
TEMPLATE_LABELS = {"barcode": "Barcode", "bold-text": "Bold text", "bold-text-caption": "Bold text + caption",
                   "asset-tag": "Asset tag"}
TEMPLATE_ALIASES = {
    "barcode": "barcode", "barcode-only": "barcode", "barcode-caption": "barcode", "default": "barcode",
    "bold-text": "bold-text", "bold-text-only": "bold-text", "bold": "bold-text", "text": "bold-text",
    "text-only": "bold-text", "bold-text-caption": "bold-text-caption", "bold-caption": "bold-text-caption",
    "title-caption": "bold-text-caption", "asset-tag": "asset-tag", "asset": "asset-tag", "asset-label": "asset-tag",
}
MAX_TEXT = 120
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


def _s(v) -> str:
    return "" if v is None else str(v).strip()


def _first(src, *keys) -> str:
    for k in keys:
        v = _s(src.get(k))
        if v:
            return v
    return ""


def parse_template(src) -> str:
    raw = _first(src, "template", "label_template")
    if not raw:
        return "barcode"
    key = raw.lower().replace("_", "-").replace(" ", "-")
    while "--" in key:
        key = key.replace("--", "-")
    if key not in TEMPLATE_ALIASES:
        raise BadInput("template must be one of " + ", ".join(TEMPLATES) + ".")
    return TEMPLATE_ALIASES[key]


def parse_job(src) -> dict:
    template = parse_template(src)
    if template != "barcode":
        return parse_template_job(src, template)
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
        "template": "barcode",
    }


def parse_template_job(src, template: str) -> dict:
    """Parse a job for bold-text, bold-text-caption or asset-tag."""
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
    quiet_key = next((k for k in ("quiet_mm", "margin_mm", "margins", "margin") if src.get(k) not in (None, "")), "quiet_mm")
    len_key = next((k for k in ("length_mm", "length") if src.get(k) not in (None, "")), "length_mm")

    code = _first(src, "code", "value", "data", "barcode")
    line1 = line2 = ""
    if template == "bold-text":
        line1 = _first(src, "text", "maintext", "title", "line1", "data", "value", "code", "caption")
        if not line1:
            raise BadInput("Enter the text to print.")
    elif template == "bold-text-caption":
        line1 = _first(src, "text", "maintext", "title", "line1", "data", "value", "code")
        line2 = _first(src, "caption", "line2", "subtitle", "subcaption")
        if not line1 and line2:
            line1, line2 = line2, ""
        if not line1:
            raise BadInput("Enter the bold text (line 1).")
    else:  # asset-tag
        if not code:
            raise BadInput("Enter a barcode value.")
        line1 = _first(src, "title", "line1", "caption", "text")
        line2 = _first(src, "line2", "subtitle", "subcaption", "detail")
        if not line1 and line2:
            line1, line2 = line2, ""
        if not line1:
            line1 = code            # no text given: one bold line with the barcode value
        elif not line2 and line1 != code:
            line2 = code            # title given, no line 2: show the barcode value underneath
        if line2 == line1:
            line2 = ""
    if code and len(code) > 80:
        raise BadInput("Barcode value is too long (max 80 characters).")
    for t in (line1, line2):
        if len(t) > MAX_TEXT:
            raise BadInput(f"Text is too long (max {MAX_TEXT} characters per line).")
    return {
        "template": template,
        "code": code if template == "asset-tag" else line1,
        "barcode": code,
        "width_mm": width,
        "type": btype,
        "text": None,
        "no_text": False,
        "line1": line1,
        "line2": line2,
        "quiet_mm": _num(src, quiet_key, DEFAULTS["quiet_mm"], 1.0, 20.0),
        "module_mm": _num(src, "module_mm", DEFAULTS["module_mm"], 0.1, 1.0),
        "length_mm": _num(src, len_key, None, 5.0, 300.0),
        "dry_run": _bool(src.get("dry_run", False)),
    }


def render(job: dict):
    template = job.get("template", "barcode")
    try:
        if template == "bold-text":
            label = dl.render_bold_text(job["line1"], job["width_mm"], job["length_mm"], quiet_mm=job["quiet_mm"])
        elif template == "bold-text-caption":
            label = dl.render_bold_text_caption(job["line1"], job["line2"], job["width_mm"], job["length_mm"],
                                                quiet_mm=job["quiet_mm"])
        elif template == "asset-tag":
            label = dl.render_asset_tag(job["barcode"], job["type"], job["line1"], job["line2"], job["width_mm"],
                                        job["length_mm"], quiet_mm=job["quiet_mm"], module_mm=job["module_mm"])
        else:
            label = dl.render_label(job["code"], job["type"], job["width_mm"], job["length_mm"],
                                job["text"], not job["no_text"],
                                quiet_mm=job["quiet_mm"], module_mm=job["module_mm"])
    except BadInput:
        raise
    except Exception as exc:  # python-barcode raises on invalid characters / wrong length
        raise BadInput(f"Cannot make a {job['type']} barcode from '{job['code']}': {exc}")
    lines = label.size[1]
    info = {
        "template": template,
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


def parse_template_safe(v) -> str:
    try:
        return parse_template({"template": v})
    except BadInput:
        return "barcode"


def form_values(src=None) -> dict:
    src = src or {}
    g = lambda k, d="": src.get(k, d) if hasattr(src, "get") else d
    return {
        "code": g("code"),
        "width_mm": int(g("width_mm") or 24) if str(g("width_mm") or "24").isdigit() else 24,
        "type": g("type") or "code128",
        "text": g("text") or (g("maintext") if parse_template_safe(g("template")) in ("bold-text", "bold-text-caption") else ""),
        "template": parse_template_safe(g("template")),
        "caption": g("caption"),
        "title": g("title"),
        "line2": g("line2"),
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
    return {"nav_printer": state.printer(), "widths": WIDTHS, "types": TYPES, "templates": TEMPLATES, "template_labels": TEMPLATE_LABELS, "app_meta": APP_META}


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
            what = ctx['form']['code'] or job.get("line1", "")
            tpl = "" if job.get("template", "barcode") == "barcode" else f" ({TEMPLATE_LABELS[job['template']]})"
            msg = f"Printed {what}{tpl}: {inf['length_mm']} mm long on {inf['width_mm']} mm tape."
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
    resp.headers["X-Label-Template"] = info["template"]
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


# --- Dashboard ----------------------------------------------------------------
DASH_RANGES = (("24h", "24h"), ("7d", "7d"), ("30d", "30d"), ("all", "All"))
DASH_RANGE_TEXT = {"24h": "last 24 hours, hourly", "7d": "last 7 days, daily",
                   "30d": "last 30 days, daily", "all": "all time"}
TEMPLATE_ORDER = ("barcode", "bold-text", "bold-text-caption", "asset-tag")


def _dash_time(e):
    try:
        return datetime.datetime.strptime(str(e.get("time", ""))[:19], "%Y-%m-%d %H:%M:%S")
    except ValueError:
        return None


def _dash_len(e) -> float:
    try:
        return float(e.get("length_mm") or 0)
    except (TypeError, ValueError):
        return 0.0


def _dash_width(e):
    try:
        return int(float(e.get("width_mm")))
    except (TypeError, ValueError):
        return None


def _dash_template(e) -> str:
    raw = str(e.get("template") or "barcode").strip().lower().replace("_", "-").replace(" ", "-")
    return TEMPLATE_ALIASES.get(raw, raw) or "barcode"


def _dash_completed(e) -> bool:
    return bool(e.get("ok")) and not bool(e.get("dry_run"))


def _fmt_mm(mm: float) -> str:
    return f"{mm:,.0f} mm" if abs(mm - round(mm)) < 0.05 else f"{mm:,.1f} mm"


def _axis_max(v: float, integer: bool) -> float:
    """Round the top of the y axis up so the 4 grid steps are tidy numbers."""
    if v <= 0:
        return 4.0 if integer else 10.0
    raw = v / 4.0
    if integer:
        step = max(1, math.ceil(raw))
    else:
        mag = 10 ** math.floor(math.log10(raw)) if raw > 0 else 1
        step = mag * 10
        for m in (1, 2, 2.5, 5, 10):
            if m * mag >= raw:
                step = m * mag
                break
    return step * 4


def _dash_series(done: list, rng: str, now: datetime.datetime) -> dict:
    """Bucket completed prints (time, length) for the chosen range, zero-filling empty buckets."""
    hourly = rng == "24h"
    today = now.date()
    if hourly:
        end = now.replace(minute=0, second=0, microsecond=0)
        cutoff = now - datetime.timedelta(hours=24)
        first = cutoff.replace(minute=0, second=0, microsecond=0)
        n_hours = int((end - first).total_seconds() // 3600) + 1
        keys = [first + datetime.timedelta(hours=i) for i in range(n_hours)]
        bucket_of = lambda t: t.replace(minute=0, second=0, microsecond=0)
    else:
        if rng == "7d":
            start = today - datetime.timedelta(days=6)
        elif rng == "30d":
            start = today - datetime.timedelta(days=29)
        else:
            stamps = [t.date() for t, _ in done]
            start = min(stamps) if stamps else today
            start = max(start, today - datetime.timedelta(days=365))
        keys = [start + datetime.timedelta(days=i) for i in range((today - start).days + 1)]
        cutoff = None
        bucket_of = lambda t: t.date()
    counts = {k: 0 for k in keys}
    lengths = {k: 0.0 for k in keys}
    in_range = 0
    for t, ln in done:
        if hourly and t < cutoff:
            continue
        k = bucket_of(t)
        if k in counts:
            counts[k] += 1
            lengths[k] += ln
            in_range += 1
    if hourly:
        labels = [k.strftime("%H:%M") for k in keys]
        titles = [k.strftime("%a %d %b %H:%M") + "\u2013" + (k + datetime.timedelta(hours=1)).strftime("%H:%M") for k in keys]
    else:
        labels = [k.strftime("%d %b") for k in keys]
        titles = [k.strftime("%a %d %b %Y") for k in keys]
    return {"labels": labels, "titles": titles,
            "prints": [counts[k] for k in keys],
            "length": [round(lengths[k], 1) for k in keys],
            "in_range": in_range,
            "bucket": "hour" if hourly else "day"}


def _dash_chart(labels, titles, values, kind: str) -> dict:
    """Pre-compute SVG geometry (viewBox 0 0 640 260) so the chart renders without any JS library."""
    W, H, L, R, T, B = 640, 260, 58, 22, 14, 40
    iw, ih = W - L - R, H - T - B
    integer = kind == "bars"
    ymax = _axis_max(max(values) if values else 0, integer)
    n = max(1, len(values))
    base = T + ih

    def y(v):
        return round(base - (v / ymax) * ih, 1)

    grid = []
    for g in range(5):
        v = ymax * g / 4
        grid.append({"y": y(v), "label": f"{v:,.0f}" if (integer or abs(v - round(v)) < 0.01) else f"{v:,.1f}"})
    tick_at = 1 if n <= 8 else math.ceil(n / (8 if n <= 31 else 10))
    slot = iw / n
    bars, pts, ticks = [], [], []
    tick_idx = [i for i in range(n) if i % tick_at == 0]
    if tick_idx[-1] != n - 1:
        if (n - 1) - tick_idx[-1] < tick_at * 0.6:
            tick_idx[-1] = n - 1
        else:
            tick_idx.append(n - 1)
    for i, v in enumerate(values):
        cx = round(L + slot * (i + 0.5), 1) if kind == "bars" else round(L + (iw / 2 if n == 1 else i * iw / (n - 1)), 1)
        if kind == "bars":
            bw = round(max(2.0, min(30.0, slot * 0.62)), 1)
            top = y(v)
            bars.append({"x": round(cx - bw / 2, 1), "y": top, "w": bw, "h": round(base - top, 1),
                         "v": v, "title": f"{titles[i]}: {v} print{'' if v == 1 else 's'}"})
        else:
            pts.append({"x": cx, "y": y(v), "v": v, "title": f"{titles[i]}: {_fmt_mm(v)}"})
        if i in tick_idx:
            ticks.append({"x": cx, "label": labels[i]})
    line = " ".join(f"{p['x']},{p['y']}" for p in pts)
    area = ""
    if pts:
        area = f"M{pts[0]['x']},{base} " + " ".join(f"L{p['x']},{p['y']}" for p in pts) + f" L{pts[-1]['x']},{base} Z"
    return {"w": W, "h": H, "left": L, "right": W - R, "base": base, "grid": grid, "ticks": ticks,
            "bars": bars, "points": pts, "line": line, "area": area, "kind": kind}


def dashboard_stats(entries: list, rng: str, now: datetime.datetime | None = None) -> dict:
    now = now or datetime.datetime.now()
    if rng not in dict(DASH_RANGES):
        rng = "7d"
    done, dry, errors = [], 0, 0
    for e in entries:
        if not isinstance(e, dict):
            continue
        if not e.get("ok"):
            errors += 1
        elif e.get("dry_run"):
            dry += 1
        else:
            done.append(e)
    total = len(done)
    total_len = sum(_dash_len(e) for e in done)
    widths = []
    for w in WIDTHS:
        rows = [e for e in done if _dash_width(e) == w]
        wl = sum(_dash_len(e) for e in rows)
        widths.append({"width": w, "count": len(rows), "length": wl, "length_text": _fmt_mm(wl)})
    other_w = sum(1 for e in done if _dash_width(e) not in WIDTHS)
    tpls = []
    for t in TEMPLATE_ORDER:
        rows = [e for e in done if _dash_template(e) == t]
        tl = sum(_dash_len(e) for e in rows)
        tpls.append({"key": t, "label": TEMPLATE_LABELS.get(t, t), "count": len(rows),
                     "share": round(100 * len(rows) / total) if total else 0,
                     "length_text": _fmt_mm(tl)})
    other_t = sum(1 for e in done if _dash_template(e) not in TEMPLATE_ORDER)
    timed = [(t, _dash_len(e)) for e in done for t in [_dash_time(e)] if t is not None]
    series = _dash_series(timed, rng, now)
    if rng == "all":
        series_text = "all time, daily"
        if series["labels"] and len(series["labels"]) >= 366:
            series_text = "last 12 months, daily"
    else:
        series_text = DASH_RANGE_TEXT[rng]
    excluded = []
    if dry:
        excluded.append(f"{dry} dry run{'' if dry == 1 else 's'}")
    if errors:
        excluded.append(f"{errors} error{'' if errors == 1 else 's'}")
    return {
        "range": rng, "ranges": DASH_RANGES, "range_text": series_text,
        "total": total, "logged": len(entries),
        "total_length": total_len,
        "total_length_m": total_len >= 1000,
        "total_length_text": _fmt_mm(total_len),
        "avg_length": (total_len / total) if total else None,
        "widths": widths, "other_widths": other_w,
        "templates": tpls, "other_templates": other_t,
        "excluded": " / ".join(excluded),
        "series": series,
        "chart_prints": _dash_chart(series["labels"], series["titles"], series["prints"], "bars"),
        "chart_length": _dash_chart(series["labels"], series["titles"], series["length"], "line"),
        "keep": runlog.KEEP,
    }


@app.route("/dashboard")
def dashboard():
    stats = dashboard_stats(runlog.recent(), request.args.get("range", "7d"))
    return render_template("dashboard.html", page="dashboard", d=stats)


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
    out = dict(ok=True, dry_run=job["dry_run"], code=job["code"], type=job["type"],
               caption=None if job["no_text"] else (job["text"] or job["code"]),
               label=info, printer=reply)
    if job.get("template", "barcode") != "barcode":
        out.update(template=job["template"], line1=job["line1"], line2=job["line2"] or None)
        if job["template"] != "asset-tag":
            out["caption"] = job["line2"] or None
    return jsonify(**out)


if __name__ == "__main__":
    # Bind to localhost by default; override with BIND env var.
    address = os.environ.get("BIND", "127.0.0.1")
    port = int(os.environ.get("PORT", 8096))
    print(f"Serving on {address}:{port}")
    app.run(host=address, port=port, threaded=True)
