# StockGuidance

Daily recommendations use historical closing prices available through the
previous completed exchange session. The strategy buys at entry-session close
and sells at the next trading session's close, with mandatory overnight rest
for sale proceeds. Both `alternate_sessions` and independent `staggered_halves`
allocations use the same feature, target, eligibility and order-planning code.

Start with [frontend commands and target-schema notes](docs/frontends.md).
For day-to-day operation, date-subset training and simulation, read the
[operations guide](docs/operations_guide.md). The versioned simplified schema
owns source configuration, completion, state, repair, pending-operation and
z-score readiness; its explicit setup is separate from ordinary readers.
The [database simplification handoff](docs/database_simplification_results.md)
records the completed replacement stages and cleanup evidence.
Earlier migration, schema and maintenance prompts are retained under
[`docs/archive/`](docs/archive/README.md) as historical evidence only.
Detailed specifications cover [updating](docs/market_data_updating.md),
[read-only validation](docs/database_validation.md),
[features and targets](docs/close_samples.md),
[training and artifacts](docs/model_training.md),
[recommendations](docs/recommendations.md), and
[simulation](docs/simulation.md).

Use the configured PyCharm interpreter. Live operation requires evidenced source
history/publication/correction settings and compatible storage. No live supported
history date is assumed. Legacy open-to-close datasets, caches and models require
rebuilding. The completed Stage 10 workflow also supports the distinct
[entry-opening signal and paired chronological comparison](docs/entry_open.md),
without changing close-to-close fills. Java remains an opt-in read-only
validator; Python is the semantic and operational default.

Sparse training data can be enabled with `features.missing_history: "zero_fill"`.
Add `"present"` to `features.channels` to include a binary input for each ticker
at each history timestep. Absent ticker rows have zero inputs, including the
presence channel. The network input size follows the configured channels.
With a presence channel, normalization preserves the binary flag and absent rows.
Relative-close inputs use the first available close in the lookback as their anchor.

Set `data_loading.all_tickers: true` to select every ticker with a usable close
anywhere in the requested decision-date range, including tickers absent at either
endpoint. This requires `missing_history: "zero_fill"`. Explicit ticker selections
and optional liquidity filters still apply. The default remains complete coverage.
Missing calendar days retain their positions; returns require both adjacent
session closes. Missing outputs contribute no loss, gradient, metric count, or
ranking pair. Dates with no usable targets are excluded from fitting.

For example, merge these options into a training configuration:

```json
{
  "features": {
    "lookback_sessions": 20,
    "channels": ["relative_close", "present"],
    "missing_history": "zero_fill"
  },
  "data_loading": {"all_tickers": true}
}
```
