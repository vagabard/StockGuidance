from pathlib import Path
from typing import Any
from decimal import Decimal

from stockguidance.runs.contracts import RunManifest, ReportState

from stockguidance.reporting.documents import ReportKind, load_report
from stockguidance.reporting.inspection import compare_saved_runs, inspect_saved_run, list_saved_runs
from stockguidance.reporting.metrics import compare_simulations
from stockguidance.reporting.groups import group_rows
from stockguidance.reporting.market_benchmarks import spy_comparison_rows, spy_equity_overlay
from stockguidance.runs.contracts import RunOperation, RunStatus
from stockguidance.runs.service import RunDirectoryService


class _SummaryService(RunDirectoryService):
	"""Short-lived GUI snapshot retaining metadata, never prediction histories."""

	def __init__(self, root: str) -> None:
		super().__init__(root)
		self._manifests: dict[str, RunManifest] = {}
		self.inspections: dict[str, Any] = {}

	def _read(self, run_id: str, ancestors: set[str], *, summary_only: bool = False) -> RunManifest:
		if run_id not in self._manifests:
			self._manifests[run_id] = super()._read(run_id, ancestors, summary_only=True)
		return self._manifests[run_id]


def _epoch_rows(service: RunDirectoryService, run_id: str) -> list[dict[str, object]]:
	"""Use persisted metrics without opening checkpoint reports or deriving curves."""
	manifest = service.read(run_id)
	configuration = manifest.original_configuration
	if "checkpoint_index" in configuration:
		metrics = manifest.results.get("metrics")
		if not isinstance(metrics, dict) or metrics.get("complete") is not True or metrics.get("final_equity") is None:
			return []
		if manifest.status is not RunStatus.COMPLETED or manifest.report_state is ReportState.INCOMPLETE:
			return []
		row: dict[str, object] = {"Epoch": int(str(configuration["epochs"])),
			"Training run": manifest.parent_run_id or run_id,
			"Final value ($)": float(str(metrics["final_equity"]))}
		if metrics.get("spy_complete") is True and metrics.get("spy_buy_and_hold_return") is not None:
			row["S&P 500 buy-and-hold ($)"] = float(Decimal(str(metrics["initial_capital"])) * (1 + Decimal(str(metrics["spy_buy_and_hold_return"]))))
		return [row]
	return [row for child in service.children(run_id) if child.valid for row in _epoch_rows(service, child.run_id)]


def _show_epoch_chart(st: Any, service: RunDirectoryService, run_id: str) -> None:
	rows = sorted(_epoch_rows(service, run_id), key=lambda row: int(str(row["Epoch"])))
	if not rows:
		return
	st.subheader("Final simulation value by training epoch")
	show_spy = st.checkbox("Show S&P 500 buy-and-hold (SPY)", value=False, key=f"epoch-spy-{run_id}")
	points = []
	for row in rows:
		points.append({"Epoch": row["Epoch"], "Portfolio value ($)": row["Final value ($)"], "Series": row["Training run"]})
		if show_spy and "S&P 500 buy-and-hold ($)" in row:
			points.append({"Epoch": row["Epoch"], "Portfolio value ($)": row["S&P 500 buy-and-hold ($)"], "Series": f"S&P 500 buy-and-hold (SPY): {row['Training run']}"})
	if show_spy and any("S&P 500 buy-and-hold ($)" not in row for row in rows):
		st.info("S&P 500 buy-and-hold data is unavailable for some checkpoints.")
	# Keep the starting value at the center, including when every result is
	# above or below it. Recalculate from visible series when SPY is toggled.
	radius = max(1.0, max(abs(float(str(point["Portfolio value ($)"])) - 1000.0) for point in points) * 1.1)
	st.vega_lite_chart({
		"data": {"values": points},
		"layer": [
			{"mark": {"type": "line", "point": True}, "encoding": {
				"x": {"field": "Epoch", "type": "quantitative", "axis": {"values": sorted({int(str(row["Epoch"])) for row in rows}), "format": "d"}},
				"color": {"field": "Series", "type": "nominal"},
				"tooltip": [{"field": "Epoch", "type": "quantitative", "format": "d"}, {"field": "Series", "type": "nominal"}, {"field": "Portfolio value ($)", "type": "quantitative", "format": "$,.2f"}],
			}},
			{"data": {"values": [{"Portfolio value ($)": 1000.0}]},
			 "mark": {"type": "rule", "color": "#808080", "strokeDash": [5, 4]},
			 "encoding": {"tooltip": {"value": "Starting portfolio value: $1,000"}}},
		],
		"encoding": {
			"y": {"field": "Portfolio value ($)", "type": "quantitative", "axis": {"format": "$,.2f"}, "scale": {"zero": False, "nice": False, "domain": [1000.0 - radius, 1000.0 + radius]}},
		},
	}, use_container_width=True)
	st.caption("Each point is a completed simulation's final portfolio value. S&P 500 values use the saved SPY benchmark with the same starting capital and simulation period.")


def _show_performance(st: object, document: object) -> None:
	"""Render saved performance data when the optional chart API is present."""
	if not hasattr(document, "kind") or getattr(document, "kind") not in (ReportKind.SIMULATION, ReportKind.SIMULATION_V2):
		return
	from stockguidance.reporting.inspection import performance_series

	performance = performance_series(document)  # type: ignore[arg-type]
	if performance is None:
		return
	dataframe = getattr(st, "dataframe", None)
	spy = getattr(document, "payload").get("spy_comparison")
	if isinstance(spy, dict):
		subheader = getattr(st, "subheader", None)
		if callable(subheader):
			subheader("Strategy vs SPY")
		if spy.get("complete") is True:
			if callable(dataframe):
				dataframe(spy_comparison_rows(getattr(document, "payload")))
			chart = getattr(st, "line_chart", None)
			if callable(chart):
				chart(spy_equity_overlay(getattr(document, "payload")), x="session", y=["Strategy", "SPY buy-and-hold", "SPY same schedule"])
		else:
			info = getattr(st, "info", None)
			if callable(info):
				info(f"SPY comparison unavailable: {spy.get('reason')}. Missing sessions: {', '.join(spy.get('missing_sessions', []))}")
		write = getattr(st, "write", None)
		if callable(write):
			write(spy.get("methodology"))
	if callable(dataframe):
		dataframe(list(performance.equity))
		dataframe(list(performance.subportfolios))
		dataframe(list(performance.drawdown))
		dataframe(list(performance.benchmarks))
	chart = getattr(st, "line_chart", None)
	if callable(chart) and performance.equity:
		chart(list(performance.equity))
	if callable(chart) and performance.drawdown:
		chart(list(performance.drawdown))
	write = getattr(st, "write", None)
	if callable(write):
		if callable(dataframe):
			for rows in (performance.incomplete_marks, performance.missing_data, performance.open_positions):
				if rows:
					dataframe(list(rows))


def _inspect(service: RunDirectoryService, run_id: str) -> Any:
	if not isinstance(service, _SummaryService):
		return inspect_saved_run(service, run_id)
	if run_id not in service.inspections:
		service.inspections[run_id] = inspect_saved_run(service, run_id)
	return service.inspections[run_id]


def _summary_service(root: str) -> _SummaryService:
	return _SummaryService(root)


def _show_saved_runs(st: Any) -> None:
	"""Optional runs-root surface; omitted by small explicit-report test doubles."""
	text_input = getattr(st, "text_input", None)
	selectbox = getattr(st, "selectbox", None)
	if not callable(text_input) or not callable(selectbox):
		return
	runs_root = Path(str(text_input("Runs root", "runs")))
	operation_value = str(selectbox("Operation", ["all", *(item.value for item in RunOperation)]))
	status_value = str(selectbox("Status", ["all", *(item.value for item in RunStatus)]))
	cache_resource = getattr(st, "cache_resource", None)
	if callable(cache_resource):
		service_factory = cache_resource(ttl=10, max_entries=4, show_spinner=False)(_summary_service)
		if st.button("Refresh saved runs"):
			service_factory.clear()
		service = service_factory(str(runs_root.resolve()))
	else:
		service = _SummaryService(str(runs_root))
	items = list_saved_runs(service, operation=None if operation_value == "all" else RunOperation(operation_value), status=None if status_value == "all" else RunStatus(status_value), include_invalid=False)
	if not items:
		info = getattr(st, "info", None)
		if callable(info):
			info("No saved runs match the selected filters.")
		return
	selected_id = str(selectbox("Saved run", [item.run_id for item in items]))
	inspection = _inspect(service, selected_id)
	if callable(getattr(st, "vega_lite_chart", None)):
		_show_epoch_chart(st, service, selected_id)
	while inspection.children:
		child_id = str(selectbox(f"Child run of {selected_id}", ["Overview", *(child.run_id for child in inspection.children if child.valid)]))
		if child_id == "Overview":
			break
		selected_id = child_id
		inspection = _inspect(service, selected_id)
	write = getattr(st, "write", None)
	if callable(write):
		st.dataframe([{"Run": selected_id, "Operation": inspection.manifest.operation.value, "Status": inspection.manifest.status.value}])
	multiselect = getattr(st, "multiselect", None)
	if callable(multiselect) and len(items) > 1:
		selected_ids = tuple(str(value) for value in multiselect("Compare saved runs", [item.run_id for item in items], default=[selected_id]))
		if len(selected_ids) > 1:
			comparison = compare_saved_runs(tuple(_inspect(service, run_id) for run_id in selected_ids))
			if callable(write):
				st.dataframe([{"Run": item.manifest.run_id, "Status": item.manifest.status.value} for item in comparison.inspections])
				if comparison.differences:
					st.dataframe([{"Field": item.path, "Left": str(item.left), "Right": str(item.right)} for item in comparison.differences])
	if inspection.report_error is not None:
		error = getattr(st, "error", None)
		if callable(error):
			error(inspection.report_error)
	if inspection.children:
		child_table = [{"run_id": child.run_id, "status": None if child.manifest is None else child.manifest.status.value, "operation": None if child.manifest is None else child.manifest.operation.value, "valid": child.valid} for child in inspection.children]
		dataframe = getattr(st, "dataframe", None)
		if callable(dataframe):
			dataframe(child_table)
	if inspection.report is not None:
		if inspection.report.kind is ReportKind.GROUP:
			dataframe = getattr(st, "dataframe", None)
			if callable(dataframe):
				dataframe(group_rows(inspection.report))
		_show_performance(st, inspection.report)


def main() -> None:
	import streamlit as st

	st.set_page_config(page_title="StockGuidance reports", layout="wide")
	st.title("Close-to-close run reports")
	_show_saved_runs(st)
	paths = st.text_area("Explicit report JSON paths, one per line")
	if not paths.strip():
		return
	try:
		documents = tuple(load_report(Path(value.strip())) for value in paths.splitlines() if value.strip())
		simulations = tuple(document for document in documents if document.kind in (ReportKind.SIMULATION, ReportKind.SIMULATION_V2))
		if simulations:
			st.dataframe([summary.payload() for summary in compare_simulations(simulations)])
		for document in documents:
			st.subheader(str(document.path))
			fields = document.payload
			st.dataframe([{"Field": name.replace("_", " ").capitalize(), "Value": str(fields[name])} for name in ("successful", "complete", "model_policy", "refresh_mode", "artifact_id", "training_mae", "evaluation_mae", "score_units", "eligible_count", "entry_session", "exit_session", "fills_recorded") if name in fields])
			if document.kind is ReportKind.GROUP:
				st.dataframe(group_rows(document))
			elif document.kind is ReportKind.SIMULATION:
				st.dataframe(fields["equity"])
				st.dataframe(fields["benchmarks"])
				_show_performance(st, document)
			elif document.kind is ReportKind.SIMULATION_V2:
				_show_performance(st, document)
			elif document.kind is ReportKind.TRAINING:
				st.dataframe(fields["epochs"])
			elif document.kind in (ReportKind.RECOMMENDATION, ReportKind.RECOMMENDATION_V2):
				st.dataframe(fields.get("scores", []))
				st.dataframe(fields.get("ranking", []))
	except Exception:
		st.error("Select valid current reports with matching specifications for comparison.")


if __name__ == "__main__":
	main()
