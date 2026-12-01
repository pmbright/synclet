"""Import counted stock totals from CSV into existing QuickBooks inventory items."""
import copy
import csv
from datetime import date, datetime
from decimal import Decimal, InvalidOperation
import fcntl
import hashlib
import json
import logging
import os
from pathlib import Path
import tempfile
from urllib.parse import quote, urlencode

from config import APP_DIR, QBO_CONFIG
from stock_sync import ApiError, Http, QuickBooks, SyncError

LOG = logging.getLogger('stock-import')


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


def read_counts(path, when, sku_column='SKU', quantity_column='Quantity on Hand'):
    """Ignore service/non-stock rows; a blank stock count must never mean zero."""
    counts, seen, skipped = [], set(), 0
    with Path(path).open(encoding='utf-8-sig', newline='') as handle:
        reader = csv.DictReader(handle)
        headers = reader.fieldnames or []
        if len(headers) != len(set(headers)):
            raise SyncError('CSV contains duplicate column headings')
        if sku_column not in headers or quantity_column not in headers:
            raise SyncError(f'CSV must contain {sku_column!r} and {quantity_column!r} columns')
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
            if not (row.get(quantity_column) or '').strip():
                LOG.warning('CSV row %d, SKU %r has a blank stock count; left unchanged', line, sku)
                skipped += 1
                continue
            qty = quantity(row.get(quantity_column), f'CSV row {line}, SKU {sku!r}')
            source_date = (row.get('Quantity as-of Date') or '').strip()
            if source_date and adjustment_date(source_date) != when:
                raise SyncError(f'CSV row {line}: as-of date differs from --date')
            counts.append({'row': line, 'sku': sku, 'target_qty': str(qty)})
    if not counts:
        raise SyncError('CSV contains no stock quantities to import')
    return counts, skipped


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
        matches = by_sku.get(row['sku'], [])
        row.update(item_id='', old_qty='', difference='', result='error', detail='')
        if len(matches) != 1:
            row['detail'] = 'No active inventory item with this SKU' if not matches else 'Multiple QuickBooks items have this SKU'
        else:
            item = matches[0]
            try:
                validate_item(item, row['sku'], when)
                current = quantity(item.get('QtyOnHand'), 'QuickBooks quantity')
                target = quantity(row['target_qty'], 'CSV quantity')
                row.update(item_id=str(item['Id']), old_qty=str(current), difference=str(target-current),
                           result='unchanged' if target == current else 'would_update')
            except (SyncError, KeyError) as error:
                row['detail'] = str(error)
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
    if date.fromisoformat(when) < date.fromisoformat(item['InvStartDate']):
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


def import_counts(client, counts, when, state_dir, report, apply=False):
    """Preflight the complete file before writes; persist each immutable request."""
    plan = build_plan(counts, client.inventory(), when)
    identity = {'realm': client.realm, 'date': when,
                'counts': sorted((r['sku'], str(Decimal(r['target_qty']).normalize())) for r in counts)}
    batch_id = hashlib.sha256(json.dumps(identity, sort_keys=True).encode()).hexdigest()
    state_path = Path(state_dir) / (batch_id + '.json')
    state = json.loads(state_path.read_text()) if state_path.exists() else {**identity, 'operations': {}}
    assert state['realm'] == client.realm and state['date'] == when
    operations = state['operations']
    preflight_failed = any(row['result'] == 'error' for row in plan)
    if preflight_failed:
        LOG.error('CSV preflight failed; no QuickBooks writes will be made')
    fields = ['row', 'sku', 'item_id', 'old_qty', 'target_qty', 'difference', 'result', 'detail']
    writer = csv.DictWriter(report, fieldnames=fields)
    writer.writeheader()
    errors = 0
    changed = 0
    for row in plan:
        operation = operations.get(row['sku'])
        if operation and operation['status'] == 'applied':
            row.update(result='already_applied', detail='This dated stock count was previously imported')
        elif row['result'] == 'error':
            errors += 1
        elif preflight_failed and apply:
            row['result'] = 'not_applied'
        elif apply and (row['result'] == 'would_update' or operation):
            try:
                if not operation:
                    item = client.item(row['item_id'])
                    validate_item(item, row['sku'], when)
                    if quantity(item.get('QtyOnHand'), 'Current quantity') != Decimal(row['old_qty']):
                        raise SyncError('Quantity changed during preflight; rerun to review a fresh snapshot')
                    request_id = 'stkimp-' + hashlib.sha256((batch_id + '\0' + row['sku']).encode()).hexdigest()[:40]
                    operation = {'request_id': request_id, 'payload': update_payload(item, row['target_qty'], when),
                                 'status': 'pending'}
                    operations[row['sku']] = operation
                    save_state(state_path, state)
                if str(operation['payload'].get('Id')) != row['item_id'] or operation['payload'].get('Sku') != row['sku']:
                    raise SyncError('Pending request refers to a different item; manual review required')
                # Resume the original request with the same payload and request ID,
                # even if a timeout obscured the result of the first attempt.
                result = client.update(operation['payload'], operation['request_id'])
                if str(result.get('Id')) != row['item_id'] or quantity(result.get('QtyOnHand'), 'Returned quantity') != Decimal(row['target_qty']):
                    raise SyncError('Returned item/quantity differs; review the request before retrying')
                operation['status'] = 'applied'
                save_state(state_path, state)
                row['result'] = 'updated'
                changed += 1
            except (SyncError, ValueError, KeyError) as error:
                errors += 1
                row.update(result='error', detail=str(error))
        elif apply and row['result'] == 'unchanged' and not preflight_failed:
            # This row was also part of the completed stocktake. A later rerun
            # must not reset it after subsequent sales have changed its quantity.
            operations[row['sku']] = {'status': 'applied', 'unchanged': True}
            save_state(state_path, state)
        elif not apply and operation:
            row.update(result='pending_request', detail='An earlier request needs to be resumed with its existing request ID')
            errors += 1
        if row['result'] not in ('unchanged', 'already_applied'):
            LOG.info('SKU %r: %s (%s -> %s)%s', row['sku'], row['result'], row['old_qty'], row['target_qty'],
                     '; ' + row['detail'] if row['detail'] else '')
        writer.writerow(row)
        report.flush()
    proposed = sum(r['result'] == 'would_update' for r in plan)
    LOG.info('%s: %d stock rows, %d proposed, %d updated, %d errors; batch %s',
             'APPLY' if apply else 'DRY RUN', len(plan), proposed, changed, errors, batch_id[:12])
    return 1 if errors or preflight_failed else 0


def run_stock_import(path, when, apply=False, sku_column='SKU', quantity_column='Quantity on Hand'):
    logging.basicConfig(level=logging.INFO, format='%(asctime)s %(levelname)s %(message)s')
    try:
        when = adjustment_date(when)
        counts, skipped = read_counts(path, when, sku_column, quantity_column)
        LOG.info('Read %d stock quantities; skipped %d non-stock/service or blank-count rows; adjustment date %s', len(counts), skipped, when)
        directory = APP_DIR / 'logs/stock-import'
        directory.mkdir(parents=True, exist_ok=True, mode=0o700)
        fd = os.open(directory / 'import.lock', os.O_CREAT | os.O_RDWR, 0o600)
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
                return import_counts(client, counts, when, directory, report, apply)
    except SyncError as error:
        LOG.error('Stock import stopped: %s', error)
    except (OSError, ValueError, KeyError, TypeError) as error:
        LOG.error('Stock import stopped (%s); check the CSV, configuration and API access', type(error).__name__)
    return 1
