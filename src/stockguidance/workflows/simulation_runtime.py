from dataclasses import asdict, dataclass, replace
from datetime import date, timedelta

from stockguidance.artifacts.contracts import ArtifactReference
from stockguidance.calendar.clock import SystemClock
from stockguidance.calendar.decisions import DecisionTiming
from stockguidance.calendar.exchange import ExchangeCalendar
from stockguidance.simulation.jobs import SimulationConfiguration
from stockguidance.database.repositories.eligibility import VerifiedEligibilityRepository
from stockguidance.database.repositories.mysql_validation import MySQLValidationRepository
from stockguidance.database.repositories.verified_closes import VerifiedCloseRepository
from stockguidance.database.repositories.signals import SignalRepository
from stockguidance.database.validity import enforce_minimum_valid_session
from stockguidance.database.connections import MySQLConnectionFactory
from stockguidance.database.configuration import load_database_configuration
from stockguidance.database.simplified_runtime import source_from_database, target_schema_state
from stockguidance.database.table_names import TableNames
from stockguidance.database.write_connections import WriteConnectionFactory
from stockguidance.market_data.history import UnknownHistoryBoundary
from stockguidance.market_data.history_store import JsonHistoryStore
from stockguidance.market_data.opening_store import OpeningStore
from stockguidance.market_data.providers.configured_polygon import ConfiguredPolygonProvider
from stockguidance.portfolio.policy import AllocationSpec
from stockguidance.recommendations.configuration import ArtifactKind
from stockguidance.simulation.configuration import EvaluationPolicy, SimulationRequest
from stockguidance.simulation.options import SimulationOptions
from stockguidance.simulation.engine import simulate
from stockguidance.simulation.prices import RepositoryExecutionPrices
from stockguidance.simulation.result import SimulationResult
from stockguidance.simulation.score_source import ChronologicalModelScores, FixedModelScores, HistoricalSignals, PreEvaluationTraining, ScoreSource, TrainThenSimulateScores, WalkForwardTraining
from stockguidance.runs.contracts import RunConfig, RunOperation
from stockguidance.runs.service import RunDirectoryService
from stockguidance.targets.specification import TargetSpec
from stockguidance.database.prepared_history import load_prepared_history
from stockguidance.datasets.prepared import PreparedLiquidity, PreparedHistory
from stockguidance.market_data.history import HistoryBoundary
from stockguidance.simulation.market_benchmarks import SpyPrices
from stockguidance.training.diagnostics import training_phase
from stockguidance.market_data.availability import AvailabilityPolicy
from stockguidance.database.spy_prices import load_spy_prices
from stockguidance.workflows.simplified_readiness import (
	SimplifiedCloseRepository,
	SimplifiedEligibilityRepository,
	SimplifiedReadinessWorkflow,
	boundary_for_scope,
	required_session_scope,
)


def _calendar_end(configuration: SimulationConfiguration) -> date:
	end = configuration.end
	if end is None:
		end = configuration.start + timedelta(days=max(45, configuration.horizon_sessions * 5))
	if configuration.retraining is not None:
		end = max(end, configuration.retraining.end + timedelta(days=14))
	return end + timedelta(days=30)


def _resolved_end(configuration: SimulationConfiguration, calendar: ExchangeCalendar) -> date:
	end = configuration.end
	if end is not None:
		return end
	return calendar.shift(calendar.session(configuration.start), configuration.horizon_sessions - 1).session_date


def _training_policy(policy: EvaluationPolicy) -> bool:
	return policy in (EvaluationPolicy.TRAIN_THEN_SIMULATE, EvaluationPolicy.CHRONOLOGICAL_RETRAIN)


def _score_source(arguments: SimulationOptions, configuration: SimulationConfiguration, signals: HistoricalSignals, training_decisions: tuple[DecisionTiming, ...]) -> ScoreSource:
	policy = EvaluationPolicy(arguments.model_policy)
	if policy is EvaluationPolicy.FIXED:
		if arguments.artifact is None or arguments.artifact_id is None:
			raise ValueError("Fixed evaluation requires an explicit artifact")
		return FixedModelScores(ArtifactReference(arguments.artifact, arguments.artifact_id), signals, ArtifactKind(arguments.artifact_kind))
	settings = configuration.retraining
	if settings is None or arguments.artifacts_directory is None:
		raise ValueError("Training-based evaluation requires explicit historical training settings")
	if policy is EvaluationPolicy.TRAIN_THEN_SIMULATE:
		return TrainThenSimulateScores(PreEvaluationTraining(training_decisions, settings.configuration, arguments.artifacts_directory, arguments.checkpoint_path, arguments.resume_from, arguments.session), signals)
	return ChronologicalModelScores(WalkForwardTraining(training_decisions, settings.configuration, arguments.artifacts_directory, settings.every_buy_decisions, arguments.session is not None), signals)


@dataclass(frozen=True)
class _PreparedSimulation:
	request: SimulationRequest
	boundary: HistoryBoundary
	calendar: ExchangeCalendar
	history: PreparedHistory
	training_decisions: tuple[DecisionTiming, ...]
	spy: SpyPrices


def _simulate_prepared(context: _PreparedSimulation, configuration: SimulationConfiguration, arguments: SimulationOptions) -> SimulationResult:
	request, history = context.request, context.history
	signals = HistoricalSignals(context.boundary, context.calendar, configuration.publication, history, PreparedLiquidity(history), AvailabilityPolicy.CURRENT_PREPARED)
	scores = _score_source(arguments, configuration, signals, context.training_decisions)
	return replace(simulate(request, context.boundary, context.calendar, scores,
		RepositoryExecutionPrices(context.boundary, history, configuration.audit_cutoff), spy_prices=context.spy),
		data_preparation={"selection": history.selection, "timings": history.timings})


def _simulation_key(configuration: SimulationConfiguration, arguments: SimulationOptions) -> object:
	settings = configuration.retraining
	if settings is not None:
		settings = replace(settings, configuration=replace(settings.configuration, epochs=1))
	return (replace(configuration, retraining=settings), arguments.model_policy, id(configuration.prepared_history))


def _target_simulation(configuration: SimulationConfiguration, arguments: SimulationOptions, connect: WriteConnectionFactory, names: TableNames) -> SimulationResult:
	with training_phase("simulation source validation"):
		source, names = source_from_database(configuration.source.database_config, configuration.source.data_root, connect, names)
	if source.identity != configuration.source.identity:
		raise ValueError("Simulation source differs from the database-owned configuration")
	if configuration.recommendation_setup is not None:
		from stockguidance.workflows.recommendation_simulation import simulate_recommendations
		return simulate_recommendations(configuration,arguments,source,connect,names)
	if (configuration.retraining is not None) != _training_policy(arguments.model_policy):
		raise ValueError("Model policy and training configuration differ")
	session = arguments.session
	key = _simulation_key(configuration, arguments)
	if session is not None and session.simulation_context is not None:
		if session.simulation_key != key:
			raise ValueError("Simulation settings changed within a resident trial")
		with training_phase("reuse prepared simulation setup"):
			context = session.simulation_context
		return _simulate_prepared(context, configuration, arguments)
	with training_phase("simulation calendar and scope"):
		requested_start = configuration.start if configuration.retraining is None else min(configuration.start, configuration.retraining.start)
		calendar = ExchangeCalendar(source.calendar_id, requested_start - timedelta(days=max(200,(getattr(configuration.features,"required_history_sessions",configuration.features.lookback_sessions)+2)*3,(len(configuration.target.baseline_offsets)+2)*3)), _calendar_end(configuration))
		end = _resolved_end(configuration, calendar)
		request = SimulationRequest(source.identity, configuration.features, configuration.target, AllocationSpec(configuration.allocation_policy, calendar.session(configuration.anchor_date)), configuration.start, end, configuration.initial_capital, configuration.decision_lead, configuration.eligibility, configuration.top_k, configuration.execution, configuration.availability_policy, configuration.data_snapshot)
		evaluation_decisions = tuple(DecisionTiming(calendar.shift(session, -1), session, calendar.shift(session, 1), session.closes_at - configuration.decision_lead) for session in calendar.sessions(configuration.start, end))
		training_decisions: tuple[DecisionTiming, ...] = ()
		if configuration.retraining is not None:
			settings = configuration.retraining
			training_decisions = tuple(DecisionTiming(calendar.shift(session, -1), session, calendar.shift(session, 1), session.closes_at - settings.decision_lead) for session in calendar.sessions(settings.start, settings.end))
		all_decisions = tuple(sorted((*training_decisions, *evaluation_decisions), key=lambda item: item.entry_session.sequence))
		scope = required_session_scope(calendar, all_decisions, configuration.features, request.target, include_labels=configuration.retraining is not None, extra_sessions=tuple(calendar.sessions(configuration.start, end)))
		boundary = boundary_for_scope(source, calendar, scope, configuration.audit_cutoff)
	history = configuration.prepared_history or (None if arguments.session is None else arguments.session.history) or load_prepared_history(source, connect, calendar, all_decisions, request.features, request.target,
		label_decisions=tuple(d for d in all_decisions if d.exit_session.session_date <= end),
		extra_sessions=tuple(calendar.sessions(configuration.start,end)),
		transaction_sessions=tuple(sorted({d.previous_session for d in evaluation_decisions} | {d.entry_session for d in evaluation_decisions}, key=lambda s:s.sequence)),table_names=names,options=configuration.data_loading,
		preserve_universe=arguments.model_policy is EvaluationPolicy.FIXED)
	if arguments.session is not None:
		arguments.session.history = history
	if history.features != configuration.features and arguments.model_policy is EvaluationPolicy.FIXED:
		from stockguidance.database.prepared_history import PreparationRequired
		raise PreparationRequired("The frozen model universe lacks required simulation history; prepare coverage for its tickers without changing the model universe")
	request = replace(request, features=history.features, availability_policy=AvailabilityPolicy.CURRENT_PREPARED, data_snapshot=None)
	with training_phase("simulation SPY preparation"):
		spy = load_spy_prices(source, connect, names, boundary, calendar, request.start, request.end, configuration.audit_cutoff, history=history)
	context = _PreparedSimulation(request, boundary, calendar, history, training_decisions, spy)
	if session is not None:
		session.simulation_context, session.simulation_key = context, key
	return _simulate_prepared(context, configuration, arguments)


def _assemble_and_simulate(configuration: SimulationConfiguration, arguments: SimulationOptions) -> SimulationResult:
	with training_phase("simulation database setup"):
		connect = MySQLConnectionFactory()
		names = load_database_configuration(configuration.source.database_config).load_table_names()
		try:
			is_target = target_schema_state(connect, configuration.source.database_config, names) == "target"
		except (RuntimeError, TypeError):
			is_target = False
	if is_target:
		return _target_simulation(configuration, arguments, connect, names)
	if configuration.recommendation_setup is not None:
		raise ValueError("Dynamic recommendation simulations require the versioned target database")
	boundary = JsonHistoryStore(configuration.source.data_root / "history").load(configuration.source.identity)
	if boundary is None:
		raise UnknownHistoryBoundary("Simulation requires evidenced, persisted source history")
	requested_start = configuration.start if configuration.retraining is None else min(configuration.start, configuration.retraining.start)
	enforce_minimum_valid_session(configuration.source, requested_start)
	if (configuration.retraining is not None) != _training_policy(arguments.model_policy):
		raise ValueError("Model policy and training configuration differ")
	calendar = ExchangeCalendar(boundary.calendar_id, min(boundary.history_start, configuration.anchor_date) - timedelta(days=14), _calendar_end(configuration))
	end = _resolved_end(configuration, calendar)
	if configuration.availability_policy.retrospective:
		latest_signal = calendar.shift(calendar.session(end), -1)
		expected = configuration.publication.expected_at(latest_signal)
		if expected is None or configuration.data_snapshot is None or configuration.data_snapshot < expected:
			raise ValueError("Retrospective data_snapshot must include the latest previous-close publication")
	if configuration.audit_cutoff < calendar.session(end).closes_at:
		raise ValueError("Execution audit cutoff must include the evaluation end close")
	request = SimulationRequest(configuration.source.identity, configuration.features, configuration.target, AllocationSpec(configuration.allocation_policy, calendar.session(configuration.anchor_date)), configuration.start, end, configuration.initial_capital, configuration.decision_lead, configuration.eligibility, configuration.top_k, configuration.execution, configuration.availability_policy, configuration.data_snapshot)
	closes = VerifiedCloseRepository(configuration.source, MySQLValidationRepository(configuration.source, connect, names, (20, 60)))
	signals = HistoricalSignals(boundary, calendar, configuration.publication, SignalRepository(closes, OpeningStore(configuration.source.data_root)), VerifiedEligibilityRepository(closes), configuration.availability_policy, configuration.data_snapshot)
	scores: ScoreSource
	training_decisions: tuple[DecisionTiming, ...] = ()
	if configuration.retraining is not None:
		settings = configuration.retraining
		training_decisions = tuple(DecisionTiming(calendar.shift(session, -1), session, calendar.shift(session, 1), session.closes_at - settings.decision_lead) for session in calendar.sessions(settings.start, settings.end))
	scores = _score_source(arguments, configuration, signals, training_decisions)
	spy = load_spy_prices(configuration.source, connect, names, boundary, calendar, request.start, request.end, configuration.audit_cutoff, repository=closes)
	return simulate(request, boundary, calendar, scores, RepositoryExecutionPrices(boundary, closes, configuration.audit_cutoff), spy_prices=spy)


def _run_settings(configuration: SimulationConfiguration, arguments: SimulationOptions) -> dict[str, object]:
	return {"model_policy": arguments.model_policy.value, "source": asdict(configuration.source.identity), "data_root": configuration.source.data_root, "database_config": configuration.source.database_config, "start_date": configuration.start, "end_date": configuration.end, "horizon_sessions": configuration.horizon_sessions, "allocation": configuration.allocation_policy.value, "initial_capital": configuration.initial_capital, "simulation_top_k": configuration.top_k, "runs_root": configuration.runs_root,
		"features": asdict(configuration.features), "target": asdict(configuration.target),
		"retraining": None if configuration.retraining is None else asdict(configuration.retraining),
		"model_options": asdict(arguments), "recommendation": configuration.recommendation_setup}


def assemble_and_simulate(configuration: SimulationConfiguration, arguments: SimulationOptions) -> SimulationResult:
	"""Execute the default single trial beneath a simulation parameter-set run."""
	from stockguidance.workflows.simulation_trials import execute_simulation_trials

	service = RunDirectoryService(configuration.runs_root)
	handle = service.create(RunConfig(RunOperation.SIMULATION, _run_settings(configuration, arguments)))
	service.start(handle.run_id)
	result = execute_simulation_trials(service, handle, ({"date_trial": 1, "seed_trial": 1, "seed_offset": 0},), lambda definition: (configuration, arguments))
	if not result.results:
		raise ValueError("Simulation trial failed; inspect its saved manifest")
	return result.results[0]
