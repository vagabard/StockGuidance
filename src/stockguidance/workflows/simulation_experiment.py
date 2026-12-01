"""Command-level simulation date/seed trials for every model policy."""

from argparse import Namespace
from dataclasses import replace
from datetime import date, timedelta
import json
from pathlib import Path
from typing import Any

from stockguidance.calendar.clock import SystemClock
from stockguidance.calendar.exchange import ExchangeCalendar
from stockguidance.recommendations.configuration import ArtifactKind
from stockguidance.runs.contracts import RunConfig, RunOperation
from stockguidance.runs.service import RunDirectoryService
from stockguidance.simulation.configuration import EvaluationPolicy
from stockguidance.simulation.jobs import SimulationConfiguration, load_configuration
from stockguidance.simulation.options import SimulationOptions
from stockguidance.simulation.trial_dates import trial_dates, write_json
from stockguidance.workflows.flexible_simulation import resolve_simulation
from stockguidance.workflows.simulation_trials import SimulationTrialsResult, execute_simulation_trials


def _dated_configuration(configuration: SimulationConfiguration, end_date: str) -> SimulationConfiguration:
	"""Treat sampled dates as the session immediately before evaluation."""
	day = date.fromisoformat(end_date)
	anchor_padding = max(30, (configuration.start - configuration.anchor_date).days * 2)
	calendar = ExchangeCalendar(configuration.source.calendar_id,
		min(day, configuration.anchor_date) - timedelta(days=anchor_padding), max(day, configuration.end or configuration.start) + timedelta(days=max(45, configuration.horizon_sessions * 5)))
	start = calendar.shift(calendar.session(day), 1).session_date
	anchor_offset = calendar.session(configuration.start).sequence - calendar.session(configuration.anchor_date).sequence
	anchor = calendar.shift(calendar.session(start), -anchor_offset).session_date
	horizon = configuration.horizon_sessions if configuration.end is None else len(calendar.sessions(configuration.start, configuration.end))
	end = calendar.shift(calendar.session(start), horizon - 1).session_date
	settings = configuration.retraining
	if settings is not None:
		delta = start - configuration.start
		settings = replace(settings, start=settings.start + delta, end=settings.end + delta)
	return replace(configuration, start=start, end=end, anchor_date=anchor, retraining=settings, prepared_history=None)


def run_simulation_experiment(arguments: Any) -> SimulationTrialsResult:
	base = None if arguments.flexible else load_configuration(arguments.config)
	root = arguments.runs_root if arguments.runs_root is not None else None if base is None else base.runs_root
	settings = dict(vars(arguments))
	if arguments.config is not None:
		settings["configuration"] = json.loads(arguments.config.read_text(encoding="utf-8"))
		if root is None and isinstance(settings["configuration"], dict) and settings["configuration"].get("runs_root") is not None:
			root = Path(str(settings["configuration"]["runs_root"]))
	service = RunDirectoryService(root)
	parent = service.create(RunConfig(RunOperation.SIMULATION, settings))
	service.start(parent.run_id)
	try:
		if arguments.config is not None:
			write_json(parent.directory / "settings.json", settings["configuration"])
		sampled = arguments.datetrials is not None or arguments.dates_file is not None
		dates = None
		if sampled:
			calendar_id = arguments.calendar if base is None else base.source.calendar_id
			horizon = arguments.simulation_period if base is None else base.horizon_sessions
			if base is not None and base.end is not None:
				calendar = ExchangeCalendar(calendar_id, base.start - timedelta(days=14), base.end + timedelta(days=14))
				horizon = len(calendar.sessions(base.start, base.end))
			dates = trial_dates(arguments.dates_file or parent.directory / "dates.json",
				start=arguments.date_start, end=arguments.date_end,
				trials=arguments.datetrials,
				seed=arguments.seed, horizon=horizon,
				calendar_id=calendar_id, now=SystemClock().now())
			write_json(parent.directory / "dates.json", dates)
		definitions = tuple({"date_trial": index, "seed_trial": offset + 1, "seed_offset": offset,
			"sampled_end": end} for index, end in enumerate([None] if dates is None else dates["end_dates"], 1)
			for offset in range(arguments.ensemble_size))
		def resolve(definition: dict[str, object]) -> tuple[SimulationConfiguration, SimulationOptions]:
			values = Namespace(**vars(arguments))
			if values.config is not None:
				values.config = parent.directory / "settings.json"
			values.artifacts_directory = parent.artifacts_directory if values.model_policy != "fixed" else None
			end = definition["sampled_end"]
			if values.flexible:
				if end is not None:
					if values.model_policy == "fixed":
						day = date.fromisoformat(str(end))
						calendar = ExchangeCalendar(values.calendar, day - timedelta(days=14), day + timedelta(days=14))
						values.simulation_start_date = str(calendar.shift(calendar.session(day), 1).session_date)
					else:
						values.end_date = str(end)
						values.simulation_start_date = None
				configuration, options = resolve_simulation(values)
			else:
				assert base is not None
				configuration = base if end is None else _dated_configuration(base, str(end))
				options = SimulationOptions(EvaluationPolicy(values.model_policy), values.artifact, values.artifact_id,
					ArtifactKind(values.artifact_kind), values.artifacts_directory,
					epochs=getattr(values, "epochs", None), simulate_every=getattr(values, "simulate_every", None), recency_decay=getattr(values, "recency_decay", None))
			if dates is not None and configuration.source.calendar_id != dates["calendar_id"]:
				raise ValueError("Sampled date calendar differs from the simulation calendar")
			return configuration, options
		return execute_simulation_trials(service, parent, definitions, resolve)
	except Exception as error:
		service.fail(parent.run_id, stage="planning", code=type(error).__name__, message="Required simulation planning failed")
		raise
