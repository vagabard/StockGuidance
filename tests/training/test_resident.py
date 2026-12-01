from dataclasses import replace
from datetime import date,timedelta

import numpy as np
import pytest
import torch

from stockguidance.artifacts.loading import load_artifact
from stockguidance.calendar.decisions import DecisionTiming
from stockguidance.calendar.exchange import ExchangeCalendar
from stockguidance.config.source import SourceIdentity,PriceAdjustment
from stockguidance.config.training import decode_training_configuration
from stockguidance.datasets.prepared import PreparedHistory,ArrayTrainingDataset
from stockguidance.features.specification import FeatureSpecV2,SignalMode
from stockguidance.preprocessing import PreprocessingSpec,fit_training_preprocessing
from stockguidance.models.specification import ModelSpec
from stockguidance.targets.specification import TargetSpecV2,TargetKind
from stockguidance.training.batches import make_loader
from stockguidance.training.checkpoints import checkpoint_identity
from stockguidance.training.configuration import BatchStorage,DeviceChoice,TrainingConfig
from stockguidance.training.resident import _plan,_estimate,_build_resident_sources,prepare_batch_sources
from stockguidance.training.service import train_model


@pytest.fixture
def history():
	calendar = ExchangeCalendar("XNYS",date(2024,1,1),date(2024,12,31))
	sessions = calendar.sessions(date(2024,4,1),date(2024,6,30))[:50]
	rng = np.random.default_rng(17)
	closes = np.exp(np.cumsum(rng.normal(0,.01,(50,3)),axis=0))+10
	features = FeatureSpecV2((17,3,29),4,("price_zscore_2","raw_volume","log_close"),adjustment=PriceAdjustment.UNADJUSTED)
	return PreparedHistory(SourceIdentity("fixture","daily","us","all",PriceAdjustment.UNADJUSTED),calendar,sessions,features,
		TargetSpecV2(kind=TargetKind.RETURN_ZSCORE_PER_TICKER,rolling_window_sessions=20),
		{"close":closes,"price_zscore_2":rng.normal(size=(50,3)),"raw_volume":rng.uniform(100,200,(50,3)),"open":closes*.99},
		np.zeros((50,3),dtype=np.uint16),{}, {})


def cases(history,indices=range(26,32),cutoff=36):
	s = history.sessions
	decisions = tuple(DecisionTiming(s[i-1],s[i],s[i+1],s[i].closes_at-timedelta(minutes=30)) for i in indices)
	return history.dataset(decisions,s[cutoff].closes_at)


def resident(dataset,config=TrainingConfig(batch_size=2)):
	return _build_resident_sources((_plan(dataset),),config,torch.device("cpu"))[0]


@pytest.mark.parametrize("target",[TargetSpecV2(),TargetSpecV2(kind=TargetKind.RETURN_ZSCORE_PER_TICKER,rolling_window_sessions=20),TargetSpecV2(kind=TargetKind.RETURN_ZSCORE_CROSS_SECTIONAL)])
@pytest.mark.parametrize("normalization",["none","standard","min_max"])
def test_resident_inputs_and_labels_match_existing_float32_cases_exactly(history,target,normalization):
	history = replace(history,target=target)
	dataset = cases(history)
	dataset = dataset.with_preprocessing(fit_training_preprocessing(dataset,PreprocessingSpec(normalization,normalization)))
	source = resident(dataset)
	assert source.mode == ("history_views" if normalization == "none" else "materialized_cases")
	for i in range(len(dataset.eligible)):
		x,y = dataset.case_arrays(i)
		torch.testing.assert_close(source.inputs[i],torch.tensor(x,dtype=torch.float32),rtol=0,atol=0)
		torch.testing.assert_close(source.targets[i],torch.tensor(y,dtype=torch.float32),rtol=0,atol=0)


@pytest.mark.parametrize("channels,signal",[(('relative_close',),SignalMode.PREVIOUS_CLOSE),(('price_zscore_2','entry_open_return'),SignalMode.ENTRY_OPEN)])
def test_derived_features_are_built_once_and_reused(history,channels,signal,monkeypatch):
	history = replace(history,features=replace(history.features,channels=channels,signal_mode=signal))
	dataset = cases(history)
	source = resident(dataset)
	assert source.mode == "materialized_cases"
	assert history.timings["materialized_cases"] == len(dataset.eligible)
	monkeypatch.setattr(ArrayTrainingDataset,"case_arrays",lambda *args:pytest.fail("Resident epochs rebuilt a case"))
	monkeypatch.setattr(PreparedHistory,"target_arrays",lambda *args:pytest.fail("Resident epochs rebuilt targets"))
	for _ in range(3):
		assert sum(len(y) for _,y in source.loader(torch.Generator().manual_seed(0),shuffle=False)) == len(dataset.eligible)


def test_shared_history_and_chronological_batches_use_same_storage_and_never_rebuild(history,monkeypatch):
	training,evaluation = cases(history),cases(history,range(32,35))
	config = TrainingConfig(batch_size=2,shuffle=False)
	plans = (_plan(training),_plan(evaluation))
	first,second = _build_resident_sources(plans,config,torch.device("cpu"))
	assert first.inputs.untyped_storage().data_ptr() == second.inputs.untyped_storage().data_ptr()
	for x,y in first.loader(torch.Generator(),shuffle=False):
		assert x.untyped_storage().data_ptr() == first.inputs.untyped_storage().data_ptr()
		assert y.untyped_storage().data_ptr() == first.targets.untyped_storage().data_ptr()
	base_bytes = len(history.sessions)*3*3*4
	assert first.inputs.untyped_storage().nbytes() == base_bytes
	assert _estimate(plans,config) == (base_bytes+9*3*4,0)
	monkeypatch.setattr(PreparedHistory,"feature_array",lambda *args:pytest.fail("Resident epoch rebuilt inputs"))
	monkeypatch.setattr(PreparedHistory,"target_arrays",lambda *args:pytest.fail("Resident epoch rebuilt targets"))
	assert len(list(first.loader(torch.Generator(),shuffle=False))) == 3
	assert len(list(second.loader(torch.Generator(),shuffle=False))) == 2


@pytest.mark.parametrize("shuffle",[False,True])
def test_resident_order_and_generator_state_match_streaming_across_epochs(history,shuffle):
	dataset = cases(history)
	config = TrainingConfig(batch_size=4,shuffle=shuffle)
	source = resident(dataset,config)
	left,right = torch.Generator().manual_seed(17),torch.Generator().manual_seed(17)
	stream = make_loader(dataset,config,left,shuffle=shuffle)
	loaded = source.loader(right,shuffle=shuffle)
	for _ in range(3):
		for a,b in zip(stream,loaded,strict=True):
			assert all(torch.equal(x,y) for x,y in zip(a,b))
		assert torch.equal(left.get_state(),right.get_state())


def test_nonadjacent_decisions_and_immature_targets_preserve_selection(history):
	dataset = cases(history,(26,28,31),cutoff=31)
	source = resident(dataset)
	assert source.mode == "materialized_cases"
	assert len(source.targets) == 2
	for i in range(2):
		x,y = dataset.case_arrays(i)
		assert torch.equal(source.inputs[i],torch.tensor(x,dtype=torch.float32))
		assert torch.equal(source.targets[i],torch.tensor(y,dtype=torch.float32))


@pytest.mark.parametrize("mode",[BatchStorage.AUTO,BatchStorage.GPU])
def test_memory_budget_is_checked_before_resident_allocation(history,monkeypatch,mode):
	from stockguidance.training import resident as module
	monkeypatch.setattr(torch.cuda,"mem_get_info",lambda device:(4*1024**3,8*1024**3))
	monkeypatch.setattr(module,"_build_resident_sources",lambda *args:pytest.fail("Budget failure allocated resident data"))
	config = TrainingConfig(batch_storage=mode,gpu_data_max_bytes=1)
	if mode is BatchStorage.GPU:
		with pytest.raises(MemoryError,match="GPU data budget"):
			prepare_batch_sources((cases(history),),config,torch.device("cuda"))
	else:
		sources,report = prepare_batch_sources((cases(history),),config,torch.device("cuda"))
		assert sources[0].inputs is None and report["selected"] == "streaming"
		assert report["budget_bytes"] == 1


def test_auto_oom_falls_back_and_forced_gpu_fails(history,monkeypatch):
	from stockguidance.training import resident as module
	monkeypatch.setattr(torch.cuda,"mem_get_info",lambda device:(4*1024**3,8*1024**3))
	cleared = []
	monkeypatch.setattr(torch.cuda,"empty_cache",lambda:cleared.append(True))
	def out_of_memory(*args):
		raise torch.OutOfMemoryError("fixture resident allocation failed")
	monkeypatch.setattr(module,"_build_resident_sources",out_of_memory)
	monkeypatch.setattr(module,"_build_chunked_sources",lambda *args: None)
	_,report = prepare_batch_sources((cases(history),),TrainingConfig(),torch.device("cuda"))
	assert cleared == [True] and report["selected"] == "streaming"
	with pytest.raises(torch.OutOfMemoryError):
		prepare_batch_sources((cases(history),),TrainingConfig(batch_storage=BatchStorage.GPU),torch.device("cuda"))


def test_cpu_and_explicit_streaming_do_not_query_gpu_memory(history,monkeypatch):
	monkeypatch.setattr(torch.cuda,"mem_get_info",lambda *args:pytest.fail("Streaming queried GPU memory"))
	_,report = prepare_batch_sources((cases(history),),TrainingConfig(),torch.device("cpu"))
	assert report["selected"] == "streaming"
	_,report = prepare_batch_sources((cases(history),),TrainingConfig(batch_storage=BatchStorage.STREAMING),torch.device("cuda"))
	assert report["selected"] == "streaming"
	with pytest.raises(ValueError,match="requires CUDA"):
		prepare_batch_sources((cases(history),),TrainingConfig(batch_storage=BatchStorage.GPU),torch.device("cpu"))


def test_storage_settings_decode_and_do_not_change_checkpoint_identity():
	default = TrainingConfig()
	config = decode_training_configuration({"batch_storage":"gpu","gpu_data_max_bytes":1024},{})
	assert config.batch_storage is BatchStorage.GPU and config.gpu_data_max_bytes == 1024
	assert checkpoint_identity(default,"revision",device="cuda",precision="fp32",framework_version="fixture") == checkpoint_identity(config,"revision",device="cuda",precision="fp32",framework_version="fixture")
	for budget in (0,-1,True):
		with pytest.raises(ValueError):
			replace(default,gpu_data_max_bytes=budget)


@pytest.mark.parametrize("normalization",["none","standard"])
def test_legacy_sample_datasets_cache_exact_existing_values(training,normalization):
	from stockguidance.datasets.numpy_arrays import training_arrays
	dataset,_,config = training
	if normalization != "none":
		dataset = dataset.with_preprocessing(fit_training_preprocessing(dataset,PreprocessingSpec(normalization,normalization)))
	source = resident(dataset,config)
	x,y = training_arrays(dataset)
	assert source.mode == "materialized_cases"
	assert torch.equal(source.inputs,torch.from_numpy(x).float())
	assert torch.equal(source.targets,torch.from_numpy(y).float())


@pytest.mark.skipif(not torch.cuda.is_available(),reason="CUDA required for resident training integration")
def test_gpu_training_reuses_cache_for_epochs_and_final_evaluations(history,tmp_path,monkeypatch):
	from stockguidance.training import resident as module
	dataset,evaluation = cases(history,range(26,31),cutoff=31),cases(history,range(32,35))
	config = TrainingConfig(model=ModelSpec(hidden_widths=(4,)),device=DeviceChoice.CUDA,batch_storage=BatchStorage.GPU,epochs=2,batch_size=2)
	build = module._build_resident_sources
	calls = []
	def prepare(*args):
		calls.append(True)
		sources = build(*args)
		monkeypatch.setattr(PreparedHistory,"target_arrays",lambda *args:pytest.fail("Training rebuilt resident targets"))
		return sources
	monkeypatch.setattr(module,"_build_resident_sources",prepare)
	result = train_model(dataset,config,tmp_path/"model.sgmodel",evaluation=evaluation)
	assert calls == [True]
	assert result.batch_storage["selected"] == "gpu"
	assert result.batch_storage["modes"] == ["history_views","history_views"]
	assert result.final_training_timing.samples == len(dataset.eligible)
	assert result.evaluation_timing.samples == len(evaluation.eligible)
	assert load_artifact(result.artifact).metadata.semantics.features.ticker_ids == (17,3,29)


@pytest.mark.skipif(not torch.cuda.is_available(),reason="CUDA required for storage parity and resume")
def test_gpu_storage_preserves_training_results_and_checkpoint_resume(history,tmp_path):
	dataset = cases(history)
	config = TrainingConfig(model=ModelSpec(hidden_widths=(4,)),device=DeviceChoice.CUDA,batch_storage=BatchStorage.GPU,epochs=4,batch_size=2,shuffle=True,learning_rate=0.001,seed=0)
	full = train_model(dataset,config,tmp_path/"full.sgmodel")
	streamed = train_model(dataset,replace(config,batch_storage=BatchStorage.STREAMING),tmp_path/"streamed.sgmodel")
	train_model(dataset,replace(config,epochs=2),tmp_path/"first.sgmodel",checkpoint_path=tmp_path/"checkpoint.pt")
	resumed = train_model(dataset,config,tmp_path/"resumed.sgmodel",resume_from=tmp_path/"checkpoint.pt")
	full_state = load_artifact(full.artifact).model.state_dict()
	stream_state = load_artifact(streamed.artifact).model.state_dict()
	resume_state = load_artifact(resumed.artifact).model.state_dict()
	for name,value in full_state.items():
		torch.testing.assert_close(value,stream_state[name],rtol=1e-5,atol=1e-6)
		assert torch.equal(value,resume_state[name])
	assert full.training_mae == pytest.approx(streamed.training_mae,rel=1e-6)
	assert full.artifact.artifact_id == resumed.artifact.artifact_id


@pytest.mark.skipif(not torch.cuda.is_available(), reason="CUDA required for resident simulation session")
def test_simulation_session_keeps_gpu_model_optimizer_and_batches(history, tmp_path, monkeypatch):
	from stockguidance.training import service
	from stockguidance.training.session import TrainingSession
	dataset = cases(history)
	config = TrainingConfig(model=ModelSpec(hidden_widths=(4,)), device=DeviceChoice.CUDA,
		batch_storage=BatchStorage.GPU, epochs=4, batch_size=2, shuffle=True, learning_rate=0.001, seed=0)
	full = train_model(dataset, config, tmp_path / "full.sgmodel")
	prepare = service.prepare_batch_sources
	calls = []
	def prepare_once(*args):
		calls.append(True)
		return prepare(*args)
	monkeypatch.setattr(service, "prepare_batch_sources", prepare_once)
	monkeypatch.setattr(service, "export_artifact", lambda *args: pytest.fail("Simulation exported a model"))
	monkeypatch.setattr(service, "save_checkpoint", lambda *args, **kwargs: pytest.fail("Simulation saved a checkpoint"))
	session = TrainingSession()
	first = train_model(dataset, replace(config, epochs=2), tmp_path / "unused", session=session)
	model, optimizer, sources = session.state["model"], session.state["optimizer"], session.state["sources"]
	assert next(model.parameters()).is_cuda
	session.expected_epoch = 2
	final = train_model(dataset, config, tmp_path / "unused", session=session)
	assert calls == [True]
	assert final.resident_model.model is first.resident_model.model is model
	assert session.state["optimizer"] is optimizer and session.state["sources"] is sources
	assert final.batch_storage["selected"] == "gpu"
	for name, value in load_artifact(full.artifact).model.state_dict().items():
		assert torch.equal(value, model.state_dict()[name].cpu())
	assert not (tmp_path / "unused").exists()


@pytest.mark.parametrize("kind", [TargetKind.RETURN_ZSCORE_CROSS_SECTIONAL, TargetKind.RETURN_ZSCORE_PER_TICKER])
def test_sparse_transformed_targets_never_unmask_missing_closes(history, kind):
	from stockguidance.features.specification import MissingHistoryPolicy
	from stockguidance.training.losses import loss_batch
	from stockguidance.training.configuration import LossSpec
	fields = {k:v.copy() for k,v in history.fields.items()}
	fields["close"][27,1:] = np.nan
	h = replace(history, fields=fields, features=replace(history.features, missing_history=MissingHistoryPolicy.ZERO_FILL), target=TargetSpecV2(kind=kind, rolling_window_sessions=20 if kind is TargetKind.RETURN_ZSCORE_PER_TICKER else None))
	dataset = cases(h, range(26,27))
	y = h.target_arrays(dataset.decisions[0])[1]
	assert np.isnan(y[1:]).all()
	assert np.isfinite(y[0])
	source = resident(dataset)
	outputs = torch.zeros_like(source.targets, requires_grad=True)
	batch = loss_batch(outputs, source.targets, LossSpec())
	batch.loss.backward()
	assert batch.value_count == 1
	assert (outputs.grad[:,1:] == 0).all()


def test_auto_reclaims_previous_fit_cuda_cache_before_falling_back(history, monkeypatch):
	from stockguidance.training import resident as module
	dataset = cases(history)
	calls = []
	free = iter(((4, 1024**3), (1024**3, 1024**3)))
	monkeypatch.setattr(torch.cuda, "mem_get_info", lambda device: next(free))
	monkeypatch.setattr(torch.cuda, "empty_cache", lambda: calls.append("reclaim"))
	monkeypatch.setattr(torch.cuda, "synchronize", lambda device: None)
	def build(plans, config, device):
		calls.append("upload")
		return (module.BatchSource(dataset, config, "materialized_cases"),)
	monkeypatch.setattr(module, "_build_resident_sources", build)
	_, report = prepare_batch_sources((dataset,), TrainingConfig(), torch.device("cuda"))
	assert calls == ["reclaim", "upload"]
	assert report["selected"] == "gpu"
	assert report["free_bytes_before_cache_release"] == 4
	assert report["free_bytes"] == 1024**3


@pytest.mark.parametrize("shuffle,decay", [(False,1.0),(True,1.0),(False,0.8)])
@pytest.mark.parametrize("capacity", [1,3,6])
def test_chunked_batches_preserve_sample_values_masks_counts_and_sampler_state(history, shuffle, decay, capacity):
	from stockguidance.training.chunked import ChunkCache
	from stockguidance.features.specification import MissingHistoryPolicy
	from stockguidance.training.resident import BatchSource
	fields = {key:value.copy() for key,value in history.fields.items()}
	fields["close"][27,1] = np.nan
	history = replace(history, fields=fields, target=TargetSpecV2(), features=replace(history.features,
		channels=("relative_close","present"), missing_history=MissingHistoryPolicy.ZERO_FILL))
	dataset = cases(history)
	dataset = dataset.with_preprocessing(fit_training_preprocessing(dataset, PreprocessingSpec("standard","standard")))
	config = TrainingConfig(batch_size=4, shuffle=shuffle, recency_decay=decay)
	report = {"chunk_uploads":0}
	cache = ChunkCache(capacity, dataset.history.features.input_size, 3, torch.device("cpu"), report)
	source = BatchSource(dataset, config, "chunked_cases", chunk_cache=cache)
	left,right = torch.Generator().manual_seed(17),torch.Generator().manual_seed(17)
	stream = make_loader(dataset,config,left,shuffle=shuffle,training=True)
	loaded = source.loader(right,shuffle=shuffle,training=True)
	for _ in range(3):
		before = report["chunk_uploads"]
		# Chunk-local batching changes order and may add a short batch at each
		# boundary, but must retain every sampled row and its missing labels.
		expected = list(stream)
		actual = [(x.clone(), y.clone()) for x, y in loaded]
		def ordered_rows(batches):
			x = torch.cat([batch[0].clone() for batch in batches])
			y = torch.cat([batch[1].clone() for batch in batches])
			order = sorted(range(len(x)), key=lambda i: tuple(x[i].tolist()))
			return x[order], y[order]
		for x,y in zip(ordered_rows(expected), ordered_rows(actual)):
			torch.testing.assert_close(x,y,rtol=0,atol=0,equal_nan=True)
		assert report["chunk_uploads"]-before <= (len(dataset.eligible)+capacity-1)//capacity
		assert torch.equal(left.get_state(),right.get_state())
	if capacity == 6:
		assert report["chunk_uploads"] == 1


def test_training_finishes_each_chunk_before_switching(history):
	from stockguidance.training.chunked import ChunkCache, ChunkBatchLoader
	dataset = cases(history)
	cache = ChunkCache(3, history.features.input_size, 3, torch.device("cpu"), {"chunk_uploads": 0})
	indices = [[4, 0], [3, 2], [5, 1]]
	loader = ChunkBatchLoader(cache, dataset, indices, 2, group_by_chunk=True)
	assert list(loader._batches()) == [[4, 3], [5], [0, 2], [1]]
	# Recency draws may repeat samples; grouping must preserve repetitions.
	loader = ChunkBatchLoader(cache, dataset, [[4, 0], [4, 1]], 2, group_by_chunk=True)
	assert list(loader._batches()) == [[4, 4], [0, 1]]
	loader = ChunkBatchLoader(cache, dataset, indices, 2, group_by_chunk=False)
	assert list(loader._batches()) == indices


def test_chunk_cache_replaces_only_on_miss_and_shares_training_evaluation(history, monkeypatch):
	from stockguidance.training.chunked import ChunkCache
	from stockguidance.training.resident import BatchSource
	dataset = cases(history)
	config = TrainingConfig(batch_size=2,shuffle=False)
	report = {"chunk_uploads":0}
	cache = ChunkCache(3, history.features.input_size, 3, torch.device("cpu"), report)
	source = BatchSource(dataset,config,"chunked_cases",chunk_cache=cache)
	loader = iter(source.loader(torch.Generator(),shuffle=False))
	x,y = next(loader)
	assert report["chunk_uploads"] == 1
	assert x.untyped_storage().data_ptr() == cache.inputs.untyped_storage().data_ptr()
	x,y = next(loader)
	assert report["chunk_uploads"] == 2
	# A cache hit must not reconstruct or re-upload any samples.
	original = dataset.case_arrays
	monkeypatch.setattr(ArrayTrainingDataset,"case_arrays",lambda *args: pytest.fail("Cache hit rebuilt samples"))
	x,y = next(loader)
	assert report["chunk_uploads"] == 2
	monkeypatch.undo()
	evaluation = cases(history,range(32,35))
	source = BatchSource(evaluation,config,"chunked_cases",chunk_cache=cache)
	next(iter(source.loader(torch.Generator(),shuffle=False)))
	assert cache.dataset is evaluation and report["chunk_uploads"] == 3


def test_chunk_capacity_respects_budget_and_batch_scratch(history):
	from stockguidance.training.resident import _build_chunked_sources
	dataset = cases(history)
	config = TrainingConfig(batch_size=2)
	row_bytes = (history.features.input_size+3)*4
	scratch = 2*(2*row_bytes+8)
	report = {}
	sources = _build_chunked_sources((_plan(dataset),),config,torch.device("cpu"),scratch+3*row_bytes+row_bytes-1,report)
	assert report["selected"] == "gpu_chunked" and report["chunk_capacity"] == 3
	assert sources[0].chunk_cache.capacity == 3
	assert report["chunk_bytes"]+report["chunk_scratch_bytes"] <= scratch+4*row_bytes-1
	assert _build_chunked_sources((_plan(dataset),),config,torch.device("cpu"),scratch+row_bytes-1,{}) is None


def test_evicted_chunks_reuse_prepared_samples(history, monkeypatch, capsys):
	from stockguidance.training.chunked import ChunkCache
	dataset = cases(history)
	report = {"chunk_uploads": 0}
	cache = ChunkCache(3, history.features.input_size, 3, torch.device("cpu"), report)
	cache.ensure(dataset, 0)
	expected_inputs = cache.inputs.clone()
	expected_targets = cache.targets.clone()
	cache.ensure(dataset, 3)
	monkeypatch.setattr(ArrayTrainingDataset, "case_arrays", lambda *args: pytest.fail("Evicted chunk rebuilt samples"))
	cache.ensure(dataset, 0)
	torch.testing.assert_close(cache.inputs, expected_inputs)
	torch.testing.assert_close(cache.targets, expected_targets)
	assert report["chunk_uploads"] == 3
	assert report["chunk_preparation_seconds"] >= 0
	assert report["chunk_upload_seconds"] >= 0
	logs = capsys.readouterr().err
	assert "preparing chunk: samples=1-3/" in logs
	assert "uploading chunk:" in logs and "chunk ready:" in logs


@pytest.mark.skipif(not torch.cuda.is_available(), reason="CUDA required for chunked fallback integration")
def test_gpu_chunked_fallback_is_deterministic_and_resumes(history, tmp_path):
	from stockguidance.features.specification import MissingHistoryPolicy
	fields = {key:value.copy() for key,value in history.fields.items()}
	fields["close"][27,1] = np.nan
	history = replace(history,fields=fields,target=TargetSpecV2(),features=replace(history.features,
		channels=("relative_close","present"),missing_history=MissingHistoryPolicy.ZERO_FILL))
	dataset = cases(history)
	row_bytes = (history.features.input_size+3)*4
	budget = 2*(2*row_bytes+8)+2*row_bytes
	config = TrainingConfig(model=ModelSpec(hidden_widths=(4,)),device=DeviceChoice.CUDA,
		batch_storage=BatchStorage.AUTO,gpu_data_max_bytes=budget,epochs=3,batch_size=2,
		shuffle=True,learning_rate=0.001,seed=0)
	chunked = train_model(dataset,config,tmp_path/"chunked.sgmodel")
	assert chunked.batch_storage["selected"] == "gpu_chunked"
	assert chunked.batch_storage["chunk_capacity"] == 2
	assert chunked.batch_storage["chunk_uploads"] > 1
	repeated = train_model(dataset,config,tmp_path/"repeated.sgmodel")
	train_model(dataset,replace(config,epochs=1),tmp_path/"first.sgmodel",checkpoint_path=tmp_path/"chunk.pt")
	resumed = train_model(dataset,config,tmp_path/"resumed.sgmodel",resume_from=tmp_path/"chunk.pt")
	left = load_artifact(chunked.artifact).model.state_dict()
	for other in (repeated,resumed):
		for name,value in load_artifact(other.artifact).model.state_dict().items():
			torch.testing.assert_close(left[name],value,rtol=1e-5,atol=1e-6)
	assert chunked.training_mae == pytest.approx(repeated.training_mae,rel=1e-6)


def test_chunk_allocation_retries_smaller_window_after_oom(history,monkeypatch):
	from stockguidance.training import resident as module
	dataset = cases(history)
	config = TrainingConfig(batch_size=1)
	row_bytes = (history.features.input_size+3)*4
	capacities = []
	original = module.ChunkCache
	def allocate(capacity,*args):
		capacities.append(capacity)
		if capacity > 1:
			raise torch.OutOfMemoryError("fixture chunk allocation")
		return original(capacity,*args)
	monkeypatch.setattr(module,"ChunkCache",allocate)
	monkeypatch.setattr(torch.cuda,"empty_cache",lambda:None)
	report = {}
	sources = module._build_chunked_sources((_plan(dataset),),config,torch.device("cpu"),6*row_bytes+8,report)
	assert capacities == [4,2,1]
	assert report["chunk_capacity"] == 1
	assert sources[0].mode == "chunked_cases"
