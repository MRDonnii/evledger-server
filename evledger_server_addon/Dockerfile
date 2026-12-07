ARG BUILD_FROM=python:3.12-slim
FROM ${BUILD_FROM}

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    EVLEDGER_DATA_DIR=/data

WORKDIR /app

COPY requirements.txt /app/requirements.txt
RUN pip install --no-cache-dir -r /app/requirements.txt

COPY backend /app/backend
COPY frontend /app/frontend
COPY ha_custom_component/evledger_server /app/ha_custom_component/evledger_server
COPY evledger_server_addon/run.sh /app/run.sh

RUN chmod +x /app/run.sh && mkdir -p /data

EXPOSE 8780 8887

CMD ["/app/run.sh"]
