import os
from pathlib import Path
import subprocess
import sys


def test_artifacts_are_isolated_cleaned_on_success_and_retained_for_each_failure_phase(tmp_path):
	root = Path(__file__).resolve().parents[1]
	project = tmp_path / "child-suite"
	project.mkdir()
	(project / "conftest.py").write_text((root / "tests" / "conftest.py").read_text(), encoding="utf-8")
	(project / "pytest.ini").write_text("[pytest]\ntmp_path_retention_policy = all\n", encoding="utf-8")
	(project / "test_samples.py").write_text('''
from pathlib import Path
import sqlite3
import pytest
from stockguidance.runs import RunDirectoryService, RunConfig, RunOperation

@pytest.fixture(autouse=True)
def artifacts(temporary_test_artifacts, tmp_path, request):
    name = request.node.name
    (Path(__file__).parent / (name + ".path")).write_text(str(tmp_path))
    Path("output").mkdir()
    Path("output/result.txt").write_text("fixture artifact")
    # Exercise Windows cleanup of a SQLite connection in a reference cycle.
    cycle = {"connection": sqlite3.connect("output/fixture.sqlite")}
    cycle["self"] = cycle
    run = RunDirectoryService().create(RunConfig(RunOperation.TRIAL, {}), provenance={})
    assert run.directory.is_relative_to(tmp_path)
    assert Path.cwd() == tmp_path
    if name == "test_setup_error":
        raise RuntimeError("setup failure")
    yield
    if name == "test_teardown_error":
        raise RuntimeError("teardown failure")

def test_success():
    pass

def test_call_error():
    assert False, "call failure"

def test_setup_error():
    pass

def test_teardown_error():
    pass
''', encoding="utf-8")
	environment = dict(os.environ, PYTHONPATH=os.pathsep.join((str(root / "src"), str(root))))
	result = subprocess.run([sys.executable, "-m", "pytest", "-q", "--tb=short", "-p", "no:cacheprovider"],
		cwd=project, env=environment, capture_output=True, text=True, timeout=60)
	assert result.returncode == 1, result.stdout + result.stderr
	assert "Retained test artifacts" in result.stdout
	assert not (project / "runs").exists() and not (project / "output").exists()
	for name in ("test_success", "test_call_error", "test_setup_error", "test_teardown_error"):
		directory = Path((project / f"{name}.path").read_text())
		if name == "test_success":
			assert not directory.exists()
		else:
			assert (directory / "output" / "result.txt").is_file()
			assert list((directory / "runs").glob("*/manifest.json"))
