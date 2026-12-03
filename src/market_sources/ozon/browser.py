"""Long-lived headless Chromium session for ozon.kz composer-api access.

Ported from ``ozon-mcp-server/src/browser.js`` (MIT) via buy-smarter. A single
Chromium context passes Ozon's anti-bot (Variti) challenge once on first use and
is reused for the whole process; requests hit the internal ``composer-api`` JSON
endpoint.

**Key ozon.kz difference**: the in-page ``fetch()`` transport the ozon.ru
reference uses is blocked on ozon.kz ("TypeError: Failed to fetch"). Requests
therefore go through ``page.goto()`` navigation to the composer-api URL, reading
the JSON off the document body. Navigations mutate the shared page, so they are
serialized — which is exactly what
:class:`market_sources.playwright_session.BrowserSession` provides; this module
only adds the challenge check and the URL shape.
"""

from __future__ import annotations

import json
import os
import re
from pathlib import Path
from typing import Any
from urllib.parse import quote

from market_sources.playwright_session import (
    BrowserSession,
    BrowserSessionError,
    NavBlocked,
    SessionExpired,
)

BASE_URL = "https://www.ozon.kz"
BASE_URL_ENV_VAR = "OZON_BASE_URL"
STATE_PATH_ENV_VAR = "OZON_STATE_PATH"
DEFAULT_STATE_PATH = Path.home() / ".config" / "market_sources" / "ozon_state.json"
CHALLENGE_WAIT_MS = 15000  # let the JS challenge set cookies on first home load

# Only challenge-page phrases: a bare "доступ" also matches "Доступные цены…".
# In-page POST: [status, body]; status 0 when fetch itself throws.
_POST_JS = """async ([path, body, timeoutMs]) => {
  try {
    const r = await fetch(path, {
      method: 'POST', body, headers: {'content-type': 'application/json'},
      signal: AbortSignal.timeout(timeoutMs),
    });
    return [r.status, await r.text()];
  } catch (e) { return [0, String(e)]; }
}"""

_ANTIBOT_RE = re.compile(r"antibot|доступ\w* ограничен|ограничен\w* доступ|нет доступа", re.I)


class OzonError(BrowserSessionError):
    """Raised when Ozon returns a status that a relaunch cannot fix."""


def ozon_state_path() -> Path:
    """Where the Ozon session is saved: ``$OZON_STATE_PATH`` or the default file."""
    raw = os.environ.get(STATE_PATH_ENV_VAR)
    return Path(raw).expanduser() if raw else DEFAULT_STATE_PATH


class OzonBlocked(NavBlocked, OzonError):
    """Ozon answered a blocked status (401/403/429/5xx...) after retries."""


class OzonSessionExpired(SessionExpired, OzonBlocked):
    """The saved Ozon session was rejected: refresh it with ``OzonBrowser.bootstrap``."""


class OzonBrowser(BrowserSession):
    """Reusable Chromium session issuing composer-api navigations."""

    error_class = OzonError
    blocked_class = OzonBlocked
    expired_class = OzonSessionExpired

    def __init__(
        self, base_url: str | None = None, state_path: Path | None = None, **kwargs: Any
    ) -> None:
        # Saved session is used only when its file exists; otherwise anonymous.
        if state_path is None:
            default = ozon_state_path()
            state_path = default if default.exists() else None
        super().__init__(state_path=state_path, **kwargs)
        self.base = (base_url or os.environ.get(BASE_URL_ENV_VAR) or BASE_URL).rstrip("/")

    async def prepare_page(self, page: Any) -> None:
        """Load the home page and wait out the Variti challenge.

        NOTE: images/css/fonts must NOT be route-blocked — the challenge loads
        its assets through them, and blocking makes Ozon answer 403 (which is why
        ``BrowserSession`` has no blocking to begin with).
        """
        await page.goto(f"{self.base}/", wait_until="domcontentloaded", timeout=self.nav_timeout_ms)
        await page.wait_for_timeout(CHALLENGE_WAIT_MS)
        title = await page.title()
        if _ANTIBOT_RE.search(title or ""):
            raise OzonError(f"anti-bot challenge not passed (title: {title!r})")

    async def bootstrap(self, probe_url: str | None = None, **kwargs: Any) -> bool:
        """Save a session; the file defaults to :func:`ozon_state_path`, the probe to the API.

        Works on a fresh machine too: with no state file yet the browser was built
        anonymous, so the first save picks the default path.
        """
        if self.state_path is None:
            self.state_path = ozon_state_path()
        return await super().bootstrap(probe_url or self.composer_url("/"), **kwargs)

    def composer_url(self, path: str) -> str:
        """The composer-api JSON URL for a site ``path`` (e.g. ``/search/?text=x``)."""
        return f"{self.base}/api/composer-api.bx/page/json/v2?url=" + quote(path, safe="")

    async def fetch_json(self, path: str, retries: int = 1) -> dict:
        """Fetch a composer-api page for ``path`` and return the decoded JSON."""
        text = await self.fetch_text(self.composer_url(path), retries=retries)
        return _decode(text)

    async def post_json(self, path: str, payload: dict) -> dict:
        """POST ``payload`` as JSON to a same-origin API ``path`` from inside the page.

        This is how the PDP fills an async widget (``webDelivery``). ``path`` stays relative:
        the page lives on ``ozon.kz`` while ``base`` may be ``www.ozon.kz``, and the
        cross-origin fetch fails ("Failed to fetch"), as does ``page.request`` (405).
        """
        async with self._lock:
            self._reset_idle()
            await self._ensure_ready()
            args = [path, json.dumps(payload), self.nav_timeout_ms]
            try:
                status, text = await self._page.evaluate(_POST_JS, args)
            except Exception as err:  # noqa: BLE001 — a closed page or crashed browser
                raise OzonError(f"in-page POST to {path} failed: {err}") from err
        if status == 0:
            raise OzonError(f"in-page POST to {path} failed: {text}")
        if status != 200:
            raise self._classify(status, path)
        return _decode(text)


def _decode(text: str) -> dict:
    try:
        return json.loads(text)
    except json.JSONDecodeError as exc:  # an HTML challenge/error page, not JSON
        raise OzonError(f"composer-api returned non-JSON ({len(text)} chars)") from exc


__all__ = [
    "BASE_URL",
    "CHALLENGE_WAIT_MS",
    "OzonBlocked",
    "OzonBrowser",
    "OzonError",
    "OzonSessionExpired",
    "ozon_state_path",
]
