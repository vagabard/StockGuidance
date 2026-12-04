from dataclasses import asdict, replace
import pickle

import numpy as np
import pytest

from support.samples import calendar, samples

from stockguidance.features.construction import FeatureValues


def window(samples):
	sessions = tuple(samples.calendar.shift(samples.decision().previous_session, offset) for offset in (-2, -1, 0))
	return samples.specification, sessions


def test_array_values_preserve_tuple_contract_and_own_snapshot(samples):
	spec, sessions = window(samples)
	array = np.arange(spec.input_size, dtype=np.float64)
	features = FeatureValues.from_array(spec, sessions, array)
	expected = FeatureValues(spec, sessions, tuple(array.tolist()))
	assert features == expected
	assert isinstance(features.values, tuple)
	assert all(type(value) is float for value in features.values)
	array[:] = np.nan
	assert features == expected
	assert pickle.loads(pickle.dumps(features)) == expected
	assert replace(features) == expected
	assert asdict(features) == asdict(expected)
	with pytest.raises(ValueError, match="numerical feature layout"):
		replace(features, sessions=sessions[:-1])


@pytest.mark.parametrize("kind", ["nan", "inf", "bool", "object", "float32", "matrix", "size"])
def test_array_path_rejects_invalid_numeric_inputs(samples, kind):
	spec, sessions = window(samples)
	array = np.zeros(spec.input_size, dtype=np.float64)
	if kind in ("nan", "inf"):
		array[0] = float(kind)
	elif kind in ("bool", "object", "float32"):
		array = array.astype(kind)
	elif kind == "matrix":
		array = array.reshape(1, -1)
	else:
		array = array[:-1]
	with pytest.raises(ValueError):
		FeatureValues.from_array(spec, sessions, array)


@pytest.mark.parametrize("value", [True, "1.0", float("nan"), float("inf")])
def test_tuple_constructor_keeps_strict_validation(samples, value):
	spec, sessions = window(samples)
	with pytest.raises(ValueError):
		FeatureValues(spec, sessions, (value,) + (0.0,) * (spec.input_size - 1))


def test_array_path_still_checks_session_adjacency(samples):
	spec, sessions = window(samples)
	with pytest.raises(ValueError, match="adjacent"):
		FeatureValues.from_array(spec, tuple(reversed(sessions)), np.zeros(spec.input_size))
