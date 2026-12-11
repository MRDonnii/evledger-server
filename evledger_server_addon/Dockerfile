ARG BUILD_FROM=python:3.12-slim
# --- Tailscale (opt-in remote access): official static binaries, pinned + checksum-verified ---
FROM python:3.12-slim AS tailscale
ARG TARGETARCH
ARG BUILD_ARCH
COPY scripts/fetch_tailscale.py /fetch_tailscale.py
RUN python3 /fetch_tailscale.py "${TARGETARCH:-${BUILD_ARCH:-$(uname -m)}}" /out

FROM ${BUILD_FROM}

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    EVLEDGER_DATA_DIR=/data

WORKDIR /app

COPY requirements.txt /app/requirements.txt
RUN pip install --no-cache-dir -r /app/requirements.txt

COPY backend /app/backend
COPY frontend /app/frontend
COPY --from=tailscale /out/tailscale /out/tailscaled /usr/local/bin/
COPY ha_custom_component/evledger_server /app/ha_custom_component/evledger_server
COPY evledger_server_addon/run.sh /app/run.sh

RUN chmod +x /app/run.sh && mkdir -p /data

EXPOSE 8780 8887

CMD ["/app/run.sh"]
