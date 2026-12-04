from datetime import date
import json
import sys
from types import SimpleNamespace

import pytest

from stockguidance.cli import reports as cli
from stockguidance.reporting.documents import load_report
from stockguidance.reporting.groups import group_rows
from stockguidance.runs import RunConfig, RunDirectoryService, RunOperation, RunStatus
from stockguidance.runs.groups import save_group
from stockguidance.simulation.persistence import persist_simulation_result
from stockguidance.viewers import reports


def test_group_reports_keep_failed_and_incomplete_trials_out_of_returns(simulation, tmp_path, capsys):
	service = RunDirectoryService(tmp_path / "runs")
	parent = service.create(RunConfig(RunOperation.SIMULATION, {}))
	service.start(parent.run_id)
	for index in range(1, 4):
		child = service.create(RunConfig(RunOperation.TRIAL, {"date_trial": index}, parent.run_id), run_id=f"trial{index}")
		service.start(child.run_id)
		if index == 3:
			service.fail(child.run_id, stage="fixture", code="fixture", message="Required data unavailable")
		else:
			if index == 2:
				simulation.prices.missing.add((simulation.calendar.session(date(2024,7,8)),17))
			persist_simulation_result(service, child, simulation.run())
	report = save_group(service, parent, finalize=True)
	assert report["completed_returns"] == 1 and report["mean_return"] == "0"
	assert report["counts"] == {"pending": 0, "running": 0, "completed": 2, "failed": 1}
	assert not report["complete"] and not report["successful"]
	assert service.read(parent.run_id).status is RunStatus.FAILED
	path = parent.reports_directory / "group.json"
	rows = group_rows(load_report(path))
	assert len(rows) == 3 and rows[1]["report_state"] == "incomplete"
	assert cli.main(["summary", str(path)]) == 0
	assert len(json.loads(capsys.readouterr().out)["results"][0]["children"]) == 3


def test_reports_gui_browses_nested_trials_with_blank_explicit_paths(simulation, tmp_path, monkeypatch):
	service = RunDirectoryService(tmp_path / "runs")
	parent = service.create(RunConfig(RunOperation.SIMULATION, {}))
	service.start(parent.run_id)
	trial = service.create(RunConfig(RunOperation.TRIAL, {}, parent.run_id), run_id="trial1")
	service.start(trial.run_id)
	persist_simulation_result(service, trial, simulation.run())
	save_group(service, parent, finalize=True)
	tables, errors, labels = [], [], []
	def selectbox(label, options):
		labels.append(label)
		return trial.run_id if label.startswith("Child run of") else options[0]
	ui = SimpleNamespace(set_page_config=lambda **kw: None, title=lambda value: None,
		text_input=lambda label, default: str(service.runs_root), selectbox=selectbox,
		text_area=lambda label: "", write=lambda value: None, dataframe=tables.append, error=errors.append,
		checkbox=lambda *args, **kwargs: True)
	monkeypatch.setitem(sys.modules, "streamlit", ui)
	reports.main()
	assert not errors and any(label.startswith("Child run of") for label in labels)
	assert any(table and "total_equity" in table[0] for table in tables)


def test_epoch_chart_collects_nested_checkpoints_and_omits_incomplete_results(simulation, tmp_path):
	service = RunDirectoryService(tmp_path / "runs")
	parent = service.create(RunConfig(RunOperation.SIMULATION, {}))
	for trial_number in (1, 2):
		trial = service.create(RunConfig(RunOperation.TRIAL, {}, parent.run_id), run_id=f"trial{trial_number}")
		for index, epoch in enumerate((5, 10), 1):
			checkpoint = service.create(RunConfig(RunOperation.TRIAL, {"epochs": epoch, "checkpoint_index": index}, trial.run_id), run_id=f"epoch-{epoch}")
			service.start(checkpoint.run_id)
			if trial_number == 2 and epoch == 10:
				service.fail(checkpoint.run_id, stage="fixture", code="fixture", message="No result")
			else:
				persist_simulation_result(service, checkpoint, simulation.run())
	rows = reports._epoch_rows(service, parent.run_id)
	assert sorted(row["Epoch"] for row in rows) == [5, 5, 10]
	assert len({row["Training run"] for row in rows}) == 2
	assert all(row["Final value ($)"] == 1000.0 for row in rows)


def test_epoch_chart_checkbox_adds_saved_benchmark_and_uses_only_checkpoint_ticks(monkeypatch):
	monkeypatch.setattr(reports, "_epoch_rows", lambda *args: [
		{"Epoch": epoch, "Training run": "trial1", "Final value ($)": value, "S&P 500 buy-and-hold ($)": 1200.0}
		for epoch, value in ((5, 1100.0), (12, 1300.0))])
	for checked in (False, True):
		charts = []
		ui = SimpleNamespace(subheader=lambda value: None, checkbox=lambda *args, **kwargs: checked,
			vega_lite_chart=lambda chart, **kwargs: charts.append(chart), caption=lambda value: None)
		reports._show_epoch_chart(ui, None, "parent")
		chart = charts[0]
		assert chart["layer"][0]["encoding"]["x"]["axis"]["values"] == [5, 12]
		scale = chart["encoding"]["y"]["scale"]
		low, high = scale["domain"]
		assert (low + high) / 2 == (1.0 if checked else 1000.0)
		assert low < (1.0 if checked else 1000.0) < high
		assert scale["zero"] is False and scale["nice"] is False
		points = chart["data"]["values"]
		assert len(points) == 2
		assert all(isinstance(point["Relative to S&P 500" if checked else "Portfolio value ($)"], float) for point in points)
		assert not any("SPY" in point["Series"] for point in points)


def test_gui_snapshot_reuses_compact_manifests_and_chart_never_opens_reports(simulation, tmp_path, monkeypatch):
	from stockguidance.runs import service as service_module
	service = RunDirectoryService(tmp_path / "runs")
	parent = service.create(RunConfig(RunOperation.SIMULATION, {}))
	checkpoint = service.create(RunConfig(RunOperation.TRIAL, {"epochs": 5, "checkpoint_index": 1}, parent.run_id), run_id="epoch-5")
	service.start(checkpoint.run_id)
	persist_simulation_result(service, checkpoint, simulation.run())
	reads = []
	original = service_module._safe_json_load
	def read(path):
		reads.append(path)
		return original(path)
	monkeypatch.setattr(service_module, "_safe_json_load", read)
	monkeypatch.setattr(reports, "inspect_saved_run", lambda *args: pytest.fail("Chart opened a report"))
	snapshot = reports._SummaryService(str(service.runs_root))
	manifest = snapshot.read(checkpoint.run_id)
	assert "predictions" not in manifest.results
	assert "predictions" in service.read(checkpoint.run_id).results
	reads.clear()
	assert reports._epoch_rows(snapshot, parent.run_id)[0]["Epoch"] == 5
	assert reports._epoch_rows(snapshot, parent.run_id)[0]["Final value ($)"] == 1000.0
	assert not reads


def test_epoch_summary_uses_parameter_labels_mean_and_sample_deviation():
	rows = []
	for group, duration, values in (("opaque-id-a", "183d", (990.0, 1010.0)), ("opaque-id-b", "2y", (1020.0, 1040.0))):
		for epoch in (5, 10):
			for index, value in enumerate(values):
				rows.append({"Parameter group": group, "Parameters": {"training_range": duration, "hidden_layers": [64, 64]},
					"Epoch": epoch, "Training run": f"{group}/trial{index}", "Final value ($)": value,
					"Benchmark scenario": f"date{index}", "S&P 500 buy-and-hold ($)": 995.0 + index * 10})
	points = reports._epoch_summary(rows, True)
	assert len(points) == 4
	assert {point["Series"] for point in points} == {"Training: 183d", "Training: 2y"}
	assert all(point["Trials"] == 2 for point in points)
	first = next(point for point in points if point["Series"] == "Training: 183d")
	values = [990 / 995, 1010 / 1005]
	from statistics import mean, stdev
	assert first["Portfolio value ($)"] == pytest.approx(mean(values))
	assert first["Lower"] == pytest.approx(mean(values) - stdev(values))
	assert first["Upper"] == pytest.approx(mean(values) + stdev(values))
	assert len(reports._epoch_summary(rows, False)) == 4


def test_relative_summary_excludes_missing_and_zero_benchmarks():
	rows = [{"Epoch": 5, "Final value ($)": 1200, "S&P 500 buy-and-hold ($)": benchmark}
		for benchmark in (None, 0, 1000)]
	points = reports._epoch_summary(rows, True)
	assert len(points) == 1
	assert points[0]["Trials"] == 1
	assert points[0]["Lower"] == points[0]["Upper"] == 1.2



def test_epoch_summary_single_trial_has_zero_spread_and_layer_labels():
	points = reports._epoch_summary([{"Parameter group": "opaque", "Parameters": {"hidden_layers": [256, 128]},
		"Epoch": 50, "Final value ($)": 1015}], False)
	assert "256" in points[0]["Series"] and "128" in points[0]["Series"]
	assert "opaque" not in points[0]["Series"]
	assert points[0]["Lower"] == points[0]["Upper"] == 1015
	assert points[0]["Trials"] == 1


def test_overview_inspection_never_opens_report(simulation, tmp_path, monkeypatch):
	service = RunDirectoryService(tmp_path / "runs")
	parent = service.create(RunConfig(RunOperation.SIMULATION, {}))
	run = service.create(RunConfig(RunOperation.TRIAL, {}, parent.run_id), run_id="trial1")
	service.start(run.run_id)
	persist_simulation_result(service, run, simulation.run())
	monkeypatch.setattr(reports, "inspect_saved_run", lambda *args: pytest.fail("Overview opened report"))
	snapshot = reports._SummaryService(str(service.runs_root))
	assert reports._inspect(snapshot, run.run_id).report is None
	assert reports._inspect(snapshot, run.run_id).manifest.run_id == run.run_id


def test_run_listing_skips_artifact_directories(tmp_path):
	service = RunDirectoryService(tmp_path / "runs")
	parent = service.create(RunConfig(RunOperation.SIMULATION, {}))
	artifact = service.handle(parent.run_id).directory / "artifacts" / "nested"
	artifact.mkdir(parents=True)
	(artifact / "manifest.json").write_text("invalid")
	assert [item.run_id for item in service.list_runs()] == [parent.run_id]



def test_saved_run_selector_retains_identity_when_options_change():
	state = {}
	calls = []
	def selectbox(label, options, *, index, key, on_change):
		calls.append((key, index))
		state[key] = options[index]
		return options[index]
	ui = SimpleNamespace(session_state=state, selectbox=selectbox)
	assert reports._saved_run_selectbox(ui, "Saved run", ["older", "target"], "runs") == "older"
	# Model a user selection before a checkbox causes a refreshed run listing.
	state["runs"] = state["runs-selection"] = "target"
	assert reports._saved_run_selectbox(ui, "Saved run", ["new", "older", "target"], "runs") == "target"
	assert calls[-1] == ("runs",2)
	assert reports._saved_run_selectbox(ui, "Saved run", ["new", "older"], "runs") == "new"


def test_relative_checkbox_keeps_selected_sweep_when_new_runs_appear():
	AppTest = pytest.importorskip("streamlit.testing.v1").AppTest
	app = AppTest.from_string("""
import streamlit as st
from stockguidance.viewers.reports import _saved_run_selectbox
options = ["older", "target"]
if st.session_state.get("new_run"):
    options.insert(0, "new")
selected = _saved_run_selectbox(st, "Saved run", options, "saved-run-test")
st.checkbox("Relative to S&P 500", key=f"epoch-spy-{selected}")
""").run()
	assert not app.exception
	app.selectbox[0].select("target").run()
	app.session_state["new_run"] = True
	app.checkbox[0].check().run()
	assert not app.exception
	assert app.selectbox[0].value == "target"
	assert app.checkbox[0].value is True
	app.run()
	assert app.selectbox[0].value == "target"
	assert app.checkbox[0].value is True


def test_gui_phase_reports_duration_counts_and_interruptions(monkeypatch, capsys):
	clock = iter((10.0,12.5,20.0,21.0))
	monkeypatch.setattr(reports,"perf_counter",lambda:next(clock))
	with reports._gui_phase("checkpoint collection",run_id="fixture") as timing:
		timing["checkpoints"] = 299
	with pytest.raises(ValueError):
		with reports._gui_phase("report loading"):
			raise ValueError("fixture failure")
	output = capsys.readouterr()
	assert output.out == ""
	assert "[reports timing] checkpoint collection: starting; run_id=fixture" in output.err
	assert "complete in 2.500s; run_id=fixture; checkpoints=299" in output.err
	assert "[reports timing] report loading: interrupted after 1.000s" in output.err



def test_gui_listing_reads_compact_summaries_and_keeps_full_details(tmp_path, monkeypatch):
	from stockguidance.runs import service as module
	service = RunDirectoryService(tmp_path / "runs")
	parent = service.create(RunConfig(RunOperation.SIMULATION, {}))
	service.start(parent.run_id)
	child = service.create(RunConfig(RunOperation.TRIAL, {"epochs":10,"checkpoint_index":1},parent.run_id),run_id="epoch-10")
	service.start(child.run_id)
	service.update_sections(child.run_id,sections={"results":{"metrics":{"final_equity":"1234.00"},"predictions":[{"scores":[1]*10000}]}})
	full = service.read(child.run_id)
	assert len(full.results["predictions"][0]["scores"]) == 10000
	read = module._safe_json_load
	paths = []
	def compact_only(path):
		paths.append(path)
		assert path.name != "manifest.json", "GUI parsed a full manifest despite a current compact cache"
		return read(path)
	monkeypatch.setattr(module,"_safe_json_load",compact_only)
	snapshot = reports._SummaryService(str(service.runs_root))
	items = snapshot.list_runs(include_invalid=False)
	assert len(items) == 2
	assert snapshot.read(child.run_id).results["metrics"]["final_equity"] == "1234.00"
	assert "predictions" not in snapshot.read(child.run_id).results
	assert len(paths) == 4


@pytest.mark.parametrize("cache_problem",["missing","stale","corrupt","invalid_fields"])
def test_gui_summary_cache_recovers_and_refreshes_legacy_runs(tmp_path, cache_problem, monkeypatch):
	from stockguidance.runs import service as module
	service = RunDirectoryService(tmp_path / "runs")
	run = service.create(RunConfig(RunOperation.SIMULATION, {}))
	cache = run.directory / "manifest.summary.json"
	if cache_problem == "missing":
		cache.unlink()
	elif cache_problem == "stale":
		payload = json.loads(run.manifest_path.read_text())
		payload["results"]["metrics"] = {"final_equity":"9999.00"}
		run.manifest_path.write_text(json.dumps(payload))
	elif cache_problem == "corrupt":
		cache.write_text("{broken")
	else:
		payload = json.loads(cache.read_text())
		payload["manifest"] = {}
		cache.write_text(json.dumps(payload))
	snapshot = reports._SummaryService(str(service.runs_root))
	manifest = snapshot.read(run.run_id)
	assert manifest.run_id == run.run_id
	if cache_problem == "stale":
		assert manifest.results["metrics"]["final_equity"] == "9999.00"
	assert cache.is_file()
	read = module._safe_json_load
	def compact_only(path):
		assert path.name != "manifest.json"
		return read(path)
	monkeypatch.setattr(module,"_safe_json_load",compact_only)
	assert reports._SummaryService(str(service.runs_root)).read(run.run_id).run_id == run.run_id


@pytest.mark.parametrize("problem",["missing","stale","corrupt"])
def test_lightweight_listing_refreshes_without_loading_unselected_details(tmp_path,problem,monkeypatch):
	from stockguidance.runs import service as module
	service=RunDirectoryService(tmp_path/"runs")
	run=service.create(RunConfig(RunOperation.SIMULATION,{}))
	cache=run.directory/"manifest.listing.json"
	if problem=="missing": cache.unlink()
	elif problem=="corrupt": cache.write_text("invalid")
	else:
		payload=json.loads(run.manifest_path.read_text())
		payload["status"]="running"
		payload["timestamps"]["started_at"]=payload["timestamps"]["created_at"]
		run.manifest_path.write_text(json.dumps(payload))
	items=reports._SummaryService(str(service.runs_root)).list_runs(include_invalid=False)
	assert len(items)==1
	assert items[0].manifest.status is (RunStatus.RUNNING if problem=="stale" else RunStatus.PENDING)
	assert not items[0].manifest.original_configuration
	read=module._safe_json_load
	def listing_only(path):
		assert path.name=="manifest.listing.json"
		return read(path)
	monkeypatch.setattr(module,"_safe_json_load",listing_only)
	assert len(reports._SummaryService(str(service.runs_root)).list_runs(include_invalid=False))==1


def test_group_finalization_uses_compact_children_not_prediction_manifests(simulation, tmp_path, monkeypatch):
	from stockguidance.runs import service as module
	service = RunDirectoryService(tmp_path / 'runs')
	parent = service.create(RunConfig(RunOperation.SIMULATION, {}))
	service.start(parent.run_id)
	child = service.create(RunConfig(RunOperation.TRIAL, {'ensemble_method': 'score_sum'}, parent.run_id))
	service.start(child.run_id)
	persist_simulation_result(service, child, simulation.run())
	original = module._safe_json_load
	def compact_children_only(path):
		assert path != child.manifest_path, 'Group aggregation loaded full child prediction history'
		return original(path)
	monkeypatch.setattr(module, '_safe_json_load', compact_children_only)
	report = save_group(service, parent, finalize=True)
	assert report['complete'] and report['completed_returns'] == 1
	assert len(report['children']) == 1


def test_epoch_chart_labels_individual_networks_alongside_ensembles():
	rows = []
	for group, method, equity in [('members', None, 1010), ('scores', 'score_sum', 1020), ('ranks', 'rank_sum', 1030)]:
		parameters = {} if method is None else {'ensemble_method': method}
		rows.append({'Parameter group': group, 'Parameters': parameters, 'Epoch': 100,
			'Final value ($)': equity})
	points = reports._epoch_summary(rows, False)
	assert {point['Series'] for point in points} == {'Decision method: Individual networks',
		'Decision method: score_sum', 'Decision method: rank_sum'}
