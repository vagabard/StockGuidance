from dataclasses import dataclass
from pathlib import Path

from stockguidance.training.session import TrainingSession
from stockguidance.artifacts.contracts import ArtifactReference
from stockguidance.recommendations.configuration import ArtifactKind
from stockguidance.simulation.configuration import EvaluationPolicy


@dataclass(frozen=True)
class SimulationOptions:
	model_policy: EvaluationPolicy
	artifact: Path | None = None
	artifact_id: str | None = None
	artifact_kind: ArtifactKind = ArtifactKind.MODEL
	artifacts_directory: Path | None = None
	epochs: int | None = None
	simulate_every: int | None = None
	checkpoint_path: Path | None = None
	resume_from: Path | None = None
	session: TrainingSession | None = None
	recency_decay: float | None = None

	def __post_init__(self) -> None:
		for value in (self.epochs, self.simulate_every):
			if value is not None and (type(value) is not int or value < 1):
				raise ValueError("Epoch counts and simulation intervals must be positive integers")
		if self.model_policy is EvaluationPolicy.FIXED and self.epochs is not None:
			raise ValueError("An existing model cannot change its training epochs")
		if any(value is not None for value in (self.simulate_every, self.checkpoint_path, self.resume_from)) and self.model_policy is not EvaluationPolicy.TRAIN_THEN_SIMULATE:
			raise ValueError("Epoch checkpoint simulations require train_then_simulate")
		if not isinstance(self.model_policy, EvaluationPolicy) or not isinstance(self.artifact_kind, ArtifactKind):
			raise ValueError("Simulation requires typed model selection")
		if self.model_policy is EvaluationPolicy.FIXED:
			if self.artifact is None or self.artifact_id is None or self.artifacts_directory is not None:
				raise ValueError("Fixed evaluation requires one explicit artifact")
			ArtifactReference(self.artifact, self.artifact_id)
		elif self.model_policy in (EvaluationPolicy.TRAIN_THEN_SIMULATE, EvaluationPolicy.CHRONOLOGICAL_RETRAIN):
			if self.artifact is not None or self.artifact_id is not None or self.artifacts_directory is None or self.artifact_kind is not ArtifactKind.MODEL:
				raise ValueError("Training-based evaluation requires an explicit model output directory")
		else:
			raise ValueError("Unsupported simulation model policy")
