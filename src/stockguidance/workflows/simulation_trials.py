"""One simulation parameter set, with independent date/seed trials."""

from dataclasses import asdict, dataclass, replace
import sys
from typing import Callable

from stockguidance.database.prepared_history import PreparationRequired
from stockguidance.config.training import decode_training_configuration
from stockguidance.recommendations.resolution import RecommendationDateError
from stockguidance.runs.contracts import RunConfig, RunOperation
from stockguidance.runs.groups import save_group
from stockguidance.runs.service import RunDirectoryService, RunHandle
from stockguidance.simulation.jobs import SimulationConfiguration
from stockguidance.simulation.options import SimulationOptions
from stockguidance.simulation.persistence import persist_simulation_result
from stockguidance.simulation.result import SimulationResult


@dataclass(frozen=True)
class SimulationTrialsResult:
	report: dict[str, object]
	results: tuple[SimulationResult, ...]


def trial_configuration(configuration: SimulationConfiguration, seed_offset: int) -> SimulationConfiguration:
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
	training = replace(training, seed=training.seed + seed_offset)
	if base is not None:
		values = asdict(training)
		model = values.pop("model")
		overrides["training"] = values
		overrides["model"] = model
		base["retraining"] = overrides
	return replace(configuration, retraining=replace(settings, configuration=training), recommendation_setup=base)


def execute_simulation_trials(
	service: RunDirectoryService, parent: RunHandle, definitions: tuple[dict[str, object], ...],
	resolve: Callable[[dict[str, object]], tuple[SimulationConfiguration, SimulationOptions]],
) -> SimulationTrialsResult:
	"""Create every trial before execution; persist failures and continue the matrix."""
	from stockguidance.workflows.simulation_runtime import _assemble_and_simulate

	handles = [service.create(RunConfig(RunOperation.TRIAL, definition, parent.run_id), run_id=f"trial{index}")
		for index, definition in enumerate(definitions, 1)]
	results = []
	save_group(service, parent)
	for definition, handle in zip(definitions, handles, strict=True):
		print(f"[simulation trial] {handle.run_id}: date={definition.get('date_trial')}, seed={definition.get('seed_trial')}", file=sys.stderr, flush=True)
		service.start(handle.run_id)
		try:
			configuration, options = resolve(definition)
			configuration = trial_configuration(configuration, int(str(definition.get("seed_offset", 0))))
			if options.artifacts_directory is not None:
				options = replace(options, artifacts_directory=handle.artifacts_directory)
			configuration = replace(configuration, runs_root=service.runs_root)
			service.update_sections(handle.run_id, resolved_configuration={"start_date": str(configuration.start),
				"end_date": str(configuration.end), "training_seed": None if configuration.retraining is None else configuration.retraining.configuration.seed,
				"training_configuration": None if configuration.retraining is None else asdict(configuration.retraining.configuration)})
			result = _assemble_and_simulate(configuration, options)
			ids = () if options.artifact_id is None else (options.artifact_id,)
			persist_simulation_result(service, handle, result, artifact_ids=ids)
			results.append(result)
			print(f"[simulation trial] {'complete' if result.complete else 'incomplete' if result.successful else 'failed'}: {len(result.training_runs)} fit(s); report {handle.reports_directory / 'simulation.json'}", file=sys.stderr, flush=True)
		except Exception as error:
			message = str(error) if isinstance(error, (PreparationRequired, RecommendationDateError)) else "Required trial preparation, training, simulation or reporting failed"
			service.fail(handle.run_id, stage="trial", code=type(error).__name__, message=message)
			print(f"[simulation trial] failed: {message}", file=sys.stderr, flush=True)
		save_group(service, parent)
	return SimulationTrialsResult(save_group(service, parent, finalize=True), tuple(results))
