# Ubuntu is required by playwright.
FROM ubuntu:26.04@sha256:a8417def3fc37c2d8cf513fe69ef871d415a45a27847779fae461c5047710edd AS base

ARG GITHUB_BUILD=false

ENV GITHUB_BUILD=${GITHUB_BUILD}\
    PYTHONUNBUFFERED=1 \
    # prevents python creating .pyc files
    PYTHONDONTWRITEBYTECODE=1 \
    UV_PYTHON_INSTALL_DIR=/opt/python \
    UV_LINK_MODE=copy \
    PORT=8191 \
    XDG_CACHE_HOME=/cache \
    HOME=/home/byparr

RUN apt-get update &&\
    apt-get install -y --no-install-recommends curl ca-certificates git tini libatomic1 &&\
    apt-get clean &&\
    rm -rf /var/lib/apt/lists/*
COPY --from=ghcr.io/astral-sh/uv:0.13.14@sha256:c27ad011934a5ce853963fef628d402706dac38f6621bf9ccdae416e8fb225e8 /uv /uvx /bin/

FROM base AS engine-amd64

FROM base AS engine-arm64
ARG ARM64_ENGINE_URL=https://github.com/ThePhaseless/firefox_antidetect_patch/releases/download/firefox-73-arm64
ARG ARM64_SEAL_SHA256=4b5ba77749977fe18fb0214fd1e9ea1adcca192f95440bab96cfcc3d4f51ae8c
ARG ARM64_ARCHIVE_SHA256=605b760b0e5bb85ad872059456b23548bde041b366e70cef3154690e9f405f66
ARG ARM64_ENGINE_TREE=firefox-73_159.0_20261209161758
ENV INVISIBLE_SEAL_FILE=/opt/invisible/seal.json \
    INVISIBLE_PLAYWRIGHT_ENGINE_DIR=/opt/invisible/engine
RUN mkdir -p "/opt/invisible/engine/$ARM64_ENGINE_TREE" &&\
    curl -fsSL --retry 3 --retry-all-errors -o /opt/invisible/seal.json "$ARM64_ENGINE_URL/seal.json" &&\
    curl -fsSL --retry 3 --retry-all-errors -o /tmp/engine.tar.gz "$ARM64_ENGINE_URL/firefox-159.0-stealth-linux-arm64.tar.gz" &&\
    echo "$ARM64_SEAL_SHA256  /opt/invisible/seal.json" | sha256sum -c - &&\
    echo "$ARM64_ARCHIVE_SHA256  /tmp/engine.tar.gz" | sha256sum -c - &&\
    tar xzf /tmp/engine.tar.gz --no-same-owner -C "/opt/invisible/engine/$ARM64_ENGINE_TREE" &&\
    rm /tmp/engine.tar.gz

FROM engine-${TARGETARCH} AS app
WORKDIR /app

COPY pyproject.toml uv.lock ./
RUN mkdir -p /cache &&\
    uv sync --locked &&\
    if [ -n "${INVISIBLE_SEAL_FILE:-}" ]; then uv run python -c 'import os, sys; from invisible_core.seal import load_seal, packaged_seal_path; p, e = load_seal(packaged_seal_path()), load_seal(os.environ["INVISIBLE_SEAL_FILE"]); k = lambda s: (s.tag, s.upstream_version, s.series_commit); k(p) == k(e) or sys.exit(f"invisible-core is sealed to {p.tag} ({p.upstream_version}, series_commit {p.series_commit}) but the arm64 engine seal is {e.tag} ({e.upstream_version}, series_commit {e.series_commit}): publish a matching arm64 release in ThePhaseless/firefox_antidetect_patch and update the ARM64_* args")'; fi &&\
    apt-get update &&\
    uv run playwright install-deps firefox &&\
    uv run python -m invisible_playwright fetch &&\
    uv cache clean &&\
    apt-get clean &&\
    rm -rf /var/lib/apt/lists/*

COPY . .

RUN mkdir -p /home/byparr &&\
    chmod -R o+rX /app &&\
    chmod -R a+rwX /cache /home/byparr

FROM app AS devcontainer
ENTRYPOINT ["sleep", "infinity"]

FROM app AS test
RUN \
    uv sync --locked --group test &&\
    uv run pytest -rs -m "not external"

FROM app
ARG VERSION
ENV VERSION=${VERSION}
USER 1000
EXPOSE $PORT
HEALTHCHECK --interval=15m --timeout=30s --start-period=5s --retries=3 CMD curl "http://127.0.0.1:${PORT}/health"
# -s: register as a subreaper when tini is not PID 1 (e.g. a pod with a shared
# process namespace), so orphaned browser processes are still reaped.
ENTRYPOINT ["tini", "-s", "--", "/app/.venv/bin/python", "main.py"]
