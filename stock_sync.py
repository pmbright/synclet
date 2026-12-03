"""Keep Magento quantities, base sales prices and costs aligned with QuickBooks."""
import csv
from decimal import Decimal, InvalidOperation, ROUND_HALF_UP
import fcntl
import logging
import math
import os
from pathlib import Path
import time
from urllib.parse import quote, urlencode, urlsplit

import requests

from config import APP_DIR, CSV_REPORT_KEEP, QBO_CONFIG, STOCK_CONFIG
from action_logging import logged_action
from report_retention import prune_reports, report_limit

LOG = logging.getLogger("stock-sync")


class SyncError(Exception):
    pass


class ApiError(SyncError):
    def __init__(self, status):
        self.status = status
        super().__init__(f"API returned HTTP {status}")


def number(value, label):
    if isinstance(value, bool):
        raise SyncError(f"Invalid {label}")
    try:
        result = float(value)
    except (ValueError, TypeError):
        raise SyncError(f"Invalid {label}") from None
    if not math.isfinite(result):
        raise SyncError(f"Non-finite {label}")
    return result


def catalog_money(value, label):
    """Match Magento's decimal(20,6) product price/cost storage precision."""
    try:
        if isinstance(value, bool):
            raise InvalidOperation
        result = Decimal(str(value))
        if not result.is_finite() or result < 0 or result > Decimal('99999999999'):
            raise InvalidOperation
        return result.quantize(Decimal('0.000001'), rounding=ROUND_HALF_UP)
    except (InvalidOperation, ValueError, TypeError):
        raise SyncError(f'Invalid {label}') from None


class Http:
    def __init__(self, timeout=60):
        self.timeout = timeout

    def request(self, method, url, token, body=None):
        for attempt in range(5):
            try:
                with requests.request(method, url, json=body, timeout=self.timeout,
                                      allow_redirects=False, headers={
                                          "Authorization": f"Bearer {token}",
                                          "Accept": "application/json",
                                      }) as response:
                    if 200 <= response.status_code < 300:
                        try:
                            return response.json()
                        except ValueError:
                            raise SyncError("API returned invalid JSON") from None
                    # Retry reads only. An uncertain stock write must be reviewed,
                    # not replayed after another Magento order could have arrived.
                    if method != "GET" or response.status_code not in (429, 500, 502, 503, 504) or attempt == 4:
                        raise ApiError(response.status_code)
                    retry = response.headers.get("Retry-After", "")
                    delay = min(float(retry), 30) if retry.isdigit() else 2 ** attempt
            except requests.RequestException:
                raise SyncError("API connection failed or timed out") from None
            LOG.warning("Temporary API failure; retrying in %ss", delay)
            time.sleep(delay)



class QuickBooks:
    def __init__(self, settings, http, token_store=None):
        if token_store is None:
            import qbo_token_store as token_store
        self.token_store, self.http = token_store, http
        tokens = token_store.get_valid_tokens()
        realm = str(tokens.get("realm_id") or tokens.get("realmId"))
        if not realm.isdigit():
            raise SyncError("QuickBooks company ID is missing or invalid")
        host = settings["base_url"].rstrip("/")
        if host not in ("https://quickbooks.api.intuit.com", "https://sandbox-quickbooks.api.intuit.com"):
            raise SyncError("QBO_BASE_URL must be a QuickBooks production or sandbox API URL")
        self.realm = realm
        self.base = f"{host}/v3/company/{realm}/query"
        self.token = tokens["access_token"]

    def inventory(self):
        items, start = [], 1
        while True:
            query = f"SELECT * FROM Item WHERE Type = 'Inventory' AND Active = true ORDERBY Id STARTPOSITION {start} MAXRESULTS 1000"
            url = self.base + "?" + urlencode({"query": query})
            try:
                page = self.http.request("GET", url, self.token)
            except ApiError as exc:
                if exc.status != 401:
                    raise
                tokens = self.token_store.get_valid_tokens(rejected_access_token=self.token)
                if str(tokens.get("realm_id") or tokens.get("realmId")) != self.realm:
                    raise SyncError("QuickBooks company changed during the run")
                self.token = tokens["access_token"]
                page = self.http.request("GET", url, self.token)
            if not isinstance(page, dict) or "Fault" in page or not isinstance(page.get("QueryResponse"), dict):
                raise SyncError("Invalid QuickBooks query response")
            batch = page["QueryResponse"].get("Item", [])
            if not isinstance(batch, list):
                raise SyncError("Invalid QuickBooks item list")
            items.extend(batch)
            if len(batch) < 1000:
                return items
            start += len(batch)


class Magento:
    def __init__(self, settings, http):
        self.http = http
        self.base = settings["rest_url"].rstrip("/")
        parsed = urlsplit(self.base)
        if parsed.scheme != "https" or not parsed.netloc or parsed.username or parsed.query or parsed.fragment:
            raise SyncError("magento.rest_url must be an HTTPS URL without credentials or query")
        self.token = os.environ.get(settings.get("token_env", "MAGENTO_ACCESS_TOKEN"), "")
        if not self.token:
            raise SyncError("Magento access token environment variable is empty")

    def get(self, path):
        return self.http.request("GET", self.base + path, self.token)

    def stock(self, sku):
        product = self.get("/products/" + quote(sku, safe=""))
        if not isinstance(product, dict) or not product.get("type_id"):
            raise SyncError("Invalid Magento product response")
        if product["type_id"] not in ("simple", "virtual", "downloadable"):
            return None
        stock = self.get("/stockItems/" + quote(sku, safe=""))
        if not isinstance(stock, dict) or not stock.get("item_id"):
            raise SyncError("Magento returned no stock item ID")
        attributes = {attribute['attribute_code']: attribute['value']
                      for attribute in product.get('custom_attributes', [])}
        stock.update(price=product.get('price'), cost=attributes.get('cost'),
                     tax_class_id=attributes.get('tax_class_id'))
        return stock

    def update_price(self, sku, price):
        return self._update_money('/products/base-prices', sku, 'price', price)

    def update_cost(self, sku, cost):
        return self._update_money('/products/cost', sku, 'cost', cost)

    def _update_money(self, path, sku, field, value):
        result = self.http.request('POST', self.base + path, self.token,
                                   {'prices': [{'sku': sku, 'store_id': 0, field: float(value)}]})
        # These endpoints can return validation failures with HTTP 200.
        if result != []:
            raise SyncError(f'Magento did not confirm the {field} update')
        return result

    def update(self, sku, item_id, qty, in_stock):
        return self.http.request("PUT", self.base + "/products/" + quote(sku, safe="")
                                 + "/stockItems/" + str(int(item_id)), self.token,
                                 {"stockItem": {"qty": qty, "is_in_stock": in_stock}})


def plan_items(items):
    candidates, seen_ids, seen_skus = [], set(), set()
    missing = 0
    for item in items:
        if not isinstance(item, dict) or not item.get("Id"):
            raise SyncError("QuickBooks returned an item without an ID")
        item_id = str(item["Id"])
        if item_id in seen_ids:
            raise SyncError(f"Repeated QuickBooks item ID {item_id}; rerun to obtain a consistent snapshot")
        seen_ids.add(item_id)
        if item.get("Type") != "Inventory" or item.get("Active") is False:
            continue
        sku = item.get("Sku")
        if not isinstance(sku, str) or not sku:
            LOG.warning("QuickBooks inventory item %s has no SKU; skipped", item_id)
            missing += 1
            continue
        if sku in seen_skus:
            raise SyncError(f"Multiple QuickBooks items map to Magento SKU {sku!r}; no writes performed")
        seen_skus.add(sku)
        qty = number(item.get("QtyOnHand"), f"quantity for item {item_id}")
        candidates.append({'item_id': item_id, 'sku': sku, 'qty': qty,
                           'price': catalog_money(item.get('UnitPrice', 0), f'QBO sales price for {sku}'),
                           'cost': catalog_money(item.get('PurchaseCost', 0), f'QBO purchase cost for {sku}'),
                           'price_includes_tax': flag(item.get('SalesTaxIncluded', False)),
                           'cost_includes_tax': flag(item.get('PurchaseTaxIncluded', False)),
                           'qbo_price': item.get('UnitPrice', 0), 'qbo_cost': item.get('PurchaseCost', 0)})
    return candidates, missing


def sync(qbo, magento, report, apply=False, skus=None):
    # Validate the entire QuickBooks snapshot before any Magento write.
    candidates, missing = plan_items(qbo.inventory())
    if skus:
        selected = set(skus)
        unknown = selected - {item['sku'] for item in candidates}
        if unknown:
            raise SyncError('Requested SKU(s) not found in active QuickBooks inventory: ' + ', '.join(sorted(unknown)))
        candidates = [item for item in candidates if item['sku'] in selected]
    fields = ['item_id', 'sku', 'old_qty', 'new_qty', 'old_in_stock', 'new_in_stock',
              'qbo_price', 'old_price', 'new_price', 'qbo_cost', 'old_cost', 'new_cost',
              'quantity_result', 'price_result', 'cost_result', 'result', 'detail']
    writer = csv.DictWriter(report, fieldnames=fields)
    writer.writeheader()
    errors, changed = missing, 0
    totals = {'quantity': 0, 'price': 0, 'cost': 0}
    for candidate in candidates:
        item_id, sku, qty = candidate['item_id'], candidate['sku'], candidate['qty']
        row = {'item_id': item_id, 'sku': sku, 'new_qty': qty,
               'qbo_price': candidate['qbo_price'], 'new_price': candidate['price'],
               'qbo_cost': candidate['qbo_cost'], 'new_cost': candidate['cost'],
               'quantity_result': 'not_applied', 'price_result': 'not_applied',
               'cost_result': 'not_applied', 'detail': ''}
        try:
            stock = magento.stock(sku)
            if stock is None:
                row.update(result='skipped_product_type', quantity_result='skipped_product_type',
                           price_result='skipped_product_type', cost_result='skipped_product_type')
            else:
                managed = flag(stock['manage_stock'])
                price = stock.get('price')
                row['old_price'] = catalog_money(0 if price in (None, '') else price, f'Magento price for {sku}')
                cost = stock.get('cost')
                row['old_cost'] = catalog_money(0 if cost in (None, '') else cost, f'Magento cost for {sku}')
                if managed:
                    previous = number(stock['qty'], f'Magento quantity for {sku}')
                    previous_in_stock = flag(stock['is_in_stock'])
                    minimum = number(stock['min_qty'], f'Magento threshold for {sku}')
                    backorders = number(stock['backorders'], 'backorders setting')
                    if backorders not in (0, 1, 2):
                        raise SyncError('Unexpected Magento backorders setting')
                    in_stock = backorders != 0 or qty > minimum
                    row.update(old_qty=previous, old_in_stock=previous_in_stock, new_in_stock=in_stock)
                    row['quantity_result'] = 'would_update' if previous != qty or previous_in_stock != in_stock else 'unchanged'
                else:
                    row['quantity_result'] = 'skipped_unmanaged'
                # BBwear stores catalog prices including tax and product costs
                # excluding tax. A no-tax Magento product has no price-basis ambiguity.
                for field, expected_tax in [('price', True), ('cost', False)]:
                    basis_matches = candidate[field + '_includes_tax'] == expected_tax
                    untaxed_price = field == 'price' and str(stock.get('tax_class_id')) == '0'
                    if candidate[field] and not basis_matches and not untaxed_price:
                        row[field + '_result'] = 'error'
                        row['detail'] += f'{field}: QBO tax basis differs from Magento; review before syncing. '
                    else:
                        row[field + '_result'] = 'would_update' if row['old_' + field] != row['new_' + field] else 'unchanged'
                if apply:
                    for field in ('quantity', 'price', 'cost'):
                        if row[field + '_result'] != 'would_update':
                            continue
                        row[field + '_result'] = 'error'
                        if field == 'quantity':
                            magento.update(sku, stock['item_id'], qty, row['new_in_stock'])
                        elif field == 'price':
                            magento.update_price(sku, row['new_price'])
                        else:
                            magento.update_cost(sku, row['new_cost'])
                        row[field + '_result'] = 'updated'
                outcomes = [row[field + '_result'] for field in totals]
                row['result'] = next((status for status in ('error', 'updated', 'would_update') if status in outcomes),
                                     'unchanged' if managed else 'skipped_unmanaged')
        except (SyncError, KeyError, ValueError, TypeError) as exc:
            row['result'] = 'error'
            if apply:
                for field in totals:
                    if row[field + '_result'] == 'would_update':
                        row[field + '_result'] = 'not_applied'
            row['detail'] += f'{type(exc).__name__}: {str(exc) if isinstance(exc, SyncError) else "invalid product data"}'
            LOG.error('SKU %r failed (%s)', sku, type(exc).__name__)
            if isinstance(exc, ApiError) and exc.status in (401, 403):
                writer.writerow(row)
                report.flush()
                raise SyncError('Magento authentication/permission failure; stopping') from None
        errors += row['result'] == 'error'
        wrote_or_proposed = False
        for field in totals:
            if row[field + '_result'] in ('updated', 'would_update'):
                totals[field] += 1
                wrote_or_proposed = True
        changed += wrote_or_proposed
        writer.writerow(row)
        report.flush()
        if row['result'] not in ('unchanged', 'skipped_product_type', 'skipped_unmanaged'):
            details = []
            for field in totals:
                old = row.get('old_qty' if field == 'quantity' else 'old_' + field, '?')
                new = row['new_qty' if field == 'quantity' else 'new_' + field]
                outcome = row[field + '_result']
                details.append(f'{field}: {old} -> {new} ({outcome})' if outcome not in ('skipped_unmanaged', 'not_applied') else f'{field}: {outcome}')
            LOG.info('SKU %r: %s%s', sku, '; '.join(details), '; ' + row['detail'] if row['detail'] else '')
    LOG.info('%s: %d candidates, %d products changed; quantity %d, price %d, cost %d; %d errors/unmapped items',
             'APPLY' if apply else 'DRY RUN', len(candidates), changed,
             totals['quantity'], totals['price'], totals['cost'], errors)
    return 1 if errors else 0


def flag(value):
    if isinstance(value, bool) or (isinstance(value, int) and value in (0, 1)):
        return bool(value)
    raise SyncError("Invalid Magento boolean stock setting")


@logged_action('Stock sync from QBO to Magento', preview=True)
def run_stock_sync(apply=False, skus=None):
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    try:
        keep = report_limit(CSV_REPORT_KEEP)
        # Check Magento configuration before a QBO token refresh can occur.
        http = Http()
        magento = Magento(STOCK_CONFIG, http)
        state = Path(STOCK_CONFIG["report_dir"])
        if not state.is_absolute():
            state = APP_DIR / state
        state.mkdir(parents=True, exist_ok=True, mode=0o700)
        lock_fd = os.open(state / "stock-sync.lock", os.O_CREAT | os.O_RDWR, 0o600)
        with os.fdopen(lock_fd, "a") as lock:
            try:
                fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                raise SyncError("Another stock-sync process is running") from None
            qbo = QuickBooks(QBO_CONFIG, http)
            filename = time.strftime("%Y%m%dT%H%M%SZ", time.gmtime()) + f"-{os.getpid()}.csv"
            path = state / filename
            fd = os.open(path, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
            LOG.info("%s; report: %s", "APPLY" if apply else "DRY RUN (no Magento writes)", path)
            with os.fdopen(fd, "w", newline="") as report:
                prune_reports(state, keep, active=path)
                return sync(qbo, magento, report, apply=apply, skus=skus)
    except SyncError as error:
        LOG.error("Stock sync stopped: %s", error)
    except (OSError, ValueError, KeyError, TypeError) as error:
        # Never log arbitrary third-party exceptions containing request credentials.
        LOG.error("Stock sync stopped (%s); check configuration and API access", type(error).__name__)
    return 1


