# epris

Epris measures how long an apparent discount on a matched YES/NO pair survives in displayed Polymarket order books. It journals the data needed to reproduce each observation and reports why each candidate passed or failed.

## Run the example

Use Python 3.11 or later from the repository root. All commands use the standard library.

```sh
python -m epris record examples/quotes.ndjson --db runs/demo.sqlite
python -m epris replay --db runs/demo.sqlite
python -m unittest discover -s tests -v
```

The fixture contains four invented observations for one market. At the default size of 10 units per leg, one quote survives the 100 ms delay. The next exceeds its original price limit, the third falls below the threshold after fees, and the fourth has too little depth. Reimporting the fixture adds zero rows. Use a separate database for each experiment.

## Capture a public market

Create a JSON manifest for one binary market. Replace the placeholders with metadata you have checked for that condition. The fee rate is a decimal coefficient. Verify the fee, collateral, conversion route and outcome labels independently. For V1, map the YES/NO labels to their CTF token IDs. For V2, use their position IDs. [Polymarket market identifiers](https://docs.polymarket.com/migrate/polymarket-v2/api-integrations.md)

```json
{
  "venue": "polymarket-international",
  "protocol": "v2",
  "condition_id": "<0x followed by 64 hex digits>",
  "yes_token": "<decimal YES asset ID>",
  "no_token": "<decimal NO asset ID>",
  "collateral": "<verified collateral>",
  "conversion": "<verified conversion route>",
  "fee_rate": "<verified decimal coefficient>"
}
```

```sh
python -m epris capture market.json --db runs/public.sqlite --count 60 --interval 1
python -m epris replay --db runs/public.sqlite --public-market market.json > runs/report.json
```

Each request reads both books in one public batch. Epris checks each returned asset and condition, preserves the raw books and their exchange timestamps, and records the local receipt time. Each successful request is committed before the next request. The interval is a pause after completion of the previous request. [Polymarket order books](https://docs.polymarket.com/market-data/prices-order-books.md)

## Interpret the report

Epris walks the asks on both sides for the full requested size. The model assigns one unit of collateral per matched pair and applies `size × fee_rate × price × (1 − price)` at each consumed price level. It deducts the configured conversion cost once per attempt. Change assumptions with `--quantity`, `--conversion-cost`, and `--min-edge`. The last two are amounts in collateral units for the whole attempt.

Replay requires both books to refresh and tests the first observation at or after the configured delay. Every intervening observed book must support the size at the original marginal prices and clear the threshold. Age, timestamp skew and late confirmation limits are configurable through `python -m epris replay --help`. The JSON report includes the settings, each observation's outcome, and a SHA-256 fingerprint covering all journal rows used.

A surviving quote measures persistence at sampled times. Prices between samples, queue priority, independent fills, actual venue fee rounding and settlement are outside the model. Multiple observations can refer to the same liquidity. Their quoted edges cannot be added into trading returns. This release has no wallet or order-submission code.
