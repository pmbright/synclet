import io
from contextlib import redirect_stdout
import unittest
from unittest.mock import Mock, patch

from action_logging import logged_action


class ActionLoggingTests(unittest.TestCase):
    def test_success_has_matching_direction_mode_duration_and_preserves_return(self):
        @logged_action('Invoice sync from Magento to QBO', boolean_result=True)
        def run():
            print('Invoice details')
            return True

        with redirect_stdout(io.StringIO()) as output, patch('action_logging.time.monotonic', side_effect=[10, 12.5]), self.assertLogs('synclet.action') as logs:
            self.assertIs(run(), True)
        self.assertEqual(output.getvalue(), 'Invoice details\n')
        self.assertIn('--- Starting Invoice sync from Magento to QBO; mode=LIVE ---', logs.output[0])
        self.assertIn('--- Finished Invoice sync from Magento to QBO; mode=LIVE; result=completed; duration=2.5s ---', logs.output[-1])

    def test_modes_and_failure_result_work_for_default_positional_and_keyword_apply(self):
        @logged_action('Stock sync from QBO to Magento', preview=True)
        def run(apply=False):
            return 1

        for args, kwargs, mode in [((), {}, 'DRY RUN'), ((True,), {}, 'LIVE'), ((), {'apply': True}, 'LIVE')]:
            with self.subTest(mode=mode), self.assertLogs('synclet.action') as logs:
                self.assertEqual(run(*args, **kwargs), 1)
            self.assertIn('mode=' + mode, logs.output[0])
            self.assertIn('result=completed with errors', logs.output[-1])

    def test_unexpected_failure_and_interruption_still_finish_without_logging_exception_payload(self):
        for error, outcome in [(RuntimeError('SECRET'), 'failed'), (KeyboardInterrupt(), 'interrupted')]:
            @logged_action('CSV import to QBO', preview=True)
            def run():
                raise error

            with self.subTest(outcome=outcome), self.assertLogs('synclet.action') as logs:
                with self.assertRaises(type(error)):
                    run()
            self.assertIn('--- Finished CSV import to QBO', logs.output[-1])
            self.assertIn('result=' + outcome, logs.output[-1])
            self.assertNotIn('SECRET', '\n'.join(logs.output))

    def test_stdout_is_flushed_before_start_and_finish(self):
        events = []

        @logged_action('Test action')
        def run():
            events.append('body')
            return 0

        with patch('action_logging.sys.stdout') as output, patch('action_logging.LOG.info') as log:
            output.flush.side_effect = lambda: events.append('flush')
            log.side_effect = lambda *args: events.append('banner')
            run()
        self.assertEqual(events, ['flush', 'banner', 'body', 'flush', 'banner'])

    def test_each_real_entry_point_logs_its_action_even_when_it_stops_early(self):
        import stock_import
        import stock_sync
        import synclet

        invoice = synclet.Synclet()
        invoice.db = Mock()
        invoice.db.connect.return_value = False
        with self.assertLogs('synclet.action') as logs, redirect_stdout(io.StringIO()):
            self.assertFalse(invoice.sync_orders())
        self.assertIn('Starting Invoice sync from Magento to QBO', logs.output[0])
        self.assertIn('Finished Invoice sync from Magento to QBO', logs.output[-1])
        with patch('stock_sync.Magento', side_effect=stock_sync.SyncError('test failure')), self.assertLogs('synclet.action') as logs:
            self.assertEqual(stock_sync.run_stock_sync(), 1)
        self.assertIn('Starting Stock sync from QBO to Magento', logs.output[0])
        self.assertIn('Finished Stock sync from QBO to Magento', logs.output[-1])
        with self.assertLogs('synclet.action') as logs:
            self.assertEqual(stock_import.run_stock_import('unused.csv', 'invalid-date'), 1)
        self.assertIn('Starting CSV import to QBO', logs.output[0])
        self.assertIn('Finished CSV import to QBO', logs.output[-1])
