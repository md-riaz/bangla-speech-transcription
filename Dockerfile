FROM python:3.13-slim

ENV PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1 \
    PIP_NO_CACHE_DIR=1 \
    PIP_DISABLE_PIP_VERSION_CHECK=1

RUN apt-get update \
    && apt-get install -y --no-install-recommends ffmpeg \
    && rm -rf /var/lib/apt/lists/*

# Fixed UID: the SSH key mounted from the host must be readable by it (docs/DEPLOY.md).
# A new named volume mounted on /data inherits this ownership.
RUN groupadd --gid 10001 app \
    && useradd --uid 10001 --gid 10001 --create-home --shell /usr/sbin/nologin app \
    && install -d -o app -g app -m 0750 /data

WORKDIR /app
COPY docker/requirements.txt /tmp/requirements.txt
RUN pip install -r /tmp/requirements.txt && rm /tmp/requirements.txt
COPY transcribe ./transcribe
COPY callmonitor ./callmonitor

USER 10001:10001
ENTRYPOINT ["python", "-m", "callmonitor"]
CMD ["web"]
