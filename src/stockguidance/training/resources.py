from __future__ import annotations

from dataclasses import dataclass
import os
import sys
from typing import TYPE_CHECKING

from stockguidance.training.configuration import DeviceChoice, OptimizerChoice, Precision, TrainingConfig

if TYPE_CHECKING:
	import torch
	from torch import nn
	from torch.optim import Optimizer


@dataclass(frozen=True)
class Resources:
	device: torch.device
	precision: Precision
	amp_dtype: torch.dtype | None


def _device_debug(message: str) -> None:
	print(f"[training device] {message}", file=sys.stderr, flush=True)


def _report_device_environment(config: TrainingConfig) -> None:
	import torch

	_device_debug(f"requested={config.device.value}; requested_precision={config.precision.value}")
	_device_debug(f"python={sys.executable}; python_version={sys.version.split()[0]}")
	_device_debug(f"torch={torch.__version__}; torch_cuda_build={torch.version.cuda}; torch_module={torch.__file__}")
	for name in ("CUDA_VISIBLE_DEVICES", "NVIDIA_VISIBLE_DEVICES", "PYTORCH_NVML_BASED_CUDA_CHECK"):
		_device_debug(f"{name}={os.environ[name]!r}" if name in os.environ else f"{name}=<unset>")


def _report_cuda_unavailable() -> None:
	import torch

	if torch.version.cuda is None:
		_device_debug("CUDA unavailable: this PyTorch build has no CUDA support; use a CUDA-enabled build in the interpreter shown above")
		return
	if os.environ.get("CUDA_VISIBLE_DEVICES") in ("", "-1"):
		_device_debug("CUDA_VISIBLE_DEVICES hides all GPUs from this process")
	try:
		# PyTorch's availability check returns only a boolean. Initialization
		# exposes the driver/runtime error when automatic selection falls back.
		torch.cuda.init()
	except Exception as error:
		_device_debug(f"CUDA initialization diagnostic: {type(error).__name__}: {error}")
	else:
		_device_debug("CUDA initialization succeeded after is_available() returned False; retaining the original device decision")


def resolve_resources(config: TrainingConfig) -> Resources:
	import torch

	allocator_key = "PYTORCH_ALLOC_CONF"
	allocator = os.environ.get(allocator_key, "")
	if "expandable_segments" not in allocator:
		os.environ[allocator_key] = ",".join(filter(None, (allocator, "expandable_segments:True")))
	_report_device_environment(config)
	if config.device is DeviceChoice.CPU:
		device = torch.device("cpu")
		_device_debug("selected=cpu; reason=CPU explicitly requested in the effective training configuration; CUDA probe skipped")
	else:
		try:
			cuda_available = torch.cuda.is_available()
		except Exception as error:
			_device_debug(f"CUDA availability check failed: {type(error).__name__}: {error}")
			raise
		_device_debug(f"torch.cuda.is_available()={cuda_available}")
		try:
			_device_debug(f"visible_cuda_device_count={torch.cuda.device_count()}")
		except Exception as error:
			_device_debug(f"CUDA device-count diagnostic: {type(error).__name__}: {error}")
		device = torch.device("cuda" if cuda_available or config.device is DeviceChoice.CUDA else "cpu")
		if not cuda_available:
			_device_debug("selected=cpu; reason=automatic selection fell back because CUDA is unavailable" if config.device is DeviceChoice.AUTO else "CUDA explicitly requested, but unavailable; training will fail")
			_report_cuda_unavailable()
			if config.device is DeviceChoice.CUDA:
				raise ValueError("CUDA was requested but is unavailable")
	if device.type == "cuda":
		gpu_name = torch.cuda.get_device_name(device)
		_device_debug(f"selected=cuda; gpu={gpu_name}")
		if "4070" in gpu_name:
			_device_debug("GPU rejected by the existing policy excluding GPU names containing 4070")
			raise ValueError("The existing training device policy excludes GPUs named 4070")
	precision = Precision.FP16 if config.precision is Precision.AUTO and device.type == "cuda" else Precision.FP32 if config.precision is Precision.AUTO else config.precision
	_device_debug(f"resolved_device={device}; resolved_precision={precision.value}")
	if device.type == "cpu" and precision is not Precision.FP32:
		raise ValueError("CPU training requires fp32 precision")
	amp_dtype = torch.float16 if precision is Precision.FP16 else torch.bfloat16 if precision is Precision.BF16 else None
	return Resources(device, precision, amp_dtype)


def create_optimizer(model: nn.Module, config: TrainingConfig, resources: Resources) -> Optimizer:
	from torch import optim

	fused = resources.device.type == "cuda"
	if config.optimizer is OptimizerChoice.ADAM:
		return optim.Adam(model.parameters(), lr=config.learning_rate, fused=fused)
	if config.optimizer is OptimizerChoice.ADAMW:
		return optim.AdamW(model.parameters(), lr=config.learning_rate, fused=fused)
	return optim.SGD(model.parameters(), lr=config.learning_rate, fused=fused)
