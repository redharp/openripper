# syntax=docker/dockerfile:1.7
# UVRIP's Linux release is dynamically linked against glibc.
FROM python:3.15-slim-trixie
ARG VERSION=0.4.1
LABEL org.opencontainers.image.title="OpenRipper"
LABEL org.opencontainers.image.description="Self-hosted automatic Blu-ray ripping with UVRIP"
LABEL org.opencontainers.image.version="${VERSION}"
LABEL org.opencontainers.image.source="https://github.com/redharp/openripper"
LABEL org.opencontainers.image.licenses="MIT"

RUN apt-get update \
    && apt-get install -y --no-install-recommends eject ffmpeg libudev1 \
    && rm -rf /var/lib/apt/lists/*
COPY scripts/install_uvrip.py /tmp/install_uvrip.py
RUN python /tmp/install_uvrip.py /opt/uvrip

WORKDIR /app
COPY pyproject.toml README.md LICENSE alembic.ini ./
COPY migrations ./migrations
COPY src ./src
RUN pip install --no-cache-dir . \
    && mkdir -p /config /media/library \
    && chmod 0775 /config /media/library

COPY docker/entrypoint.sh /usr/local/bin/openripper-entrypoint
RUN chmod +x /usr/local/bin/openripper-entrypoint

ENV HOME=/config \
    PATH="/opt/uvrip:${PATH}" \
    PYTHONUNBUFFERED=1 \
    OPENRIPPER_DATABASE_URL=postgresql+psycopg://openripper:openripper@postgres:5432/openripper \
    OPENRIPPER_LIBRARY_ROOT=/media/library \
    OPENRIPPER_PREFERENCES_PATH=/config/openripper.json

VOLUME ["/config", "/media/library"]
EXPOSE 8080
HEALTHCHECK --interval=30s --timeout=4s --start-period=20s --retries=3 \
  CMD ["python", "-c", "import urllib.request; urllib.request.urlopen('http://127.0.0.1:8080/healthz', timeout=2)"]
ENTRYPOINT ["openripper-entrypoint"]
CMD ["openripper"]
