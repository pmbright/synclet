#!/usr/bin/env python3
"""Run logrotate between Synclet jobs, then append to the current log path."""
from datetime import datetime
import fcntl
from pathlib import Path
import shutil
import subprocess

APP_DIR = Path(__file__).resolve().parent.parent
LOCK_FILE = Path('/tmp/synclet.lock')


def rotate_logs(root=APP_DIR):
    root = Path(root)
    with LOCK_FILE.open('a') as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            return 0  # An active sync owns the log; try at the next maintenance run.
        temporary = root / 'tmp'
        temporary.mkdir(mode=0o700, parents=True, exist_ok=True)
        log = root / 'logs/synclet.log'
        before = log.stat().st_ino if log.exists() else None
        binary = shutil.which('logrotate')
        if binary is None and Path('/usr/sbin/logrotate').is_file():
            binary = '/usr/sbin/logrotate'  # Cron often omits /usr/sbin from PATH.
        if binary is None:
            code, output = 1, 'logrotate is not installed or is not on PATH'
        else:
            result = subprocess.run([binary, '--state', str(temporary / 'logrotate.status'),
                                     str(root / 'ops/synclet.logrotate')],
                                    stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True)
            code, output = result.returncode, result.stdout.strip()
        after = log.stat().st_ino if log.exists() else None
        if code or before != after:
            # Open only AFTER rotation. Opening/redirection before rotation would
            # send these messages into a renamed or already compressed archive.
            message = ('Rotation failed: ' + output) if code else 'Rotated synclet.log; old log compressed'
            with log.open('a') as handle:
                handle.write(datetime.now().strftime('%Y-%m-%d %H:%M:%S') + ' [LOG ROTATION] ' + message + '\n')
        return code


if __name__ == '__main__':
    raise SystemExit(rotate_logs())
