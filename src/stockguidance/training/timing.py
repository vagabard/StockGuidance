"""Host wall timings and CUDA stream timings for one training/evaluation loop."""
from __future__ import annotations

from contextlib import contextmanager
from dataclasses import dataclass
import sys
from time import perf_counter
from typing import Any, Callable, Iterator, TYPE_CHECKING

if TYPE_CHECKING:
	import torch


STAGES = ("batch_loading", "device_transfer", "forward", "loss_metrics", "backward", "gradient_checks", "optimizer")


@dataclass(frozen=True)
class LoopTiming:
	device: str
	batches: int
	samples: int
	total_seconds: float
	stage_seconds: dict[str, float]
	cuda_stage_seconds: dict[str, float] | None
	other_seconds: float
	completion_wait_seconds: float


class LoopTimer:
	def __init__(self, device: torch.device) -> None:
		self.device = device
		self.batches = 0
		self.samples = 0
		self.stages = dict.fromkeys(STAGES, 0.0)
		self.events: list[tuple[str, Any, Any]] = []
		self.stream: Any = None
		if device.type == "cuda":
			import torch
			# Exclude work submitted before this loop from the measurements.
			torch.cuda.synchronize(device)
			self.stream = torch.cuda.current_stream(device)
		self.started = perf_counter()

	@contextmanager
	def phase(self, name: str) -> Iterator[None]:
		start_event: Any = None
		end_event: Any = None
		if self.stream is not None and name != "batch_loading":
			import torch
			event_factory: Callable[..., Any] = torch.cuda.Event
			start_event = event_factory(enable_timing=True)
			end_event = event_factory(enable_timing=True)
		started = perf_counter()
		if start_event is not None:
			start_event.record(self.stream)
		try:
			yield
		finally:
			if end_event is not None:
				end_event.record(self.stream)
				self.events.append((name, start_event, end_event))
			self.stages[name] += perf_counter()-started

	def finish(self) -> LoopTiming:
		cuda_seconds = None
		completion_wait = 0.0
		if self.stream is not None:
			import torch
			started = perf_counter()
			torch.cuda.synchronize(self.device)
			completion_wait = perf_counter()-started
			cuda_seconds = dict.fromkeys(STAGES[1:], 0.0)
			for name, start, end in self.events:
				cuda_seconds[name] += start.elapsed_time(end)/1000
		total = perf_counter()-self.started
		return LoopTiming(str(self.device),self.batches,self.samples,total,dict(self.stages),cuda_seconds,
			max(0.0,total-sum(self.stages.values())),completion_wait)


def sum_loop_timings(timings: list[LoopTiming]) -> LoopTiming | None:
	"""Combine epoch counters and durations for a progress interval."""
	if not timings:
		return None
	return LoopTiming(
		timings[0].device,
		sum(t.batches for t in timings),
		sum(t.samples for t in timings),
		sum(t.total_seconds for t in timings),
		{name: sum(t.stage_seconds.get(name, 0.0) for t in timings) for name in STAGES},
		None if all(t.cuda_stage_seconds is None for t in timings) else
		{name: sum((t.cuda_stage_seconds or {}).get(name, 0.0) for t in timings) for name in STAGES[1:]},
		sum(t.other_seconds for t in timings),
		sum(t.completion_wait_seconds for t in timings),
	)


def print_loop_timing(label: str, timing: LoopTiming | None) -> None:
	if timing is None:
		return
	stages = "; ".join(f"{name}={seconds:.3f}s" for name,seconds in timing.stage_seconds.items())
	print(f"[training timing] {label}: {timing.batches} batches, {timing.samples} samples; total={timing.total_seconds:.3f}s; {stages}; other={timing.other_seconds:.3f}s",file=sys.stderr,flush=True)
	if timing.cuda_stage_seconds is not None:
		cuda_stages = "; ".join(f"{name}={seconds:.3f}s" for name,seconds in timing.cuda_stage_seconds.items())
		print(f"[training timing] {label} CUDA stream: {cuda_stages}; completion_wait={timing.completion_wait_seconds:.3f}s",file=sys.stderr,flush=True)
