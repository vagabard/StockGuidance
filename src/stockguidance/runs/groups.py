"""Common saved reports and lifecycle for runs containing other runs."""

from decimal import Decimal
from statistics import mean, median
import sys
from time import perf_counter

from stockguidance.market_data.atomic import atomic_write
from stockguidance.market_data.identity import encode_json, mapping
from stockguidance.runs.contracts import ReportState, RunStatus
from stockguidance.runs.service import RunDirectoryService, RunHandle


def save_group(service: RunDirectoryService, handle: RunHandle, *, finalize: bool = False) -> dict[str, object]:
	started = perf_counter()
	if finalize:
		print(f"[simulation reports] finalizing {handle.run_id}", file=sys.stderr, flush=True)
	children = service.children(handle.run_id, include_invalid=True, summary_only=True)
	rows: list[dict[str, object]] = []
	returns: list[Decimal] = []
	paired: list[dict[str, object]] = []
	for child in children:
		manifest = child.manifest
		if manifest is None:
			rows.append({"run_id": child.run_id, "operation": None, "status": "failed", "report_state": "incomplete",
				"parameters": {}, "metrics": {}, "failure": {"message": child.error}})
			continue
		metrics = manifest.results.get("metrics")
		metrics = metrics if isinstance(metrics, dict) else {}
		row: dict[str, object] = {"run_id": child.run_id, "operation": manifest.operation.value, "status": manifest.status.value,
			"report_state": manifest.report_state.value, "parameters": dict(manifest.original_configuration),
			"resolved_configuration": None if manifest.resolved_configuration is None else dict(manifest.resolved_configuration),
			"metrics": metrics, "failure": None if manifest.failure is None else manifest.failure.to_mapping()}
		rows.append(row)
		if manifest.status is RunStatus.COMPLETED and metrics.get("portfolio_complete", manifest.report_state is not ReportState.INCOMPLETE) and metrics.get("total_return") is not None:
			returns.append(Decimal(str(metrics["total_return"])))
			if metrics.get("spy_complete") is True and all(metrics.get(f"spy_{name}_excess_return") is not None for name in ("buy_and_hold", "same_schedule")):
				paired.append(metrics)
	checkpoint_group = bool(children) and all(child.manifest is not None and "checkpoint_index" in child.manifest.original_configuration for child in children)
	if checkpoint_group:
		rows.sort(key=lambda row: int(str(mapping(row["parameters"])["checkpoint_index"])))
	counts = {status.value: sum(child.manifest is not None and child.manifest.status is status for child in children) for status in RunStatus}
	counts["failed"] += sum(child.manifest is None for child in children)
	complete = bool(children) and all(child.manifest is not None and child.manifest.status is RunStatus.COMPLETED and child.manifest.report_state is not ReportState.INCOMPLETE for child in children)
	aggregate_metrics: dict[str, object] = {"successful": counts["failed"] == 0, "complete": complete, "counts": counts,
		"completed_returns": len(returns), "mean_return": None if not returns else str(mean(returns)),
		"median_return": None if not returns else str(median(returns)),
		"minimum_return": None if not returns else str(min(returns)), "maximum_return": None if not returns else str(max(returns)),
		"positive_returns": sum(value > 0 for value in returns)}
	spy: dict[str, object] = {"paired_trials": len(paired), "excluded_trials": len(returns) - len(paired),
		"mean_strategy_return": None if not paired else str(mean(Decimal(str(row["total_return"])) for row in paired))}
	for name in ("buy_and_hold", "same_schedule"):
		for suffix in ("return", "excess_return"):
			key = f"spy_{name}_{suffix}"
			spy[f"mean_{name}_{suffix}"] = None if not paired else str(mean(Decimal(str(row[key])) for row in paired))
		spy[f"beats_{name}"] = sum(Decimal(str(row[f"spy_{name}_excess_return"])) > 0 for row in paired)
	aggregate_metrics["spy_comparison"] = spy
	report: dict[str, object] = {"schema": "stockguidance-run-group-1", "run_id": handle.run_id,
		"operation": service.read(handle.run_id).operation.value, **aggregate_metrics, "children": rows,
		"aggregation": ("Checkpoints of one continuing training run, evaluated over the same simulation period; returns are not compounded."
			if checkpoint_group
			else "Independent completed trials; returns are not compounded. Sweep children each summarize one parameter set.")}
	atomic_write(handle.reports_directory / "group.json", encode_json(report))
	service.update_sections(handle.run_id, sections={"results": {"metrics": aggregate_metrics, "reports": {"path": "reports/group.json", "schema": report["schema"]}}})
	if finalize:
		if counts["failed"]:
			service.fail(handle.run_id, stage="children", code="child_failure", message="One or more child runs failed; inspect their manifests")
		elif complete:
			service.complete(handle.run_id, report_state=ReportState.COMPLETE)
		else:
			service.complete(handle.run_id, report_state=ReportState.INCOMPLETE, incomplete_report={"reason": "One or more child runs are unfinished or incomplete"})
	if finalize:
		print(f"[simulation reports] finalized {len(children)} children in {perf_counter() - started:.2f}s: {handle.reports_directory / 'group.json'}", file=sys.stderr, flush=True)
	return report
