"""Read SPY evidence independently of model-universe selection, without updates."""

from datetime import date, datetime
from decimal import Decimal

from stockguidance.calendar.protocols import SessionCalendar
from stockguidance.config.source import SourceConfig
from stockguidance.database.operation_recovery import DatabaseReadinessGuard, ReadScope, consistent_read_transaction
from stockguidance.database.repositories.closes import CloseQuery, CloseRepository
from stockguidance.database.repositories.sessions import SessionQuery
from stockguidance.database.table_names import TableNames, TableRole, quote_identifier
from stockguidance.database.write_connections import WriteConnectionFactory
from stockguidance.datasets.prepared import PreparedHistory
from stockguidance.market_data.closes import CloseIssue, PriceState
from stockguidance.market_data.history import HistoryBoundary
from stockguidance.portfolio.marks import ClosingMark
from stockguidance.simulation.market_benchmarks import SpyPrices
from stockguidance.simulation.prices import ExecutionFrame, RepositoryExecutionPrices


def load_spy_prices(source: SourceConfig, connect: WriteConnectionFactory, names: TableNames,
	boundary: HistoryBoundary, calendar: SessionCalendar, start: date, end: date, cutoff: datetime,
	*, history: PreparedHistory | None = None, repository: CloseRepository | None = None) -> SpyPrices:
	"""Reuse loaded SPY when available; otherwise read only its evaluation closes.

	Benchmark failures remain explicit and do not change the model universe or
	prevent a strategy simulation from running.
	"""
	sessions = calendar.sessions(start, end)
	try:
		if any(session.closes_at > cutoff for session in sessions):
			return SpyPrices(reason="SPY audit cutoff does not cover the simulation period")
		if history is not None:
			labels = history.selection.get("ticker_labels", [])
			ids = [ticker for ticker, label in zip(history.features.ticker_ids, labels) if label == "SPY"]
			if len(ids) == 1 and all(session in history.sessions for session in sessions):
				prices = RepositoryExecutionPrices(boundary, history, cutoff)
				return SpyPrices(ids[0], tuple(prices.read(session, (ids[0],)) for session in sessions))
		with consistent_read_transaction(source, connect) as transaction:
			cursor = transaction.cursor()
			tickers = quote_identifier(names.table(TableRole.TICKERS))
			cursor.execute(f"SELECT id FROM {tickers} WHERE label = %s", ("SPY",))
			identities = cursor.fetchall()
			if len(identities) != 1:
				return SpyPrices(reason="A unique SPY ticker was not found in the configured database")
			ticker_id = int(str(identities[0][0]))
			if repository is None:
				dates = quote_identifier(names.table(TableRole.SESSIONS))
				prices_table = quote_identifier(names.table(TableRole.PRICES))
				placeholders = ",".join("%s" for _ in sessions)
				cursor.execute(f"SELECT id,transaction_date,raw_complete,raw_revision FROM {dates} WHERE transaction_date IN ({placeholders}) ORDER BY transaction_date", tuple(session.session_date for session in sessions))
				day_rows = cursor.fetchall()
				if not day_rows:
					return SpyPrices(ticker_id, reason="SPY benchmark session rows are missing from the configured database")
				if not DatabaseReadinessGuard(names).check(ReadScope(date_ids=tuple(int(str(row[0])) for row in day_rows)), transaction).ready:
					return SpyPrices(ticker_id, reason="An unfinished database update overlaps the SPY benchmark period")
				cursor.execute(f"SELECT p.date_id,p.close,p.state_id FROM {prices_table} p WHERE p.ticker_id = %s AND p.date_id IN ({','.join('%s' for _ in day_rows)}) ORDER BY p.date_id", (ticker_id, *(int(str(row[0])) for row in day_rows)))
				values = cursor.fetchall()
				if len({row[0] for row in values}) != len(values):
					return SpyPrices(ticker_id, reason="Duplicate SPY prices were returned for a session")
		if repository is not None:
			query = CloseQuery(SessionQuery(boundary, sessions, cutoff), (ticker_id,))
			data = repository.read(query)
			if data.query != query:
				raise ValueError("SPY repository changed its request")
			return SpyPrices(ticker_id, tuple(ExecutionFrame(source.identity, session, (ticker_id,),
				tuple(ClosingMark(row.ticker_id, session, Decimal(str(row.close)), row.revision) for row in data.observations if row.timing.session == session),
				tuple(issue for issue in data.issues if issue.session == session)) for session in sessions))
		days = {str(row[1]): row for row in day_rows}
		closes = {row[0]: row for row in values}
		frames = []
		for session in sessions:
			day = days.get(str(session.session_date))
			row = None if day is None else closes.get(day[0])
			valid = day is not None and bool(day[2]) and bool(day[3]) and row is not None and row[2] in (1, 4)
			price = None if row is None or row[1] is None else Decimal(str(row[1]))
			valid = valid and price is not None and price.is_finite() and price > 0
			quotes = (ClosingMark(ticker_id, session, price, str(day[3])),) if valid and price is not None and day is not None else ()
			issues = () if quotes else (CloseIssue(ticker_id, session, PriceState.MISSING, "SPY close is missing, invalid, or not prepared"),)
			frames.append(ExecutionFrame(source.identity, session, (ticker_id,), quotes, issues))
		return SpyPrices(ticker_id, tuple(frames))
	except Exception:
		return SpyPrices(reason="SPY benchmark prices could not be read from the configured historical source")
