"""Pure functions turning raw OLX.kz JSON into ``market_sources.base`` models.

No I/O — every function takes a plain ``dict`` (already ``.json()``-decoded) and
returns models or plain dicts. On OLX a "product" *is* a single classified listing
(one offer per ad), and there are no product reviews. Condition (новый/б-у) and
seller type live in the offer's ``params``/``business`` fields; since ``RawProduct``
has no such fields they are surfaced via ``parse_specs`` under the ``"condition"``
and ``"seller_type"`` keys.
"""

import html
import re
from typing import Any

from market_sources.base import RawOffer, RawProduct

SOURCE = "olx"


def _param(offer: dict, key: str) -> dict[str, Any] | None:
    for param in offer.get("params") or []:
        if param.get("key") == key:
            value = param.get("value")
            return value if isinstance(value, dict) else None
    return None


def _price(offer: dict) -> float | None:
    price = _param(offer, "price")
    if not price:
        return None
    raw = price.get("value")
    return float(raw) if isinstance(raw, (int, float)) else None


def _images(offer: dict) -> list[str]:
    """Every listing photo with its size placeholders resolved, in payload order.

    A photo entry with no `link` is dropped rather than kept as a hole: the
    consumer indexes views by position and a None would break that count.
    """
    urls = []
    for photo in offer.get("photos") or []:
        link = photo.get("link")
        if not link:
            continue
        width = photo.get("width") or 800
        height = photo.get("height") or 600
        urls.append(link.replace("{width}", str(width)).replace("{height}", str(height)))
    return urls


def _city(offer: dict) -> str | None:
    # Top-level city/region are always null on OLX; real values live in `location`.
    city = (offer.get("location") or {}).get("city") or {}
    return city.get("name")


def _condition(offer: dict) -> str | None:
    state = _param(offer, "state")
    if not state:
        return None
    return state.get("label") or state.get("key")


def _seller_type(offer: dict) -> str | None:
    """The seller type the listing states; None when it says nothing (not "private")."""
    user = offer.get("user") or {}
    if user.get("seller_type"):
        return str(user["seller_type"])
    return "business" if offer.get("business") else None


def _description(offer: dict) -> str | None:
    """The ad text without markup: OLX sends it as HTML with ``<br />`` line breaks."""
    raw = re.sub(r"<br\s*/?>", "\n", offer.get("description") or "", flags=re.IGNORECASE)
    text = html.unescape(re.sub(r"<[^>]+>", "", raw))
    lines = (" ".join(line.split()) for line in text.splitlines())
    return "\n".join(line for line in lines if line) or None


def _offer_to_product(offer: dict) -> RawProduct | None:
    offer_id = offer.get("id")
    title = offer.get("title")
    if not offer_id or not title:
        return None
    images = _images(offer)
    return RawProduct(
        source=SOURCE,
        product_id=str(offer_id),
        title=title,
        price=_price(offer),
        url=offer.get("url"),
        image_url=images[0] if images else None,
        image_urls=images,
    )


def parse_search(payload: dict) -> list[RawProduct]:
    """Parse an ``/api/v1/offers/`` search response into ``RawProduct``s."""
    products = []
    for offer in payload.get("data") or []:
        product = _offer_to_product(offer)
        if product is not None:
            products.append(product)
    return products


def parse_offer(offer: dict) -> list[RawOffer]:
    """Turn a single OLX listing into a one-element ``RawOffer`` list.

    Each OLX ad is its own offer; the seller/price come straight from the ad.
    Returns ``[]`` if the listing has no price (e.g. "договорная"/service ads).
    """
    offer_id = offer.get("id")
    price = _price(offer)
    if not offer_id or price is None:
        return []
    user = offer.get("user") or {}
    return [
        RawOffer(
            source=SOURCE,
            product_id=str(offer_id),
            seller=user.get("name") or user.get("company_name"),
            price=float(price),
            city=_city(offer),
            merchant_id=str(user["id"]) if user.get("id") else None,
        )
    ]


def parse_specs(offer: dict) -> dict[str, str]:
    """Extract condition, seller type, city and the ad text as a flat dict."""
    specs: dict[str, str] = {}
    condition = _condition(offer)
    if condition:
        specs["condition"] = condition
    seller_type = _seller_type(offer)
    if seller_type:
        specs["seller_type"] = seller_type
    city = _city(offer)
    if city:
        specs["city"] = city
    description = _description(offer)
    if description:
        specs["description"] = description
    return specs


__all__ = ["SOURCE", "parse_offer", "parse_search", "parse_specs"]
