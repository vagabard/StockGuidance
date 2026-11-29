from dataclasses import replace
import json
from math import isfinite

import pytest
import torch
from torch.utils.data import DataLoader, TensorDataset

from stockguidance.reporting.training import training_payload
from stockguidance.training.configuration import Precision
from stockguidance.training.engine import evaluate_metrics, fit_epoch_metrics
from stockguidance.training.resources import Resources
from stockguidance.training.service import train_model
from stockguidance.training.timing import STAGES


def test_loading_time_includes_iterator_startup_and_wait_for_each_batch(monkeypatch):
	from stockguidance.training import timing
	clock = [0.0]
	monkeypatch.setattr(timing,"perf_counter",lambda:clock[0])
	inputs = torch.tensor([[1.0,2.0],[3.0,4.0],[5.0,6.0]])
	targets = inputs/10
	class Batches:
		def __init__(self):
			self.index = 0
		def __next__(self):
			if self.index >= 3:
				raise StopIteration
			clock[0] += 0.25
			start = self.index
			self.index += 2
			return inputs[start:self.index],targets[start:self.index]
	class Loading:
		def __iter__(self):
			clock[0] += 0.5
			return Batches()
	model = torch.nn.Linear(2,2)
	resources = Resources(torch.device("cpu"),Precision.FP32,None)
	metrics = evaluate_metrics(model,Loading(),resources)
	assert metrics.timing.batches == 2 and metrics.timing.samples == 3
	assert metrics.timing.total_seconds == 1.0
	assert metrics.timing.stage_seconds["batch_loading"] == 1.0
	assert metrics.timing.cuda_stage_seconds is None
	assert metrics.timing.stage_seconds["backward"] == 0
	assert metrics.timing.stage_seconds["optimizer"] == 0


def test_timed_epoch_preserves_weight_updates_and_accounts_for_all_batches():
	torch.manual_seed(17)
	inputs = torch.randn(5,4)
	targets = torch.randn(5,3)
	model = torch.nn.Linear(4,3)
	reference = torch.nn.Linear(4,3)
	reference.load_state_dict(model.state_dict())
	optimizer = torch.optim.SGD(model.parameters(),lr=0.01)
	reference_optimizer = torch.optim.SGD(reference.parameters(),lr=0.01)
	loader = DataLoader(TensorDataset(inputs,targets),batch_size=2,shuffle=False)
	for x,y in loader:
		reference_optimizer.zero_grad(set_to_none=True)
		loss = torch.nn.functional.l1_loss(reference(x),y)
		loss.backward()
		reference_optimizer.step()
	metrics = fit_epoch_metrics(model,loader,optimizer,torch.amp.GradScaler("cuda",enabled=False),Resources(torch.device("cpu"),Precision.FP32,None))
	for name,value in model.state_dict().items():
		torch.testing.assert_close(value,reference.state_dict()[name],rtol=0,atol=0)
	assert metrics.timing.batches == 3 and metrics.timing.samples == 5
	assert set(metrics.timing.stage_seconds) == set(STAGES)
	assert all(isfinite(value) and value >= 0 for value in metrics.timing.stage_seconds.values())
	assert metrics.timing.stage_seconds["backward"] > 0
	assert sum(metrics.timing.stage_seconds.values())+metrics.timing.other_seconds == pytest.approx(metrics.timing.total_seconds)


@pytest.mark.skipif(not torch.cuda.is_available(),reason="CUDA is required to verify event timings")
def test_cuda_timings_synchronize_at_loop_boundaries_not_after_each_stage(monkeypatch):
	device = torch.device("cuda")
	model = torch.nn.Linear(4,3).to(device)
	loader = DataLoader(TensorDataset(torch.randn(5,4),torch.randn(5,3)),batch_size=2)
	optimizer = torch.optim.SGD(model.parameters(),lr=0.01)
	calls = []
	synchronize = torch.cuda.synchronize
	def counted_synchronize(selected):
		calls.append(selected)
		synchronize(selected)
	monkeypatch.setattr(torch.cuda,"synchronize",counted_synchronize)
	metrics = fit_epoch_metrics(model,loader,optimizer,torch.amp.GradScaler("cuda",enabled=False),Resources(device,Precision.FP32,None))
	assert calls == [device,device]
	assert metrics.timing.batches == 3 and metrics.timing.samples == 5
	assert set(metrics.timing.cuda_stage_seconds) == set(STAGES)-{"batch_loading"}
	assert all(isfinite(value) and value >= 0 for value in metrics.timing.cuda_stage_seconds.values())
	assert metrics.timing.cuda_stage_seconds["forward"] > 0
	assert metrics.timing.cuda_stage_seconds["backward"] > 0


def test_epoch_and_evaluation_timings_are_printed_and_saved_in_training_report(training,tmp_path,capsys):
	dataset,evaluation,config = training
	result = train_model(dataset,replace(config,epochs=2),tmp_path/"model.sgmodel",evaluation=evaluation)
	payload = training_payload(result)
	for epoch in payload["epochs"]:
		assert epoch["timing"]["batches"] == 1
		assert epoch["timing"]["samples"] == len(dataset.eligible)
		assert epoch["timing"]["stage_seconds"]["batch_loading"] >= 0
	assert payload["final_training_timing"]["samples"] == len(dataset.eligible)
	assert payload["evaluation_timing"]["samples"] == len(evaluation.eligible)
	json.dumps(payload,allow_nan=False)
	output = capsys.readouterr()
	assert output.out == ""
	assert "[training timing] epoch 1/2:" in output.err
	assert "[training timing] epoch 2/2:" in output.err
	assert "[training timing] final training evaluation:" in output.err
	assert "[training timing] held-out evaluation:" in output.err
	assert "device_transfer=" in output.err and "loss_metrics=" in output.err
