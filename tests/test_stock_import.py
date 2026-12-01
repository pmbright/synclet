import copy
import csv
from datetime import date
from decimal import Decimal
import io
import json
import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import Mock, patch

import stock_import as app


WHEN = '2026-11-30'


def item(sku='BB-1', item_id='1', qty=5):
    return {'Id': item_id, 'Sku': sku, 'Name': sku, 'Type': 'Inventory', 'Active': True,
            'TrackQtyOnHand': True, 'QtyOnHand': qty, 'SyncToken': '4', 'InvStartDate': '2020-01-01',
            'UnitPrice': 30.5, 'PurchaseCost': 12.25, 'Taxable': True,
            'AssetAccountRef': {'value': '10'}, 'IncomeAccountRef': {'value': '11'},
            'ExpenseAccountRef': {'value': '12'}, 'MetaData': {'LastUpdatedTime': 'test'}}


class CsvTests(unittest.TestCase):
    def setUp(self):
        self.directory = tempfile.TemporaryDirectory()
        self.addCleanup(self.directory.cleanup)
        self.path = Path(self.directory.name) / 'counts.csv'

    def write(self, rows, header=None):
        with self.path.open('w', encoding='utf-8-sig', newline='') as f:
            writer = csv.writer(f)
            writer.writerow(header or ['SKU', 'Type', 'Quantity on Hand', 'Quantity as-of Date'])
            writer.writerows(rows)

    def test_actual_export_headers_skip_nonstock_and_keep_zero_negative_fractional_counts(self):
        self.write([['001', 'Stock', '0', ''], ['BB-2', 'Stock', '-2', '30/11/2026'],
                    ['BB-3', 'Stock', '30.5', ''], ['SERVICE', 'Service', '', ''],
                    ['NON-STOCK', 'Non-stock', '', '']])
        counts, skipped = app.read_counts(self.path, WHEN)
        self.assertEqual(skipped, 2)
        self.assertEqual([(r['sku'], r['target_qty']) for r in counts], [('001', '0'), ('BB-2', '-2'), ('BB-3', '30.5')])

    def test_blank_stock_count_is_not_zero(self):
        self.write([['BB-1', 'Stock', '', '']])
        with self.assertRaises(app.SyncError): app.read_counts(self.path, WHEN)

    def test_blank_count_is_skipped_when_other_stock_rows_are_valid(self):
        self.write([['BB-1', 'Stock', '', ''], ['BB-2', 'Stock', '2', '']])
        counts, skipped = app.read_counts(self.path, WHEN)
        self.assertEqual([r['sku'] for r in counts], ['BB-2'])
        self.assertEqual(skipped, 1)

    def test_duplicate_sku_is_not_summed_or_applied_twice(self):
        self.write([['BB-1', 'Stock', '1', ''], ['BB-1', 'Stock', '2', '']])
        with self.assertRaises(app.SyncError): app.read_counts(self.path, WHEN)

    def test_bad_numbers_and_formula_cells_are_rejected(self):
        for value in ['NaN', 'Infinity', '=A1+1', '1,5', '']:
            with self.subTest(value=value):
                self.write([['BB-1', 'Stock', value, '']])
                with self.assertRaises(app.SyncError): app.read_counts(self.path, WHEN)

    def test_conflicting_as_of_date_is_rejected(self):
        self.write([['BB-1', 'Stock', '1', '29/11/2026']])
        with self.assertRaises(app.SyncError): app.read_counts(self.path, WHEN)

    def test_uk_and_iso_dates_are_equivalent(self):
        self.assertEqual(app.adjustment_date('30/11/2026'), WHEN)
        self.assertEqual(app.adjustment_date(WHEN), WHEN)

    def test_invalid_date_and_future_date_rejected(self):
        for value in ['31/11/2026', '2099-01-01']:
            with self.assertRaises(app.SyncError): app.adjustment_date(value)


class ImportTests(unittest.TestCase):
    def setUp(self):
        self.directory = tempfile.TemporaryDirectory()
        self.addCleanup(self.directory.cleanup)
        self.path = Path(self.directory.name)
        self.client = Mock(realm='123')
        self.client.inventory.return_value = [item()]
        self.client.item.return_value = item()
        self.client.update.return_value = item(qty=9)
        self.counts = [{'row': 2, 'sku': 'BB-1', 'target_qty': '9'}]

    def run_import(self, apply=False):
        report = io.StringIO()
        code = app.import_counts(self.client, self.counts, WHEN, self.path, report, apply)
        return code, list(csv.DictReader(io.StringIO(report.getvalue())))

    def test_preview_has_no_product_updates_or_ledger_writes(self):
        code, rows = self.run_import()
        self.assertEqual(code, 0)
        self.assertEqual(rows[0]['result'], 'would_update')
        self.assertEqual(rows[0]['old_qty'], '5')
        self.assertEqual(rows[0]['target_qty'], '9')
        self.client.update.assert_not_called()
        self.assertEqual(list(self.path.glob('*.json')), [])

    def test_apply_sets_total_not_an_increment_and_preserves_product_data(self):
        code, rows = self.run_import(True)
        self.assertEqual(code, 0)
        payload, request_id = self.client.update.call_args.args
        self.assertEqual(payload['QtyOnHand'], 9)
        self.assertEqual(payload['InvStartDate'], WHEN)
        for key in ['Sku', 'Name', 'UnitPrice', 'PurchaseCost', 'AssetAccountRef', 'ExpenseAccountRef', 'IncomeAccountRef', 'Taxable']:
            self.assertEqual(payload[key], item()[key])
        self.assertEqual(payload['SyncToken'], '4')
        self.assertFalse(payload['sparse'])
        self.assertNotIn('MetaData', payload)
        self.assertLessEqual(len(request_id), 50)
        self.assertEqual(rows[0]['result'], 'updated')
        ledger, = self.path.glob('*.json')
        self.assertEqual(ledger.stat().st_mode & 0o777, 0o600)

    def test_repeat_import_does_not_reset_stock_after_later_sales(self):
        self.assertEqual(self.run_import(True)[0], 0)
        self.client.inventory.return_value = [item(qty=8)]
        code, rows = self.run_import(True)
        self.assertEqual(code, 0)
        self.assertEqual(rows[0]['result'], 'already_applied')
        self.client.update.assert_called_once()

    def test_originally_unchanged_rows_are_also_protected_from_reapplying(self):
        self.client.inventory.return_value = [item(qty=9)]
        self.assertEqual(self.run_import(True)[0], 0)
        self.client.inventory.return_value = [item(qty=8)]
        self.assertEqual(self.run_import(True)[1][0]['result'], 'already_applied')
        self.client.update.assert_not_called()

    def test_one_unknown_sku_prevents_all_writes(self):
        self.counts.append({'row': 3, 'sku': 'UNKNOWN', 'target_qty': '1'})
        code, rows = self.run_import(True)
        self.assertEqual(code, 1)
        self.assertEqual(rows[0]['result'], 'not_applied')
        self.client.update.assert_not_called()

    def test_duplicate_quickbooks_matches_prevent_all_writes(self):
        self.client.inventory.return_value = [item(), item(item_id='2')]
        self.assertEqual(self.run_import(True)[0], 1)
        self.client.update.assert_not_called()

    def test_stock_movement_during_preflight_aborts_that_product(self):
        self.client.item.return_value = item(qty=4)
        self.assertEqual(self.run_import(True)[0], 1)
        self.client.update.assert_not_called()

    def test_date_before_inventory_start_prevents_writes(self):
        record = item()
        record['InvStartDate'] = '2026-12-01'
        self.client.inventory.return_value = [record]
        self.assertEqual(self.run_import(True)[0], 1)
        self.client.update.assert_not_called()

    def test_uncertain_result_is_retried_with_identical_saved_request(self):
        self.client.update.side_effect = app.SyncError('connection failed')
        self.assertEqual(self.run_import(True)[0], 1)
        first = self.client.update.call_args
        self.client.inventory.return_value = [item(qty=9)]
        self.client.update.side_effect = None
        self.assertEqual(self.run_import(True)[0], 0)
        self.assertEqual(self.client.update.call_args, first)

    def test_partial_success_is_not_reapplied_when_other_product_retries(self):
        self.counts.append({'row': 3, 'sku': 'BB-2', 'target_qty': '9'})
        self.client.inventory.return_value = [item(), item('BB-2', '2')]
        self.client.item.side_effect = [item(), item('BB-2', '2')]
        self.client.update.side_effect = [item(qty=9), app.ApiError(400)]
        self.assertEqual(self.run_import(True)[0], 1)
        self.client.update.side_effect = None
        self.client.update.return_value = item('BB-2', '2', 9)
        self.assertEqual(self.run_import(True)[0], 0)
        self.assertEqual(self.client.update.call_count, 3)

    def test_replaced_product_id_does_not_reuse_old_pending_payload(self):
        self.client.update.side_effect = app.SyncError('connection failed')
        self.run_import(True)
        self.client.inventory.return_value = [item(item_id='different')]
        self.client.update.reset_mock()
        self.assertEqual(self.run_import(True)[0], 1)
        self.client.update.assert_not_called()

    def test_returned_wrong_quantity_is_not_marked_applied(self):
        self.client.update.return_value = item(qty=5)
        self.assertEqual(self.run_import(True)[0], 1)
        ledger, = self.path.glob('*.json')
        self.assertEqual(json.loads(ledger.read_text())['operations']['BB-1']['status'], 'pending')

    def test_cli_uses_importer_without_starting_invoice_or_stock_sync(self):
        import synclet
        with patch('stock_import.run_stock_import', return_value=0) as run, patch('synclet.Synclet') as invoice, patch('stock_sync.run_stock_sync') as stock:
            self.assertEqual(synclet.main(['stock-import', 'counts.csv', '--date', '30/11/2026']), 0)
        run.assert_called_once_with('counts.csv', '30/11/2026', apply=False,
                                    sku_column='SKU', quantity_column='Quantity on Hand')
        invoice.assert_not_called()
        stock.assert_not_called()

    def test_live_import_syncs_magento_only_after_qbo_success(self):
        import synclet
        for import_result, stock_result in [(0, 0), (0, 1), (1, 0)]:
            with self.subTest(import_result=import_result, stock_result=stock_result):
                calls = Mock()
                with patch('stock_import.run_stock_import', return_value=import_result) as importing, patch('stock_sync.run_stock_sync', return_value=stock_result) as stock:
                    calls.attach_mock(importing, 'importing')
                    calls.attach_mock(stock, 'stock')
                    result = synclet.main(['stock-import', 'counts.csv', '--date', WHEN, '--apply'])
                self.assertEqual(result, import_result or stock_result)
                if import_result:
                    stock.assert_not_called()
                else:
                    stock.assert_called_once_with(apply=True)
                    self.assertEqual([c[0] for c in calls.mock_calls], ['importing', 'stock'])

    def test_item_endpoint_uses_request_id_and_preserves_historical_account_assignments(self):
        http, store = Mock(), Mock()
        store.get_valid_tokens.return_value = {'realm_id': '123', 'access_token': 'test-token'}
        client = app.StockImportClient({'base_url': 'https://quickbooks.api.intuit.com'}, http, token_store=store)
        http.request.return_value = {'Item': item(qty=9)}
        payload = app.update_payload(item(), '9', WHEN)
        client.update(payload, 'stable-request-id')
        from urllib.parse import parse_qs, urlsplit
        method, url, token, sent = http.request.call_args.args
        self.assertEqual(method, 'POST')
        self.assertTrue(urlsplit(url).path.endswith('/company/123/item'))
        self.assertEqual(parse_qs(urlsplit(url).query), {
            'requestid': ['stable-request-id'], 'include': ['donotupdateaccountontxns']})
        self.assertEqual(sent, payload)


if __name__ == '__main__':
    unittest.main()
