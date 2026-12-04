"""Model-free replay input benchmark using a saved simulation's data and metadata.

Run from the repository root:
  .venv/Scripts/python tools/benchmark_simulation_inputs.py --output output/input-benchmark.json

Only artifact metadata is read; no network is constructed and no weights loaded.
Database loading is setup time, excluded from the measured arms. No DB writes.
"""
from __future__ import annotations

import argparse
from datetime import date, timedelta
import json
from pathlib import Path
from statistics import median
from time import perf_counter
from types import SimpleNamespace
from zipfile import ZipFile

import numpy as np
import torch

from benchmark_simulation_device import prepare
from stockguidance.artifacts.decoding import decode_metadata
from stockguidance.calendar.decisions import DecisionTiming


def benchmark(history, decisions, preprocessing, device, repeats=10, warmups=2):
    def sync():
        if device.type == "cuda":
            torch.cuda.synchronize(device)

    def transform(values):
        values = np.asarray(values, dtype=np.float64)
        if preprocessing is not None:
            values = preprocessing.transform_inputs(values)
        tensor = torch.tensor(values, dtype=torch.float32)
        if not torch.isfinite(tensor).all():
            raise ValueError("Nonfinite benchmark inputs")
        return tensor

    def arm(name):
        sync()
        start = perf_counter()
        preparation = transfer = slicing = 0.0
        inputs = []
        if name == "daily":
            for timing in decisions:
                tick = perf_counter()
                sample = history.sample(timing)
                if sample.features.values is None:
                    raise ValueError("Sample unavailable")
                cpu = transform(np.asarray(sample.features.values).reshape(1, -1))
                preparation += perf_counter() - tick
                tick = perf_counter()
                inputs.append(cpu.to(device))
                transfer += perf_counter() - tick
        else:
            tick = perf_counter()
            if name == "batch_samples":
                rows = [history.sample(t).features.values for t in decisions]
                if any(row is None for row in rows):
                    raise ValueError("Sample unavailable")
            else:
                # Avoid constructing Sample objects and large Python tuples.
                rows = [history.feature_array(t) for t in decisions]
            cpu = transform(np.stack(rows))
            preparation = perf_counter() - tick
            tick = perf_counter()
            resident = cpu.to(device)
            transfer = perf_counter() - tick
            tick = perf_counter()
            inputs = [resident[i:i + 1] for i in range(len(decisions))]
            slicing = perf_counter() - tick
        # Include completion of every upload in total; no inference or D2H here.
        sync()
        total = perf_counter() - start
        return inputs, dict(total=total, preparation=preparation,
                            transfer_calls=transfer, slicing=slicing)

    names = ("daily", "batch_samples", "batch_arrays")
    # Validate outside timing; all arms must deliver exactly the same daily inputs.
    reference, _ = arm("daily")
    for name in names[1:]:
        candidate, _ = arm(name)
        for expected, actual in zip(reference, candidate):
            if not torch.equal(expected, actual):
                raise ValueError(f"Input mismatch in {name}")
        del candidate
    del reference
    results = {name: [] for name in names}
    for iteration in range(warmups + repeats):
        # Rotate execution order to reduce ordering bias.
        order = names[iteration % len(names):] + names[:iteration % len(names)]
        for name in order:
            inputs, timing = arm(name)
            del inputs
            if iteration >= warmups:
                results[name].append(timing)
    medians = {name: {key: median(row[key] for row in rows)
                      for key in rows[0]} for name, rows in results.items()}
    return {"device": str(device), "days": len(decisions),
            "input_size": history.features.input_size,
            "float32_input_bytes": len(decisions) * history.features.input_size * 4,
            "inputs_equal": True, "median_seconds": medians,
            "daily_over_batch_speedup": {name: medians["daily"]["total"] / medians[name]["total"]
                                         for name in names[1:]},
            "measurements": results,
            "notes": "No inference. Total includes CUDA synchronization; transfer_calls measures host time in blocking .to calls. Setup/DB loading and equality checks excluded. batch_arrays bypasses Sample/tuple construction."}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--artifact", type=Path)
    parser.add_argument("--synthetic", action="store_true", help="Use generated history with the real PreparedHistory sample pipeline; no artifact or DB required")
    parser.add_argument("--tickers", type=int, default=7659)
    parser.add_argument("--lookback", type=int, default=20)
    parser.add_argument("--dbinfo", type=Path, default=Path("dbinfo.id"))
    parser.add_argument("--data-root", type=Path, default=Path("data"))
    parser.add_argument("--device", choices=("cuda", "cpu"), default="cuda")
    parser.add_argument("--days", type=int, default=5)
    parser.add_argument("--repeats", type=int, default=10)
    parser.add_argument("--warmups", type=int, default=2)
    parser.add_argument("--output", type=Path, required=True)
    args = parser.parse_args()
    if min(args.days, args.repeats) < 1 or args.warmups < 0:
        parser.error("days/repeats must be positive and warmups nonnegative")
    if args.device == "cuda" and not torch.cuda.is_available():
        parser.error("CUDA unavailable; use --device cpu for a preparation-only check")
    if args.synthetic:
        from stockguidance.calendar.exchange import ExchangeCalendar
        from stockguidance.config.source import PriceAdjustment, SourceIdentity
        from stockguidance.datasets.prepared import PreparedHistory
        from stockguidance.features.specification import FeatureSpecV2, PriceZScore, FeatureChannel, MissingHistoryPolicy
        from stockguidance.targets.specification import TargetSpec

        if min(args.tickers, args.lookback) < 1:
            parser.error("tickers/lookback must be positive")
        calendar = ExchangeCalendar("XNYS", date(2024, 1, 1), date(2025, 12, 31))
        sessions = calendar.sessions(date(2024, 1, 2), date(2025, 12, 1))[:args.lookback + args.days + 1]
        if len(sessions) < args.lookback + args.days + 1:
            parser.error("Synthetic date range too short for requested dimensions")
        features = FeatureSpecV2(tuple(range(1, args.tickers + 1)), args.lookback,
                                 channels=(PriceZScore(20), FeatureChannel.PRESENT),
                                 adjustment=PriceAdjustment.UNADJUSTED,
                                 missing_history=MissingHistoryPolicy.ZERO_FILL)
        rng = np.random.default_rng(42)
        shape = (len(sessions), args.tickers)
        history = PreparedHistory(SourceIdentity("benchmark", "synthetic", "us", "synthetic", PriceAdjustment.UNADJUSTED),
                                  calendar, sessions, features, TargetSpec(),
                                  {"close": rng.uniform(10, 100, shape), "price_zscore_20": rng.normal(size=shape)},
                                  np.zeros(shape, dtype=np.uint16), {}, {})
        decisions = tuple(DecisionTiming(sessions[i-1], sessions[i], sessions[i+1], sessions[i].closes_at - timedelta(minutes=30))
                          for i in range(args.lookback, args.lookback + args.days))
        result = benchmark(history, decisions, None, torch.device(args.device), args.repeats, args.warmups)
        result.update(synthetic=True, preprocessing="none", tickers=args.tickers, lookback=args.lookback,
                      channels=["price_zscore_20", "present"], torch_version=torch.__version__,
                      device_name=torch.cuda.get_device_name() if args.device == "cuda" else "CPU")
        args.output.parent.mkdir(parents=True, exist_ok=True)
        args.output.write_text(json.dumps(result, indent=2) + "\n")
        print(json.dumps({k: v for k, v in result.items() if k != "measurements"}, indent=2))
        return
    artifact = args.artifact
    if artifact is None:
        paths = (p for p in Path("runs").rglob("pre-evaluation.sgmodel")
                 if (p.parent.parent / "reports/simulation.json").is_file())
        artifact = max(paths, key=lambda p: p.stat().st_mtime, default=None)
        if artifact is None:
            parser.error("No completed simulation artifact found; specify --artifact")
    with ZipFile(artifact) as archive:
        metadata = decode_metadata(json.loads(archive.read("manifest.json"))["payload"]["metadata"])
    run = artifact.parent.parent
    report = json.loads((run / "reports/simulation.json").read_text())
    manifest = json.loads((run / "manifest.json").read_text())
    print(f"Loading prepared history from {artifact} (no model loaded)", flush=True)
    request, _, calendar, signals, _, _ = prepare(SimpleNamespace(semantics=metadata.semantics), report, manifest, args.dbinfo, args.data_root)
    sessions = calendar.sessions(request.start, request.end)[:args.days]
    if len(sessions) != args.days:
        parser.error("Saved simulation contains fewer sessions than --days")
    decisions = tuple(DecisionTiming(calendar.shift(s, -1), s, calendar.shift(s, 1),
                                     s.closes_at - request.decision_lead) for s in sessions)
    result = benchmark(signals.closes, decisions, metadata.preprocessing,
                       torch.device(args.device), args.repeats, args.warmups)
    result.update(artifact=str(artifact), sessions=[str(s.session_date) for s in sessions],
                  torch_version=torch.__version__,
                  device_name=torch.cuda.get_device_name() if args.device == "cuda" else "CPU",
                  repeats=args.repeats, warmups=args.warmups)
    args.output.parent.mkdir(parents=True, exist_ok=True)
    args.output.write_text(json.dumps(result, indent=2) + "\n")
    print(json.dumps({k: v for k, v in result.items() if k != "measurements"}, indent=2))


if __name__ == "__main__":
    main()
