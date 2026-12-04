"""Combine complete member forecasts and evaluate with the original trading rules."""
from dataclasses import replace
from datetime import timedelta
from math import fsum, isfinite

from stockguidance.calendar.exchange import ExchangeCalendar
from stockguidance.market_data.history import HistoryBoundary, HistoryProvenance
from stockguidance.market_data.identity import content_id
from stockguidance.recommendations.ranking import rank_scores
from stockguidance.portfolio.schedule import scheduled_allocation
from stockguidance.simulation.engine import simulate
from stockguidance.simulation.replay import SavedExecutionPrices
from stockguidance.simulation.prices import ExecutionFrame
from stockguidance.market_data.closes import CloseIssue, PriceState
from stockguidance.recommendations.eligibility import EligibilityState
from stockguidance.simulation.score_source import DecisionUnavailable


def combine_scores(members, method):
	if method not in ("score_sum", "rank_sum") or not members:
		raise ValueError("Provide members and score_sum or rank_sum")
	ids = tuple(item.ticker_id for item in members[0])
	if len(set(ids)) != len(ids) or not ids:
		raise ValueError("Ensemble ticker IDs must be unique and nonempty")
	values = {ticker: [] for ticker in ids}
	for scores in members:
		if len(scores) != len(ids) or {item.ticker_id for item in scores} != set(ids):
			raise ValueError("Ensemble members must cover the same full ticker universe")
		if any(not isfinite(item.score) for item in scores):
			raise ValueError("Ensemble scores must be finite")
		if method == "score_sum":
			for item in scores:
				values[item.ticker_id].append(item.score)
		else:
			ordered = sorted(scores, key=lambda item: -item.score)
			start = 0
			while start < len(ordered):
				end = start + 1
				while end < len(ordered) and ordered[end].score == ordered[start].score:
					end += 1
				# Negate rank sums because the portfolio engine selects highest scores.
				for item in ordered[start:end]:
					values[item.ticker_id].append(-(start + 1 + end) / 2)
				start = end
	return tuple(replace(item, score=fsum(values[item.ticker_id])) for item in members[0])


def simulate_ensemble(members, method, *, expected_size=None):
	if not members:
		raise ValueError("Ensemble requires at least one member")
	base = members[0]
	for index, item in enumerate(members, 1):
		if item.request != base.request or item.calendar_version != base.calendar_version:
			raise ValueError(f"Ensemble member {index} has different request or calendar specifications")
		if item.execution_audit_cutoff != base.execution_audit_cutoff:
			raise ValueError(f"Ensemble member {index} has a different execution audit cutoff")
	request = base.request
	calendar = ExchangeCalendar(request.allocation.anchor_session.calendar_id,
		min(request.start, request.allocation.anchor_session.session_date) - timedelta(days=30), request.end + timedelta(days=30))
	if calendar.version != base.calendar_version:
		raise ValueError("Ensemble calendar version differs from member evidence")
	expected_size = len(members) if expected_size is None else expected_size
	if expected_size < len(members):
		raise ValueError("Expected ensemble size cannot be smaller than available members")
	required = {session.session_date for session in calendar.sessions(request.start, request.end)
		if scheduled_allocation(request.allocation, session) is not None}
	forecasts = {}
	for index, member in enumerate(members, 1):
		days = [forecast.sample.timing.entry_session.session_date for forecast in member.forecasts]
		if len(days) != len(set(days)) or not set(days).issubset(required):
			raise ValueError(f"Ensemble member {index} has duplicate or unscheduled forecasts")
		for forecast in member.forecasts:
			forecasts.setdefault(forecast.sample.timing.entry_session.session_date, []).append(forecast)
	combined = {}
	coverage = []
	for day, entries in forecasts.items():
		first = entries[0]
		if any(entry.sample != first.sample for entry in entries):
			raise ValueError("Ensemble members use different decision inputs")
		common = set.intersection(*(set(score.ticker_id for score in entry.prediction.scores) for entry in entries))
		assessments = [{item.ticker_id: item for item in entry.prediction.eligibility} for entry in entries]
		# Only rank tickers with a score and affirmative liquidity evidence in
		# every contributing network. Missing values never become zero votes.
		usable = {ticker for ticker in common if all(ticker in assessment and
			assessment[ticker].state is EligibilityState.ELIGIBLE for assessment in assessments)}
		excluded = sorted(set(first.sample.features.specification.ticker_ids) - usable)
		metadata = {"ensemble_method": method, "ensemble_size": expected_size,
			"contributing_members": len(entries), "unavailable_members": expected_size - len(entries),
			"excluded_ticker_ids": excluded}
		coverage.append({"session": str(day), **metadata})
		if not usable:
			continue
		# Preserve full-list ranking when every member supplied the same list;
		# otherwise compare their common scored universe before summing ranks.
		inputs = tuple(tuple(score for score in entry.prediction.scores if score.ticker_id in common) for entry in entries)
		scores = combine_scores(inputs, method)
		eligibility = tuple(assessments[0][score.ticker_id] if score.ticker_id in usable else
			replace(assessments[0][score.ticker_id], state=EligibilityState.UNAVAILABLE,
				detail="Ensemble liquidity evidence unavailable or ineligible in a contributing member", observation=None)
			for score in scores if score.ticker_id in assessments[0])
		eligible_ids = {item.ticker_id for item in eligibility}
		scores = tuple(score for score in scores if score.ticker_id in eligible_ids)
		ids = tuple(entry.artifact_id for entry in entries)
		identity = content_id({"method": method, "members": ids})
		ranking = rank_scores(scores, eligibility, request.top_k, allow_unavailable=True)
		prediction = replace(first.prediction, scores=scores, eligibility=eligibility, ranking=ranking,
			data_revision=content_id({"method": method, "revisions": [e.prediction.data_revision for e in entries]}),
			member_artifact_ids=ids, member_weights=tuple(1.0 for _ in ids))
		combined[day] = replace(first, artifact_id=identity, prediction=prediction, training=None,
			resolution_metadata=metadata)
	class EnsembleScores:
		policy = base.score_policy
		training_runs = ()
		dynamic_universe = any(f.sample.features.specification != request.features for f in combined.values())
		def validate(self, *args):
			pass
		def forecast(self, request, timing, buy_index):
			forecast = combined.get(timing.entry_session.session_date)
			if forecast is None:
				raise DecisionUnavailable("No usable ensemble predictions or eligible tickers for this decision")
			return forecast
	boundary = HistoryBoundary(request.source, calendar.calendar_id, request.start,
		HistoryProvenance.EXPLICIT_BOUNDARY, "Ensemble replay of member execution evidence", base.execution_audit_cutoff)
	# Pool same-cutoff evidence, retaining explicit gaps when every member lacks
	# a quote. Conflicting observed prices are data errors, not missing data.
	tickers = set(request.features.ticker_ids)
	quotes_by_day = {}
	issues_by_day = {}
	activity_by_day = {}
	for member in members:
		for forecast in member.forecasts:
			tickers.update(forecast.sample.features.specification.ticker_ids)
		for frame in member.execution_frames:
			if frame.source != request.source:
				raise ValueError("Ensemble execution source differs")
			tickers.update(frame.ticker_ids)
			quotes = quotes_by_day.setdefault(frame.session.session_date, {})
			issues = issues_by_day.setdefault(frame.session.session_date, {})
			activity = activity_by_day.setdefault(frame.session.session_date, {})
			for ticker, count in frame.transaction_counts:
				if ticker in activity and activity[ticker] is not None and count is not None and activity[ticker] != count:
					raise ValueError("Ensemble members have conflicting transaction counts")
				if ticker not in activity or count is not None:
					activity[ticker] = count
			for quote in frame.quotes:
				if quote.ticker_id in quotes and quotes[quote.ticker_id] != quote:
					raise ValueError("Ensemble members have conflicting execution quotes")
				quotes[quote.ticker_id] = quote
			for issue in frame.issues:
				issues.setdefault(issue.ticker_id, issue)
	ticker_ids = tuple(sorted(tickers))
	frames = []
	for session in calendar.sessions(request.start, request.end):
		quotes = quotes_by_day.get(session.session_date, {})
		issues = issues_by_day.get(session.session_date, {})
		frames.append(ExecutionFrame(request.source, session, ticker_ids, tuple(quotes.values()),
			tuple(issues.get(ticker) or CloseIssue(ticker, session, PriceState.MISSING,
				"Execution price unavailable in all ensemble members") for ticker in ticker_ids if ticker not in quotes), tuple(activity_by_day.get(session.session_date, {}).items())))
	prices = SavedExecutionPrices(request.source, base.execution_audit_cutoff, tuple(frames), allow_subsets=True)
	result = simulate(request, boundary, calendar, EnsembleScores(), prices,
		spy_prices=None if base.spy_comparison is None else base.spy_comparison.prices)
	return replace(result, data_preparation={**(base.data_preparation or {}), "ensemble_coverage": {
		"expected_members": expected_size, "available_members": len(members), "decisions": coverage,
		"skipped_sessions": sorted(str(day) for day in required - set(combined))}})
