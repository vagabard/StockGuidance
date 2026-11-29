from dataclasses import asdict, replace
import json

import pytest
import torch

from stockguidance.artifacts.loading import load_artifact
from stockguidance.cli import simulate as cli
from stockguidance.cli import simulate_sweep
from stockguidance.reporting.documents import load_report
from stockguidance.reporting.groups import group_rows
from stockguidance.runs import RunDirectoryService
from stockguidance.runs import service as run_service
from stockguidance.workflows.simulation_trials import epoch_checkpoints
from stockguidance.workflows import simulation_sweep as sweep
from stockguidance.workflows.flexible_simulation import SimulationSetup


@pytest.mark.parametrize("total,interval,expected", [(200,50,(50,100,150,200)), (125,50,(50,100,125)), (20,50,(20,)), (50,50,(50,))])
def test_checkpoint_schedule(total, interval, expected):
	assert epoch_checkpoints(total, interval) == expected


@pytest.mark.parametrize("flags", [["--epochs", "0"], ["--simulate-every", "-1"],
	["--artifact", "model.sgmodel", "--epochs", "10"],
	["--artifact", "model.sgmodel", "--simulate-every", "10"],
	["--model-policy", "chronological_retrain", "--simulate-every", "10"]])
def test_invalid_epoch_requests(flags):
	with pytest.raises(SystemExit):
		cli.parse_args(["--start-date=-1y", *flags])


def test_sweep_accepts_epoch_settings():
	args = simulate_sweep.parse_args(["--training-ranges", "1y", "--epochs", "200", "--simulate-every", "50"])
	assert (args.epochs, args.simulate_every) == (200, 50)


def test_sweep_plan_includes_each_epoch_without_loading_database(tmp_path, monkeypatch):
	monkeypatch.setattr(run_service, "_git_identity", lambda *args: {})
	monkeypatch.setattr(sweep, "resolve_simulation", lambda *args: pytest.fail("Plan must not load the database"))
	report = sweep.run_sweep(sweep.SweepOptions(None, ("1y",),
		simulation=SimulationSetup(epochs=125, simulate_every=50),
		date_start="2024-07-02", date_end="2024-07-03", datetrials=2, seedtrials=2,
		output_directory=tmp_path / "plan", plan_only=True))
	assert report["epoch_checkpoints"] == [50,100,125]
	assert report["total_trials"] == 4 and report["total_simulations"] == 12
	service = RunDirectoryService(tmp_path)
	parameter_set = service.children("plan")[0]
	for trial in service.children(parameter_set.run_id):
		checkpoints = service.children(trial.run_id)
		assert {child.path.name for child in checkpoints} == {"epoch-50", "epoch-100", "epoch-125"}
		assert sorted(child.manifest.original_configuration["epochs"] for child in checkpoints) == [50,100,125]
		rows = group_rows(load_report(trial.path / "reports" / "group.json"))
		assert [row["epochs"] for row in rows] == [50,100,125]


def test_checkpoint_simulations_resume_and_match_uninterrupted_training(simulation, simulation_json, tmp_path, monkeypatch, capsys):
	# Avoid collecting repository provenance for every disposable fixture run.
	monkeypatch.setattr(run_service, "_git_identity", lambda *args: {})
	training = asdict(replace(simulation.configuration, learning_rate_gamma=0.9, shuffle=True))
	simulation_json["retraining"] = {"start_date": "2024-07-02", "end_date": "2024-07-02",
		"decision_minutes_before_close": 30, "every_buy_decisions": 1,
		"model": training.pop("model"), "training": training}
	path = tmp_path / "simulation.json"
	path.write_text(json.dumps(simulation_json), encoding="utf-8")
	root = tmp_path / "runs"
	flags = ["--config", str(path), "--epochs", "5", "--runs-root", str(root)]
	assert cli.main([*flags, "--simulate-every", "2", "--seedtrials", "2"]) == 0
	report = json.loads(capsys.readouterr().out)
	assert report["complete"]
	service = RunDirectoryService(root)
	trials = service.children(report["run_id"])
	assert len(trials) == 2
	for offset, trial in enumerate(trials):
		checkpoints = service.children(trial.run_id)
		assert {child.path.name for child in checkpoints} == {"epoch-2", "epoch-4", "epoch-5"}
		assert [child.manifest.original_configuration["epochs"] for child in checkpoints] == [2,4,5]
		for child in checkpoints:
			resolved = child.manifest.resolved_configuration
			assert resolved["training_seed"] == training["seed"] + offset
			assert (child.path / "artifacts" / "training.pt").is_file()
			payload = json.loads((child.path / "reports" / "simulation.json").read_text())
			assert payload["complete"]
		rows = group_rows(load_report(trial.path / "reports" / "group.json"))
		assert [row["epochs"] for row in rows] == [2,4,5]
	# A separate uninterrupted fit must reach exactly the same final weights.
	assert cli.main(flags) == 0
	capsys.readouterr()
	model_paths = list(root.glob("*/trial1/artifacts/pre-evaluation.sgmodel"))
	assert len(model_paths) == 1
	full = load_artifact(model_paths[0])
	resumed = load_artifact(trials[0].path / "epoch-5" / "artifacts" / "pre-evaluation.sgmodel")
	assert resumed.metadata.training.completed_epochs == 5
	assert full.artifact_id == resumed.artifact_id
	assert all(torch.equal(value, resumed.model.state_dict()[name]) for name, value in full.model.state_dict().items())


def test_missing_checkpoint_does_not_restart_training(simulation, simulation_json, tmp_path, monkeypatch, capsys):
	from stockguidance.simulation import score_source
	monkeypatch.setattr(run_service, "_git_identity", lambda *args: {})
	training = asdict(simulation.configuration)
	simulation_json["retraining"] = {"start_date": "2024-07-02", "end_date": "2024-07-02",
		"decision_minutes_before_close": 30, "every_buy_decisions": 1,
		"model": training.pop("model"), "training": training}
	path = tmp_path / "simulation.json"
	path.write_text(json.dumps(simulation_json), encoding="utf-8")
	train = score_source.train_from_history
	attempts = []
	def fail_second(request, *args):
		attempts.append((request.configuration.epochs, request.resume_from))
		if request.configuration.epochs == 4:
			raise RuntimeError("fixture training failure")
		return train(request, *args)
	monkeypatch.setattr(score_source, "train_from_history", fail_second)
	assert cli.main(["--config", str(path), "--epochs", "5", "--simulate-every", "2",
		"--runs-root", str(tmp_path / "runs")]) == 1
	report = json.loads(capsys.readouterr().out)
	assert not report["complete"]
	# The simulator may retry a failed forecast at later buy decisions.
	assert list(dict.fromkeys(epoch for epoch, _ in attempts)) == [2,4,5]
	assert attempts[0][1] is None
	assert all(previous is not None for _, previous in attempts[1:])
	assert not attempts[-1][1].exists()
