"""Bound generated CSV reports without touching input files or recovery state."""
import logging
from pathlib import Path
import re

LOG = logging.getLogger('report-retention')
GENERATED_REPORT = re.compile(r'\d{8}T\d{6}Z?-\d+\.csv\Z')


def report_limit(value):
    try:
        if isinstance(value, bool):
            raise ValueError
        result = int(value)
        if result < 1 or str(result) != str(value).strip():
            raise ValueError
        return result
    except (TypeError, ValueError):
        raise ValueError('CSV_REPORT_KEEP must be a positive integer') from None


def prune_reports(directory, keep, active, exclude=()):
    keep = report_limit(keep)
    directory, active = Path(directory), Path(active)
    excluded = {Path(path).resolve() for path in exclude}
    reports = []
    for path in directory.iterdir():
        if not GENERATED_REPORT.fullmatch(path.name) or path.is_symlink() or not path.is_file():
            continue
        if path.resolve() not in excluded:
            reports.append(path)
    reports.sort(key=lambda path: (path == active, path.stat().st_mtime_ns, path.name), reverse=True)
    removed = 0
    for path in reports[keep:]:
        try:
            path.unlink()
            removed += 1
        except FileNotFoundError:
            pass
        except OSError as error:
            LOG.warning('Could not remove old CSV report %s (%s)', path.name, type(error).__name__)
    if removed:
        LOG.info('Removed %d old CSV reports from %s; keeping newest %d', removed, directory, keep)
    return removed
