# Upstream review — 2026-12-11

Reviewed the open [pull requests](https://github.com/ThePhaseless/Byparr/pulls) and [issues](https://github.com/ThePhaseless/Byparr/issues) against the ByparrPlus offline QA branch. Numbers below refer to **ThePhaseless/Byparr**. These are fork decisions; no upstream issue was closed.

| Upstream | Fork decision |
| --- | --- |
| PR #466 | Adapted the startup optimization: skip the eager GeoIP work when timezone and locale are both explicit. No global changes to the browser library; launch-time lookups remain its responsibility. Tests cover explicit, automatic and blank settings. |
| PR #450 | Refreshed the dependencies against published releases. GitHub Actions use verified release tags (including `docker/login-action@v4.8.0`), not commit SHAs; Docker image digest pins are separate. |
| PR #425 / issue #411 | Added local IPv4/IPv6 API bind diagnostics, verified with `/docs` on loopback. Did not adopt the proposed system-wide IPv6 change or its third-party site guidance. |
| Issues #462 and #455 | Added a PID check after each pair of HTTP requests and after HTTP/WS shutdown, inside the container while it is still running. **Sustained-load investigation run (2026-12-11):** 723 `/v1` requests against example.com at concurrency 5 on this fork (commit 258956b) left zero Firefox processes, zero zombies, zero profile dirs and no `/dev/shm` residue within 1 s of traffic stopping; server RSS rose 114→300 MiB with falling batch increments (warm-up high-water, not linear). #455/#462 (~250 Firefox processes, 6274 PIDs, 9.9 GiB over ~2 days at ~70 solves/day) did not reproduce at ~10x the daily volume. Likely difference: this fork's teardown reaps the browser tree explicitly, including under cancellation. Limits: example.com only, 90 s idle observation, no proxy mode — a multi-day leak is not fully excluded. Artifacts: load driver, CSVs and raw results saved in the workspace. |
| Issue #467 | Already addressed on the fork base: the existing instructions explicitly say not to mount a tmpfs over `/cache` (upstream `c18a7aa`). No new patch. |
| PR #435 | Deferred `waitInSeconds`: the proposed sleep can exceed the caller's remaining `maxTimeout`. Not needed to wait for a DOM condition through ordinary Playwright. |
| PRs #457 and #463 | Adopted #463: `request.post` goes through the solver browser, rewriting only the first main-frame navigation as a URL-encoded form POST so challenges still solve; no retries or redirect replay. The body is validated before the browser launches and unsupported commands get 422. The overlapping #457 browser/cookie changes were not imported. |
| Issue #419 | Deferred by decision: one reported site-specific timeout, without a confirmed cause. Leave global timeouts unchanged. Revisit if a client needs the site or the failure reproduces on a controlled local page. |
| PR #458 | No change to the detection logic in this fork. |
| PR #460 | The proposed ARM64 artifact is for `firefox-58`, not the `firefox-73` engine paired with this lock. No ARM64 certification. |
| PR #465 / issue #453 | Implemented the issue without merging the PR: keep HTTP 200 for a successful fetch, but report the final document status using public Playwright events. Verified direct 404, HTTP redirect to 404 and JavaScript navigation to 404 in offline Firefox; tested the installed `byparr-tools` client before and after for direct and HTTP-redirect cases. |
| PR #441 | Combines protocol selection, concurrency and launcher changes. No isolated performance measurement that justifies replacing the tested lifecycle. |
| PRs #448 and #454 / issue #26 | Upgraded to Python 3.15, refreshed the lock with `uv lock --upgrade`, and tested the new browser stack against the local fixture. The dashboard itself has no code to merge. |
| Issue #459 | Implemented: every launch (HTTP or WebSocket) sets the telemetry-off pref set, including the ping senders, datareporting submission, shield studies and Normandy; `toolkit.telemetry.server` is redirected to localhost as defense in depth. A launcher test asserts the pref set; real browser tests load pages through the same launch path. |
| Issue #452 | Deferred by decision: no current client needs binary downloads. Revisit if a concrete consumer needs the file contents. |
| Issues #404 and #117 | An external proxy project and a JDownloader integration are separate features. Not included in this compatibility change. |

Fork additions beyond the upstream review: one-shot `wait_for`/`evaluate`/`args` on `/v1` for widget-captcha flows, and the optional Playwright-over-WebSocket mode (`BROWSER_WS_HOST`; the browser launches on demand at the first `GET /ws_endpoint`). Its socket protocol pairs with a `playwright==1.61.0` client (the version `invisible-playwright` 0.63.1 pins for its remote API), and `page.wait_for_function` should be replaced by `evaluate` polling over the socket. Both paths were live-verified end to end on the SUNARP vehicle form (Turnstile token plus a JSON POST with a custom header), returning `cod: 1` for plate CBF268.

Fork decisions only; no upstream issue was closed through this document.
