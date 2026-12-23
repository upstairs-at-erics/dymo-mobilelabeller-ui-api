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
    return {"status": status.hex(" "), "bytes": len(status)}
