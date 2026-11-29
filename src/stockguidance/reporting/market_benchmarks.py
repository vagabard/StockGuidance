"""Database-free SPY summaries and equity overlays from saved report evidence."""

from decimal import Decimal

from stockguidance.market_data.identity import mapping
from stockguidance.portfolio.serialization import decimal_text


def spy_metrics(fields: dict[str, object]) -> dict[str, object]:
	value = fields.get("spy_comparison")
	spy = mapping(value) if isinstance(value, dict) else {}
	result: dict[str, object] = {"spy_complete": spy.get("complete") is True}
	for name in ("buy_and_hold", "same_schedule"):
		portfolio = spy.get(name)
		portfolio = mapping(portfolio) if isinstance(portfolio, dict) and result["spy_complete"] else {}
		result[f"spy_{name}_return"] = None if portfolio.get("total_return") is None else decimal_text(portfolio["total_return"])
		result[f"spy_{name}_excess_return"] = None if portfolio.get("strategy_excess_return") is None else decimal_text(portfolio["strategy_excess_return"])
	return result


def spy_comparison_rows(fields: dict[str, object]) -> list[dict[str, object]]:
	spy = mapping(fields["spy_comparison"])
	if spy.get("complete") is not True:
		return []
	initial = decimal_text(mapping(fields["initial_portfolio"])["initial_capital"])
	strategy = fields.get("equity")
	strategy = strategy if isinstance(strategy, list) else []
	rows: list[dict[str, object]] = []
	for name, label in (("buy_and_hold", "SPY buy-and-hold"), ("same_schedule", "SPY same schedule")):
		portfolio = mapping(spy[name])
		rows.append({"portfolio": label, "final_equity": str(portfolio["final_equity"]),
			"return_percent": float(decimal_text(portfolio["total_return"]) * 100),
			"maximum_drawdown_percent": float(decimal_text(portfolio["maximum_drawdown"]) * 100),
			"strategy_excess_percentage_points": None if portfolio.get("strategy_excess_return") is None else float(decimal_text(portfolio["strategy_excess_return"]) * 100)})
	if strategy:
		final = decimal_text(mapping(strategy[-1])["total_equity"])
		complete = fields.get("complete") is True and mapping(strategy[-1]).get("session") == fields["end_session"]
		peak, drawdown = initial, Decimal(0)
		for value in strategy:
			equity = decimal_text(mapping(value)["total_equity"])
			peak = max(peak, equity)
			drawdown = max(drawdown, (peak - equity) / peak)
		rows.insert(0, {"portfolio": "Strategy" if complete else "Strategy (incomplete)", "final_equity": str(final),
			"return_percent": float((final / initial - 1) * 100) if complete else None,
			"maximum_drawdown_percent": float(drawdown * 100) if complete else None, "strategy_excess_percentage_points": None})
	return rows


def spy_equity_overlay(fields: dict[str, object]) -> list[dict[str, object]]:
	spy = mapping(fields["spy_comparison"])
	if spy.get("complete") is not True:
		return []
	series: dict[str, dict[str, object]] = {}
	for name, values in (("Strategy", fields["equity"]),
		("SPY buy-and-hold", mapping(spy["buy_and_hold"])["equity"]),
		("SPY same schedule", mapping(spy["same_schedule"])["equity"])):
		if not isinstance(values, list):
			raise ValueError("SPY chart requires explicit equity rows")
		for value in values:
			row = mapping(value)
			session = str(row["session"])
			series.setdefault(session, {"session": session})[name] = float(decimal_text(row["total_equity"]))
	return [series[session] for session in sorted(series)]


def validate_spy_comparison(fields: dict[str, object]) -> None:
	value = fields.get("spy_comparison")
	if value is None:
		return
	spy = mapping(value)
	if spy.get("schema") != "stockguidance-spy-comparison-1" or spy.get("symbol") != "SPY" or type(spy.get("complete")) is not bool:
		raise ValueError("Invalid SPY comparison schema or status")
	if spy["source"] != fields["source"] or any(spy[name] != fields[name] for name in ("start_session", "end_session")):
		raise ValueError("SPY benchmark source or period differs from the simulation")
	initial = decimal_text(mapping(fields["initial_portfolio"])["initial_capital"])
	if decimal_text(spy["initial_capital"]) != initial or spy["fee_per_fill"] != mapping(fields["execution"])["fee_per_fill"]:
		raise ValueError("SPY benchmark capital or fees differ from the simulation")
	allocation = mapping(fields["allocation"])
	if spy["allocation_policy"] != allocation["policy"] or spy["anchor_session"] != allocation["anchor_session"]:
		raise ValueError("SPY benchmark schedule differs from the simulation")
	for name in ("buy_and_hold", "same_schedule"):
		if spy["complete"] is not True:
			if spy.get(name) is not None:
				raise ValueError("Unavailable SPY comparisons cannot expose partial returns")
			continue
		portfolio = mapping(spy[name])
		final = decimal_text(portfolio["final_equity"])
		if initial <= 0 or final < 0 or decimal_text(portfolio["total_return"]) != final / initial - 1:
			raise ValueError("SPY return disagrees with its capital and final equity")
		if not Decimal(0) <= decimal_text(portfolio["maximum_drawdown"]) <= Decimal(1):
			raise ValueError("Invalid SPY drawdown")
		if portfolio.get("strategy_excess_return") is not None:
			decimal_text(portfolio["strategy_excess_return"])
