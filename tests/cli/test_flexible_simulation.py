from datetime import date, datetime, timedelta, timezone
import json
from pathlib import Path
from types import SimpleNamespace

import pytest

from stockguidance.cli import simulate as cli
from stockguidance.config.source import SourceConfig
from stockguidance.recommendations.jobs import RetrainingConfiguration
from stockguidance.workflows import flexible_simulation as flexible


@pytest.mark.parametrize("start_flags", [[], ["--simulation-start-date", "2024-07-04"]])
def test_fixed_cli_reads_model_identity_and_preserves_ticker_order(simulation, simulation_json, tmp_path, monkeypatch, capsys, start_flags):
	source = SourceConfig(simulation.request.source, Path(simulation_json["data_root"]), Path(simulation_json["database_config"]))
	monkeypatch.setattr(flexible, "source_from_database", lambda *args: (source, None))
	assert cli.main(["--artifact", str(simulation.reference.path), *start_flags,
		"--simulation-period", "5d", "--runs-root", str(tmp_path / "saved"), "--top-k", "1"]) == 0
	report = json.loads(capsys.readouterr().out)
	assert report["model_policy"] == "fixed"
	assert not report["training_runs"]
	assert [row["session"] for row in report["equity"]] == [f"2024-07-{day:02}" for day in (5, 8, 9, 10, 11)]
	assert report["features"]["ticker_ids"] == [17, 3]
	assert list((tmp_path / "saved").glob("simulation-*/trial1/reports/simulation.json"))


def test_train_once_cli_reuses_recommendation_selection_and_fits_once(simulation, simulation_json, tmp_path, monkeypatch, capsys):
	source = SourceConfig(simulation.request.source, Path(simulation_json["data_root"]), Path(simulation_json["database_config"]))
	seen = []
	def resolve(setup, options, **coverage):
		seen.append(setup)
		assert coverage == {"simulation_horizon": 5, "simulation_start": None}
		assert setup.selection.ticker_ids is None and setup.selection.tickers is None
		return SimpleNamespace(source=source, features=simulation.request.features, target=simulation.request.target,
			retraining=RetrainingConfiguration(date(2024, 7, 2), date(2024, 7, 2), timedelta(minutes=30), simulation.configuration),
			entry_date=date(2024, 7, 5), end=date(2024, 7, 3), publication=simulation.samples.publication,
			eligibility=simulation.request.eligibility), options
	monkeypatch.setattr(flexible, "resolve_setup", resolve)
	assert cli.main(["--start-date", "2024-07-01", "--end-date", "2024-07-04", "--simulation-period", "5d",
		"--runs-root", str(tmp_path / "saved"), "--top-k", "1"]) == 0
	report = json.loads(capsys.readouterr().out)
	assert len(seen) == 1
	assert report["model_policy"] == "train_then_simulate"
	assert len(report["training_runs"]) == 1
	assert len(report["equity"]) == 5
	assert len(list((tmp_path / "saved").glob("simulation-*/trial1/artifacts/pre-evaluation.sgmodel"))) == 1


@pytest.mark.parametrize("period", ["0d", "-5d", "1w", "2.5d", "five", "0"])
def test_bad_session_period_rejected_before_database_access(period):
	with pytest.raises(SystemExit) as error:
		cli.parse_args(["--start-date", "2024-01-01", "--simulation-period", period])
	assert error.value.code == 2


def test_relative_training_dates_and_default_policy():
	args = cli.parse_args(["--start-date", "-1y", "--end-date", "2024-07-04", "--simulation-period", "10d"])
	assert args.start_date == "-1y" and args.simulation_period == 10
	assert args.model_policy == "train_then_simulate"


@pytest.mark.parametrize("flags", [["--tickers", "AAPL"], ["--trim-dollar-volume-percent", "10"], ["--end-date", "2024-07-01"]])
def test_fixed_model_rejects_universe_changes_and_ambiguous_end(simulation, monkeypatch, capsys, flags):
	monkeypatch.setattr(flexible, "source_from_database", lambda *args: (SimpleNamespace(identity=simulation.request.source, calendar_id="XNYS"), None))
	assert cli.main(["--artifact", str(simulation.reference.path), "--simulation-start-date", "2024-07-05", *flags]) == 2
	assert json.loads(capsys.readouterr().out)["stage"] == "request"


def test_model_cannot_simulate_its_training_period(simulation, monkeypatch, capsys):
	monkeypatch.setattr(flexible, "source_from_database", lambda *args: (SimpleNamespace(identity=simulation.request.source, calendar_id="XNYS"), None))
	assert cli.main(["--artifact", str(simulation.reference.path), "--simulation-start-date", "2024-07-03"]) == 2
	assert "trained before" in json.loads(capsys.readouterr().out)["message"]


def test_future_simulation_period_rejected(simulation, monkeypatch, capsys):
	monkeypatch.setattr(flexible, "source_from_database", lambda *args: (SimpleNamespace(identity=simulation.request.source, calendar_id="XNYS"), None))
	monkeypatch.setattr(flexible, "SystemClock", lambda: SimpleNamespace(now=lambda: datetime(2024, 7, 5, 22, tzinfo=timezone.utc)))
	assert cli.main(["--artifact", str(simulation.reference.path), "--simulation-start-date", "2024-07-04", "--simulation-period", "5d"]) == 2
	assert "unfinished trading sessions" in json.loads(capsys.readouterr().out)["message"]
