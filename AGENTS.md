# Copilot Instructions

## Project overview

- FastAPI service that mimics FlareSolverr-style API for bypassing anti-bot pages using invisible_playwright.
- Entry point: main app in main.py; routes and request flow in src/endpoints.py, challenge handling in src/challenge.py, response bodies in src/content.py, models in src/models.py.
- Browser lifecycle is owned by get_browser() in src/utils.py, which yields a page and context for each request.

## Architecture and data flow

- Request flow: POST /v1 -> read_item() -> page.goto() -> wait for load states -> detect the interstitial -> click its checkbox until it clears -> return LinkResponse.
- A URL that is a file, directly or once a challenge clears, returns the file as base64 with its content type. A download is read by read_download() in src/content.py; a shown image or PDF is read with response.body(), and over the engine's 10 MB cap through DOWNLOAD_DOCUMENT (image) or READ_PDF (pdf.js). Video and audio (Firefox pauses long ones, so their response may never finish) go straight to DOWNLOAD_DOCUMENT, unless a CSP sandbox directive without both allow-downloads and allow-same-origin forbids it; such media is read with response.body(), so it fails when the player pauses its loading (408), seeks in it (502) or it is over 10 MB (502). JSON, XML and plain text stay HTML, as Firefox renders them.
- Challenge detection is challenge_present() in src/challenge.py, which looks for CF_INTERSTITIAL_SELECTOR (the orchestrate script or a #challenge-form whose action carries a __cf_chl_ token; other challenge-platform scripts and forms with that id also appear on normal pages); the challenge is over when its markup goes, not when a solver says so.
- Health check answers right away with status "ok", like FlareSolverr, and starts no browser; POST /v1 is the way to test the browser.
- Logging: LogRequest middleware logs only POST /v1 timing and outcome; other paths pass through.

## Key modules and patterns

- Models use Pydantic v2 with camelCase aliasing for responses (see src/models.py).
- LinkResponse.invalid() is the standard error response shape; keep fields consistent with FlareSolverr style.
- get_camoufox() constructs AsyncCamoufox with addons and optional proxy config from env vars.
- src/utils.py memoizes invisible-core's direct exit measurement by replacing the private module attribute invisible_core._geo.measure_exit with a RememberedLookup wrapper; proxied measurements pass straight through. invisible-core itself checks GitHub for the GeoIP database at most once per process. warm_up() fetches the database and resolves the direct geo once at start from the FastAPI lifespan, and get_browser() awaits it first so paths without the lifespan (TestClient without `with`) are gated too.

## Config and environment

- Core env vars in src/consts.py: HOST, PORT, PROXY_SERVER, PROXY_USERNAME, PROXY_PASSWORD, LOG_LEVEL, VERSION.
- VERSION strips leading "v" for tag-style values.

## Developer workflows

- Local run: uv sync && uv run main.py
- Tests: uv sync --group test && uv run pytest --retries 5
- Docker troubleshooting: docker build --target test .

## Tests and external dependencies

- tests/main_test.py calls real websites; tests are network-dependent and may be skipped based on upstream status.
- HTTP client tests use starlette.testclient + httpx; avoid mocking unless needed for local-only changes.
