# Cash-rest portfolios and chronological simulation

Simulation persistence writes the full replay report durably before committing
artifact references, results, and final status in one locked, atomic manifest
update. Manifest fields are validated and redacted once per construction.
The saved report and manifest schemas and detailed evidence are unchanged.

If persistence fails, existing reports and models are retained. A separate
`reports/persistence-error.json` records the failed stage, error type, stack
locations, and report/model paths without exception bodies or local variables.
The last committed manifest remains authoritative; a failed final commit leaves
the trial active for diagnosis or retry (the invoking workflow may mark it failed).
Inspect the manifest and retained files before retrying. Successful persistence
removes the diagnostic file when possible. Abrupt termination or storage failure
can prevent writing diagnostics; the original manifest and any durable report
and model files still provide recovery evidence. Concurrent changes are rejected
by the existing optimistic comparison rather than overwritten.

## Comparing training epochs

Use `--epochs` to override the total training epochs, and `--simulate-every`
to evaluate intermediate checkpoints of the same network:

```powershell
& .\.venv\Scripts\python.exe -m stockguidance.cli.simulate --config recommendation-one-year-zscore.json --start-date=-1y --end-date 2025-11-28 --simulation-period 10d --epochs 200 --simulate-every 50
```

This trains to epochs 50, 100, 150 and 200, running a separate simulation at
each point over the same trading sessions with fresh initial capital. Training
continues from the previous checkpoint, preserving weights, optimizer,
learning-rate schedule and random state. Simulation outcomes do not enter
training. If the total is not divisible by the interval, the final total is
also evaluated (125 with interval 50 evaluates 50, 100 and 125). Omitting
`--epochs` uses the configured total; omitting `--simulate-every` evaluates once.

These options also work with `simulate_sweep`, date trials and seed trials.
Each date/seed combination starts an independent network and continues only
its own checkpoints. Intermediate simulations require `train_then_simulate`.

Results live under `runs/<simulation>/trialN/epoch-<count>/` (for example,
`epoch-50`, `epoch-100`, and `epoch-500`): each checkpoint saves
its model, `artifacts/training.pt` resumable state, and
`reports/simulation.json`. The enclosing date/seed trial's `reports/group.json`
compares epochs and returns; the report viewer includes the epoch column.
Checkpoint returns describe the same evaluation period and are not compounded.
Sweep `--plan-only` includes the checkpoint children and reports
`epoch_checkpoints` and `total_simulations` without fitting.

Versioned-database simulations use [prepared bulk history](prepared_history.md).
They select one complete universe across training and simulation, stream its
values once, and reuse arrays for fitting, forecasts, and execution. Run the
database updater separately. These runs report `current_prepared` availability;
the receipt-time policies below describe legacy/injected repository APIs.

Both allocation schedules buy at entry session T's close and sell at the next
exchange session's close. Decisions precede the entry close and use the same
`previous-close-v1` samples, explicit artifacts, previous-session liquidity,
prediction and ranking as recommendations. The simulation never refreshes or
backdates historical data. Use the updater and read-only validator separately;
persist an evidenced source history boundary first. See
[market_data_updating.md](market_data_updating.md),
[database_validation.md](database_validation.md) and
[model_training.md](model_training.md).

## Schedules and accounting

`alternate_sessions` uses allocation A at anchor, anchor+2, anchor+4, etc.
`staggered_halves` splits initial cash equally into A/B **once**: A buys at anchor,
B at anchor+1, A at anchor+2, and so forth. Each sells at its next close. The
calendar's stable session ordinals determine parity through holidays, weekends,
missing records, failed predictions and missed orders. Database IDs never
determine dates or cadence. A simulation can begin after the explicit anchor;
initial capital is all cash at the evaluation start, with the original parity.
It does not claim trades occurred before that start.

Each allocation conserves its initial share plus its own realized PnL. It has
separate available cash, positions, resting proceeds and fees. Transfers and
rebalancing fail that invariant. A sale creates resting proceeds; they become
available at the **next exchange session open**. They cannot fund a purchase at
the sale close. B can buy at A's sale close using B's own existing cash.

For example, start with 1,000, split into 500/500, and closes
100, 200, 100, 50, 100. After the third close, A is worth 1,000 and B 250.
The next B purchase has a 250 budget; total equity is never split again.
Equity is available cash + resting proceeds + marked positions, counted once.

The shared `portfolio.planning.plan_orders` creates immutable **cash-notional**
plans. Each chosen ticker receives the same fixed maximum debit, rounded down
to cents. That debit includes the configured fixed fill fee. Entry closes are
unavailable to selection/sizing; fractional quantities are calculated at the
closing fill under `pre_close_decision_same_close_fill`. The simulator supports
fractional shares to eight decimals, rounded down; gross buy costs round up to
cents, gross sale proceeds down, and marks use half-even cents. Residual cents
remain in their allocation. The default fee is `0.00`; it applies only to actual
fills, on both sides. Quantity division uses decimal precision 38. Financial
configuration/state values are decimal strings, never JSON floats.

Missing/suspended entry quotes leave the affected budget in cash without
redistributing it to successful orders. Missing exits retain the entire position
and retry at later closes. A retained position blocks that allocation's next
scheduled purchase, even if its late sale ultimately fills at that close. Such
trades report both the intended next-session exit and actual exit, with
`exited_on_time: false`. Their next-session `close_return` remains unavailable;
`actual_price_return` and net return describe the extended actual holding period.
Fees exceeding sale proceeds also leave the exit unfilled.
No position is discarded or replaced with a zero return after its outcome is
known. End-period positions remain open and marked; there is no forced sale or
read of a future exit. A missing mark carries the last observed close, identified
by its session and `mark_current: false`; that equity is uncertain, explicitly
incomplete, and does not create cash.

## Model chronology and evidence

`fixed` requires an explicit Stage 6 model/ensemble file and SHA256 identity.
Every member's information cutoff must precede the first evaluation open, its
last training exit must precede the evaluation entry date, and all exact
source/feature/target/ticker/calendar specifications must match. A model fitted
during the evaluation period is rejected before signal/execution reads.

`chronological_retrain` fits on the supplied expanding historical decision set,
filtered at each scheduled buy decision. Training uses the shared
`train_from_history` API and excludes every unavailable/immature label. In
particular, T-1's entry outcome is still immature before T closes, even if future
rows exist in storage. The first scheduled buy bootstraps a model. Subsequent
fits occur when the **anchored scheduled-buy index** is divisible by
`every_buy_decisions`; skips still consume an index. For cadence 2, alternate
sessions retrain at buy indices 0, 2, 4; staggered halves do likewise across
A/B's combined scheduled buys. Failed training never silently reuses an old
artifact. Returned artifact references, including changed destinations, are
loaded and checked. Use a fresh chronological source for each run.

Training outcomes and metrics, excluded dates, cutoffs and artifacts are retained
even when a fit is followed by an unavailable prediction input. Training metrics
remain in-sample. Reports distinguish fixed pre-period evaluation from
chronological retraining and make no blanket claim of unbiased performance.
Simulation decision leads must place decisions after each session's actual open
and before close, including early closes.

Signal/eligibility reads retain their historical availability cutoffs. The
separate `RepositoryExecutionPrices` adapter reads verified retrospective close
evidence at an explicit `execution_audit_cutoff`, only after each session's
decisions/orders have been recorded. Those prices implement historical fills
and marks; they never enter that session's signal or liquidity. Provider receipt
time does not become the simulated trade time. The report records the audit
cutoff, every execution quote's revision, explicit price issues, and a combined
execution revision. Historical receipt/revision evidence overwritten by a later
correction cannot be reconstructed; unavailable inputs are skipped/reported.
There is no prediction cache or legacy CSV/NPZ score fallback.

Benchmarks freeze the eligible universe and selection at the original decision.
Every return and strict-lower percentile uses `close(T+1) / close(T) - 1`.
A missing universe outcome makes its equal-weight mean and percentiles
unavailable; a missing selected outcome also invalidates the selected mean.
There is no survivor-only redistribution. A final entry's future benchmark
remains unavailable as an expected end boundary.

### SPY portfolio comparison

Every simulation report also contains `spy_comparison`, with two independently
accounted SPY portfolios:

- `buy_and_hold` invests the initial capital at the first evaluation close and
  holds through the last close.
- `same_schedule` invests only in SPY using the simulation's allocation policy,
  original anchor, independent subportfolios, and next-session cash rest. It
  follows the scheduled opportunities independently of model skips and stock
  eligibility filters. Both alternating sessions and staggered halves are
  supported.

Both use the same initial capital, fill fees, fractional-share precision and
cent rounding as the strategy. Final positions are retained and marked, without
a forced exit or a return from a later session. Returns are price returns in the
source's adjustment convention; dividends, cash interest, taxes and slippage
are excluded. A five-session window has four close-to-close intervals for
buy-and-hold; neither benchmark earns the move before the first entry close.

SPY is resolved by symbol in the configured historical source. Prepared SPY
prices are reused when already loaded; otherwise only the evaluation closes
are read separately. This does not add SPY to the training/model universe or
require feature warmup for SPY. Benchmark quotes, revisions, missing sessions,
daily equity, final equity, total return, maximum drawdown and the strategy's
excess return are saved in the report. Offline replay uses that saved evidence
and recalculates the schedule benchmark if the schedule changes.

Missing or unprepared SPY data makes the comparison explicitly unavailable,
with no partial-period return. It does not change the strategy's success or
completeness status. An incomplete strategy does not claim an excess return.
No benchmark read downloads prices, updates the database, or reconstructs
overwritten historical revisions.

The reports GUI shows a Strategy vs SPY table and equity overlay. Simulation
group summaries include mean benchmark returns, mean excess returns, beat
counts, and paired/excluded trial counts. These averages use only trials where
both the strategy and SPY comparison completed; the strategy mean on that same
paired subset is shown alongside them. Sweep children retain their separate
parameter-set summaries. Returns and excess returns in JSON are fractions;
GUI returns are percentages and return differences are percentage points.

## Commands and configuration

The recommendation-style command trains once on a date window, automatically
selects its covered tickers, and simulates the following exchange sessions:

```powershell
& .\.venv\Scripts\python.exe -m stockguidance.cli.simulate `
  --start-date 2025-01-01 --end-date 2025-12-31 --simulation-period 10d `
  > output/simulation-result.json
```

The two dates specify the training data window, inclusively. Closed dates within
that window are ignored. Only mature next-session outcomes within the window
are fitted. Evaluation starts on the next exchange session after the resolved
data end. `--simulation-period 5d` means five exchange sessions; weekends and
exchange holidays do not count. The default is ten sessions. An explicit
`--simulation-start-date YYYY-MM-DD` can delay evaluation; a closed start date
advances to the next exchange session. Evaluation must have finished already.
Training start/end also accept the recommendation offsets such as `-1y`.

To reuse an existing model without fitting again:

```powershell
& .\.venv\Scripts\python.exe -m stockguidance.cli.simulate `
  --artifact output/pre-period.sgmodel `
  --simulation-period 5d > output/simulation-result.json
```

The artifact supplies its validated identity, exact ordered tickers, features
and target. An optional `--artifact-id` pins its identity. Omit the start date
to start on the first exchange session after the last training exit; the model's
information cutoff must still precede evaluation. An ensemble additionally
requires `--artifact-kind ensemble`. Selection overrides are rejected for an
existing model. Its universe is frozen and cannot silently shrink when later
coverage is missing.

Both commands read current prepared history from the configured database, as
recommendation does. They do not fetch or repair missing data. Closed market
dates are skipped; missing observations on an actual exchange session remain
data preparation errors or reported unavailable decisions/fills. Sessions with
no eligible orders record a skip and retain cash. Prices are never invented.
Reports identify current revised history rather than original point-in-time
replay. Before a new fit, ticker coverage is checked across the full training
window, feature warmup and simulation period, including every required
previous-session liquidity observation. Only tickers complete over this whole
scope are retained. Training labels still stop at the training data end;
simulation outcomes never enter the fit. The loaded history is reused for
training, forecasts and execution. This universe is selected retrospectively
using future availability, and does not represent point-in-time membership.

Use optional `--config` for the same feature/model/training settings used by a
flexible recommendation. `--dbinfo-file`, `--data-root`, `--runs-root`,
`--tickers`, `--trim-dollar-volume-percent`, `--volume-sample-sessions` and
`--minimum-transactions` have the recommendation meanings. Portfolio controls
are `--capital` (default `1000.00`), `--top-k` (default 5), `--fee-per-fill`
(default `0.00`) and `--allocation-policy`. Every simulation creates a parameter-set
run containing `trial1/`, even when no trial options are supplied. Reports live
under `runs/simulation-<id>/trial1/reports/simulation.json`; fitted models live
under that trial's `artifacts/`. Trial directories own model outputs; the older
separate `simulation-models` directory is no longer used.

### Date and seed trials

Both simulation commands accept `--datetrials N` and `--ensemble-size M`. They
execute N × M independent portfolios per parameter set. With neither option,
a standalone simulation uses its requested dates and training seed once.
`--ensemble-size M` uses the configured training seed, then seed+1 through seed+M-1,
on the same dates. Each member trains a fresh model and starts with fresh
capital. Multiple seed trials require a training-based policy; fixed artifacts
already have a fixed training seed.

Within a trial group, matching preparation requests reuse the first loaded
history in memory, including coverage selection, field arrays, quality flags,
and data identity. Each member still trains its own model and optimizer.
Seed members for the same dates also share one execution audit cutoff.
The cache includes the source, calendar, decisions, features, target, selection,
filters, and loading options; a different request replaces the cached history.
Only one history is cached, it is released when the group ends, and it is not
saved between commands. Database changes during the group do not refresh a
matching cached snapshot. Reuse prints `[data] reuse prepared history`.

`--datetrials N` samples N distinct historical exchange sessions, using
`--date-start` / `--date-end` as the inclusive sampling window (default last
year). Each sampled session is immediately before evaluation. For flexible
training inputs, a relative `--start-date=-1y` is resolved against each sampled
training end; an absolute start remains absolute. Complete simulation JSON
moves its evaluation and training windows together, preserving its evaluation
session count and calendar-day training offsets. Fixed models retain their
artifact and universe, and each trial must still begin after the artifact's
training period. A date violating model chronology fails visibly; it is not
replaced by a different sampled date.

`--seed` controls date sampling, independently of training seeds. Optional
`--dates-file` saves/reuses the date set; otherwise it is saved within the run.
Existing files are reused exactly. Without an explicit count, a reused file
supplies its count; a newly generated file defaults to one date.

For five dates and three training seeds at each date:

```powershell
& .\.venv\Scripts\python.exe -m stockguidance.cli.simulate `
  --start-date=-1y --simulation-period 5d `
  --datetrials 5 --ensemble-size 3 --date-start=-3y `
  --dates-file output/trial-dates.json
```

Parent `reports/group.json` files summarize children. Completed, complete trial
returns contribute to means and medians; failed, incomplete and unfinished trials
remain visible with counts and statuses. Returns are independent period returns,
not compounded. The reports GUI and `inspect_runs` discover all levels from the
same runs root; there is no separate sweep-directory scanner. Multi-trial CLI
output is the common group report; the default single-trial CLI still prints its
detailed simulation report. `--format text` applies to the default single trial;
explicit date/seed trial requests print the group report as JSON.

The complete JSON interface below remains available for explicit fixed and
chronological retraining policies.

### Independent sweeps on saved random dates

`simulate_sweep` selects distinct training end dates uniformly from exchange
sessions in a requested window. It saves those dates before fitting anything,
then runs every training range on every selected date. Each cell fits a fresh
model, starts with its own initial capital, and simulates the following trading
sessions. Models and portfolios are never carried from one cell to another.

For five dates selected over the last three years, three training ranges and
one network, this runs **15 independent train/simulation pairs**:

```powershell
& .\.venv\Scripts\python.exe -m stockguidance.cli.simulate_sweep `
  --dates-file output/trial-dates.json `
  --date-start -3y --datetrials 5 --seed 42 `
  --training-ranges 183d 1y 2y `
  --simulation-period 5d `
  --hidden-layers 64,64
```

Use `--date-start -1y` for the last year, or explicit `--date-start YYYY-MM-DD`
and `--date-end YYYY-MM-DD` bounds. Bounds are inclusive. `--date-end` defaults
to today. The uniform pool excludes end dates without enough completed future
exchange sessions for the simulation. Weekends and exchange holidays are not
sampled. Training ranges are calendar lookbacks ending on each chosen date:
`183d` subtracts 183 calendar days; `1y` subtracts one calendar year (February
29 maps to February 28). Training uses exchange sessions within that range;
`--simulation-period 5d` always means five trading sessions after its end.

An existing `--dates-file` is reused exactly, without sampling again. Omit the
date window and seed on later invocations to reuse it even after today changes.
Changing the saved count, seed or resolved window is rejected; use a new dates
file for a new random sample. The file includes the sampling window, seed,
calendar version, eligible count and identity, and is copied into every sweep.
Failures do not cause replacement dates to be drawn.

To compare three architectures on those same five dates and three ranges,
run **45 pairs**:

```powershell
& .\.venv\Scripts\python.exe -m stockguidance.cli.simulate_sweep `
  --dates-file output/trial-dates.json `
  --training-ranges 183d 1y 2y --simulation-period 5d `
  --hidden-layers 64,64 128,128,64 128,256
```

Each space-separated architecture is one comma-separated list of hidden-layer
widths, excluding the input and output layers. The sweep default is `64,64`.
Other model and training settings (activation, epochs, device, batch size and
training seed) come from optional `--config` using recommendation settings.
`--hidden-layers` overrides its widths, including nested retraining model
settings. Single simulations also accept `--hidden-layers 128,128,64` for a new
fit. Existing artifacts retain their own architecture.

Add `--ensemble-size 3` to run three training seeds for each selected date and
parameter set. The dates and seed offsets are paired across all parameter sets.
The default seed-trial count is one. New sweeps default to one date unless
`--datetrials` or a reused dates file supplies another count.

Add `--plan-only` to save dates and the full matrix without accessing the
database or training. Reuse the same dates file for the actual run. By default
each invocation creates `runs/sweep-<id>`; `--runs-root` changes the collection
root and `--output-directory` selects an explicit new sweep directory. The
hierarchy is:

```text
runs/sweep-<id>/
  manifest.json
  dates.json
  settings.json
  reports/group.json
  simulation-range-1y-layers-64-64/
    manifest.json
    reports/group.json
    trial1/
      manifest.json
      artifacts/pre-evaluation.sgmodel
      reports/simulation.json
    trial2/
      ...
```

Each simulation child owns one training range and architecture; each trial owns
one date/seed combination. All levels use the common run manifest, lifecycle,
and discovery. No old-layout migration or compatibility scanning is provided.

Trials run sequentially and failures are recorded while the remaining cells
continue. An interrupted cell remains marked `running` in its manifest;
there is no automatic resume. Exit 0 means all cells completed, or a successful
plan-only request; exit 1 means a failed/incomplete sweep; exit 2 means an
invalid planning request. Uniform sampling uses the exchange calendar rather
than database coverage: supply prepared history for the longest training range,
feature warmup and following simulation sessions. Missing data is reported,
without changing the saved dates. Before fitting each trial, ticker coverage
is narrowed over its entire training and simulation period, including required
warmup, model inputs, liquidity and execution prices. A ticker absent on any
required session is excluded before the model is built. The same selected
universe and loaded arrays are then used for training and simulation. This
retrospective availability selection can favor surviving tickers; training
outcomes remain limited to the training window. Saved existing models retain
their original ticker dimensions and report missing later observations as
skips or missing fills. Missing whole-session preparation still blocks a run.
Each trial prints its status and fit count, or its failing stage and a safe
error message. Selection metadata records `coverage_scope:
training_and_simulation` and the resolved simulation bounds.

Use the configured interpreter after IDE environment discovery. All dates,
publication delays and paths in this example are **fixture-only**, not live
provider entitlement/history/publication evidence. Replace the source identity,
feature/ticker specification and paths with those of the rebuilt artifact and
persisted history. No schema initialization, data updates, provider requests,
email or trade submission occur in simulation.

```json
{
  "source": {
    "provider": "polygon",
    "endpoint": "/v2/aggs/grouped/locale/us/market/stocks/{date}",
    "market": "us-stocks",
    "universe": "us-stocks-excluding-otc",
    "adjustment": "adjusted",
    "interval": "1d"
  },
  "data_root": "fixture-data",
  "database_config": "fixture-db.id",
  "features": {
    "ticker_ids": [17, 3],
    "lookback_sessions": 2,
    "signal_mode": "previous_close",
    "interval": "1d",
    "missing_history": "unavailable",
    "feature_order": ["close_over_first_window_close_minus_one"],
    "adjustment": "adjusted"
  },
  "start_date": "2024-07-08",
  "end_date": "2024-07-11",
  "availability_policy": "strict",
  "data_snapshot": null,
  "allocation": {"policy": "alternate_sessions", "anchor_date": "2024-07-08"},
  "initial_capital": "1000.00",
  "decision_minutes_before_close": 30,
  "publication": {"delay_minutes": 15, "evidence": "Fixture-only publication"},
  "execution_audit_cutoff": "2024-07-11T21:00:00+00:00",
  "eligibility": {"minimum_transactions": 200},
  "top_k": 1,
  "fee_per_fill": "0.00",
  "retraining": null
}
```

The same parser-valid, non-secret fixed-period fixture is checked in at
[`examples/stage5/fixed-later-simulation.json`](../examples/stage5/fixed-later-simulation.json).
It uses disposable `fixture-data`/`fixture-database.json` paths and strict
previous-close inputs; replace those paths and source identity with the rebuilt
artifact's verified storage before an operational run. The corresponding
chronological-retraining configuration is
[`examples/stage5/chronological-retraining-simulation.json`](../examples/stage5/chronological-retraining-simulation.json).

```powershell
& '<configured-python>' -m stockguidance.cli.simulate --config simulation.json --model-policy fixed --artifact models/pre-period.sgmodel --artifact-id '<64-character-artifact-sha256>'
```

Set `allocation.policy` to `staggered_halves` for the second schedule. Initial
capital must split equally into whole cents. For a fixed exported ensemble add
`--artifact-kind ensemble`. The `simulate_trading` console script becomes
available on the next ordinary installation; module/root commands work directly.

For chronological retraining replace `retraining: null` with:

```json
{
  "start_date": "2024-07-03",
  "end_date": "2024-07-11",
  "decision_minutes_before_close": 30,
  "every_buy_decisions": 2,
  "model": {"hidden_widths": [4], "final_activation": "none"},
  "training": {"epochs": 2, "batch_size": 2, "device": "cpu", "seed": 31}
}
```

```powershell
& '<configured-python>' -m stockguidance.cli.simulate --config simulation-retrain.json --model-policy chronological_retrain --artifacts-directory models/walk-forward
```

The walk-forward example begins before the evaluation range so its first model
has bootstrap history. Each retraining artifact is written only to the explicit
`--artifacts-directory`; it is never discovered from an experiment directory.

The only writes are explicitly requested retraining artifacts. Output is JSON
on stdout by default or text with `--format text`. Reports contain event-ledger
transitions, plans, models/scores, execution evidence, cash categories,
independent balances, realized PnL/returns/fees, marked equity, open positions,
stale marks and benchmarks. Exit **0** means a successful complete run; **2**
means invalid configuration or a completed run with skipped decisions, missing
fills/marks/mature benchmarks; **1** means a required setup/model/training/
execution/reporting failure. Expected end-period open positions and immature
benchmarks do not by themselves make a run incomplete. Inspect `successful`,
`complete`, events and per-benchmark completeness separately.

Simulation configuration accepts the same `availability_policy` values as
training. `strict` is the default and uses actual receipts at each historical
decision cutoff. `retrospective_daily_previous_close` requires the explicit
aware `data_snapshot` and the matching research artifact; it applies the
evidenced close-plus-publication-delay assumption to verified previous-close
features, labels and liquidity while preserving actual receipt times. The
policy and snapshot are reported, included in sample/cache and artifact
identities, and must match fixed or chronological-retraining evaluation. It
rejects `entry_open`, future/unpublished inputs and immature labels. Results
must be described as retrospective research, not original point-in-time replay;
current corrected/adjusted history and the chosen universe can contain hindsight.

## Capital-aware recommendations and state

Recommendation accepts `--portfolio-state portfolio.json` or, at the initial
anchor only, `--capital '1000.00'`. It calls the same `plan_orders` function but
never applies fills or mutates the snapshot. Later entries require supplied
actual state; a ranked list alone does not enforce cash rest. Fees can be set
with `--fee-per-fill '1.00'`. See [recommendations.md](recommendations.md).

An initial staggered snapshot has this exact allowlisted schema:

```json
{
  "schema": "stockguidance-portfolio-1",
  "as_of": "2024-07-08T19:00:00+00:00",
  "initial_capital": "1000.00",
  "policy": "staggered_halves",
  "anchor_session": "2024-07-08",
  "allocations": [
    {"name": "A", "available_cash": "500.00", "realized_pnl": "0.00", "fees_paid": "0.00", "positions": [], "resting": []},
    {"name": "B", "available_cash": "500.00", "realized_pnl": "0.00", "fees_paid": "0.00", "positions": [], "resting": []}
  ]
}
```

A position contains `ticker_id`, decimal-string `quantity`, `entry_session`,
intended `exit_session`, decimal-string `entry_price` and `cost_basis` including
entry fee. Resting proceeds contain decimal-string `amount`, `sale_session` and
`eligible_session`, which must be the next authoritative exchange session.
Snapshot timing cannot follow the recommendation decision. Positions must
already have filled, follow their allocation schedule, and remain in the
snapshot until an actual sale is recorded. Every allocation's cash + resting
proceeds + position cost bases must equal its initial share + realized PnL.
`portfolio.serialization.portfolio_payload/decode_portfolio` round-trip these
states; a simulation's `final_portfolio` is a simulated snapshot, not evidence
that real trades happened.

The public simulation API is `simulation.engine.simulate(request, boundary,
calendar, scores, prices) -> SimulationResult`. The score sources are
`FixedModelScores` and `ChronologicalModelScores`, sharing `HistoricalSignals`;
the latter takes `WalkForwardTraining`. Pure ledger/planning/state/valuation
functions live under `portfolio/`; historical fills/events/benchmarks live under
`simulation/`; rendering lives under `reporting/`. No application invokes a CLI.

Old open-to-close models, score CSVs, NPZ caches and numeric-date simulation
switches are incompatible. Rebuild models/datasets under Stages 5/6. Stage 9
removes legacy viewer/metrics/controller/incremental callers of root helpers and
obsolete formats; all supported frontends use typed packages. Stage 10 adds the
[entry-opening signal and matched chronological comparison](entry_open.md), using
stored original receipts and the same execution/schedule rules. Missing openings
skip anchored decisions without dropping positions or moving sale sessions. The
retained hardcoded key is `DEFAULT_API_KEY` in `polygon_fetch.py`; eventual
external configuration remains future work and its value is never copied here.

The cross-stage acceptance fixture also proves the fixed-model chronology: the
subset artifact's final mature label precedes the later simulation range, the
simulation performs no retraining, and feature/label reads do not cross each
decision cutoff. Use the reported artifact ID rather than an archive file hash.

## Stage 10: train-then-simulate, paired schedules, and replay

The configurable simulation defaults are one selected ticker, `1000.00` initial
capital, and ten exchange sessions. `train_then_simulate` fits one artifact on
the explicitly supplied pre-evaluation decisions, requires their labels to be
mature before the first evaluation decision, and reuses that artifact for the
whole simulation. `chronological_retrain` remains an explicit expanding-history
policy; fixed-artifact simulation remains unchanged.

`simulation.persistence.persist_simulation_result` writes the versioned
`stockguidance-simulation-2` report and the run manifest's prediction,
eligibility, exclusion, execution-quote, trade, equity, benchmark, and
provenance sections. The report retains all ordered model-universe scores, not
only the selected top-n, so a changed simulation top-n can be checked rather
than silently approximated. Missing entries, exits, and end positions retain
the engine's existing explicit accounting semantics.

`simulation.orchestration.simulate_paired` runs alternate-session and
staggered-half schedules against one memoized forecast set and independent
portfolios. `simulation.persistence.replay_saved_simulation` creates a REPLAY
container with `trial1` beneath the selected source trial and consumes only saved scores and execution quotes; it does not load
a model, query a database, or contact a provider. A changed allocation schedule
requires saved scores for every affected session, and a changed top-n requires
the full saved model universe. `rerun_pinned_simulation` creates a separate
RERUN container with `trial1` using explicitly supplied typed score/price sources and records the
chosen data revision; it never mutates the parent run.

Failure manifests retain the exception type and message for local diagnosis;
the run-contract sanitizer redacts credential-shaped values. CLI output remains
generic, and no production database, live provider, or trade endpoint is used
by replay or rerun services.


Ensemble decisions combine every ticker before eligibility and top-k filtering:
`score_sum` adds raw network outputs per ticker and selects the highest totals.
With a fixed member count this ranks identically to averaging. It preserves
score gaps, but networks with larger output scales can dominate.
`rank_sum` assigns rank 1 to each network's highest score, adds ranks by ticker,
and selects the lowest totals. Ties receive average ranks; final ties use ticker
ID. Reports store negative rank sums to fit the existing highest-score convention.
Ranks ignore score scale but also discard confidence gaps. Both methods are
reported alongside individual members, including at each epoch checkpoint.
Ensembles use available members at each decision and the ticker scores common
to those members. Unavailable members and excluded tickers are recorded. No extra model training is required. `--seedtrials` has been removed;
use `--ensemble-size` (default 1).


Epoch charts use `portfolio_complete`: the simulation
reached its end with current marks and no skipped decisions or unfilled trades.
Missing outcomes in the optional eligible-universe benchmark still make the full
report incomplete, but do not suppress an otherwise complete portfolio. Ensemble
methods appear as separate epoch chart series. A failed parent can contain usable
completed member portfolios; its failure remains visible when ensemble results
are unavailable.


Ensemble aggregation uses network predictions independently of the member
portfolio's fills and holdings. An unfilled order or a retained position in a
member portfolio does not prevent its predictions from contributing. Missing
predictions reduce the contributing member count; when none are usable, only that
decision is skipped. Conflicting observed data or incompatible model inputs still
prevent aggregation;
each ensemble's own trading gaps are recorded on its simulation result.


Partial ensemble coverage is recorded in each decision's `resolution` and in
`data_preparation.ensemble_coverage`. It includes expected/available members,
contributing member counts, excluded ticker IDs, and skipped sessions. Networks
with no forecast for a decision do not vote. Tickers without scores in every
contributing network are excluded rather than receiving a zero score. Raw-score
sums and rank sums therefore compare the same member count for every ticker in
that decision. Missing liquidity excludes a ticker. Available execution quotes
are pooled at the same audit cutoff; prices missing from every member remain
explicit issues. A missing entire execution frame records missing prices for
that session. Other dates continue, and unfilled trades and stale marks remain
visible on the ensemble portfolio's own result.


Epoch charts include successfully simulated portfolios with missing data by
default and display their partial-result count. Uncheck **Include portfolios with
missing data** to restrict the graph to fully executed portfolios. Failed runs
without usable results remain excluded; gaps and stale marks are not relabeled
as complete.


When a selected purchase has no entry quote, execution tries the remaining
eligible recommendations in descending decision-time score order. Reserve
candidates are frozen before execution; eligibility excludes missing recent
prices and known interior history gaps. Each replacement uses the original
order budget, avoids duplicates and preserves the other selected orders. If
no eligible reserve can fill, that budget remains cash and an unfilled-buy
event is recorded. Replacement orders and actual fills are recorded separately
from the original recommendations.

This is a conditional execution assumption: entry-close availability determines
whether to use a reserve, while scores and eligibility remain fixed at the
original decision. It does not imply that a live replacement order submitted
after a closing rejection could receive that same closing price. The universe
benchmark continues to describe original recommendations, not substituted fills.


The universe benchmark averages available close-to-close returns over the
original decision-eligible universe. A ticker contributes only when both
session prices are usable and, when transaction evidence is present, both
sessions have positive transaction counts. Missing/nontrading outcomes are
excluded, not assigned zero returns. Reports show `eligible_count`,
`available_count` and `excluded_count`; percentiles use this same available
pool. A nonempty pool is a complete benchmark even when some tickers are
excluded. An empty pool remains unavailable. Selected-return diagnostics still
require every selected outcome, and missing marks on held positions remain
explicit portfolio valuation problems. Older saved execution evidence without
transaction counts uses price availability alone. Existing saved benchmark
values are not rewritten.
