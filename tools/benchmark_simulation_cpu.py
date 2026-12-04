"""Unprofiled CPU benchmark of replay validation, using generated market data.

Run before/after changes with the same --tickers/--repeats and compare JSON.
No training, GPU work, database access or application monkeypatching.
"""
import argparse
from datetime import date, timedelta
from decimal import Decimal
import json
from pathlib import Path
from statistics import median
from time import perf_counter

import numpy as np

from stockguidance.calendar.decisions import DecisionTiming
from stockguidance.calendar.exchange import ExchangeCalendar
from stockguidance.config.source import PriceAdjustment, SourceIdentity
from stockguidance.datasets.prepared import PreparedHistory
from stockguidance.features.specification import FeatureSpecV2, FeatureChannel, PriceZScore, MissingHistoryPolicy
from stockguidance.market_data.availability import AvailabilityPolicy, ObservationTiming
from stockguidance.portfolio.marks import ClosingMark
from stockguidance.recommendations.eligibility import LiquidityObservation, EligibilityPolicy, assess_eligibility
from stockguidance.simulation.prices import ExecutionFrame
from stockguidance.targets.specification import TargetSpec


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--tickers', type=int, default=12128)
    parser.add_argument('--days', type=int, default=5)
    parser.add_argument('--repeats', type=int, default=7)
    parser.add_argument('--output', type=Path, required=True)
    args = parser.parse_args()
    if min(args.tickers, args.days, args.repeats) < 1:
        parser.error('dimensions and repeats must be positive')
    calendar = ExchangeCalendar('XNYS', date(2024, 1, 1), date(2025, 12, 31))
    sessions = calendar.sessions(date(2024, 1, 2), date(2025, 12, 1))[:20 + args.days + 1]
    source = SourceIdentity('benchmark', 'synthetic', 'us', 'synthetic', PriceAdjustment.UNADJUSTED)
    tickers = tuple(range(1, args.tickers + 1))
    spec = FeatureSpecV2(tickers, 20, (PriceZScore(20), FeatureChannel.PRESENT),
                         missing_history=MissingHistoryPolicy.ZERO_FILL, adjustment=source.adjustment)
    shape = (len(sessions), args.tickers)
    rng = np.random.default_rng(42)
    history = PreparedHistory(source, calendar, sessions, spec, TargetSpec(),
                              {'close': rng.uniform(10, 100, shape), 'price_zscore_20': rng.normal(size=shape)},
                              np.zeros(shape, dtype=np.uint16), {}, {})
    decisions = tuple(DecisionTiming(sessions[i-1], sessions[i], sessions[i+1], sessions[i].closes_at - timedelta(minutes=30))
                      for i in range(20, 20 + args.days))
    frames = [dict(source=source, session=d.entry_session, ticker_ids=tickers,
                   quotes=tuple(ClosingMark(t, d.entry_session, Decimal('10'), 'benchmark') for t in tickers),
                   transaction_counts=tuple((t, 300) for t in tickers)) for d in decisions]
    observations = [tuple(LiquidityObservation(t, 300, ObservationTiming(d.previous_session, d.previous_session.closes_at,
                          d.previous_session.closes_at), 'benchmark') for t in tickers) for d in decisions]

    def samples():
        for d in decisions:
            sample = history.sample(d)
            np.testing.assert_array_equal(np.asarray(sample.features.values), history.feature_array(d))

    def sample_inputs():
        for d in decisions:
            sample = history.sample(d)
            # Same CPU conversion used at the prediction boundary.
            np.asarray(sample.features.values, dtype=np.float64).reshape(1, -1)

    def prices():
        for frame in frames:
            ExecutionFrame(**frame)

    def eligibility():
        for d, obs in zip(decisions, observations):
            assess_eligibility(tickers, EligibilityPolicy(200), d, obs, AvailabilityPolicy.CURRENT_PREPARED)

    # Correctness checks outside timed sections.
    samples()
    cases = dict(execution_frame_validation=prices, eligibility=eligibility, sample_and_input_conversion=sample_inputs)
    measurements = {name: [] for name in cases}
    for iteration in range(args.repeats + 2):
        names = list(cases)
        names = names[iteration % 3:] + names[:iteration % 3]
        for name in names:
            start = perf_counter()
            cases[name]()
            elapsed = perf_counter() - start
            if iteration >= 2:
                measurements[name].append(elapsed)
    result = dict(synthetic=True, profiled=False, tickers=args.tickers, days=args.days,
                  lookback=20, channels=2, repeats=args.repeats,
                  median_seconds={k: median(v) for k, v in measurements.items()}, measurements=measurements)
    args.output.parent.mkdir(parents=True, exist_ok=True)
    args.output.write_text(json.dumps(result, indent=2) + '\n')
    print(json.dumps(result['median_seconds'], indent=2))


if __name__ == '__main__':
    main()
