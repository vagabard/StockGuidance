"""Recommendation-style date and model selection for historical simulations."""

from datetime import date, timedelta
from dataclasses import dataclass, replace
from pathlib import Path
from typing import Any

from stockguidance.artifacts.contracts import ArtifactReference
from stockguidance.artifacts.ensembles import LoadedEnsemble, load_ensemble
from stockguidance.artifacts.loading import load_artifact
from stockguidance.calendar.clock import SystemClock
from stockguidance.calendar.exchange import ExchangeCalendar
from stockguidance.config.history import HistoryLoadOptions
from stockguidance.database.connections import MySQLConnectionFactory
from stockguidance.database.simplified_runtime import source_from_database
from stockguidance.models.policy import ModelRefreshPolicy
from stockguidance.portfolio.policy import AllocationPolicy
from stockguidance.portfolio.precision import ExecutionPolicy
from stockguidance.portfolio.serialization import decimal_text
from stockguidance.recommendations.configuration import ArtifactKind
from stockguidance.recommendations.eligibility import EligibilityPolicy
from stockguidance.recommendations.options import RecommendationOptions
from stockguidance.recommendations.resolution import RecommendationDateError, resolve_start
from stockguidance.market_data.publication import DailyPublicationPolicy
from stockguidance.simulation.configuration import EvaluationPolicy
from stockguidance.simulation.jobs import SimulationConfiguration, WalkForwardConfiguration
from stockguidance.simulation.options import SimulationOptions
from stockguidance.workflows.flexible_recommendation import load_setup, resolve_setup


@dataclass(frozen=True)
class SimulationSetup:
	"""Inputs shared by one-off commands and independent sweep trials."""
	config: Path | None = None
	start_date: str | None = None
	end_date: str | None = None
	simulation_start_date: str | None = None
	simulation_period: int = 10
	model_policy: str = "train_then_simulate"
	artifact: Path | None = None
	artifact_id: str | None = None
	artifact_kind: str = "model"
	artifacts_directory: Path | None = None
	tickers: tuple[str, ...] | None = None
	trim_dollar_volume_percent: str | None = None
	volume_sample_sessions: int | None = None
	minimum_transactions: int | None = None
	dbinfo_file: Path | None = None
	data_root: Path | None = None
	runs_root: Path | None = None
	capital: str | None = None
	top_k: int | None = None
	fee_per_fill: str | None = None
	allocation_policy: str | None = None
	hidden_layers: tuple[int, ...] | None = None
	recency_decay: float | None = None
	epochs: int | None = None
	simulate_every: int | None = None


def resolve_simulation(arguments: Any) -> tuple[SimulationConfiguration, SimulationOptions]:
	"""Select complete training/evaluation coverage before fitting a new model."""
	policy = EvaluationPolicy(arguments.model_policy)
	setup = load_setup(arguments.config, start=arguments.start_date or ("-1y" if policy is EvaluationPolicy.FIXED else None), end=arguments.end_date,
		tickers=None if arguments.tickers is None else tuple(v for item in arguments.tickers for v in item.split(",") if v),
		trim=arguments.trim_dollar_volume_percent, sample=arguments.volume_sample_sessions,
		minimum_transactions=arguments.minimum_transactions, dbinfo=arguments.dbinfo_file,
		data_root=arguments.data_root, runs_root=arguments.runs_root)
	base = setup.template or {}
	if arguments.hidden_layers is not None:
		if policy is EvaluationPolicy.FIXED:
			raise RecommendationDateError("Existing models supply their own architecture; omit --hidden-layers")
		training = base.get("retraining") or {}
		model = {**training.get("model", base.get("model", {})), "hidden_widths": list(arguments.hidden_layers)}
		base = {**base, "retraining": {**training, "model": model}} if training else {**base, "model": model}
		setup = replace(setup, template=base)
	now = SystemClock().now()
	retraining = None
	prepared_history = None
	artifact_id = arguments.artifact_id
	if policy is EvaluationPolicy.FIXED:
		kind = ArtifactKind(arguments.artifact_kind)
		reference = arguments.artifact if artifact_id is None else ArtifactReference(arguments.artifact, artifact_id)
		artifact = load_ensemble(reference) if kind is ArtifactKind.ENSEMBLE else load_artifact(reference)
		artifact_id = artifact.artifact_id
		semantics = artifact.semantics if isinstance(artifact, LoadedEnsemble) else artifact.metadata.semantics
		members = artifact.members if isinstance(artifact, LoadedEnsemble) else (artifact,)
		source, _ = source_from_database(setup.dbinfo, setup.data_root, MySQLConnectionFactory())
		if source.identity != semantics.source:
			raise RecommendationDateError("The model source differs from the selected database")
		if any(name in base for name in ("features", "target", "tickers")) or arguments.tickers is not None or arguments.trim_dollar_volume_percent is not None or arguments.volume_sample_sessions is not None:
			raise RecommendationDateError("Existing models supply their own tickers, features and target; omit selection overrides")
		features, target = semantics.features, semantics.target
		default_start = max(m.metadata.training.last_exit for m in members) + timedelta(days=1)
		requested = arguments.simulation_start_date or arguments.start_date or str(default_start)
		requested_start = resolve_start(requested, now.date())
		if arguments.end_date is not None:
			raise RecommendationDateError("With an existing model, use --simulation-start-date and --simulation-period; omit --end-date")
		lead = timedelta(minutes=30)
		publication_settings = base.get("publication", {})
		publication = DailyPublicationPolicy(timedelta(minutes=publication_settings.get("delay_minutes", 0)), publication_settings.get("evidence", "Current validated historical data; market-session chronology"))
		eligibility = EligibilityPolicy(setup.minimum_transactions if setup.minimum_transactions is not None else base.get("eligibility", {}).get("minimum_transactions", 0))
	else:
		configuration, _ = resolve_setup(setup, RecommendationOptions(ModelRefreshPolicy.RETRAIN, Path("model.sgmodel")),
			simulation_horizon=arguments.simulation_period,
			simulation_start=None if arguments.simulation_start_date is None else date.fromisoformat(arguments.simulation_start_date))
		prepared_history = getattr(configuration,"prepared_history",None)
		source, features, target = configuration.source, configuration.features, configuration.target
		settings = configuration.retraining
		assert settings is not None
		retraining = WalkForwardConfiguration(settings.start, settings.end, settings.decision_lead, settings.training, 1)
		requested_start = date.fromisoformat(arguments.simulation_start_date) if arguments.simulation_start_date else configuration.entry_date
		lead, publication, eligibility = settings.decision_lead, configuration.publication, configuration.eligibility
		if requested_start <= configuration.end:
			raise RecommendationDateError("Simulation must start after the training data end")
	calendar = ExchangeCalendar(source.calendar_id, requested_start - timedelta(days=14), requested_start + timedelta(days=max(45, arguments.simulation_period * 5)))
	sessions = calendar.sessions(requested_start, calendar.end)
	start = sessions[0]
	end = calendar.shift(start, arguments.simulation_period - 1)
	if policy is EvaluationPolicy.FIXED and any(m.metadata.training.information_cutoff >= start.opens_at or m.metadata.training.last_exit >= start.session_date for m in members):
		raise RecommendationDateError("The existing model must be trained before the first simulation session; choose a later simulation start")
	if end.closes_at > now:
		raise RecommendationDateError("The simulation period includes unfinished trading sessions; choose an earlier date or shorter period")
	allocation = base.get("allocation", {})
	result = SimulationConfiguration(source, features, start.session_date, end.session_date,
		AllocationPolicy(arguments.allocation_policy or allocation.get("policy", "alternate_sessions")), start.session_date,
		decimal_text(arguments.capital or "1000.00"), lead, publication, now, eligibility,
		arguments.top_k if arguments.top_k is not None else base.get("top_k", 5), ExecutionPolicy(decimal_text(arguments.fee_per_fill or "0.00")),
		retraining, horizon_sessions=arguments.simulation_period, runs_root=setup.runs_root, target=target,
		data_loading=HistoryLoadOptions.decode(base.get("data_loading")),prepared_history=prepared_history)
	artifacts_directory = None
	if policy is not EvaluationPolicy.FIXED:
		# Execution assigns each trial its own directory before fitting.
		artifacts_directory = arguments.artifacts_directory or Path("artifacts")
	options = SimulationOptions(policy, arguments.artifact, artifact_id, ArtifactKind(arguments.artifact_kind), artifacts_directory,
		epochs=getattr(arguments, "epochs", None), simulate_every=getattr(arguments, "simulate_every", None), recency_decay=getattr(arguments, "recency_decay", None))
	return result, options
