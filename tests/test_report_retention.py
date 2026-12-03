import os
import fcntl
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch
from types import SimpleNamespace

from report_retention import prune_reports, report_limit
from ops.rotate_logs import rotate_logs


class RetentionTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)

    def reports(self, count):
        paths = []
        for n in range(count):
            path = self.root / f'20261201T0000{n:02d}Z-{n+1}.csv'
            path.write_text('sku,result\n')
            os.utime(path, (100+n, 100+n))
            paths.append(path)
        return paths

    def test_keeps_active_report_even_if_another_file_has_a_future_timestamp(self):
        paths = self.reports(5)
        self.assertEqual(prune_reports(self.root, 3, active=paths[0]), 2)
        self.assertEqual(set(self.root.glob('*.csv')), {paths[0], paths[3], paths[4]})

    def test_inputs_manual_reports_json_and_symlinks_are_preserved(self):
        paths = self.reports(5)
        manual = self.root/'stocktake-comparison.csv'
        recovery = self.root/'pending.json'
        manual.write_text('source data');recovery.write_text('{}')
        link = self.root/'20260101T000000-100.csv'
        link.symlink_to(manual)
        prune_reports(self.root, 1, active=paths[-1], exclude=(paths[0],))
        self.assertTrue(paths[0].exists())
        self.assertTrue(paths[-1].exists())
        self.assertTrue(manual.exists())
        self.assertTrue(recovery.exists())
        self.assertTrue(link.is_symlink())

    def test_import_report_naming_is_also_managed(self):
        old = self.root/'20261201T010000-123.csv'
        active = self.root/'20261201T020000-456.csv'
        old.write_text('old');active.write_text('new')
        self.assertEqual(prune_reports(self.root, 1, active=active), 1)
        self.assertFalse(old.exists())
        self.assertTrue(active.exists())

    def test_invalid_limit_does_not_delete_reports(self):
        paths = self.reports(3)
        for invalid in (0, -1, '', 'all', '3.5', None, True):
            with self.subTest(invalid=invalid):
                with self.assertRaises(ValueError):prune_reports(self.root, invalid, active=paths[-1])
                self.assertTrue(all(path.exists() for path in paths))
        self.assertEqual(report_limit('336'), 336)

    def test_failed_deletion_is_reported_without_failing_the_sync(self):
        paths = self.reports(2)
        with patch.object(Path, 'unlink', side_effect=PermissionError), self.assertLogs('report-retention', level='WARNING'):
            self.assertEqual(prune_reports(self.root, 1, active=paths[-1]), 0)


class RotationTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        (self.root/'logs').mkdir()
        self.log = self.root/'logs/synclet.log'
        self.log.write_text('existing history\n')
        self.lock = self.root/'synclet.lock'
        patcher = patch('ops.rotate_logs.LOCK_FILE', self.lock)
        patcher.start();self.addCleanup(patcher.stop)

    def test_rotation_notice_goes_to_new_log_and_history_remains_in_archive(self):
        def rotated(*args, **kwargs):
            self.log.rename(self.log.with_name('synclet.log.1'))
            self.log.write_text('')
            return SimpleNamespace(returncode=0, stdout='')
        with patch('ops.rotate_logs.shutil.which', return_value='/usr/sbin/logrotate'), patch('ops.rotate_logs.subprocess.run', side_effect=rotated):
            self.assertEqual(rotate_logs(self.root), 0)
        self.assertEqual((self.root/'logs/synclet.log.1').read_text(), 'existing history\n')
        self.assertIn('[LOG ROTATION]', self.log.read_text())

    def test_busy_sync_lock_skips_rotation(self):
        with self.lock.open('a') as lock, patch('ops.rotate_logs.subprocess.run') as run:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            self.assertEqual(rotate_logs(self.root), 0)
        run.assert_not_called()
        self.assertEqual(self.log.read_text(), 'existing history\n')

    def test_no_rotation_does_not_add_noise_and_errors_are_appended(self):
        with patch('ops.rotate_logs.shutil.which', return_value='/usr/sbin/logrotate'), patch('ops.rotate_logs.subprocess.run', return_value=SimpleNamespace(returncode=0, stdout='')):
            self.assertEqual(rotate_logs(self.root), 0)
        self.assertEqual(self.log.read_text(), 'existing history\n')
        with patch('ops.rotate_logs.shutil.which', return_value='/usr/sbin/logrotate'), patch('ops.rotate_logs.subprocess.run', return_value=SimpleNamespace(returncode=1, stdout='test error')):
            self.assertEqual(rotate_logs(self.root), 1)
        self.assertIn('Rotation failed: test error', self.log.read_text())


if __name__ == '__main__':
    unittest.main()
