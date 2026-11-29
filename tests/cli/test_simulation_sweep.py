from dataclasses import replace
from datetime import date, datetime, timezone
import json
from pathlib import Path
from types import SimpleNamespace

import pytest

from stockguidance.calendar.exchange import ExchangeCalendar
from stockguidance.cli import simulate_sweep as cli
from stockguidance.workflows import simulation_sweep as sweep
from stockguidance.workflows.flexible_simulation import SimulationSetup


NOW = datetime(2026, 11, 29, 12, tzinfo=timezone.utc)


def dates(path, **overrides):
	settings = dict(start="2024-01-01", end="2024-12-31", trials=5, seed=17, horizon=5, calendar_id="XNYS", now=NOW)
	return sweep.trial_dates(path, **{**settings, **overrides})


def test_dates_are_uniform_without_replacement_and_reused(tmp_path, monkeypatch):
	path = tmp_path / "dates.json"
	calendar = ExchangeCalendar("XNYS", date(2024, 1, 1), date(2025, 2, 1))
	pool = [s.session_date.isoformat() for s in calendar.sessions(date(2024, 1, 1), date(2024, 12, 31))]
	seen = []
	def sample(self, candidates, count):
		seen.append(list(candidates))
		assert count == 5
		return candidates[:5]
	monkeypatch.setattr(sweep.random.Random, "sample", sample)
	first = dates(path)
	assert seen == [pool]
	assert len(first["end_dates"]) == len(set(first["end_dates"])) == 5
	before = path.read_bytes()
	assert dates(path, start=None, end=None, trials=None, seed=None, horizon=10) == first
	assert len(seen) == 1 and path.read_bytes() == before


def test_dates_exclude_holidays_and_reserve_completed_simulation(tmp_path):
	clock = datetime(2024, 7, 10, 22, tzinfo=timezone.utc)
	payload = dates(tmp_path / "dates.json", start="2024-07-01", end="2024-07-10", horizon=2, trials=5, now=clock)
	assert payload["end_dates"] == ["2024-07-01", "2024-07-02", "2024-07-03", "2024-07-05", "2024-07-08"]
	with pytest.raises(ValueError, match="completed simulation"):
		dates(tmp_path / "short.json", start="2024-07-01", end="2024-07-10", horizon=2, trials=6, now=clock)


@pytest.mark.parametrize("change", [{"trials": 4}, {"seed": 9}, {"start": "2023-01-01"}, {"calendar_id": "XNAS"}])
def test_saved_sample_cannot_be_changed_by_new_arguments(tmp_path, change):
	path = tmp_path / "dates.json"
	dates(path)
	before = path.read_bytes()
	with pytest.raises(ValueError):
		dates(path, **change)
	assert path.read_bytes() == before


def test_modified_date_file_is_rejected(tmp_path):
	path = tmp_path / "dates.json"
	payload = dates(path)
	payload["end_dates"][0] = "2024-07-04"
	path.write_text(json.dumps(payload), encoding="utf-8")
	with pytest.raises(ValueError, match="changed"):
		dates(path)


def test_plan_pairs_five_dates_across_three_ranges_and_architectures(tmp_path, monkeypatch):
	monkeypatch.setattr(sweep, "resolve_simulation", lambda *args: pytest.fail("Planning must not read the database"))
	options = sweep.SweepOptions(tmp_path / "dates.json", ("183d", "1y", "2y"),
		hidden_layers=((64,64), (128,128,64), (128,256)), date_start="2024-01-01", date_end="2024-12-31",
		trials=5, seed=3, output_directory=tmp_path / "first", plan_only=True)
	plan = sweep.run_sweep(options)
	assert plan["total_trials"] == 45
	end_dates = json.loads(options.dates_file.read_text())["end_dates"]
	for duration in options.training_ranges:
		for widths in options.hidden_layers:
			cells = [c for c in plan["trials"] if c["training_range"] == duration and tuple(c["hidden_layers"]) == widths]
			assert [c["training_end"] for c in cells] == end_dates
	assert (tmp_path / "first" / "summary.csv").is_file()
	second = sweep.run_sweep(replace(options, output_directory=tmp_path / "second", hidden_layers=((32,32),), date_start=None, date_end=None))
	assert second["total_trials"] == 15 and second["dates_id"] == plan["dates_id"]


def test_failed_trial_is_recorded_without_resampling_or_stopping_the_matrix(simulation, tmp_path, monkeypatch):
	seen = []
	result = simulation.run()
	def resolve(settings):
		seen.append(settings)
		assert (tmp_path / "dates.json").exists()
		if len(seen) == 1:
			raise RuntimeError("secret-connection-detail")
		return SimpleNamespace(source=SimpleNamespace(calendar_id="XNYS"), start=result.request.start, end=result.request.end), object()
	monkeypatch.setattr(sweep, "resolve_simulation", resolve)
	monkeypatch.setattr(sweep, "assemble_and_simulate", lambda *args: result)
	options = sweep.SweepOptions(tmp_path / "dates.json", ("183d", "1y", "2y"), trials=5,
		date_start="2024-01-01", date_end="2024-12-31", output_directory=tmp_path / "out")
	plan = sweep.run_sweep(options)
	assert len(seen) == 15 and len({s.artifacts_directory for s in seen}) == 15
	assert len({s.runs_root for s in seen}) == 15
	assert plan["counts"] == {"failed": 1, "complete": 14, "incomplete": 0}
	assert not plan["complete"]
	assert "secret" not in (tmp_path / "out" / "summary.json").read_text()
	assert (tmp_path / "out" / plan["trials"][0]["id"] / "failure.json").is_file()
	assert len(list((tmp_path / "out").glob("*/simulation.json"))) == 14
	with pytest.raises(ValueError, match="not empty"):
		sweep.run_sweep(options)


def test_range_units_and_leap_year_start_dates(tmp_path):
	options = sweep.SweepOptions(tmp_path / "dates.json", ("183d", "1y", "2y"), date_start="2024-02-29", date_end="2024-02-29", trials=1,
		output_directory=tmp_path / "out", plan_only=True)
	plan = sweep.run_sweep(options)
	assert [c["training_start"] for c in plan["trials"]] == ["2023-08-30", "2023-02-28", "2022-02-28"]


def test_cli_plan_only_supports_relative_date_window(tmp_path, capsys):
	assert cli.main(["--dates-file", str(tmp_path / "dates.json"), "--training-ranges", "183d", "1y", "2y",
		"--date-start", "-3y", "--date-end", "2024-12-31", "--trials", "5", "--hidden-layers", "128,256",
		"--simulation-period", "5d", "--plan-only", "--output-directory", str(tmp_path / "plan")]) == 0
	assert json.loads(capsys.readouterr().out)["total_trials"] == 15


@pytest.mark.parametrize("flags", [["--training-ranges", "0d"], ["--training-ranges", "1m"], ["--training-ranges", "1y", "--trials", "0"],
	["--training-ranges", "1y", "--hidden-layers", "128,0"], ["--training-ranges", "1y", "--simulation-period", "0d"]])
def test_invalid_cli_inputs_fail_before_planning(flags):
	with pytest.raises(SystemExit) as error:
		cli.parse_args(["--dates-file", "dates.json", *flags])
	assert error.value.code == 2
