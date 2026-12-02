# Delivered & RTO Products report

**Inventory (IMS) → Delivered & RTO Products** (`/ims/delivery-report`).
Read-only: it never moves stock, creates movements, or changes Shopify or
Shiprocket.

## Cards

* **Total Delivered Products**: units in Shopify fulfilments whose status is
  *Delivered*, dated by Shopify's delivery time (IST). Shopify only: see
  [Delivered Products](#delivered-products-shopify-only).
* **Total RTO Products**: units staff **physically received**, confirmed in
  Shipment Stock (sellable + damaged), dated by the confirmation.

Click a card for the category and product breakdown (the 15 IMS products, with
zeros), its data exceptions and, for RTO, its order list.

## Delivered Products (Shopify only)

Needs no Shiprocket data. Shopify's fulfilment records carry the courier's final
status (`DELIVERED`) and delivery time; they matched Shiprocket for 99.93% of
delivered parcels when checked (1 Dec 2026), and Shopify never shows an RTO as
delivered, bar one case in 6,000.

* **Counted**: a successful fulfilment whose current status is Delivered. Fulfilled,
  in transit, out for delivery, attempted, not delivered (RTO), cancelled and
  failed are never counted. Orders shipped outside Shiprocket count when Shopify
  shows them delivered.
* **Date**: Shopify's delivery time, else its first Delivered event, in IST.
* **Quantity**: the quantity in *that fulfilment* (so a part-shipped order counts
  only what was delivered) × the units in one pack of that exact SKU. Each
  fulfilment counts once; repeated events do not add.
* **Units** (approved 2 Dec 2026): Herbal Masala flavours in **Outer** (-60 = 1,
  -120 = 2, -180 = 3); Ayurvedic and tablet or capsule products in **Bottle**
  (30/60/90 = 1/2/3; Shilajit 30/60 = 1/2; Dia Shield 20/40/60 = 1/2/3);
  gummies in **Jar** (Sleep 1/2/3; Beauty 30/60 = 1/2, the "2 free" offer is not
  counted). Outer, Bottle and Jar are never added together. The table is
  `PRODUCTS` in `ims_shopify_delivered.py`; Shipment Stock conversions do not
  change it.
* **Data exceptions** (not counted, listed with order, SKU, name and quantity):
  items that are not one of the 15 products or have no SKU (bundles, kits, bulk
  and big-pouch packs, typed-in items); a fulfilment with several AWBs; one AWB on
  several orders; delivered quantity above the ordered quantity; cancelled orders;
  Delivered without a delivery time; fulfilled orders with no delivery status.
* **Excel**: *Delivered Products* (every product, zeros included) and *Data
  Exceptions*. No customer details.

## RTO Products

| Courier status | Report |
|---|---|
| RTO Initiated, RTO In Transit | Parcel counts only |
| RTO Delivered, no staff receipt | **Awaiting receipt**, never received stock |
| Staff receipt | Sellable, damaged and missing quantities |

Receipts come from Shipment Stock: against a warehouse 402 deduction, or, for
NimbusPost parcels without one,
[a receipt followed by a stock reconciliation](warehouse-402-shipment-stock.md#nimbuspost-returns-without-a-deduction).
Both count the same way. **Not reconciled** is the part of sellable, damaged and
missing whose receipt has not changed stock yet; it is not an extra quantity.
Each RTO order shows what its receipt did to stock. Shopify shows returns as
"Not delivered" and is not used for status.

## What was in a parcel (RTO)

First that applies:

1. its warehouse 402 deduction;
2. staff-confirmed contents of that AWB;
3. the Shopify fulfilment that lists the AWB (its items must equal Shiprocket's
   order lines when the order has one fulfilment);
4. an OMS order: one live AWB, or once when every AWB is delivered.

Otherwise the parcel is a **data exception** with a reason.

## Quantities (RTO)

* A **counting unit** is used only where the SKU has an approved conversion.
  Each unit is totalled on its own. In order of priority:
  1. the SKU conversion in Shipment Stock → SKU conversions;
  2. the verified SKU table above (the same units as Delivered Products).
* The table applies to **these reports only**. No conversion is stored, so
  Warehouse 402 deductions still need their own approved conversions.
* Every converted quantity shows packs × units per pack, on screen and in the
  Excel *SKU Breakdown* sheet.
* SKUs with neither (for example the big pouch and bulk-order packs) show the
  order's own quantity as **packs**, per SKU, and are not in any unit total.
* SKUs that belong to no product (kits, bundles, deleted variants, unknown) are
  listed separately.

## Refreshing the data

The page never calls Shopify or Shiprocket; **Reload report** only re-reads the
stored copy. Needs all migrations up to `f1a9c7d3b5e2`.

Delivered Products (Shopify only). A delivery changes its order, so fetching the
orders changed since a date holds every delivery from that date on:

```
python scripts/fetch_shopify_report_data.py --updated-since 2026-10-01 \
    --apply --confirm-database <name>
python scripts/fetch_shopify_report_data.py --refresh-updated \
    --apply --confirm-database <name>      # later: only what changed since
```

The page shows when Shopify was last fetched, and warns when the dates start
before the first fetch or run past the last one.

RTO Products also needs Shiprocket, then Shopify for those orders:

```
python scripts/fetch_shiprocket_report_data.py --from 2026-11-01 --to 2026-11-30 \
    --apply --confirm-database <name> --tracking
python scripts/fetch_shopify_report_data.py --apply --confirm-database <name>
```

* Dry run without `--apply`. `--confirm-database` must match the database.
* Shiprocket: GET requests only. Shopify: queries only; mutations are refused.
  No customer name, phone, email, address or price is stored.
* Both are resumable. The Shopify script asks only for orders not yet stored;
  use `--refresh` to ask again (for orders edited since).
* Shiprocket orders are fetched from `--lookback-days` (default 90) before
  `--from`; the page warns when that does not cover the dates shown.
* Nothing runs on a schedule. **Running against production needs separate
  approval.**
