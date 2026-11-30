"""Trial-scoped resident state, never serialized as a model artifact."""

from dataclasses import dataclass, field
from typing import Any
from uuid import uuid4


@dataclass
class TrainingSession:
	identity: str = field(default_factory=lambda: uuid4().hex)
	completed_epochs: int = 0
	expected_epoch: int = 0
	failed: bool = False
	state: dict[str, Any] = field(default_factory=dict)
	history: Any = None
	dataset: Any = None
	evaluation: Any = None
	universe: Any = None
	request_key: object = None
	simulation_context: Any = None
	simulation_key: object = None
