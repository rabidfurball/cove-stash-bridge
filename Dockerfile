# cove-stash-bridge: a Stash-compatible GraphQL API and media proxy in front of a Cove server.
#   docker build -t cove-stash-bridge:<version> --build-arg VERSION=<version> .
# The build runs the offline tests (the app's own operations against a faked Cove) and fails if they do.
FROM python:3.12-slim

# ffmpeg for marker pictures (one frame cut from the library file; app/media.py). A static build: one binary,
# no apt packages.
COPY --from=mwader/static-ffmpeg:7.1.1 /ffmpeg /usr/local/bin/ffmpeg

COPY requirements.txt /tmp/requirements.txt
RUN pip install --no-cache-dir -r /tmp/requirements.txt

WORKDIR /srv
COPY app /srv/app
COPY tests /srv/tests
RUN pip install --no-cache-dir pytest==9.2.0 \
 && python -m pytest -q -p no:cacheprovider tests/test_bridge.py \
 && pip uninstall -y pytest && rm -rf /srv/tests/__pycache__ /srv/app/__pycache__

# picture cache (a volume): created here so the volume starts out owned by the user the bridge runs as
RUN mkdir -p /cache && chown 1000:1000 /cache

ARG VERSION=dev
ENV PYTHONUNBUFFERED=1 PYTHONDONTWRITEBYTECODE=1 BRIDGE_VERSION=${VERSION}
# runs unprivileged; change the uid if your config or media mounts need another one
USER 1000:1000
EXPOSE 9997
HEALTHCHECK --interval=60s --timeout=10s --start-period=20s \
  CMD python -c "import urllib.request; urllib.request.urlopen('http://127.0.0.1:9997/livez', timeout=8)"
CMD ["uvicorn", "app.main:app", "--host", "0.0.0.0", "--port", "9997", "--no-server-header"]
