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

    def test_prices_accept_zero_and_precision_and_blank_quantity(self):
        self.write([['BB-1', 'Stock', '', '0', '9.9029', 'Yes', 'No'],
                    ['BB-2', 'Stock', '3', '', '', '', '']],
                   ['SKU', 'Type', 'Quantity on Hand', 'Sales Price / Rate', 'Purchase Cost',
                    'Price / Rate Includes Tax', 'Purchase Cost Includes Tax'])
        rows, skipped = app.read_counts(self.path, WHEN, update='quantity,cost,price')
        self.assertEqual(skipped, 0)
        self.assertEqual(rows[0]['target_qty'], '')
        self.assertEqual(rows[0]['target_price'], '0')
        self.assertEqual(rows[0]['target_cost'], '9.9029')
        self.assertTrue(rows[0]['SalesTaxIncluded'])
        self.assertFalse(rows[0]['PurchaseTaxIncluded'])
        self.assertNotIn('target_price', rows[1])
        self.assertNotIn('target_cost', rows[1])

    def test_invalid_price_or_tax_flag_is_rejected_before_import(self):
        for value in ['-1', 'NaN', 'Infinity', '=A1', '1,50', '100000000000']:
            with self.subTest(value=value):
                self.write([['BB-1', 'Stock', '3', value]],
                           ['SKU', 'Type', 'Quantity on Hand', 'Purchase Cost'])
                with self.assertRaises(app.SyncError): app.read_counts(self.path, WHEN, update='cost')
        self.write([['BB-1', '3', '10', 'perhaps']],
                   ['SKU', 'Quantity on Hand', 'Sales Price / Rate', 'Price / Rate Includes Tax'])
        with self.assertRaises(app.SyncError): app.read_counts(self.path, WHEN, update='price')

    def test_selection_ignores_unselected_values_and_quantity_dates(self):
        self.write([['BB-1', 'invalid quantity', 'not a date', '=invalid price', '9.9029']],
                   ['SKU', 'Quantity on Hand', 'Quantity as-of Date', 'Sales Price / Rate', 'Purchase Cost'])
        rows, skipped = app.read_counts(self.path, WHEN, update='cost')
        self.assertEqual(skipped, 0)
        self.assertEqual(rows, [{'row': 2, 'sku': 'BB-1', 'target_qty': '', 'target_cost': '9.9029'}])

    def test_cost_and_price_selection_does_not_require_quantity_column(self):
        self.write([['BB-1', '5', '12']], ['SKU', 'Purchase Cost', 'Sales Price / Rate'])
        rows, _ = app.read_counts(self.path, WHEN, update='cost,price')
        self.assertEqual(rows[0]['target_qty'], '')
        self.assertEqual(rows[0]['target_cost'], '5')
        self.assertEqual(rows[0]['target_price'], '12')

    def test_missing_selected_column_fails_instead_of_silently_skipping(self):
        self.write([['BB-1', '5']], ['SKU', 'Quantity on Hand'])
        with self.assertRaisesRegex(app.SyncError, 'Purchase Cost'):
            app.read_counts(self.path, WHEN, update='cost')

    def test_default_selection_leaves_price_columns_unread(self):
        self.write([['BB-1', '5', '=invalid', 'bad']],
                   ['SKU', 'Quantity on Hand', 'Purchase Cost', 'Sales Price / Rate'])
        rows, _ = app.read_counts(self.path, WHEN)
        self.assertEqual(rows, [{'row': 2, 'sku': 'BB-1', 'target_qty': '5'}])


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
                                    sku_column='SKU', quantity_column='Quantity on Hand', update=('quantity',))
        invoice.assert_not_called()
        stock.assert_not_called()

    def test_cli_cost_price_only_apply_does_not_start_magento_stock_sync(self):
        import synclet
        with patch('stock_import.run_stock_import', return_value=0) as run, patch('stock_sync.run_stock_sync') as stock:
            self.assertEqual(synclet.main(['stock-import', 'counts.csv', '--date', WHEN,
                                          '--update=cost,price', '--apply']), 0)
        self.assertEqual(run.call_args.kwargs['update'], ('cost', 'price'))
        stock.assert_not_called()

    def test_cli_rejects_invalid_update_selection_before_starting_import(self):
        import synclet
        for value in ('', 'cost,', 'cost,cost', 'price,unknown'):
            with self.subTest(value=value), patch('stock_import.run_stock_import') as run, patch('sys.stderr', new=io.StringIO()):
                with self.assertRaises(SystemExit) as error:
                    synclet.main(['stock-import', 'counts.csv', '--date', WHEN, '--update=' + value])
                self.assertEqual(error.exception.code, 2)
                run.assert_not_called()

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


class PriceImportTests(unittest.TestCase):
    """Exercise price updates alongside real quantity-ledger state on disk."""

    setUp = ImportTests.setUp
    run_import = ImportTests.run_import

    def test_selected_cost_or_price_is_the_only_monetary_field_sent(self):
        source = self.path / 'selection.csv'
        with source.open('w', newline='') as handle:
            writer = csv.writer(handle)
            writer.writerow(['SKU', 'Quantity on Hand', 'Purchase Cost', 'Sales Price / Rate'])
            writer.writerow(['BB-1', '999', '9.9029', '35'])
        for selection, expected in [('cost', {'PurchaseCost': 9.9029}),
                                    ('price', {'UnitPrice': 35}),
                                    ('cost,price', {'PurchaseCost': 9.9029, 'UnitPrice': 35})]:
            with self.subTest(selection=selection):
                counts, _ = app.read_counts(source, WHEN, update=selection)
                directory = self.path / selection
                directory.mkdir()
                updated = item(qty=7)
                updated.update(expected)
                self.client.item.return_value = item(qty=7)
                self.client.update.return_value = updated
                self.client.update.reset_mock()
                code = app.import_counts(self.client, counts, WHEN, directory, io.StringIO(), apply=True)
                self.assertEqual(code, 0)
                self.client.update.assert_called_once()
                payload = self.client.update.call_args.args[0]
                self.assertEqual(payload, {'Id': '1', 'SyncToken': '4', 'sparse': True, **expected})

    def test_qbo_seven_decimal_rounding_is_reported_and_idempotent(self):
        self.counts[0].update(target_qty='', target_cost='1.00716666')
        updated = item()
        updated['PurchaseCost'] = 1.0071667
        self.client.update.return_value = updated
        code, rows = self.run_import(True)
        self.assertEqual(code, 0)
        self.assertEqual(rows[0]['target_cost'], '1.00716666')
        self.assertEqual(rows[0]['effective_cost'], '1.0071667')
        self.assertEqual(self.client.update.call_args.args[0]['PurchaseCost'], 1.0071667)
        self.client.inventory.return_value = [updated]
        self.assertEqual(self.run_import()[1][0]['result'], 'already_applied')
        self.client.update.assert_called_once()

    def test_old_unrounded_pending_payload_keeps_original_id_on_resume(self):
        self.counts[0].update(target_qty='', target_cost='1.00716666')
        self.client.update.side_effect = app.SyncError('timeout')
        self.assertEqual(self.run_import(True)[0], 1)
        ledger, = self.path.glob('prices-*.json')
        state = json.loads(ledger.read_text())
        state['operations']['BB-1']['payload']['PurchaseCost'] = 1.00716666
        ledger.write_text(json.dumps(state))
        saved = copy.deepcopy(state['operations']['BB-1'])
        updated = item()
        updated['PurchaseCost'] = 1.0071667
        self.client.inventory.return_value = [updated]
        self.client.update.side_effect = None
        self.client.update.return_value = updated
        self.assertEqual(self.run_import(True)[0], 0)
        self.assertEqual(self.client.update.call_args.args, (saved['payload'], saved['request_id']))

    def test_matching_rounded_cost_needs_no_update(self):
        self.counts[0].update(target_qty='', target_cost='1.00716666')
        current = item()
        current['PurchaseCost'] = 1.0071667
        self.client.inventory.return_value = [current]
        self.assertEqual(self.run_import()[1][0]['result'], 'unchanged')
        self.client.update.assert_not_called()

    def test_cost_only_log_line_is_clear_about_unselected_fields(self):
        self.counts[0].update(target_qty='', target_cost='71.03')
        current = item()
        current['PurchaseCost'] = 69.3
        updated = copy.deepcopy(current)
        updated['PurchaseCost'] = 71.03
        self.client.inventory.return_value = [current]
        self.client.item.return_value = current
        self.client.update.return_value = updated
        with self.assertLogs('stock-import', level='INFO') as capture:
            self.assertEqual(self.run_import(True)[0], 0)
        line = next(value for value in capture.output if "SKU 'BB-1'" in value)
        self.assertIn('quantity: not selected; price: not selected; cost: 69.30 -> 71.03 (updated)', line)
        self.assertEqual(line.count('updated'), 1)

    def test_price_preview_shows_old_and_new_values_without_writes(self):
        self.counts[0].update(target_qty='5', target_price='35', target_cost='9.9029')
        code, rows = self.run_import()
        self.assertEqual(code, 0)
        self.assertEqual(rows[0]['quantity_result'], 'unchanged')
        self.assertEqual(rows[0]['price_result'], 'would_update')
        self.assertEqual(rows[0]['old_price'], '30.5')
        self.assertEqual(rows[0]['target_cost'], '9.9029')
        self.client.update.assert_not_called()
        self.assertEqual(list(self.path.glob('*.json')), [])

    def test_adding_prices_reuses_legacy_stocktake_ledger_after_later_sales(self):
        # This first call creates the exact quantity state used before price import existed.
        self.assertEqual(self.run_import(True)[0], 0)
        legacy, = self.path.glob('*.json')
        legacy_bytes = legacy.read_bytes()
        self.client.inventory.return_value = [item(qty=8)]
        self.client.item.return_value = item(qty=8)
        updated = item(qty=8)
        updated.update(UnitPrice=35, PurchaseCost=9.9029)
        self.client.update.return_value = updated
        self.client.update.reset_mock()
        self.counts[0].update(target_price='35', target_cost='9.9029')
        code, rows = self.run_import(True)
        self.assertEqual(code, 0)
        self.assertEqual(rows[0]['quantity_result'], 'already_applied')
        self.assertEqual(rows[0]['price_result'], 'updated')
        payload, _ = self.client.update.call_args.args
        self.assertEqual(payload, {'Id': '1', 'SyncToken': '4', 'sparse': True,
                                   'UnitPrice': 35, 'PurchaseCost': 9.9029})
        self.client.update.assert_called_once()
        self.assertEqual(legacy.read_bytes(), legacy_bytes)

    def test_blank_quantity_price_only_update_does_not_adjust_stock(self):
        self.counts[0].update(target_qty='', target_cost='0')
        updated = item(qty=7)
        updated['PurchaseCost'] = 0
        self.client.item.return_value = item(qty=7)
        self.client.update.return_value = updated
        code, rows = self.run_import(True)
        self.assertEqual(code, 0)
        payload, _ = self.client.update.call_args.args
        self.assertEqual(set(payload), {'Id', 'SyncToken', 'sparse', 'PurchaseCost'})
        self.assertEqual(rows[0]['quantity_result'], 'not_requested')
        self.assertEqual(len(list(self.path.glob('*.json'))), 1)

    def test_both_phases_use_fresh_item_and_separate_reports(self):
        self.counts[0].update(target_price='35')
        after_quantity = item(qty=9)
        after_quantity['SyncToken'] = '5'
        after_prices = copy.deepcopy(after_quantity)
        after_prices['UnitPrice'] = 35
        self.client.item.side_effect = [item(), after_quantity]
        self.client.update.side_effect = [after_quantity, after_prices]
        code, rows = self.run_import(True)
        self.assertEqual(code, 0)
        self.assertEqual(rows[0]['quantity_result'], 'updated')
        self.assertEqual(rows[0]['price_result'], 'updated')
        self.assertEqual(self.client.update.call_args_list[1].args[0]['SyncToken'], '5')
        self.assertEqual(len(list(self.path.glob('*.json'))), 2)

    def test_price_failure_retry_never_repeats_successful_stock_update(self):
        self.counts[0].update(target_price='35')
        after_quantity = item(qty=9)
        self.client.item.side_effect = [item(), after_quantity]
        self.client.update.side_effect = [after_quantity, app.SyncError('timeout')]
        self.assertEqual(self.run_import(True)[0], 1)
        pending = self.client.update.call_args
        self.client.inventory.return_value = [item(qty=8)]
        updated = item(qty=8)
        updated['UnitPrice'] = 35
        self.client.update.side_effect = None
        self.client.update.return_value = updated
        self.client.item.reset_mock()
        self.assertEqual(self.run_import(True)[0], 0)
        self.assertEqual(self.client.update.call_args, pending)
        self.client.item.assert_not_called()
        self.assertEqual(self.client.update.call_count, 3)

    def test_price_or_tax_change_during_preflight_stops_price_write(self):
        self.counts[0].update(target_qty='', target_price='35', SalesTaxIncluded=False)
        for changes in ({'UnitPrice': 31}, {'SalesTaxIncluded': True}):
            with self.subTest(changes=changes):
                current = item()
                current.update(changes)
                self.client.item.return_value = current
                self.assertEqual(self.run_import(True)[0], 1)
                self.client.update.assert_not_called()

    def test_tax_mismatch_preflight_prevents_every_write(self):
        self.counts[0].update(target_price='35', SalesTaxIncluded=True)
        self.counts.append({'row': 3, 'sku': 'BB-2', 'target_qty': '9'})
        self.client.inventory.return_value = [item(), item('BB-2', '2')]
        code, rows = self.run_import(True)
        self.assertEqual(code, 1)
        self.assertIn('includes-tax', rows[0]['detail'])
        self.assertEqual(rows[1]['result'], 'not_applied')
        self.client.update.assert_not_called()

    def test_repeat_price_import_does_not_reset_later_price_changes(self):
        self.counts[0].update(target_qty='', target_price='35')
        updated = item()
        updated['UnitPrice'] = 35
        self.client.update.return_value = updated
        self.assertEqual(self.run_import(True)[0], 0)
        self.client.inventory.return_value = [item()]
        self.assertEqual(self.run_import(True)[1][0]['price_result'], 'already_applied')
        self.client.update.assert_called_once()

    def test_wrong_returned_price_is_not_marked_applied(self):
        self.counts[0].update(target_qty='', target_price='35')
        self.client.update.return_value = item()
        self.assertEqual(self.run_import(True)[0], 1)
        ledger, = self.path.glob('prices-*.json')
        self.assertEqual(json.loads(ledger.read_text())['operations']['BB-1']['status'], 'pending')

    def test_changed_price_targets_start_new_price_batch_without_resetting_stock(self):
        self.assertEqual(self.run_import(True)[0], 0)
        self.counts[0]['target_price'] = '35'
        self.client.item.return_value = item(qty=8)
        self.client.inventory.return_value = [item(qty=8)]
        priced = item(qty=8)
        priced['UnitPrice'] = 35
        self.client.update.return_value = priced
        self.assertEqual(self.run_import(True)[0], 0)
        self.counts[0]['target_price'] = '36'
        self.client.inventory.return_value = [priced]
        self.client.item.return_value = priced
        repriced = copy.deepcopy(priced)
        repriced['UnitPrice'] = 36
        self.client.update.return_value = repriced
        code, rows = self.run_import(True)
        self.assertEqual(code, 0)
        self.assertEqual(rows[0]['quantity_result'], 'already_applied')
        self.assertNotIn('QtyOnHand', self.client.update.call_args.args[0])
        self.assertEqual(len(list(self.path.glob('prices-*.json'))), 2)

    def test_omitted_qbo_zero_price_and_equivalent_decimal_targets(self):
        zero = item()
        zero.pop('UnitPrice')
        self.client.inventory.return_value = [zero]
        self.counts[0].update(target_qty='', target_price='0.00')
        self.assertEqual(self.run_import(True)[0], 0)
        ledger, = self.path.glob('prices-*.json')
        self.counts[0]['target_price'] = '0'
        code, rows = self.run_import(True)
        self.assertEqual(code, 0)
        self.assertEqual(rows[0]['price_result'], 'already_applied')
        self.assertEqual(list(self.path.glob('prices-*.json')), [ledger])
        self.client.update.assert_not_called()


class CsvProgressTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.path = self.root / 'stocktake.csv'
        self.state = self.root / 'tmp'
        self.state.mkdir()
        self.client = Mock(realm='123')
        self.client.inventory.return_value = [item()]
        self.client.item.return_value = item()
        self.client.update.return_value = item(qty=9)
        self.write([['BB-1', 'Stock', '9', '10.5', '35']])

    def write(self, rows, extra_headers=()):
        with self.path.open('w', encoding='utf-8-sig', newline='') as handle:
            writer = csv.writer(handle)
            writer.writerow(['SKU', 'Type', 'Quantity on Hand', 'Purchase Cost', 'Sales Price / Rate', *extra_headers])
            writer.writerows(rows)

    def csv_rows(self):
        with self.path.open(encoding='utf-8-sig', newline='') as handle:
            return list(csv.DictReader(handle))

    def run_import(self, apply=True, update='quantity', progress=None, legacy_dir=None):
        callback = (progress or app.CsvProgress(self.path)) if apply else None
        counts, _ = app.read_counts(self.path, WHEN, update=update)
        report = io.StringIO()
        code = app.import_counts(self.client, counts, WHEN, self.state, report,
                                 apply, progress=callback, legacy_dir=legacy_dir)
        return code, list(csv.DictReader(io.StringIO(report.getvalue())))

    def test_completed_import_marks_source_and_removes_only_its_recovery_json(self):
        unrelated = self.state / 'other-import.json'
        unrelated.write_text('{}')
        self.assertEqual(self.run_import()[0], 0)
        source = self.csv_rows()[0]
        self.assertEqual(source['Quantity Imported'], 'Yes')
        self.assertEqual(source['Cost Imported'], '')
        self.assertEqual(source['Price Imported'], '')
        self.assertEqual(list(self.state.glob('*.json')), [unrelated])
        self.assertTrue(self.path.read_bytes().startswith(b'\xef\xbb\xbf'))
        self.client.inventory.return_value = [item(qty=8)]
        self.assertEqual(self.run_import()[1][0]['quantity_result'], 'already_applied')
        self.client.update.assert_called_once()

    def test_dry_run_does_not_change_csv_or_add_flags(self):
        before = self.path.read_bytes()
        self.assertEqual(self.run_import(apply=False)[0], 0)
        self.assertEqual(self.path.read_bytes(), before)
        self.assertEqual(list(self.state.glob('*.json')), [])
        self.client.update.assert_not_called()

    def test_partial_failure_marks_only_successful_field_and_resumes_saved_request(self):
        self.client.item.side_effect = [item(), item(qty=9)]
        self.client.update.side_effect = [item(qty=9), app.SyncError('timeout')]
        self.assertEqual(self.run_import(update='quantity,cost')[0], 1)
        pending = self.client.update.call_args
        self.assertEqual(self.csv_rows()[0]['Quantity Imported'], 'Yes')
        self.assertEqual(self.csv_rows()[0]['Cost Imported'], '')
        self.assertTrue(list(self.state.glob('*.json')))
        self.client.inventory.return_value = [item(qty=8)]
        updated = item(qty=8)
        updated['PurchaseCost'] = 10.5
        self.client.update.side_effect = None
        self.client.update.return_value = updated
        self.assertEqual(self.run_import(update='quantity,cost')[0], 0)
        self.assertEqual(self.client.update.call_args, pending)
        self.assertEqual(self.csv_rows()[0]['Cost Imported'], 'Yes')
        self.assertEqual(list(self.state.glob('*.json')), [])

    def test_previous_cost_flag_excludes_cost_from_combined_price_update(self):
        self.write([['BB-1', 'Stock', '9', '10.5', '35', 'Yes']], ['Cost Imported'])
        current = item()
        current['PurchaseCost'] = 20
        self.client.inventory.return_value = [current]
        self.client.item.return_value = current
        updated = copy.deepcopy(current)
        updated['UnitPrice'] = 35
        self.client.update.return_value = updated
        self.assertEqual(self.run_import(update='cost,price')[0], 0)
        payload = self.client.update.call_args.args[0]
        self.assertNotIn('PurchaseCost', payload)
        self.assertNotIn('QtyOnHand', payload)
        self.assertEqual(self.csv_rows()[0]['Price Imported'], 'Yes')

    def test_csv_write_failure_keeps_recovery_state_and_never_repeats_completed_write(self):
        failed = Mock(side_effect=OSError('disk full'))
        with self.assertRaises(OSError): self.run_import(progress=failed)
        self.assertTrue(list(self.state.glob('*.json')))
        self.assertNotIn('Quantity Imported', self.csv_rows()[0])
        self.client.inventory.return_value = [item(qty=8)]
        self.assertEqual(self.run_import()[0], 0)
        self.client.update.assert_called_once()
        self.assertEqual(list(self.state.glob('*.json')), [])

    def test_external_csv_edits_are_not_overwritten(self):
        progress = app.CsvProgress(self.path)
        original = self.path.read_bytes()
        edited = original.replace(b'BB-1', b'BB-EDITED')
        def callback(row):
            self.path.write_bytes(edited)
            progress(row)
        with self.assertRaisesRegex(app.SyncError, 'CSV changed'):
            self.run_import(progress=callback)
        self.assertEqual(self.path.read_bytes(), edited)
        self.assertTrue(list(self.state.glob('*.json')))

    def test_legacy_log_state_is_backfilled_into_flags_before_cleanup(self):
        counts, _ = app.read_counts(self.path, WHEN)
        legacy = self.root / 'logs'
        legacy.mkdir()
        self.assertEqual(app.import_counts(self.client, counts, WHEN, legacy, io.StringIO(), True), 0)
        self.client.inventory.return_value = [item(qty=8)]
        self.assertEqual(self.run_import(legacy_dir=legacy)[0], 0)
        self.assertEqual(self.csv_rows()[0]['Quantity Imported'], 'Yes')
        self.client.update.assert_called_once()
        self.assertEqual(list(legacy.glob('*.json')), [])

    def test_clearing_flag_creates_fresh_request_ids_for_a_new_intentional_import(self):
        self.assertEqual(self.run_import()[0], 0)
        original_id = self.client.update.call_args.args[1]
        self.write([['BB-1', 'Stock', '9', '10.5', '35']])
        self.client.inventory.return_value = [item(qty=8)]
        self.client.item.return_value = item(qty=8)
        self.assertEqual(self.run_import()[0], 0)
        self.assertNotEqual(self.client.update.call_args.args[1], original_id)
        self.assertEqual(self.client.update.call_count, 2)

    def test_imported_flag_cannot_hide_a_pending_request(self):
        self.client.update.side_effect = app.SyncError('timeout')
        self.assertEqual(self.run_import()[0], 1)
        self.write([['BB-1', 'Stock', '9', '10.5', '35', 'Yes']], ['Quantity Imported'])
        self.client.update.reset_mock()
        self.assertEqual(self.run_import()[0], 1)
        self.client.update.assert_not_called()
        self.assertTrue(list(self.state.glob('*.json')))

    def test_cli_uses_temporary_recovery_but_keeps_csv_report(self):
        with patch('stock_import.APP_DIR', self.root), patch('stock_import.StockImportClient', return_value=self.client):
            self.assertEqual(app.run_stock_import(self.path, WHEN, apply=True), 0)
        self.assertEqual(self.csv_rows()[0]['Quantity Imported'], 'Yes')
        self.assertEqual(list((self.root / 'tmp/stock-import').glob('*.json')), [])
        self.assertEqual(len(list((self.root / 'logs/stock-import').glob('*.csv'))), 1)

    def test_unwritable_csv_fails_before_connecting_to_quickbooks(self):
        with patch('stock_import.tempfile.mkstemp', side_effect=OSError('read only')), patch('stock_import.StockImportClient') as client:
            self.assertEqual(app.run_stock_import(self.path, WHEN, apply=True), 1)
        client.assert_not_called()


if __name__ == '__main__':
    unittest.main()
