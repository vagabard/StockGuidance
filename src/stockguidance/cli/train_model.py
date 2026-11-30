import argparse
from dataclasses import replace
import json
from pathlib import Path
from typing import cast

from stockguidance.training.jobs import execute_job, load_job
from stockguidance.reporting.training import training_payload
from stockguidance.database.prepared_history import PreparationRequired
from stockguidance.cli.training_options import recency_arguments


def build_parser() -> argparse.ArgumentParser:
	parser = argparse.ArgumentParser(description="Train explicit previous_close or entry_open inputs against mature next-session close returns.")
	parser.add_argument("--config", required=True, type=Path, help="Explicit training job JSON; see docs/model_training.md")
	parser.add_argument("--artifact", type=Path, help="Destination self-contained .sgmodel artifact")
	parser.add_argument("--preview", action="store_true", help="Resolve and validate a v2 job without fitting, loading data, or exporting")
	parser.add_argument("--checkpoint", type=Path, help="Separate resumable training state destination")
	parser.add_argument("--resume", type=Path, help="Explicit compatible checkpoint; epochs is the new total")
	parser.add_argument("--epochs", type=int, help="Total training epochs; overrides the configuration")
	recency_arguments(parser)
	return parser


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
	parser = build_parser()
	arguments = parser.parse_args(argv)
	if arguments.epochs is not None and arguments.epochs < 1:
		parser.error("--epochs must be positive")
	return arguments


def main(argv: list[str] | None = None) -> int:
	arguments = parse_args(argv)
	try:
		job = load_job(arguments.config)
		if arguments.epochs is not None:
			job = replace(job, configuration=replace(job.configuration, epochs=arguments.epochs))
		if arguments.recency_decay is not None:
			job = replace(job, configuration=replace(job.configuration, recency_decay=arguments.recency_decay))
	except Exception:
		print(json.dumps({"successful": False, "failure": "invalid_training_configuration"}))
		return 2
	if arguments.preview:
		if not hasattr(job, "date_plan"):
			print(json.dumps({"successful": False, "failure": "preview_requires_training_job_v2"}))
			return 2
		try:
			from stockguidance.training.configured import ConfiguredTrainingJob, resolve_configured_training
			print(json.dumps({"successful": True, **resolve_configured_training(cast(ConfiguredTrainingJob, job)).to_mapping()}, sort_keys=True, allow_nan=False, default=str))
			return 0
		except Exception:
			print(json.dumps({"successful": False, "failure": "training_preview_failed"}))
			return 2
	if arguments.artifact is None:
		print(json.dumps({"successful": False, "failure": "artifact_required_for_training"}))
		return 2
	try:
		result = execute_job(job, arguments.artifact, checkpoint_path=arguments.checkpoint, resume_from=arguments.resume)
		print(json.dumps({"successful": True, **training_payload(result)}, sort_keys=True, allow_nan=False))
		return 0
	except PreparationRequired as error:
		print(json.dumps({"successful":False,"failure":"database_preparation_required","message":str(error)}))
		return 1
	except Exception:
		print(json.dumps({"successful": False, "failure": "training_or_export_failed"}))
		return 1


if __name__ == "__main__":
	raise SystemExit(main())
