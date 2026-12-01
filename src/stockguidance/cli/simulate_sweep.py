"""Independent train/simulation sweeps paired on saved random end dates."""

import argparse
import json
from pathlib import Path
import re
import sys

from stockguidance.cli.simulate import epoch_arguments, hidden_layers, session_period, validate_epochs
from stockguidance.workflows.flexible_simulation import SimulationSetup
from stockguidance.workflows.simulation_sweep import SweepOptions, run_sweep, training_range


def build_parser() -> argparse.ArgumentParser:
	parser = argparse.ArgumentParser(description=__doc__)
	epoch_arguments(parser)
	parser.add_argument("--dates-file", type=Path, help="Save random end dates here once; an existing file is reused; default inside sweep run")
	parser.add_argument("--training-ranges", nargs="+", type=training_range, required=True, help="Calendar lookbacks, e.g. 183d 1y 2y")
	parser.add_argument("--hidden-layers", nargs="+", type=hidden_layers, default=[(64,64)], help="Architectures to cross with all dates and ranges, e.g. 64,64 128,128,64 128,256")
	parser.add_argument("--datetrials", type=int, help="Distinct random training end dates; default 1, or reuse the dates file")
	parser.add_argument("--ensemble-size", type=int, default=1, help="Ensemble members per date; default 1")
	parser.add_argument("--date-start", help="Inclusive sampling window start, e.g. 2023-01-01 or -3y; default -1y when generating")
	parser.add_argument("--date-end", help="Inclusive sampling window end; default today when generating")
	parser.add_argument("--seed", type=int, help="Random date selection seed; default 31 when generating")
	parser.add_argument("--calendar", default="XNYS", help="Exchange calendar; must match the database")
	parser.add_argument("--simulation-period", type=session_period, default=10, help="Trading sessions following each training end, e.g. 5d")
	parser.add_argument("--runs-root", type=Path, help="Run collection root; default runs")
	parser.add_argument("--output-directory", type=Path, help="Explicit new sweep run directory; default runs/sweep-<unique id>")
	parser.add_argument("--plan-only", action="store_true", help="Save dates and the experiment matrix without fitting or reading the database")
	parser.add_argument("--config", type=Path, help="Shared recommendation/model/training settings")
	parser.add_argument("--dbinfo-file", type=Path)
	parser.add_argument("--data-root", type=Path)
	parser.add_argument("--tickers", nargs="+")
	parser.add_argument("--trim-dollar-volume-percent")
	parser.add_argument("--volume-sample-sessions", type=int)
	parser.add_argument("--minimum-transactions", type=int)
	parser.add_argument("--capital")
	parser.add_argument("--top-k", type=int)
	parser.add_argument("--fee-per-fill")
	parser.add_argument("--allocation-policy", choices=("alternate_sessions", "staggered_halves"))
	return parser


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
	parser = build_parser()
	values = list(sys.argv[1:] if argv is None else argv)
	for index in range(len(values)-2, -1, -1):
		if values[index] in ("--date-start", "--date-end") and re.fullmatch(r"-\d+[yd]", values[index+1]):
			values[index:index+2] = [f"{values[index]}={values[index+1]}"]
	args = parser.parse_args(values)
	validate_epochs(parser, args)
	if args.datetrials is not None and args.datetrials < 1 or args.ensemble_size < 1:
		parser.error("--datetrials and --ensemble-size must be positive")
	return args


def main(argv: list[str] | None = None) -> int:
	args = parse_args(argv)
	shared = SimulationSetup(config=args.config, simulation_period=args.simulation_period, dbinfo_file=args.dbinfo_file,
		data_root=args.data_root, tickers=None if args.tickers is None else tuple(v for item in args.tickers for v in item.split(",") if v),
		trim_dollar_volume_percent=args.trim_dollar_volume_percent, volume_sample_sessions=args.volume_sample_sessions,
		minimum_transactions=args.minimum_transactions, capital=args.capital, top_k=args.top_k,
		fee_per_fill=args.fee_per_fill, allocation_policy=args.allocation_policy, runs_root=args.runs_root,
		epochs=args.epochs, simulate_every=args.simulate_every, recency_decay=args.recency_decay)
	try:
		result = run_sweep(SweepOptions(args.dates_file, tuple(args.training_ranges), tuple(args.hidden_layers), shared,
			args.date_start, args.date_end, args.datetrials, args.seed, args.calendar, args.output_directory, args.plan_only, args.ensemble_size))
		print(json.dumps(result, sort_keys=True, allow_nan=False))
		return 0 if args.plan_only or result["complete"] else 1
	except ValueError as error:
		print(json.dumps({"successful": False, "stage": "request", "message": str(error)}))
		return 2
	except Exception:
		print(json.dumps({"successful": False, "stage": "sweep", "message": "Required sweep planning or reporting failed"}))
		return 1


if __name__ == "__main__":
	raise SystemExit(main())
