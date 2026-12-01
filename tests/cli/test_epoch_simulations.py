from dataclasses import asdict, replace
import json

import pytest
import torch

from stockguidance.training.configuration import DeviceChoice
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
		date_start="2024-07-02", date_end="2024-07-03", datetrials=2, ensemble_size=2,
		output_directory=tmp_path / "plan", plan_only=True))
	assert report["epoch_checkpoints"] == [50,100,125]
	assert report["total_trials"] == 4 and report["total_simulations"] == 24
	service = RunDirectoryService(tmp_path)
	parameter_set = service.children("plan")[0]
	for trial in service.children(parameter_set.run_id):
		if "ensemble_method" in trial.manifest.original_configuration:
			continue
		checkpoints = service.children(trial.run_id)
		assert {child.path.name for child in checkpoints} == {"epoch-50", "epoch-100", "epoch-125"}
		assert sorted(child.manifest.original_configuration["epochs"] for child in checkpoints) == [50,100,125]
		rows = group_rows(load_report(trial.path / "reports" / "group.json"))
		assert [row["epochs"] for row in rows] == [50,100,125]


@pytest.mark.parametrize("device", ["cpu", pytest.param("cuda", marks=pytest.mark.skipif(not torch.cuda.is_available(), reason="CUDA required"))])
def test_resident_simulations_match_uninterrupted_training_without_artifacts(simulation, simulation_json, tmp_path, monkeypatch, capsys, device):
	from stockguidance.simulation import score_source
	train = score_source.train_from_history
	captured = []
	def capture(request, *args):
		assert request.configuration.recency_sampling is True
		assert request.configuration.recency_decay == .95
		result = train(request, *args)
		assert next(result.resident_model.model.parameters()).device.type == device
		def check_device(model, inputs):
			assert inputs[0].device == next(model.parameters()).device
		result.resident_model.model.register_forward_pre_hook(check_device)
		captured.append((request.configuration.seed, request.configuration.epochs,
			id(result.resident_model.model), {key: value.detach().cpu().clone() for key, value in result.resident_model.model.state_dict().items()}))
		return result
	monkeypatch.setattr(score_source, "train_from_history", capture)
	# Avoid collecting repository provenance for every disposable fixture run.
	monkeypatch.setattr(run_service, "_git_identity", lambda *args: {})
	training = asdict(replace(simulation.configuration, device=DeviceChoice(device), learning_rate_gamma=0.9, shuffle=True))
	simulation_json["retraining"] = {"start_date": "2024-07-02", "end_date": "2024-07-02",
		"decision_minutes_before_close": 30, "every_buy_decisions": 1,
		"model": training.pop("model"), "training": training}
	path = tmp_path / "simulation.json"
	path.write_text(json.dumps(simulation_json), encoding="utf-8")
	root = tmp_path / "runs"
	flags = ["--config", str(path), "--epochs", "5", "--runs-root", str(root), "--recency-decay", ".95"]
	assert cli.main([*flags, "--simulate-every", "2", "--ensemble-size", "2"]) == 0
	report = json.loads(capsys.readouterr().out)
	assert report["complete"]
	service = RunDirectoryService(root)
	trials = [c for c in service.children(report["run_id"]) if "ensemble_method" not in c.manifest.original_configuration]
	assert len(trials) == 2
	for offset, trial in enumerate(trials):
		checkpoints = service.children(trial.run_id)
		assert {child.path.name for child in checkpoints} == {"epoch-2", "epoch-4", "epoch-5"}
		assert [child.manifest.original_configuration["epochs"] for child in checkpoints] == [2,4,5]
		for child in checkpoints:
			resolved = child.manifest.resolved_configuration
			assert resolved["training_seed"] == training["seed"] + offset
			assert not list((child.path / "artifacts").iterdir())
			assert not child.manifest.artifacts
			assert child.manifest.results["predictions"] is None
			payload = json.loads((child.path / "reports" / "simulation.json").read_text())
			assert payload["complete"]
			assert payload["replay"]["saved_scores"] is False
			assert payload["training_runs"][0]["result"]["artifact"]["persisted"] is False
			assert payload["training_runs"][0]["result"]["artifact"]["path"] is None
		rows = group_rows(load_report(trial.path / "reports" / "group.json"))
		assert [row["epochs"] for row in rows] == [2,4,5]
	# A separate uninterrupted fit must reach exactly the same final weights.
	assert cli.main(flags) == 0
	capsys.readouterr()
	assert not list(root.rglob("*.sgmodel")) and not list(root.rglob("*.pt"))
	seed = training["seed"]
	segmented = [entry for entry in captured[:6] if entry[0] == seed]
	full = captured[-1]
	assert [entry[1] for entry in segmented] == [2, 4, 5]
	assert len({entry[2] for entry in segmented}) == 1
	assert all(torch.equal(value, segmented[-1][3][name]) for name, value in full[3].items())


def test_failed_resident_stop_does_not_restart_training(simulation, simulation_json, tmp_path, monkeypatch, capsys):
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
		attempts.append((request.configuration.epochs, request.session.completed_epochs, request.session.expected_epoch))
		if request.configuration.epochs == 4:
			raise RuntimeError("fixture training failure")
		return train(request, *args)
	monkeypatch.setattr(score_source, "train_from_history", fail_second)
	assert cli.main(["--config", str(path), "--epochs", "5", "--simulate-every", "2",
		"--runs-root", str(tmp_path / "runs")]) == 1
	report = json.loads(capsys.readouterr().out)
	assert not report["complete"]
	# The simulator may retry a failed forecast at later buy decisions.
	assert list(dict.fromkeys(epoch for epoch, _, _ in attempts)) == [2,4,5]
	assert attempts[0][1:] == (0, 0)
	assert attempts[-1][1:] == (2, 4)
	assert not list((tmp_path / "runs").rglob("*.sgmodel"))
	assert not list((tmp_path / "runs").rglob("*.pt"))
