"""``ProductSource`` implementation for Ozon.kz."""

import logging
import time
from datetime import date, datetime
from typing import Protocol
from urllib.parse import quote
from zoneinfo import ZoneInfo

from market_sources.base import RawOffer, RawProduct, RawReview
from market_sources.ozon.browser import OzonBrowser, OzonError
from market_sources.ozon.parse import (
    delivery_widget,
    parse_delivery,
    parse_offer,
    parse_reviews,
    parse_search,
    parse_specs,
)


def product_path(product_id: str) -> str:
    """Site path for a product. A bare sku resolves its slug server-side."""
    product = str(product_id).strip()
    if product.startswith("/product/"):
        return product if product.endswith("/") else f"{product}/"
    return f"/product/{product}/"


def search_path(query: str, budget: int | None = None) -> str:
    """Site path for a search query, price-capped at ``budget`` when given.

    Without the cap Ozon ranks by relevance and a cheap-budget query gets a
    first page priced entirely above it.
    """
    path = f"/search/?text={quote(query)}&from_global=true"
    if budget is not None:
        path += f"&currency_price={quote(f'0.000;{budget}.000')}"
    return path


log = logging.getLogger(__name__)

DELIVERY_TIMEZONE = "Asia/Almaty"


def almaty_today() -> date:
    """Today in Almaty: the day Ozon's "Завтра" counts from."""
    return datetime.now(ZoneInfo(DELIVERY_TIMEZONE)).date()


def widget_path(state_id: str) -> str:
    """Site path that fills one async widget of a page."""
    return f"/api/composer-api.bx/widget/json/v2?widgetStateId={quote(state_id, safe='')}"


# offers() and specs() read the same product page; one fetch serves both within this window.
PRODUCT_PAGE_TTL_S = 60.0


class OzonBrowserLike(Protocol):
    """What ``OzonSource`` calls on its browser: ``OzonBrowser``, or a stand-in."""

    async def fetch_json(self, path: str) -> dict: ...

    async def post_json(self, path: str, payload: dict) -> dict: ...

    async def aclose(self) -> None: ...


class OzonSource:
    """Marketplace adapter for Ozon.kz, wiring ``OzonBrowser`` + ``parse``.

    Ozon.kz serves a single region (no Kaspi-style ``city`` param), so ``city``
    is accepted for interface parity but ignored. ``delivery=True`` makes ``offers`` read the
    delivery date too: one more request per product, so a search leaves it off.
    """

    name = "ozon"

    def __init__(
        self,
        browser: OzonBrowserLike | None = None,
        *,
        base_url: str | None = None,
        delivery: bool = False,
    ) -> None:
        self._browser: OzonBrowserLike = browser or OzonBrowser(base_url=base_url)
        self._delivery = delivery
        self._product_page: tuple[str, float, dict] | None = None  # path, fetched at, payload

    async def _product(self, product_id: str) -> dict:
        """The product page payload, reusing the last fetch of the same path for a minute."""
        path = product_path(product_id)
        now = time.monotonic()
        cached = self._product_page
        if cached and cached[0] == path and now - cached[1] < PRODUCT_PAGE_TTL_S:
            return cached[2]
        payload = await self._browser.fetch_json(path)
        self._product_page = (path, now, payload)
        return payload

    async def search(
        self, query: str, city: str | None = None, budget: int | None = None
    ) -> list[RawProduct]:
        """Search Ozon.kz for products matching ``query``, priced up to ``budget``."""
        payload = await self._browser.fetch_json(search_path(query, budget))
        return parse_search(payload)

    async def offers(self, product_id: str) -> list[RawOffer]:
        """Return the single PDP offer for ``product_id`` (Ozon has no seller list)."""
        payload = await self._product(product_id)
        offer = parse_offer(payload, product_id)
        if offer is None:
            return []
        widget = delivery_widget(payload) if self._delivery and offer.in_stock else None
        if widget is None:
            return [offer]
        try:
            answer = await self._browser.post_json(widget_path(widget[0]), {"asyncData": widget[1]})
        except OzonError as exc:  # the date is extra: the price stands without it
            log.warning("ozon delivery of %s not read: %r", product_id, exc)
            return [offer]
        text, day = parse_delivery(answer.get("state") or {}, almaty_today())
        return [offer.model_copy(update={"delivery": text, "delivery_date": day})]

    async def reviews(self, product_id: str) -> list[RawReview]:
        """Return user reviews for ``product_id``."""
        payload = await self._browser.fetch_json(f"{product_path(product_id)}reviews/")
        return parse_reviews(payload, product_id)

    async def specs(self, product_id: str) -> dict[str, str]:
        """Return raw specification key/value pairs for ``product_id``."""
        payload = await self._product(product_id)
        return parse_specs(payload)

    async def aclose(self) -> None:
        """Tear down the underlying browser session."""
        await self._browser.aclose()


__all__ = [
    "OzonBrowserLike",
    "OzonSource",
    "almaty_today",
    "product_path",
    "search_path",
    "widget_path",
]
