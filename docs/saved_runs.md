# Saved-run foundation

Saved runs use the versioned `stockguidance-run-2` contract. It is a
filesystem-only service: reading, listing, validating, and inspecting a run do
not open a database, contact a provider, import Torch, or execute a model.

## Directory layout

The default root is `<project>/runs`. Pass `runs_root` to
`RunDirectoryService` or `--runs-root` to the inspection CLI to use another
root. Runtime runs are ignored by Git.

Each run has a collision-free directory containing:

```text
<runs-root>/<run-id>/
  manifest.json
  manifest.listing.json  # disposable GUI listing cache
  manifest.summary.json  # disposable GUI metadata cache
  artifacts/
  checkpoints/
  reports/
```

Simulation runs are containers for trials. A standalone simulation saves results
under `<simulation-id>/trial1/`; sweeps contain one simulation child per parameter
set, each containing `trial1/`, `trial2/`, etc. Operations include `sweep`,
`simulation`, and `trial`. Replay/rerun containers also place results in `trial1`.

Run IDs are safe paths relative to the collection root, for example
`sweep-<id>/simulation-range-1y-layers-64-64/trial1`. `parent_run_id` must match
the containing run directory. The common service discovers nested manifests,
so listing, inspection, child filtering and the GUI use the same root for every
operation. `create(..., run_id="trial1")` names one directory within its parent;
returned handles contain the full relative run ID.

Container reports use `stockguidance-run-group-1` at `reports/group.json`.
They list child status, parameters, actual resolved seeds/dates, and metrics.
Simulation aggregates include only completed, complete trials; failures and
incomplete/unfinished trials remain visible. A failed child makes its container
fail; incomplete children give the container an incomplete report. Sweep reports
list simulation parameter-set summaries. There is no aggregation that treats
returns from different parameter sets as a single trading strategy.

`manifest.json` is written and replaced atomically. Its original settings are
sanitized at creation; credential-shaped fields are replaced with
`[REDACTED]`. Resolved settings are a separate field and may be added while a
run is pending or running. No unrelated dirty-tree files or credential file
contents are copied into a manifest.

The reports GUI reads compact listing caches for discovery and loads configuration
and chart metadata from summary caches when a run is selected. These files omit
detailed prediction and trading histories. They are written with new manifests;
older runs build them on first inspection. File size and nanosecond modification
time tie each cache to its authoritative manifest. Missing, corrupt, or stale
caches are rebuilt automatically. Full report inspection and validation still
read the original manifest. Caches may be deleted without losing run results;
read-only directories work without persistent caching.

The manifest reserves identity, resolution, universe, specifications,
provenance, artifact, prediction, eligibility, exclusion, metric, report,
trade, equity, and benchmark sections for later stages. Empty sections mean
that work has not populated them; they are not successful placeholder results.

## Recommendation runs

Stage 9 recommendation attempts use the same lifecycle and save both success
and failure. A completed recommendation stores its external model reference,
artifact-owned specifications, refresh/data provenance, all ordered scores
before top-n filtering, all eligibility evidence and exclusions, aggregate
score metrics, and `reports/recommendation.json`. A failed attempt stores a
generic stage/code failure record without raw provider, database, or
credential text. The saved run is inspectable with the database-free commands
below and can be validated without loading a model or opening a database.

`validate-only` recommendation runs record that mode and the verified data
revision. They use read-only readiness checks: no provider request, update
operation, schema migration, or database write is part of the validate-only
path.

## Lifecycle

The process state transitions are:

```text
pending -> running -> completed
pending ----------------> failed
running -----------------> failed
```

An incomplete simulation report is represented separately by
`report_state="incomplete"` and `incomplete_report` while the process itself
can still be `completed`. A process failure uses `status="failed"` and a
sanitized failure record. Parent runs are immutable; replay, rerun, or rescore
children store `parent_run_id` and never rewrite the parent.

Local artifacts and checkpoints are outside the manifest and are recorded by a
SHA256 digest plus a relative path. External artifacts require an explicit
external reference and digest. `validate` checks local file existence and
content identity.

## Python API

```python
from stockguidance.runs import RunConfig, RunDirectoryService, RunOperation

service = RunDirectoryService(runs_root="runs")
handle = service.create(
    RunConfig(RunOperation.TRAINING, {"epochs": 3, "database_config": "fixture-dbinfo.id"})
)
service.start(handle.run_id)
service.update_sections(
    handle.run_id,
    resolved_configuration={"resolved": "stored separately"},
    sections={"identity": {"source_revision": "fixture-1"}},
)
service.complete(handle.run_id)

manifest = service.validate(handle.run_id)
summaries = service.list_runs()
```

`RunOperation` names `sweep`, `simulation`, `trial`, `training`,
`recommendation`, `replay`, `rerun`, and `rescore`. Later workflows are responsible for filling
their typed sections and saving their reports, predictions, or execution
evidence through this foundation.

## Database-free inspection commands

These commands only inspect the selected filesystem root:

```powershell
.venv\Scripts\python.exe -m stockguidance.cli.runs --runs-root runs list
.venv\Scripts\python.exe -m stockguidance.cli.runs --runs-root runs read <run-id>
.venv\Scripts\python.exe -m stockguidance.cli.runs --runs-root runs validate <run-id>
```

The CLI emits a generic failure response for corrupt, incomplete, unavailable,
or incompatible manifests so raw exception text is not exposed. It does not
repair a run, migrate a schema, refresh data, or rerun a workflow.
