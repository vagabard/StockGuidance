"""Fit-scoped GPU data with shared history views and deterministic batch order."""
from __future__ import annotations

from collections.abc import Iterable, Iterator
from dataclasses import dataclass
import sys
from time import perf_counter
from typing import Any, TYPE_CHECKING, cast

from stockguidance.datasets.prepared import ArrayTrainingDataset
from stockguidance.datasets.training import TrainingDataset
from stockguidance.features.specification import channel_key
from stockguidance.training.batches import make_loader, recency_sampler
from stockguidance.training.chunked import ChunkCache
from stockguidance.training.configuration import BatchStorage, TrainingConfig

if TYPE_CHECKING:
	import numpy as np
	from numpy.typing import NDArray
	import torch
	from torch import Tensor


TrainingCases = TrainingDataset | ArrayTrainingDataset


def _index_batch(indices: list[int]) -> list[int]:
	return indices


class SliceBatchLoader:
	def __init__(self, inputs: Tensor, targets: Tensor, config: TrainingConfig, generator: torch.Generator, shuffle: bool, sampler: Any = None) -> None:
		from torch.utils.data import DataLoader, Dataset
		self.inputs, self.targets, self.shuffle = inputs, targets, shuffle or sampler is not None
		# Reuse DataLoader's sampler and iterator seed consumption exactly. This
		# loader handles only small row indices; it never collates feature rows.
		self.indices = DataLoader(cast("Dataset[int]",range(len(targets))),batch_size=config.batch_size,
			shuffle=shuffle if sampler is None else False,sampler=sampler,generator=generator,num_workers=0,collate_fn=_index_batch)

	def __iter__(self) -> Iterator[tuple[Tensor, Tensor]]:
		import torch
		for indices in self.indices:
			if self.shuffle:
				rows = torch.tensor(indices,dtype=torch.long,device=self.inputs.device)
				yield self.inputs.index_select(0,rows),self.targets.index_select(0,rows)
			else:
				start, end = indices[0], indices[-1]+1
				yield self.inputs[start:end],self.targets[start:end]


@dataclass
class BatchSource:
	dataset: TrainingCases
	config: TrainingConfig
	mode: str = "streaming"
	inputs: Tensor | None = None
	targets: Tensor | None = None
	chunk_cache: ChunkCache | None = None

	def loader(self, generator: torch.Generator, *, shuffle: bool, training: bool = False) -> Iterable[tuple[Tensor, Tensor]]:
		if self.chunk_cache is not None:
			return self.chunk_cache.loader(self.dataset, self.config, generator, shuffle=shuffle, training=training)
		if self.inputs is None or self.targets is None:
			return make_loader(self.dataset,self.config,generator,shuffle=shuffle,training=training)
		sampler = recency_sampler(self.dataset,self.config,generator) if training and self.config.recency_sampling else None
		return SliceBatchLoader(self.inputs,self.targets,self.config,generator,shuffle,sampler)


@dataclass(frozen=True)
class _Plan:
	dataset: TrainingCases
	mode: str
	input_width: int
	ticker_count: int
	view_key: tuple[int, tuple[str, ...]] | None = None
	view_start: int = 0


def _plan(dataset: TrainingCases) -> _Plan:
	if not dataset.eligible:
		raise ValueError("Resident batches require eligible training cases")
	features = dataset.eligible[0].features.specification
	materialized = _Plan(dataset,"materialized_cases",features.input_size,len(features.ticker_ids))
	if not isinstance(dataset,ArrayTrainingDataset) or features.missing_history.value == "zero_fill":
		return materialized
	if dataset.preprocessing is not None:
		transform = dataset.preprocessing.input
		if any(transform.location) or any(value != 1 for value in transform.scale) or any(transform.constant):
			return materialized
	keys = tuple(channel_key(c) for c in features.feature_order)
	if any(key != "log_close" and key not in dataset.history.fields for key in keys):
		return materialized
	starts = tuple(dataset.history.position(case.timing.previous_session)+1-features.lookback_sessions for case in dataset.eligible)
	if any(b != a+1 for a,b in zip(starts,starts[1:])):
		return materialized
	if starts[0] < 0 or starts[-1]+features.lookback_sessions > len(dataset.history.sessions):
		raise ValueError("Prepared history omits the feature lookback")
	return _Plan(dataset,"history_views",features.input_size,len(features.ticker_ids),(id(dataset.history),keys),starts[0])


def _estimate(plans: tuple[_Plan,...], config: TrainingConfig) -> tuple[int,int]:
	resident = 0
	shared: set[tuple[int,tuple[str,...]]] = set()
	for plan in plans:
		count = len(plan.dataset.eligible)
		resident += count*plan.ticker_count*4
		if plan.view_key is None:
			resident += count*plan.input_width*4
		elif plan.view_key not in shared:
			assert isinstance(plan.dataset,ArrayTrainingDataset)
			resident += len(plan.dataset.history.sessions)*plan.ticker_count*len(plan.view_key[1])*4
			shared.add(plan.view_key)
	# Shuffled batches gather rows on the GPU; chronological slices are views.
	# The caller can still hold the previous gathered batch as the next one
	# is produced, so reserve two batches plus the small GPU index tensor.
	scratch = max((min(config.batch_size,len(p.dataset.eligible))*(2*(p.input_width+p.ticker_count)*4+8) for p in plans),default=0) if config.shuffle or config.recency_sampling else 0
	return resident,scratch


def _case_arrays(dataset: TrainingCases, index: int) -> tuple[NDArray[np.float64], NDArray[np.float64]]:
	import numpy as np
	if isinstance(dataset,ArrayTrainingDataset):
		return dataset.case_arrays(index)
	case = dataset.eligible[index]
	x = np.asarray(case.features.values,dtype=np.float64).reshape(1,-1)
	y = np.asarray(case.targets.transformed,dtype=np.float64).reshape(1,-1)
	if dataset.preprocessing is not None:
		x,y = dataset.preprocessing.transform_inputs(x),dataset.preprocessing.transform_outputs(y)
	return x[0],y[0]


def _build_resident_sources(plans: tuple[_Plan,...], config: TrainingConfig, device: torch.device) -> tuple[BatchSource,...]:
	import numpy as np
	import torch

	views: dict[tuple[int,tuple[str,...]],Tensor] = {}
	base_arrays: dict[tuple[int,tuple[str,...]],NDArray[np.float32]] = {}
	sources = []
	for plan in plans:
		dataset = plan.dataset
		count = len(dataset.eligible)
		if plan.view_key is not None:
			assert isinstance(dataset,ArrayTrainingDataset)
			if plan.view_key not in views:
				channels = [np.log(dataset.history.fields["close"]) if key == "log_close" else dataset.history.fields[key] for key in plan.view_key[1]]
				base_array = np.stack(channels,axis=-1).astype(np.float32)
				base_arrays[plan.view_key] = base_array
				base = torch.from_numpy(base_array).to(device)
				lookback = dataset.history.features.lookback_sessions
				views[plan.view_key] = base.unfold(0,lookback,1).permute(0,3,1,2).reshape(len(base)-lookback+1,-1)
			last = plan.view_start+count+dataset.history.features.lookback_sessions-1
			if not np.isfinite(base_arrays[plan.view_key][plan.view_start:last]).all():
				raise ValueError("Resident training inputs must be finite float32 values")
			inputs = views[plan.view_key][plan.view_start:plan.view_start+count]
		else:
			inputs = torch.empty((count,plan.input_width),dtype=torch.float32,device=device)
		targets = torch.empty((count,plan.ticker_count),dtype=torch.float32,device=device)
		for offset in range(0,count,config.batch_size):
			end = min(offset+config.batch_size,count)
			x_block = None if plan.view_key is not None else np.empty((end-offset,plan.input_width),dtype=np.float32)
			y_block = np.empty((end-offset,plan.ticker_count),dtype=np.float32)
			for row,index in enumerate(range(offset,end)):
				if x_block is None:
					assert isinstance(dataset,ArrayTrainingDataset)
					y = dataset.history.target_arrays(dataset.eligible[index].timing)[1].reshape(1,-1)
					if dataset.preprocessing is not None:
						y = dataset.preprocessing.transform_outputs(y)
					y_block[row] = y[0]
				else:
					x,y = _case_arrays(dataset,index)
					x_block[row],y_block[row] = x,y
			if np.isinf(y_block).any() or (x_block is not None and not np.isfinite(x_block).all()):
				raise ValueError("Resident training inputs and targets must be finite float32 values")
			if x_block is not None:
				inputs[offset:end].copy_(torch.from_numpy(x_block))
			targets[offset:end].copy_(torch.from_numpy(y_block))
		sources.append(BatchSource(dataset,config,plan.mode,inputs,targets))
	return tuple(sources)


def _build_chunked_sources(plans: tuple[_Plan, ...], config: TrainingConfig, device: torch.device, budget: int, report: dict[str, Any]) -> tuple[BatchSource, ...] | None:
	import torch
	width = plans[0].input_width
	tickers = plans[0].ticker_count
	if any(p.input_width != width or p.ticker_count != tickers for p in plans):
		raise ValueError("Chunked datasets must share input and output dimensions")
	row_bytes = (width+tickers)*4
	batch_rows = max(min(config.batch_size, len(p.dataset.eligible)) for p in plans)
	# Allow both the previous yielded batch and the next assembled batch, plus
	# GPU row indices. A single cache is shared by fitting and evaluation.
	scratch = batch_rows*(2*row_bytes+8)
	capacity = min(max(len(p.dataset.eligible) for p in plans), max(0, budget-scratch)//row_bytes)
	cache: ChunkCache | None
	while capacity > 0:
		try:
			cache = ChunkCache(capacity, width, tickers, device, report)
		except torch.OutOfMemoryError:
			cache = None
		else:
			report.update(selected="gpu_chunked", chunk_capacity=capacity, chunk_bytes=capacity*row_bytes,
				chunk_scratch_bytes=scratch, chunk_uploads=0, training_order="within_chunk", modes=["chunked_cases"]*len(plans))
			return tuple(BatchSource(p.dataset, config, "chunked_cases", chunk_cache=cache) for p in plans)
		torch.cuda.empty_cache()
		capacity //= 2
	return None


def prepare_batch_sources(datasets: tuple[TrainingCases,...], config: TrainingConfig, device: torch.device) -> tuple[tuple[BatchSource,...],dict[str,Any]]:
	import torch

	started = perf_counter()
	report: dict[str,Any] = {"requested":config.batch_storage.value,"selected":"streaming","device":str(device)}
	def streaming(reason: str) -> tuple[tuple[BatchSource,...],dict[str,Any]]:
		report.update(reason=reason,preparation_seconds=perf_counter()-started)
		print(f"[training data] selected=streaming; reason={reason}",file=sys.stderr,flush=True)
		return tuple(BatchSource(dataset,config) for dataset in datasets),report
	def chunked_or_streaming(reason: str) -> tuple[tuple[BatchSource,...],dict[str,Any]]:
		sources = _build_chunked_sources(plans, config, device, budget, report)
		if sources is None:
			return streaming(reason + "; insufficient GPU space for a chunk and batch buffers")
		report.update(reason=reason, preparation_seconds=perf_counter()-started)
		print(f"[training data] selected=gpu_chunked; training_order=within_chunk; chunk_capacity={report['chunk_capacity']}; chunk_bytes={report['chunk_bytes']}; budget_bytes={budget}; reason={reason}", file=sys.stderr, flush=True)
		return sources, report
	if config.batch_storage is BatchStorage.STREAMING:
		return streaming("streaming explicitly requested")
	if device.type != "cuda":
		if config.batch_storage is BatchStorage.GPU:
			raise ValueError("GPU batch storage requires CUDA training")
		return streaming("training device is CPU")
	plans = tuple(_plan(dataset) for dataset in datasets)
	resident,scratch = _estimate(plans,config)
	free,_ = torch.cuda.mem_get_info(device)
	budget = min(free//4,config.gpu_data_max_bytes if config.gpu_data_max_bytes is not None else free//4)
	if resident+scratch > budget:
		# Completed fits leave reusable blocks in PyTorch's CUDA allocator.
		# Driver free memory excludes those blocks; reclaim them before deciding
		# that the next fit must rebuild and stream its inputs every epoch.
		report["free_bytes_before_cache_release"] = free
		torch.cuda.empty_cache()
		free,_ = torch.cuda.mem_get_info(device)
		budget = min(free//4,config.gpu_data_max_bytes if config.gpu_data_max_bytes is not None else free//4)
	report.update(resident_bytes=resident,shuffle_scratch_bytes=scratch,budget_bytes=budget,free_bytes=free)
	if resident+scratch > budget:
		reason = f"resident data and shuffle scratch require {resident+scratch} bytes; GPU data budget is {budget} bytes"
		if config.batch_storage is BatchStorage.GPU:
			raise MemoryError(reason)
		return chunked_or_streaming(reason)
	try:
		sources = _build_resident_sources(plans,config,device)
		torch.cuda.synchronize(device)
	except torch.OutOfMemoryError:
		if config.batch_storage is BatchStorage.GPU:
			raise
		sources = ()
	else:
		report.update(selected="gpu",modes=[source.mode for source in sources],preparation_seconds=perf_counter()-started)
		print(f"[training data] selected=gpu; modes={report['modes']}; resident_bytes={resident}; budget_bytes={budget}; preparation={report['preparation_seconds']:.3f}s",file=sys.stderr,flush=True)
		return sources,report
	# Leave the exception scope before releasing cached allocations so failed
	# construction frames no longer retain partial GPU tensors.
	torch.cuda.empty_cache()
	return chunked_or_streaming("CUDA ran out of memory while preparing resident data")
