from dataclasses import replace
from types import SimpleNamespace

import pytest
import torch

from stockguidance.config.training import decode_training_configuration
from stockguidance.training.batches import recency_sampler, make_loader
from stockguidance.training.configuration import TrainingConfig, OptimizerChoice
from stockguidance.training.resident import SliceBatchLoader
from stockguidance.training.service import train_model


@pytest.mark.parametrize("value", [0, -1, 1.1, float("nan"), float("inf"), True])
def test_invalid_decay(value):
	with pytest.raises(ValueError, match="Recency decay"):
		TrainingConfig(recency_decay=value)


def test_decode_and_session_gaps():
	config = decode_training_configuration({"recency_weighting": True}, {})
	assert config.recency_decay == .94
	dataset = SimpleNamespace(eligible=[SimpleNamespace(timing=SimpleNamespace(entry_session=SimpleNamespace(sequence=s))) for s in (3, 5, 9)])
	sampler = recency_sampler(dataset, config, torch.Generator())
	torch.testing.assert_close(sampler.weights, torch.tensor([.94**6, .94**4, 1.], dtype=torch.float64))
	assert sampler.replacement and sampler.num_samples == 3
	sampler.num_samples = 20000
	counts = torch.bincount(torch.tensor(list(sampler)), minlength=3).double()
	torch.testing.assert_close(counts / counts.sum(), sampler.weights / sampler.weights.sum(), atol=.015, rtol=0)


def test_streaming_resident_sampling_and_evaluation(training):
	training = training[0]
	config = TrainingConfig(batch_size=1, recency_weighting=True, recency_decay=.01, shuffle=False)
	x, y = next(iter(make_loader(training, replace(config, batch_size=100), torch.Generator(), shuffle=False)))
	left, right = torch.Generator().manual_seed(17), torch.Generator().manual_seed(17)
	stream = make_loader(training, config, left, shuffle=False, training=True)
	resident = SliceBatchLoader(x, y, config, right, False, recency_sampler(training, config, right))
	for _ in range(2):
		for (sx, sy), (rx, ry) in zip(stream, resident, strict=True):
			torch.testing.assert_close(sx, rx)
			torch.testing.assert_close(sy, ry)
		assert torch.equal(left.get_state(), right.get_state())
	# Final evaluation includes all original rows once, in chronological order.
	ex = torch.cat([a for a, _ in make_loader(training, config, left, shuffle=False)])
	torch.testing.assert_close(ex, x)


def test_weighted_training_with_adam_and_singleton_batches(training, tmp_path):
	dataset, _, base = training
	config = replace(base, epochs=2, batch_size=1, optimizer=OptimizerChoice.ADAM, recency_weighting=True, learning_rate=.001)
	result = train_model(dataset, config, tmp_path / "weighted.pt")
	assert result.completed_epochs == 2
