"""Scratch persistence profiler and equivalent-output optimization prototypes.

Loads one recent model, reads prepared history, and simulates once outside the
timed region. Each variant persists that same result in a fresh temporary run.
No training, database writes, or changes to application persistence code.
"""
from __future__ import annotations

import argparse
import ast
from collections import defaultdict
from contextlib import ExitStack, contextmanager
import cProfile
from dataclasses import replace
import inspect
import json
from pathlib import Path
import pstats
import shutil
from statistics import median
from tempfile import TemporaryDirectory
import textwrap
from time import perf_counter
from unittest.mock import patch

from benchmark_simulation_device import prepare
from stockguidance.artifacts.loading import load_artifact
from stockguidance.market_data import atomic
from stockguidance.reporting.documents import load_report
from stockguidance.runs import contracts, service as run_service
from stockguidance.runs import RunConfig, RunDirectoryService, RunOperation
from stockguidance.simulation import persistence
from stockguidance.simulation.engine import simulate
from stockguidance.simulation.score_source import FixedModelScores


class Breakdown:
    """Exclusive times add up; inclusive parent/child times must not be added."""
    def __init__(self):
        self.data = defaultdict(lambda: {"calls":0, "inclusive_seconds":0.0, "exclusive_seconds":0.0})
        self.stack = []

    def wrap(self, name, function):
        def measured(*args, **kwargs):
            frame = [perf_counter(), 0.0]
            self.stack.append(frame)
            try:
                return function(*args, **kwargs)
            finally:
                elapsed = perf_counter()-frame[0]
                self.stack.pop()
                row = self.data[name]
                row["calls"] += 1
                row["inclusive_seconds"] += elapsed
                row["exclusive_seconds"] += elapsed-frame[1]
                if self.stack:
                    self.stack[-1][1] += elapsed
        return measured

    @contextmanager
    def instrument(self):
        with ExitStack() as stack:
            targets = [
                (persistence,"simulation_payload","report.build"),
                (persistence,"simulation_settings","report.settings"),
                (persistence,"_sections","manifest.build_sections"),
                (persistence,"encode_json","report.json_encode"),
                (persistence,"atomic_write","report.atomic_write"),
                (run_service,"_safe_json_load","manifest.read_and_parse_json"),
                (run_service,"encode_json","manifest.json_encode"),
                (run_service,"atomic_write","manifest.atomic_write"),
                (run_service,"_file_sha256","model.file_hash"),
                (atomic.os,"fsync","files.fsync"),
                (contracts.RunManifest,"__post_init__","manifest.validate_and_normalize"),
                (contracts.RunManifest,"to_mapping","manifest.to_mapping"),
                (RunDirectoryService,"_replace","manifest.lock_compare_and_commit"),
                (RunDirectoryService,"_write_manifest","manifest.write"),
                (RunDirectoryService,"_read","manifest.read_with_parents"),
                (RunDirectoryService,"register_file","service.register_file"),
                (RunDirectoryService,"register_external","service.register_external"),
                (RunDirectoryService,"update_sections","service.update_sections"),
                (RunDirectoryService,"complete","service.complete"),
            ]
            for owner, attribute, label in targets:
                stack.enter_context(patch.object(owner, attribute, self.wrap(label, getattr(owner, attribute))))
            decode = contracts.RunManifest.__dict__["from_mapping"].__func__
            stack.enter_context(patch.object(contracts.RunManifest,"from_mapping",classmethod(self.wrap("manifest.decode",decode))))
            yield


def normalize_once_prototype():
    """Remove only discarded normalization calls from a scratch method copy.

    Keep the subsequent normalization whose returned values are actually stored.
    This still validates/redacts/copies every field, without walking it twice.
    AST shape checks deliberately fail if the production implementation changes.
    """
    class RemoveDiscardedNormalization(ast.NodeTransformer):
        removed = 0
        def visit_Expr(self, node):
            if isinstance(node.value,ast.Call) and isinstance(node.value.func,ast.Name) and node.value.func.id in {"_sanitize","sanitize_settings"}:
                self.removed += 1
                return None
            return self.generic_visit(node)
        def visit_If(self, node):
            node = self.generic_visit(node)
            return node if node.body else None
    tree = ast.parse(textwrap.dedent(inspect.getsource(contracts.RunManifest.__post_init__)))
    edit = RemoveDiscardedNormalization()
    tree = ast.fix_missing_locations(edit.visit(tree))
    assert edit.removed in (0, 2), "Production normalization changed; inspect prototype again"
    namespace = dict(vars(contracts))
    exec(compile(tree,"<scratch-normalize-once>","exec"),namespace)
    return namespace["__post_init__"]


def coalesced_persist(service, handle, result, artifact_id):
    """Prototype one final atomic manifest commit; retain locking and schemas."""
    current = service.read(handle.run_id)
    assert current.status is contracts.RunStatus.RUNNING and result.complete
    report = persistence.simulation_payload(result,schema="stockguidance-simulation-2")
    persistence.atomic_write(handle.reports_directory/"simulation.json",persistence.encode_json(report))
    references = (*current.artifacts,
        contracts.ArtifactReference("model","artifact",run_service._file_sha256(handle.artifacts_directory/"model.sgmodel"),relative_path="artifacts/model.sgmodel"),
        contracts.ArtifactReference("model-0","artifact",artifact_id,external_reference="saved-or-run-model"))
    sections = persistence._sections(result,report)
    values = {name:dict(getattr(current,name))|dict(value) for name,value in sections.items()}
    now = service._clock()
    updated = replace(current, resolved_configuration=dict(current.resolved_configuration or {})|persistence.simulation_settings(result.request,result.score_policy.policy.value),
        artifacts=references, **values, status=contracts.RunStatus.COMPLETED, report_state=contracts.ReportState.COMPLETE,
        timestamps=replace(current.timestamps,finished_at=now,updated_at=now))
    service._replace(handle.run_id,updated,expected=current)
    return report


def make_run(root, depth, clock, model):
    service = RunDirectoryService(root,project=root,clock=lambda:clock)
    parent = None
    for index in range(depth):
        ancestor = service.create(RunConfig(RunOperation.SWEEP if index == 0 else RunOperation.SIMULATION,{},parent),run_id=f"parent{index}",provenance={})
        parent = ancestor.run_id
    handle = service.create(RunConfig(RunOperation.TRIAL,{"benchmark":True},parent),run_id="epoch-500",provenance={})
    service.start(handle.run_id)
    (handle.artifacts_directory/"model.sgmodel").hardlink_to(model)
    return service,handle


def persist(service, handle, result, artifact_id, combined):
    if combined:
        return coalesced_persist(service,handle,result,artifact_id)
    service.register_file(handle.run_id,name="model",relative_path="artifacts/model.sgmodel")
    return persistence.persist_simulation_result(service,handle,result,artifact_ids=(artifact_id,))


def verify_normalization(prototype, sample):
    changed = dict(identity={"password":"fixture-secret","note":"token=fixture-value","nested":[{"x":1.25}]})
    expected = replace(sample,**changed).to_mapping()
    with patch.object(contracts.RunManifest,"__post_init__",prototype):
        assert replace(sample,**changed).to_mapping() == expected
        for invalid in (float("nan"),object()):
            try:
                replace(sample,identity={"invalid":invalid})
            except ValueError:
                pass
            else:
                raise AssertionError("Normalization prototype accepted invalid data")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--artifact",type=Path)
    parser.add_argument("--dbinfo",type=Path,default=Path("dbinfo.id"))
    parser.add_argument("--data-root",type=Path,default=Path("data"))
    parser.add_argument("--repeats",type=int,default=3)
    parser.add_argument("--parent-depth",type=int,default=3)
    parser.add_argument("--output",type=Path,required=True)
    args = parser.parse_args()
    if args.repeats < 1 or args.parent_depth < 0:
        parser.error("Use positive repeats and nonnegative parent depth")
    path = args.artifact or next(p for p in sorted(Path("runs").rglob("pre-evaluation.sgmodel"),key=lambda p:p.stat().st_mtime,reverse=True)
        if (p.parent.parent/"reports/simulation.json").is_file())
    saved = json.loads((path.parent.parent/"reports/simulation.json").read_text())
    manifest = json.loads((path.parent.parent/"manifest.json").read_text())
    start = perf_counter()
    artifact = load_artifact(path)
    request,boundary,calendar,signals,prices,spy = prepare(artifact,saved,manifest,args.dbinfo,args.data_root)
    # The persisted result is the same fixed-model simulation used by the device benchmark.
    from stockguidance.artifacts.contracts import ArtifactReference
    scores = FixedModelScores(ArtifactReference(path,artifact.artifact_id),signals)
    result = simulate(request,boundary,calendar,scores,prices,spy_prices=spy)
    assert result.successful and result.complete
    preparation_seconds = perf_counter()-start
    prototype = normalize_once_prototype()
    variants = ("current","normalize_once","one_commit","combined")
    rows,reference_report,reference_manifest = [],None,None
    clock = result.execution_audit_cutoff
    with TemporaryDirectory(prefix="stockguidance-persistence-benchmark-") as folder:
        root = Path(folder)
        model = root/"source.sgmodel"
        shutil.copyfile(path,model)
        for iteration in range(args.repeats):
            order = variants[iteration%len(variants):]+variants[:iteration%len(variants)]
            for variant in order:
                service,handle = make_run(root/f"{iteration}-{variant}",args.parent_depth,clock,model)
                verify_normalization(prototype,service.read(handle.run_id))
                breakdown = Breakdown()
                with ExitStack() as stack:
                    if variant in ("normalize_once","combined"):
                        stack.enter_context(patch.object(contracts.RunManifest,"__post_init__",prototype))
                    stack.enter_context(breakdown.instrument())
                    started = perf_counter()
                    report = persist(service,handle,result,artifact.artifact_id,variant in ("one_commit","combined"))
                    elapsed = perf_counter()-started
                # Verification uses unmodified production readers outside the timer.
                final_manifest = service.validate(handle.run_id).to_mapping()
                report_bytes = (handle.reports_directory/"simulation.json").read_bytes()
                assert load_report(handle.reports_directory/"simulation.json").payload == json.loads(report_bytes)
                if reference_report is None:
                    reference_report,reference_manifest = report_bytes,final_manifest
                else:
                    assert report_bytes == reference_report, "Prototype changed saved report bytes"
                    assert final_manifest == reference_manifest, "Prototype changed final manifest content"
                row = {"variant":variant,"iteration":iteration+1,"seconds":elapsed,"breakdown":dict(breakdown.data),
                    "report_bytes":len(report_bytes),"manifest_bytes":handle.manifest_path.stat().st_size,
                    "identical_report_bytes_and_manifest":True}
                rows.append(row)
                print(json.dumps({"variant":variant,"iteration":iteration+1,"seconds":elapsed}),flush=True)
        # A separate profiled baseline identifies Python hot functions; do not
        # mix its profiler-inflated timings into the measured comparisons.
        service,handle = make_run(root/"profile",args.parent_depth,clock,model)
        profile = cProfile.Profile()
        profile.runcall(persist,service,handle,result,artifact.artifact_id,False)
        stats = pstats.Stats(profile)
        hot = [{"function":f"{Path(key[0]).name}:{key[1]}:{key[2]}","primitive_calls":value[0],"total_calls":value[1],"self_seconds":value[2],"cumulative_seconds":value[3]}
            for key,value in sorted(stats.stats.items(),key=lambda pair:pair[1][2],reverse=True)[:25]]
    summary = {variant:{"median_seconds":median(r["seconds"] for r in rows if r["variant"] == variant),
        "median_exclusive_breakdown":{label:median(r["breakdown"].get(label,{}).get("exclusive_seconds",0) for r in rows if r["variant"] == variant)
            for label in sorted({k for r in rows if r["variant"] == variant for k in r["breakdown"]})}} for variant in variants}
    output = {"source_artifact":str(path.resolve()),"ticker_count":len(request.features.ticker_ids),"forecast_count":len(result.forecasts),
        "parent_depth":args.parent_depth,"preparation_and_simulation_seconds_excluded":preparation_seconds,
        "summary":summary,"runs":rows,"separate_cprofile_hot_functions":hot,
        "scope":"Same 5-session fixed-model result as the device benchmark. Timed: local 163MB artifact hash/registration and complete persist_simulation_result workflow. Parent containers mimic sweep depth. Prototypes are scratch patches only. Reports byte-identical; final manifests identical under original validators, including redaction probes. Atomic fsync, optimistic locking, model hashes and all evidence retained. one_commit intentionally changes intermediate durable lifecycle: one final manifest write instead of staged updates. Exclusive times add up apart from uninstrumented overhead; inclusive times overlap. Data loading, simulation, run creation, model copying, verification, and separate cProfile excluded. Temporary files deleted on completion."}
    args.output.parent.mkdir(parents=True,exist_ok=True)
    args.output.write_text(json.dumps(output,indent=2),encoding="utf-8")
    print(json.dumps({"report":str(args.output),"summary":summary}),flush=True)


if __name__ == "__main__":
    main()
