# Synclet

Synclet runs a Magento-to-QuickBooks invoice sync or pulls QuickBooks stock into
Magento, then exits. It is scheduled by cron; it is not a daemon or an installed
Python package.

```cron
0 * * * * cd /home/rocky/synclet && flock -n /tmp/synclet.lock /usr/bin/python synclet.py sync >> /home/rocky/synclet/logs/synclet.log 2>&1
```

The invoice command and external `flock` remain unchanged. Stock synchronization
is now part of this directory and is invoked separately with `stock-sync`.

## How a run works

1. Connect to MariaDB and ensure the order/history tables exist.
2. Fetch Magento orders through the installed OneSaas connector, including all pages.
3. Save orders and their related items, addresses, and credits.
4. Record import history and polling-window metadata.
5. Export eligible orders to QuickBooks and record each exported invoice.

The existing rules are retained:

- Initial polling starts with `OrderCreatedTime=2026-01-01 00:00:00` and
  `LastUpdatedTime=2026-05-20 08:52:31`, the effective dates in the original script.
- Incremental runs use a two-hour overlap and the existing sliding-window calculation.
  Existing databases without history metadata keep the previous fallback behaviour.
- Only `processing` and `complete` orders are exported, newest first.
- Both `qbo_export_history` and historical `csv_export_history` exclude previously
  exported orders. Keep both tables and their contents when updating an installation.
- Invoice numbering, customer, product-code corrections, VAT, discounts, shipping,
  line merging, and rounding reconciliation retain their existing behaviour.
- `EXPORT_ON_SYNC=false` imports Magento orders without exporting to QuickBooks.

Exit status is 0 on success and 1 on a failed run. A failed Magento page, invalid
API response, or failed order save stops invoice export. The connector's JSON empty
string still counts as a valid end-of-pages response. URLs containing the Magento
access key are not logged.

## Files

| File | Purpose |
| --- | --- |
| `synclet.py` | The `sync` command and run orchestration |
| `config.py` | Environment configuration |
| `magento_api.py` | Magento order pagination through the OneSaas connector |
| `database.py` | Order storage and import history |
| `qbo_exporter.py` | QuickBooks invoice creation, reconciliation, and export history |
| `qbo_token_store.py` | Existing QuickBooks token refresh and persistence |
| `stock_sync.py` | QuickBooks inventory reads and Magento REST stock updates |
| `stock_import.py` | Preview/apply CSV stock counts to existing QuickBooks inventory |
| `qbo_auth.py` | Manual authorization/recovery helper, formerly `qbo_auth_test.py` |
| `scripts/create_db.sql` | Optional initial database/user provisioning |
| `tests/` | Offline regression tests with synthetic data |

## Setup

Use Python 3.8+ with the three dependencies in `requirements.txt` installed in the
interpreter used by cron. The existing server uses Python 3.12.9. A new environment
can be created with:

```sh
python3 -m venv .venv
.venv/bin/python -m pip install -r requirements.txt
cp .env.example .env
chmod 600 .env
mkdir -p logs
```

Fill in `.env`. On an existing installation retain the existing `.env` and
`qbo_tokens.json`; do not replace them with example values. Environment variables
already supplied by cron take precedence. Relative `QBO_TOKEN_FILE` paths resolve
against this application directory, as does `.env`.

The existing default QuickBooks customer is `15990`; set `QBO_CUSTOMER_ID` if a
separate installation uses another customer. QuickBooks product/service names must
match the Magento product codes, subject to the three existing corrections in the
invoice exporter. Tax and shipping/adjustment item names are configurable in `.env`.
`QBO_DEBUG=true` preserves the original detailed invoice logging; set it to `false`
for less output.

For a new database, provision the database/user with suitable permissions first.
The optional `scripts/create_db.sql` contains a password placeholder that must be
replaced before use. The scheduled command creates missing application tables;
there is no separate `init` command. Existing tables are not dropped or altered,
including old stock tables if present.

To authorize or recover the QuickBooks connection manually, the original
interactive helper is retained as:

```sh
python qbo_auth.py
```

It uses the existing localhost callback `http://localhost:8000/callback`; run it
where that callback and the browser can reach one another. It is not part of cron.
Credentials, tokens, logs, and generated data remain ignored by Git.

## Updating the existing cron installation

Retain the server's `.env`, token file, logs, database and existing export history.
Install `requirements.txt` using `/usr/bin/python`, the interpreter in the cron
entry. The `synclet.py sync` invocation requires no cron changes. The new version
has not been deployed to the server by this cleanup.

The old `src/` application, package/service installer, CSV exporter, stock scaffolding,
format-conversion utilities, and auxiliary CLI commands were removed. In particular,
`init`, `test`, `status`, `clear`, `export-csv`, `clear-csv-history`, and the old
`sync` options are no longer entry points. Their removal does not delete live data.
The original code remains in Git history.

## Stock synchronization

Stock uses the same QuickBooks connection, company and token file as the invoice
exporter. It reads all active QuickBooks `Inventory` items and matches `Sku` exactly
to Magento SKU. BBwear keeps the QuickBooks Product/Service Name and SKU equal to
Magento SKU; no separate mapping is needed. Only the QuickBooks SKU field is used
for stock matching, without the invoice exporter's three line-code corrections.

Stock uses Magento's standard legacy CatalogInventory REST API, matching this
site's configuration with multi-source inventory disabled. The invoice importer
continues to use the OneSaas connector. Set these in the existing private `.env`:

```dotenv
MAGENTO_REST_URL=https://www.bbwear.co.uk/rest/all/V1
MAGENTO_ACCESS_TOKEN=your_magento_integration_access_token
STOCK_REPORT_DIR=logs/stock-sync
```

Create and activate a Magento integration with `Magento_Catalog::catalog_inventory`
and `Magento_Catalog::products` permissions. On this site, Itoris renames the
top-level Catalog permission to Products, so the tree is Products > Inventory >
Products. This implementation sends a bearer token. Magento must have **Stores >
Configuration > Services > OAuth > Consumer Settings > Allow OAuth Access Tokens
to be used as standalone Bearer tokens** enabled for an integration token to work
in this mode. See [Magento's authentication guidance](https://developer.adobe.com/commerce/webapi/get-started/authentication/gs-authentication-token).
Keep this token separate from the existing OneSaas `MAGENTO_ACCESS_KEY`.

Preview all inventory or just selected SKUs:

```sh
python synclet.py stock-sync
python synclet.py stock-sync --sku BB-101-S
python synclet.py stock-sync --sku BB-101-S --sku BB-101-M
```

The default is a dry run: Magento is read but not changed. QuickBooks token refresh
may still update the shared local token file. Add `--apply` to write quantities:

```sh
flock -n /tmp/synclet.lock /usr/bin/python synclet.py stock-sync --apply
```

Behaviour:

- Copy `QtyOnHand` as an absolute stock quantity. Zero and negative values are
  included. Negative stock is out of stock unless backorders/thresholds permit it.
- Preserve Magento backorders, stock-management settings and minimum quantity
  thresholds. Skip parent products and products with stock management disabled.
- Fetch and validate the whole QuickBooks item list before any Magento write.
  Duplicate SKUs, repeated IDs or invalid quantities abort before updates. A
  requested `--sku` absent from active QBO inventory also aborts rather than zeroing it.
- Missing QuickBooks SKUs and unmatched Magento products are reported as errors.
  Other valid matches can still update. Products absent from QuickBooks are untouched.
- Write only changed quantities/statuses. Do not create products, invoices or stock
  tracking database tables. Uncertain write failures are reported without automatic replay.
- Create a timestamped CSV report of old/new quantities, statuses and results under
  `logs/stock-sync/`, with owner-only file permissions. Configure retention separately.
- Return 0 on success and 1 for failed/skipped mappings or API errors. The report
  and log indicate partial failures. A local report-directory lock prevents
  simultaneous stock commands using the same directory.

Use the **same external `/tmp/synclet.lock`** as invoices when scheduling stock.
That also serializes with the existing invoice deployment while it is still running
older token-store code. The updated token store locks refreshes and replaces token
files atomically; do not maintain a separate copy of the refresh token for stock.
All processes sharing a token file should use this token store, or the shared
external lock. Run manual authorization outside scheduled jobs.

### Stock and order timing

This copies QuickBooks on-hand quantity directly. Magento orders not yet reflected
in QuickBooks are **not subtracted again**. An order awaiting invoice export can
therefore have its Magento stock deduction temporarily overwritten. Running stock
only after a successful invoice sync reduces this window, but orders arriving
between the two snapshots can still be affected. This version does not claim to
calculate allocations for pending/unexported orders.

Once quantities have been checked and you choose to enable hourly updates, a
combined cron command can replace the invoice-only entry (it has not been installed):

```cron
0 * * * * cd /home/rocky/synclet && flock -n /tmp/synclet.lock /bin/sh -c '/usr/bin/python synclet.py sync && /usr/bin/python synclet.py stock-sync --apply' >> /home/rocky/synclet/logs/synclet.log 2>&1
```

Preview the CSV first, especially zero quantities and backorders, before enabling
`--apply` for all products. A missing Magento REST token fails before QuickBooks
authentication is attempted.

## Import stock, purchase costs and sales prices from CSV

`stock-import` reads a CSV file and **replaces** quantities, purchase costs and
sales prices on existing active QuickBooks inventory products, matched by SKU.
It never creates products. Use `--update` to select what to import; the default
is **quantity only**, preserving the original command's behaviour.

| Option | Selected values |
| --- | --- |
| `--update quantity` | Stock quantities only (default) |
| `--update cost` | Purchase costs only |
| `--update price` | Sales prices only |
| `--update cost,price` | Costs and prices, leaving quantities untouched |
| `--update quantity,cost,price` | All three |

`--update=cost,price` is equivalent to `--update cost,price`. Unselected columns
are ignored, including their validation and quantity as-of dates. Only selected
columns are required. `Purchase Cost` updates QBO's `PurchaseCost`;
`Sales Price / Rate` updates `UnitPrice`. Blank cells leave selected values
unchanged; an explicit `0` sets zero. Costs and prices
must be nonnegative, finite decimal numbers no greater than 99999999999. Decimal
precision such as `9.9029` is retained; amounts are not rounded to two places.
Descriptions, tax settings and account mappings remain unchanged. When a supplied
price/cost has an includes-tax flag in the CSV, it must match QBO's current setting;
a mismatch stops preflight for review rather than silently changing tax treatment.

Since the supplied stock count has already been imported, preview costs and
prices alone with:

```sh
cd /home/rocky/synclet
flock -n /tmp/synclet.lock /usr/bin/python synclet.py stock-import \
  /home/rocky/tmp/bbwear-products-20261122-james.csv --date 30/11/2026 --update cost,price
```

Add `--apply` to write after reviewing the CSV report. After a successful live
import that includes `quantity`, the command immediately runs a full
QBO-to-Magento stock sync with writes enabled. This follow-up updates Magento
stock, not Magento prices or costs. Cost/price-only imports, dry runs and failed
imports do not start the Magento sync. ISO dates such as
`--date 2026-11-30` are also accepted. To append progress and the final summary
to the existing application log when applying:

```sh
flock -n /tmp/synclet.lock /usr/bin/python synclet.py stock-import \
  /home/rocky/tmp/bbwear-products-20261122-james.csv --date 30/11/2026 --update cost,price --apply \
  >> logs/synclet.log 2>&1
```

Run this from the application directory, with `logs/` already present.
The date must not be in the future. For selected quantities it must not precede
the item's inventory start date; per-row `Quantity as-of Date` values, if present,
must agree with `--date`. For cost/price-only imports the date identifies the retry
batch; it does not backdate product prices. A quantity import sets the supplied totals and dates the adjustment;
it does not calculate a historical stock balance or deduct subsequent sales from
the spreadsheet count.

Default columns are `SKU` and `Quantity on Hand`. Set `--sku-column` and
`--quantity-column` for other headings. `Type=Stock`/`Inventory` rows are included;
`Service` and `Non-stock` rows are skipped. Blank stock quantities leave quantity
unchanged, while any supplied price/cost on that inventory row can still be imported.
Rows with no quantity, price or cost are skipped. Blank cells never mean zero. Invalid numbers,
duplicate CSV SKUs, missing/ambiguous QBO matches and invalid dates are errors.
Any preflight error prevents all writes. Zero, negative and fractional counts
are supported. There is no Excel workbook reader; export `.xlsx`/`.xls` files as CSV.

Reports and private per-import state are stored under `logs/stock-import/`. The
identity includes the company, date and complete set of SKU/count pairs. Completed
rows, including rows already matching the count, are not applied again on a rerun
of that same stocktake. The quantity identity remains compatible with existing
quantity-only imports. Costs/prices have a separate `prices-*.json` ledger whose
identity includes the company, date and supplied prices/costs. Adding price columns
to an already imported stocktake does not reset quantities after later sales.
Repeated imports also leave already imported prices alone after subsequent edits;
changed price targets form a new price batch. **Retain all JSON state files**.
State/report files contain no OAuth tokens.

The dry-run CSV shows old and target quantity, sales price and purchase cost,
with separate `quantity_result` and `price_result` columns. Completed quantities
can show `already_applied` while new prices show `would_update`. Price-only
updates use a sparse Item request without `QtyOnHand` or `InvStartDate`; they
change product defaults, not the historical valuation of the stocktake. A product
needing quantity and price changes is updated in two stages with a fresh read and
`SyncToken` for each. If the price stage fails, the completed quantity remains
protected and the pending price request can be resumed. A failed/partial import
does not start the Magento sync.

Each write's payload and stable QuickBooks `requestid` are saved before sending it.
An interrupted run resumes the original pending request with the same payload/ID,
instead of recalculating and blindly sending a second adjustment. Partial results
are reported and successfully applied rows are skipped when rerun. Unexpected API
responses or a reused request rejected by QBO require review; a nonzero exit code
means the import did not fully complete. Do not delete state files to force retries.

For quantity updates in this UK installation, the implementation targets the Item resource with `QtyOnHand` and
the adjustment date in `InvStartDate`, preserving the rest of the read item and
using `include=donotupdateaccountontxns`. The 30 November 2026 stocktake was
successfully applied: 158 products updated with no errors, and a fresh read of
QuickBooks confirmed all 877 imported quantities matched the CSV. The initial
write was also checked for preserved product fields, and the user verified the import.
It does not use the dedicated Inventory
Adjustment endpoint, which Intuit documents as US-only. This creates a stock
adjustment, not a supplier bill or purchase receipt. References:
[Item API](https://developer.intuit.com/app/developer/qbo/docs/api/accounting/all-entities/Item),
[Inventory Adjustment limits](https://static.developer.intuit.com/output_html/qbo/docs/workflows/manage-inventory/inventory-adjustment.html),
[request IDs](https://static.developer.intuit.com/output_html/qbo/docs/learn/learn-basic-field-definitions.html).

Use the same external `/tmp/synclet.lock` as the hourly invoice/stock jobs; it stays
held across both the import and the follow-up Magento sync. Both stages write to
the same redirected log and keep their own CSV reports. A Magento sync failure
returns a nonzero exit code even though the QBO import succeeded; review the
stock-sync report and retry `stock-sync --apply` as needed. Previously completed
import rows remain protected by their JSON state. A successful rerun of the same
quantity import also runs the Magento sync using current QBO quantities. No import schedule
is installed automatically.

## Offline tests

```sh
python -m unittest discover -s tests -v
python synclet.py --help
```

Tests use synthetic orders and mocked HTTP/database calls. They do not contact
Magento or QuickBooks, change stock, or create real invoices. A normal `sync`
command is a live run, not a dry run. Stock has its own explicit preview/apply
behaviour. The old unused invoice `QBO_DRY_RUN` setting was removed.
