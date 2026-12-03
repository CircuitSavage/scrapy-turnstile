"""Peak API client for solving Cloudflare Turnstile.

Kept free of any Scrapy dependency so it can be unit tested and reused
on its own. The HTTP call uses the standard library only.
"""

from __future__ import annotations

import json
import urllib.error
import urllib.request
from typing import Optional

DEFAULT_API_URL = "https://api.peak.fo/solve"

# task_type sent to Peak for the Turnstile widget when a proxy is supplied.
TASK_TURNSTILE = "turnstiletask"
# task_type for the same widget with no proxy. Peak rejects TASK_TURNSTILE
# without a proxy: HTTP 400 "Missing required fields: sitekey, url, proxy".
TASK_TURNSTILE_PROXYLESS = "turnstiletaskproxyless"
# Peak also supports the 5s interstitial via this task_type (proxy required).
TASK_CLOUDFLARE_5S = "cloudflare5stask"


def pick_task_type(proxy: Optional[str], task_type: Optional[str] = None) -> str:
    """Return the Peak task for this call.

    ``None`` follows the proxy. An explicit ``turnstiletask`` with no proxy
    falls back to the proxyless task, since the API refuses that pairing.
    """
    if task_type is None or (task_type == TASK_TURNSTILE and not proxy):
        return TASK_TURNSTILE if proxy else TASK_TURNSTILE_PROXYLESS
    return task_type


class PeakError(RuntimeError):
    """Raised when Peak cannot solve the challenge or the call fails."""


def build_solve_payload(
    sitekey: str,
    url: str,
    proxy: Optional[str] = None,
    task_type: Optional[str] = None,
    app_id: Optional[str] = None,
) -> dict:
    """Build the JSON body for POST https://api.peak.fo/solve.

    ``proxy`` is omitted entirely when not provided, and the task follows it:
    ``turnstiletask`` with a proxy, ``turnstiletaskproxyless`` without.

    ``app_id`` is optional. When set it is sent as ``appId`` so the owner of
    that app id earns Peak's developer revenue share on the solve. It never
    changes the solve result; when unset the payload is unchanged.
    """
    payload = {
        "task_type": pick_task_type(proxy, task_type),
        "sitekey": sitekey,
        "url": url,
    }
    if proxy:
        payload["proxy"] = proxy
    if app_id:
        payload["appId"] = app_id
    return payload


class PeakClient:
    """Thin client around the Peak solve endpoint."""

    def __init__(
        self,
        api_key: str,
        api_url: str = DEFAULT_API_URL,
        proxy: Optional[str] = None,
        timeout: float = 180.0,
        app_id: Optional[str] = None,
    ) -> None:
        if not api_key:
            raise PeakError(
                "No Peak API key. Set PEAK_API_KEY (get a free key at "
                "https://peak.fo)."
            )
        self.api_key = api_key
        self.api_url = api_url
        self.proxy = proxy
        self.timeout = timeout
        self.app_id = app_id

    def _post(self, payload: dict) -> dict:
        """Send the payload to Peak and return the parsed JSON response.

        Isolated so tests can monkeypatch a single method instead of the
        network. Uses only the standard library.
        """
        data = json.dumps(payload).encode("utf-8")
        req = urllib.request.Request(
            self.api_url,
            data=data,
            method="POST",
            headers={
                "Content-Type": "application/json",
                "X-API-Key": self.api_key,
                "User-Agent": "scrapy-turnstile/0.2.3 (+https://github.com/CircuitSavage/scrapy-turnstile)",
            },
        )
        try:
            with urllib.request.urlopen(req, timeout=self.timeout) as resp:
                body = resp.read().decode("utf-8")
        except urllib.error.HTTPError as exc:  # pragma: no cover - network path
            body = exc.read().decode("utf-8", "replace")
        except urllib.error.URLError as exc:  # pragma: no cover - network path
            raise PeakError(f"Peak request failed: {exc}") from exc
        try:
            return json.loads(body)
        except ValueError as exc:  # pragma: no cover - defensive
            raise PeakError(f"Peak returned non-JSON response: {body!r}") from exc

    def solve(
        self,
        sitekey: str,
        url: str,
        proxy: Optional[str] = None,
        task_type: Optional[str] = None,
    ) -> str:
        """Solve a Turnstile challenge and return the token string.

        Raises :class:`PeakError` on failure.
        """
        payload = build_solve_payload(
            sitekey,
            url,
            proxy=proxy or self.proxy,
            task_type=task_type,
            app_id=self.app_id,
        )
        result = self._post(payload)
        if not result.get("success"):
            raise PeakError(result.get("error") or "Peak solve failed")
        token = (result.get("data") or {}).get("token")
        if not token:
            raise PeakError("Peak response missing data.token")
        return token
