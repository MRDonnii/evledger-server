# --- Tailscale (opt-in remote access): official static binaries, pinned + checksum-verified ---
FROM --platform=$BUILDPLATFORM python:3.12-slim AS tailscale
ARG TARGETARCH
COPY scripts/fetch_tailscale.py /fetch_tailscale.py
RUN python3 /fetch_tailscale.py "${TARGETARCH:-$(uname -m)}" /out

FROM python:3.12-slim

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    EVLEDGER_DB_PATH=/data/evledger.db \
    EVLEDGER_OCPP_PORT=8887

WORKDIR /app

COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt

COPY backend ./backend
COPY frontend ./frontend
COPY --from=tailscale /out/tailscale /out/tailscaled /usr/local/bin/

RUN mkdir -p /data

EXPOSE 8780 8887

LABEL net.unraid.docker.managed="dockerman" \
      net.unraid.docker.webui="http://[IP]:[PORT:8780]/" \
      net.unraid.docker.icon="https://raw.githubusercontent.com/MRDonnii/evledger-server/main/frontend/icon.png"

HEALTHCHECK --interval=30s --timeout=5s --start-period=10s --retries=3 \
  CMD python3 -c "import urllib.request; urllib.request.urlopen('http://127.0.0.1:8780/api/health', timeout=3)"

CMD ["uvicorn", "backend.app:app", "--host", "0.0.0.0", "--port", "8780"]
