# Warehouse 402 shipment stock (Shiprocket and NimbusPost)

Automatic warehouse 402 stock for customer shipments. **It is off by default.**
Deploying the code and running the migration does not switch it on.

The screen is **Inventory (IMS) → Shipment Stock** (`/ims/shipment-stock`).
**Stock Delivered** remains read-only.

## What the system does

## Event mapping

| Meaning | Shiprocket status text | NimbusPost `status_code` |
|---|---|---|
| Picked up (proof it left) | `PICKED UP`, `SHIPPED` | `PKD` |
| **Out for Delivery: deduct** | `OUT FOR DELIVERY` | `OFD` |
| Delivered | `DELIVERED` | `DL` |
| NDR | `UNDELIVERED`, `NDR` | `EX` |
| RTO not complete: no change | `RTO INITIATED`, `RTO IN TRANSIT`, `RTO` | `RT`, `RT-IT`, `RT-OFD`, `RT-UD` |
| **RTO completed: await staff receipt** | `RTO DELIVERED` | `RT-DL` |
| Cancelled | `CANCELLED`, `CANCELED` | `CAN`, or an `order.updated` "cancelled" |
| Recorded only, never moves stock | anything else | `PP`, `PF`, `PEX`, `DG`, `LT`, unknown codes |

NimbusPost's free-text status is ignored; only its code counts.

| What happens | Effect on warehouse 402 |
|---|---|
| The courier reports **Out for Delivery** and every check passes | The confirmed parcel contents are deducted, once |
| Delivered without an Out for Delivery scan | Nothing. Flagged for manual review |
| NDR (undelivered) alone | Nothing |
| RTO initiated or in transit | Nothing |
| **RTO Delivered** | Nothing yet. The shipment waits for staff to verify the parcel |
| Staff confirm the return | Only the **sellable** units are added back, never more than were deducted |
| Cancelled before deduction | Nothing |
| Cancelled after deduction | Nothing automatic. Flagged for manual review |

**Which warehouse.** Staff record the warehouse that supplied the parcel when they
confirm its contents (*Warehouse that supplied this parcel*). Stock is deducted
from that warehouse, and that warehouse is kept on the shipment. A parcel with
no warehouse recorded keeps the earlier behaviour (warehouse 402); the screen
says so. A recorded warehouse that is later deactivated blocks the parcel
(*source_warehouse_unavailable*) instead of moving stock elsewhere. A return is
restored into the warehouse that **physically received** it, chosen on the
return form (it may differ from the supplier, and is never assumed to be 402).
Warehouse transfers are separate IMS stock transfers and never courier movements.

Only the warehouse chosen is ever changed. Only courier events count: Shiprocket
webhooks and tracking refreshes, and signed NimbusPost webhooks. Manually
entered events do not. A status copied by a scheduled shipment sync, with no
tracking event, moves nothing.

**Linking:** a restoration row names the deduction it returns (the original
reference number), so the pair can be followed in Inventory History.

**Movement history:** Shipment Stock → Movement history (and
`GET /api/v1/ims/shipment-stock/history`) lists every change with order ID,
product ID, SKUs, quantity, previous and new stock, event type, what triggered
it, who confirmed it and when. It is read from the append-only ledger.

A deduction needs **all** of these:

1. Automation is active (see *Activation*).
2. A pickup scan with the courier's own time after the start, and no sign the
   parcel left before it. Shiprocket times carry no time zone, so they must be
   at least 5½ hours after the start in case they are IST. NimbusPost documents
   its times as UTC, so no margin is applied.
3. Staff have confirmed the parcel's contents. This is required for **every**
   AWB, including single-AWB orders.
4. Every SKU in the parcel has an approved conversion.
5. Warehouse 402 holds enough of **every** product. Otherwise nothing is deducted.

Blocked shipments are retried every 10 minutes by the worker, and whenever new
tracking arrives. **Check again** retries one shipment immediately.

The older OMS box inventory (which deducts at pickup) and the OMS RTO
verification are unchanged. The two systems keep separate figures.

## Staff instructions

You need **Inventory view** to see the screen, **stock entry** (`ims.stock.write`)
to confirm contents and returns, and **inventory management** (`ims.manage`) to
approve SKU conversions.

### Approve SKU conversions (inventory manager)

1. Open **Shipment Stock → SKU conversions**. Tick **Only SKUs awaiting approval**.
2. Select **Approve** next to the SKU.
3. **Add inventory product**: choose the product whose warehouse 402 stock it uses.
4. Enter **Units per sale**: how many counted units leave stock when one of this
   SKU is sold. Check the physical pack. Nothing is filled in for you.
5. Enter the **Counting unit** (for example Bottle). A product has one counting
   unit across all its pack sizes.
6. For a kit, add each product it contains with its own number.
7. Tick the verification box and select **Approve conversion**.

Changing or revoking a conversion affects later deductions only.

### Verify AWB contents (before the parcel goes out for delivery, if possible)

1. Find the shipment under **Needs action**, or search by AWB or order number in
   **Find any Shiprocket shipment**. Select it.
2. Compare the physical parcel or packing slip with the screen.
3. Under **In this AWB**, enter the number of **units sold** (not IMS units) of
   each item in *this* parcel. Leave other items blank.
   - Single-AWB orders show a suggestion from the order. **It is only a
     suggestion: check it.**
   - Split orders are blank. Never enter the whole order on each AWB; the system
     rejects totals above the quantity ordered.
4. Tick **I checked that these quantities are what is in this parcel** and select
   **Confirm contents**.

If you confirm after Out for Delivery, the deduction happens then. Contents are
locked once stock has been deducted. If you find a mistake after that, tell the
inventory manager, who corrects it with an IMS stock adjustment.

### Verify an RTO receipt (warehouse staff, with the parcel in hand)

1. Under **Needs action**, open a shipment marked **Return awaiting verification**.
2. Open the parcel. Count each product and check its condition.
3. In **IMS units** (bottles, jars, outers), enter for every product:
   - **Sellable**: received and fit to sell. Only these return to stock.
   - **Damaged**: received but not sellable.
   - Enter **0** where there are none. "Not received" is calculated.
4. Add notes about damage or missing items.
5. Tick the box, select **Review return receipt**, check the total and confirm.

**This is final: one receipt per shipment.** If anything arrives later, the
inventory manager adds it with an IMS stock adjustment.

This receipt does not replace the existing OMS RTO verification, which keeps its
own box figures.

### Flagged shipments

If you will correct a flagged parcel's stock by hand, **first** open it and select
**Mark as handled manually**, with a note. This permanently stops automation for
that AWB, so a late scan cannot deduct it a second time. Then make the IMS stock
adjustment. Without this step, a late Out for Delivery scan can still deduct it.

| Message | What to do |
|---|---|
| Confirm what is in this parcel | Verify the AWB contents |
| SKUs have no approved conversion | Ask the inventory manager to approve them |
| Not enough stock | Check the physical stock and any unrecorded stock-in. Nothing was deducted |
| Delivered, but no Out for Delivery scan | Check, then mark as manual and adjust, or leave it |
| No pickup scan proves it left after the start | Check when it left. If it was after the stock count, mark as manual and adjust |
| Cancelled after stock was deducted | Find the parcel. If it is back, add it with an IMS adjustment |
| Returned without an earlier deduction | NimbusPost: record the receipt (below). Shiprocket: count the parcel and adjust only if the stock figure is wrong |

Cancelled-after-deduction and similar cases have no automatic correction. If
Shiprocket later reports RTO Delivered for a deducted shipment, the return form
appears. **Do not both adjust by hand and use the return form for the same units.**

## NimbusPost returns without a deduction

For a returned **NimbusPost** parcel that never had stock deducted. Shiprocket
parcels cannot use this. It works whether or not automatic updates are on.

The goods usually **still count in IMS stock**, because nothing took them out.
So a receipt records what arrived and a second, separate step decides the stock.

**Shipment Stock → NimbusPost returns** lists parcels with a stored courier *RTO
Delivered* scan (from a webhook or the shipment sync).

### 1. Record the receipt (`ims.stock.write`)

1. Open the parcel. Confirm its contents, and approve any missing SKU
   conversion; the receipt needs both.
2. Enter **Sellable** and **Damaged** for every product. **Missing** is the rest
   of the expected quantity.
3. Confirm. **No balance or ledger row changes.** The receipt is final, and
   automation never deducts the parcel afterwards, even if a late scan arrives.

### 2. Reconcile the stock (`ims.manage`)

Nothing is preselected. The screen shows when the parcel left, the warehouse
count date, and other stock entries for those products since then.

| Choose | When | Sellable | Damaged and missing |
|---|---|---|---|
| Still counted in stock | The goods were never removed from the figure | No change | Decrease |
| Already removed | They left before the stock count, or someone removed them by hand | Increase | No change |
| Handled elsewhere | A later count or a manual entry already covers them | No change | No change |

It can be done once, needs a note, and writes ordinary IMS adjustments in
warehouse 402. If there is not enough stock to write off, nothing changes.
**Never also enter the same goods as an IMS stock return or adjustment.**

### OMS box stock

The OMS RTO "verify receipt" action refuses a NimbusPost RTO whose order never
had a recorded dispatch. Shiprocket behaves as before.

## Migration

Run `alembic upgrade head`: `c5e9a2f7b4d1` (below), `d7a1c3e5f9b2` and
`e8b2d4f6a1c3` (report tables), then `f1a9c7d3b5e2` (`ims_rto_receipts`,
`ims_rto_receipt_lines`, `ims_rto_reconciliations`; no existing table changes,
and its downgrade refuses once a receipt exists), then `a3c5e7b9d1f2` (one
nullable column, `ims_shipment_stock.source_warehouse_id`; no row is changed or
back-filled, and its downgrade refuses once any shipment has a recorded warehouse).

`c5e9a2f7b4d1_ims_shipment_stock` (after `a8c4e6f0b2d9`):

- New tables: `ims_sku_unit_rules`, `ims_shipment_stock`,
  `ims_shipment_allocation_lines`, `ims_shipment_movements`,
  `ims_shipment_return_lines`.
- `ims_ledger`: nullable `shipment_movement_id`, and two more movement types,
  `shipment_out` and `shipment_return_in`.
- No existing row is changed.
- Downgrade works only while no shipment movement exists; after that it refuses.
  To stop the automation, switch it off and leave the tables.

Run it **before** the new API code serves the Shipment Stock screen or any IMS
history page: the ledger model now reads the new column.

## Activation (do not skip)

Each item needs a named person to confirm it.

1. `alembic upgrade head` applied to the production database (back up first), and
   the **API and the worker** both run this code. Deploy order: migration, then
   API and worker, then web.
2. `SHOPIFY_LIVE_MODE` checked on **both** the API and the worker. It must be
   off: live mode stores no tracking events.
3. A real Shiprocket webhook's timestamp confirmed to be understood. In the
   tracking history of a recent shipment, the webhook events' times must match
   Shiprocket's. If the app cannot read a webhook's time, it records the arrival
   time, which cannot prove eligibility, so shipments go to manual review.
4. Confirm with real deliveries that the couriers send the values in *Event
   mapping*. A status such as "RTO Completed" is **not** recognised. For
   NimbusPost, confirm the v2 webhook is registered, its signing secret is set,
   `PKD` arrives before `OFD`, and what AWB the return leg uses (`rto_awb`).
5. SKU conversions approved on the screen. Unapproved SKUs stay blocked.
6. A physical warehouse 402 count, entered into the IMS in the approved counting
   units. Parcels already picked up at that moment are **not** in the count;
   handle them, and their returns, by hand.
7. Staff briefed: from the start time, do not also record these parcels'
   dispatches or returns by hand.
8. Set on the API **and** the worker, then restart both:

   ```
   IMS_SHIPMENT_STOCK_ENABLED=true
   IMS_SHIPMENT_STOCK_START_AT=<time of the count, e.g. 2026-12-05T09:00:00+05:30>
   IMS_SHIPMENT_STOCK_COUNT_REFERENCE=<reference of the approved count>
   IMS_SHIPMENT_STOCK_TRACKING_MODE_VERIFIED=true
   ```

9. Open Shipment Stock. It must say **ON**. This reflects the API only; check the
   worker's settings separately.

The code can check that these settings exist, that the time has a zone and is not
in the future, that live mode is off on the service running the code, and that
warehouse 402 is active. **It cannot check that the count was accurate, that the
other service is configured the same way, or that anyone verified anything.**

To stop: set `IMS_SHIPMENT_STOCK_ENABLED=false` on both and restart. Return
receipts for stock already deducted can still be confirmed.

**Before re-enabling after a pause:** tracking is still saved while off, and once
re-enabled the retry worker processes it, so eligible parcels **will be
deducted** then. First mark as **handled manually** every parcel whose stock
staff recorded by hand during the pause, or count warehouse 402 again and set a
new start time.

## Courier tracking: refresh, history import and monitoring

**Tracking refresh (Shiprocket).** A manually started refresh now handles one
batch (`SHIPROCKET_TRACKING_BATCH_SIZE`, default 100) of unfinished shipments,
paced (`SHIPROCKET_TRACKING_PAUSE_SECONDS`), within a time budget
(`SHIPROCKET_TRACKING_TIME_BUDGET_SECONDS`, default 420), and resumes where the
previous batch stopped. A login or permission failure stops the batch at once.
It is **not scheduled**; adding it to the schedule needs separate approval.

**Failed syncs** now record their own error on the integration, so the time and
the message shown always belong to the same failure.

**Historical import** (`scripts/import_shiprocket_tracking_history.py`) stores
tracking events and fills *empty* pickup, delivery and expected dates. It never
changes stock (no OMS dispatch, no IMS movement), never creates or changes RTO
records, and never changes status, AWB, courier or order data. Its events are
stored as `shiprocket_history`, which stock automation ignores. Re-running it
adds nothing. It is a dry run unless `--apply --confirm-database <name>` is
given. **Running it on production needs separate approval.**

**NimbusPost return AWB.** A return-leg update sent under its own AWB is matched
to the original shipment through the return AWB already recorded on that
shipment's NimbusPost RTO. It is never matched by guess, and it never replaces
the shipment's own AWB.

**Shipment Stock → Courier health** shows setup checks (secrets reported as set
or not set, never shown) and alerts: NimbusPost damaged (`DG`) and lost (`LT`)
parcels, and unfinished NimbusPost shipments with no update for
`COURIER_STALE_UPDATE_DAYS` (default 7) days.

## Known limits

- Scans pulled by the NimbusPost shipment sync (`nimbuspost_sync`, see
  [NimbusPost shipment sync](../integrations/nimbuspost-sync.md)) count in
  read-only reports and **never move stock**. A webhook is stored even when the
  sync already holds the same scan, so stock behaves the same whichever arrives
  first. The shipment's tracking history then lists that scan twice (one per
  source). A synced *RTO Delivered* scan is enough to receive a NimbusPost
  return.
- The OMS books no NimbusPost shipments: a webhook is
  matched by AWB, NimbusPost order id or order number, and is left unmatched
  when an order has several shipments and none has that AWB. If return updates
  arrive under a separate `rto_awb`, a split order's return may not match.
- NimbusPost `DG` (damaged) and `LT` (lost) change no stock; they are listed under Courier health.

- Parcels that never get Out for Delivery (lost, or returned in transit) stay in
  the 402 figure until someone adjusts it (or reconciles a NimbusPost return).
- The system cannot detect that a manual IMS return or adjustment was about a
  particular returned parcel; the reconciliation screen only lists them.
- A shipment with no readable pickup scan needs manual handling. How many will be
  affected is unknown until real tracking data is checked.
- Staff confirmation is trusted. A wrong confirmation deducts wrong quantities.
- Manual adjustments cannot be detected as being about a particular parcel.
- A re-shipment can be confirmed only after the first AWB's return is confirmed
  or it was cancelled without a deduction. A replacement sent without either
  cannot be allocated and must be handled by hand.
