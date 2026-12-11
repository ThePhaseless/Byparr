import asyncio
import contextlib
import os
import time
import unittest
from types import SimpleNamespace

try:
    from fastapi.testclient import TestClient
except Exception:  # pragma: no cover - httpx is present in the Byparr image
    TestClient = None

import src.jsapi as companion



class FakePage:
    def __init__(self) -> None:
        self.closed = False
        self.url = None
        self.waits: list[str] = []
        self.proxy = None
        self.tasks: set = set()

    async def goto(self, url, **kwargs):
        self.tasks.add(asyncio.current_task())
        self.url = url
        if "fail" in url:
            raise RuntimeError("secret goto detail")

    async def wait_for_function(self, script, timeout=None):
        self.waits.append(script)
        if script == "never":
            await asyncio.sleep(3600)

    async def title(self):
        return "Fake title"

    async def evaluate(self, script, arg=None):
        if script == "hang":
            await asyncio.sleep(3600)
        if script == "boom":
            raise RuntimeError("secret evaluate detail")
        if script == "big":
            return "x" * (companion.MAX_RESULT + 32)
        if script == "arg":
            return arg
        return script


class FakeContext:
    async def close(self):
        pass


def factory_for(pages):
    def factory(proxy):
        page = FakePage()
        page.proxy = proxy
        pages.append(page)

        async def gen():
            page.tasks.add(asyncio.current_task())
            try:
                yield SimpleNamespace(page=page, context=FakeContext())
            finally:
                page.tasks.add(asyncio.current_task())
                page.closed = True

        return gen()

    return factory


def make_app(**kwargs):
    pages = []
    kwargs.setdefault("browser_factory", factory_for(pages))
    return companion.create_app(**kwargs), pages


@contextlib.contextmanager
def running(**kwargs):
    app, pages = make_app(**kwargs)
    with TestClient(app) as client:
        yield client, pages


@unittest.skipIf(TestClient is None, "httpx/TestClient not installed")
class CompanionTests(unittest.TestCase):
    def test_unauthenticated_crud(self):
        with running() as (client, pages):
            self.assertEqual(client.get("/health").status_code, 200)
            made = client.post(
                "/sessions",
                json={"url": "https://example.com"},
            )
            self.assertEqual(made.status_code, 200)
            data = made.json()
            self.assertEqual(data["title"], "Fake title")
            self.assertEqual(data["url"], "https://example.com")
            session_id = data["id"]

            evaluated = client.post(
                f"/sessions/{session_id}/evaluate",
                json={"script": "arg", "arg": {"x": 1}},
            )
            self.assertEqual(evaluated.status_code, 200)
            self.assertEqual(evaluated.json(), {"result": {"x": 1}})

            deleted = client.delete(f"/sessions/{session_id}")
            self.assertEqual(deleted.status_code, 204)
            self.assertTrue(pages[0].closed)
            self.assertEqual(len(pages[0].tasks), 1)
            self.assertEqual(
                client.post(
                    f"/sessions/{session_id}/evaluate",
                    json={"script": "1"},
                ).status_code,
                404,
            )

    def test_proxy_and_wait_for(self):
        with running() as (client, pages):
            made = client.post(
                "/sessions",
                json={
                    "url": "http://example.com",
                    "proxy": "socks5://proxy.example:1080",
                    "wait_for": "() => true",
                },
            )
            self.assertEqual(made.status_code, 200)
            self.assertEqual(pages[0].proxy, "socks5://proxy.example:1080")
            self.assertEqual(pages[0].waits, ["() => true"])

    def test_validation_and_body_limits(self):
        with running() as (client, pages):
            bad_payloads = [
                {"url": "ftp://example.com"},
                {"url": "http:///nohost"},
                {"url": "http://user:pass@example.com"},
                {"url": "https://example.com", "proxy": "ftp://proxy.example"},
                {
                    "url": "https://example.com",
                    "proxy": "http://user:pass@proxy.example:1",
                },
                {"url": "https://example.com", "timeout_ms": 120001},
                {
                    "url": "https://example.com",
                    "wait_for": "x" * (companion.MAX_WAIT_FOR + 1),
                },
            ]
            for payload in bad_payloads:
                response = client.post("/sessions", json=payload)
                self.assertEqual(response.status_code, 422, payload)
            self.assertEqual(pages, [])

            oversized = client.post(
                "/sessions",
                content=b"x" * (companion.MAX_BODY + 1),
                headers={"Content-Type": "application/json"},
            )
            self.assertEqual(oversized.status_code, 413)

            chunked = client.post(
                "/sessions",
                content=iter([b"{" + b"x" * 70000, b"y" * 70000]),
                headers={"Content-Type": "application/json"},
            )
            self.assertEqual(chunked.status_code, 413)

            made = client.post(
                "/sessions",
                json={"url": "https://example.com"},
            )
            session_id = made.json()["id"]
            too_long = client.post(
                f"/sessions/{session_id}/evaluate",
                json={"script": "x" * (companion.MAX_SCRIPT + 1)},
            )
            self.assertEqual(too_long.status_code, 422)
            too_big_arg = client.post(
                f"/sessions/{session_id}/evaluate",
                json={
                    "script": "arg",
                    "arg": "x" * (companion.MAX_ARG + 1),
                },
            )
            self.assertEqual(too_big_arg.status_code, 422)

    def test_capacity(self):
        with running(max_sessions=1) as (client, pages):
            first = client.post(
                "/sessions",
                json={"url": "https://example.com"},
            )
            self.assertEqual(first.status_code, 200)
            second = client.post(
                "/sessions",
                json={"url": "https://example.com"},
            )
            self.assertEqual(second.status_code, 409)
            self.assertEqual(len(pages), 1)

            self.assertEqual(
                client.delete(
                    f"/sessions/{first.json()['id']}"
                ).status_code,
                204,
            )
            third = client.post(
                "/sessions",
                json={"url": "https://example.com"},
            )
            self.assertEqual(third.status_code, 200)

    def test_create_failure_cleanup(self):
        with running(max_sessions=1) as (client, pages):
            failed = client.post(
                "/sessions",
                json={"url": "https://fail.example"},
            )
            self.assertEqual(failed.status_code, 502)
            self.assertNotIn("secret", failed.text)
            self.assertTrue(pages[0].closed)

            made = client.post(
                "/sessions",
                json={"url": "https://example.com"},
            )
            self.assertEqual(made.status_code, 200)

    def test_create_timeout_cleanup(self):
        with running(max_sessions=1) as (client, pages):
            timed_out = client.post(
                "/sessions",
                json={
                    "url": "https://example.com",
                    "wait_for": "never",
                    "timeout_ms": 50,
                },
            )
            self.assertEqual(timed_out.status_code, 504)
            self.assertTrue(pages[0].closed)
            replacement = client.post(
                "/sessions",
                json={"url": "https://example.com"},
            )
            self.assertEqual(replacement.status_code, 200)

    def test_evaluate_timeout_closes_and_frees(self):
        with running(max_sessions=1) as (client, pages):
            made = client.post(
                "/sessions",
                json={"url": "https://example.com"},
            )
            session_id = made.json()["id"]
            timed_out = client.post(
                f"/sessions/{session_id}/evaluate",
                json={"script": "hang", "timeout_ms": 50},
            )
            self.assertEqual(timed_out.status_code, 504)
            self.assertTrue(pages[0].closed)
            self.assertEqual(
                client.post(
                    f"/sessions/{session_id}/evaluate",
                    json={"script": "1"},
                ).status_code,
                404,
            )
            replacement = client.post(
                "/sessions",
                json={"url": "https://example.com"},
            )
            self.assertEqual(replacement.status_code, 200)

    def test_evaluate_errors_and_output_limit(self):
        with running() as (client, pages):
            made = client.post(
                "/sessions",
                json={"url": "https://example.com"},
            )
            session_id = made.json()["id"]

            failed = client.post(
                f"/sessions/{session_id}/evaluate",
                json={"script": "boom"},
            )
            self.assertEqual(failed.status_code, 502)
            self.assertNotIn("secret", failed.text)
            self.assertFalse(pages[0].closed)

            ok = client.post(
                f"/sessions/{session_id}/evaluate",
                json={"script": "ok"},
            )
            self.assertEqual(ok.json(), {"result": "ok"})

            big = client.post(
                f"/sessions/{session_id}/evaluate",
                json={"script": "big"},
            )
            self.assertEqual(big.status_code, 413)
            self.assertLess(len(big.content), companion.MAX_RESULT)

    def test_idle_ttl_and_shutdown(self):
        with running(ttl=0.15, max_sessions=1) as (client, pages):
            made = client.post(
                "/sessions",
                json={"url": "https://example.com"},
            )
            session_id = made.json()["id"]
            time.sleep(0.6)
            self.assertTrue(pages[0].closed)
            self.assertEqual(
                client.post(
                    f"/sessions/{session_id}/evaluate",
                    json={"script": "1"},
                ).status_code,
                404,
            )
            replacement = client.post(
                "/sessions",
                json={"url": "https://example.com"},
            )
            self.assertEqual(replacement.status_code, 200)
            self.assertFalse(pages[1].closed)
        self.assertTrue(pages[1].closed)

    def test_env_bounds(self):
        old_ttl = os.environ.get("COMPANION_SESSION_TTL")
        old_max = os.environ.get("COMPANION_MAX_SESSIONS")
        try:
            os.environ["COMPANION_SESSION_TTL"] = "0"
            with self.assertRaises(RuntimeError):
                companion.create_app()
            os.environ["COMPANION_SESSION_TTL"] = "300"
            os.environ["COMPANION_MAX_SESSIONS"] = "99"
            with self.assertRaises(RuntimeError):
                companion.create_app()
        finally:
            if old_ttl is None:
                os.environ.pop("COMPANION_SESSION_TTL", None)
            else:
                os.environ["COMPANION_SESSION_TTL"] = old_ttl
            if old_max is None:
                os.environ.pop("COMPANION_MAX_SESSIONS", None)
            else:
                os.environ["COMPANION_MAX_SESSIONS"] = old_max



if __name__ == "__main__":
    unittest.main()
