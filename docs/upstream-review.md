# Upstream review — 2026-12-11

Reviewed the open [pull requests](https://github.com/ThePhaseless/Byparr/pulls) and [issues](https://github.com/ThePhaseless/Byparr/issues) against the ByparrPlus offline QA branch. Numbers below refer to **ThePhaseless/Byparr**. These are fork decisions; no upstream issue was closed.

| Upstream | Fork decision |
| --- | --- |
| PR #466 | Adapted the startup optimization: skip the eager GeoIP work when timezone and locale are both explicit. No global changes to the browser library; launch-time lookups remain its responsibility. Tests cover explicit, automatic and blank settings. |
| PR #450 | Refreshed the dependencies against published releases. GitHub Actions use verified release tags (including `docker/login-action@v4.8.0`), not commit SHAs; Docker image digest pins are separate. |
| PR #425 / issue #411 | Added local IPv4/IPv6 API bind diagnostics, verified with `/docs` on loopback. Did not adopt the proposed system-wide IPv6 change or its third-party site guidance. |
| Issues #462 and #455 | Added a PID check after each pair of HTTP requests and after HTTP/WS shutdown, inside the container while it is still running. **Investigation approved, not yet run:** under sustained local load, track process count, memory, swap and disk I/O together and after traffic stops. The short cleanup checks passed, but do not establish that #455 and #462 share a cause. |
| Issue #467 | Already addressed on the fork base: the existing instructions explicitly say not to mount a tmpfs over `/cache` (upstream `c18a7aa`). No new patch. |
| PR #435 | Deferred `waitInSeconds`: the proposed sleep can exceed the caller's remaining `maxTimeout`. Not needed to wait for a DOM condition through ordinary Playwright. |
| PRs #457 and #463 | Adopted #463: `request.post` goes through the solver browser, rewriting only the first main-frame navigation as a URL-encoded form POST so challenges still solve; no retries or redirect replay. The body is validated before the browser launches and unsupported commands get 422. The overlapping #457 browser/cookie changes were not imported. |
| Issue #419 | Deferred by decision: one reported site-specific timeout, without a confirmed cause. Leave global timeouts unchanged. Revisit if a client needs the site or the failure reproduces on a controlled local page. |
| PR #458 | No change to the detection logic in this fork. |
| PR #460 | The proposed ARM64 artifact is for `firefox-58`, not the `firefox-73` engine paired with this lock. No ARM64 certification. |
| PR #465 / issue #453 | Implemented the issue without merging the PR: keep HTTP 200 for a successful fetch, but report the final document status using public Playwright events. Verified direct 404, HTTP redirect to 404 and JavaScript navigation to 404 in offline Firefox; tested the installed `byparr-tools` client before and after for direct and HTTP-redirect cases. |
| PR #441 | Combines protocol selection, concurrency and launcher changes. No isolated performance measurement that justifies replacing the tested lifecycle. |
| PRs #448 and #454 / issue #26 | Upgraded to Python 3.15, refreshed the lock with `uv lock --upgrade`, and tested the new browser stack against the local fixture. The dashboard itself has no code to merge. |
| Issue #459 | **Approved requirement: no Firefox telemetry**, for both HTTP and WebSocket launches, including networked deployments. Implementation is pending the consolidated plan. Acceptance: in a controlled network test, ordinary page loads work through both paths without telemetry DNS lookups or upload attempts. Blocking all egress in offline QA is not proof. |
| Issue #452 | Deferred by decision: no current client needs binary downloads. Revisit if a concrete consumer needs the file contents. |
| Issues #404 and #117 | An external proxy project and a JDownloader integration are separate features. Not included in this compatibility change. |

Fork decisions only; no upstream issue was closed through this document.
