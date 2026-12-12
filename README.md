# Byparr [![Sponsor](https://img.shields.io/badge/Sponsor-%E2%9D%A4-ea4aaa?logo=github-sponsors)](https://github.com/sponsors/ThePhaseless)

<p align="center">
   <img src="icon/logo-byparr.svg" alt="Byparr logo" width="120" />
</p>

> [!IMPORTANT]
> This software does not **guarantee** (only greatly increases the chance) that any challenge will be bypassed. While this tool passes the initial browser check, Cloudflare and other captcha providers likely require valid network traffic originating from the user’s public IP address to mark a connection as legitimate. If any website does not pass the challenge, please run troubleshooting steps and check if other websites work before you create an GitHub issue.

`POST /v1` distinguishes fetch success from the target's HTTP status: a fetched 404 page returns API HTTP 200 with `status: "ok"` and `solution.status: 404`. Clients checking the target should read `solution.status`, not the outer HTTP code. Navigation failures and timeouts remain API errors.

For a form submission, send `{"cmd":"request.post","url":"http://127.0.0.1:8010/submit","postData":"tag=a&tag=b&note=a%2Bb"}` to `POST /v1`. `postData` is an already URL-encoded string (omitting it sends an empty form). The request goes through the same Firefox session as a GET: the initial main-frame navigation is rewritten once as a form POST, so a challenge on the destination is still solved by the solver; the solver never re-sends a navigation it already performed. `blockMedia` composes with the POST interception. Read `solution.status` for the final document status. Note on redirects: the rewritten first navigation is never re-sent by the solver, but the **browser** replays redirects on its own — 301/302/303 become GETs, while 307/308 preserve the method and re-POST the target **with an empty body** (the form payload is lost), so avoid POST targets that answer with 307/308. An omitted `cmd` still means GET; unknown commands and GET with nonempty `postData` return `422`.

#### Widget-captcha forms (`wait_for`, `evaluate`, `args`)

When the destination's form depends on a widget captcha (e.g. a Cloudflare Turnstile token the backend validates), `/v1` accepts an optional `wait_for` JS predicate (defaults to the Cloudflare contract: pass at once when the page has no `[name=cf-turnstile-response]` widget, otherwise once its token exists), an optional `evaluate` script run once in the solved page, and `args`. Byparr reads the widget token itself and calls `evaluate` with one envelope object `{turnstile, args}`; the result comes back in `solution.evaluated`. This keeps form flows one-shot: open, solve, wait, evaluate, close. `evaluate` runs arbitrary JavaScript in the browser: it is not a sandbox and the endpoint is for trusted operators only.

## Playwright WebSocket mode

Set `BROWSER_WS_HOST=127.0.0.1` to allow one persistent stealth Firefox over a Playwright WebSocket alongside the HTTP API. Nothing launches until a client asks: the first `GET /ws_endpoint` starts the browser and returns the URL (later calls reuse it); any Playwright client then connects with `browser = await playwright.firefox.connect(url)` and gets full control (tabs, clicks, downloads, events). The same telemetry-off prefs apply. Keep the host on loopback: the endpoint is unauthenticated by design. High-volume or stateful browser work belongs on this socket; one-shot fetches belong on `/v1`.

The WebSocket protocol pairs with `playwright==1.61.*`, the version `invisible-playwright` 0.63.1 bundles internally (and the version this repository pins) — one environment serves the API and connects as a client. A newer client may fail on events like `WorkerConsoleEvent` (`timestamp: expected float, got undefined`); check the pin in `invisible_playwright`'s bundled `_pw` before connecting with a different version. `page.wait_for_function` is also unreliable over the socket bridge: poll with `page.evaluate` instead.

The URL is predictable by default: `BROWSER_WS_PATH` (default `byparr`) pins the endpoint's path, so with a fixed `BROWSER_WS_PORT` the URL survives relaunches — point a client config at it once and never refetch it. Empty `BROWSER_WS_PATH` restores a random per-launch path. The browser idles closed: with no connected client for `BROWSER_WS_IDLE_SECONDS` (default 1800) it is shut down, and the next `GET /ws_endpoint` relaunches it; connected clients keep it alive indefinitely.

There is no origin restriction anywhere: `/v1`, `/load` and `request.post` reach any web page. Only expose `/v1` to trusted callers: they can submit forms to services reachable from the host or configured proxy.

## Options

| Environment Variable | Default   | Description                                                                                                                                                       |
| -------------------- | --------- | ----------------------------------------------------------------------------------------------------------------------------------------------------------------- |
| `HOST`               | `0.0.0.0` | Host address to bind the server to. Use `0.0.0.0` to bind to all IPv4 interfaces, `::` for all IPv6 interfaces, or `127.0.0.1`/`localhost` for local access only. |
| `PORT`               | `8191`    | Port to bind the server to.                                                                                                                                       |
| `PROXY_SERVER`       | None      | Proxy to use in format: `protocol://host:port`.                                                                                                                   |
| `PROXY_USERNAME`     | None      | Username for proxy authentication.                                                                                                                                |
| `PROXY_PASSWORD`     | None      | Password for proxy authentication.                                                                                                                                |
| `OWUI_API_KEY`       | None      | Bearer token for `/load` endpoint authentication. Must match `EXTERNAL_WEB_LOADER_API_KEY` in Open WebUI.                                                         |
| `BROWSER_LOCALE`     | None      | Override the browser's language with a [BCP-47](https://www.rfc-editor.org/rfc/bcp/bcp47.txt) tag, e.g. `en-US`, `de-DE`, `fr-FR`. When unset, the locale is derived from the egress country. |
| `BROWSER_WS_HOST`     | *(disabled)* | When set (e.g. `127.0.0.1`), also launches one persistent Firefox and serves it over a Playwright WebSocket; the URL is served at `GET /ws_endpoint`. Loopback only: full browser control, no auth. |
| `BROWSER_WS_PORT`     | `0`         | Fixed port for the WebSocket endpoint; `0` picks a free one. |
| `BROWSER_WS_PATH`     | `byparr`    | Fixed URL path for the WebSocket endpoint; empty picks a random one per launch. |
| `BROWSER_WS_IDLE_SECONDS` | `1800`  | Close the WebSocket browser after this many seconds with no connected client; the next `/ws_endpoint` call relaunches it. |
| `BROWSER_IDLE_POLL_SECONDS` | `60` | How often the idle watcher samples client counts; sessions shorter than a poll are invisible to it. |
| `BROWSER_TIMEZONE`   | None      | Override the browser's timezone with an [IANA](https://en.wikipedia.org/wiki/List_of_tz_database_time_zones) name, e.g. `Europe/Berlin`, `Asia/Shanghai`. When unset, the timezone is derived from the egress IP. |

#### Browser language

Set `BROWSER_LOCALE` to a [BCP-47](https://www.rfc-editor.org/rfc/bcp/bcp47.txt) language tag like `en-US`, `de-DE`, `fr-FR`, `pl-PL`, or `zh-CN` to fix the browser's language and `Accept-Language` header. When unset, Byparr derives the locale from the egress country (e.g. a French proxy → `fr-FR`), keeping the browser language consistent with the exit IP.

Valid tags are maintained in the [IANA Language Subtag Registry](https://www.iana.org/assignments/language-subtag-registry/language-subtag-registry). For a friendlier list, see [List of ISO 639-1 codes](https://en.wikipedia.org/wiki/List_of_ISO_639-1_codes) (language) combined with an [ISO 3166-1 alpha-2](https://en.wikipedia.org/wiki/ISO_3166-1_alpha-2) region code for the full tag, e.g. `pt-BR`.

#### Browser timezone

Set `BROWSER_TIMEZONE` to an [IANA timezone name](https://en.wikipedia.org/wiki/List_of_tz_database_time_zones) like `Europe/Berlin` or `Asia/Shanghai` to fix the browser's timezone. An explicit value is used as is, also behind a proxy.

When either `BROWSER_TIMEZONE` or `BROWSER_LOCALE` is unset or `auto`, Byparr warms its GeoIP database before accepting requests. Without `PROXY_SERVER`, it also resolves the public IP at startup. If both settings are explicit, Byparr skips these startup lookups and can accept requests without waiting for either service.

This usually adds a few seconds to start-up, and the port stays closed until it is done. If GitHub is unreachable it can take about a minute, and a stalled download a few minutes. A download that keeps going but crawls is capped by `INVISIBLE_DOWNLOAD_DEADLINE`, in seconds per attempt (default 1800, up to 3 attempts). Because an open port means Byparr is ready, a TCP readiness probe on `PORT` (or an HTTP probe on `/docs`) keeps traffic away from a container that is still starting.

If the lookup or the download fails, Byparr starts anyway and logs a warning. Browsers then get the host timezone (`TZ`, otherwise the system's, otherwise UTC) and `en-US`. Byparr tries the public IP again on the first request at least 10 minutes after the failure. The database is retried sooner, on the first request at least 30 seconds after; each failure in a row doubles that wait, up to 10 minutes.

With a proxy (`PROXY_SERVER` or the `X-Proxy-Server` header), Byparr looks up the public IP through the proxy for every request, and all requests share the one database. If the database download failed, proxied requests fail until a retry succeeds, unless `BROWSER_TIMEZONE` is set.

Skipping the startup lookups is not an offline mode. The browser library may still make its own network requests when a browser is launched.

## Proxy Recommendation

Recently I've partnered with a _new in town_ proxy service - ProxyBase - to offer affordable proxy services that seems to work seamlessly with Byparr! Using my affiliate code `byparr` (case sensitive!) when signing up will not only get you access to their cost-effective (**$0.69/GB with occasional promotions** _at the time of writing_) proxy network but will also help support the continued development of this project. ProxyBase's proxies can significantly improve your success rate when bypassing anti-bot challenges. [Check out ProxyBase](https://client.proxybase.org/signup?ref=byparr) and enhance your Byparr experience!

## Tags

- `v*.*.*`/`latest` - Releases considered stable
- `main` - Latest release from main branch (untested)
- `pr-{number}` - Pull request images for testing (automatically cleaned up when PR closes)

## Usage

> [!IMPORTANT]
> Support for NAS devices (like Synology) is minimal. Please report issues, but do not expect it to be fixed quickly. The only ARM device I have is a free Ampere Oracle VM, so I can only test ARM support on that. See [#22](https://github.com/ThePhaseless/Byparr/issues/22) and [#3](https://github.com/ThePhaseless/Byparr/issues/3)

### Docker Compose setup

1. Review settings in `compose.yaml`.
2. Start the service:

```bash
docker compose up -d
```

> [!WARNING]
> Byparr performs a *lot* of R/W operations on your disk. To reduce disk wear, it is recommended to allocate temp storage in RAM by adding the following snippet to your Docker Compose configuration:
>
> ```yaml
> shm_size: "1gb"
> tmpfs:
>   - /tmp:exec,mode=1777,size=1G
>```
>
> Do not mount a tmpfs over `/cache`: it holds the browser baked into the image, and hiding it makes Byparr download it again on every start.

> [!WARNING]
> With the WebSocket mode enabled (`BROWSER_WS_HOST`), the container runs a persistent browser *and* the per-request `/v1` browsers side by side. Firefox spawns dozens of processes and sandbox threads per browser; a low pids limit ends in `SandboxBroker: thread creation failed: EAGAIN` followed by SIGSEGV crashes in every navigation. Set `pids_limit: 2048` (or higher) whenever `BROWSER_WS_HOST` is on, e.g.:
>
> ```yaml
> pids_limit: 2048
> ```
>
> Each concurrently active WebSocket context adds roughly 150–200 processes and 300–500 MiB to the browser process; scale `pids_limit` and `mem_limit` up per concurrent client (2048 + 3g comfortably fits ~10).

### Docker install

1. Pull and run the image:

   ```bash
   docker run -p 8191:8191 ghcr.io/thephaseless/byparr:latest
   ```

2. Optional: set env vars using `-e` or `--env-file`.

### Local install

1. Install ([or update when Python version changes](https://github.com/astral-sh/uv/issues/17887)) [uv](https://docs.astral.sh/uv/getting-started/installation/).
2. Clone this repo - `git clone https://github.com/ThePhaseless/Byparr`
3. Run `uv run main.py`
4. Enjoy!

### API Docs

Once running, open:

- `http://localhost:8191/docs`
- `http://localhost:8191/` (redirects to `/docs`)

### Open WebUI Integration

Byparr can serve as an external web loader for [Open WebUI](https://github.com/open-webui/open-webui), allowing it to fetch web content through Byparr's anti-bot bypassing capabilities.

Configure Open WebUI with these environment variables:

```bash
WEB_LOADER_ENGINE=external
EXTERNAL_WEB_LOADER_URL=http://byparr:8191/load
EXTERNAL_WEB_LOADER_API_KEY=your-secret-key  # Optional, must match OWUI_API_KEY
```

The `/load` endpoint accepts `POST` requests with `{"urls": ["https://..."]}` and returns extracted text content for RAG pipelines.

## Troubleshooting

### Docker troubleshooting

1. Clone repo to the host that has issues with Byparr.
2. Run `docker build --target test .`
3. Depending of the build success:
   1. If run successfully, try updating container or if already on newest stable release create an issue for creating new release with new dependencies
   2. If build fails, try troubleshooting on another host/using other method

#### Proxmox OCI / LXC browser launch errors

If you are running Byparr as an OCI container in Proxmox (or another LXC-based setup) and see a `FileNotFoundError` from `multiprocessing.synchronize`/`camoufox` when processing requests, increase the service's shared memory in `compose.yaml`:

```yaml
services:
  byparr:
    shm_size: 512mb
    stdin_open: true
    tty: true
```

`shm_size: 512mb` is usually enough; `stdin_open` and `tty` are only needed if your orchestrator runs the container without a TTY.

#### Local IPv4 and IPv6 connections

If `localhost` fails but `127.0.0.1` works, check which address family the API is listening on. Test `http://127.0.0.1:8191/docs` for IPv4 or `http://[::1]:8191/docs` for IPv6. For a local-only process use `HOST=127.0.0.1` or `HOST=::1` respectively. Inside another container, `localhost` refers to that container, not Byparr. There is no need to disable IPv6 system-wide to test local connectivity.

### Local troubleshooting

1. Download [uv](https://docs.astral.sh/uv/getting-started/installation/)
2. Download dependencies using `uv sync --group test`
3. Run tests with `uv run pytest --retries 3` (You can add `-n auto` for parallelization)
4. If you see any `F` character in terminal, that means test failed even after retries.
5. Depending of the test success:
   1. If run successfully, try updating container or if already on newest stable release create an issue for creating new release with new dependencies
   2. If test fails, try troubleshooting on another host/using other method
