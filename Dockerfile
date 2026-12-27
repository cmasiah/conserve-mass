FROM python:3.12-slim

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PIP_NO_CACHE_DIR=1 \
    PUID=99 \
    PGID=100 \
    UMASK=022 \
    TZ=UTC \
    CONFIG_DIR=/config \
    PYTHONPATH=/app

RUN apt-get update \
 && apt-get install -y --no-install-recommends gosu tini sqlite3 tzdata curl \
 && rm -rf /var/lib/apt/lists/*

WORKDIR /app
# requirements.lock pins every library to one exact release and lists its checksums, so two
# builds of the same commit hold the same code, and a file that was swapped or changed on the
# way is refused. Only ready-made packages: nothing is compiled, and nothing unpinned sneaks in.
COPY requirements.lock .
RUN pip install --require-hashes --only-binary :all: -r requirements.lock

COPY alembic.ini .
COPY migrations ./migrations
COPY app ./app
COPY docker/entrypoint.sh /entrypoint.sh
RUN chmod +x /entrypoint.sh

# Set by the GitHub build: which channel this image belongs to and its commit,
# so the in-app update check compares against the right branch.
ARG RELEASE_CHANNEL=stable
ARG GIT_SHA=unknown
# The version this build is, worked out by CI (betas: x.y.<next number>). Empty for a
# local build, which then shows APP_VERSION from app/config.py.
ARG BUILD_VERSION=
ENV APP_CHANNEL=$RELEASE_CHANNEL \
    APP_GIT_SHA=$GIT_SHA \
    APP_BUILD_VERSION=$BUILD_VERSION

VOLUME ["/config"]
EXPOSE 8000
# The Orchard (corp-facing Cherry Orchard), served alone; only listens when ORCHARD_* is set.
EXPOSE 3001
# The customer hauling site, served alone; with the /link page; only listens when LINK_* is set.
EXPOSE 3002

HEALTHCHECK --interval=60s --timeout=5s --start-period=30s --retries=3 \
  CMD curl -fsS http://127.0.0.1:8000/healthz || exit 1

ENTRYPOINT ["/usr/bin/tini", "--", "/entrypoint.sh"]
# Who may say "this request came from <address> over https" (a reverse proxy or tunnel): the
# container's own and private networks, not anyone on the internet. Proxy elsewhere? Set
# FORWARDED_ALLOW_IPS (addresses or ranges, comma-separated; * trusts everyone).
ENV FORWARDED_ALLOW_IPS=127.0.0.1,10.0.0.0/8,172.16.0.0/12,192.168.0.0/16
CMD ["uvicorn", "app.main:app", "--host", "0.0.0.0", "--port", "8000", "--proxy-headers"]
