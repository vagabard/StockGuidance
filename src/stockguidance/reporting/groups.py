"""Presentation of common parent-run reports."""

from stockguidance.market_data.identity import mapping
from stockguidance.reporting.documents import ReportDocument, ReportKind, object_rows


def group_rows(document: ReportDocument) -> list[dict[str, object]]:
	if document.kind is not ReportKind.GROUP:
		raise ValueError("Select a parent-run report")
	rows = []
	for child in object_rows(document.payload["children"]):
		parameters = mapping(child["parameters"])
		metrics = mapping(child["metrics"])
		resolved = mapping(child.get("resolved_configuration") or {})
		row = {key: child.get(key) for key in ("run_id", "operation", "status", "report_state")}
		row.update({key: parameters.get(key) for key in ("training_range", "hidden_layers", "date_trial", "seed_trial", "sampled_end", "training_start", "training_end") if key in parameters})
		row.update({key: resolved[key] for key in ("start_date", "end_date", "training_seed") if key in resolved})
		row.update({key: metrics[key] for key in ("completed_returns", "positive_returns", "initial_capital", "final_equity") if key in metrics})
		for key in ("total_return", "mean_return", "median_return", "minimum_return", "maximum_return"):
			if metrics.get(key) is not None:
				row[f"{key}_percent"] = float(str(metrics[key])) * 100
		rows.append(row)
	return rows
