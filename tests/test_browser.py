"""Gentle mode against a local HTTP server: navigation spacing, 429 by status and by text, pause and reload.
Needs Playwright's Chromium (python -m playwright install chromium); skipped otherwise."""
import asyncio
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import pytest

from autoapply.browser import Browser, RateLimited

state = {"limited": False}


class Handler(BaseHTTPRequestHandler):
    def log_message(self, *a):
        pass

    def do_GET(self):
        if self.path.startswith("/job") and state["limited"]:
            body = b"<html><body><h1>429</h1>Too Many Requests</body></html>"
            self.send_response(429)
            self.send_header("Retry-After", "1")
        elif self.path.startswith("/soft") and state["limited"]:
            body = "<html><body>429 — Слишком много запросов</body></html>".encode()
            self.send_response(200)
        else:
            body = b"<html><body><h1>Vacancy</h1><p>Real text.</p></body></html>"
            self.send_response(200)
        self.send_header("Content-Type", "text/html; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)


@pytest.fixture(scope="module")
def server():
    srv = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    yield f"http://127.0.0.1:{srv.server_address[1]}"
    srv.shutdown()


def test_gentle_mode(server, tmp_path):
    async def main():
        Browser.RATE_MIN_PAUSE = 1.0
        b = Browser(tmp_path / "profile", headless=True, host_gap={"127.0.0.1": 1.0})
        try:
            await b.start()
        except Exception as e:
            pytest.skip(f"Chromium is not available: {e}")
        try:
            p = await b.new_page()
            t0 = time.monotonic()
            for path in ("/a", "/b", "/c"):
                await p.goto(server + path)
            assert time.monotonic() - t0 >= 1.8  # three navigations at least 1 s apart
            state["limited"] = True
            await p.goto(server + "/job1")
            assert b.page_status.get(p) == 429 and b.cooldown("127.0.0.1") > 0
            with pytest.raises(RateLimited):
                await b.check_page(p)
            state["limited"] = False
            await asyncio.sleep(b.cooldown("127.0.0.1") + 0.2)
            await b.check_page(p)  # the pause is over → reloaded, the page is fine
            assert "Vacancy" in await p.inner_text("body")
            state["limited"] = True
            await p.goto(server + "/soft")
            assert await b.looks_rate_limited(p)
        finally:
            state["limited"] = False
            await b.stop()

    asyncio.run(main())
