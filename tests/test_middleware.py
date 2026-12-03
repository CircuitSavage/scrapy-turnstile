"""Tests for scrapy-turnstile.

No Scrapy and no network required: Peak's HTTP layer is monkeypatched and the
Scrapy Request/Response are minimal fakes. Run with:

    python -m unittest discover -s tests -v
"""

import os
import sys
import unittest
from unittest import mock
from urllib.parse import parse_qs

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from scrapy_turnstile.detect import extract_sitekey, is_turnstile_challenge
from scrapy_turnstile.middleware import (
    META_SOLVED,
    META_TOKEN,
    TurnstileMiddleware,
)
from scrapy_turnstile.peak import PeakClient, build_solve_payload

TARGET_URL = "https://shop.example.com/checkout"
SITEKEY = "0x4AAAAAAABkMYinukE8nzYS"
TEST_TOKEN = "XXXX.TEST"

CHALLENGE_HTML = f"""
<!doctype html><html><head><title>Just a moment...</title></head>
<body>
  <div class="cf-turnstile" data-sitekey="{SITEKEY}" data-callback="onSolve"></div>
  <script src="https://challenges.cloudflare.com/turnstile/v0/api.js"></script>
</body></html>
"""

REAL_HTML = "<html><body><h1>Welcome to the shop</h1></body></html>"


class FakeHeaders(dict):
    """Behaves enough like scrapy.http.Headers for the middleware."""


class FakeResponse:
    def __init__(self, url, status, text):
        self.url = url
        self.status = status
        self.text = text
        self.body = text.encode("utf-8")


class FakeRequest:
    """Minimal stand-in for scrapy.Request."""

    def __init__(
        self,
        url,
        method="GET",
        body=b"",
        headers=None,
        meta=None,
        callback=None,
        errback=None,
        dont_filter=False,
    ):
        self.url = url
        self.method = method
        self.body = body
        self.headers = headers or FakeHeaders()
        self.meta = meta or {}
        self.callback = callback
        self.errback = errback
        self.dont_filter = dont_filter


def _parse_captured(mock_post):
    """Return the payload dict passed to PeakClient._post."""
    args, _ = mock_post.call_args
    return args[0]


class DetectionTests(unittest.TestCase):
    def test_detects_challenge(self):
        self.assertTrue(is_turnstile_challenge(CHALLENGE_HTML, status=403))

    def test_ignores_real_page(self):
        self.assertFalse(is_turnstile_challenge(REAL_HTML, status=200))

    def test_extracts_sitekey(self):
        self.assertEqual(extract_sitekey(CHALLENGE_HTML), SITEKEY)

    def test_no_sitekey_on_real_page(self):
        self.assertIsNone(extract_sitekey(REAL_HTML))


class PayloadTests(unittest.TestCase):
    def test_body_shape(self):
        payload = build_solve_payload(SITEKEY, TARGET_URL)
        self.assertEqual(payload["task_type"], "turnstiletaskproxyless")
        self.assertEqual(payload["sitekey"], SITEKEY)
        self.assertEqual(payload["url"], TARGET_URL)
        self.assertNotIn("proxy", payload)

    def test_proxy_included_when_set(self):
        payload = build_solve_payload(SITEKEY, TARGET_URL, proxy="http://p:1")
        self.assertEqual(payload["proxy"], "http://p:1")
        self.assertEqual(payload["task_type"], "turnstiletask")

    def test_explicit_turnstiletask_without_proxy_falls_back(self):
        """Peak answers HTTP 400 to turnstiletask with no proxy."""
        payload = build_solve_payload(
            SITEKEY, TARGET_URL, task_type="turnstiletask"
        )
        self.assertEqual(payload["task_type"], "turnstiletaskproxyless")

    def test_other_task_types_pass_through(self):
        payload = build_solve_payload(
            SITEKEY, TARGET_URL, proxy="http://p:1", task_type="cloudflare5stask"
        )
        self.assertEqual(payload["task_type"], "cloudflare5stask")

    def test_client_proxy_selects_proxied_task(self):
        client = PeakClient(api_key="pk_test", proxy="http://p:1")
        with mock.patch.object(
            PeakClient,
            "_post",
            return_value={"success": True, "data": {"token": TEST_TOKEN}},
        ) as mock_post:
            client.solve(SITEKEY, TARGET_URL)
        sent = _parse_captured(mock_post)
        self.assertEqual(sent["task_type"], "turnstiletask")
        self.assertEqual(sent["proxy"], "http://p:1")

    def test_sitekey_found_after_render_explicit(self):
        html = (
            "<script>turnstile.render('#w', {render: \"explicit\", "
            "sitekey: \"%s\"})</script>" % SITEKEY
        )
        self.assertEqual(extract_sitekey(html), SITEKEY)

    def test_app_id_absent_by_default(self):
        payload = build_solve_payload(SITEKEY, TARGET_URL)
        self.assertNotIn("appId", payload)

    def test_app_id_included_when_set(self):
        payload = build_solve_payload(SITEKEY, TARGET_URL, app_id="app_123")
        self.assertEqual(payload["appId"], "app_123")

    def test_client_sends_app_id(self):
        """PeakClient forwards its app_id into the solved payload as appId."""
        client = PeakClient(api_key="pk_test", app_id="app_123")
        with mock.patch.object(
            PeakClient,
            "_post",
            return_value={"success": True, "data": {"token": TEST_TOKEN}},
        ) as mock_post:
            client.solve(SITEKEY, TARGET_URL)
        self.assertEqual(_parse_captured(mock_post)["appId"], "app_123")

    def test_client_omits_app_id_when_unset(self):
        client = PeakClient(api_key="pk_test")
        with mock.patch.object(
            PeakClient,
            "_post",
            return_value={"success": True, "data": {"token": TEST_TOKEN}},
        ) as mock_post:
            client.solve(SITEKEY, TARGET_URL)
        self.assertNotIn("appId", _parse_captured(mock_post))


class MiddlewareFlowTests(unittest.TestCase):
    def _middleware(self, client):
        return TurnstileMiddleware(
            api_key="pk_test",
            client=client,
            request_cls=FakeRequest,
        )

    def test_full_solve_flow(self):
        """Detect -> POST correct body to Peak -> retry Request with token."""
        client = PeakClient(api_key="pk_test")

        with mock.patch.object(
            PeakClient,
            "_post",
            return_value={"success": True, "data": {"token": TEST_TOKEN}},
        ) as mock_post:
            mw = self._middleware(client)
            request = FakeRequest(url=TARGET_URL)
            response = FakeResponse(TARGET_URL, 403, CHALLENGE_HTML)

            result = mw.process_response(request, response, spider=None)

            # (b) Peak was called with the correct body.
            self.assertTrue(mock_post.called)
            payload = _parse_captured(mock_post)
            self.assertEqual(payload["task_type"], "turnstiletaskproxyless")
            self.assertEqual(payload["sitekey"], SITEKEY)
            self.assertEqual(payload["url"], TARGET_URL)

        # (c) A retry Request was produced carrying the token.
        self.assertIsInstance(result, FakeRequest)
        self.assertEqual(result.url, TARGET_URL)
        self.assertEqual(result.method, "POST")
        self.assertEqual(result.meta[META_TOKEN], TEST_TOKEN)
        self.assertTrue(result.meta[META_SOLVED])
        # Token is injected as the cf-turnstile-response form field.
        form = parse_qs(result.body.decode("utf-8"))
        self.assertEqual(form["cf-turnstile-response"], [TEST_TOKEN])

    def test_real_page_passes_through(self):
        client = PeakClient(api_key="pk_test")
        with mock.patch.object(PeakClient, "_post") as mock_post:
            mw = self._middleware(client)
            request = FakeRequest(url=TARGET_URL)
            response = FakeResponse(TARGET_URL, 200, REAL_HTML)
            result = mw.process_response(request, response, spider=None)
        self.assertIs(result, response)
        self.assertFalse(mock_post.called)

    def test_solved_request_not_reprocessed(self):
        """A response for an already-solved request is passed through."""
        client = PeakClient(api_key="pk_test")
        with mock.patch.object(PeakClient, "_post") as mock_post:
            mw = self._middleware(client)
            request = FakeRequest(url=TARGET_URL, meta={META_SOLVED: True})
            response = FakeResponse(TARGET_URL, 403, CHALLENGE_HTML)
            result = mw.process_response(request, response, spider=None)
        self.assertIs(result, response)
        self.assertFalse(mock_post.called)

    def test_solve_returns_token_from_client(self):
        """PeakClient.solve unwraps data.token from the mocked response."""
        client = PeakClient(api_key="pk_test")
        with mock.patch.object(
            PeakClient,
            "_post",
            return_value={"success": True, "data": {"token": TEST_TOKEN}},
        ):
            token = client.solve(SITEKEY, TARGET_URL)
        self.assertEqual(token, TEST_TOKEN)


if __name__ == "__main__":
    unittest.main(verbosity=2)
