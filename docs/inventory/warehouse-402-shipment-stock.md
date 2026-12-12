# Warehouse 402 shipment stock (Shiprocket and NimbusPost)

Automatic warehouse 402 stock for customer shipments. **It is off by default.**
Deploying the code and running the migration does not switch it on.

The screen is **Inventory (IMS) → Shipment Stock** (`/ims/shipment-stock`).
**Stock Delivered** remains read-only.

## What the system does

## Courier time zones

All courier instants are stored and compared in UTC; screens show IST.

| Source | Time field | Zone used | Evidence |
|---|---|---|---|
| NimbusPost webhook | `event_time`, `edd` | UTC | NimbusPost documents UTC |
| NimbusPost API | ISO date-times | UTC | NimbusPost documents UTC |
| Shiprocket tracking and webhook | `date`, `timestamp`, `current_timestamp`, `updated_at` | **IST when no offset is given** | **Not confirmed.** Shiprocket's public sample carries no zone. IST matches the existing Shiprocket report code and the OMS's India business day. An explicit offset is always honoured. |
| Shiprocket order list (report) | order, delivery and RTO dates | IST | Existing report convention |
| Delhivery | none on this branch | not assessed | No Delhivery source on this branch |

**Before enabling stock automation,** compare one live Shiprocket scan with the
time shown in the Shiprocket dashboard to confirm IST. Scans saved before this
convention hold IST digits as UTC (5h30 late); they are left unchanged, a replay
of one is still recognised, and correcting them needs separate approval. The
5h30 safety margin at the automation start time is kept.

## Event mapping

| Meaning | Shiprocket status text | NimbusPost `status_code` |
|---|---|---|
| **Picked up by the courier: deduct** | `PICKED UP`, `SHIPPED` | `PKD` |
| In transit | `IN TRANSIT` | `IT`, `RAD` |
| Out for Delivery | `OUT FOR DELIVERY` | `OFD` |
| Delivered | `DELIVERED` | `DL` |
| NDR | `UNDELIVERED`, `NDR` | `EX` |
| RTO not complete: no change | `RTO INITIATED`, `RTO IN TRANSIT`, `RTO` | `RT`, `RT-IT`, `RT-OFD`, `RT-UD` |
| **RTO completed: automatic credit** | `RTO DELIVERED` | `RT-DL` |
| Cancelled | `CANCELLED`, `CANCELED` | `CAN`, or an `order.updated` "cancelled" |
| Recorded only, never moves stock | anything else | `PP`, `PF`, `PEX`, `DG`, `LT`, unknown codes |

NimbusPost's free-text status is ignored; only its code counts. Its codes and
meanings follow the NimbusPost Partner API v2 reference (checked 5 December
2026), where `PKD` is "Courier collected the parcel". Shiprocket's help centre
describes Picked Up as a successful pickup and Shipped as reaching the courier
hub after it; Shiprocket's exact webhook wording is **not confirmed** and must be
checked on real events.

**Unrecognised wording** (any other Shiprocket status except `OUT FOR PICKUP`;
NimbusPost `UNK`, `DG`, `LT` or a new code) never moves stock. With no pickup
scan, the parcel is flagged *unrecognised_courier_status* until a real pickup
arrives. A Shiprocket polled scan whose own label is unrecognised is never read
as a pickup from the carrier's code.

| What happens | Effect on warehouse 402 |
|---|---|
| The courier reports **pickup** and every check passes | The confirmed parcel contents are deducted, once |
| **Out for Delivery**, Delivered or in transit with no pickup scan | Nothing. Held for review (*no_reliable_pickup_scan*). Since rules `2026-12-11.1` Picked Up is the only trigger; a pickup scan arriving later deducts once |
| Pickup at or before the start time (`IMS_SHIPMENT_STOCK_START_AT`) | Nothing, ever (*dispatched_before_start*) |
| NDR (undelivered) alone | Nothing |
| RTO initiated or in transit | Nothing |
| **RTO Delivered** | The units deducted for that AWB are credited back to warehouse 402 automatically, once. No staff action. Never more than were deducted; repeated webhooks, refreshes and sweeps add nothing |
| RTO Delivered but doubtful | Held as *Return awaiting verification* with a reason (courier time unproven, other warehouse, several parcels on the order with contents taken from the order, ledger mismatch, inactive item, 402 missing). Staff can record such a return with the form below |
| RTO Delivered with no deduction | Nothing: *returned without deduction*. Parcels picked up before the start are never credited |
| Cancelled before deduction | Nothing |
| Cancelled after deduction | Nothing automatic. Flagged for manual review |

**Which warehouse: always 402 (changed 9 December 2026).** A pickup deducts from
warehouse 402 and a confirmed sellable return credits warehouse 402, and nothing
else. There is no supplier or receiving warehouse to choose, and no fallback to
another warehouse. If warehouse 402 is missing or inactive, the parcel is held
(*warehouse_402_unavailable*) and the retry worker deducts when 402 is back; if
402 has no stock record or too little stock, it is held (*insufficient_stock*),
even when another warehouse has plenty. The API refuses any `warehouse_id` other
than 402 (a client that still sends 402 itself is accepted). A value recorded by
an earlier version in `ims_shipment_stock.source_warehouse_id` is kept as history
and ignored. A deduction made in another warehouse by an earlier version is never
credited to 402: that return is refused and held for a person to review. (No such
deduction exists on the hosted database: nothing has been activated.)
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

### Verify AWB contents (before the courier picks the parcel up, if possible)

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

If you confirm after the pickup scan, the deduction happens then. Contents are
locked once stock has been deducted. If you find a mistake after that, tell the
inventory manager, who corrects it with an IMS stock adjustment.

### Automatic RTO credit

Returns are credited from the courier's RTO Delivered status, matched to the
original deduction by shipment/AWB. Each credit is one `shipment_return_in`
ledger row on warehouse 402 (no user: the courier status triggered it) plus an
audit entry. The credit restores the **full** deducted quantity; courier status
cannot tell damaged or missing units, so adjust those with a normal IMS
adjustment. Only a held return uses the form below.

**Several AWBs per order:** the whole order is never deducted against each AWB.
Contents are taken from the OMS order only when it has one AWB and no stored
Shopify fulfilment or courier record shows other parcels; otherwise they must
be confirmed per AWB by staff, and until then the parcel is held.

### Verify an RTO receipt (a held return, with the parcel in hand)

1. Under **Needs action**, open a shipment marked **Return awaiting verification**.
2. Open the parcel. Count each product and check its condition.
3. In **IMS units** (bottles, jars, outers), enter for every product:
   - **Sellable**: received and fit to sell. Only these return to stock.
   - **Damaged**: received but not sellable.
   - Enter **0** where there are none. "Not received" is calculated.
4. Add notes about damage or missing items.
5. Tick the box, select **Review return receipt**, check the total and confirm. The units go back to warehouse 402; there is no warehouse to choose.

**This is final: one receipt per shipment.** If anything arrives later, the
inventory manager adds it with an IMS stock adjustment.

This receipt does not replace the existing OMS RTO verification, which keeps its
own box figures.

### Flagged shipments

If you will correct a flagged parcel's stock by hand, **first** open it and select
**Mark as handled manually**, with a note. This permanently stops automation for
that AWB, so a late scan cannot deduct it a second time. Then make the IMS stock
adjustment. Without this step, a late pickup scan can still deduct it.

| Message | What to do |
|---|---|
| Confirm what is in this parcel | Verify the AWB contents |
| SKUs have no approved conversion | Ask the inventory manager to approve them |
| Not enough stock | Check the physical stock and any unrecorded stock-in. Nothing was deducted |
| Delivered, but no courier pickup scan | Check, then mark as manual and adjust, or leave it |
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

`f7a2c9e4b1d8` (after the activation state) adds only `shipment_return_awbs`.
Until it is applied, return AWBs are not recorded and their return legs stay
unmatched.

The boundary is the courier's pickup time compared with
`IMS_SHIPMENT_STOCK_START_AT`, not when the OMS shipment record was created
(rules `2026-12-11.1`). A parcel booked earlier but picked up after the start is
deducted once. Parcels marked *created_before_activation* by the earlier rule
are re-evaluated by the sweep.

A Shiprocket pickup time within 5h30 after the start is held for review only
when it lies after the moment it was saved (a sign of an IST time stored as
UTC); a time saved after the moment it names is used as it is.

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

**NimbusPost return AWB.** The courier's `rto_awb` (webhook or shipment sync) is
recorded against the original shipment (`shipment_return_awbs`), with or without
an OMS box RTO record. A return-leg update under that AWB then belongs to the
original parcel. A leg not declared earlier is accepted only when it carries the
parcel's NimbusPost order id **and** names its own AWB as `rto_awb`. Otherwise it
is held (*return_awb_unverified*; *ambiguous_return_awb* when two parcels claim
it; *awb_differs_after_pickup*) and can be retried from Activity once the courier
has declared it. The shipment's own AWB is never replaced after pickup.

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

- Parcels that never get a pickup scan stay in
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

## Three separate controls

| Setting | Default | Effect when false |
|---|---|---|
| `COURIER_TRACKING_INGESTION_ENABLED` | true | Webhooks are stored for review but not applied; tracking refresh is refused |
| `OMS_BOX_INVENTORY_AUTOMATION_ENABLED` | **false** (before this change it was always on) | Courier tracking deducts no OMS boxes and opens no RTO record; a return cannot restock without a recorded dispatch |
| `IMS_SHIPMENT_STOCK_ENABLED` | false | No warehouse stock moves |

**Tracking-only operation** is the default. Set both values explicitly to false
on the API **and** the worker anyway. Each process logs `courier_controls` with
its own values on start (API) and every 5 minutes (worker).

Deploying with the default stops the automatic box deduction and RTO creation the
OMS did before. To keep that behaviour, set
`OMS_BOX_INVENTORY_AUTOMATION_ENABLED=true` on both.

## Activating warehouse stock

Set on both the API and the worker: the four settings above plus
`IMS_SHIPMENT_STOCK_COUNT_AT` (when the physical count finished, with a time
zone). The start time may not be earlier than the count time or in the future.

Each process reports its own settings to `ims_stock_activation_state`
(migration `e5b1d7f3a9c4`) on start and every 5 minutes. Stock moves only while
both have reported within 15 minutes the same enabled settings and stock rules
version. Which parcels are deducted is decided by the pickup time and the
start time, not by when the processes agreed.

An API host that suspends idle processes stops reporting, and the worker then
moves nothing: run the API as a long-lived process or expect that.

## Courier activity and review

**IMS → Courier Stock Automation → Activity** works while the automation is off.
It lists stored courier events, parcels whose contents still need confirming,
deducted parcels reported RTO Delivered, unmatched, failed and interrupted
webhook deliveries, staff links, and repeat deliveries ignored in the last 7
days. Raw processing errors are not shown.

* **Retry** (`ims.stock.write`) applies the deliveries of that AWB that need
  review, oldest first.
* **Link to parcel** (`ims.manage`, Shiprocket only): staff type the order
  number, see each shipment with its AWB and contents, and choose one or say it
  is a new parcel. Any earlier contents confirmation of that shipment is removed.
* **Unlink** (`ims.manage`): removes a staff link before any warehouse stock has
  moved. Scans are kept, marked so they no longer count. OMS box inventory, if it
  was reduced, must be corrected separately.
* **Dismiss** (`ims.manage`): removes deliveries from the list; they are kept.
* Interrupted deliveries (stuck over 5 minutes) are reprocessed by the worker or
  by a courier repeat, at most 5 attempts.
* An older scan arriving late is stored but never moves status backwards.
* In the polled tracking feed, `sr-status-label` is the status; `status` there
  is the carrier's own code.
* `SHIPROCKET_TRACKING_SCHEDULE_ENABLED` (default false) refreshes tracking every
  30 minutes. It calls Shiprocket.

## Database migrations

`b6d8f0a2c4e6` -> `d2f6b8a1c4e7` (SKU registry) and `a1f4c7e9b3d8` (order
recovery) -> `c3a7e9f1b5d2` (merge) -> `e5b1d7f3a9c4` (activation state) ->
`f7a2c9e4b1d8` (courier return AWBs, one new table).
`a1f4c7e9b3d8` is copied unchanged from `main`; its application code arrives
with the merge of `main`.

## Rollout notes: 12 Dec 2026 fixes (review before deploying)

1. **Held "too close to start time" parcels.** The scan time is trusted unless it
   looks shifted (stored more than 2 minutes after the event time), so a real
   pickup well after the start deducts. Deploy the API and the worker together.
2. **Distributor dispatch.** Production must be upgraded from `a9d3f5b7c1e2`
   through `b4e8c2d6f0a3` (three new tables) to `c7f1a3e5b9d2` (one column,
   default false). Both are additive; no stock moves and no existing row
   changes. Preview the SQL with
   `alembic upgrade a9d3f5b7c1e2:c7f1a3e5b9d2 --sql` (no connection is made).
3. **Parcels the automation will not guess.** An order line with no SKU, or a SKU
   with no approved conversion, stays held until staff confirm the contents or
   approve the conversion. Nothing is deducted by name matching.
4. **`AW-HM-PN-60` shows stock item `AW-HM-PN-180`.** Intended: pack sizes of one
   product share one stock record (60 = 1 Outer, 120 = 2, 180 = 3), per the
   approved SKU rules.
