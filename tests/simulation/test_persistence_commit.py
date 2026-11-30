from dataclasses import replace
from datetime import datetime, timezone
import json

import pytest

from stockguidance.runs import RunDirectoryService, RunConfig, RunOperation, ReportState, RunStatus
from stockguidance.simulation import persistence as p
from stockguidance.simulation.events import EventKind


def legacy(service, handle, result, identity):
	report = p.simulation_payload(result, schema="stockguidance-simulation-2")
	p.atomic_write(handle.reports_directory / "simulation.json", p.encode_json(report))
	service.register_external(handle.run_id, name="model-0", kind="artifact", sha256=identity, external_reference="saved-or-run-model")
	service.update_sections(handle.run_id, resolved_configuration=p.simulation_settings(result.request,result.score_policy.policy.value), sections=p._sections(result,report))
	if not result.successful:
		service.fail(handle.run_id,stage="simulation",code="required_stage_failure",message="Historical simulation produced a required-stage failure")
	else:
		service.complete(handle.run_id,report_state=ReportState.COMPLETE if result.complete else ReportState.INCOMPLETE,
			incomplete_report=None if result.complete else {"reason":"simulation contains skipped orders, missing fills or stale marks","complete":False})


def make_run(root):
	service = RunDirectoryService(root, clock=lambda:datetime(2026,1,1,tzinfo=timezone.utc))
	handle = service.create(RunConfig(RunOperation.TRIAL,{"password":"fixture-secret"}),run_id="trial",provenance={})
	service.start(handle.run_id)
	return service,handle


def test_performance_reports_keep_portfolio_results_without_duplicating_replay_data(simulation, tmp_path):
	from stockguidance.reporting.documents import load_report
	from stockguidance.reporting.metrics import simulation_summary
	result = simulation.run()
	full_service, full_handle = make_run(tmp_path / "full")
	compact_service, compact_handle = make_run(tmp_path / "compact")
	full = p.persist_simulation_result(full_service, full_handle, result)
	compact = p.persist_simulation_result(compact_service, compact_handle, result, performance_only=True)
	for key in ("equity", "realized_trades", "spy_comparison", "initial_portfolio", "final_portfolio", "complete"):
		assert compact[key] == full[key]
	assert compact["execution_evidence"] == []
	assert all(row["scores"] == [] for row in compact["decisions"])
	assert compact["replay"]["saved_scores"] is False
	full_summary = simulation_summary(load_report(full_handle.reports_directory / "simulation.json"))
	compact_summary = simulation_summary(load_report(compact_handle.reports_directory / "simulation.json"))
	assert replace(full_summary, report=compact_summary.report) == compact_summary
	assert compact_service.read(compact_handle.run_id).results["predictions"] is None
	with pytest.raises(ValueError, match="portfolio results only"):
		p.replay_saved_simulation(compact_service, compact_handle.run_id, result.request,
			simulation.samples.boundary, simulation.calendar)


def test_local_model_integrity_and_missing_artifact_are_atomic(tmp_path):
	service,handle = make_run(tmp_path/"runs")
	model = handle.artifacts_directory/"model.sgmodel"
	model.write_bytes(b"fixture weights")
	current = service.read(handle.run_id)
	kwargs = dict(resolved_configuration={},sections={},external_models=(),successful=True,complete=True)
	with pytest.raises(ValueError,match="existing file"):
		service.finalize_simulation(current,files=(("model","artifacts/missing"),),**kwargs)
	assert service.read(handle.run_id).to_mapping() == current.to_mapping()
	service.finalize_simulation(current,files=(("model","artifacts/model.sgmodel"),),**kwargs)
	service.validate(handle.run_id)
	model.write_bytes(b"corrupted weights")
	with pytest.raises(ValueError,match="changed"):
		service.validate(handle.run_id)


@pytest.mark.parametrize("kind", [None, EventKind.SKIP, EventKind.FAILURE])
def test_identical_saved_data_and_single_commit(simulation,tmp_path,monkeypatch,kind):
	result = simulation.run()
	if kind:
		result = replace(result,events=(*result.events,replace(result.events[0],kind=kind)))
	old,first = make_run(tmp_path/"old")
	new,second = make_run(tmp_path/"new")
	legacy(old,first,result,simulation.reference.artifact_id)
	writes = []
	write = new._write_manifest
	monkeypatch.setattr(new,"_write_manifest",lambda *args:(writes.append(args),write(*args))[-1])
	p.persist_simulation_result(new,second,result,artifact_ids=(simulation.reference.artifact_id,))
	assert len(writes) == 1
	assert old.validate(first.run_id).to_mapping() == new.validate(second.run_id).to_mapping()
	assert (first.reports_directory/"simulation.json").read_bytes() == (second.reports_directory/"simulation.json").read_bytes()
	assert "fixture-secret" not in second.manifest_path.read_text()


@pytest.mark.parametrize("failure",["report","sections","commit","concurrent"])
def test_failed_persistence_retains_evidence_and_can_retry(simulation,tmp_path,monkeypatch,failure):
	service,handle = make_run(tmp_path/"runs")
	result = simulation.run()
	before = handle.manifest_path.read_bytes()
	with monkeypatch.context() as patch:
		def fail(*args,**kwargs):
			raise OSError("password=must-not-be-saved")
		if failure == "report":
			write = p.atomic_write
			patch.setattr(p,"atomic_write",lambda path,data:fail() if path.name=="simulation.json" else write(path,data))
		elif failure == "sections":
			patch.setattr(p,"_sections",fail)
		elif failure == "commit":
			patch.setattr(service,"_write_manifest",fail)
		else:
			finalize = service.finalize_simulation
			def competing(current,**kwargs):
				service.update_sections(handle.run_id,sections={"provenance":{"concurrent":True}})
				return finalize(current,**kwargs)
			patch.setattr(service,"finalize_simulation",competing)
		with pytest.raises((OSError,ValueError)):
			p.persist_simulation_result(service,handle,result,artifact_ids=(simulation.reference.artifact_id,))
	assert service.read(handle.run_id).status is RunStatus.RUNNING
	if failure != "concurrent":
		assert handle.manifest_path.read_bytes() == before
	else:
		assert service.read(handle.run_id).provenance["concurrent"]
	diagnostic = (handle.reports_directory/"persistence-error.json").read_text()
	assert "must-not-be-saved" not in diagnostic
	assert json.loads(diagnostic)["report_available"] == (failure != "report")
	p.persist_simulation_result(service,handle,result,artifact_ids=(simulation.reference.artifact_id,))
	assert service.validate(handle.run_id).status is RunStatus.COMPLETED
	assert not (handle.reports_directory/"persistence-error.json").exists()
