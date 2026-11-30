"""Benchmark real saved sweep workloads without saving models or changing defaults."""
from __future__ import annotations

import argparse
from dataclasses import replace
from datetime import date, timedelta
import gc
import json
from pathlib import Path
import random
from statistics import median
from time import perf_counter

import torch
from torch.amp.grad_scaler import GradScaler

from stockguidance.artifacts.decoding import decode_features, decode_target
from stockguidance.calendar.decisions import DecisionTiming
from stockguidance.calendar.exchange import ExchangeCalendar
from stockguidance.config.training import decode_training_configuration
from stockguidance.database.connections import MySQLConnectionFactory
from stockguidance.database.prepared_history import load_prepared_history
from stockguidance.database.simplified_runtime import source_from_database
from stockguidance.models.factory import build_model
from stockguidance.preprocessing import PreprocessingSpec, fit_training_preprocessing
from stockguidance.training.configuration import DeviceChoice, Precision
from stockguidance.training.engine import fit_epoch_metrics
from stockguidance.training.resident import prepare_batch_sources, SliceBatchLoader
from stockguidance.training.resources import resolve_resources, create_optimizer


def workload(parameter, trial, dbinfo, data_root, cached_dataset=None):
	trial_root = parameter / trial
	manifest = json.loads((trial_root / "manifest.json").read_text(encoding="utf-8"))
	checkpoint = next(iter(sorted(trial_root.glob("epoch-*/reports/simulation.json"))))
	report = json.loads(checkpoint.read_text(encoding="utf-8"))
	resolved = json.loads((checkpoint.parent.parent / "manifest.json").read_text(encoding="utf-8"))["configuration"]["resolved"]
	training = dict(resolved["training_configuration"])
	model = training.pop("model")
	config = replace(decode_training_configuration(training, model), device=DeviceChoice.CUDA, shuffle=True)
	features = dict(report["features"])
	features.pop("version", None)
	if "channels" not in features:
		features.pop("layout", None)
	features = decode_features(features)
	target_fields = dict(report["target"])
	if target_fields.get("schema") == "targets-v1":
		target_fields.pop("schema")
		target_fields.pop("formula", None)
	target = decode_target(target_fields)
	expected = report["training_runs"][0]["result"]["training_samples"]
	if cached_dataset is not None and cached_dataset.history.features == features and cached_dataset.history.target == target and len(cached_dataset.eligible) == expected:
		print("[benchmark] reusing prepared data for the other architecture", flush=True)
		return cached_dataset, config
	definition = manifest["configuration"]["original"]
	start, end = (date.fromisoformat(definition[key]) for key in ("training_start", "training_end"))
	last = date.fromisoformat(report["end_session"])
	calendar = ExchangeCalendar(report["calendar"]["id"], start - timedelta(days=500), last + timedelta(days=45))
	lead = timedelta(seconds=report["decision_lead_seconds"])
	# The requested final training date supplies the last outcome, so the
	# production resolver fits decisions through the preceding session.
	decisions = tuple(DecisionTiming(calendar.shift(s, -1), s, calendar.shift(s, 1), s.closes_at - lead) for s in calendar.sessions(start, end)[:-1])
	evaluation = tuple(DecisionTiming(calendar.shift(s, -1), s, calendar.shift(s, 1), s.closes_at - lead) for s in calendar.sessions(date.fromisoformat(report["start_session"]), last))
	connect = MySQLConnectionFactory()
	source, names = source_from_database(dbinfo, data_root, connect)
	history = load_prepared_history(source, connect, calendar, (*decisions, *evaluation), features, target,
		label_decisions=decisions, extra_sessions=tuple(calendar.sessions(date.fromisoformat(report["start_session"]), last)),
		transaction_sessions=tuple(d.previous_session for d in evaluation), table_names=names, preserve_universe=True)
	if history.features != features:
		raise ValueError("Benchmark universe differs from the saved run")
	dataset = history.dataset(decisions, max(d.exit_session.closes_at for d in decisions))
	dataset = dataset.with_preprocessing(fit_training_preprocessing(dataset, PreprocessingSpec()))
	if len(dataset.eligible) != expected:
		raise ValueError(f"Benchmark sample count {len(dataset.eligible)} differs from saved run {expected}")
	return dataset, config


def benchmark(dataset, config, sizes, rounds, epochs, warmup, paired=False):
	resources = resolve_resources(config)
	sources, storage = prepare_batch_sources((dataset,), config, resources.device)
	source = sources[0]
	if source.inputs is None or source.targets is None:
		raise ValueError("Benchmark requires resident GPU data, matching the saved sweep")
	torch.manual_seed(config.seed)
	model = build_model(config.model, dataset.history.features).to(resources.device)
	initial = {key: value.detach().clone() for key, value in model.state_dict().items()}
	measurements = {size: [] for size in sizes}
	paired_ratios = {size: [] for size in sizes if size != 256}
	def measure(size, measured_epochs, warmup_epochs):
		model.load_state_dict(initial)
		torch.manual_seed(config.seed)
		settings = replace(config, batch_size=size)
		optimizer = create_optimizer(model, settings, resources)
		scaler = GradScaler("cuda", enabled=resources.precision is Precision.FP16)
		generator = torch.Generator().manual_seed(config.seed)
		loader = SliceBatchLoader(source.inputs, source.targets, settings, generator, True)
		for _ in range(warmup_epochs):
			fit_epoch_metrics(model, loader, optimizer, scaler, resources, config.loss, dataset.preprocessing.output)
		torch.cuda.synchronize()
		started = perf_counter()
		for _ in range(measured_epochs):
			fit_epoch_metrics(model, loader, optimizer, scaler, resources, config.loss, dataset.preprocessing.output)
		torch.cuda.synchronize()
		return (perf_counter() - started) / measured_epochs
	order = random.Random(2718)
	for repeat in range(rounds):
		sequence = [size for size in sizes if not paired or size != 256]
		order.shuffle(sequence)
		for size in sequence:
			# Very small batches are a screening pass; thousands of optimizer
			# launches per epoch make repeated timing needlessly expensive.
			if size < 32 and repeat > 0:
				continue
			case_warmup, case_epochs = (1, 1) if size < 32 else (warmup, epochs)
			if paired:
				arms = (256, size) if repeat % 2 == 0 else (size, 256)
				times = {arm: measure(arm, case_epochs, case_warmup) for arm in arms}
				measurements[256].append(times[256])
				measurements[size].append(times[size])
				paired_ratios[size].append(times[256] / times[size])
			else:
				measurements[size].append(measure(size, case_epochs, case_warmup))
			print(f"[benchmark] round={repeat + 1}/{rounds} batch={size} epoch_ms={measurements[size][-1] * 1000:.3f}", flush=True)
	base = median(measurements[256])
	def relative(size):
		return median(paired_ratios[size]) if paired and size != 256 else base / median(measurements[size])
	rows = [{"batch_size": size, "median_epoch_ms": median(times) * 1000,
		"samples_per_second": len(dataset.eligible) / median(times), "throughput_relative_to_256": relative(size),
		"passes_90_percent": relative(size) >= .9, "epoch_seconds_by_round": times,
		"paired_throughput_ratios": paired_ratios.get(size, []),
		"screening_only": size < 32}
		for size, times in sorted(measurements.items(), reverse=True)]
	return {"samples": len(dataset.eligible), "tickers": len(dataset.history.features.ticker_ids),
		"input_width": dataset.history.features.input_size, "hidden_layers": list(config.model.hidden_widths),
		"precision": resources.precision.value, "shuffle": True, "storage": storage,
		"rows": rows, "smallest_passing_tested_batch": min(row["batch_size"] for row in rows if row["passes_90_percent"])}


def main():
	parser = argparse.ArgumentParser(description=__doc__)
	parser.add_argument("--sweep", type=Path, required=True)
	parser.add_argument("--output", type=Path, required=True)
	parser.add_argument("--trial", default="trial2")
	parser.add_argument("--dbinfo", type=Path, default=Path("dbinfo.id"))
	parser.add_argument("--data-root", type=Path, default=Path("data"))
	parser.add_argument("--sizes", nargs="+", type=int, default=[256, 240, 224, 208, 192, 176, 160, 144, 128, 112, 96, 80, 64, 48, 32, 16, 8, 4, 2, 1])
	parser.add_argument("--rounds", type=int, default=5)
	parser.add_argument("--epochs", type=int, default=3)
	parser.add_argument("--warmup", type=int, default=2)
	parser.add_argument("--paired", action="store_true", help="Time baseline adjacent to each candidate; alternate order each round")
	parser.add_argument("--parameter", action="append", help="Optional parameter directory names to benchmark")
	args = parser.parse_args()
	if min(*args.sizes, args.rounds, args.epochs, args.warmup) < 1 or 256 not in args.sizes:
		parser.error("Positive sizes/counts and baseline size 256 are required")
	if not torch.cuda.is_available():
		parser.error("CUDA is required")
	result = {"gpu": torch.cuda.get_device_name(), "torch": torch.__version__, "scope": "Actual sweep training data, newly initialized models, production training loop; excludes data preparation and simulations",
		"paired_baseline": args.paired,
		"sweep": str(args.sweep), "trial": args.trial, "rounds": args.rounds, "measured_epochs_per_round": args.epochs,
		"warmup_epochs_per_round": args.warmup, "workloads": []}
	args.output.parent.mkdir(parents=True, exist_ok=True)
	cached_dataset, cached_range = None, None
	for parameter in sorted(args.sweep.glob("simulation-*")):
		if args.parameter and parameter.name not in args.parameter:
			continue
		print(f"[benchmark] preparing {parameter.name}", flush=True)
		training_range = parameter.name.split("-layers-")[0]
		dataset, config = workload(parameter, args.trial, args.dbinfo, args.data_root,
			cached_dataset if cached_range == training_range else None)
		cached_dataset, cached_range = dataset, training_range
		entry = benchmark(dataset, config, args.sizes, args.rounds, args.epochs, args.warmup, args.paired)
		entry["parameters"] = parameter.name
		result["workloads"].append(entry)
		args.output.write_text(json.dumps(result, indent=2), encoding="utf-8")
		print(f"[benchmark] completed {parameter.name}: smallest tested passing={entry['smallest_passing_tested_batch']}", flush=True)
		del dataset, config
		gc.collect()
		torch.cuda.empty_cache()


if __name__ == "__main__":
	main()
