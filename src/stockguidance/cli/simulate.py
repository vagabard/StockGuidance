import argparse
import json
from pathlib import Path
import re
import sys
from decimal import Decimal

from stockguidance.recommendations.configuration import ArtifactKind
from stockguidance.reporting.simulation import render_simulation, simulation_payload
from stockguidance.simulation.configuration import EvaluationPolicy
from stockguidance.database.prepared_history import PreparationRequired
from stockguidance.recommendations.resolution import RecommendationDateError
from stockguidance.cli.training_options import recency_arguments


def session_period(value: str) -> int:
	match = re.fullmatch(r"([1-9]\d*)d?", value)
	if match is None:
		raise argparse.ArgumentTypeError("Use a positive trading-session period such as 5d or 10d")
	return int(match[1])


def hidden_layers(value: str) -> tuple[int, ...]:
	if re.fullmatch(r"[1-9]\d*(,[1-9]\d*)*", value) is None:
		raise argparse.ArgumentTypeError("Use comma-separated positive hidden widths, e.g. 64,64 or 128,128,64")
	return tuple(int(width) for width in value.split(","))


def epoch_arguments(parser: argparse.ArgumentParser) -> None:
	recency_arguments(parser)
	parser.add_argument("--epochs", type=int, help="Total training epochs; overrides the configuration")
	parser.add_argument("--simulate-every", type=int, help="Simulate after this many additional epochs, resuming training through --epochs (train_then_simulate only)")


def validate_epochs(parser: argparse.ArgumentParser, arguments: argparse.Namespace) -> None:
	if any(value is not None and value < 1 for value in (arguments.epochs, arguments.simulate_every)):
		parser.error("--epochs and --simulate-every must be positive")
	policy = getattr(arguments, "model_policy", "train_then_simulate")
	if policy == "fixed" and arguments.recency_decay is not None:
		parser.error("Recency options require training")
	if arguments.epochs is not None and policy == "fixed":
		parser.error("--epochs requires training")
	if arguments.simulate_every is not None and policy != "train_then_simulate":
		parser.error("--simulate-every requires train_then_simulate")


def build_parser() -> argparse.ArgumentParser:
	parser = argparse.ArgumentParser(description="Chronological entry-close to next-session-close simulation with mandatory cash rest.")
	epoch_arguments(parser)
	parser.add_argument("--config", type=Path, help="Optional recommendation settings, or a complete simulation JSON")
	parser.add_argument("--model-policy", choices=[item.value for item in EvaluationPolicy], help="Defaults to fixed with --artifact, otherwise train_then_simulate")
	parser.add_argument("--start-date", help="Training start, or evaluation start with an existing model; ISO date or -1y/-30d")
	parser.add_argument("--end-date", help="Training data end; simulation starts on the following exchange session")
	parser.add_argument("--simulation-start-date", help="Defaults to the next trading session after training ends; closed dates advance to the next exchange session")
	parser.add_argument("--simulation-period", type=session_period, help="Trading-session count, e.g. 5d or 10d (default 10d)")
	parser.add_argument("--tickers", nargs="+", help="Optional ordered symbols; otherwise select automatically from training history")
	parser.add_argument("--trim-dollar-volume-percent")
	parser.add_argument("--volume-sample-sessions", type=int)
	parser.add_argument("--minimum-transactions", type=int)
	parser.add_argument("--dbinfo-file", type=Path)
	parser.add_argument("--data-root", type=Path)
	parser.add_argument("--runs-root", type=Path)
	parser.add_argument("--datetrials", type=int, help="Sample this many distinct historical dates; default use the requested dates once")
	parser.add_argument("--ensemble-size", type=int, default=1, help="Train this many ensemble members per date; also simulate score-sum and rank-sum; default 1")
	parser.add_argument("--dates-file", type=Path, help="Reuse/save sampled dates; default inside the simulation run")
	parser.add_argument("--date-start", help="Inclusive historical sampling window start; default -1y")
	parser.add_argument("--date-end", help="Inclusive historical sampling window end; default today")
	parser.add_argument("--seed", type=int, help="Date sampling seed; independent of training seeds")
	parser.add_argument("--calendar", default="XNYS", help="Exchange calendar for sampled dates")
	parser.add_argument("--capital", help="Initial capital, default 1000.00")
	parser.add_argument("--top-k", type=int, help="Maximum stocks selected per buy decision, default 5")
	parser.add_argument("--fee-per-fill")
	parser.add_argument("--allocation-policy", choices=("alternate_sessions", "staggered_halves"))
	parser.add_argument("--hidden-layers", type=hidden_layers, help="Hidden layer widths, e.g. 128,128,64; overrides model settings for a fresh fit")
	parser.add_argument("--artifact", type=Path, help="Explicit pre-period fixed model or ensemble")
	parser.add_argument("--artifact-id", help="SHA256 identity of the fixed artifact")
	parser.add_argument("--artifact-kind", choices=[item.value for item in ArtifactKind], default=ArtifactKind.MODEL.value)
	parser.add_argument("--artifacts-directory", type=Path, help="Legacy option; model outputs are now stored within each trial")
	parser.add_argument("--format", choices=("json", "text"), default="json")
	return parser


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
	parser = build_parser()
	values = list(sys.argv[1:] if argv is None else argv)
	for index in range(len(values)-2, -1, -1):
		if values[index] in ("--start-date", "--end-date", "--date-start", "--date-end") and re.fullmatch(r"-\d+[yd]", values[index+1]):
			values[index:index+2] = [f"{values[index]}={values[index+1]}"]
	arguments = parser.parse_args(values)
	if arguments.datetrials is not None and arguments.datetrials < 1 or arguments.ensemble_size < 1:
		parser.error("--datetrials and --ensemble-size must be positive")
	if (arguments.date_start is not None or arguments.date_end is not None or arguments.seed is not None) and arguments.datetrials is None and arguments.dates_file is None:
		parser.error("Date sampling options require --datetrials or --dates-file")
	arguments.flexible = arguments.config is None or any(getattr(arguments, name) is not None for name in (
		"start_date", "end_date", "simulation_start_date", "simulation_period", "tickers", "trim_dollar_volume_percent",
		"volume_sample_sessions", "minimum_transactions", "dbinfo_file", "data_root", "runs_root", "capital", "top_k", "fee_per_fill", "allocation_policy", "hidden_layers"))
	if arguments.config is not None and arguments.config.is_file():
		try:
			fields = json.loads(arguments.config.read_text(encoding="utf-8"))
			if isinstance(fields, dict) and {"allocation", "execution_audit_cutoff", "retraining"} <= fields.keys():
				arguments.flexible = False
		except (OSError, ValueError):
			pass  # The request loader reports invalid configuration below.
	if arguments.model_policy is None:
		arguments.model_policy = "fixed" if arguments.artifact is not None else "train_then_simulate"
	validate_epochs(parser, arguments)
	if arguments.model_policy == "fixed" and arguments.ensemble_size > 1:
		parser.error("--ensemble-size greater than 1 requires training; a fixed artifact has a fixed seed")
	if arguments.flexible:
		if arguments.config is None and arguments.start_date is None and arguments.artifact is None:
			parser.error("Provide --start-date for training or --artifact for an existing model")
		arguments.simulation_period = arguments.simulation_period or 10
		if arguments.model_policy == "chronological_retrain":
			parser.error("Recommendation-style dates train once; use a complete simulation JSON for chronological_retrain")
		try:
			from stockguidance.universe.endpoints import EndpointSelection
			from stockguidance.portfolio.precision import ExecutionPolicy
			from stockguidance.portfolio.serialization import decimal_text
			EndpointSelection(tickers=None if arguments.tickers is None else tuple(v for item in arguments.tickers for v in item.split(",") if v), trim_percent=Decimal(arguments.trim_dollar_volume_percent or "0"), sample_sessions=arguments.volume_sample_sessions)
			ExecutionPolicy(decimal_text(arguments.fee_per_fill or "0.00"))
			if decimal_text(arguments.capital or "1000.00") <= 0 or arguments.top_k is not None and arguments.top_k <= 0 or arguments.minimum_transactions is not None and arguments.minimum_transactions < 0:
				raise ValueError("Capital and top-k must be positive; minimum transactions must be nonnegative")
		except (ValueError, ArithmeticError) as error:
			parser.error(str(error))
	if arguments.model_policy == EvaluationPolicy.FIXED.value:
		if arguments.artifact is None or (arguments.artifact_id is None and not arguments.flexible) or arguments.artifact_id is not None and (len(arguments.artifact_id) != 64 or any(character not in "0123456789abcdef" for character in arguments.artifact_id)) or arguments.artifacts_directory is not None:
			parser.error("fixed requires --artifact and its SHA256 --artifact-id; omit --artifacts-directory")
	elif arguments.artifact is not None or arguments.artifact_id is not None or arguments.artifact_kind != ArtifactKind.MODEL.value:
		parser.error("training-based evaluation requires no existing artifact")
	return arguments


def main(argv: list[str] | None = None) -> int:
	arguments = parse_args(argv)
	from stockguidance.workflows.simulation_experiment import run_simulation_experiment

	try:
		experiment = run_simulation_experiment(arguments)
	except RecommendationDateError as error:
		print(json.dumps({"successful": False, "stage": "request", "message": str(error)}))
		return 2
	except PreparationRequired as error:
		print(json.dumps({"successful": False, "stage": "data", "message": str(error)}))
		return 1
	except Exception as error:
		message = "Invalid simulation configuration; entry_open requires its explicit opening feature" if "entry_open" in str(error) else "Invalid simulation configuration"
		print(json.dumps({"successful": False, "stage": "request", "message": message}))
		return 2
	explicit_trials = arguments.datetrials is not None or arguments.dates_file is not None or arguments.ensemble_size > 1 or arguments.simulate_every is not None
	if explicit_trials:
		print(json.dumps(experiment.report, sort_keys=True, allow_nan=False))
		return 0 if experiment.report["complete"] else 2 if experiment.report["successful"] else 1
	if not experiment.results:
		children = experiment.report["children"]
		failure = children[0]["failure"] if isinstance(children, list) and children else {}
		request_error = failure.get("code") == "RecommendationDateError"
		print(json.dumps({"successful": False, "stage": "request" if request_error else "simulation", "message": failure.get("message", "Required simulation trial failed")}))
		return 2 if request_error else 1
	try:
		result = experiment.results[0]
		output = json.dumps(simulation_payload(result, detailed=all(training.artifact_persisted for _, training in result.training_runs)), sort_keys=True, allow_nan=False) if arguments.format == "json" else render_simulation(result)
		print(output)
		return 0 if result.successful and result.complete else 2 if result.successful else 1
	except Exception:
		print(json.dumps({"successful": False, "stage": "simulation", "message": "Required simulation reporting failed"}))
		return 1


if __name__ == "__main__":
	raise SystemExit(main())
