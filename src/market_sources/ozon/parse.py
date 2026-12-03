"""Pure parsers over Ozon composer-api JSON — no browser, no network.

Ported from ``ozon-mcp-server/src/parse.js`` (MIT) via buy-smarter. Every
function takes an already-decoded composer-api page ``dict`` and returns
``market_sources.base`` models, so it is unit-testable against saved samples.
Widget lookups match on the widget NAME (the part before the first "-" in a
``widgetStates`` key), so ``webPrice`` never matches ``webPriceDecreasedCompact``.
"""

import json
import logging
import re
from datetime import UTC, date, datetime, timedelta

from market_sources.base import RawOffer, RawProduct, RawReview

log = logging.getLogger(__name__)

SOURCE = "ozon"
BASE_URL = "https://www.ozon.kz"

# ozon.kz search tiles carry two priceV2 blocks: an installment price
# ("1 216 ₸ × 12 мес") and the real price. Skip installment texts.
_INSTALLMENT_RE = re.compile(r"мес|×|/")
_BADGE_RE = re.compile(
    r"^(стало дешевле|оригинал|хит|новинка|акция|распродажа|выбор|"
    r"бестселлер|ozon|premium|самовывоз|скидка)",
    re.I,
)


def _widget(page: dict, name: str) -> dict | None:
    ws = page.get("widgetStates") or {}
    key = next((k for k in ws if k.split("-", 1)[0] == name), None)
    if key is None:
        return None
    try:
        return json.loads(ws[key])
    except (json.JSONDecodeError, TypeError):
        log.debug("ozon widget %s: unparseable widgetStates JSON", name, exc_info=True)
        return None


def _widgets(page: dict, name: str) -> list[dict]:
    ws = page.get("widgetStates") or {}
    result = []
    for key, value in ws.items():
        if key.split("-", 1)[0] != name:
            continue
        try:
            result.append(json.loads(value))
        except (json.JSONDecodeError, TypeError):
            log.debug("ozon widget %s: skipping unparseable widgetStates JSON", name, exc_info=True)
            continue
    return result


def price_to_int(text: str | None) -> int | None:
    """``"14 589 ₸"`` -> ``14589``; ``None``/garbage -> ``None``."""
    if not isinstance(text, str):
        return None
    digits = re.sub(r"[^\d]", "", text)
    return int(digits) if digits else None


def _clean_url(link: str | None) -> str | None:
    if not link:
        return None
    path = str(link).split("?")[0]
    return path if path.startswith("http") else f"{BASE_URL}{path}"


def _rs_text(nodes: list | None) -> str:
    parts = [n.get("text") or n.get("content") for n in (nodes or []) if isinstance(n, dict)]
    return re.sub(r"\s+", " ", " ".join(p for p in parts if p)).strip()


def _styled_text(prices: list, style: str) -> str | None:
    """The text of the first price entry with this ``textStyle``."""
    return next((p.get("text") for p in prices if p.get("textStyle") == style), None)


def _search_price(main_state: list) -> tuple[int | None, int | None]:
    for block in main_state:
        if block.get("type") != "priceV2":
            continue
        prices = (block.get("priceV2") or {}).get("price") or []
        price_text = _styled_text(prices, "PRICE")
        if not price_text or _INSTALLMENT_RE.search(price_text):
            continue
        return price_to_int(price_text), price_to_int(_styled_text(prices, "ORIGINAL_PRICE"))
    return None, None


def _to_float(text: str | None) -> float | None:
    """A decimal-comma rating text as a float; None when it is empty or not a number."""
    try:
        return float(text.replace(",", ".")) if text else None
    except ValueError:
        return None


def _search_rating(main_state: list) -> tuple[float | None, int | None]:
    for block in main_state:
        labels = block.get("labelListV2")
        if not labels or "ic_s_star" not in json.dumps(labels):
            continue
        texts = [i.get("text", {}).get("text") for i in labels.get("items", []) if i.get("text")]
        rating = _to_float(texts[0] if texts else None)
        reviews = price_to_int(texts[1]) if len(texts) > 1 else None
        return rating, reviews
    return None, None


def _search_images(item: dict) -> list[str]:
    """Every tile photo, in payload order, falling back to the cover image.

    Search tiles usually carry one entry; the gallery lives on the product page.
    The list shape is what the protocol promises, so a single-photo tile is a
    one-element list rather than a special case for the consumer to handle.
    """
    tile = item.get("tileImage") or {}
    urls = [
        link
        for entry in tile.get("items") or []
        if (link := (entry.get("image") or {}).get("link"))
    ]
    if urls:
        return urls
    cover = tile.get("coverImage")
    return [cover] if cover else []


def _parse_search_item(item: dict) -> RawProduct | None:
    main_state = item.get("mainState") or []
    name = next(
        (s.get("textDS", {}).get("text") for s in main_state if s.get("id") == "name"), None
    )
    price, _old = _search_price(main_state)
    sku = item.get("sku") or item.get("id")
    if not sku or price is None or not name:
        return None
    rating, reviews = _search_rating(main_state)
    images = _search_images(item)
    return RawProduct(
        source=SOURCE,
        product_id=str(sku),
        title=name,
        price=float(price),
        url=_clean_url((item.get("action") or {}).get("link")),
        image_url=images[0] if images else None,
        image_urls=images,
        rating=rating,
        review_count=reviews,
    )


def parse_search(page: dict) -> list[RawProduct]:
    """Parse the ``tileGridDesktop`` widget into ``RawProduct``s."""
    grid = _widget(page, "tileGridDesktop") or {}
    return [p for item in (grid.get("items") or []) if (p := _parse_search_item(item))]


def _parse_seller(page: dict) -> dict | None:
    widget = _widget(page, "webCurrentSeller")
    if not widget:
        return None
    cell = widget.get("sellerCell") or {}
    name = (cell.get("centerBlock") or {}).get("title", {}).get("text")
    if not name and isinstance(widget.get("title"), dict):
        name = widget["title"].get("text")
    if not name:
        return None
    rating_text = (widget.get("rating") or {}).get("title", {}).get("text")
    rating = _to_float(rating_text)
    return {"name": name, "rating": rating}


def parse_offer(page: dict, product_id: str) -> RawOffer | None:
    """Build a single ``RawOffer`` from ``webPrice`` + ``webCurrentSeller``.

    Ozon has no Kaspi-style multi-seller list on the PDP, so a product maps to
    exactly one offer (the buy-box price + current seller).
    """
    price_widget = _widget(page, "webPrice")
    if not price_widget:
        return None
    price = price_to_int(price_widget.get("cardPrice")) or price_to_int(price_widget.get("price"))
    if price is None:
        return None
    seller = _parse_seller(page)
    return RawOffer(
        source=SOURCE,
        product_id=str(product_id),
        seller=seller["name"] if seller else None,
        price=float(price),
        in_stock=bool(price_widget.get("isAvailable", True)),
        merchant_rating=seller["rating"] if seller else None,
    )


# The delivery way's date line in ``webDelivery`` (seen live 2026-12-03): "Завтра, 4 декабря",
# "Сегодня", "7 декабря", "2–5 января". A range counts by its first day.
_MONTHS = (
    "января",
    "февраля",
    "марта",
    "апреля",
    "мая",
    "июня",
    "июля",
    "августа",
    "сентября",
    "октября",
    "ноября",
    "декабря",
)
_DAY_MONTH_RE = re.compile(r"(\d{1,2})(?:\s*[–-]\s*\d{1,2})?\s+(" + "|".join(_MONTHS) + ")", re.I)
_RELATIVE_DAYS = (("послезавтра", 2), ("завтра", 1), ("сегодня", 0))  # longest word first


def delivery_widget(page: dict) -> tuple[str, str] | None:
    """``(stateId, asyncData)`` of the PDP's ``webDelivery`` widget, found in the layout.

    Its ``widgetStates`` entry is empty: the page fills it with a POST of ``asyncData``
    (``asyncType: onPageLoad``), which ``OzonBrowser.post_json`` repeats.
    """
    stack: list = [page.get("layout") or []]
    while stack:
        node = stack.pop()
        if isinstance(node, list):
            stack.extend(node)
        elif isinstance(node, dict):
            if node.get("component") == "webDelivery" and node.get("asyncData"):
                return str(node.get("stateId")), str(node["asyncData"])
            stack.extend(node.values())
    return None


def _date_of(text: str, today: date) -> date | None:
    """The calendar date a delivery line names; a day already past this year is next year's."""
    match = _DAY_MONTH_RE.search(text)
    if match:
        month = _MONTHS.index(match.group(2).lower()) + 1
        try:
            day = date(today.year, month, int(match.group(1)))
        except ValueError:
            return None
        return day if day >= today else day.replace(year=today.year + 1)
    lowered = text.lower()
    for word, days in _RELATIVE_DAYS:
        if word in lowered:
            return today + timedelta(days=days)
    return None


def parse_delivery(state: dict, today: date) -> tuple[str | None, str | None]:
    """``(date line, ISO date)`` of the earliest delivery way in a ``webDelivery`` state.

    ``(None, None)`` when no way names a date. ``today`` is Almaty's (``almaty_today``).
    """
    best: tuple[date, str] | None = None
    for section in state.get("sections") or []:
        if section.get("type") in ("addressSelect", "separator"):
            continue
        texts = [
            n.get("content") for n in section.get("descriptionRs") or [] if n.get("type") == "text"
        ]
        for text in texts[1:]:  # the first line names the way ("Курьером Ozon")
            day = _date_of(str(text), today)
            if day and (best is None or day < best[0]):
                best = (day, str(text))
    return (best[1], best[0].isoformat()) if best else (None, None)


def parse_specs(page: dict) -> dict[str, str]:
    """Parse ``webShortCharacteristics`` into a flat ``{name: value}`` dict."""
    widget = _widget(page, "webShortCharacteristics") or {}
    specs: dict[str, str] = {}
    for char in widget.get("characteristics") or []:
        title = _rs_text((char.get("title") or {}).get("textRs"))
        value = _rs_text(char.get("values") or char.get("valueRs"))
        value = value.rstrip(", ").strip()
        if title and value:
            specs[title] = value
    return specs


def _unix_to_date(ts: int | None) -> str | None:
    if not ts:
        return None
    try:
        return datetime.fromtimestamp(ts, tz=UTC).date().isoformat()
    except (ValueError, OSError, OverflowError):
        return None


def _review_author(review: dict) -> str | None:
    author = review.get("author") or {}
    name = " ".join(p for p in (author.get("firstName"), author.get("lastName")) if p).strip()
    if name:
        return name
    return "Аноним" if review.get("isAnonymous") else None


def _review_text(content: dict) -> str:
    parts = (content.get("positive"), content.get("negative"), content.get("comment"))
    return " ".join(p for p in parts if p).strip()


def _helpful_votes(review: dict) -> int | None:
    useful = (review.get("usefulness") or {}).get("useful")
    return useful if isinstance(useful, int) and not isinstance(useful, bool) else None


def _has_photos(content: dict) -> bool | None:
    """``None`` when the photos key is absent, so "unknown" never reads as "no photos"."""
    photos = content.get("photos")
    return len(photos) > 0 if isinstance(photos, list) else None


def parse_reviews(page: dict, product_id: str) -> list[RawReview]:
    """Parse the ``webListReviews`` widget into ``RawReview``s."""
    widget = _widget(page, "webListReviews") or {}
    raw = widget.get("reviews") or widget.get("items") or []
    return [_parse_review(review, str(product_id)) for review in raw]


def _parse_review(review: dict, product_id: str) -> RawReview:
    content = review.get("content") or {}
    score = content.get("score")
    purchased = review.get("isItemPurchased")
    return RawReview(
        source=SOURCE,
        product_id=product_id,
        rating=float(score) if isinstance(score, (int, float)) else None,
        author=_review_author(review),
        text=_review_text(content),
        created_at=_unix_to_date(review.get("publishedAt") or review.get("createdAt")),
        pros=content.get("positive") or None,
        cons=content.get("negative") or None,
        useful=_helpful_votes(review),
        purchased=purchased if isinstance(purchased, bool) else None,
        has_photos=_has_photos(content),
    )


__all__ = [
    "SOURCE",
    "delivery_widget",
    "parse_delivery",
    "parse_offer",
    "parse_reviews",
    "parse_search",
    "parse_specs",
    "price_to_int",
]
