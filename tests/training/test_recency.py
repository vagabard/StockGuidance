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
	config = decode_training_configuration({"recency_decay": .94}, {})
	assert config.recency_decay == .94
	dataset = SimpleNamespace(eligible=[SimpleNamespace(timing=SimpleNamespace(entry_session=SimpleNamespace(sequence=s))) for s in (3, 5, 9)])
	sampler = recency_sampler(dataset, config, torch.Generator())
	torch.testing.assert_close(sampler.weights, torch.tensor([.94**6, .94**4, 1.], dtype=torch.float64))
	assert sampler.replacement and sampler.num_samples == 3
	sampler.num_samples = 20000
	counts = torch.bincount(torch.tensor(list(sampler)), minlength=3).double()
	torch.testing.assert_close(counts / counts.sum(), sampler.weights / sampler.weights.sum(), atol=.015, rtol=0)


def test_decay_is_the_only_control():
	assert TrainingConfig().recency_decay == 1
	assert not decode_training_configuration({}, {}).recency_sampling
	assert not decode_training_configuration({"recency_decay": 1}, {}).recency_sampling
	assert decode_training_configuration({"recency_decay": .99}, {}).recency_sampling
	with pytest.raises(ValueError, match="Unknown training"):
		decode_training_configuration({"recency_weighting": True}, {})
	from stockguidance.cli.train_model import parse_args
	with pytest.raises(SystemExit):
		parse_args(["--config", "unused.json", "--recency-weighting"])


def test_streaming_resident_sampling_and_evaluation(training):
	training = training[0]
	config = TrainingConfig(batch_size=1, recency_decay=.01, shuffle=False)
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
	config = replace(base, epochs=2, batch_size=1, optimizer=OptimizerChoice.ADAM, recency_decay=.94, learning_rate=.001)
	result = train_model(dataset, config, tmp_path / "weighted.pt")
	assert result.completed_epochs == 2


@pytest.mark.parametrize("shuffle", [False, True])
def test_decay_one_is_identical_to_disabled(training, shuffle):
	dataset = training[0]
	base = TrainingConfig(batch_size=1, shuffle=shuffle)
	left, right = torch.Generator().manual_seed(17), torch.Generator().manual_seed(17)
	ordinary = make_loader(dataset, base, left, shuffle=shuffle, training=True)
	uniform = make_loader(dataset, replace(base, recency_decay=1), right, shuffle=shuffle, training=True)
	for _ in range(2):
		for (x, y), (ux, uy) in zip(ordinary, uniform, strict=True):
			assert torch.equal(x, ux) and torch.equal(y, uy)
		assert torch.equal(left.get_state(), right.get_state())


@pytest.mark.parametrize("flags,enabled,decay", [([], True, .8), (["--recency-decay", ".97"], True, .97), (["--recency-decay", "1"], False, 1)])
def test_training_cli_overrides(training, monkeypatch, flags, enabled, decay):
	from stockguidance.cli import train_model as cli
	job = SimpleNamespace(configuration=replace(training[2], recency_decay=.8))
	# The loader normally returns a frozen dataclass job.
	from dataclasses import make_dataclass
	job = make_dataclass("Job", [("configuration", TrainingConfig)], frozen=True)(job.configuration)
	monkeypatch.setattr(cli, "load_job", lambda path: job)
	seen = []
	monkeypatch.setattr(cli, "execute_job", lambda job, *args, **kwargs: seen.append(job.configuration))
	monkeypatch.setattr(cli, "training_payload", lambda result: {})
	assert cli.main(["--config", "unused.json", "--artifact", "unused.pt", *flags]) == 0
	assert seen[0].recency_sampling is enabled
	assert seen[0].recency_decay == decay


@pytest.mark.parametrize("value", ["0", "-1", "1.1", "nan", "inf"])
def test_cli_rejects_invalid_decay(value):
	from stockguidance.cli.train_model import parse_args
	with pytest.raises(SystemExit):
		parse_args(["--config", "unused.json", "--recency-decay", value])
