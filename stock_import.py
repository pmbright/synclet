"""Import stock counts, purchase costs and sales prices into QBO inventory items."""
import copy
import csv
from datetime import date, datetime
from decimal import Decimal, InvalidOperation, ROUND_HALF_UP
import fcntl
import hashlib
import json
import io
import logging
import os
from pathlib import Path
import tempfile
import uuid
from urllib.parse import quote, urlencode

from config import APP_DIR, CSV_REPORT_KEEP, QBO_CONFIG
from stock_sync import ApiError, Http, QuickBooks, SyncError
from action_logging import logged_action
from report_retention import prune_reports, report_limit

LOG = logging.getLogger('stock-import')
IMPORTED_COLUMNS = {'quantity': 'Quantity Imported', 'cost': 'Cost Imported', 'price': 'Price Imported'}
PRICE_FIELDS = (
    ('target_price', 'UnitPrice', 'Sales Price / Rate', 'SalesTaxIncluded', 'Price / Rate Includes Tax'),
    ('target_cost', 'PurchaseCost', 'Purchase Cost', 'PurchaseTaxIncluded', 'Purchase Cost Includes Tax'),
)


def update_fields(value):
    """Validate and canonicalize the explicit set of CSV values to import."""
    values = value.split(',') if isinstance(value, str) else list(value)
    values = [field.strip().lower() for field in values]
    if not values or any(field not in ('quantity', 'cost', 'price') for field in values):
        raise SyncError('Use quantity, cost, price, or a comma-separated list such as cost,price')
    if len(values) != len(set(values)):
        raise SyncError('Each --update field may be specified only once')
    return tuple(field for field in ('quantity', 'cost', 'price') if field in values)


def adjustment_date(value):
    for pattern in ('%Y-%m-%d', '%d/%m/%Y'):
        try:
            result = datetime.strptime(value, pattern).date()
            if result > date.today():
                raise SyncError('The stock adjustment date cannot be in the future')
            return result.isoformat()
        except ValueError:
            continue
    raise SyncError('Use a date such as 2026-11-30 or 30/11/2026')


def quantity(value, label):
    try:
        if isinstance(value, bool) or value is None:
            raise InvalidOperation
        result = Decimal(str(value).strip())
        if not result.is_finite():
            raise InvalidOperation
        # Ensure the JSON numeric representation will not silently lose precision.
        if Decimal(str(float(result))) != result:
            raise InvalidOperation
        return result
    except (InvalidOperation, ValueError, OverflowError):
        raise SyncError(f'{label}: expected a finite quantity using a decimal point') from None


def money(value, label):
    result = quantity(value, label)
    if result < 0 or result > Decimal('99999999999'):
        raise SyncError(f'{label}: expected an amount between 0 and 99999999999')
    return result


def qbo_money(value, label):
    """QBO product costs and sales rates are stored to seven decimal places."""
    return money(value, label).quantize(Decimal('0.0000001'), rounding=ROUND_HALF_UP)


def included_tax(value, label):
    value = str(value).strip().lower()
    if value in ('yes', 'true', '1'):
        return True
    if value in ('no', 'false', '0'):
        return False
    raise SyncError(f'{label}: expected Yes/No or True/False')


def read_counts(path, when, sku_column='SKU', quantity_column='Quantity on Hand', update='quantity'):
    """Ignore service/non-stock rows; blank quantity/price cells never mean zero."""
    selected = update_fields(update)
    counts, seen, skipped = [], set(), 0
    with Path(path).open(encoding='utf-8-sig', newline='') as handle:
        reader = csv.DictReader(handle)
        headers = reader.fieldnames or []
        if len(headers) != len(set(headers)):
            raise SyncError('CSV contains duplicate column headings')
        required = [sku_column]
        if 'quantity' in selected:
            required.append(quantity_column)
        required.extend(column for target, _, column, _, _ in PRICE_FIELDS if target[7:] in selected)
        missing = [column for column in required if column not in headers]
        if missing:
            raise SyncError('CSV is missing selected columns: ' + ', '.join(missing))
        for line, row in enumerate(reader, 2):
            if not any(value for value in row.values()):
                continue
            if None in row:
                raise SyncError(f'CSV row {line}: too many columns')
            kind = (row.get('Type') or '').strip().lower()
            if kind in ('non-stock', 'noninventory', 'non-inventory', 'service', 'category', 'group'):
                skipped += 1
                continue
            if kind and kind not in ('stock', 'inventory'):
                raise SyncError(f'CSV row {line}: unsupported product type {kind!r}')
            sku = (row.get(sku_column) or '').strip()
            if not sku:
                raise SyncError(f'CSV row {line}: stock product has no SKU')
            if sku in seen:
                raise SyncError(f'CSV row {line}: duplicate SKU {sku!r}')
            seen.add(sku)
            count = {'row': line, 'sku': sku, 'target_qty': ''}
            imported = {}
            for field in selected:
                value = (row.get(IMPORTED_COLUMNS[field]) or '').strip()
                if value and included_tax(value, f'CSV row {line}, {IMPORTED_COLUMNS[field]}'):
                    imported[field] = True
            if imported:
                count['_imported'] = imported
            label = f'CSV row {line}, SKU {sku!r}'
            for target, field, column, tax_field, tax_column in PRICE_FIELDS:
                if target[7:] in selected and (row.get(column) or '').strip():
                    count[target] = str(money(row[column], f'{label}, {column}'))
                    if (row.get(tax_column) or '').strip():
                        count[tax_field] = included_tax(row[tax_column], f'{label}, {tax_column}')
            if 'quantity' in selected and (row.get(quantity_column) or '').strip():
                count['target_qty'] = str(quantity(row[quantity_column], label))
            elif 'quantity' in selected:
                LOG.warning('CSV row %d, SKU %r has a blank stock count; quantity left unchanged', line, sku)
            if not count['target_qty'] and not any(target in count for target, *_ in PRICE_FIELDS):
                skipped += 1
                continue
            source_date = (row.get('Quantity as-of Date') or '').strip()
            if count['target_qty'] and not imported.get('quantity') and source_date and adjustment_date(source_date) != when:
                raise SyncError(f'CSV row {line}: as-of date differs from --date')
            counts.append(count)
    if not counts:
        raise SyncError('CSV contains no inventory quantities, costs or prices to import')
    return counts, skipped


class CsvProgress:
    """Atomically mark successful fields in the source CSV after JSON is saved."""
    def __init__(self, path):
        self.path = Path(path).resolve()
        self.original = self.path.read_bytes()
        self.encoding = 'utf-8-sig' if self.original.startswith(b'\xef\xbb\xbf') else 'utf-8'
        reader = csv.DictReader(io.StringIO(self.original.decode(self.encoding), newline=''))
        self.headers = list(reader.fieldnames or [])
        self.rows = list(reader)
        self.mode = self.path.stat().st_mode & 0o777
        self.newline = '\r\n' if b'\r\n' in self.original else '\n'
        # Fail before QBO writes if atomic replacement cannot be prepared here.
        fd, name = tempfile.mkstemp(prefix='.synclet-csv-', dir=self.path.parent)
        os.close(fd)
        Path(name).unlink()

    def check(self):
        if self.path.read_bytes() != self.original:
            raise SyncError('Source CSV changed during import; edits preserved. Review saved requests before resuming')

    def __call__(self, row):
        successes = {'updated', 'unchanged', 'already_applied'}
        marked = []
        if row.get('target_qty') and row['quantity_result'] in successes:
            marked.append('quantity')
        if row['price_result'] in successes:
            marked.extend(field for field in ('cost', 'price') if row.get('target_' + field) is not None)
        if not marked:
            return
        source = self.rows[int(row['row']) - 2]
        if all(source.get(IMPORTED_COLUMNS[field]) == 'Yes' for field in marked):
            return
        self.check()
        for column in IMPORTED_COLUMNS.values():
            if column not in self.headers:
                self.headers.append(column)
        for field in marked:
            source[IMPORTED_COLUMNS[field]] = 'Yes'
        buffer = io.StringIO(newline='')
        writer = csv.DictWriter(buffer, fieldnames=self.headers, lineterminator=self.newline)
        writer.writeheader()
        writer.writerows(self.rows)
        data = buffer.getvalue().encode(self.encoding)
        fd, name = tempfile.mkstemp(prefix='.synclet-csv-', dir=self.path.parent)
        try:
            with os.fdopen(fd, 'wb') as handle:
                os.fchmod(handle.fileno(), self.mode)
                handle.write(data)
                handle.flush()
                os.fsync(handle.fileno())
            self.check()
            os.replace(name, self.path)
            directory_fd = os.open(self.path.parent, os.O_RDONLY | os.O_DIRECTORY)
            try:
                os.fsync(directory_fd)
            finally:
                os.close(directory_fd)
            self.original = data
        finally:
            Path(name).unlink(missing_ok=True)


class StockImportClient(QuickBooks):
    def request(self, method, resource, body=None, params=None):
        url = self.base.rsplit('/', 1)[0] + '/' + resource
        if params:
            url += '?' + urlencode(params)
        try:
            result = self.http.request(method, url, self.token, body)
        except ApiError as error:
            if error.status != 401:
                raise
            tokens = self.token_store.get_valid_tokens(rejected_access_token=self.token)
            if str(tokens.get('realm_id') or tokens.get('realmId')) != self.realm:
                raise SyncError('QuickBooks company changed during import')
            self.token = tokens['access_token']
            result = self.http.request(method, url, self.token, body)
        if not isinstance(result, dict) or 'Fault' in result:
            raise SyncError('Invalid QuickBooks response')
        return result

    def item(self, item_id):
        result = self.request('GET', 'item/' + quote(str(item_id), safe=''))
        item = result.get('Item')
        if not isinstance(item, dict) or str(item.get('Id')) != str(item_id):
            raise SyncError('QuickBooks returned an unexpected item')
        return item

    def update(self, payload, request_id):
        # Item updates support an inventory adjustment date through InvStartDate.
        # Keep account assignments from affecting previously recorded transactions.
        result = self.request('POST', 'item', payload, {
            'requestid': request_id, 'include': 'donotupdateaccountontxns',
        })
        item = result.get('Item')
        if not isinstance(item, dict):
            raise SyncError('QuickBooks update returned no item')
        return item


def build_plan(counts, items, when):
    by_sku = {}
    for item in items:
        sku = item.get('Sku')
        if sku:
            by_sku.setdefault(sku, []).append(item)
    plan = []
    for count in counts:
        row = dict(count)
        imported = row.get('_imported', {})
        requested = (['quantity'] if row['target_qty'] else []) + [target[7:] for target, *_ in PRICE_FIELDS if target in row]
        if requested and all(imported.get(field) for field in requested):
            row.update(item_id='', old_qty='', difference='', result='already_applied', detail='')
            plan.append(row)
            continue
        matches = by_sku.get(row['sku'], [])
        row.update(item_id='', old_qty='', difference='', result='error', detail='')
        if len(matches) != 1:
            row['detail'] = 'No active inventory item with this SKU' if not matches else 'Multiple QuickBooks items have this SKU'
        else:
            item = matches[0]
            try:
                validate_item(item, row['sku'], when if row['target_qty'] and not imported.get('quantity') else None)
                current = quantity(item.get('QtyOnHand'), 'QuickBooks quantity')
                target = quantity(row['target_qty'], 'CSV quantity') if row['target_qty'] and not imported.get('quantity') else current
                row.update(item_id=str(item['Id']), old_qty=str(current), difference=str(target-current),
                           result='unchanged' if target == current else 'would_update')
                for target_key, field, column, tax_field, _ in PRICE_FIELDS:
                    if target_key in row and not imported.get(target_key[7:]):
                        # QBO omits optional monetary fields when their value is zero.
                        old = money(item.get(field, 0), f'QuickBooks {field}')
                        row['old_' + target_key[7:]] = str(old)
                        new = qbo_money(row[target_key], f'CSV {column}')
                        row['effective_' + target_key[7:]] = str(new)
                        if tax_field in row and row[tax_field] != item.get(tax_field, False):
                            raise SyncError(f'{column}: CSV includes-tax flag differs from QBO; review before importing')
                        if new != old:
                            row['result'] = 'would_update'
            except (SyncError, KeyError) as error:
                row.update(result='error', detail=str(error))
        plan.append(row)
    return plan


def validate_item(item, sku, when):
    if item.get('Sku') != sku or item.get('Type') != 'Inventory' or item.get('Active') is not True:
        raise SyncError('Item is not the expected active inventory SKU')
    if item.get('TrackQtyOnHand') is not True:
        raise SyncError('QuickBooks quantity tracking is disabled')
    if not item.get('Id') or item.get('SyncToken') is None:
        raise SyncError('Item ID or SyncToken missing')
    if not item.get('InvStartDate'):
        raise SyncError('Inventory start date missing')
    if when is not None and date.fromisoformat(when) < date.fromisoformat(item['InvStartDate']):
        raise SyncError('Adjustment date precedes the inventory start date')


def update_payload(item, target, when):
    # A full read/modify/write preserves product settings omitted from the CSV.
    payload = copy.deepcopy(item)
    for key in ('MetaData', 'domain', 'sparse'):
        payload.pop(key, None)
    payload.update(QtyOnHand=float(quantity(target, 'Target quantity')), InvStartDate=when, sparse=False)
    return payload


def save_state(path, state):
    fd, name = tempfile.mkstemp(prefix='.stock-import-', dir=path.parent)
    try:
        with os.fdopen(fd, 'w') as handle:
            json.dump(state, handle, indent=2, allow_nan=False)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(name, path)
    finally:
        if Path(name).exists():
            Path(name).unlink()


def quantity_operation(client, row, when, batch_id, state, path):
    operations = state['operations']
    operation = operations.get(row['sku'])
    if operation and operation['status'] == 'applied':
        return 'already_applied'
    if not operation and Decimal(row['target_qty']) == Decimal(row['old_qty']):
        operations[row['sku']] = {'status': 'applied', 'unchanged': True}
        save_state(path, state)
        return 'unchanged'
    if not operation:
        item = client.item(row['item_id'])
        validate_item(item, row['sku'], when)
        if quantity(item.get('QtyOnHand'), 'Current quantity') != Decimal(row['old_qty']):
            raise SyncError('Quantity changed during preflight; rerun to review a fresh snapshot')
        request_id = 'stkimp-' + hashlib.sha256((state.get('request_seed', batch_id) + '\0' + row['sku']).encode()).hexdigest()[:40]
        operation = {'request_id': request_id, 'payload': update_payload(item, row['target_qty'], when),
                     'status': 'pending'}
        operations[row['sku']] = operation
        save_state(path, state)
    if str(operation['payload'].get('Id')) != row['item_id'] or operation['payload'].get('Sku') != row['sku']:
        raise SyncError('Pending request refers to a different item; manual review required')
    result = client.update(operation['payload'], operation['request_id'])
    if str(result.get('Id')) != row['item_id'] or quantity(result.get('QtyOnHand'), 'Returned quantity') != Decimal(row['target_qty']):
        raise SyncError('Returned item/quantity differs; review the request before retrying')
    operation['status'] = 'applied'
    save_state(path, state)
    return 'updated'


def price_operation(client, row, batch_id, state, path):
    operations = state['operations']
    operation = operations.get(row['sku'])
    if operation and operation['status'] == 'applied':
        return 'already_applied'
    requested = [(target, field, tax_field) for target, field, _, tax_field, _ in PRICE_FIELDS
                 if target in row and not row.get('_imported', {}).get(target[7:])]
    if not operation and all(qbo_money(row[target], target) == money(row['old_' + target[7:]], target) for target, _, _ in requested):
        operations[row['sku']] = {'status': 'applied', 'unchanged': True}
        save_state(path, state)
        return 'unchanged'
    if not operation:
        item = client.item(row['item_id'])
        validate_item(item, row['sku'], None)
        for target, field, tax_field in requested:
            if money(item.get(field, 0), field) != Decimal(row['old_' + target[7:]]):
                raise SyncError(f'{field} changed during preflight; rerun to review a fresh snapshot')
            if tax_field in row and row[tax_field] != item.get(tax_field, False):
                raise SyncError(f'{field}: includes-tax flag changed during preflight')
        # Sparse price updates never send QtyOnHand or InvStartDate. Repricing an
        # already imported stocktake must not reset quantities after later sales.
        payload = {'Id': item['Id'], 'SyncToken': item['SyncToken'], 'sparse': True}
        payload.update({field: float(qbo_money(row[target], field)) for target, field, _ in requested})
        operation = {'status': 'pending', 'sku': row['sku'], 'payload': payload,
                     'request_id': 'priceimp-' + hashlib.sha256((state.get('request_seed', batch_id) + '\0' + row['sku']).encode()).hexdigest()[:40]}
        operations[row['sku']] = operation
        save_state(path, state)
    payload = operation['payload']
    if str(payload.get('Id')) != row['item_id'] or operation.get('sku') != row['sku']:
        raise SyncError('Pending price request refers to a different item; manual review required')
    result = client.update(payload, operation['request_id'])
    if str(result.get('Id')) != row['item_id'] or any(
            money(result.get(field, 0), f'Returned {field}') != qbo_money(row[target], field)
            for target, field, _ in requested):
        raise SyncError('Returned item/prices differ; review the request before retrying')
    operation['status'] = 'applied'
    save_state(path, state)
    return 'updated'


def import_log_details(row):
    """Show each requested field once, with no ambiguous empty arrows."""
    parts = []
    for label, target, old, status in (
            ('quantity', 'target_qty', 'old_qty', 'quantity_result'),
            ('price', 'effective_price', 'old_price', 'price_result'),
            ('cost', 'effective_cost', 'old_cost', 'price_result')):
        if row.get('_imported', {}).get(label):
            parts.append(f'{label}: already imported')
            continue
        if row.get(target, '') == '':
            parts.append(f'{label}: not selected')
            continue
        before, after = row.get(old, '?'), row[target]
        outcome = row[status]
        if outcome == 'not_requested':
            outcome = 'not applied'
        if label != 'quantity':
            def amount(value):
                if value == '?':
                    return value
                decimal = Decimal(value).normalize()
                return f'{decimal:.{max(2, -decimal.as_tuple().exponent)}f}'
            before, after = amount(before), amount(after)
            if before == after and outcome == 'updated':
                outcome = 'unchanged'
        parts.append(f'{label}: {before} -> {after} ({outcome})')
    if row.get('detail'):
        parts.append('detail: ' + row['detail'])
    return '; '.join(parts)


def import_counts(client, counts, when, state_dir, report, apply=False, progress=None, legacy_dir=None):
    """Keep the original quantity ledger identity and separate price retry state."""
    plan = build_plan(counts, client.inventory(), when)
    identity = {'realm': client.realm, 'date': when,
                'counts': sorted((r['sku'], str(Decimal(r['target_qty']).normalize()))
                                 for r in counts if r['target_qty'])}
    batch_id = hashlib.sha256(json.dumps(identity, sort_keys=True).encode()).hexdigest()
    state_path = Path(state_dir) / (batch_id + '.json')
    def load_state(path, identity):
        source = path
        if not source.exists() and legacy_dir is not None:
            source = Path(legacy_dir) / path.name
        return json.loads(source.read_text()) if source.exists() else {**identity, 'request_seed': uuid.uuid4().hex, 'operations': {}}
    state = load_state(state_path, identity)
    assert state['realm'] == client.realm and state['date'] == when
    prices = [{key: row[key] for key in ('sku', 'target_price', 'target_cost', 'SalesTaxIncluded', 'PurchaseTaxIncluded') if key in row}
              for row in counts if any(target in row for target, *_ in PRICE_FIELDS)]
    price_identity = {'realm': client.realm, 'date': when, 'prices': sorted(prices, key=lambda row: row['sku'])}
    # Normalize money so 1.00 and 1 use the same retry identity.
    for row in price_identity['prices']:
        for target, *_ in PRICE_FIELDS:
            if target in row:
                row[target] = str(Decimal(row[target]).normalize())
    price_id = hashlib.sha256(json.dumps(price_identity, sort_keys=True).encode()).hexdigest()
    price_path = Path(state_dir) / ('prices-' + price_id + '.json')
    price_state = load_state(price_path, price_identity)
    assert price_state['realm'] == client.realm and price_state['date'] == when
    preflight_failed = any(row['result'] == 'error' for row in plan)
    if preflight_failed:
        LOG.error('CSV preflight failed; no QuickBooks writes will be made')
    fields = ['row', 'sku', 'item_id', 'old_qty', 'target_qty', 'difference',
              'old_price', 'target_price', 'effective_price', 'old_cost', 'target_cost', 'effective_cost',
              'quantity_result', 'price_result', 'result', 'detail']
    writer = csv.DictWriter(report, fieldnames=fields, extrasaction='ignore')
    writer.writeheader()
    errors = changed = 0
    for row in plan:
        row.update(quantity_result='not_requested', price_result='not_requested')
        if row['result'] == 'error':
            errors += 1
        elif preflight_failed and apply:
            row['result'] = 'not_applied'
        else:
            try:
                phases = [
                    ('quantity_result', bool(row['target_qty']), state, state_path, batch_id, quantity_operation),
                    ('price_result', any(target in row for target, *_ in PRICE_FIELDS), price_state, price_path, price_id, price_operation),
                ]
                for key, requested, ledger, path, identifier, execute in phases:
                    if not requested:
                        continue
                    operation = ledger['operations'].get(row['sku'])
                    field_names = ['quantity'] if key == 'quantity_result' else [target[7:] for target, *_ in PRICE_FIELDS if target in row]
                    marked = row.get('_imported', {})
                    if operation and operation['status'] == 'pending':
                        payload_fields = {'quantity': 'QtyOnHand', 'cost': 'PurchaseCost', 'price': 'UnitPrice'}
                        if any(marked.get(field) and payload_fields[field] in operation['payload'] for field in field_names):
                            raise SyncError('CSV imported flag conflicts with a pending request; review before retrying')
                    if all(marked.get(field) for field in field_names):
                        row[key] = 'already_applied'
                    elif operation and operation['status'] == 'applied':
                        row[key] = 'already_applied'
                    elif not apply:
                        if operation:
                            row[key] = 'pending_request'
                        elif key == 'quantity_result':
                            row[key] = 'unchanged' if Decimal(row['target_qty']) == Decimal(row['old_qty']) else 'would_update'
                        else:
                            row[key] = 'would_update' if any(
                                qbo_money(row[target], target) != money(row['old_' + target[7:]], target)
                                for target, *_ in PRICE_FIELDS if target in row and not marked.get(target[7:])) else 'unchanged'
                    elif key == 'quantity_result':
                        row[key] = 'error'
                        row[key] = execute(client, row, when, identifier, ledger, path)
                    else:
                        row[key] = 'error'
                        row[key] = execute(client, row, identifier, ledger, path)
                statuses = [row['quantity_result'], row['price_result']]
                row['result'] = next((status for status in ('pending_request', 'updated', 'would_update', 'unchanged') if status in statuses), 'already_applied')
                if row['result'] == 'pending_request':
                    row['detail'] = 'Resume the saved request with its existing request ID'
                    errors += 1
            except (SyncError, ValueError, KeyError) as error:
                errors += 1
                row.update(result='error', detail=str(error))
        changed += 'updated' in (row['quantity_result'], row['price_result'])
        if row['result'] not in ('unchanged', 'already_applied'):
            LOG.info('SKU %r: %s', row['sku'], import_log_details(row))
        writer.writerow(row)
        report.flush()
        if apply and progress is not None:
            progress(row)
    proposed = sum(row['result'] == 'would_update' for row in plan)
    LOG.info('%s: %d inventory rows, %d proposed, %d updated, %d errors; quantity batch %s',
             'APPLY' if apply else 'DRY RUN', len(plan), proposed, changed, errors, batch_id[:12])
    result = 1 if errors or preflight_failed else 0
    if apply and result == 0 and progress is not None:
        for path in (state_path, price_path):
            path.unlink(missing_ok=True)
            if legacy_dir is not None:
                (Path(legacy_dir) / path.name).unlink(missing_ok=True)
        LOG.info('CSV imported flags saved; completed temporary recovery state removed')
    return result


@logged_action('CSV import to QBO', preview=True)
def run_stock_import(path, when, apply=False, sku_column='SKU', quantity_column='Quantity on Hand', update='quantity'):
    logging.basicConfig(level=logging.INFO, format='%(asctime)s %(levelname)s %(message)s')
    try:
        keep = report_limit(CSV_REPORT_KEEP)
        when = adjustment_date(when)
        selected = update_fields(update)
        LOG.info('Selected CSV updates: %s', ','.join(selected))
        progress = CsvProgress(path) if apply else None
        counts, skipped = read_counts(path, when, sku_column, quantity_column, update=selected)
        if progress is not None:
            progress.check()
        LOG.info('Read %d inventory rows; skipped %d non-stock/service or empty rows; adjustment date %s', len(counts), skipped, when)
        directory = APP_DIR / 'logs/stock-import'
        directory.mkdir(parents=True, exist_ok=True, mode=0o700)
        temporary = APP_DIR / 'tmp/stock-import'
        temporary.mkdir(parents=True, exist_ok=True, mode=0o700)
        fd = os.open(temporary / 'import.lock', os.O_CREAT | os.O_RDWR, 0o600)
        with os.fdopen(fd, 'a') as lock:
            try:
                fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                raise SyncError('Another CSV stock import is running') from None
            client = StockImportClient(QBO_CONFIG, Http())
            filename = datetime.now().strftime('%Y%m%dT%H%M%S') + f'-{os.getpid()}.csv'
            report_path = directory / filename
            fd = os.open(report_path, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
            LOG.info('%s; report: %s', 'APPLY' if apply else 'DRY RUN (no QuickBooks writes)', report_path)
            with os.fdopen(fd, 'w', newline='') as report:
                prune_reports(directory, keep, active=report_path, exclude=(path,))
                return import_counts(client, counts, when, temporary, report, apply,
                                     progress=progress, legacy_dir=directory)
    except SyncError as error:
        LOG.error('Stock import stopped: %s', error)
    except (OSError, ValueError, KeyError, TypeError) as error:
        LOG.error('Stock import stopped (%s); check the CSV, configuration and API access', type(error).__name__)
    return 1
