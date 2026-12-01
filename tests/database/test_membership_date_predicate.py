"""Range compression must preserve membership, including gaps and endpoints."""
import sqlite3

import pytest

from stockguidance.database.prepared_history import membership_date_predicate


@pytest.mark.parametrize("values", [(), (4,), (1, 2, 3), (7, 2, 1, 7, 6, 10), (-3, -2, 1, 2)])
def test_compressed_predicate_matches_exact_membership(values):
	clause, parameters = membership_date_predicate(values)
	with sqlite3.connect(":memory:") as connection:
		connection.execute("CREATE TABLE prices (date_id INTEGER, ticker_id INTEGER)")
		connection.executemany("INSERT INTO prices VALUES (?, ?)", ((i, t) for i in range(-5, 13) for t in (1, 2)))
		actual = connection.execute(
			f"SELECT p.date_id FROM prices p WHERE p.ticker_id=1 AND {clause.replace('%s', '?')} ORDER BY p.date_id",
			parameters,
		)
		assert [row[0] for row in actual] == sorted(set(values))


def test_long_run_uses_only_two_parameters():
	clause, parameters = membership_date_predicate(tuple(range(1, 1001)))
	assert clause == "((p.date_id>=%s AND p.date_id<=%s))"
	assert parameters == (1, 1000)


def test_disjoint_runs_and_singletons_remain_separate():
	clause, parameters = membership_date_predicate((10, 11, 12, 20, 30, 31))
	assert clause == "((p.date_id>=%s AND p.date_id<=%s) OR p.date_id=%s OR (p.date_id>=%s AND p.date_id<=%s))"
	assert parameters == (10, 12, 20, 30, 31)
