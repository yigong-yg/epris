"""Capture one pair of public Polymarket order books for the research journal."""

import json
import re
import time
from http.client import HTTPException, HTTPSConnection
from uuid import uuid4

from .recording import _decimal


HOST = "clob.polymarket.com"
SOURCE = f"https://{HOST}/books"
MARKET_FIELDS = (
    "venue", "protocol", "condition_id", "yes_token", "no_token",
    "collateral", "conversion", "fee_rate",
)


def normalize_market(manifest: dict) -> dict:
    """Validate the declared capture terms and normalize the condition's hex case."""
    if not isinstance(manifest, dict):
        raise ValueError("market manifest must be an object")
    for field in MARKET_FIELDS:
        value = manifest.get(field)
        if not isinstance(value, str) or not value or value.strip() != value:
            raise ValueError(f"missing or invalid manifest field: {field}")
    market = {field: manifest[field] for field in MARKET_FIELDS}
    if market["venue"] != "polymarket-international" or market["protocol"] not in {"v1", "v2"}:
        raise ValueError("public capture requires polymarket-international and protocol v1 or v2")
    if not re.fullmatch(r"0x[0-9a-fA-F]{64}", market["condition_id"]):
        raise ValueError("condition_id must be a 32-byte hexadecimal identifier")
    market["condition_id"] = market["condition_id"].lower()
    for field in ("yes_token", "no_token"):
        if not re.fullmatch(r"0|[1-9][0-9]*", market[field]):
            raise ValueError(f"{field} must be a decimal asset ID")
    if market["yes_token"] == market["no_token"]:
        raise ValueError("YES and NO must have distinct asset IDs")
    if _decimal(market["fee_rate"], "fee_rate") > 1:
        raise ValueError("fee_rate must be between zero and one")
    return market


def _fetch_books(asset_ids: tuple[str, str]) -> tuple[list, int]:
    payload = json.dumps([{"token_id": token} for token in asset_ids])
    # A fixed-host connection performs exactly one, unauthenticated market-data read.
    connection = HTTPSConnection(HOST, timeout=10)
    try:
        connection.request("POST", "/books", body=payload, headers={
            "Content-Type": "application/json", "Accept": "application/json",
            "User-Agent": "epris-research",
        })
        response = connection.getresponse()
        if response.status != 200:
            raise ValueError(f"public order-book endpoint returned HTTP {response.status}")
        raw = response.read()
        received_ms = time.time_ns() // 1_000_000
    except (HTTPException, OSError) as exc:
        raise ValueError(f"public order-book request failed: {exc}") from exc
    finally:
        connection.close()
    return json.loads(raw), received_ms


def _book(book: dict) -> dict:
    timestamp = book.get("timestamp")
    if not isinstance(timestamp, str) or not re.fullmatch(r"[0-9]{13}", timestamp):
        raise ValueError("invalid exchange timestamp; expected Unix milliseconds")
    if not isinstance(book.get("asks"), list):
        raise ValueError("book is missing its asks array")
    asks = []
    seen_prices = set()
    for level in book["asks"]:
        if not isinstance(level, dict):
            raise ValueError("invalid ask level")
        price = _decimal(level.get("price"), "ask price")
        size = _decimal(level.get("size"), "ask size")
        if not 0 < price <= 1 or size <= 0 or price in seen_prices:
            raise ValueError("invalid or duplicate ask level")
        seen_prices.add(price)
        asks.append([level["price"], level["size"]])
    return {"token": book["asset_id"], "exchange_ms": int(timestamp), "asks": asks}


def normalize_books(market: dict, raw_books: list) -> tuple[dict, dict]:
    """Extract YES and NO ask depth from the batch using a normalized market."""
    asset_ids = (market["yes_token"], market["no_token"])
    if not isinstance(raw_books, list) or len(raw_books) != 2:
        raise ValueError("expected two public order books")

    books = {}
    for raw_book in raw_books:
        if not isinstance(raw_book, dict):
            raise ValueError("invalid public order book")
        token = raw_book.get("asset_id")
        if token not in asset_ids or token in books:
            raise ValueError("unexpected or duplicate asset_id in public response")
        condition = raw_book.get("market")
        if not isinstance(condition, str) or condition.lower() != market["condition_id"].lower():
            raise ValueError("public book condition does not match manifest")
        books[token] = _book(raw_book)
    return books[asset_ids[0]], books[asset_ids[1]]


def capture(market: dict) -> dict:
    """Read both books once. Outcome labels and economic terms come from the manifest."""
    market = normalize_market(market)
    raw_books, received_ms = _fetch_books((market["yes_token"], market["no_token"]))
    yes, no = normalize_books(market, raw_books)
    return {
        "event_id": f"clob-{uuid4().hex}",
        "received_ms": received_ms,
        "market": market,
        "yes": yes,
        "no": no,
        "source": SOURCE,
        "raw_books": raw_books,
    }
