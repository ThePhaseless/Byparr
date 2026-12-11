FROM ghcr.io/thephaseless/byparr@sha256:c66fa161187b8fa527bfad7eefa2647ea1c553f77df68cbffd6fe83366d1787b
USER root
COPY --from=ghcr.io/astral-sh/uv:0.13.14@sha256:c27ad011934a5ce853963fef628d402706dac38f6621bf9ccdae416e8fb225e8 /uv /uvx /bin/
WORKDIR /app
COPY pyproject.toml uv.lock ./
RUN uv sync --frozen --no-dev && /app/.venv/bin/python -m invisible_playwright fetch
COPY qa/fix_wire.py ./qa/fix_wire.py
RUN /app/.venv/bin/python qa/fix_wire.py
COPY src ./src
COPY main.py ./
COPY qa ./qa
ENV HOME=/tmp/home
USER 1000:1000
HEALTHCHECK NONE
ENTRYPOINT ["tini", "-s", "--"]
CMD ["/app/.venv/bin/python", "-m", "qa.run"]
