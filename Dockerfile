FROM python:3.12-slim

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PIP_DISABLE_PIP_VERSION_CHECK=1 \
    TRAE_MOUTH_HOST=0.0.0.0 \
    TRAE_MOUTH_PORT=18792 \
    TRAE_MOUTH_DATA_DIR=/data \
    TRAE_MOUTH_ALLOW_LOCAL_IMPORT=0 \
    TRAE_MOUTH_DISABLE_SELF_UPDATE=1

WORKDIR /app

COPY requirements.txt ./
RUN pip install --no-cache-dir -r requirements.txt

COPY . .

RUN groupadd -r traemouth && useradd -r -g traemouth -u 10001 traemouth \
    && mkdir -p /data && chown -R traemouth:traemouth /app /data

USER traemouth
VOLUME ["/data"]
EXPOSE 18792

HEALTHCHECK --interval=30s --timeout=5s --start-period=20s --retries=3 \
    CMD python -c "import urllib.request,sys; sys.exit(0 if urllib.request.urlopen('http://127.0.0.1:18792/healthz', timeout=3).status == 200 else 1)"

CMD ["python", "run.py"]
