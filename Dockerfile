# Barcode Labeller - DYMO MobileLabeler over Bluetooth.
#
# Debian's own python3 is used on purpose: the official python:*-slim images are
# often built without socket.AF_BLUETOOTH, which the RFCOMM print code needs.
# python3-pil comes from Debian apt so arm/v7 (32-bit Pi) builds without compiling Pillow.
FROM debian:12.15-slim

ARG APP_VERSION=dev
ARG BUILD_ARCH=unknown
ARG BUILD_HOST=unknown
ARG BUILD_TIME=

ENV PYTHONDONTWRITEBYTECODE=1     PYTHONUNBUFFERED=1     PATH=/opt/venv/bin:$PATH     HOME=/home/appuser     TZ=UTC     BIND=0.0.0.0     PORT=8096     AUTO_RELOAD=0     APP_VERSION=$APP_VERSION     BUILD_ARCH=$BUILD_ARCH     BUILD_HOST=$BUILD_HOST     BUILD_TIME=$BUILD_TIME

# python3/venv/pil: runtime; bluez: bluetoothctl (listing, pairing, trusting);
# fonts-dejavu-core: DejaVuSansMono-Bold.ttf for the barcode caption.
RUN apt-get update     && apt-get install -y --no-install-recommends         python3         python3-venv         python3-pil         bluez         fonts-dejavu-core         tzdata     && rm -rf /var/lib/apt/lists/*

# Venv lives outside /app so bind-mounting ./:/app for auto-reload doesn't hide it.
COPY requirements.txt /tmp/requirements.txt
RUN python3 -m venv --system-site-packages /opt/venv     && /opt/venv/bin/pip install --no-cache-dir --upgrade pip     && grep -vi "^pillow" /tmp/requirements.txt > /tmp/req-nopil.txt && /opt/venv/bin/pip install --no-cache-dir -r /tmp/req-nopil.txt && rm -f /tmp/req-nopil.txt     && rm /tmp/requirements.txt

# Run as UID/GID 1000 so bind-mounted data/state.json stays owned by the host user.
RUN groupadd -g 1000 appuser && useradd -m -u 1000 -g 1000 -d /home/appuser appuser

WORKDIR /app
COPY --chown=appuser:appuser . /app
RUN mkdir -p /app/data && chown appuser:appuser /app/data

USER appuser
EXPOSE 8096
CMD ["sh", "-c", "exec gunicorn -w 1 --threads 8 --graceful-timeout 2 $([ "$AUTO_RELOAD" = 1 ] && echo --reload) -b ${BIND:-0.0.0.0}:${PORT:-8096} wsgi:app"]
