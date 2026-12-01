import pytest
from stockguidance.recommendations.result import RankedTicker
from stockguidance.simulation.ensemble import combine_scores


def test_sum_aligns_tickers_by_identity_and_preserves_score_gaps():
	members = ((RankedTicker(1, 100), RankedTicker(2, 0)),
		(RankedTicker(2, 2), RankedTicker(1, 1)))
	assert [s.score for s in combine_scores(members, "score_sum")] == [101, 2]
	assert [s.score for s in combine_scores(members, "rank_sum")] == [-3, -3]


def test_rank_sum_is_scale_invariant_and_uses_average_ties():
	members = ((RankedTicker(1, 5), RankedTicker(2, 5), RankedTicker(3, 1)),)
	assert [s.score for s in combine_scores(members, "rank_sum")] == [-1.5, -1.5, -3]
	scaled = (tuple(RankedTicker(s.ticker_id, s.score * 100 + 9) for s in members[0]),)
	assert combine_scores(members, "rank_sum") == combine_scores(scaled, "rank_sum")


@pytest.mark.parametrize("scores", [(RankedTicker(2, 1),), (), (RankedTicker(1, 1), RankedTicker(1, 2))])
def test_rejects_missing_or_duplicate_member_tickers(scores):
	with pytest.raises(ValueError):
		combine_scores(((RankedTicker(1, 1),), scores), "score_sum")
