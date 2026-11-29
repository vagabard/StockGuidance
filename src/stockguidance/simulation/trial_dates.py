"""Persist reusable historical date samples for simulations and sweeps."""

from datetime import date, datetime, timedelta
import json
from pathlib import Path
import random
from typing import Any

from stockguidance.calendar.exchange import ExchangeCalendar
from stockguidance.market_data.atomic import atomic_write
from stockguidance.market_data.identity import content_id
from stockguidance.recommendations.resolution import resolve_requested_dates


def write_json(path: Path, value: object) -> None:
	atomic_write(path, (json.dumps(value, indent=2, sort_keys=True, allow_nan=False) + "\n").encode("utf-8"))


def trial_dates(path: Path, *, start: str | None, end: str | None, trials: int | None,
	seed: int | None, horizon: int, calendar_id: str, now: datetime) -> dict[str, Any]:
	"""Sample without replacement once; never replace dates on reuse or failures."""
	if horizon < 1 or trials is not None and trials < 1:
		raise ValueError("Simulation period and number of trials must be positive")
	if path.exists():
		payload = json.loads(path.read_text(encoding="utf-8"))
		identity = payload.pop("dates_id", None)
		if payload.get("schema") != "stockguidance-trial-dates-1" or content_id(payload) != identity:
			raise ValueError("Saved trial dates are invalid or have changed")
		if payload["calendar_id"] != calendar_id:
			raise ValueError("Saved trial dates use a different exchange calendar")
		if trials is not None and trials != len(payload["end_dates"]):
			raise ValueError("--datetrials differs from the saved dates; use a new --dates-file for a new sample")
		if seed is not None and seed != payload["seed"]:
			raise ValueError("--seed differs from the saved dates; use a new --dates-file for a new sample")
		if start is not None or end is not None:
			bounds = resolve_requested_dates(start or payload["window_start"], end or payload["window_end"], now)
			if tuple(map(str, bounds)) != (payload["window_start"], payload["window_end"]):
				raise ValueError("Date window differs from the saved dates; omit the window to reuse or select a new --dates-file")
	else:
		first, last = resolve_requested_dates(start or "-1y", end, now)
		calendar = ExchangeCalendar(calendar_id, first - timedelta(days=14), last + timedelta(days=max(45, horizon*5)))
		eligible = [s.session_date.isoformat() for s in calendar.sessions(first, last)
			if calendar.shift(s, horizon).closes_at <= now]
		count = trials if trials is not None else 1
		if count > len(eligible):
			raise ValueError(f"Requested {count} trials but only {len(eligible)} eligible trading dates have a completed simulation period")
		resolved_seed = seed if seed is not None else 31
		payload = {"schema": "stockguidance-trial-dates-1", "calendar_id": calendar_id,
			"calendar_version": calendar.version, "window_start": str(first), "window_end": str(last),
			"seed": resolved_seed, "sampling": "uniform_without_replacement_over_eligible_exchange_sessions",
			"selection_horizon_sessions": horizon, "eligible_count": len(eligible),
			"created_at": now.isoformat(), "end_dates": sorted(random.Random(resolved_seed).sample(eligible, count))}
		identity = content_id(payload)
	dates = tuple(date.fromisoformat(value) for value in payload["end_dates"])
	if not dates or tuple(sorted(set(dates))) != dates:
		raise ValueError("Saved trial dates must be distinct and chronological")
	calendar = ExchangeCalendar(calendar_id, dates[0] - timedelta(days=14), dates[-1] + timedelta(days=max(45, horizon*5)))
	if calendar.version != payload["calendar_version"]:
		raise ValueError("Exchange calendar version differs from the saved trial dates")
	if any(calendar.shift(calendar.session(day), horizon).closes_at > now for day in dates):
		raise ValueError("A saved trial date does not have a completed simulation period; dates were not changed")
	result = {**payload, "dates_id": identity}
	if not path.exists():
		write_json(path, result)
	return result


