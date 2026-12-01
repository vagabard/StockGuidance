from dataclasses import asdict
from datetime import date
import json
from pathlib import Path

import pytest

from stockguidance.cli import simulate as cli
from stockguidance.config.source import SourceConfig
from stockguidance.reporting.documents import ReportKind, load_report
from stockguidance.reporting.inspection import inspect_saved_run
from stockguidance.reporting.groups import group_rows
from stockguidance.runs import RunDirectoryService, RunOperation
from stockguidance.workflows import flexible_simulation as flexible
from stockguidance.workflows import simulation_experiment, simulation_runtime
from stockguidance.simulation.jobs import SimulationConfiguration, WalkForwardConfiguration, load_configuration
from stockguidance.simulation.options import SimulationOptions
from stockguidance.simulation.configuration import EvaluationPolicy


def test_seed_trials_train_independent_models_and_save_actual_seeds(simulation, simulation_json, tmp_path, capsys):
	training = asdict(simulation.configuration)
	simulation_json["retraining"] = {"start_date": "2024-07-02", "end_date": "2024-07-11",
		"decision_minutes_before_close": 30, "every_buy_decisions": 2,
		"model": training.pop("model"), "training": training}
	path = tmp_path / "simulation.json"
	path.write_text(json.dumps(simulation_json), encoding="utf-8")
	assert cli.main(["--config", str(path), "--model-policy", "chronological_retrain", "--ensemble-size", "3",
		"--artifacts-directory", str(tmp_path / "unused"), "--runs-root", str(tmp_path / "runs")]) == 0
	report = json.loads(capsys.readouterr().out)
	assert report["complete"] and len(report["children"]) == 5
	service = RunDirectoryService(tmp_path / "runs")
	ensembles = [c for c in service.children(report["run_id"]) if "ensemble_method" in c.manifest.original_configuration]
	assert {c.manifest.original_configuration["ensemble_method"] for c in ensembles} == {"score_sum", "rank_sum"}
	for child in ensembles:
		payload = json.loads((child.path / "reports" / "simulation.json").read_text())
		assert payload["complete"]
		assert not payload["training_runs"]
		assert payload["decisions"]
	children = [c for c in service.children(report["run_id"]) if "ensemble_method" not in c.manifest.original_configuration]
	assert {c.manifest.resolved_configuration["training_seed"] for c in children} == {training["seed"] + i for i in range(3)}
	for child in children:
		assert child.manifest.operation is RunOperation.TRIAL
		assert not service.validate(child.run_id).artifacts
		assert not list(child.path.joinpath("artifacts").iterdir())
	assert not (tmp_path / "unused").exists()
	document = load_report(service.handle(report["run_id"]).reports_directory / "group.json")
	assert document.kind is ReportKind.GROUP
	assert len(group_rows(document)) == 5
	assert inspect_saved_run(service, report["run_id"]).report_error is None


def test_date_trials_for_fixed_models_use_distinct_sessions_and_saved_dates(simulation, simulation_json, tmp_path, monkeypatch, capsys):
	source = SourceConfig(simulation.request.source, Path(simulation_json["data_root"]), Path(simulation_json["database_config"]))
	monkeypatch.setattr(flexible, "source_from_database", lambda *args: (source, None))
	flags = ["--artifact", str(simulation.reference.path), "--simulation-period", "2d", "--datetrials", "3",
		"--date-start", "2024-07-03", "--date-end", "2024-07-08", "--top-k", "1",
		"--dates-file", str(tmp_path / "dates.json"), "--runs-root", str(tmp_path / "runs")]
	assert cli.main(flags) == 0
	report = json.loads(capsys.readouterr().out)
	assert report["complete"] and report["completed_returns"] == 3
	assert {row["resolved_configuration"]["start_date"] for row in report["children"]} == {"2024-07-05", "2024-07-08", "2024-07-09"}
	saved = (tmp_path / "dates.json").read_bytes()
	assert cli.main(flags) == 0
	assert (tmp_path / "dates.json").read_bytes() == saved


@pytest.mark.parametrize("flags", [["--datetrials", "0"], ["--ensemble-size", "0"], ["--ensemble-size", "-1"]])
def test_invalid_trial_counts_fail_before_execution(flags):
	with pytest.raises(SystemExit) as error:
		cli.parse_args(["--start-date", "-1y", *flags])
	assert error.value.code == 2


def test_seed_trials_reject_a_fixed_artifact_before_execution():
	with pytest.raises(SystemExit) as error:
		cli.parse_args(["--artifact", "model.sgmodel", "--ensemble-size", "2"])
	assert error.value.code == 2


def test_date_and_seed_counts_form_the_full_product(simulation, tmp_path, monkeypatch, capsys):
	request = simulation.request
	config = SimulationConfiguration(SourceConfig(request.source,tmp_path / "data",tmp_path / "db.id"), request.features,
		request.start,request.end,request.allocation.policy,request.start,request.initial_capital,request.decision_lead,
		simulation.samples.publication,simulation.calendar.session(request.end).closes_at,request.eligibility,request.top_k,
		request.execution,WalkForwardConfiguration(date(2024,7,2),date(2024,7,2),request.decision_lead,simulation.configuration,1))
	prepared, fitted = [], []
	def resolve(values):
		prepared.append(values.end_date)
		return config, SimulationOptions(EvaluationPolicy.TRAIN_THEN_SIMULATE, artifacts_directory=tmp_path / "placeholder")
	def assemble(configuration, options):
		fitted.append((configuration.retraining.configuration.seed,options.artifacts_directory))
		return simulation.run()
	monkeypatch.setattr(simulation_experiment, "resolve_simulation", resolve)
	monkeypatch.setattr(simulation_runtime, "_assemble_and_simulate", assemble)
	assert cli.main(["--start-date=-1y", "--datetrials", "2", "--ensemble-size", "3", "--date-start", "2024-07-02",
		"--date-end", "2024-07-03", "--simulation-period", "2d", "--runs-root", str(tmp_path / "runs")]) == 0
	report = json.loads(capsys.readouterr().out)
	assert report["complete"] and len(report["children"]) == 10
	assert prepared == ["2024-07-02"] * 3 + ["2024-07-03"] * 3
	assert [seed for seed, _ in fitted] == [simulation.configuration.seed+i for i in (0,1,2,0,1,2)]
	assert len({path for _, path in fitted}) == 6


def test_sampled_complete_configuration_preserves_horizon_anchor_and_training_offsets(simulation, simulation_json, tmp_path):
	training = asdict(simulation.configuration)
	simulation_json["allocation"]["anchor_date"] = "2024-07-01"
	simulation_json["retraining"] = {"start_date": "2024-07-02", "end_date": "2024-07-11",
		"decision_minutes_before_close": 30, "every_buy_decisions": 2,
		"model": training.pop("model"), "training": training}
	path = tmp_path / "configuration.json"
	path.write_text(json.dumps(simulation_json), encoding="utf-8")
	configuration = load_configuration(path)
	shifted = simulation_experiment._dated_configuration(configuration, "2024-07-08")
	assert shifted.start == date(2024,7,9) and shifted.end == date(2024,7,15)
	assert shifted.anchor_date == date(2024,7,3)
	assert shifted.retraining.start == date(2024,7,6) and shifted.retraining.end == date(2024,7,15)
	assert shifted.retraining.configuration == configuration.retraining.configuration
