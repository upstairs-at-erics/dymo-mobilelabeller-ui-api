#!/usr/bin/env python3
"""DYMO MobileLabeler label rendering and Bluetooth printing (from ../APIS/dymolabeller/print_barcode.py).

Wire format decoded from the Windows "DYMO MobileLabeler" driver (print-to-file
captures in ./captures/, driver LMMLS.DLL 1.0.0.121):

  01 01 | 02 02 | 03 03 | 05 05 | 04 04     tape id, sent twice:
                                            24mm=01, 19mm=02, 12mm=03, 9mm=05, 6mm=04
  1b 73 xx 00 00 00     ESC 's'  media/label type (24mm label = 03, Address label = 02,
                                 19mm = 05, 12mm = 04, 9mm = 06, 6mm = 07, 24mm landscape = 08)
  1b 6e 01 00           ESC 'n'  1 (copies?)
  1b 6c 24 00 00 00     ESC 'l'  36
  1b 74 1c 00 00 00     ESC 't'  28
  1b 44 01 02 LL LL LL LL WW WW WW WW
                        ESC 'D'  raster header: length in lines (feed direction, LE32),
                                 width in dots across the tape (LE32)
  raster                length x (width/8) bytes, one line = one row across the tape,
                        MSB first, 1 = black, no compression, no per-line command
  1b 45  1b 70 30  1b 51    ESC 'E' end, ESC 'p' '0', ESC 'Q'

  300 dpi. Printable widths: 24mm=224 dots, 19mm=160, 12mm=96, 9mm=80, 6mm=64.

Bluetooth: MLS CmdPort = RFCOMM channel 2 (status), MLS DataPort = channel 3 (print data).
Replies to commands sent on channel 3 come back on channel 2.
"""
import os
import socket
import time
from io import BytesIO

from PIL import Image, ImageDraw, ImageFont

DPI = 300
CMD_CH = 2
DATA_CH = 3

# width-mm: (dots across tape, tape id byte, ESC s media byte)
TAPES = {
    24: (224, 0x01, 0x03),
    19: (160, 0x02, 0x05),
    12: (96, 0x03, 0x04),
    9: (80, 0x05, 0x06),
    6: (64, 0x04, 0x07),
}

BARCODE_TYPES = {
    "code128": "code128",
    "code39": "code39",
    "ean13": "ean13",
    "ean8": "ean8",
    "upca": "upca",
    "itf": "itf",
}


def mm_to_dots(mm: float) -> int:
    return max(0, round(mm / 25.4 * DPI))


def le32(n: int) -> bytes:
    return int(n).to_bytes(4, "little")


def build_header(width_mm: int, lines: int, media: int | None = None) -> bytes:
    dots, tape_id, esc_s = TAPES[width_mm]
    if media is None:
        media = esc_s
    return (
        bytes([tape_id, tape_id])
        + b"\x1bs" + le32(media)
        + b"\x1bn\x01\x00"
        + b"\x1bl" + le32(0x24)
        + b"\x1bt" + le32(0x1C)
        + b"\x1bD\x01\x02" + le32(lines) + le32(dots)
    )


TRAILER = b"\x1bE\x1bp0\x1bQ"


def pack_raster(img: Image.Image) -> bytes:
    """Pack a '1' or 'L' image (width must be a multiple of 8) MSB first, 1 = black."""
    img = img.convert("L")
    w, h = img.size
    if w % 8:
        raise ValueError(f"image width {w} is not a multiple of 8")
    px = img.load()
    out = bytearray()
    for y in range(h):
        for xb in range(0, w, 8):
            b = 0
            for bit in range(8):
                if px[xb + bit, y] < 128:
                    b |= 0x80 >> bit
            out.append(b)
    return bytes(out)


def load_font(size: int):
    for p in (
        "/usr/share/fonts/truetype/dejavu/DejaVuSansMono-Bold.ttf",
        "/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf",
        "/usr/share/fonts/truetype/liberation/LiberationMono-Bold.ttf",
    ):
        if os.path.exists(p):
            return ImageFont.truetype(p, size)
    return ImageFont.load_default()


def make_barcode_image(value: str, btype: str, module_mm: float) -> tuple[Image.Image, str]:
    """Return a tightly cropped horizontal 1-bit barcode image (bars vertical) and text."""
    if btype == "qr":
        try:
            import qrcode
        except ImportError:
            raise ValueError("QR needs the 'qrcode' package in the venv (pip install qrcode)")
        q = qrcode.QRCode(border=1, box_size=1)
        q.add_data(value)
        q.make(fit=True)
        img = q.make_image(fill_color="black", back_color="white").convert("L")
        return img, value

    import barcode
    from barcode.writer import ImageWriter

    cls = barcode.get_barcode_class(BARCODE_TYPES[btype])
    bc = cls(value, writer=ImageWriter())
    buf = BytesIO()
    bc.write(buf, options={
        "module_width": module_mm,
        "module_height": 15.0,
        "quiet_zone": 0.0,
        "write_text": False,
        "dpi": DPI,
    })
    buf.seek(0)
    img = Image.open(buf).convert("L").point(lambda v: 0 if v < 128 else 255)
    # Crop ALL outer whitespace; we add exact quiet-zone padding ourselves
    bbox = img.point(lambda v: 255 - v).getbbox()
    if bbox:
        img = img.crop(bbox)
    text = bc.get_fullcode() if hasattr(bc, "get_fullcode") else value
    return img, text


def render_label(
    value: str,
    btype: str,
    width_mm: int,
    length_mm: float | None,
    text: str | None,
    show_value: bool,
    quiet_mm: float = 2.0,
    module_mm: float = 0.25,
    edge_margin: int = 4,
) -> Image.Image:
    """Compose the label: x = across the tape (dots), y = along the feed (lines).

    By default, auto-sizes label length tightly to the barcode + quiet_mm on each end.
    """
    dots = TAPES[width_mm][0]
    quiet_dots = mm_to_dots(quiet_mm)

    bc_img, auto_text = make_barcode_image(value, btype, module_mm)
    caption = text if text is not None else (auto_text if show_value else None)

    if btype == "qr":
        side = dots - 2 * edge_margin
        q = bc_img.resize((side, side), Image.NEAREST)
        font_size = max(12, min(28, dots // 7))
        font = load_font(font_size) if caption else None
        cap_h = (font_size + 8) if caption else 0
        min_lines = side + cap_h + 2 * quiet_dots
        lines = min_lines if length_mm is None else max(min_lines, mm_to_dots(length_mm))
        label = Image.new("L", (dots, lines), 255)
        y0 = (lines - (side + cap_h)) // 2
        label.paste(q, (edge_margin, y0))
        if caption and font:
            d = ImageDraw.Draw(label)
            tw = d.textlength(caption, font=font)
            d.text(((dots - tw) / 2, y0 + side + 4), caption, fill=0, font=font)
        return label.point(lambda v: 0 if v < 128 else 255)

    # Rotate 90 deg so the barcode's long axis runs along the tape feed (y axis)
    bc_rot = bc_img.rotate(90, expand=True)

    text_band = 0
    font = None
    cap_len = 0
    if caption:
        font_size = max(12, min(36, dots // 5))
        font = load_font(font_size)
        text_band = font_size + 6
        dummy = ImageDraw.Draw(Image.new("L", (1, 1), 255))
        cap_len = int(dummy.textlength(caption, font=font)) + 8

    bar_w = max(8, dots - 2 * edge_margin - text_band)  # bar height across tape
    natural_len = bc_rot.height                          # barcode length along feed

    if length_mm is None:
        content_len = max(natural_len, cap_len)
        lines = max(48, content_len + 2 * quiet_dots)
        target_bar_len = natural_len
    else:
        lines = max(48, mm_to_dots(length_mm))
        avail_len = max(16, lines - 2 * quiet_dots)
        target_bar_len = min(natural_len, avail_len)

    bc_sized = bc_rot.resize((bar_w, target_bar_len), Image.NEAREST).point(lambda v: 0 if v < 128 else 255)
    label = Image.new("L", (dots, lines), 255)

    x = edge_margin
    y = (lines - target_bar_len) // 2
    label.paste(bc_sized, (x, y))

    if caption and font:
        tmp = Image.new("L", (lines, text_band), 255)
        d = ImageDraw.Draw(tmp)
        tw = d.textlength(caption, font=font)
        d.text(((lines - tw) / 2, 2), caption, fill=0, font=font)
        tmp = tmp.rotate(90, expand=True)
        label.paste(tmp, (dots - edge_margin - text_band, 0))

    return label.point(lambda v: 0 if v < 128 else 255)




# --- Label templates -----------------------------------------------------------
# Templates: "barcode" (default, unchanged), "bold-text", "bold-text-caption", "asset-tag".
# The new templates are composed in "reading" orientation (x = along the feed, left to
# right; y = across the tape) and then rotated 90 degrees CCW into printer orientation,
# which the preview turns back with rotate(-90).

TEMPLATES = ("barcode", "bold-text", "bold-text-caption", "asset-tag")

BOLD_FONT_PATHS = (
    "/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf",
    "/usr/share/fonts/truetype/liberation/LiberationSans-Bold.ttf",
    "/usr/share/fonts/truetype/dejavu/DejaVuSansMono-Bold.ttf",
)
REGULAR_FONT_PATHS = (
    "/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf",
    "/usr/share/fonts/truetype/liberation/LiberationSans-Regular.ttf",
    "/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf",
)


def load_text_font(size: int, bold: bool = True):
    for p in (BOLD_FONT_PATHS if bold else REGULAR_FONT_PATHS):
        if os.path.exists(p):
            return ImageFont.truetype(p, max(1, int(size)))
    return load_font(size)


def _ink(font, text: str) -> tuple[int, int, int, int]:
    """Tight ink box (x0, y0, x1, y1) relative to the text origin."""
    if not text:
        return (0, 0, 0, 0)
    x0, y0, x1, y1 = font.getbbox(text)
    return (int(x0), int(y0), int(x1), int(y1))


def _draw_ink(draw, x: float, y: float, text: str, font, box=None) -> None:
    """Draw text so that its ink box top-left lands on (x, y)."""
    if not text:
        return
    b = box or _ink(font, text)
    draw.text((x - b[0], y - b[1]), text, fill=0, font=font)


def _binarize(img: Image.Image) -> Image.Image:
    return img.point(lambda v: 0 if v < 128 else 255)


def _to_printer(reading: Image.Image) -> Image.Image:
    return _binarize(reading.rotate(90, expand=True))


def _fit_size(text: str, max_h: int, max_w: int | None = None, bold: bool = True,
              hi: int = 600, lo: int = 4) -> int:
    """Largest font size whose ink box fits max_h tall (and max_w wide)."""
    best = lo
    while lo <= hi:
        mid = (lo + hi) // 2
        x0, y0, x1, y1 = _ink(load_text_font(mid, bold), text)
        if (y1 - y0) <= max_h and (max_w is None or (x1 - x0) <= max_w):
            best = mid
            lo = mid + 1
        else:
            hi = mid - 1
    return best


def _line(text: str, size: int, bold: bool = True) -> dict:
    font = load_text_font(size, bold)
    x0, y0, x1, y1 = _ink(font, text)
    return {"text": text, "font": font, "box": (x0, y0, x1, y1), "w": x1 - x0, "h": y1 - y0, "size": size}


def _avail_len(length_mm: float | None, quiet_dots: int) -> int | None:
    if length_mm is None:
        return None
    return max(8, mm_to_dots(length_mm) - 2 * quiet_dots)


def _finish(reading: Image.Image, content_w: int, quiet_dots: int, length_mm: float | None) -> Image.Image:
    """Put content on a white reading canvas with quiet_mm at each end, centred."""
    total = content_w + 2 * quiet_dots
    if length_mm is not None:
        total = max(total, mm_to_dots(length_mm))
    total = max(total, 48)
    canvas = Image.new("L", (total, reading.size[1]), 255)
    canvas.paste(reading, ((total - content_w) // 2, 0))
    return _to_printer(canvas)


def render_bold_text(text: str, width_mm: int, length_mm: float | None, quiet_mm: float = 2.0,
                     edge_margin: int = 3) -> Image.Image:
    """One line of bold text, as large as the tape height allows, centred across the tape."""
    dots = TAPES[width_mm][0]
    quiet = mm_to_dots(quiet_mm)
    max_h = dots - 2 * edge_margin
    size = _fit_size(text, max_h, _avail_len(length_mm, quiet), bold=True)
    ln = _line(text, size, True)
    content_w = max(1, ln["w"])
    img = Image.new("L", (content_w, dots), 255)
    _draw_ink(ImageDraw.Draw(img), 0, (dots - ln["h"]) / 2, text, ln["font"], ln["box"])
    return _finish(img, content_w, quiet, length_mm)


def _two_line_sizes(l1: str, l2: str | None, band_h: int, max_w: int | None, ratio: float = 0.62,
                    gap_ratio: float = 0.14):
    """Largest bold line-1 size so line 1 + gap + smaller line 2 fit band_h (and max_w)."""
    best = None
    for s1 in range(600, 3, -1):
        a = _line(l1, s1, True)
        if l2:
            s2 = max(4, round(s1 * ratio))
            b = _line(l2, s2, False)
            gap = max(2, round(s1 * gap_ratio))
            total_h = a["h"] + gap + b["h"]
            total_w = max(a["w"], b["w"])
        else:
            b, gap = None, 0
            total_h, total_w = a["h"], a["w"]
        if total_h <= band_h and (max_w is None or total_w <= max_w):
            best = (a, b, gap, total_h, total_w)
            break
    if best is None:
        a = _line(l1, 4, True)
        b = _line(l2, 4, False) if l2 else None
        best = (a, b, 1 if l2 else 0, a["h"] + (1 + b["h"] if b else 0), max(a["w"], b["w"] if b else 0))
    return best


def _draw_two_lines(draw, a: dict, b: dict | None, gap: int, total_h: int, x_left: float,
                    area_w: float, y_top: float, align: str = "center") -> None:
    y = y_top
    for ln in (a, b):
        if ln is None:
            continue
        if align == "center":
            x = x_left + (area_w - ln["w"]) / 2
        else:
            x = x_left
        _draw_ink(draw, x, y, ln["text"], ln["font"], ln["box"])
        y += ln["h"] + gap


def render_bold_text_caption(title: str, caption: str | None, width_mm: int, length_mm: float | None,
                             quiet_mm: float = 2.0, edge_margin: int = 3) -> Image.Image:
    """Bold title line with a smaller caption underneath, both fitted to the tape height."""
    dots = TAPES[width_mm][0]
    quiet = mm_to_dots(quiet_mm)
    caption = caption or None
    a, b, gap, total_h, total_w = _two_line_sizes(title, caption, dots - 2 * edge_margin,
                                                 _avail_len(length_mm, quiet))
    content_w = max(1, total_w)
    img = Image.new("L", (content_w, dots), 255)
    _draw_two_lines(ImageDraw.Draw(img), a, b, gap, total_h, 0, content_w, (dots - total_h) / 2, "center")
    return _finish(img, content_w, quiet, length_mm)


def _barcode_reading(value: str, btype: str, module_mm: float) -> Image.Image:
    img, _ = make_barcode_image(value, btype, module_mm)
    return _binarize(img)


def _scale_barcode(bc: Image.Image, across: int, along: int | None = None) -> Image.Image:
    """Scale a reading-orientation barcode to 'across' dots tall (bars' height) and optionally
    'along' dots long. NEAREST keeps bars crisp."""
    w = bc.width if along is None else max(8, along)
    return _binarize(bc.resize((w, max(4, across)), Image.NEAREST))


# Share of the tape height given to the barcode in the stacked asset-tag layout.
ASSET_STACK_BAR = {24: 0.56, 19: 0.52}


def render_asset_tag(value: str, btype: str, line1: str, line2: str | None, width_mm: int,
                     length_mm: float | None, quiet_mm: float = 2.0, module_mm: float = 0.25,
                     edge_margin: int = 3) -> Image.Image:
    """Barcode + bold line 1 + smaller line 2.

    24 / 19 mm: stacked (barcode on top, two text lines below).
    12 / 9 / 6 mm: side-by-side (full-height barcode on the left, text stacked on the right).
    """
    dots = TAPES[width_mm][0]
    quiet = mm_to_dots(quiet_mm)
    line2 = line2 or None
    bc = _barcode_reading(value, btype, module_mm)
    avail = _avail_len(length_mm, quiet)

    if width_mm in ASSET_STACK_BAR:
        inner = dots - 2 * edge_margin
        gap_bt = max(4, round(dots * 0.035))
        bar_h = round(inner * ASSET_STACK_BAR[width_mm])
        text_band = inner - bar_h - gap_bt
        a, b, gap, th, tw = _two_line_sizes(line1, line2, text_band, avail)
        bar_len = bc.width
        if avail is not None and bar_len > avail:
            bar_len = avail
        content_w = max(1, bar_len, tw)
        img = Image.new("L", (content_w, dots), 255)
        bars = _scale_barcode(bc, bar_h, bar_len)
        img.paste(bars, ((content_w - bar_len) // 2, edge_margin))
        block_top = edge_margin + bar_h + gap_bt
        _draw_two_lines(ImageDraw.Draw(img), a, b, gap, th, 0, content_w,
                        block_top + (text_band - th) / 2, "center")
        return _finish(img, content_w, quiet, length_mm)

    # side-by-side
    bar_h = dots - 2 * edge_margin
    gap_x = max(8, round(dots * 0.14))
    a, b, gap, th, tw = _two_line_sizes(line1, line2, bar_h, None)
    bar_len = bc.width
    if avail is not None:
        room = avail - gap_x - tw
        if room < bar_len:
            # shrink text first if the barcode would drop below 60% of its natural length
            if room < 0.6 * bar_len:
                text_room = max(8, avail - gap_x - round(0.6 * bar_len))
                a, b, gap, th, tw = _two_line_sizes(line1, line2, bar_h, text_room)
                room = avail - gap_x - tw
            bar_len = max(8, min(bar_len, room))
    content_w = max(1, bar_len + gap_x + tw)
    img = Image.new("L", (content_w, dots), 255)
    img.paste(_scale_barcode(bc, bar_h, bar_len), (0, edge_margin))
    _draw_two_lines(ImageDraw.Draw(img), a, b, gap, th, bar_len + gap_x, tw, (dots - th) / 2, "left")
    return _finish(img, content_w, quiet, length_mm)

def encode(label: Image.Image, width_mm: int) -> bytes:
    dots = TAPES[width_mm][0]
    if label.size[0] != dots:
        raise ValueError("label width mismatch")
    return build_header(width_mm, label.size[1]) + pack_raster(label) + TRAILER


def read_for(sock, seconds: float) -> bytes:
    buf = bytearray()
    end = time.monotonic() + seconds
    while True:
        left = end - time.monotonic()
        if left <= 0:
            break
        sock.settimeout(left)
        try:
            chunk = sock.recv(4096)
        except socket.timeout:
            break
        if not chunk:
            break
        buf += chunk
        end = min(end, time.monotonic() + 1.0)
    return bytes(buf)


def rfcomm(addr: str, ch: int):
    s = socket.socket(socket.AF_BLUETOOTH, socket.SOCK_STREAM, socket.BTPROTO_RFCOMM)
    s.settimeout(15)
    s.connect((addr, ch))
    return s


class PrinterError(RuntimeError):
    """Bluetooth / printer communication failure."""


def send_live(addr: str, payload: bytes) -> dict:
    """Send a rendered payload to the printer. Returns the status/reply bytes (hex)."""
    result = {}
    try:
        cmd = rfcomm(addr, CMD_CH)
    except OSError as exc:
        raise PrinterError(f"Cannot connect to {addr} on RFCOMM channel {CMD_CH}: {exc}") from exc
    data = None
    try:
        cmd.sendall(b"\x1bA")
        status = read_for(cmd, 3)
        result["status_before"] = status.hex(" ")
        if not status:
            raise PrinterError("No status reply from the printer. Is it switched on and awake?")
        try:
            data = rfcomm(addr, DATA_CH)
        except OSError as exc:
            raise PrinterError(f"Cannot connect to {addr} on RFCOMM channel {DATA_CH}: {exc}") from exc
        data.sendall(payload)
        reply = read_for(cmd, 8)
        result["reply"] = reply.hex(" ")
        cmd.sendall(b"\x1bA")
        status2 = read_for(cmd, 3)
        result["status_after"] = status2.hex(" ")
        result["bytes_sent"] = len(payload)
        return result
    except OSError as exc:
        raise PrinterError(f"Bluetooth error while sending to {addr}: {exc}") from exc
    finally:
        if data:
            data.close()
        cmd.close()


def check_status(addr: str) -> dict:
    """Read-only status query: ESC A on RFCOMM channel 2. Does not print or feed."""
    try:
        cmd = rfcomm(addr, CMD_CH)
    except OSError as exc:
        raise PrinterError(f"Cannot connect to {addr} on RFCOMM channel {CMD_CH}: {exc}") from exc
    try:
        cmd.sendall(b"\x1bA")
        status = read_for(cmd, 3)
    except OSError as exc:
        raise PrinterError(f"Bluetooth error talking to {addr}: {exc}") from exc
    finally:
        cmd.close()
    if not status:
        raise PrinterError("Connected, but the printer sent no status reply.")
    parsed = parse_status(status)
    return {"status": status.hex(" "), "bytes": len(status), **parsed}


def parse_status(raw: bytes) -> dict:
    """Decode the DYMO ESC A status reply into friendly badges and a short summary."""
    badges: list[dict[str, str]] = []
    if len(raw) >= 16:
        busy = raw[0] != 0
        ready = raw[7] != 0
        media = raw[10]
        paper_out = raw[15] != 0

        if busy:
            badges.append({"label": "Busy", "tone": "warning"})
        elif ready:
            badges.append({"label": "Ready", "tone": "success"})
        else:
            badges.append({"label": "Standby", "tone": "secondary"})

        if paper_out:
            badges.append({"label": "Tape out", "tone": "danger"})
        elif media == 8:
            badges.append({"label": "Tape OK", "tone": "success"})
        elif media == 7:
            badges.append({"label": "Tape low", "tone": "warning"})
        elif media == 6:
            badges.append({"label": "Tape critically low", "tone": "danger"})
        elif media == 9:
            badges.append({"label": "Tape jammed", "tone": "danger"})
        elif media == 10:
            badges.append({"label": "Unsupported tape", "tone": "danger"})
        elif media == 0:
            badges.append({"label": "No tape", "tone": "warning"})
        else:
            badges.append({"label": f"Media 0x{media:02x}", "tone": "secondary"})
    else:
        badges.append({"label": f"Replied ({len(raw)} bytes)", "tone": "info"})

    summary = " · ".join(b["label"] for b in badges)
    return {"summary": summary, "badges": badges}
