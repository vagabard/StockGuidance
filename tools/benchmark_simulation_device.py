"""Scratch comparison of CPU artifact reload versus a retained CUDA model.

Reads a recent model/checkpoint and prepared database history. No fitting or
database writes. Only the small requested JSON report is retained; exported
models and simulation reports are placed in a temporary directory.
"""
from __future__ import annotations

import argparse
from contextlib import contextmanager
from dataclasses import asdict
from datetime import date, datetime, timedelta
import gc
import json
from pathlib import Path
from statistics import median
from tempfile import TemporaryDirectory
from time import perf_counter
from unittest.mock import patch

import numpy as np
import torch

from stockguidance.artifacts.exporting import export_artifact
from stockguidance.artifacts import exporting
from stockguidance.artifacts.loading import LoadedModel, load_artifact
from stockguidance.calendar.decisions import DecisionTiming
from stockguidance.calendar.exchange import ExchangeCalendar
from stockguidance.config.training import decode_training_configuration
from stockguidance.database.connections import MySQLConnectionFactory
from stockguidance.database.configuration import load_database_configuration
from stockguidance.database.prepared_history import load_prepared_history
from stockguidance.database.simplified_runtime import source_from_database
from stockguidance.datasets.prepared import PreparedLiquidity
from stockguidance.inference import scores as inference_scores
from stockguidance.market_data.availability import AvailabilityPolicy
from stockguidance.market_data.history import HistoryBoundary, HistoryProvenance
from stockguidance.market_data.publication import DailyPublicationPolicy
from stockguidance.models.factory import build_model
from stockguidance.portfolio.policy import AllocationPolicy, AllocationSpec
from stockguidance.portfolio.precision import ExecutionPolicy
from stockguidance.portfolio.serialization import decimal_text
from stockguidance.recommendations.eligibility import EligibilityPolicy
from stockguidance.runs import RunConfig, RunDirectoryService, RunOperation
from stockguidance.simulation.configuration import SimulationRequest
from stockguidance.simulation.engine import simulate
from stockguidance.simulation.persistence import persist_simulation_result
from stockguidance.simulation.prices import RepositoryExecutionPrices
from stockguidance.simulation.replay import saved_spy_prices
from stockguidance.simulation.score_source import FixedModelScores, HistoricalSignals
from stockguidance.training.checkpoints import resume_checkpoint, save_checkpoint
from stockguidance.training.configuration import Precision
from stockguidance.training.resources import Resources, create_optimizer


@contextmanager
def timed(times, name):
    torch.cuda.synchronize()
    start = perf_counter()
    try:
        yield
    finally:
        torch.cuda.synchronize()
        times[name] = times.get(name, 0.0) + perf_counter() - start


class ResidentInference(torch.nn.Module):
    """Keep the existing CPU preprocessing/ranking API; run its network on CUDA."""
    def __init__(self, model):
        super().__init__()
        self.resident = model

    def forward(self, inputs):
        return self.resident(inputs.to("cuda")).cpu()


class ResidentScores(FixedModelScores):
    def __init__(self, artifact, signals):
        self.artifact, self.signals = artifact, signals


def prepare(artifact, report, manifest, dbinfo, data_root):
    semantics = artifact.metadata.semantics
    connect = MySQLConnectionFactory()
    names = load_database_configuration(dbinfo).load_table_names()
    source, names = source_from_database(dbinfo, data_root, connect, names)
    if source.identity != semantics.source:
        raise ValueError("Selected database does not match the saved model source")
    first, last = date.fromisoformat(report["start_session"]), date.fromisoformat(report["end_session"])
    padding = max(200, (getattr(semantics.features, "required_history_sessions", semantics.features.lookback_sessions) + 2) * 3)
    calendar = ExchangeCalendar(source.calendar_id, first - timedelta(days=padding), last + timedelta(days=30))
    if calendar.version != semantics.calendar_version:
        raise ValueError("Saved model calendar version differs")
    resolved = manifest["configuration"]["resolved"]
    lead = timedelta(seconds=report["decision_lead_seconds"])
    decisions = tuple(DecisionTiming(calendar.shift(s, -1), s, calendar.shift(s, 1), s.closes_at-lead) for s in calendar.sessions(first, last))
    history = load_prepared_history(source, connect, calendar, decisions, semantics.features, semantics.target,
        label_decisions=tuple(d for d in decisions if d.exit_session.session_date <= last),
        extra_sessions=tuple(calendar.sessions(first, last)), transaction_sessions=tuple(d.previous_session for d in decisions),
        table_names=names, preserve_universe=True)
    if history.features != semantics.features:
        raise ValueError("Prepared history changed the model's frozen universe")
    cutoff = datetime.fromisoformat(report["execution_audit_cutoff"])
    boundary = HistoryBoundary(source.identity, calendar.calendar_id, history.sessions[0].session_date,
        HistoryProvenance.EXPLICIT_BOUNDARY, "Scratch benchmark of prepared data", cutoff)
    request = SimulationRequest(source.identity, semantics.features, semantics.target,
        AllocationSpec(AllocationPolicy(report["allocation"]["policy"]), calendar.session(date.fromisoformat(report["allocation"]["anchor_session"]))),
        first, last, decimal_text(resolved["initial_capital"]), lead,
        EligibilityPolicy(report["eligibility"]["minimum_transactions"]), report["top_k"],
        ExecutionPolicy(decimal_text(resolved["execution"]["fee_per_fill"]["value"] if isinstance(resolved["execution"]["fee_per_fill"], dict) else resolved["execution"]["fee_per_fill"])),
        AvailabilityPolicy.CURRENT_PREPARED)
    signals = HistoricalSignals(boundary, calendar, DailyPublicationPolicy(timedelta(0), "Prepared benchmark history"),
        history, PreparedLiquidity(history), AvailabilityPolicy.CURRENT_PREPARED)
    return request, boundary, calendar, signals, RepositoryExecutionPrices(boundary, history, cutoff), saved_spy_prices(report, source.identity, calendar)


def restore_training(metadata, config, checkpoint, header):
    model = build_model(config.model, metadata.semantics.features).to("cuda")
    optimizer = create_optimizer(model, config, Resources(torch.device("cuda"), Precision.FP32, None))
    scheduler = torch.optim.lr_scheduler.ExponentialLR(optimizer, gamma=config.learning_rate_gamma)
    scaler = torch.amp.GradScaler("cuda", enabled=False)
    generator = torch.Generator().manual_seed(config.seed)
    epoch = resume_checkpoint(checkpoint, header["identity"], model, optimizer, scheduler, scaler, generator, schema=header["schema"])
    model.train()
    return model, optimizer, scheduler, scaler, generator, epoch


def run_arm(kind, index, metadata, config, checkpoint, header, prepared, temporary):
    # Both arms start with the exact GPU model/optimizer state, as after training.
    state = restore_training(metadata, config, checkpoint, header)
    model = state[0]
    # A just-trained CUDA network has already initialized its compute backend.
    # Warm the inference shape equally for both arms before starting the clock.
    model.eval()
    with torch.inference_mode():
        model(torch.zeros((1, metadata.semantics.features.input_size), device="cuda"))
    model.train()
    torch.cuda.synchronize()
    original_model_id = id(model)
    pointers = tuple(p.data_ptr() for p in model.parameters())
    optimizer_pointers = tuple(v.data_ptr() for s in state[1].state.values() for v in s.values() if isinstance(v, torch.Tensor))
    cpu_rng, cuda_rng, loader_rng = torch.get_rng_state(), torch.cuda.get_rng_state_all(), state[4].get_state()
    times = {}
    service = RunDirectoryService(temporary / f"{kind}-{index}", project=temporary)
    handle = service.create(RunConfig(RunOperation.TRIAL, {"benchmark": kind}), run_id="simulation", provenance={})
    service.start(handle.run_id)
    request, boundary, calendar, signals, prices, spy = prepared
    torch.cuda.synchronize()
    start = perf_counter()
    checkpoint_copy = handle.artifacts_directory / "training.pt"
    with timed(times, "checkpoint_save"):
        save_checkpoint(checkpoint_copy, header["identity"], state[5], model, state[1], state[2], state[3], state[4], schema=header["schema"])
    def measure_export(name, function):
        def measured(*args, **kwargs):
            with timed(times, name):
                return function(*args, **kwargs)
        return measured
    with timed(times, "export"):
        with patch.object(exporting, "weights_bytes", measure_export("export_cpu_snapshot_serialization", exporting.weights_bytes)), \
             patch.object(exporting, "load_model_bytes", measure_export("export_cpu_model_validation", exporting.load_model_bytes)), \
             patch.object(exporting, "archive_bytes", measure_export("export_archive_packaging", exporting.archive_bytes)), \
             patch.object(exporting, "atomic_write", measure_export("export_disk_write", exporting.atomic_write)):
            reference = export_artifact(handle.artifacts_directory / "model.sgmodel", model, metadata)
    assert tuple(p.data_ptr() for p in model.parameters()) == pointers
    assert all(p.device.type == "cuda" for p in model.parameters())
    if kind == "current_cpu":
        # The current trainer returns an artifact reference and releases its fit.
        del state, model
        gc.collect()
        with timed(times, "load_simulation_model"):
            scores = FixedModelScores(reference, signals)
    else:
        with timed(times, "load_simulation_model"):
            scores = ResidentScores(LoadedModel(metadata, reference.artifact_id, ResidentInference(model)), signals)
    predict = inference_scores.predict_sample
    def measured_prediction(*args, **kwargs):
        with timed(times, "prediction_with_preprocessing"):
            return predict(*args, **kwargs)
    with timed(times, "simulation"):
        with patch.object(inference_scores, "predict_sample", measured_prediction):
            result = simulate(request, boundary, calendar, scores, prices, spy_prices=spy)
    with timed(times, "persist_simulation"):
        service.register_file(handle.run_id, name="model", relative_path="artifacts/model.sgmodel")
        persist_simulation_result(service, handle, result, artifact_ids=(reference.artifact_id,))
    if kind == "current_cpu":
        with timed(times, "prepare_next_training"):
            state = restore_training(metadata, config, checkpoint_copy, header)
            model = state[0]
    else:
        with timed(times, "prepare_next_training"):
            model.train()
            # Export constructs validation models, consuming RNG; isolate that
            # from the continuing fit just as checkpoint resume does today.
            torch.set_rng_state(cpu_rng)
            torch.cuda.set_rng_state_all(cuda_rng)
            state[4].set_state(loader_rng)
        assert id(model) == original_model_id
        assert tuple(p.data_ptr() for p in model.parameters()) == pointers
        assert tuple(v.data_ptr() for s in state[1].state.values() for v in s.values() if isinstance(v, torch.Tensor)) == optimizer_pointers
    torch.cuda.synchronize()
    times["total_active"] = perf_counter() - start
    fingerprint = {"successful": result.successful, "complete": result.complete,
        "equity": [str(v.total_equity) for v in result.valuations],
        "ranking": [[v.ticker_id for v in f.prediction.ranking] for f in result.forecasts],
        "trades":json.loads(json.dumps([asdict(v) for v in result.trades], default=str))}
    predictions = np.asarray([[v.score for v in f.prediction.scores] for f in result.forecasts])
    if not result.successful or not result.complete:
        raise ValueError("Benchmark simulation did not complete successfully")
    assert model.training and all(p.device.type == "cuda" for p in model.parameters())
    assert torch.equal(torch.get_rng_state(), cpu_rng)
    assert all(torch.equal(a,b) for a,b in zip(torch.cuda.get_rng_state_all(), cuda_rng))
    assert torch.equal(state[4].get_state(), loader_rng)
    print(json.dumps({"arm": kind, "iteration": index, "seconds": times}), flush=True)
    return {"arm": kind, "iteration": index, "seconds": times, "fingerprint": fingerprint}, predictions


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--artifact", type=Path)
    parser.add_argument("--dbinfo", type=Path, default=Path("dbinfo.id"))
    parser.add_argument("--data-root", type=Path, default=Path("data"))
    parser.add_argument("--repeats", type=int, default=3)
    parser.add_argument("--output", type=Path, required=True)
    args = parser.parse_args()
    if not torch.cuda.is_available() or args.repeats < 1:
        parser.error("Available CUDA and positive repeats are required")
    paths = sorted(Path("runs").rglob("pre-evaluation.sgmodel"), key=lambda p: p.stat().st_mtime, reverse=True)
    path = args.artifact or next(p for p in paths if (p.parent.parent / "reports/simulation.json").is_file())
    report = json.loads((path.parent.parent / "reports/simulation.json").read_text())
    manifest = json.loads((path.parent.parent / "manifest.json").read_text())
    artifact = load_artifact(path)
    fields = dict(manifest["configuration"]["resolved"]["training_configuration"])
    config = decode_training_configuration({k:v for k,v in fields.items() if k != "model"}, fields["model"])
    checkpoint = path.with_name("training.pt")
    header_state = torch.load(checkpoint, map_location="cpu", weights_only=True)
    header = {k:header_state[k] for k in ("schema", "identity")}
    assert all(torch.equal(v, artifact.model.state_dict()[k]) for k,v in header_state["model"].items())
    del header_state
    torch.cuda.init()
    torch.cuda.synchronize()
    setup = perf_counter()
    prepared = prepare(artifact, report, manifest, args.dbinfo, args.data_root)
    preparation_seconds = perf_counter()-setup
    rows, comparisons = [], []
    with TemporaryDirectory(prefix="stockguidance-device-benchmark-") as folder:
        for index in range(1, args.repeats+1):
            order = ("current_cpu", "resident_gpu") if index % 2 else ("resident_gpu", "current_cpu")
            pair = {}
            for kind in order:
                row, predictions = run_arm(kind, index, artifact.metadata, config, checkpoint, header, prepared, Path(folder))
                rows.append(row)
                pair[kind] = row, predictions
                gc.collect()
            cpu, gpu = pair["current_cpu"], pair["resident_gpu"]
            comparisons.append({"iteration":index, "same_trades_and_equity":cpu[0]["fingerprint"] == gpu[0]["fingerprint"],
                "maximum_score_difference":float(np.max(np.abs(cpu[1]-gpu[1]))),
                "scores_close_at_1e_6":bool(np.allclose(cpu[1],gpu[1],rtol=1e-4,atol=1e-6)),
                "scores_close_at_1e_4":bool(np.allclose(cpu[1],gpu[1],rtol=1e-4,atol=1e-4))})
    summary = {kind:{name:median(row["seconds"][name] for row in rows if row["arm"] == kind)
        for name in rows[0]["seconds"]} for kind in ("current_cpu", "resident_gpu")}
    output = {"artifact":str(path.resolve()), "checkpoint":str(checkpoint.resolve()), "gpu":torch.cuda.get_device_name(),
        "torch":torch.__version__, "cpu_threads":torch.get_num_threads(), "ticker_count":len(artifact.metadata.semantics.features.ticker_ids),
        "model_hidden_widths":list(config.model.hidden_widths), "training_epochs":artifact.metadata.training.completed_epochs,
        "simulation_start":str(prepared[0].start), "simulation_end":str(prepared[0].end), "shared_data_preparation_seconds":preparation_seconds,
        "median_seconds":summary, "comparisons":comparisons, "runs":rows,
        "scope":"Active section after training: checkpoint save, export, CPU reload or retained GPU, full simulation and report persistence, model/optimizer readiness for next training. Data loading and initial GPU training-state reconstruction excluded and shared. No fitting. No prepared training batch-cache rebuild included. Prediction timing is a subset of simulation; export substage timings are subsets of export. All CUDA timings synchronized; GPU context and inference shape warmed equally before timing. Alternating arm order. Resident adapter preserves CPU preprocessing and ranking, transfers inputs and scores once per forecast. Training RNG restored after evaluation; resident model and optimizer tensor pointers verified unchanged."}
    args.output.parent.mkdir(parents=True, exist_ok=True)
    args.output.write_text(json.dumps(output, indent=2), encoding="utf-8")
    print(json.dumps({"report":str(args.output), "median_seconds":summary, "comparisons":comparisons}), flush=True)


if __name__ == "__main__":
    main()
