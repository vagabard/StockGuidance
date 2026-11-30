"""Shared recency overrides for commands that train models."""

import argparse
from math import isfinite


def decay_factor(value: str) -> float:
	result = float(value)
	if not isfinite(result) or not 0 < result <= 1:
		raise argparse.ArgumentTypeError("Recency decay must be finite and in (0, 1]")
	return result


def recency_arguments(parser: argparse.ArgumentParser) -> None:
	parser.add_argument("--recency-decay", type=decay_factor,
		help="Per-session decay in (0, 1]; values below 1 enable recency sampling; default 1 disables it; overrides configuration")
