"""Measure quote persistence in paired synthetic or explicitly selected public books."""

from collections import Counter, defaultdict
from dataclasses import dataclass
from decimal import Decimal, localcontext
import hashlib
import json
import re

from .capture import SOURCE, normalize_books, normalize_market


_DECIMAL = re.compile(r"[0-9]{1,18}(?:\.[0-9]{1,18})?")


def _amount(value, name):
    value = str(value) if isinstance(value, (int, Decimal)) else value
    if not isinstance(value, str) or not _DECIMAL.fullmatch(value):
        raise ValueError(f"{name} must be a nonnegative fixed-point decimal (up to 18+18 digits)")
    return Decimal(value)


def _text(value):
    return format(value, "f")


@dataclass(frozen=True)
class Quote:
    net_edge: Decimal
    limits: tuple[Decimal, Decimal]
    clocks: tuple[int, int]


def _walk(book, quantity, fee_rate):
    """Price the whole quantity, including fees at each distinct price."""
    remaining = quantity
    cost = Decimal(0)
    levels = sorted((Decimal(price), Decimal(size)) for price, size in book["asks"])
    for price, size in levels:
        taken = min(remaining, size)
        cost += taken * price + taken * fee_rate * price * (1 - price)
        remaining -= taken
        if not remaining:
            return cost, price
    return None


def _terms_error(row, public_market):
    market = row["market"]
    if public_market is not None:
        if market != public_market:
            return "public_market_mismatch"
        if row.get("source") != SOURCE:
            return "public_source_mismatch"
        try:
            yes, no = normalize_books(public_market, row.get("raw_books"))
        except ValueError:
            return "public_books_mismatch"
        if (yes, no) != (row["yes"], row["no"]):
            return "public_books_mismatch"
        return None
    if (market["venue"], market["protocol"], market["collateral"], market["conversion"]) != (
        "polymarket-international", "fixture-v1", "UNIT", "fixture-merge"
    ):
        return "unsupported_terms"
    return None


def _quote(row, quantity, conversion_cost, max_age_ms, max_skew_ms, public_market):
    error = _terms_error(row, public_market)
    if error:
        return None, error
    market = row["market"]
    yes, no = row["yes"], row["no"]
    tokens = market["yes_token"], market["no_token"]
    if tokens[0] == tokens[1] or tokens != (yes["token"], no["token"]):
        return None, "token_mismatch"
    clocks = yes["exchange_ms"], no["exchange_ms"]
    if max(clocks) > row["received_ms"]:
        return None, "future_book"
    if row["received_ms"] - min(clocks) > max_age_ms:
        return None, "stale_book"
    if max(clocks) - min(clocks) > max_skew_ms:
        return None, "skewed_books"
    fee_rate = Decimal(market["fee_rate"])
    yes_fill = _walk(yes, quantity, fee_rate)
    no_fill = _walk(no, quantity, fee_rate)
    if yes_fill is None or no_fill is None:
        return None, "insufficient_depth"
    edge = quantity - yes_fill[0] - no_fill[0] - conversion_cost
    return Quote(edge, (yes_fill[1], no_fill[1]), clocks), None


@dataclass
class Pending:
    observation: dict
    market: dict
    quote: Quote
    due_ms: int
    last_clocks: tuple[int, int]


def _check_pending(pending, row, quote, error, min_edge, max_wait_ms):
    """Return a terminal reason or None while the observed quote remains eligible."""
    if row["received_ms"] > pending.due_ms + max_wait_ms:
        return "confirmation_gap"
    if row["market"] != pending.market:
        return "market_changed"
    if error:
        return "confirmation_" + error
    if any(new < old for new, old in zip(quote.clocks, pending.last_clocks)):
        return "book_clock_regressed"
    if any(new > old for new, old in zip(quote.limits, pending.quote.limits)):
        return "leg_limit_exceeded"
    if quote.net_edge <= min_edge:
        return "edge_disappeared"
    if row["received_ms"] < pending.due_ms:
        pending.last_clocks = quote.clocks
        return None
    if any(new == old for new, old in zip(quote.clocks, pending.quote.clocks)):
        return "unrefreshed_book"
    return "surviving_quote"


def replay(rows, *, quantity="10", conversion_cost="0", min_edge="0", delay_ms=100,
           max_age_ms=1000, max_skew_ms=100, max_wait_ms=1000, public_market=None):
    """Read receive-ordered, journal-validated snapshots and return JSON-ready evidence.

    min_edge and conversion_cost are in collateral units per entire pair attempt.
    Every intervening observation must respect each original leg's marginal price
    and the minimum net edge. The first eligible-time observation ends the check.
    max_wait_ms is the allowed lateness beyond the intended confirmation time.
    dataset_sha256 covers every full input row in replay order, including rejected
    rows, serialized as compact key-sorted ASCII JSON followed by one LF byte.
    """
    if public_market is not None:
        public_market = normalize_market(public_market)
    quantity = _amount(quantity, "quantity")
    conversion_cost = _amount(conversion_cost, "conversion_cost")
    min_edge = _amount(min_edge, "min_edge")
    if quantity == 0:
        raise ValueError("quantity must be positive")
    timings = dict(delay_ms=delay_ms, max_age_ms=max_age_ms, max_skew_ms=max_skew_ms,
                   max_wait_ms=max_wait_ms)
    for key, value in timings.items():
        if type(value) is not int or value < 0:
            raise ValueError(f"{key} must be a nonnegative integer")

    observations = []
    pending = defaultdict(list)
    previous_time = -1
    digest = hashlib.sha256()
    with localcontext() as ctx:
        # Quantities and prices in the journal carry up to 18 fractional digits
        # each. Keep the individual four-factor fee terms exact before addition.
        ctx.prec = 128
        for row in rows:
            canonical = json.dumps(row, sort_keys=True, separators=(",", ":"), ensure_ascii=True,
                                   allow_nan=False)
            digest.update((canonical + "\n").encode("ascii"))
            received = row["received_ms"]
            if received < previous_time:
                raise ValueError("snapshots must be ordered by received_ms")
            previous_time = received
            market = row["market"]
            key = (market["venue"], market["condition_id"])
            quote, error = _quote(row, quantity, conversion_cost, max_age_ms, max_skew_ms, public_market)
            waiting = []
            for item in pending[key]:
                reason = _check_pending(item, row, quote, error, min_edge, max_wait_ms)
                if reason is None:
                    waiting.append(item)
                    continue
                status = "surviving_quote" if reason == "surviving_quote" else "rejected"
                item.observation.update(status=status, reason=reason, confirmation_event_id=row["event_id"])
                if quote is not None:
                    item.observation["confirmation_edge"] = _text(quote.net_edge)
            pending[key] = waiting

            result = dict(event_id=row["event_id"], condition_id=key[1], received_ms=received,
                          status="rejected", reason=error)
            observations.append(result)
            if error:
                continue
            result["quoted_edge"] = _text(quote.net_edge)
            if quote.net_edge <= min_edge:
                result["reason"] = "below_threshold"
                continue
            result["reason"] = "no_confirmation"
            waiting.append(Pending(result, market, quote, received + delay_ms, quote.clocks))

    counts = Counter(item["reason"] for item in observations)
    methodology = "Synthetic quote persistence at displayed depth. No simulated fills or realized returns."
    if public_market is not None:
        methodology = (
            "Quote persistence in recorded public order books matching the selected market manifest. "
            "The one-unit pair value, fee rate, conversion terms and cost are operator assumptions. "
            "Displayed liquidity is observational evidence only. No fills or realized returns."
        )
    return {
        "schema_version": 1,
        "dataset_sha256": digest.hexdigest(),
        "methodology": methodology,
        "config": dict(quantity=_text(quantity), conversion_cost=_text(conversion_cost),
                       min_edge=_text(min_edge), **timings, public_market=public_market),
        "snapshot_count": len(observations),
        "surviving_count": counts["surviving_quote"],
        "reason_counts": dict(sorted(counts.items())),
        "observations": observations,
    }
