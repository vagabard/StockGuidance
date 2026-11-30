from dataclasses import replace

import torch

from stockguidance.artifacts.loading import load_artifact
from stockguidance.config.training import decode_training_configuration
from stockguidance.reporting.training import training_payload
from stockguidance.training.service import train_model
from stockguidance.training.session import TrainingSession


def test_omitted_and_null_seeds_are_unresolved():
	assert decode_training_configuration({}, {}).seed is None
	assert decode_training_configuration({"seed": None}, {}).seed is None
	assert decode_training_configuration({"seed": 0}, {}).seed == 0


def test_random_seed_is_recorded_reproducible_and_resumable(training, tmp_path, monkeypatch):
	dataset, _, base = training
	chosen = iter((1234, 5678))
	monkeypatch.setattr("stockguidance.training.service.randbits", lambda bits: next(chosen))
	config = replace(base, seed=None, epochs=1, recency_decay=.94)
	first = train_model(dataset, config, tmp_path / "first", checkpoint_path=tmp_path / "checkpoint")
	second = train_model(dataset, config, tmp_path / "second")
	assert (first.seed, second.seed) == (1234, 5678)
	assert training_payload(first)["seed"] == 1234
	assert load_artifact(first.artifact).metadata.training.seed == 1234
	assert torch.load(tmp_path / "checkpoint", weights_only=True)["seed"] == 1234
	# No further entropy should be needed for explicit seeds or resumes.
	full = train_model(dataset, replace(config, seed=first.seed, epochs=2), tmp_path / "full")
	resumed = train_model(dataset, replace(config, epochs=2), tmp_path / "resumed", resume_from=tmp_path / "checkpoint")
	assert resumed.seed == first.seed
	assert full.artifact.artifact_id == resumed.artifact.artifact_id


def test_resident_session_keeps_chosen_seed(training, tmp_path, monkeypatch):
	dataset, _, base = training
	chosen = iter((2468,))
	monkeypatch.setattr("stockguidance.training.service.randbits", lambda bits: next(chosen))
	config = replace(base, seed=None, epochs=1)
	session = TrainingSession()
	first = train_model(dataset, config, tmp_path / "resident", session=session)
	session.expected_epoch = 1
	continued = train_model(dataset, replace(config, epochs=2), tmp_path / "resident", session=session)
	assert first.seed == continued.seed == session.state["seed"] == 2468
