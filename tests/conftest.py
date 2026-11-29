from __future__ import annotations

import gc
import pathlib
import shutil
import sys
import warnings

import pytest


# Ensure project root is importable for tests that access top-level modules.
ROOT = pathlib.Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
	sys.path.insert(0, str(ROOT))


ARTIFACT_DIRECTORY = pytest.StashKey[pathlib.Path]()
ARTIFACT_ROOT = pytest.StashKey[pathlib.Path]()
ARTIFACT_FAILURE = pytest.StashKey[bool]()


@pytest.fixture(autouse=True)
def temporary_test_artifacts(tmp_path, tmp_path_factory, monkeypatch, request):
	"""Keep default run paths and relative outputs inside this test's sandbox."""
	from stockguidance.runs import service

	request.node.stash[ARTIFACT_DIRECTORY] = tmp_path.resolve()
	request.node.stash[ARTIFACT_ROOT] = tmp_path_factory.getbasetemp().resolve()
	monkeypatch.chdir(tmp_path)
	monkeypatch.setattr(service, "project_root", lambda: tmp_path)


@pytest.hookimpl(wrapper=True, tryfirst=True)
def pytest_runtest_makereport(item, call):
	"""Wait for teardown before deleting; retain files for errors in any phase."""
	report = yield
	if report.failed:
		item.stash[ARTIFACT_FAILURE] = True
	directory = item.stash.get(ARTIFACT_DIRECTORY, None)
	if directory is not None and report.failed:
		report.sections.append(("Retained test artifacts", str(directory)))
	return report


@pytest.hookimpl(wrapper=True, tryfirst=True)
def pytest_runtest_protocol(item, nextitem):
	result = yield
	# At this point pytest has released function arguments and fixture references.
	directory = item.stash.get(ARTIFACT_DIRECTORY, None)
	if directory is not None and not item.stash.get(ARTIFACT_FAILURE, False):
		base = item.stash[ARTIFACT_ROOT]
		if directory == base or not directory.is_relative_to(base):
			raise ValueError("Test artifact directory is outside the pytest temporary root")
		try:
			shutil.rmtree(directory)
		except OSError:
			# SQLite connections in reference cycles can keep Windows files open.
			gc.collect()
			try:
				shutil.rmtree(directory)
			except OSError as error:
				warnings.warn(pytest.PytestWarning(f"Could not remove test artifacts at {directory}: {error}"))
	return result
