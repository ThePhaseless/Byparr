"""One offline Firefox + one stdio MCP per QA run. No published network ports."""

import json

import re
import signal
import socket
import subprocess
import sys
from contextlib import redirect_stdout
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from threading import Thread


from invisible_playwright import launch_server

from src.consts import BROWSER_LOCALE, BROWSER_TIMEZONE

ROOT = Path(__file__).resolve().parent
ORIGIN = re.compile(r"http://([a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?)\.localhost:8010", re.ASCII)


def load_sites(root: Path) -> dict[str, bytes]:
    origins = json.loads((root / "sites.json").read_text())
    if not isinstance(origins, list) or not origins:
        raise ValueError("sites.json must be a nonempty array of exact fixture origins")
    sites = {}
    for origin in origins:
        match = ORIGIN.fullmatch(origin) if isinstance(origin, str) else None
        if not match or origin in sites:
            raise ValueError(f"invalid or duplicate fixture origin: {origin!r}")
        page = root / "pages" / f"{match[1]}.html"
        if page.is_symlink() or not page.is_file():
            raise ValueError(f"expected a regular HTML fixture: {page.name}")
        sites[origin] = page.read_bytes()
    return sites


def fixture_handler(sites: dict[str, bytes]):
    class Handler(BaseHTTPRequestHandler):
        def do_GET(self):  # noqa: N802 -- HTTP method hook
            page = sites.get(f"http://{self.headers.get('Host', '')}")
            path = self.path.partition('?')[0]
            if page is not None and path == '/redirect':
                self.send_response(302)
                self.send_header('Location', '/missing')
                self.end_headers()
                return
            if page is not None and path == '/js-redirect':
                page = b"<script>addEventListener('load', () => setTimeout(() => location.replace('/missing'), 50))</script>"
            elif page is not None and path == '/missing':
                self.send_error(404, 'QA missing document')
                return
            elif page is None or path != '/':
                self.send_error(403)
                return
            self.send_response(200)
            self.send_header('Content-Type', 'text/html; charset=utf-8')
            self.send_header('Content-Length', str(len(page)))
            self.end_headers()
            self.wfile.write(page)
    return Handler


def main() -> int:
    # MCP origin checks do not cover redirects. The network namespace is the boundary.
    if {name for _, name in socket.if_nameindex()} != {'lo'}:
        raise SystemExit('QA requires an isolated Linux network namespace with loopback only')
    sites = load_sites(ROOT)
    Path.home().mkdir(parents=True, exist_ok=True)

    signal.signal(signal.SIGTERM, lambda *_: sys.exit(143))
    with ThreadingHTTPServer(('127.0.0.1', 8010), fixture_handler(sites)) as fixtures:
        Thread(target=fixtures.serve_forever, daemon=True).start()
        try:
            # Keep the stdio MCP channel free of browser diagnostics.
            with redirect_stdout(sys.stderr), launch_server(
                host='127.0.0.1', headless=True, virtual_display=False,
                locale=BROWSER_LOCALE or 'en-US', timezone=BROWSER_TIMEZONE or 'UTC',
            ) as browser:
                config = Path.home() / 'mcp.json'
                config.write_text(json.dumps({'browser': {'browserName': 'firefox', 'remoteEndpoint': browser.ws_endpoint}}))
                return subprocess.run([
                    '/app/.venv/bin/playwright', 'mcp',
                    '--config', str(config), '--allowed-origins', ';'.join(sites),
                    '--block-service-workers',
                ], check=False).returncode
        finally:
            fixtures.shutdown()


if __name__ == '__main__':
    sys.exit(main())
