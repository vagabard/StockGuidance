from dataclasses import replace
from stockguidance.simulation.ensemble import simulate_ensemble
from stockguidance.simulation.events import EventKind, SimulationEvent


def test_optional_benchmark_gaps_do_not_block_ensemble_or_graph(simulation, tmp_path):
	from stockguidance.runs import RunConfig, RunOperation, RunDirectoryService
	from stockguidance.simulation.persistence import persist_simulation_result
	from stockguidance.viewers.reports import _epoch_rows
	result = simulation.run()
	result = replace(result, benchmarks=tuple(replace(b, complete=False) for b in result.benchmarks))
	assert result.portfolio_complete and not result.complete
	assert simulate_ensemble((result, result), 'score_sum').portfolio_complete
	service = RunDirectoryService(tmp_path / 'runs')
	parent = service.create(RunConfig(RunOperation.SIMULATION, {}))
	child = service.create(RunConfig(RunOperation.TRIAL, {'epochs': 10, 'checkpoint_index': 1}, parent.run_id))
	service.start(child.run_id)
	persist_simulation_result(service, child, result)
	assert len(_epoch_rows(service, parent.run_id)) == 1
	# A real unfilled trade still excludes the portfolio.
	event = SimulationEvent(EventKind.UNFILLED_BUY, result.events[0].at, result.events[0].session, 'Missing quote')
	incomplete = replace(result, events=(*result.events, event))
	assert not incomplete.portfolio_complete
	second = service.create(RunConfig(RunOperation.TRIAL, {'epochs': 20, 'checkpoint_index': 2}, parent.run_id))
	service.start(second.run_id)
	persist_simulation_result(service, second, incomplete)
	assert len(_epoch_rows(service, parent.run_id)) == 1
	assert len(_epoch_rows(service, parent.run_id, include_partial=True)) == 2


def test_ensemble_epoch_chart_keeps_method_separate(simulation, tmp_path):
	from stockguidance.runs import RunConfig, RunOperation, RunDirectoryService
	from stockguidance.simulation.persistence import persist_simulation_result
	from stockguidance.viewers.reports import _epoch_rows
	service = RunDirectoryService(tmp_path / 'runs')
	parent = service.create(RunConfig(RunOperation.SIMULATION, {}))
	for method in ('score_sum', 'rank_sum'):
		child = service.create(RunConfig(RunOperation.TRIAL, {'epochs': 10, 'ensemble_method': method}, parent.run_id))
		service.start(child.run_id)
		persist_simulation_result(service, child, simulation.run())
	rows = _epoch_rows(service, parent.run_id)
	assert len(rows) == 2
	assert len({row['Parameter group'] for row in rows}) == 2
	assert {row['Parameters']['ensemble_method'] for row in rows} == {'score_sum', 'rank_sum'}


def test_saved_legacy_metadata_recovery_preserves_evidence_and_status(simulation, tmp_path):
	import runpy
	from pathlib import Path
	from stockguidance.runs import RunConfig, RunOperation, RunDirectoryService
	from stockguidance.runs.groups import save_group
	from stockguidance.simulation.persistence import persist_simulation_result
	from stockguidance.viewers.reports import _epoch_rows
	recover = runpy.run_path(str(Path(__file__).resolve().parents[2] / 'tools/recover_portfolio_chart_metadata.py'))['recover']
	service = RunDirectoryService(tmp_path / 'runs')
	parent = service.create(RunConfig(RunOperation.SIMULATION, {}))
	service.start(parent.run_id)
	child = service.create(RunConfig(RunOperation.TRIAL, {'epochs': 10, 'checkpoint_index': 1}, parent.run_id))
	service.start(child.run_id)
	result = simulation.run()
	result = replace(result, benchmarks=tuple(replace(b, complete=False) for b in result.benchmarks))
	persist_simulation_result(service, child, result)
	manifest = service.read(child.run_id)
	metrics = dict(manifest.results['metrics'])
	metrics.pop('portfolio_complete')
	service._replace(child.run_id, replace(manifest, results=dict(manifest.results, metrics=metrics)), expected=manifest)
	save_group(service, parent, finalize=True)
	report_before = (child.reports_directory / 'simulation.json').read_bytes()
	assert not _epoch_rows(service, parent.run_id)
	assert recover(service.runs_root, parent.run_id, True) == {'portfolios_complete': 1}
	assert len(_epoch_rows(service, parent.run_id)) == 1
	assert service.read(child.run_id).status == manifest.status
	assert (child.reports_directory / 'simulation.json').read_bytes() == report_before
	assert (child.directory / 'manifest.before-portfolio-recovery.json.bak').exists()


def test_member_unfilled_exit_does_not_prevent_ensemble_predictions(simulation):
	from datetime import date
	# A real missing execution quote makes the member retain a position and
	# skip a subsequent order, while still generating that day's forecast.
	simulation.prices.missing.add((simulation.calendar.session(date(2024, 7, 8)), 17))
	member = simulation.run()
	assert member.successful and not member.portfolio_complete
	assert any(event.kind is EventKind.UNFILLED_EXIT for event in member.events)
	for method in ('score_sum', 'rank_sum'):
		result = simulate_ensemble((member, member), method)
		assert result.successful
		assert len(result.forecasts) == len(member.forecasts)
		assert not result.portfolio_complete  # Its own execution gaps remain visible.


def test_member_unfilled_buy_does_not_prevent_ensemble_predictions(simulation):
	member = simulation.run()
	event = SimulationEvent(EventKind.UNFILLED_BUY, member.events[0].at, member.events[0].session, 'Missing entry quote')
	member = replace(member, events=(*member.events, event))
	assert not member.portfolio_complete
	assert simulate_ensemble((member, member), 'score_sum').successful



def test_missing_forecasts_skip_only_affected_decisions(simulation):
	member = simulation.run()
	partial = replace(member, forecasts=member.forecasts[1:])
	result = simulate_ensemble((partial, partial), 'score_sum')
	assert result.successful
	assert len(result.forecasts) == len(member.forecasts) - 1
	assert any(event.kind is EventKind.SKIP for event in result.events)
	assert len(result.valuations) == len(member.valuations)


def test_failed_member_stage_does_not_discard_usable_forecasts(simulation):
	member = simulation.run()
	event = SimulationEvent(EventKind.FAILURE, member.events[0].at, member.events[0].session, 'Training failed')
	failed = replace(member, events=(*member.events, event), forecasts=())
	result = simulate_ensemble((failed, member), 'score_sum')
	assert result.successful
	assert len(result.forecasts) == len(member.forecasts)
	assert all(f.resolution_metadata['contributing_members'] == 1 for f in result.forecasts)


def test_partial_ticker_scores_use_common_universe(simulation):
	member = simulation.run()
	first = member.forecasts[0]
	kept = first.prediction.scores[:1]
	partial_forecast = replace(first, prediction=replace(first.prediction, scores=kept))
	partial = replace(member, forecasts=(partial_forecast, *member.forecasts[1:]))
	for method in ('score_sum', 'rank_sum'):
		result = simulate_ensemble((member, partial), method)
		assert result.successful
		assert result.forecasts[0].prediction.scores[0].ticker_id == kept[0].ticker_id
		assert len(result.forecasts[0].prediction.scores) == 1
		assert result.forecasts[0].resolution_metadata['excluded_ticker_ids']


def test_missing_liquidity_skips_ticker_without_failing_decision(simulation):
	from stockguidance.recommendations.eligibility import EligibilityState
	member = simulation.run()
	first = member.forecasts[0]
	assessments = tuple(replace(item, state=EligibilityState.UNAVAILABLE, observation=None)
		for item in first.prediction.eligibility)
	partial = replace(member, forecasts=(replace(first, prediction=replace(first.prediction,
		eligibility=assessments)), *member.forecasts[1:]))
	result = simulate_ensemble((member, partial), 'score_sum')
	assert result.successful
	assert len(result.forecasts) == len(member.forecasts) - 1
	assert result.data_preparation['ensemble_coverage']['skipped_sessions']


def test_partial_execution_evidence_is_pooled_and_gaps_remain_explicit(simulation):
	member = simulation.run()
	no_quotes = replace(member, execution_frames=())
	pooled = simulate_ensemble((no_quotes, member), 'score_sum')
	assert pooled.successful
	assert pooled.valuations[-1].total_equity == member.valuations[-1].total_equity
	missing = simulate_ensemble((no_quotes, no_quotes), 'score_sum')
	assert missing.successful
	assert any(event.kind is EventKind.UNFILLED_BUY for event in missing.events)
	assert not missing.portfolio_complete
	assert all(not frame.quotes and frame.issues for frame in missing.execution_frames)


def test_unavailable_entire_member_is_reported_in_coverage(simulation):
	member = simulation.run()
	result = simulate_ensemble((member,), 'rank_sum', expected_size=3)
	assert result.successful
	assert result.data_preparation['ensemble_coverage']['available_members'] == 1
	assert all(f.resolution_metadata['unavailable_members'] == 2 for f in result.forecasts)


def test_conflicting_observed_quotes_are_still_rejected(simulation):
	import pytest
	from decimal import Decimal
	member = simulation.run()
	frame = member.execution_frames[0]
	quote = replace(frame.quotes[0], price=frame.quotes[0].price + Decimal('1'))
	conflict = replace(member, execution_frames=(replace(frame, quotes=(quote, *frame.quotes[1:])), *member.execution_frames[1:]))
	with pytest.raises(ValueError, match='conflicting execution quotes'):
		simulate_ensemble((member, conflict), 'score_sum')


def test_failed_checkpoint_does_not_discard_other_members_or_shift_epochs(simulation, simulation_json, tmp_path, monkeypatch, capsys):
	import json
	from dataclasses import asdict
	from stockguidance.cli import simulate as cli
	from stockguidance.workflows import simulation_runtime
	from stockguidance.runs import RunDirectoryService
	training = asdict(simulation.configuration)
	simulation_json['retraining'] = {'start_date': '2024-07-02', 'end_date': '2024-07-02',
		'decision_minutes_before_close': 30, 'every_buy_decisions': 1,
		'model': training.pop('model'), 'training': training}
	path = tmp_path / 'simulation.json'
	path.write_text(json.dumps(simulation_json))
	baseline = simulation.run()
	def assemble(configuration, options):
		if configuration.retraining.configuration.seed == training['seed'] + 1 and options.epochs == 1:
			raise ValueError('Member checkpoint unavailable')
		return baseline
	monkeypatch.setattr(simulation_runtime, '_assemble_and_simulate', assemble)
	root = tmp_path / 'runs'
	assert cli.main(['--config', str(path), '--ensemble-size', '2', '--epochs', '2',
		'--simulate-every', '1', '--runs-root', str(root)]) == 1  # Actual member failure remains visible.
	report = json.loads(capsys.readouterr().out)
	service = RunDirectoryService(root)
	ensembles = [child for child in service.children(report['run_id']) if 'ensemble_method' in child.manifest.original_configuration]
	assert len(ensembles) == 4
	for child in ensembles:
		payload = json.loads((child.path / 'reports/simulation.json').read_text())
		assert payload['successful']
		expected_count = child.manifest.original_configuration['epochs']
		assert all(decision['resolution']['contributing_members'] == expected_count for decision in payload['decisions'])
