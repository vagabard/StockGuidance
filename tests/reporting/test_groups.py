from datetime import date
import json
import sys
from types import SimpleNamespace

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
		text_area=lambda label: "", write=lambda value: None, dataframe=tables.append, error=errors.append)
	monkeypatch.setitem(sys.modules, "streamlit", ui)
	reports.main()
	assert not errors and any(label.startswith("Child run of") for label in labels)
	assert any(table and "total_equity" in table[0] for table in tables)
