# Offline browser compatibility checks

From the repository root (Docker Compose and `uv` required):

```sh
docker compose -p byparrplus-qa -f qa/compose.yaml build browser
docker compose -p byparrplus-qa -f qa/compose.yaml run --rm -T --no-deps browser /app/.venv/bin/python -m qa.compat http
docker compose -p byparrplus-qa -f qa/compose.yaml run --rm -T --no-deps browser /app/.venv/bin/python -m qa.compat ws
uv run --no-project --script qa/smoke.py
```

Building the image and obtaining the host MCP test client may need Internet. Each browser test runs **without outbound networking**, with a read-only root filesystem, a private temporary directory and no published ports. The harness refuses to start with anything other than loopback. Approved fixture origins are an array in `sites.json`; `http://example.localhost:8010` maps to `pages/example.html`. The fixture server rejects unlisted hosts and paths. These are checks against our own site, not tests of external websites.

- `http`: starts the real Byparr ASGI server with its normal lifespan. Two successive cycles check `/v1` HTML and `/load` extracted text and source. `/js/sessions` must be absent (404); this fork does not mount the separate companion app. Upstream `/health` navigates to Google and is not part of this offline test.
- `ws`: the stock Playwright Python client connects to the Firefox WebSocket twice. Each connection navigates, fills a form, clicks and reads the rendered result. Storage from the first context must not survive into the second.
- `smoke.py`: starts the official `playwright mcp` shipped with the locked `playwright==1.66.0`, drives its stdio tools, and reads the result of a real form submission. An unlisted origin must not return the fixture. The WebSocket is private to the test container. There is no JS session API or alternate browser fallback in this path.

**Compatibility detail:** `invisible-playwright==0.63.1` works with the Python client out of the box. Its unmodified remote server does not interoperate with the official JS MCP in the tested path. `fix_wire.py` applies two version-checked fixes during the QA image build: omit the main frame's absent optional `parentFrame` instead of sending `null`, and do not reply to the one-way `__waitInfo__` notification. Neither the client nor its protocol validation is patched. Re-evaluate both fixes when updating the dependency.

The normal HTTP service and optional QA runner are separate launches, not two clients sharing a tab. The fixture tests use fixed `en-US`/`UTC` and no proxy. They do not certify production deployment, external network behaviour, or all Playwright APIs.
