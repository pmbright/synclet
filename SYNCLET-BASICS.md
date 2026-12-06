# Synclet: what updates where

**QuickBooks Online (QBO) is the master for stock quantities, selling prices and
purchase costs. Make changes to those values in QBO.**

## The two directions

| Direction | What Synclet does |
| --- | --- |
| Magento → QBO | Imports eligible website orders as sales invoices. |
| QBO → Magento | Updates stock quantities, base selling prices and purchase costs. |

The scheduled job starts every half hour, at **:00 and :30**. It runs the invoice
sync first, followed by the stock/price/cost sync if the invoice command succeeds.
Updates appear after that sync finishes; a failed or skipped run can delay them.

**Changing stock, price or cost in Magento does not update QBO.** The next
successful QBO-to-Magento sync can overwrite those changes with QBO's values.

## How products match

Keep these identifiers the same:

- The product's **SKU in Magento**.
- Its **SKU in QBO**.
- Its **Product/Service Name in QBO**.

For example, if the Magento SKU is `FSI`, both the QBO SKU and Product/Service
Name should be `FSI`.

The Magento product title and QBO sales description are descriptive text, not
the matching identifiers. They are not kept in sync. The QBO descriptions
originally came from a Magento export, which is why many resemble website titles.

## When stock arrives or prices change

1. Update the stock quantity in **QBO**, using the appropriate stock adjustment.
2. Update the purchase cost and/or selling price in **QBO** if they have changed.
3. Let the next successful scheduled sync update Magento.

Edit website wording in **Magento**. For example, removing “clearance” from a
product title is fine and does not change its SKU. Any change to the actual
selling price still belongs in **QBO**.

If something does not update, check the matching identifiers and ask Paul to
check the Synclet log before changing more fields.

## Stocktakes and bulk spreadsheet updates

The process is **Magento export → edited spreadsheet → QBO import → Magento**:

1. Paul exports a spreadsheet from Magento.
2. James updates the agreed quantities, costs and/or prices.
3. Paul previews and imports the selected fields into QBO.
4. A quantity import automatically runs the QBO-to-Magento sync afterwards.
   For a cost/price-only import, Paul can run that sync immediately, or leave it
   for the next scheduled run.

The spreadsheet export is a starting template. Editing it does not itself update
either system, and only the fields selected for import are applied.

## Examples

| Change needed | Where to make it |
| --- | --- |
| More fondant has arrived | Update stock in QBO. |
| Fondant now costs more to buy | Update purchase cost in QBO. |
| Change the normal website selling price | Update selling price in QBO. |
| Remove “clearance” from the website title | Edit the title in Magento; keep the SKU unchanged. |
| Apply a stocktake spreadsheet | Give the edited file to Paul for preview and import into QBO. |

See [README.md](README.md) for commands, configuration and logs.
