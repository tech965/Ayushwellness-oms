# Warehouse 402 SKU registry and pack-mapping proposal

Prepared 7 December 2026 from `Updated SKU's AWL Products.xlsx` (17 product
groups, 45 SKUs), compared read-only with the hosted OMS (aggregate counts, no
customer data). **Nothing here is approved, written to any database, or active.**
Every rule is marked `UNAPPROVED`.

Files: `proposed_sku_registry.csv`, `proposed_unit_rules.csv`,
`order_skus_not_in_spreadsheet.csv`, `oms_items_not_in_spreadsheet.csv`.

## Mapping taken from the spreadsheet

Each SKU's "Qty" column gives the count unit and quantity per sale:
`-60/-120/-180` herbal masala = 1/2/3 **Outers**; gummies `-30/-60/-90` = 1/2/3
**Jars**; every tablet/capsule/drops SKU = 1/2/3 **Bottles** (Dia Shield uses
20/40/60). Base products (one stock item per group and unit): Paan Flavour,
Gutka Flavour, Royal Tobacco (Outers); Sleep Gummies, Beauty Gummies (Jars);
Arjuna Plus, Vajrashakti, Himalayan Shilajit Drops, Lung Care, Liver Care, Immune
Care, Gut Fuel, Dia Shield, Calcium + Vitamins, Brain Fuel (Bottles).
This is what the sheet says; what one Outer physically holds is not stated and
is not needed while stock is counted in Outers (see Q2).

## Ambiguous (left unapproved, no quantities assumed)

| SKU | Sheet says | Problem |
|---|---|---|
| `AW-BV-GM-60` | "2 Jars + 2 Jars" (Beauty Gummies) | Is it 4 Jars of Beauty Gummies, or two different 2-jar items? The OMS name is "...2 Jars+" |
| `SHJT-VJR-1` | "1 Bottle + 1 Bottle" (Mardshakti Kit) | Which two products? Shilajit + Vajrashakti is only suggested by the SKU letters |
| `GTDT-BDL1` | "1 Bottle + 1 Bottle" (Gut & Detox Bundle) | Which two products? (Gut Fuel + ? ) |

Bundle components are recorded as `COMPONENT n: product not identified`.

## Comparison with OMS and Shopify orders

- 44 of 45 SKUs appear in orders; **`ARJ-PLS-90` has never been ordered**.
- No case or spelling mismatches for matched SKUs.
- **37 order SKUs are not in the spreadsheet: 50,393 of 120,204 order lines
  (42%), 15,586 of them with an empty SKU.** The largest are the legacy `APM_*`
  names (`APM_BLUE/BLACK/GOLD_60 SACHETS` about 31,600 lines), `AW-HM-*-100g`,
  `*_15Pouches(150gm)`, `AHM_BLACK_10Pouches(100gm)`. Whether these are
  old names for the sheet's SKUs is **not assumed**.
- OMS items not in the sheet: `AW-HM-PN-21` (21 sachets, bulk order) and the
  SKU-less "Mind & Lifestyle Balance Bundle".
- Duplicate: two OMS items share `AW-HM-PN-60` (one with 90 demo units, one
  created 1 December with none).
- The 330 units of warehouse 402 stock are demo data, so no opening quantity is
  proposed.

## Questions for the warehouse (all that is still needed)

1. Physical count today, per SKU's base product, in its own unit (Outers, Jars,
   Bottles), plus damaged/unsellable separately.
2. Confirm Outer = the pack that one `-60` SKU ships, and that `-120`/`-180` are
   2 and 3 of them.
3. The components of `AW-BV-GM-60`, `SHJT-VJR-1`, `GTDT-BDL1` (product and quantity).
4. Are `APM_*`, `*-100g`, `*Pouches(...)` and `AW-HM-PN-21` current products?
   If so give their base product and unit; if not, state they are retired.
5. What should orders with an empty SKU map to (fix at source in Shopify)?
6. Is `Mind & Lifestyle Balance Bundle` a real product? Its SKU and components.
7. Confirm which `AW-HM-PN-60` item is kept (proposal: the older one holding
   history) and that the other can be retired.
8. Is `ARJ-PLS-90` an active SKU?
