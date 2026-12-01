"""Cross parameter sets over the common simulation date/seed trial runner."""

from dataclasses import dataclass, replace
from datetime import date
from pathlib import Path
from typing import Any
import re

from stockguidance.calendar.clock import SystemClock
from stockguidance.config.training import decode_training_configuration
from stockguidance.recommendations.resolution import resolve_start
from stockguidance.runs.contracts import RunConfig, RunOperation
from stockguidance.runs.groups import save_group
from stockguidance.runs.service import RunDirectoryService
from stockguidance.simulation.trial_dates import trial_dates, write_json
from stockguidance.simulation.jobs import SimulationConfiguration
from stockguidance.simulation.options import SimulationOptions
from stockguidance.workflows.flexible_recommendation import load_setup
from stockguidance.workflows.flexible_simulation import SimulationSetup, resolve_simulation
from stockguidance.workflows.simulation_trials import epoch_checkpoints, execute_simulation_trials


def training_range(value: str) -> str:
	if re.fullmatch(r"[1-9]\d*[dy]", value) is None:
		raise ValueError("Training ranges require a positive duration such as 183d, 1y or 2y")
	return value


@dataclass(frozen=True)
class SweepOptions:
	dates_file: Path | None
	training_ranges: tuple[str, ...]
	hidden_layers: tuple[tuple[int, ...], ...] = ((64, 64),)
	simulation: SimulationSetup = SimulationSetup()
	date_start: str | None = None
	date_end: str | None = None
	datetrials: int | None = None
	seed: int | None = None
	calendar_id: str = "XNYS"
	output_directory: Path | None = None
	plan_only: bool = False
	ensemble_size: int = 1


def run_sweep(options: SweepOptions) -> dict[str, Any]:
	if not options.training_ranges or len(set(options.training_ranges)) != len(options.training_ranges):
		raise ValueError("Provide distinct training ranges")
	for duration in options.training_ranges:
		training_range(duration)
	if not options.hidden_layers or len(set(options.hidden_layers)) != len(options.hidden_layers):
		raise ValueError("Provide distinct hidden-layer architectures")
	if options.ensemble_size < 1 or options.datetrials is not None and options.datetrials < 1:
		raise ValueError("Date and seed trial counts must be positive")
	shared = options.simulation
	for value in (shared.epochs, shared.simulate_every):
		if value is not None and (type(value) is not int or value < 1):
			raise ValueError("Epoch counts and simulation intervals must be positive integers")
	if shared.model_policy != "train_then_simulate" or shared.artifact is not None:
		raise ValueError("Independent sweeps train a fresh model for every trial")
	setup = load_setup(shared.config, start="-1y", tickers=shared.tickers,
		trim=shared.trim_dollar_volume_percent, sample=shared.volume_sample_sessions,
		minimum_transactions=shared.minimum_transactions, dbinfo=shared.dbinfo_file,
		data_root=shared.data_root, runs_root=shared.runs_root)
	base = setup.template or {}
	training = base.get("retraining") or {}
	for widths in options.hidden_layers:
		effective_training = decode_training_configuration(training.get("training", base.get("training", {})),
			{**training.get("model", base.get("model", {})), "hidden_widths": list(widths)})
	checkpoints = () if shared.simulate_every is None else epoch_checkpoints(
		effective_training.epochs if shared.epochs is None else shared.epochs, shared.simulate_every)
	output = options.output_directory
	if output is not None and output.exists():
		raise ValueError("Sweep output directory already exists; choose a new directory")
	service = RunDirectoryService(shared.runs_root if output is None else output.resolve().parent)
	parent = service.create(RunConfig(RunOperation.SWEEP, vars(options)),
		run_id=None if output is None else output.name)
	if not options.plan_only:
		service.start(parent.run_id)
	try:
		dates = trial_dates(options.dates_file or parent.directory / "dates.json", start=options.date_start, end=options.date_end,
			trials=options.datetrials,
			seed=options.seed, horizon=shared.simulation_period, calendar_id=options.calendar_id, now=SystemClock().now())
		write_json(parent.directory / "dates.json", dates)
		write_json(parent.directory / "settings.json", base)
		for duration in options.training_ranges:
			for widths in options.hidden_layers:
				name = f"simulation-range-{duration}-layers-{'-'.join(map(str, widths))}"
				child = service.create(RunConfig(RunOperation.SIMULATION,
					{"training_range": duration, "hidden_layers": list(widths), "dates_id": dates["dates_id"],
					 "simulation_period_sessions": shared.simulation_period, "shared_options": vars(shared), "settings": base}, parent.run_id), run_id=name)
				definitions = tuple({"date_trial": index, "seed_trial": offset + 1, "seed_offset": offset,
					"training_start": str(resolve_start(f"-{duration}", date.fromisoformat(end))), "training_end": end}
					for index, end in enumerate(dates["end_dates"], 1) for offset in range(options.ensemble_size))
				if options.plan_only:
					for index, definition in enumerate(definitions, 1):
						trial_handle = service.create(RunConfig(RunOperation.TRIAL, definition, child.run_id), run_id=f"trial{index}")
						for checkpoint_index, epoch in enumerate(checkpoints, 1):
							service.create(RunConfig(RunOperation.TRIAL, {"epochs": epoch, "checkpoint_index": checkpoint_index}, trial_handle.run_id), run_id=f"epoch-{epoch}")
						if checkpoints:
							save_group(service, trial_handle)
					if options.ensemble_size > 1:
						for date_index in range(1, len(dates["end_dates"]) + 1):
							for checkpoint in (range(1, len(checkpoints) + 1) if checkpoints else (0,)):
								for method in ("score_sum", "rank_sum"):
									service.create(RunConfig(RunOperation.TRIAL, {"date_trial": date_index,
										"ensemble_method": method, "ensemble_size": options.ensemble_size, "checkpoint": checkpoint}, child.run_id),
										run_id=f"ensemble-{date_index}-{checkpoint}-{method}")
					save_group(service, child)
				else:
					service.start(child.run_id)
					def resolve(definition: dict[str, object], architecture: tuple[int, ...] = widths) -> tuple[SimulationConfiguration, SimulationOptions]:
						trial = replace(shared, config=parent.directory / "settings.json", start_date=str(definition["training_start"]),
							end_date=str(definition["training_end"]), hidden_layers=architecture, simulation_start_date=None,
							runs_root=service.runs_root, artifacts_directory=child.artifacts_directory)
						configuration, model = resolve_simulation(trial)
						if configuration.source.calendar_id != options.calendar_id:
							raise ValueError("Sweep date calendar differs from the database calendar")
						return configuration, model
					execute_simulation_trials(service, child, definitions, resolve)
				save_group(service, parent)
		report = save_group(service, parent, finalize=not options.plan_only)
		total_trials = len(dates["end_dates"]) * options.ensemble_size * len(options.training_ranges) * len(options.hidden_layers)
		report.update(output_directory=str(parent.directory), total_trials=total_trials,
			dates_id=dates["dates_id"])
		report["total_simulations"] = (total_trials + (0 if options.ensemble_size == 1 else
			2 * len(dates["end_dates"]) * len(options.training_ranges) * len(options.hidden_layers))) * max(1, len(checkpoints))
		if checkpoints:
			report["epoch_checkpoints"] = list(checkpoints)
		return report
	except Exception as error:
		service.fail(parent.run_id, stage="sweep", code=type(error).__name__, message="Required sweep planning or reporting failed")
		raise
