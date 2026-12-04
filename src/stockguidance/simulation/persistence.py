"""Saved simulation attempts and explicit offline replay/rerun services."""

from dataclasses import asdict, replace
from decimal import Decimal
import json
from pathlib import Path
from typing import Mapping

from stockguidance.calendar.protocols import SessionCalendar
from stockguidance.market_data.atomic import atomic_write
from stockguidance.market_data.history import HistoryBoundary
from stockguidance.market_data.identity import encode_json, mapping
from stockguidance.portfolio.policy import AllocationPolicy
from stockguidance.reporting.simulation import simulation_payload
from stockguidance.reporting.market_benchmarks import spy_metrics
from stockguidance.runs.contracts import ReportState, RunConfig, RunOperation, RunStatus
from stockguidance.runs.service import RunDirectoryService, RunHandle
from stockguidance.runs.groups import save_group
from stockguidance.simulation.configuration import SimulationRequest
from stockguidance.simulation.engine import simulate
from stockguidance.simulation.orchestration import PairedSimulation, simulate_paired
from stockguidance.simulation.prices import ExecutionPriceSource
from stockguidance.simulation.replay import SavedExecutionPrices, SavedScoreSource, saved_spy_prices
from stockguidance.simulation.market_benchmarks import SpyPrices
from stockguidance.simulation.result import SimulationResult
from stockguidance.simulation.score_source import ScoreSource


def simulation_settings(request: SimulationRequest, policy: str) -> dict[str, object]:
	return {
		"policy": policy,
		"source": asdict(request.source),
		"dates": {"start": request.start.isoformat(), "end": request.end.isoformat(), "anchor": request.allocation.anchor_session.session_date.isoformat()},
		"features": asdict(request.features),
		"target": asdict(request.target),
		"allocation": request.allocation.policy.value,
		"initial_capital": str(request.initial_capital),
		"decision_lead_seconds": request.decision_lead.total_seconds(),
		"eligibility": asdict(request.eligibility),
		"simulation_top_k": request.top_k,
		"execution": asdict(request.execution),
		"availability_policy": request.availability_policy.value,
		"data_snapshot": None if request.data_snapshot is None else request.data_snapshot.isoformat(),
	}


def _universe(result: SimulationResult) -> dict[str, object]:
	if not result.forecasts:
		return {"ticker_ids": list(result.request.features.ticker_ids), "ticker_labels": []}
	labels = [item.symbol for item in result.forecasts[0].prediction.scores]
	return {"ticker_ids": list(result.request.features.ticker_ids), "ticker_labels": labels}


def _sections(result: SimulationResult, report: Mapping[str, object]) -> dict[str, Mapping[str, object]]:
	decision_value = report.get("decisions")
	if not isinstance(decision_value, list):
		raise ValueError("Simulation report decisions must be a list")
	decisions = tuple(mapping(item) for item in decision_value)
	eligibility: list[Mapping[str, object]] = []
	for decision in decisions:
		rows = decision.get("eligibility")
		if isinstance(rows, list):
			eligibility.extend(mapping(item) for item in rows)
	return {
		"identity": {"source": asdict(result.request.source), "calendar": {"id": result.request.allocation.anchor_session.calendar_id, "version": result.calendar_version}, "execution_revision": report["execution_revision"]},
		"resolution": {"start_session": result.request.start.isoformat(), "end_session": result.request.end.isoformat(), "anchor_session": result.request.allocation.anchor_session.session_date.isoformat(), "decision_cutoff": result.execution_audit_cutoff.isoformat()},
		"universe": _universe(result),
		"specifications": {"features": asdict(result.request.features), "target": asdict(result.request.target), "allocation": result.request.allocation.policy.value, "score_policy": result.score_policy.policy.value, "top_k": result.request.top_k},
		"provenance": {"execution_audit_cutoff": result.execution_audit_cutoff.isoformat(), "execution_revision": report["execution_revision"], "point_in_time_replay": report["point_in_time_replay"]},
		"results": {
			"predictions": {"schema": "simulation-decision-scores-1", "rows": decisions, "scope": "ordered_model_universe_before_top_k"},
			"eligibility": tuple(eligibility),
			"exclusions": [item for item in eligibility if item.get("state") != "eligible"],
			"metrics": {"successful": result.successful, "complete": result.complete, "portfolio_complete": result.portfolio_complete,
				"initial_capital": str(result.request.initial_capital),
				"total_return": None if not result.valuations else str(result.valuations[-1].total_equity / result.request.initial_capital - 1),
				"final_equity": None if not result.valuations else str(result.valuations[-1].total_equity), "training_runs": len(result.training_runs),
				**{key: str(value) if isinstance(value, Decimal) else value for key, value in spy_metrics(dict(report)).items()}},
			"reports": {"path": "reports/simulation.json", "schema": report["schema"]},
			"trades": report["realized_trades"], "equity": report["equity"], "benchmarks": report["benchmarks"],
		},
	}


def persist_simulation_result(service: RunDirectoryService, handle: RunHandle, result: SimulationResult, *, artifact_ids: tuple[str, ...] = (), performance_only: bool = False) -> dict[str, object]:
	"""Write replay evidence first, then atomically finalize the manifest once."""
	stage = "read_manifest"
	files: list[tuple[str, str]] = []
	try:
		current = service.read(handle.run_id)
		if current.operation is not RunOperation.TRIAL:
			raise ValueError("Simulation results must be saved in a trial run")
		if current.status is not RunStatus.RUNNING:
			raise ValueError("Simulation persistence requires a running trial")
		stage = "build_report"
		report = simulation_payload(result, schema="stockguidance-simulation-2", detailed=not performance_only)
		stage = "write_report"
		atomic_write(handle.reports_directory / "simulation.json", encode_json(report))
		stage = "prepare_artifacts"
		local_ids = set()
		for index, (_, training) in enumerate(result.training_runs):
			if not training.artifact_persisted:
				continue
			try:
				relative = training.artifact.path.resolve().relative_to(handle.directory.resolve()).as_posix()
			except ValueError:
				continue
			files.append((f"trained-model-{index}", relative))
			local_ids.add(training.artifact.artifact_id)
		external = tuple((f"model-{index}", identity) for index, identity in enumerate(dict.fromkeys((*artifact_ids, *(training.artifact.artifact_id for _, training in result.training_runs if training.artifact_persisted)))) if identity not in local_ids)
		stage = "build_manifest_sections"
		resolved = dict(current.resolved_configuration or {}) | simulation_settings(result.request, result.score_policy.policy.value)
		sections = _sections(result, report)
		if performance_only:
			sections["results"] = {key: value for key, value in sections["results"].items() if key not in ("predictions", "eligibility", "exclusions", "trades", "equity", "benchmarks")}
		stage = "commit_manifest"
		service.finalize_simulation(current, resolved_configuration=resolved, sections=sections, files=tuple(files),
			external_models=external, successful=result.successful, complete=result.complete)
		try:
			(handle.reports_directory / "persistence-error.json").unlink(missing_ok=True)
		except OSError:
			pass  # The committed manifest is authoritative if old diagnostics are locked.
		return report
	except Exception as error:
		# Independent of manifest writes: retain durable report/model files even
		# when storage fails or optimistic locking rejects a concurrent update.
		# Record stack locations, never exception bodies, source lines or locals.
		import traceback
		import sys
		try:
			atomic_write(handle.reports_directory / "persistence-error.json", encode_json({
				"schema": "simulation-persistence-error-1", "stage": stage, "error_type": type(error).__name__,
				"report_available": (handle.reports_directory / "simulation.json").is_file(),
				"report_path": "reports/simulation.json", "model_files": [relative for _, relative in files],
				"artifacts_directory": "artifacts", "checkpoints_directory": "checkpoints",
				"manifest_path": "manifest.json", "recovery": "Inspect the existing manifest, saved report, and artifacts before retrying persistence; no files were deleted.",
				"stack": [{"file": frame.filename, "line": frame.lineno, "function": frame.name} for frame in traceback.extract_tb(error.__traceback__)]}))
		except Exception:
			print(f"Could not save simulation persistence diagnostics (stage={stage}, error_type={type(error).__name__})", file=sys.stderr)
		raise


def _start_child(service: RunDirectoryService, operation: RunOperation, settings: Mapping[str, object], parent_run_id: str) -> RunHandle:
	handle = service.create(RunConfig(operation, settings, parent_run_id=parent_run_id))
	service.start(handle.run_id)
	return handle


def replay_saved_simulation(
	service: RunDirectoryService,
	parent_run_id: str,
	request: SimulationRequest,
	boundary: HistoryBoundary,
	calendar: SessionCalendar,
	*,
	top_k: int | None = None,
	allocation_policy: AllocationPolicy | None = None,
) -> SimulationResult:
	"""Replay saved scores and quotes without a model, database, or provider."""
	parent = service.validate(parent_run_id)
	if parent.operation is not RunOperation.TRIAL:
		raise ValueError("Saved-score replay requires a simulation trial run")
	report_path = service.handle(parent_run_id).reports_directory / "simulation.json"
	report = mapping(json.loads(report_path.read_text(encoding="utf-8")))
	replay = report.get("replay")
	if isinstance(replay, dict) and replay.get("saved_scores") is False:
		raise ValueError("This simulation retained portfolio results only; saved-score replay is unavailable")
	updated = request
	if top_k is not None or allocation_policy is not None:
		updated = replace(updated, top_k=updated.top_k if top_k is None else top_k, allocation=replace(updated.allocation, policy=updated.allocation.policy if allocation_policy is None else allocation_policy))
	settings = simulation_settings(updated, "saved_score_replay") | {"parent_run_id": parent_run_id, "changed_top_k": top_k, "changed_allocation": None if allocation_policy is None else allocation_policy.value}
	group = _start_child(service, RunOperation.REPLAY, settings, parent_run_id)
	handle = service.create(RunConfig(RunOperation.TRIAL, settings, group.run_id), run_id="trial1")
	service.start(handle.run_id)
	try:
		scores = SavedScoreSource(report, updated, calendar)
		prices = SavedExecutionPrices.from_report(report, updated.source, calendar, updated.features.ticker_ids)
		result = simulate(updated, boundary, calendar, scores, prices, spy_prices=saved_spy_prices(report, updated.source, calendar))
		persist_simulation_result(service, handle, result)
		save_group(service, group, finalize=True)
		return result
	except Exception as error:
		try:
			service.fail(handle.run_id, stage="replay", code=type(error).__name__, message=str(error))
			save_group(service, group, finalize=True)
		except Exception:
			pass
		raise


def rerun_pinned_simulation(
	service: RunDirectoryService,
	parent_run_id: str,
	request: SimulationRequest,
	boundary: HistoryBoundary,
	calendar: SessionCalendar,
	scores: ScoreSource,
	prices: ExecutionPriceSource,
	*,
	data_revision: str | None = None,
	re_resolved: bool = False,
	spy_prices: SpyPrices | None = None,
) -> SimulationResult:
	"""Run a new child with the parent's resolved dates and explicit data choice."""
	parent = service.validate(parent_run_id)
	if parent.operation is not RunOperation.TRIAL:
		raise ValueError("Pinned simulation rerun requires a simulation trial run")
	settings = simulation_settings(request, "pinned_rerun") | {"parent_run_id": parent_run_id, "re_resolved": re_resolved, "data_revision": data_revision}
	group = _start_child(service, RunOperation.RERUN, settings, parent_run_id)
	handle = service.create(RunConfig(RunOperation.TRIAL, settings, group.run_id), run_id="trial1")
	service.start(handle.run_id)
	try:
		result = simulate(request, boundary, calendar, scores, prices, spy_prices=spy_prices)
		persist_simulation_result(service, handle, result)
		save_group(service, group, finalize=True)
		return result
	except Exception as error:
		try:
			service.fail(handle.run_id, stage="rerun", code=type(error).__name__, message=str(error))
			save_group(service, group, finalize=True)
		except Exception:
			pass
		raise


def persist_paired_simulation(
	service: RunDirectoryService,
	request: SimulationRequest,
	boundary: HistoryBoundary,
	calendar: SessionCalendar,
	scores: ScoreSource,
	prices: ExecutionPriceSource,
	*, spy_prices: SpyPrices | None = None,
) -> PairedSimulation:
	"""Persist one immutable comparison parent and two independent children."""
	parent = service.create(RunConfig(RunOperation.SWEEP, simulation_settings(request, "paired_schedules")))
	service.start(parent.run_id)
	try:
		paired = simulate_paired(request, boundary, calendar, scores, prices, spy_prices=spy_prices)
		child_ids: list[str] = []
		for name, result in (("alternate_sessions", paired.alternate_sessions), ("staggered_halves", paired.staggered_halves)):
			child = _start_child(service, RunOperation.SIMULATION, simulation_settings(result.request, "paired_schedule") | {"paired_parent": parent.run_id, "schedule": name}, parent.run_id)
			trial = service.create(RunConfig(RunOperation.TRIAL, {"date_trial": 1, "seed_trial": 1}, child.run_id), run_id="trial1")
			service.start(trial.run_id)
			persist_simulation_result(service, trial, result)
			save_group(service, child, finalize=True)
			child_ids.append(child.run_id)
		service.update_sections(parent.run_id, sections={"results": {"paired_children": child_ids, "schedules": ["alternate_sessions", "staggered_halves"]}})
		save_group(service, parent, finalize=True)
		return paired
	except Exception as error:
		try:
			service.fail(parent.run_id, stage="paired_simulation", code=type(error).__name__, message=str(error))
		except Exception:
			pass
		raise
