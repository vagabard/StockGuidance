"""Combine complete member forecasts and evaluate with the original trading rules."""
from dataclasses import replace
from datetime import timedelta
from math import fsum, isfinite

from stockguidance.calendar.exchange import ExchangeCalendar
from stockguidance.market_data.history import HistoryBoundary, HistoryProvenance
from stockguidance.market_data.identity import content_id
from stockguidance.recommendations.ranking import rank_scores
from stockguidance.simulation.engine import simulate
from stockguidance.simulation.replay import SavedExecutionPrices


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


def simulate_ensemble(members, method):
	base = members[0]
	if any(not item.complete or item.request != base.request or item.calendar_version != base.calendar_version
		or item.execution_frames != base.execution_frames or item.execution_audit_cutoff != base.execution_audit_cutoff for item in members):
		raise ValueError("Ensemble requires complete members with identical requests and execution evidence")
	request = base.request
	calendar = ExchangeCalendar(request.allocation.anchor_session.calendar_id,
		min(request.start, request.allocation.anchor_session.session_date) - timedelta(days=30), request.end + timedelta(days=30))
	if calendar.version != base.calendar_version:
		raise ValueError("Ensemble calendar version differs from member evidence")
	forecasts = {}
	for member in members:
		for forecast in member.forecasts:
			forecasts.setdefault(forecast.sample.timing.entry_session.session_date, []).append(forecast)
	combined = {}
	for day, entries in forecasts.items():
		if len(entries) != len(members):
			raise ValueError("Ensemble decision coverage differs between members")
		first = entries[0]
		if any(entry.sample != first.sample or entry.prediction.eligibility != first.prediction.eligibility for entry in entries):
			raise ValueError("Ensemble members use different decision inputs or eligibility")
		scores = combine_scores(tuple(entry.prediction.scores for entry in entries), method)
		ids = tuple(entry.artifact_id for entry in entries)
		identity = content_id({"method": method, "members": ids})
		ranking = rank_scores(scores, first.prediction.eligibility, request.top_k,
			allow_unavailable=request.features.missing_history.value == "zero_fill")
		prediction = replace(first.prediction, scores=scores, ranking=ranking,
			data_revision=content_id({"method": method, "revisions": [e.prediction.data_revision for e in entries]}),
			member_artifact_ids=ids, member_weights=tuple(1.0 for _ in ids))
		combined[day] = replace(first, artifact_id=identity, prediction=prediction, training=None,
			resolution_metadata={"ensemble_method": method, "ensemble_size": len(members)})
	class EnsembleScores:
		policy = base.score_policy
		training_runs = ()
		dynamic_universe = any(f.sample.features.specification != request.features for f in combined.values())
		def validate(self, *args):
			pass
		def forecast(self, request, timing, buy_index):
			return combined[timing.entry_session.session_date]
	boundary = HistoryBoundary(request.source, calendar.calendar_id, request.start,
		HistoryProvenance.EXPLICIT_BOUNDARY, "Ensemble replay of member execution evidence", base.execution_audit_cutoff)
	prices = SavedExecutionPrices(request.source, base.execution_audit_cutoff, base.execution_frames,
		allow_subsets=EnsembleScores.dynamic_universe)
	return simulate(request, boundary, calendar, EnsembleScores(), prices,
		spy_prices=None if base.spy_comparison is None else base.spy_comparison.prices)
