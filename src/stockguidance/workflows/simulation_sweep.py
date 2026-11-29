"""Persist paired random dates and run independent train/simulate experiments."""

from dataclasses import dataclass, replace
from datetime import date, datetime, timedelta
from decimal import Decimal
import csv
import io
import json
from pathlib import Path
import random
import re
import sys
from typing import Any
from uuid import uuid4

from stockguidance.calendar.clock import SystemClock
from stockguidance.calendar.exchange import ExchangeCalendar
from stockguidance.config.training import decode_training_configuration
from stockguidance.database.prepared_history import PreparationRequired
from stockguidance.market_data.atomic import atomic_write
from stockguidance.market_data.identity import content_id
from stockguidance.portfolio.precision import ExecutionPolicy
from stockguidance.portfolio.serialization import decimal_text
from stockguidance.recommendations.resolution import RecommendationDateError, resolve_requested_dates, resolve_start
from stockguidance.reporting.simulation import simulation_payload
from stockguidance.workflows.flexible_recommendation import load_setup
from stockguidance.workflows.flexible_simulation import SimulationSetup, resolve_simulation
from stockguidance.workflows.simulation_runtime import assemble_and_simulate


def training_range(value: str) -> str:
	if re.fullmatch(r"[1-9]\d*[dy]", value) is None:
		raise ValueError("Training ranges require a positive duration such as 183d, 1y or 2y")
	return value


def write_json(path: Path, value: object) -> None:
	atomic_write(path, (json.dumps(value, indent=2, sort_keys=True, allow_nan=False) + "\n").encode("utf-8"))


def save_summary(output: Path, plan: dict[str, Any]) -> None:
	write_json(output / "summary.json", plan)
	stream = io.StringIO(newline="")
	columns = ("trial", "training_range", "training_start", "training_end", "hidden_layers", "status",
		"start_session", "end_session", "initial_capital", "final_equity", "total_return", "report", "message")
	writer = csv.DictWriter(stream, fieldnames=columns, extrasaction="ignore")
	writer.writeheader()
	writer.writerows(plan["trials"])
	atomic_write(output / "summary.csv", stream.getvalue().encode("utf-8"))


def trial_dates(path: Path, *, start: str | None, end: str | None, trials: int | None,
	seed: int | None, horizon: int, calendar_id: str, now: datetime) -> dict[str, Any]:
	"""Sample without replacement once; never replace dates on reuse or failures."""
	if horizon < 1 or trials is not None and trials < 1:
		raise ValueError("Simulation period and number of trials must be positive")
	if path.exists():
		payload = json.loads(path.read_text(encoding="utf-8"))
		identity = payload.pop("dates_id", None)
		if payload.get("schema") != "stockguidance-trial-dates-1" or content_id(payload) != identity:
			raise ValueError("Saved trial dates are invalid or have changed")
		if payload["calendar_id"] != calendar_id:
			raise ValueError("Saved trial dates use a different exchange calendar")
		if trials is not None and trials != len(payload["end_dates"]):
			raise ValueError("--trials differs from the saved dates; use a new --dates-file for a new sample")
		if seed is not None and seed != payload["seed"]:
			raise ValueError("--seed differs from the saved dates; use a new --dates-file for a new sample")
		if start is not None or end is not None:
			bounds = resolve_requested_dates(start or payload["window_start"], end or payload["window_end"], now)
			if tuple(map(str, bounds)) != (payload["window_start"], payload["window_end"]):
				raise ValueError("Date window differs from the saved dates; omit the window to reuse or select a new --dates-file")
	else:
		first, last = resolve_requested_dates(start or "-1y", end, now)
		calendar = ExchangeCalendar(calendar_id, first - timedelta(days=14), last + timedelta(days=max(45, horizon*5)))
		eligible = [s.session_date.isoformat() for s in calendar.sessions(first, last)
			if calendar.shift(s, horizon).closes_at <= now]
		count = trials if trials is not None else 5
		if count > len(eligible):
			raise ValueError(f"Requested {count} trials but only {len(eligible)} eligible trading dates have a completed simulation period")
		resolved_seed = seed if seed is not None else 31
		payload = {"schema": "stockguidance-trial-dates-1", "calendar_id": calendar_id,
			"calendar_version": calendar.version, "window_start": str(first), "window_end": str(last),
			"seed": resolved_seed, "sampling": "uniform_without_replacement_over_eligible_exchange_sessions",
			"selection_horizon_sessions": horizon, "eligible_count": len(eligible),
			"created_at": now.isoformat(), "end_dates": sorted(random.Random(resolved_seed).sample(eligible, count))}
		identity = content_id(payload)
	dates = tuple(date.fromisoformat(value) for value in payload["end_dates"])
	if not dates or tuple(sorted(set(dates))) != dates:
		raise ValueError("Saved trial dates must be distinct and chronological")
	calendar = ExchangeCalendar(calendar_id, dates[0] - timedelta(days=14), dates[-1] + timedelta(days=max(45, horizon*5)))
	if calendar.version != payload["calendar_version"]:
		raise ValueError("Exchange calendar version differs from the saved trial dates")
	if any(calendar.shift(calendar.session(day), horizon).closes_at > now for day in dates):
		raise ValueError("A saved trial date does not have a completed simulation period; dates were not changed")
	result = {**payload, "dates_id": identity}
	if not path.exists():
		write_json(path, result)
	return result


@dataclass(frozen=True)
class SweepOptions:
	dates_file: Path
	training_ranges: tuple[str, ...]
	hidden_layers: tuple[tuple[int, ...], ...] = ((64, 64),)
	simulation: SimulationSetup = SimulationSetup()
	date_start: str | None = None
	date_end: str | None = None
	trials: int | None = None
	seed: int | None = None
	calendar_id: str = "XNYS"
	output_directory: Path | None = None
	plan_only: bool = False


def run_sweep(options: SweepOptions) -> dict[str, Any]:
	"""Each cell owns its model, cash, run directory and readable report."""
	if not options.training_ranges or len(set(options.training_ranges)) != len(options.training_ranges):
		raise ValueError("Provide distinct training ranges")
	for duration in options.training_ranges:
		training_range(duration)
	if not options.hidden_layers or len(set(options.hidden_layers)) != len(options.hidden_layers):
		raise ValueError("Provide distinct hidden-layer architectures")
	shared = options.simulation
	if shared.model_policy != "train_then_simulate" or shared.artifact is not None:
		raise ValueError("Independent sweeps train a fresh model for every trial")
	setup = load_setup(shared.config, start="-1y", tickers=shared.tickers,
		trim=shared.trim_dollar_volume_percent, sample=shared.volume_sample_sessions,
		minimum_transactions=shared.minimum_transactions, dbinfo=shared.dbinfo_file,
		data_root=shared.data_root, runs_root=shared.runs_root)
	base = setup.template or {}
	training = base.get("retraining") or {}
	for widths in options.hidden_layers:
		decode_training_configuration(training.get("training", base.get("training", {})),
			{**training.get("model", base.get("model", {})), "hidden_widths": list(widths)})
	ExecutionPolicy(decimal_text(shared.fee_per_fill or "0.00"))
	if decimal_text(shared.capital or "1000.00") <= 0 or shared.top_k is not None and shared.top_k < 1:
		raise ValueError("Capital and top-k must be positive")
	output = options.output_directory or Path("output") / "simulation-sweeps" / uuid4().hex
	if output.exists() and any(output.iterdir()):
		raise ValueError("Sweep output directory is not empty; choose a new directory to preserve existing trials")
	dates = trial_dates(options.dates_file, start=options.date_start, end=options.date_end,
		trials=options.trials, seed=options.seed, horizon=shared.simulation_period,
		calendar_id=options.calendar_id, now=SystemClock().now())
	cells = []
	for duration in options.training_ranges:
		for widths in options.hidden_layers:
			for index, end_date in enumerate(dates["end_dates"], 1):
				cell_id = f"trial-{index:03d}__range-{duration}__layers-{'-'.join(map(str,widths))}"
				cells.append({"id": cell_id, "trial": index, "training_range": duration,
					"training_start": str(resolve_start(f"-{duration}", date.fromisoformat(end_date))),
					"training_end": end_date, "hidden_layers": list(widths), "status": "planned"})
	# Save the exact date set and settings before the first model fit.
	write_json(output / "dates.json", dates)
	write_json(output / "settings.json", base)
	plan: dict[str, Any] = {"schema": "stockguidance-simulation-sweep-1", "dates_id": dates["dates_id"],
		"dates_file": str(options.dates_file.resolve()), "output_directory": str(output.resolve()),
		"simulation_period_sessions": shared.simulation_period, "total_trials": len(cells), "trials": cells,
		"shared_options": {name: str(value) if isinstance(value, Path) else value for name, value in vars(shared).items()},
		"complete": False}
	save_summary(output, plan)
	if options.plan_only:
		return plan
	for number, cell in enumerate(cells, 1):
		folder = output / cell["id"]
		trial = replace(shared, config=output / "settings.json", start_date=cell["training_start"], end_date=cell["training_end"],
			hidden_layers=tuple(cell["hidden_layers"]), simulation_start_date=None,
			runs_root=folder / "runs", artifacts_directory=folder / "models")
		print(f"[{number}/{len(cells)}] {cell['id']} ending {cell['training_end']}", file=sys.stderr, flush=True)
		cell["status"] = "running"
		save_summary(output, plan)
		try:
			cell["stage"] = "preparing_training_history"
			configuration, model = resolve_simulation(trial)
			if configuration.source.calendar_id != options.calendar_id:
				raise ValueError("Sweep date calendar differs from the database calendar")
			cell["stage"] = "training_and_simulation"
			print(f"    Training and simulating {configuration.start} through {configuration.end}", file=sys.stderr, flush=True)
			result = assemble_and_simulate(configuration, model)
			cell["stage"] = "reporting"
			report = simulation_payload(result, schema="stockguidance-simulation-2")
			write_json(folder / "simulation.json", report)
			cell.update(status="complete" if result.successful and result.complete else "incomplete" if result.successful else "failed",
				report=str((folder / "simulation.json").resolve()), start_session=str(result.request.start), end_session=str(result.request.end),
				initial_capital=str(result.request.initial_capital),
				final_equity=None if not result.valuations else str(result.valuations[-1].total_equity),
				total_return=None if not result.valuations else str(result.valuations[-1].total_equity / result.request.initial_capital - Decimal(1)),
				artifacts=[{"path": str(fit.artifact.path.resolve()), "artifact_id": fit.artifact.artifact_id} for _, fit in result.training_runs])
			print(f"    {cell['status']}: {len(result.training_runs)} fit(s); final equity {cell['final_equity']}; report {cell['report']}", file=sys.stderr, flush=True)
		except Exception as error:
			# External exception text may contain connection details. Keep failures
			# visible without replacing sampled dates or exposing credentials.
			message = str(error) if isinstance(error, (PreparationRequired, RecommendationDateError)) else "Required trial preparation, training, simulation or reporting failed"
			cell.update(status="failed", failure=type(error).__name__, message=message)
			write_json(folder / "failure.json", cell)
			print(f"    FAILED during {cell['stage']}: {message}", file=sys.stderr, flush=True)
		save_summary(output, plan)
	plan["complete"] = all(cell["status"] == "complete" for cell in cells)
	plan["counts"] = {status: sum(cell["status"] == status for cell in cells) for status in ("complete", "incomplete", "failed")}
	save_summary(output, plan)
	return plan
