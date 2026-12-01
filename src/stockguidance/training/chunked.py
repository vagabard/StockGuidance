"""A bounded GPU window shared by training and evaluation batch loaders."""
from __future__ import annotations

from collections.abc import Iterable, Iterator
from pathlib import Path
import sys
from tempfile import TemporaryDirectory
from time import perf_counter
from typing import Any, TYPE_CHECKING, cast

if TYPE_CHECKING:
	import torch
	from torch import Tensor
	from stockguidance.training.resident import TrainingCases
	from stockguidance.training.configuration import TrainingConfig


class ChunkCache:
	def __init__(self, capacity: int, input_width: int, ticker_count: int, device: torch.device, report: dict[str, Any]) -> None:
		import torch
		self.capacity = capacity
		self.device = device
		self.report = report
		self.inputs = torch.empty((capacity, input_width), dtype=torch.float32, device=device)
		self.targets = torch.empty((capacity, ticker_count), dtype=torch.float32, device=device)
		self.dataset: TrainingCases | None = None
		self.start = self.end = 0
		# Disk backing avoids keeping another full dataset in RAM, while ensuring
		# shuffled cache misses never repeat expensive feature construction.
		self._storage = TemporaryDirectory(prefix="stockguidance-chunks-")
		self._datasets: list[TrainingCases] = []
		self._prepared: dict[tuple[int, int], Path] = {}
		self._last_log = 0.0

	def ensure(self, dataset: TrainingCases, index: int) -> None:
		if self.dataset is dataset and self.start <= index < self.end:
			return
		import numpy as np
		import torch
		from stockguidance.training.resident import _case_arrays
		started = perf_counter()
		start = index // self.capacity * self.capacity
		end = min(start + self.capacity, len(dataset.eligible))
		dataset_id = next((i for i, value in enumerate(self._datasets) if value is dataset), len(self._datasets))
		if dataset_id == len(self._datasets):
			self._datasets.append(dataset)
		key = (dataset_id, start)
		fresh = key not in self._prepared
		path = Path(self._storage.name) / f"{dataset_id}-{start}.npy"
		if fresh:
			print(f"[training data] preparing chunk: samples={start+1}-{end}/{len(dataset.eligible)}", file=sys.stderr, flush=True)
			block = np.lib.format.open_memmap(path, mode="w+", dtype=np.float32,
				shape=(end-start, self.inputs.shape[1]+self.targets.shape[1]))
			last_progress = started
			try:
				for row, case in enumerate(range(start, end)):
					x_row, y_row = _case_arrays(dataset, case)
					block[row, :self.inputs.shape[1]] = x_row
					block[row, self.inputs.shape[1]:] = y_row
					if not np.isfinite(block[row, :self.inputs.shape[1]]).all() or np.isinf(block[row, self.inputs.shape[1]:]).any():
						raise ValueError("Chunk inputs must be finite and targets may contain only finite values or missing masks")
					if perf_counter()-last_progress >= 5:
						print(f"[training data] preparing chunk: {row+1}/{end-start} samples; elapsed={perf_counter()-started:.3f}s", file=sys.stderr, flush=True)
						last_progress = perf_counter()
				block.flush()
			finally:
				cast(Any, block)._mmap.close()
			self._prepared[key] = path
		# Copy-on-write mapping is writable for torch, without modifying the cache.
		block = np.load(path, mmap_mode="c")
		x, y = block[:, :self.inputs.shape[1]], block[:, self.inputs.shape[1]:]
		prepared = perf_counter()
		if fresh:
			print(f"[training data] uploading chunk: samples={start+1}-{end}; preparation={prepared-started:.3f}s", file=sys.stderr, flush=True)
		# Copy into fixed GPU buffers so a replacement never allocates a second window.
		try:
			self.inputs[:end-start].copy_(torch.from_numpy(x))
			self.targets[:end-start].copy_(torch.from_numpy(y))
			if self.device.type == "cuda":
				torch.cuda.synchronize(self.device)
		finally:
			block._mmap.close()
		self.dataset, self.start, self.end = dataset, start, end
		self.report["chunk_uploads"] += 1
		self.report["chunk_preparation_seconds"] = self.report.get("chunk_preparation_seconds", 0.0) + prepared-started
		self.report["chunk_upload_seconds"] = self.report.get("chunk_upload_seconds", 0.0) + perf_counter()-prepared
		if fresh or perf_counter()-self._last_log >= 5:
			print(f"[training data] chunk ready: samples={start+1}-{end}; reused={not fresh}; upload={perf_counter()-prepared:.3f}s; uploads={self.report['chunk_uploads']}", file=sys.stderr, flush=True)
			self._last_log = perf_counter()

	def loader(self, dataset: TrainingCases, config: TrainingConfig, generator: torch.Generator, *, shuffle: bool, training: bool) -> Iterable[tuple[Tensor, Tensor]]:
		from torch.utils.data import DataLoader, Dataset
		from stockguidance.training.batches import recency_sampler
		from stockguidance.training.resident import _index_batch
		sampler = recency_sampler(dataset, config, generator) if training and config.recency_sampling else None
		indices = DataLoader(cast("Dataset[int]", range(len(dataset.eligible))), batch_size=config.batch_size,
			shuffle=shuffle if sampler is None else False, sampler=sampler, generator=generator,
			num_workers=0, collate_fn=_index_batch)
		return ChunkBatchLoader(self, dataset, indices, config.batch_size, group_by_chunk=training)


class ChunkBatchLoader:
	def __init__(self, cache: ChunkCache, dataset: TrainingCases, indices: Any, batch_size: int, *, group_by_chunk: bool) -> None:
		self.cache, self.dataset, self.indices = cache, dataset, indices
		self.batch_size, self.group_by_chunk = batch_size, group_by_chunk

	def _batches(self) -> Iterator[list[int]]:
		if not self.group_by_chunk:
			yield from self.indices
			return
		# Group the epoch's sampled indices before constructing GPU batches. The
		# sampler supplies randomness within each chunk, and first occurrence
		# determines chunk order. Weighted sampling keeps its exact draw counts.
		groups: dict[int, list[int]] = {}
		for indices in self.indices:
			for index in indices:
				groups.setdefault(index // self.cache.capacity, []).append(index)
		for indices in groups.values():
			for start in range(0, len(indices), self.batch_size):
				yield indices[start:start+self.batch_size]

	def __iter__(self) -> Iterator[tuple[Tensor, Tensor]]:
		import torch
		cache = self.cache
		for indices in self._batches():
			cache.ensure(self.dataset, indices[0])
			if indices == list(range(indices[0], indices[0]+len(indices))) and indices[-1] < cache.end:
				start = indices[0] - cache.start
				yield cache.inputs[start:start+len(indices)], cache.targets[start:start+len(indices)]
				continue
			if all(cache.start <= index < cache.end for index in indices):
				rows = torch.tensor([index-cache.start for index in indices], dtype=torch.long, device=cache.device)
				yield cache.inputs.index_select(0, rows), cache.targets.index_select(0, rows)
				continue
			# Preserve the exact sampler order, even when a batch crosses windows.
			# Copies finish on this stream before the cache can be overwritten.
			x = torch.empty((len(indices), cache.inputs.shape[1]), dtype=torch.float32, device=cache.device)
			y = torch.empty((len(indices), cache.targets.shape[1]), dtype=torch.float32, device=cache.device)
			groups: dict[int, list[tuple[int, int]]] = {}
			for row, index in enumerate(indices):
				groups.setdefault(index//cache.capacity, []).append((row, index))
			# Visit each needed window once, using the currently loaded one first.
			# Destination rows preserve the original shuffle/recency sampler order.
			current = cache.start//cache.capacity
			order = ([current] if current in groups else []) + [key for key in groups if key != current]
			for key in order:
				cache.ensure(self.dataset, groups[key][0][1])
				for row, index in groups[key]:
					x[row].copy_(cache.inputs[index-cache.start])
					y[row].copy_(cache.targets[index-cache.start])
			yield x, y
