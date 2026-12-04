"""One simulation parameter set, with independent date/seed trials."""

from dataclasses import asdict, dataclass, replace
from datetime import datetime
import sys
from secrets import randbits
from typing import Callable

from stockguidance.database.prepared_history import PreparationRequired, reuse_prepared_history
from stockguidance.config.training import decode_training_configuration
from stockguidance.recommendations.resolution import RecommendationDateError
from stockguidance.runs.contracts import RunConfig, RunOperation
from stockguidance.runs.groups import save_group
from stockguidance.runs.service import RunDirectoryService, RunHandle
from stockguidance.simulation.jobs import SimulationConfiguration
from stockguidance.training.session import TrainingSession
from stockguidance.simulation.options import SimulationOptions
from stockguidance.simulation.persistence import persist_simulation_result
from stockguidance.simulation.result import SimulationResult


@dataclass(frozen=True)
class SimulationTrialsResult:
	report: dict[str, object]
	results: tuple[SimulationResult, ...]
	completed_trials: tuple[tuple[dict[str, object], SimulationResult], ...] = ()


def trial_configuration(configuration: SimulationConfiguration, seed_offset: int, epochs: int | None = None, *, recency_decay: float | None = None) -> SimulationConfiguration:
	settings = configuration.retraining
	if settings is None:
		if seed_offset:
			raise ValueError("Seed trials require a training-based model policy")
		return configuration
	base = configuration.recommendation_setup
	training = settings.configuration
	if base is not None:
		base = dict(base)
		overrides = dict(base.get("retraining") or {})
		defaults = asdict(training)
		model = defaults.pop("model")
		training = decode_training_configuration(
			overrides.get("training", base.get("training", defaults)),
			overrides.get("model", base.get("model", model)))
	seed = randbits(63) if training.seed is None else training.seed
	training = replace(training, seed=(seed + seed_offset) % (2 ** 63), epochs=training.epochs if epochs is None else epochs)
	if recency_decay is not None:
		training = replace(training, recency_decay=recency_decay)
	if base is not None:
		values = asdict(training)
		model = values.pop("model")
		overrides["training"] = values
		overrides["model"] = model
		base["retraining"] = overrides
	return replace(configuration, retraining=replace(settings, configuration=training), recommendation_setup=base)


def epoch_checkpoints(total: int, interval: int) -> tuple[int, ...]:
	"""Always evaluate the final epoch, including a partial last interval."""
	if type(total) is not int or type(interval) is not int or min(total, interval) < 1:
		raise ValueError("Epoch counts and simulation intervals must be positive integers")
	return (*range(interval, total, interval), total)


def execute_simulation_trials(
	service: RunDirectoryService, parent: RunHandle, definitions: tuple[dict[str, object], ...],
	resolve: Callable[[dict[str, object]], tuple[SimulationConfiguration, SimulationOptions]],
) -> SimulationTrialsResult:
	# Resolve can load history before a TrainingSession exists. Keep the cache
	# around resolution and execution, and share it with nested epoch trials.
	with reuse_prepared_history():
		return _execute_simulation_trials(service, parent, definitions, resolve)


def _execute_simulation_trials(
	service: RunDirectoryService, parent: RunHandle, definitions: tuple[dict[str, object], ...],
	resolve: Callable[[dict[str, object]], tuple[SimulationConfiguration, SimulationOptions]],
) -> SimulationTrialsResult:
	"""Create every trial before execution; persist failures and continue the matrix."""
	from stockguidance.workflows.simulation_runtime import _assemble_and_simulate

	handles = [service.create(RunConfig(RunOperation.TRIAL, definition, parent.run_id),
		run_id=f"epoch-{definition['epochs']}" if "checkpoint_index" in definition else f"trial{index}")
		for index, definition in enumerate(definitions, 1)]
	results: list[SimulationResult] = []
	completed_trials: list[tuple[dict[str, object], SimulationResult]] = []
	audit_cutoffs: dict[object, datetime] = {}
	ensemble_members: dict[tuple[object, int], list[SimulationResult]] = {}
	save_group(service, parent)
	for definition, handle in zip(definitions, handles, strict=True):
		print(f"[simulation trial] {handle.run_id}: date={definition.get('date_trial')}, seed={definition.get('seed_trial')}, epochs={definition.get('epochs')}", file=sys.stderr, flush=True)
		service.start(handle.run_id)
		try:
			configuration, options = resolve(definition)
			# Seed members must use one execution cutoff as well as one data
			# snapshot; resolving each member can otherwise supply a later now().
			if "seed_trial" in definition:
				date_key = (definition.get("date_trial"), configuration.source, configuration.start, configuration.end)
				cutoff = audit_cutoffs.setdefault(date_key, configuration.audit_cutoff)
				configuration = replace(configuration, audit_cutoff=cutoff)
			configuration = trial_configuration(configuration, int(str(definition.get("seed_offset", 0))), options.epochs, recency_decay=options.recency_decay)
			if options.artifacts_directory is not None:
				options = replace(options, artifacts_directory=handle.artifacts_directory)
			configuration = replace(configuration, runs_root=service.runs_root)
			service.update_sections(handle.run_id, resolved_configuration={"start_date": str(configuration.start),
				"end_date": str(configuration.end), "training_seed": None if configuration.retraining is None else configuration.retraining.configuration.seed,
				"training_configuration": None if configuration.retraining is None else asdict(configuration.retraining.configuration)})
			if options.simulate_every is not None:
				if configuration.retraining is None or configuration.recommendation_setup is not None:
					raise ValueError("Epoch simulations require one fixed pre-evaluation training period")
				checkpoints = epoch_checkpoints(configuration.retraining.configuration.epochs, options.simulate_every)
				definitions_by_epoch: tuple[dict[str, object], ...] = tuple({"epochs": epoch, "checkpoint_index": index} for index, epoch in enumerate(checkpoints, 1))
				session = TrainingSession()
				def resolve_epoch(item: dict[str, object]) -> tuple[SimulationConfiguration, SimulationOptions]:
					index = int(str(item["checkpoint_index"]))
					session.expected_epoch = 0 if index == 1 else checkpoints[index-2]
					return configuration, replace(options, epochs=int(str(item["epochs"])), simulate_every=None, checkpoint_path=None, resume_from=None, session=session)
				checkpoint_results = execute_simulation_trials(service, handle, definitions_by_epoch, resolve_epoch)
				results.extend(checkpoint_results.results)
				for checkpoint_definition, checkpoint_result in checkpoint_results.completed_trials:
					checkpoint_index = int(str(checkpoint_definition["checkpoint_index"]))
					ensemble_members.setdefault((definition.get("date_trial"), checkpoint_index), []).append(checkpoint_result)
				save_group(service, parent)
				continue
			if options.session is None and options.model_policy.value in ("train_then_simulate", "chronological_retrain") and options.checkpoint_path is None and options.resume_from is None:
				options = replace(options, session=TrainingSession())
			result = _assemble_and_simulate(configuration, options)
			ids = () if options.artifact_id is None else (options.artifact_id,)
			persist_simulation_result(service, handle, result, artifact_ids=ids, performance_only=options.session is not None)
			# Saved results must not keep live GPU models alive after a trial ends.
			result = replace(result,
				training_runs=tuple((timing, replace(training, resident_model=None)) for timing, training in result.training_runs),
				forecasts=tuple(replace(forecast, training=None if forecast.training is None else replace(forecast.training, resident_model=None)) for forecast in result.forecasts))
			results.append(result)
			completed_trials.append((definition, result))
			if "checkpoint_index" not in definition:
				ensemble_members.setdefault((definition.get("date_trial"), 0), []).append(result)
			print(f"[simulation trial] {'complete' if result.complete else 'incomplete' if result.successful else 'failed'}: {len(result.training_runs)} fit(s); report {handle.reports_directory / 'simulation.json'}", file=sys.stderr, flush=True)
		except Exception as error:
			message = str(error) if isinstance(error, (PreparationRequired, RecommendationDateError)) else "Required trial preparation, training, simulation or reporting failed"
			service.fail(handle.run_id, stage="trial", code=type(error).__name__, message=message)
			print(f"[simulation trial] failed: {message}", file=sys.stderr, flush=True)
		save_group(service, parent)
	# Record a failed ensemble even when all member trials for a date failed.
	for definition in definitions:
		day = definition.get("date_trial")
		if "checkpoint_index" not in definition and not any(key[0] == day for key in ensemble_members):
			ensemble_members[(day, 0)] = []
	from stockguidance.simulation.ensemble import simulate_ensemble
	for (date_trial, checkpoint), members in ensemble_members.items():
		expected = sum(item.get("date_trial") == date_trial for item in definitions)
		if expected < 2:
			continue
		for method in ("score_sum", "rank_sum"):
			handle = service.create(RunConfig(RunOperation.TRIAL,
				{"date_trial": date_trial, "ensemble_method": method, "ensemble_size": expected, "checkpoint": checkpoint,
				 **({"epochs": checkpoints[checkpoint - 1]} if checkpoint else {})}, parent.run_id),
				run_id=f"ensemble-{date_trial}-{checkpoint}-{method}")
			service.start(handle.run_id)
			print(f"[simulation ensemble] {handle.run_id}: starting {method} with {len(members)}/{expected} members", file=sys.stderr, flush=True)
			try:
				result = simulate_ensemble(tuple(members), method, expected_size=expected)
				persist_simulation_result(service, handle, result)
				results.append(result)
				print(f"[simulation ensemble] {'complete' if result.complete else 'incomplete' if result.successful else 'failed'}: report {handle.reports_directory / 'simulation.json'}", file=sys.stderr, flush=True)
			except Exception as error:
				service.fail(handle.run_id, stage="ensemble", code=type(error).__name__, message=str(error))
	return SimulationTrialsResult(save_group(service, parent, finalize=True), tuple(results), tuple(completed_trials))
