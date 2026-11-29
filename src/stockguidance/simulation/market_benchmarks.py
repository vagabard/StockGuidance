"""Independent SPY portfolios using the simulation's ledger and execution rules."""

from dataclasses import dataclass, replace
from decimal import Decimal
from typing import TYPE_CHECKING

from stockguidance.calendar.decisions import DecisionTiming
from stockguidance.calendar.protocols import SessionCalendar
from stockguidance.market_data.closes import CloseIssue, PriceState
from stockguidance.portfolio.ledger import release_proceeds
from stockguidance.portfolio.planning import plan_orders
from stockguidance.portfolio.policy import AllocationPolicy, AllocationSpec
from stockguidance.portfolio.state import initial_portfolio
from stockguidance.portfolio.valuation import PortfolioValue, value_portfolio
from stockguidance.recommendations.result import RankedTicker
from stockguidance.simulation.execution import fill_orders, sell_positions
from stockguidance.simulation.prices import ExecutionFrame
from stockguidance.targets.specification import TargetSpec

if TYPE_CHECKING:
	from stockguidance.simulation.result import SimulationResult


@dataclass(frozen=True)
class SpyPrices:
	ticker_id: int | None = None
	frames: tuple[ExecutionFrame, ...] = ()
	reason: str | None = None


@dataclass(frozen=True)
class SpyComparison:
	prices: SpyPrices
	complete: bool
	reason: str | None
	missing_sessions: tuple[str, ...]
	buy_and_hold: tuple[PortfolioValue, ...] = ()
	same_schedule: tuple[PortfolioValue, ...] = ()


def inferred_spy_prices(result: "SimulationResult") -> SpyPrices:
	ids = {row.ticker_id for forecast in result.forecasts for row in forecast.prediction.scores if row.symbol == "SPY"}
	if len(ids) != 1:
		return SpyPrices(reason="SPY identity and prices were not supplied by the execution source")
	ticker_id, = ids
	frames = []
	for frame in result.execution_frames:
		quotes = tuple(quote for quote in frame.quotes if quote.ticker_id == ticker_id)
		issues = tuple(issue for issue in frame.issues if issue.ticker_id == ticker_id)
		if not quotes and not issues:
			issues = (CloseIssue(ticker_id, frame.session, PriceState.MISSING, "SPY is outside this execution frame"),)
		frames.append(ExecutionFrame(frame.source, frame.session, (ticker_id,), quotes, issues))
	return SpyPrices(ticker_id, tuple(frames))


def compare_spy(result: "SimulationResult", calendar: SessionCalendar, prices: SpyPrices | None = None) -> SpyComparison:
	prices = inferred_spy_prices(result) if prices is None else prices
	request = result.request
	sessions = calendar.sessions(request.start, request.end)
	by_session = {frame.session: frame for frame in prices.frames}
	missing = tuple(str(session.session_date) for session in sessions if session not in by_session
		or not any(quote.ticker_id == prices.ticker_id for quote in by_session[session].quotes))
	if prices.reason or prices.ticker_id is None or missing:
		return SpyComparison(prices, False, prices.reason or "SPY closing prices are missing for one or more simulation sessions", missing)
	if len(by_session) != len(prices.frames) or any(frame.source != request.source or frame.ticker_ids != (prices.ticker_id,) for frame in prices.frames):
		raise ValueError("SPY evidence must match the simulation source and contain unique, single-ticker frames")
	first_timing = DecisionTiming(calendar.shift(sessions[0], -1), sessions[0], calendar.shift(sessions[0], 1), sessions[0].closes_at - request.decision_lead)
	hold_allocation = AllocationSpec(AllocationPolicy.ALTERNATE_SESSIONS, sessions[0])
	held = initial_portfolio(hold_allocation, request.initial_capital, first_timing.previous_session.closes_at)
	scheduled = initial_portfolio(request.allocation, request.initial_capital, first_timing.previous_session.closes_at)
	ranking = (RankedTicker(prices.ticker_id, 0.0, "SPY"),)
	held_values, scheduled_values = [], []
	for index, session in enumerate(sessions):
		frame = by_session[session]
		timing = DecisionTiming(calendar.shift(session, -1), session, calendar.shift(session, 1), session.closes_at - request.decision_lead)
		if index == 0:
			plan = plan_orders(held, hold_allocation, timing, ranking, request.execution)
			held, _ = fill_orders(held, plan, frame)
		scheduled = release_proceeds(scheduled, session, session.opens_at)
		scheduled = replace(scheduled, as_of=timing.decision_cutoff)
		plan = plan_orders(scheduled, request.allocation, timing, ranking, request.execution)
		scheduled, _, _ = sell_positions(scheduled, frame, calendar, request.execution, TargetSpec())
		scheduled, _ = fill_orders(scheduled, plan, frame)
		quotes = {quote.ticker_id: quote for quote in frame.quotes}
		held_values.append(value_portfolio(held, session, quotes))
		scheduled_values.append(value_portfolio(scheduled, session, quotes))
	return SpyComparison(prices, True, None, (), tuple(held_values), tuple(scheduled_values))


def benchmark_metrics(values: tuple[PortfolioValue, ...], capital: Decimal) -> dict[str, str]:
	peak, drawdown = capital, Decimal(0)
	for value in values:
		peak = max(peak, value.total_equity)
		drawdown = max(drawdown, (peak - value.total_equity) / peak)
	return {"final_equity": str(values[-1].total_equity), "total_return": str(values[-1].total_equity / capital - 1),
		"maximum_drawdown": str(drawdown)}
