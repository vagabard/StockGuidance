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
		row.update({key: parameters.get(key) for key in ("training_range", "hidden_layers", "date_trial", "seed_trial", "sampled_end", "training_start", "training_end", "epochs", "checkpoint_index", "ensemble_method", "ensemble_size") if key in parameters})
		row.update({key: resolved[key] for key in ("start_date", "end_date", "training_seed") if key in resolved})
		row.update({key: metrics[key] for key in ("completed_returns", "positive_returns", "initial_capital", "final_equity") if key in metrics})
		for key in ("total_return", "mean_return", "median_return", "minimum_return", "maximum_return"):
			if metrics.get(key) is not None:
				row[f"{key}_percent"] = float(str(metrics[key])) * 100
		spy = metrics.get("spy_comparison")
		if isinstance(spy, dict):
			row["spy_paired_trials"] = spy["paired_trials"]
			row["spy_excluded_trials"] = spy["excluded_trials"]
			if spy.get("mean_strategy_return") is not None:
				row["spy_paired_strategy_return_percent"] = float(str(spy["mean_strategy_return"])) * 100
			for name in ("buy_and_hold", "same_schedule"):
				for suffix in ("return", "excess_return"):
					key = f"mean_{name}_{suffix}"
					unit = "percentage_points" if suffix == "excess_return" else "percent"
					row[f"spy_{key}_{unit}"] = None if spy.get(key) is None else float(str(spy[key])) * 100
				row[f"spy_beats_{name}"] = spy[f"beats_{name}"]
		elif "spy_complete" in metrics:
			row["spy_complete"] = metrics["spy_complete"]
			for name in ("buy_and_hold", "same_schedule"):
				for suffix in ("return", "excess_return"):
					key = f"spy_{name}_{suffix}"
					unit = "percentage_points" if suffix == "excess_return" else "percent"
					row[f"{key}_{unit}"] = None if metrics.get(key) is None else float(str(metrics[key])) * 100
		rows.append(row)
	return rows
