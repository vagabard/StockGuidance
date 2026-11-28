"""Progress and exception diagnostics without changing CLI JSON results."""
from contextlib import contextmanager
import sys
from time import perf_counter
import traceback
from typing import Iterator


@contextmanager
def training_phase(name: str) -> Iterator[None]:
	started = perf_counter()
	print(f"[training] {name}: starting",file=sys.stderr,flush=True)
	try:
		yield
	except Exception:
		print(f"[training] {name}: failed after {perf_counter()-started:.3f}s",file=sys.stderr,flush=True)
		traceback.print_exc(file=sys.stderr)
		raise
	else:
		print(f"[training] {name}: complete in {perf_counter()-started:.3f}s",file=sys.stderr,flush=True)
