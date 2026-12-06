"""Transactional NDJSON imports and deterministic replay of paired book snapshots."""

import hashlib
import json
import re
import sqlite3
from collections.abc import Iterator
from contextlib import closing, contextmanager
from decimal import Decimal
from pathlib import Path


_FIXED = re.compile(r"[0-9]{1,18}(?:\.[0-9]{1,18})?\Z")
_MAX_TIME = 2**63 - 1
_APPLICATION_ID = 0x45505253  # EPRS


def _canonical(value: object) -> str:
    return json.dumps(value, sort_keys=True, separators=(",", ":"), allow_nan=False)


def _unique_keys(pairs: list) -> dict:
    result = {}
    for key, value in pairs:
        if key in result:
            raise ValueError(f"duplicate JSON field {key!r}")
        result[key] = value
    return result


def _object(value: object, name: str) -> dict:
    if not isinstance(value, dict):
        raise ValueError(f"{name} must be an object")
    return value


def _label(data: dict, key: str) -> str:
    value = data.get(key)
    if not isinstance(value, str) or not value.strip() or value.strip() != value:
        raise ValueError(f"{key} must be nonempty text without surrounding whitespace")
    return value


def _timestamp(data: dict, key: str) -> int:
    value = data.get(key)
    if type(value) is not int or not 0 <= value <= _MAX_TIME:
        raise ValueError(f"{key} must be a nonnegative integer millisecond timestamp")
    return value


def _decimal(value: object, name: str) -> Decimal:
    if not isinstance(value, str) or not _FIXED.fullmatch(value):
        raise ValueError(f"{name} needs a decimal string with at most 18 digits on each side")
    return Decimal(value)


def _validate_book(data: dict, side: str, token: str) -> None:
    book = _object(data.get(side), side)
    if _label(book, "token") != token:
        raise ValueError(f"{side}.token differs from the registered outcome token")
    _timestamp(book, "exchange_ms")
    levels = book.get("asks")
    if not isinstance(levels, list):
        raise ValueError(f"{side}.asks must be an array")
    prices = set()
    for level in levels:
        if not isinstance(level, list) or len(level) != 2:
            raise ValueError(f"{side}.asks entries must be [price, size] pairs")
        price = _decimal(level[0], f"{side} price")
        size = _decimal(level[1], f"{side} size")
        if not 0 < price <= 1 or size <= 0:
            raise ValueError(f"{side}.asks requires 0 < price <= 1 and positive size")
        if price in prices:
            raise ValueError(f"{side}.asks contains duplicate price {price}")
        prices.add(price)


def _validate(data: dict) -> None:
    _object(data, "snapshot")
    _label(data, "event_id")
    _timestamp(data, "received_ms")
    market = _object(data.get("market"), "market")
    for key in ("venue", "protocol", "condition_id", "yes_token", "no_token", "collateral", "conversion"):
        _label(market, key)
    if market["venue"] != "polymarket-international":
        raise ValueError("venue must be polymarket-international for this snapshot format")
    if market["yes_token"] == market["no_token"]:
        raise ValueError("the registered outcome tokens must be distinct")
    if _decimal(market.get("fee_rate"), "fee_rate") > 1:
        raise ValueError("fee_rate must be between 0 and 1")
    for side in ("yes", "no"):
        _validate_book(data, side, market[f"{side}_token"])


def _check_schema(con: sqlite3.Connection) -> None:
    app_id = con.execute("PRAGMA application_id").fetchone()[0]
    version = con.execute("PRAGMA user_version").fetchone()[0]
    if (app_id, version) != (_APPLICATION_ID, 1):
        raise ValueError("expected an epris snapshot journal with schema version 1")


def _init_schema(con: sqlite3.Connection) -> None:
    if con.execute("SELECT 1 FROM sqlite_schema LIMIT 1").fetchone():
        _check_schema(con)
        return
    con.execute(f"PRAGMA application_id = {_APPLICATION_ID}")
    con.execute("PRAGMA user_version = 1")
    con.execute("CREATE TABLE market_versions (version TEXT PRIMARY KEY, metadata TEXT NOT NULL)")
    con.execute("""
        CREATE TABLE snapshots (
            event_id TEXT PRIMARY KEY,
            received_ms INTEGER NOT NULL,
            version TEXT NOT NULL REFERENCES market_versions(version),
            body TEXT NOT NULL
        )
    """)
    con.execute("CREATE INDEX replay_order ON snapshots(received_ms, event_id)")


def _append(con: sqlite3.Connection, snapshot: dict) -> int:
    _validate(snapshot)
    body = snapshot.copy()
    metadata = _canonical(body.pop("market"))
    version = hashlib.sha256(metadata.encode("ascii")).hexdigest()
    event_id = body.pop("event_id")
    received_ms = body.pop("received_ms")
    payload = (received_ms, version, _canonical(body))
    existing = con.execute(
        "SELECT received_ms, version, body FROM snapshots WHERE event_id = ?", (event_id,)
    ).fetchone()
    if existing is not None:
        if existing != payload:
            raise ValueError(f"conflicting payload for event_id {event_id!r}")
        return 0
    con.execute("INSERT OR IGNORE INTO market_versions VALUES (?, ?)", (version, metadata))
    con.execute("INSERT INTO snapshots VALUES (?, ?, ?, ?)", (event_id, *payload))
    return 1


@contextmanager
def _transaction(db: Path) -> Iterator[sqlite3.Connection]:
    with closing(sqlite3.connect(db)) as con:
        con.execute("PRAGMA foreign_keys = ON")
        with con:
            con.execute("BEGIN IMMEDIATE")
            _init_schema(con)
            yield con


def record_snapshot(snapshot: dict, db: Path) -> int:
    """Journal one capture. Return 1 for a new event and 0 for an identical retry."""
    with _transaction(db) as con:
        return _append(con, snapshot)


def record(source: Path, db: Path) -> int:
    """Atomically import a UTF-8 NDJSON file, returning the number of new snapshots."""
    inserted = 0
    with Path(source).open(encoding="utf-8-sig") as stream, _transaction(db) as con:
        for number, line in enumerate(stream, start=1):
            if line.strip():
                try:
                    snapshot = json.loads(line, object_pairs_hook=_unique_keys)
                    inserted += _append(con, snapshot)
                except ValueError as exc:
                    raise ValueError(f"{source}, line {number}: {exc}") from exc
    return inserted


def load(db: Path) -> Iterator[dict]:
    """Read snapshots and their original market versions in (received_ms, event_id) order."""
    uri = Path(db).resolve().as_uri() + "?mode=ro"
    with closing(sqlite3.connect(uri, uri=True)) as con:
        _check_schema(con)
        rows = con.execute("""
            SELECT s.event_id, s.received_ms, s.body, m.metadata
            FROM snapshots AS s JOIN market_versions AS m ON s.version = m.version
            ORDER BY s.received_ms, s.event_id
        """)
        for event_id, received_ms, body, metadata in rows:
            snapshot = json.loads(body)
            snapshot.update(event_id=event_id, received_ms=received_ms, market=json.loads(metadata))
            _validate(snapshot)
            yield snapshot
