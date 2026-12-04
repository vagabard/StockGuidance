"""Recover portfolio chart metadata from saved simulation evidence; never retrain."""
import argparse
from collections import Counter
from dataclasses import replace
import json
from pathlib import Path

from stockguidance.market_data.atomic import atomic_write
from stockguidance.market_data.identity import encode_json
from stockguidance.runs.service import RunDirectoryService
from stockguidance.runs.groups import save_group


class RecoveryService(RunDirectoryService):
	"""Explicit metadata migration; retain terminal status and original evidence."""
	def update_sections(self, run_id, *, sections):
		if set(sections) != {"results"}:
			raise ValueError("Recovery only updates result metadata")
		current = self.read(run_id)
		updated = replace(current, results=dict(current.results) | sections["results"])
		return self._replace(run_id, updated, expected=current)


def recover(root: Path, run_id: str, apply: bool = False) -> dict:
	service = RecoveryService(root)
	handle = service.handle(run_id)
	counts = Counter()
	groups = []
	for path in handle.directory.rglob('manifest.json'):
		manifest = json.loads(path.read_text(encoding='utf-8'))
		report_path = path.parent / 'reports' / 'simulation.json'
		if not report_path.exists():
			if (path.parent / 'reports' / 'group.json').exists():
				groups.append(manifest['run_id'])
			continue
		report = json.loads(report_path.read_text(encoding='utf-8'))
		equity = report.get('equity', [])
		portfolio_complete = bool(report.get('successful') and equity
			and equity[-1]['session'] == report['end_session']
			and all(value['marks_current'] for value in equity)
			and not any(event['kind'] in ('required_stage_failure', 'skipped_decision', 'unfilled_buy', 'unfilled_exit') for event in report['events']))
		counts['portfolios_complete' if portfolio_complete else 'portfolios_incomplete'] += 1
		if apply:
			backup = path.with_name('manifest.before-portfolio-recovery.json.bak')
			if not backup.exists():
				atomic_write(backup, path.read_bytes())
			metrics = dict(manifest['results']['metrics'], portfolio_complete=portfolio_complete)
			service.update_sections(manifest['run_id'], sections={'results': {'metrics': metrics}})
	if apply:
		for group in sorted(groups, key=lambda value: value.count('/'), reverse=True):
			group_handle = service.handle(group)
			for original in (group_handle.manifest_path, group_handle.reports_directory / 'group.json'):
				backup = original.with_name(original.name + '.before-portfolio-recovery.bak')
				if not backup.exists():
					atomic_write(backup, original.read_bytes())
			save_group(service, group_handle)
		atomic_write(handle.reports_directory / 'portfolio-recovery.json', encode_json(dict(counts)))
	return dict(counts)


if __name__ == '__main__':
	parser = argparse.ArgumentParser(description=__doc__)
	parser.add_argument('run_id')
	parser.add_argument('--runs-root', type=Path, default=Path('runs'))
	parser.add_argument('--apply', action='store_true')
	args = parser.parse_args()
	print(json.dumps(recover(args.runs_root, args.run_id, args.apply), sort_keys=True))
