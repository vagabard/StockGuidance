import sys

import pytest
import torch

from stockguidance.training.configuration import DeviceChoice, Precision, TrainingConfig
from stockguidance.training.resources import resolve_resources


@pytest.fixture
def cuda_probe(monkeypatch):
	monkeypatch.setattr(torch.cuda, "is_available", lambda: False)
	monkeypatch.setattr(torch.cuda, "device_count", lambda: 0)
	monkeypatch.setattr(torch.version, "cuda", "12.8")
	for name in ("CUDA_VISIBLE_DEVICES", "NVIDIA_VISIBLE_DEVICES", "PYTORCH_NVML_BASED_CUDA_CHECK"):
		monkeypatch.delenv(name, raising=False)


def test_explicit_cpu_reports_effective_configuration_and_interpreter_without_cuda_probe(monkeypatch,capsys):
	def unexpected_probe():
		pytest.fail("An explicit CPU setting must not probe CUDA")
	monkeypatch.setattr(torch.cuda, "is_available", unexpected_probe)
	monkeypatch.setattr(torch.cuda, "device_count", unexpected_probe)
	monkeypatch.setattr(torch.cuda, "init", unexpected_probe)
	resources = resolve_resources(TrainingConfig(device=DeviceChoice.CPU))
	output = capsys.readouterr()
	assert output.out == ""
	assert resources.device.type == "cpu"
	assert f"python={sys.executable}" in output.err
	assert f"torch={torch.__version__}" in output.err
	assert f"torch_module={torch.__file__}" in output.err
	assert "requested=cpu" in output.err
	assert "reason=CPU explicitly requested" in output.err
	assert "CUDA probe skipped" in output.err


def test_auto_cpu_identifies_pytorch_build_without_cuda(cuda_probe,monkeypatch,capsys):
	monkeypatch.setattr(torch.version,"cuda",None)
	monkeypatch.setattr(torch.cuda,"init",lambda:pytest.fail("A CPU-only build must not initialize CUDA"))
	resources = resolve_resources(TrainingConfig())
	output = capsys.readouterr()
	assert resources.device.type == "cpu"
	assert output.out == ""
	assert "requested=auto" in output.err
	assert "torch_cuda_build=None" in output.err
	assert "torch.cuda.is_available()=False" in output.err
	assert "visible_cuda_device_count=0" in output.err
	assert "automatic selection fell back" in output.err
	assert "this PyTorch build has no CUDA support" in output.err
	assert "resolved_device=cpu; resolved_precision=fp32" in output.err


@pytest.mark.parametrize("requested",[DeviceChoice.AUTO,DeviceChoice.CUDA])
def test_unavailable_cuda_reports_driver_error_and_preserves_fallback_policy(cuda_probe,monkeypatch,capsys,requested):
	def unavailable_driver():
		raise RuntimeError("The NVIDIA driver is too old")
	monkeypatch.setattr(torch.cuda,"init",unavailable_driver)
	if requested is DeviceChoice.CUDA:
		with pytest.raises(ValueError,match="CUDA was requested but is unavailable"):
			resolve_resources(TrainingConfig(device=requested))
	else:
		assert resolve_resources(TrainingConfig(device=requested)).device.type == "cpu"
	output = capsys.readouterr()
	assert "CUDA initialization diagnostic: RuntimeError: The NVIDIA driver is too old" in output.err
	assert "training will fail" in output.err if requested is DeviceChoice.CUDA else "automatic selection fell back" in output.err


@pytest.mark.parametrize("visible_devices",["","-1"])
def test_auto_cpu_explains_environment_hiding_gpus(cuda_probe,monkeypatch,capsys,visible_devices):
	monkeypatch.setenv("CUDA_VISIBLE_DEVICES",visible_devices)
	def hidden_devices():
		raise RuntimeError("No CUDA GPUs are available")
	monkeypatch.setattr(torch.cuda,"init",hidden_devices)
	assert resolve_resources(TrainingConfig()).device.type == "cpu"
	output = capsys.readouterr()
	assert f"CUDA_VISIBLE_DEVICES={visible_devices!r}" in output.err
	assert "CUDA_VISIBLE_DEVICES hides all GPUs" in output.err


def test_available_cuda_reports_gpu_and_uses_one_availability_check(cuda_probe,monkeypatch,capsys):
	calls = []
	def available():
		calls.append(True)
		return True
	monkeypatch.setattr(torch.cuda,"is_available",available)
	monkeypatch.setattr(torch.cuda,"device_count",lambda:1)
	monkeypatch.setattr(torch.cuda,"get_device_name",lambda device:"NVIDIA GeForce RTX 5070 Ti")
	monkeypatch.setattr(torch.cuda,"init",lambda:pytest.fail("A healthy availability check needs no diagnostic initialization"))
	resources = resolve_resources(TrainingConfig(precision=Precision.AUTO))
	output = capsys.readouterr()
	assert resources.device.type == "cuda" and resources.precision is Precision.FP16
	assert len(calls) == 1
	assert "torch.cuda.is_available()=True" in output.err
	assert "visible_cuda_device_count=1" in output.err
	assert "selected=cuda; gpu=NVIDIA GeForce RTX 5070 Ti" in output.err
	assert "resolved_device=cuda; resolved_precision=fp16" in output.err


def test_availability_check_exception_is_reported_and_propagated(cuda_probe,monkeypatch,capsys):
	def failed_probe():
		raise RuntimeError("CUDA probe failed")
	monkeypatch.setattr(torch.cuda,"is_available",failed_probe)
	with pytest.raises(RuntimeError,match="CUDA probe failed"):
		resolve_resources(TrainingConfig())
	assert "CUDA availability check failed: RuntimeError: CUDA probe failed" in capsys.readouterr().err


def test_optional_device_count_error_does_not_block_selected_gpu(cuda_probe,monkeypatch,capsys):
	monkeypatch.setattr(torch.cuda,"is_available",lambda:True)
	monkeypatch.setattr(torch.cuda,"get_device_name",lambda device:"NVIDIA GeForce RTX 5070 Ti")
	def failed_count():
		raise RuntimeError("Device count probe failed")
	monkeypatch.setattr(torch.cuda,"device_count",failed_count)
	assert resolve_resources(TrainingConfig()).device.type == "cuda"
	assert "CUDA device-count diagnostic: RuntimeError: Device count probe failed" in capsys.readouterr().err
