"""Common saved reports and lifecycle for runs containing other runs."""

from decimal import Decimal
from statistics import mean, median

from stockguidance.market_data.atomic import atomic_write
from stockguidance.market_data.identity import encode_json
from stockguidance.runs.contracts import ReportState, RunStatus
from stockguidance.runs.service import RunDirectoryService, RunHandle


def save_group(service: RunDirectoryService, handle: RunHandle, *, finalize: bool = False) -> dict[str, object]:
	children = service.children(handle.run_id, include_invalid=True)
	rows: list[dict[str, object]] = []
	returns: list[Decimal] = []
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
		if manifest.status is RunStatus.COMPLETED and manifest.report_state is not ReportState.INCOMPLETE and metrics.get("total_return") is not None:
			returns.append(Decimal(str(metrics["total_return"])))
	counts = {status.value: sum(child.manifest is not None and child.manifest.status is status for child in children) for status in RunStatus}
	counts["failed"] += sum(child.manifest is None for child in children)
	complete = bool(children) and all(child.manifest is not None and child.manifest.status is RunStatus.COMPLETED and child.manifest.report_state is not ReportState.INCOMPLETE for child in children)
	metrics = {"successful": counts["failed"] == 0, "complete": complete, "counts": counts,
		"completed_returns": len(returns), "mean_return": None if not returns else str(mean(returns)),
		"median_return": None if not returns else str(median(returns)),
		"minimum_return": None if not returns else str(min(returns)), "maximum_return": None if not returns else str(max(returns)),
		"positive_returns": sum(value > 0 for value in returns)}
	report: dict[str, object] = {"schema": "stockguidance-run-group-1", "run_id": handle.run_id,
		"operation": service.read(handle.run_id).operation.value, **metrics, "children": rows,
		"aggregation": "Independent completed trials; returns are not compounded. Sweep children each summarize one parameter set."}
	atomic_write(handle.reports_directory / "group.json", encode_json(report))
	service.update_sections(handle.run_id, sections={"results": {"metrics": metrics, "reports": {"path": "reports/group.json", "schema": report["schema"]}}})
	if finalize:
		if counts["failed"]:
			service.fail(handle.run_id, stage="children", code="child_failure", message="One or more child runs failed; inspect their manifests")
		elif complete:
			service.complete(handle.run_id, report_state=ReportState.COMPLETE)
		else:
			service.complete(handle.run_id, report_state=ReportState.INCOMPLETE, incomplete_report={"reason": "One or more child runs are unfinished or incomplete"})
	return report
