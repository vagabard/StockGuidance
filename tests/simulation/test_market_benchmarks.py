from dataclasses import replace
from decimal import Decimal
import json
from types import SimpleNamespace

import pytest

from stockguidance.market_data.closes import CloseIssue, PriceState
from stockguidance.portfolio.marks import ClosingMark
from stockguidance.portfolio.policy import AllocationPolicy
from stockguidance.portfolio.precision import ExecutionPolicy
from stockguidance.reporting.documents import load_report
from stockguidance.reporting.market_benchmarks import spy_equity_overlay
from stockguidance.reporting.metrics import simulation_summary
from stockguidance.reporting.simulation import simulation_payload
from stockguidance.runs import RunConfig, RunDirectoryService, RunOperation
from stockguidance.runs.groups import save_group
from stockguidance.simulation.engine import simulate
from stockguidance.simulation.market_benchmarks import SpyPrices
from stockguidance.simulation.persistence import persist_simulation_result, replay_saved_simulation
from stockguidance.simulation.prices import ExecutionFrame
from stockguidance.simulation.score_source import FixedModelScores
from stockguidance.viewers import reports


def spy_prices(simulation, values=(100,110,120,90,150)):
	return SpyPrices(99, tuple(ExecutionFrame(simulation.request.source, session, (99,),
		(ClosingMark(99,session,Decimal(value),f"spy-{index}"),))
		for index,(session,value) in enumerate(zip(simulation.calendar.sessions(simulation.request.start,simulation.request.end),values,strict=True))))


def run(simulation, request=None, spy=None):
	return simulate(request or simulation.request, simulation.samples.boundary, simulation.calendar,
		FixedModelScores(simulation.reference, simulation.signals), simulation.prices,
		spy_prices=spy_prices(simulation) if spy is None else spy)


def test_spy_price_returns_drawdown_and_final_entry_are_marked_without_forced_sale(simulation):
	result = run(simulation)
	spy = simulation_payload(result)["spy_comparison"]
	assert spy["complete"] and spy["ticker_id"] == 99
	assert spy["buy_and_hold"]["final_equity"] == "1500.00"
	assert Decimal(spy["buy_and_hold"]["total_return"]) == Decimal("0.50")
	assert spy["buy_and_hold"]["maximum_drawdown"] == "0.25"
	assert spy["same_schedule"]["final_equity"] == "824.99"
	assert spy["same_schedule"]["total_return"] == "-0.17501"
	assert spy["same_schedule"]["strategy_excess_return"] == "0.17501"
	assert spy["same_schedule"]["equity"][-1]["total_equity"] == spy["same_schedule"]["equity"][-2]["total_equity"]
	assert len(spy["execution_evidence"]) == 5


@pytest.mark.parametrize("policy", list(AllocationPolicy))
@pytest.mark.parametrize("fee", ["0.00", "1.00"])
@pytest.mark.parametrize("earlier_anchor", [False,True])
def test_same_schedule_uses_identical_ledger_fees_rounding_and_anchor_as_strategy(simulation,policy,fee,earlier_anchor):
	spy = spy_prices(simulation)
	for frame in spy.frames:
		simulation.prices.prices[frame.session,17] = frame.quotes[0].price
	anchor = simulation.calendar.shift(simulation.request.allocation.anchor_session,-1) if earlier_anchor else simulation.request.allocation.anchor_session
	request = replace(simulation.request,allocation=replace(simulation.request.allocation,policy=policy,anchor_session=anchor),execution=ExecutionPolicy(Decimal(fee)))
	result = run(simulation, request, spy)
	assert result.successful and result.complete and result.spy_comparison.complete
	assert [v.total_equity for v in result.spy_comparison.same_schedule] == [v.total_equity for v in result.valuations]
	assert result.spy_comparison.buy_and_hold[-1].total_equity == (Decimal("1500.00") if fee=="0.00" else Decimal("1498.50"))


def test_missing_spy_close_is_unavailable_without_changing_strategy_status(simulation):
	prices = spy_prices(simulation)
	missing = prices.frames[2]
	frames = prices.frames[:2] + (replace(missing, quotes=(),issues=(CloseIssue(99,missing.session,PriceState.MISSING,"missing SPY"),)),) + prices.frames[3:]
	result = run(simulation,spy=replace(prices,frames=frames))
	assert result.successful and result.complete
	spy = simulation_payload(result)["spy_comparison"]
	assert not spy["complete"] and spy["missing_sessions"] == [str(missing.session.session_date)]
	assert spy["buy_and_hold"] is None and spy["same_schedule"] is None


def test_incomplete_strategy_has_no_claimed_excess_return(simulation):
	for ticker in simulation.request.features.ticker_ids:
		simulation.prices.missing.add((simulation.calendar.session(simulation.request.start), ticker))
	result = run(simulation)
	assert not result.complete
	spy = simulation_payload(result)["spy_comparison"]
	assert spy["complete"] and spy["buy_and_hold"]["strategy_excess_return"] is None


def test_group_spy_averages_use_paired_complete_trials_only(simulation,tmp_path):
	service = RunDirectoryService(tmp_path / "runs")
	parent = service.create(RunConfig(RunOperation.SIMULATION,{}))
	service.start(parent.run_id)
	for index in range(3):
		trial = service.create(RunConfig(RunOperation.TRIAL,{},parent.run_id),run_id=f"trial{index+1}")
		service.start(trial.run_id)
		prices = SpyPrices(reason="SPY unavailable") if index == 2 else spy_prices(simulation)
		persist_simulation_result(service,trial,run(simulation,spy=prices))
	report = save_group(service,parent,finalize=True)
	assert report["complete"] and report["completed_returns"] == 3
	spy = report["spy_comparison"]
	assert spy["paired_trials"] == 2 and spy["excluded_trials"] == 1
	assert Decimal(spy["mean_buy_and_hold_return"]) == Decimal("0.5")
	assert Decimal(spy["mean_strategy_return"]) == 0
	assert Decimal(spy["mean_same_schedule_excess_return"]) == Decimal("0.17501")
	assert spy["beats_buy_and_hold"] == 0 and spy["beats_same_schedule"] == 2


def test_saved_spy_evidence_replays_outside_model_universe_and_gui_charts_it(simulation,tmp_path,monkeypatch):
	service = RunDirectoryService(tmp_path / "runs")
	parent = service.create(RunConfig(RunOperation.SIMULATION,{}))
	trial = service.create(RunConfig(RunOperation.TRIAL,{},parent.run_id),run_id="trial1")
	service.start(trial.run_id)
	result = run(simulation)
	persist_simulation_result(service,trial,result)
	document = load_report(trial.reports_directory / "simulation.json")
	summary = simulation_summary(document)
	assert summary.spy_complete and summary.spy_buy_and_hold_return == Decimal("0.50")
	assert summary.spy_same_schedule_excess_return == Decimal("0.17501")
	replayed = replay_saved_simulation(service,trial.run_id,result.request,simulation.samples.boundary,simulation.calendar)
	assert replayed.spy_comparison == result.spy_comparison
	assert 99 not in result.request.features.ticker_ids
	tables,charts = [],[]
	ui = SimpleNamespace(dataframe=tables.append,line_chart=lambda values,**kw:charts.append((values,kw)),write=lambda value:None)
	reports._show_performance(ui,document)
	assert tables[0][1]["portfolio"] == "SPY buy-and-hold"
	assert charts[0][1]["y"] == ["Strategy","SPY buy-and-hold","SPY same schedule"]
	assert charts[0][0] == spy_equity_overlay(document.payload)


@pytest.mark.parametrize("change", ["capital","source","return"])
def test_saved_report_rejects_incompatible_spy_economics(simulation,tmp_path,change):
	payload = simulation_payload(run(simulation))
	spy = payload["spy_comparison"]
	if change == "capital": spy["initial_capital"] = "2000.00"
	elif change == "source": spy["source"]["universe"] = "different"
	else: spy["buy_and_hold"]["total_return"] = "NaN"
	path = tmp_path / "invalid.json"
	path.write_text(json.dumps(payload,default=str),encoding="utf-8")
	with pytest.raises((ValueError,ArithmeticError)):
		load_report(path)
