FROM python:3.12-slim-bookworm

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PIP_DISABLE_PIP_VERSION_CHECK=1 \
    PYTHONPATH=/app/apps/api:/app/apps/worker:/app/packages/shared/python:/app/packages/observability/python

WORKDIR /app

# Pinned for Hadolint DL3008. 5.3.0-2 is the bookworm version; the trailing *
# also accepts a Debian stable or security rebuild of it (5.3.0-2+deb12uN),
# which replaces the old build on the mirror. Moving the base image off
# bookworm needs a new pin: apt-cache policy tesseract-ocr
RUN apt-get update \
    && apt-get install -y --no-install-recommends 'tesseract-ocr=5.3.0-2*' \
    && rm -rf /var/lib/apt/lists/*

COPY packages/shared/python packages/shared/python
COPY packages/observability/python packages/observability/python
COPY apps/api apps/api
COPY apps/worker/requirements.txt apps/worker/requirements.txt
COPY apps/worker apps/worker

RUN pip install --no-cache-dir --upgrade pip \
    && pip install --no-cache-dir \
        -e packages/shared/python \
        -e packages/observability/python \
        -r apps/api/requirements.txt \
        -r apps/worker/requirements.txt \
    && addgroup --system securedox \
    && adduser --system --ingroup securedox --home /home/securedox securedox \
    && mkdir -p /var/lib/securedox/storage \
    && chown -R securedox:securedox /app /var/lib/securedox /home/securedox

WORKDIR /app/apps/worker

EXPOSE 9100

USER securedox

HEALTHCHECK --interval=10s --timeout=3s --start-period=10s --retries=20 \
  CMD ["python", "-c", "import socket; socket.create_connection(('127.0.0.1', 9100), 2).close()"]

CMD ["python", "-m", "worker.main"]
