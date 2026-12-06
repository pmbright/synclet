# Synclet

For a plain-English guide to what updates where, see [Synclet basics](SYNCLET-BASICS.md).

Synclet runs a Magento-to-QuickBooks invoice sync or pulls QuickBooks quantities,
base sales prices and costs into Magento, then exits. It is scheduled by cron;
it is not a daemon or an installed Python package.

**QuickBooks Online (QBO) is the inventory master and source of truth for stock
quantities, purchase costs and base sales prices.** Magento receives those values
from QBO. Make stock and pricing corrections in QBO, or use an approved CSV import
to update QBO first. Changes made only in Magento can be overwritten by the next
QBO-to-Magento sync.

The two flows are:

- **Orders/invoices: Magento → QBO.** Export eligible Magento orders as QBO invoices.
- **Inventory/prices/costs: QBO → Magento.** Copy the current master values from QBO;
  `stock-sync` never sends Magento catalog values back into QBO.

A stocktake follows **CSV → QBO → Magento**. The CSV import updates the selected
fields in QBO. A quantity import then runs the Magento sync automatically; after
a cost/price-only import, run `stock-sync --apply` or let the next scheduled job
propagate QBO's values to Magento.

## Example commands

Run from the deployed application directory with its `.env` and shared QBO token
file in place. All examples use the cron lock and **append** output to the existing
log. Commands containing `--apply`, and the invoice `sync` command, perform live writes.

```sh
cd /home/rocky/synclet

# Live invoice sync: Magento orders -> QBO invoices.
flock -n /tmp/synclet.lock /usr/bin/python synclet.py sync >> logs/synclet.log 2>&1

# Read-only preview: compare Magento with QBO's master quantities, prices and costs.
flock -n /tmp/synclet.lock /usr/bin/python synclet.py stock-sync >> logs/synclet.log 2>&1

# Live catalog sync: apply QBO's master quantities, prices and costs to Magento.
flock -n /tmp/synclet.lock /usr/bin/python synclet.py stock-sync --apply >> logs/synclet.log 2>&1

# Read-only CSV preview: purchase costs only; quantities and sales prices are excluded.
flock -n /tmp/synclet.lock /usr/bin/python synclet.py stock-import \
  /home/rocky/tmp/bbwear-products-20261122-james.csv --date 30/11/2026 --update cost \
  >> logs/synclet.log 2>&1

# Live CSV import: apply purchase costs to QBO only after reviewing the preview.
flock -n /tmp/synclet.lock /usr/bin/python synclet.py stock-import \
  /home/rocky/tmp/bbwear-products-20261122-james.csv --date 30/11/2026 --update cost --apply \
  >> logs/synclet.log 2>&1

# Read-only CSV preview: select both costs and sales prices, leaving quantities alone.
flock -n /tmp/synclet.lock /usr/bin/python synclet.py stock-import \
  /home/rocky/tmp/bbwear-products-20261122-james.csv --date 30/11/2026 --update cost,price \
  >> logs/synclet.log 2>&1

# Inspect recent output, or follow it while a job runs.
tail -n 50 logs/synclet.log
tail -f logs/synclet.log
```

For other imports use `--update quantity`, `--update price`, or
`--update quantity,cost,price`. Omitting `--update` selects **quantity only**.
Replace the example CSV path and date for a new stocktake. Successful imports add
per-field imported flags to that CSV; rerunning the marked file skips completed
fields. Recovery JSON is temporary and is deleted after success. Detailed previews and results are saved in `logs/stock-import/`
and `logs/stock-sync/`.

## Scheduled runs

```cron
*/30 * * * * cd /home/rocky/synclet && flock -n /tmp/synclet.lock /bin/sh -c '/usr/bin/python synclet.py sync && /usr/bin/python synclet.py stock-sync --apply' >> /home/rocky/synclet/logs/synclet.log 2>&1
```

The cron runs at :00 and :30, with stock sync following a successful invoice sync.
Both commands share the external `flock` and append to the same log.

Every action uses matching start/finish banners with the same timestamped format.
The banners name the direction, distinguish `LIVE` from `DRY RUN`, and include the
outcome and elapsed time on completion, including failures. For example:

```text
--- Starting Invoice sync from Magento to QBO; mode=LIVE ---
... invoice output ...
--- Finished Invoice sync from Magento to QBO; mode=LIVE; result=completed; duration=3.2s ---
--- Starting Stock sync from QBO to Magento; mode=LIVE ---
... quantity, price and cost output ...
--- Finished Stock sync from QBO to Magento; mode=LIVE; result=completed with errors; duration=360.0s ---
```

CSV imports use the same format with `CSV import to QBO`. Any automatic Magento
sync after a quantity import gets its own stock-sync start/finish pair. A returned
error status, including unmatched SKUs, is labelled `completed with errors`; an
unexpected exception is labelled `failed`, and a keyboard interruption `interrupted`.
Invoice stdout is flushed at the boundaries so redirected output stays between
the correct banners. `action_logging.py` supplies the shared format.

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
entry. The `synclet.py sync` invocation still runs the existing invoice process.

The old `src/` application, package/service installer, CSV exporter, stock scaffolding,
format-conversion utilities, and auxiliary CLI commands were removed. In particular,
`init`, `test`, `status`, `clear`, `export-csv`, `clear-csv-history`, and the old
`sync` options are no longer entry points. Their removal does not delete live data.
The original code remains in Git history.

## Stock synchronization

**QBO is the master; the sync direction is QBO → Magento.** Stock uses the same QuickBooks connection, company and token file as the invoice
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

Create and activate a Magento integration with `Magento_Catalog::catalog_inventory`,
`Magento_Catalog::products` and `Magento_Catalog::catalog` permissions (the latter
covers the dedicated price/cost endpoints). On this site, Itoris renames the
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
may still update the shared local token file. Add `--apply` to write quantities,
base sales prices and purchase costs together; no field-selection option is needed:

```sh
flock -n /tmp/synclet.lock /usr/bin/python synclet.py stock-sync --apply
```

Behaviour:

- Copy `QtyOnHand` as an absolute stock quantity. Zero and negative values are
  included. Negative stock is out of stock unless backorders/thresholds permit it.
- Copy QBO `UnitPrice` to Magento's base sales price and `PurchaseCost` to its cost
  attribute, using the dedicated `/products/base-prices` and `/products/cost` APIs
  at default store scope (`store_id: 0`). Special/tier prices, discounts, tax classes
  and unrelated product attributes are not edited.
- BBwear's catalog prices include tax and its costs exclude tax. Check QBO's
  corresponding includes-tax flags before monetary writes. A different basis is
  reported for that field rather than silently converted; other fields can still
  sync. A tax-exempt Magento product (`tax_class_id=0`) has no sales-price basis
  ambiguity. QBO omitted monetary fields mean zero. Invalid/non-finite or negative
  amounts stop preflight. Targets are rounded half-up to Magento's six decimal
  places so repeat runs do not continually rewrite higher-precision QBO values.
- Preserve Magento backorders, stock-management settings and minimum quantity
  thresholds. Skip parent products. Products with stock management disabled still
  receive price/cost updates; only their quantity is skipped.
- Fetch and validate the whole QuickBooks item list before any Magento write.
  Duplicate SKUs, repeated IDs or invalid quantities abort before updates. A
  requested `--sku` absent from active QBO inventory also aborts rather than zeroing it.
- Missing QuickBooks SKUs and unmatched Magento products are reported as errors.
  Other valid matches can still update. Products absent from QuickBooks are untouched.
- Write only changed quantities/statuses, prices and costs. Do not create products, invoices or stock
  tracking database tables. Uncertain write failures are reported without automatic replay.
- Create a timestamped CSV report of old/new quantities, prices, costs and per-field results under
  `logs/stock-sync/`, with owner-only file permissions. Retain the newest
  `CSV_REPORT_KEEP` generated reports (default 336) in each report directory.
- Return 0 on success and 1 for failed/skipped mappings or API errors. The report
  and log indicate partial failures. A local report-directory lock prevents
  simultaneous stock commands using the same directory.

The monetary endpoints are described in [Adobe's catalog pricing API documentation](https://developer.adobe.com/commerce/webapi/rest/modules/catalog/catalog-pricing).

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

The server runs invoice sync followed by stock sync every half hour, at :00 and :30:

```cron
*/30 * * * * cd /home/rocky/synclet && flock -n /tmp/synclet.lock /bin/sh -c '/usr/bin/python synclet.py sync && /usr/bin/python synclet.py stock-sync --apply' >> /home/rocky/synclet/logs/synclet.log 2>&1
```

Preview the CSV first, especially zero quantities and backorders, before enabling
`--apply` for all products. A missing Magento REST token fails before QuickBooks
authentication is attempted.

## Import stock, purchase costs and sales prices from CSV

This is a controlled update to the **QBO inventory master**, not an import into
Magento. QBO remains the source for the subsequent Magento sync.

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
QBO stores monetary values to seven decimal places. Higher-precision CSV amounts
are rounded half-up to that limit; reports retain the raw `target_cost`/`target_price`
alongside `effective_cost`/`effective_price`. Existing pending requests keep their
original payload and request ID when resumed. See [Intuit's product import field
limits](https://plugin-qbo.intuit.com/qbo-ush/helpcontent/production/119/en_US/QBO_Essentials/Content/Topics/admin/help_admin_import_ps_which_fields.htm).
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
quantity, base price and cost from current QBO values. Cost/price-only imports, dry runs and failed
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

CSV reports remain under `logs/stock-import/`. The **source CSV itself** receives
`Quantity Imported`, `Cost Imported` and `Price Imported` columns. `Yes` means
that field was imported successfully or already matched QBO. Only selected,
nonblank fields are marked. A partial failure marks completed fields and leaves
failed fields unmarked. Subsequent runs skip marked fields, even if QBO has
changed after later sales. Dry runs never alter the CSV or its flags.

Recovery JSON lives in `tmp/stock-import/`, not in the logs or database. It records
pending request IDs and exact payloads so an interrupted QBO write can be resumed
safely. **Keep it while an import is failed or incomplete.** After every selected
field succeeds and its CSV flag is saved, the command deletes that import's JSON.
Other incomplete imports are left alone; the shared lock file remains in place.
Older matching JSON under `logs/stock-import/` is still recognised, used to backfill
CSV flags, and removed only once that import finishes successfully.

The CSV is rewritten atomically after successful rows, preserving its data columns,
encoding/BOM and file permissions. If it is edited during the run, the importer
stops rather than overwriting those edits; completed QBO requests remain recorded
for recovery. Do not edit the file or delete recovery files during an incomplete
import. If a completed CSV is reused for new values, **clear the corresponding
imported flags first**. Keep the marked copy for retries; an unmarked copy is a
new import once its temporary state has been cleaned up. New intentional imports
use fresh request IDs; retries keep the original IDs. A completed, disposable
stocktake CSV can then be discarded—no permanent import history is required.

Import log lines name each field explicitly, for example:
`quantity: not selected; price: not selected; cost: 69.30 -> 71.03 (updated)`.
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

Use the same external `/tmp/synclet.lock` as the scheduled invoice/stock jobs; it stays
held across both the import and the follow-up Magento sync. Both stages write to
the same redirected log and keep their own CSV reports. A Magento sync failure
returns a nonzero exit code even though the QBO import succeeded; review the
stock-sync report and retry `stock-sync --apply` as needed; that sync reads current QBO values and needs no recovery JSON. Previously completed
import rows remain protected by their CSV flags. A successful rerun of the same
quantity import also runs the Magento sync using current QBO quantities. No import schedule
is installed automatically.

## Report retention and log rotation

`CSV_REPORT_KEEP=336` keeps approximately a week of half-hour stock-sync reports.
The same limit applies separately to `logs/stock-sync/` and `logs/stock-import/`.
Each new report prunes the oldest generated reports while holding the action's
lock. The active report and any source CSV are protected. Only automatic
timestamp/PID filenames are managed; hand-named comparisons, source spreadsheets,
symlinks and recovery JSON are not deleted. Cleanup happens for previews too.

`ops/synclet.logrotate` rotates `logs/synclet.log` **weekly**, or earlier if it
exceeds **10 MB**, keeps **all gzip-compressed archives indefinitely**, and creates
the new log with mode 0600. `rotate -1` disables archive deletion; there is no
age-based expiry. Archives are named `synclet.log.1.gz`, `synclet.log.2.gz`, and
so on. Older manually named historical logs are left alone. CSV report retention
remains separate and bounded by `CSV_REPORT_KEEP`.

After deploying this version, retain the existing business cron entry and add:

```cron
15 * * * * /usr/bin/python /home/rocky/synclet/ops/rotate_logs.py
```

The wrapper checks rotation hourly and uses `/tmp/synclet.lock`, so it skips an
active sync and tries at the next check. It runs `logrotate` before opening the
new log to append a rotation/error notice. It does not use `copytruncate`, and
cron should **not redirect this wrapper's output into synclet.log** before it
runs. `tmp/logrotate.status` records the rotation date; this is separate from
temporary CSV-import recovery. `logrotate` must be installed (Rocky already has it).
See `ops/crontab.example` for both entries; preserve any other user cron jobs.

Manual check and archive viewing:

```sh
cd /home/rocky/synclet
/usr/bin/python ops/rotate_logs.py
zcat logs/synclet.log.1.gz | tail -n 50
```

The size threshold is checked hourly, so the active log can temporarily exceed
10 MB between checks or while a sync holds the lock. No successful/incomplete
import state is removed by log or report rotation.

## Offline tests

```sh
python -m unittest discover -s tests -v
python synclet.py --help
```

Tests use synthetic orders and mocked HTTP/database calls. They do not contact
Magento or QuickBooks, change stock, or create real invoices. A normal `sync`
command is a live run, not a dry run. Stock has its own explicit preview/apply
behaviour. The old unused invoice `QBO_DRY_RUN` setting was removed.
