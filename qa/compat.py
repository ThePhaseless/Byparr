"""Black-box tests for ByparrPlus: real HTTP and WebSocket clients, loopback only."""
import json
import socket
import subprocess
import sys
import time
from contextlib import closing
from http.server import ThreadingHTTPServer
from pathlib import Path
from threading import Thread
from urllib.error import HTTPError, URLError
from urllib.request import Request, urlopen

from qa.run import ROOT, fixture_handler, load_sites

URL = 'http://example.localhost:8010/'
BASE = 'http://127.0.0.1:8191'


def api(path, data=None):
    req = Request(BASE + path, data=None if data is None else json.dumps(data).encode(),
                  headers={'Content-Type': 'application/json'})
    with urlopen(req, timeout=75) as resp:
        assert resp.status == 200, resp.status
        return json.load(resp)


def pids() -> set[str]:
    return {p.name for p in Path('/proc').iterdir() if p.name.isdecimal()}


def check_cleanup(baseline: set[str]) -> None:
    # This runs in a private PID namespace; include zombies, not just live Firefox processes.
    deadline = time.monotonic() + 15
    while extra := pids() - baseline:
        if time.monotonic() >= deadline:
            raise AssertionError(f'child PIDs left behind: {sorted(extra)}')
        time.sleep(.1)
    print('PASS process cleanup: no extra PIDs', flush=True)


def legacy():
    with subprocess.Popen([sys.executable, '-m', 'uvicorn', 'main:app', '--host', '127.0.0.1', '--port', '8191']) as server:
        try:
            for _ in range(200):
                if server.poll() is not None:
                    raise RuntimeError('Byparr exited before accepting HTTP')
                try:
                    api('/openapi.json')
                    break
                except URLError:
                    time.sleep(.2)
            else:
                raise TimeoutError('Byparr did not accept HTTP')
            baseline = pids()
            for cycle in (1, 2):
                envelope = api('/v1', {'cmd': 'request.get', 'url': URL, 'maxTimeout': 30000})
                sol = envelope['solution']
                assert envelope['status'] == 'ok' and sol['url'] == URL and sol['status'] == 200, envelope
                assert '<h1>Example Domain</h1>' in sol['response'] and 'text/html' in sol['contentType'], sol
                rows = api('/load', {'urls': [URL]})
                assert len(rows) == 1 and rows[0]['metadata']['source'] == URL and 'Local QA fixture' in rows[0]['page_content'], rows
                print(f'PASS HTTP cycle {cycle}: /v1 returned fixture HTML; /load returned fixture text and source URL', flush=True)
                check_cleanup(baseline)
            for path in ('missing', 'redirect', 'js-redirect'):
                envelope = api('/v1', {'url': URL + path})
                sol = envelope['solution']
                assert envelope['status'] == 'ok' and sol['status'] == 404, (path, sol['url'], sol['status'])
                assert sol['url'] == URL + 'missing' and 'QA missing document' in sol['response'], sol
                print(f'PASS /{path}: API 200, final document 404', flush=True)
            try:
                api('/js/sessions', {'url': URL})
            except HTTPError as exc:
                assert exc.code == 404, exc.code
            else:
                raise AssertionError('standalone ByparrPlus still exposes /js/sessions')
            print('PASS standalone: POST /js/sessions is absent (404)', flush=True)
        finally:
            server.terminate()
            try:
                server.wait(timeout=10)
            except subprocess.TimeoutExpired:
                server.kill()
                raise


def websocket():
    from invisible_playwright import launch_server
    from playwright.sync_api import sync_playwright

    with launch_server(host='127.0.0.1', headless=True, virtual_display=False, locale='en-US', timezone='UTC') as server, sync_playwright() as client:
        for cycle in (1, 2):
            with closing(client.firefox.connect(server.ws_endpoint, timeout=15000)) as browser, closing(browser.new_context()) as context:
                page = context.new_page()
                response = page.goto(URL, timeout=15000)
                assert response and response.status == 200 and page.title() == 'Example Domain', page.url
                assert page.evaluate("localStorage.getItem('qa')") is None
                page.locator('#name').fill('QA', timeout=5000)
                page.locator('#save').click(timeout=5000)
                assert page.locator('output').inner_text() == 'Saved: QA'
                page.evaluate("localStorage.setItem('qa', 'used')")
                print(f'PASS WebSocket connection {cycle}: HTTP 200, fresh storage, title, fill, click, Saved: QA', flush=True)


if __name__ == '__main__':
    mode, = sys.argv[1:]
    if mode not in {'http', 'ws'} or {n for _, n in socket.if_nameindex()} != {'lo'}:
        raise SystemExit('usage: qa.compat http|ws in the loopback-only QA service')
    Path.home().mkdir(parents=True, exist_ok=True)
    sites = load_sites(ROOT)
    assert URL.rstrip('/') in sites
    baseline = pids()
    with ThreadingHTTPServer(('127.0.0.1', 8010), fixture_handler(sites)) as fixture:
        Thread(target=fixture.serve_forever, daemon=True).start()
        try:
            websocket() if mode == 'ws' else legacy()
        finally:
            fixture.shutdown()
    check_cleanup(baseline)
    events = Path('/sys/fs/cgroup/pids.events')
    if events.is_file():
        assert dict(line.split() for line in events.read_text().splitlines())['max'] == '0', 'PID limit reached'
