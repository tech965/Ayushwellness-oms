/** One wording per figure, used for card tooltips and the drilldown header.
 * The Excel exports carry the same meanings (`DEFINITIONS` in
 * `apps/api/app/services/remittance_common.py`).
 *
 * "Settled" is what the courier / gateway REPORTS. "Bank confirmed" is what a
 * matching bank credit proves. They are never added together.
 */
export const COD_DEFINITIONS = {
  expected: "COD amount of every delivered COD order in view.",
  received:
    "Remittance amount reported by the courier partner. Not proof of a bank credit.",
  bank_confirmed:
    "Courier-reported remittance covered by actual bank credits (statement-matched or manually verified). Never more than was credited.",
  pending:
    "COD amount of delivered orders with no courier-reported remittance and no adjustment.",
  short:
    "COD amount − (COD settled, courier-reported + adjustments), where that is short by more than ₹1.",
  excess:
    "(COD settled, courier-reported + adjustments) − COD amount, where that is over by more than ₹1.",
  unmatched:
    "Courier-reported remittance lines not matched to a delivered COD order. Bank credits are shown separately.",
  unmatched_bank_credits:
    "Bank credit amounts not linked to any remittance or settlement reference (COD or prepaid).",
  reconciled:
    "COD settled equals the COD amount and is bank-confirmed, or the order is fully covered by a reasoned adjustment.",
  delivered: "Delivered orders paid by cash on delivery.",
  bank_remaining:
    "Total expected − amount bank confirmed, per order and never below zero.",
  partially_confirmed:
    "Some, but not all, of the expected amount is bank confirmed. The actual credited amount counts; a credit covering several orders is split pro rata.",
  adjusted:
    "Orders with reasoned manual adjustments. Adjustments change the per-order status difference, never bank-confirmed money.",
  total_cod_orders:
    "Every non-cancelled COD order in the period, delivered or not. Wider than every other figure on this page, which covers delivered COD orders only -- so this card has no drilldown here.",
  payment_success:
    "The net amount Shiprocket's settlement report says was credited (charges and adjustments already deducted, reversals netted off), allocated across the remittance's AWBs in proportion to their COD amounts. A Shiprocket SUCCESS status alone is not enough: without a settlement-report row the payout stays under Payment Initiated. A manual adjustment is not a payment.",
  payment_initiated:
    "Shiprocket remittances with status Initiated, plus SUCCESS payouts that have no settlement-report evidence yet. Courier-reported, not confirmed as credited to the bank.",
  payment_awaiting_settlement:
    "Shiprocket remittances with status SUCCESS that have no matching settlement-report row (and no bank credit verified by a person). Shiprocket says it paid them out, but nothing confirms a bank credit, so they are neither Payment Initiated nor Payment Success. Only the part a person verified against a bank credit moves to Success.",
  payment_in_transit:
    "Shiprocket remittances with status PENDING: the courier has paid them out and they are on their way to the bank. This money is no longer outstanding COD, and it is not Payment Success until a settlement-report row confirms the credit.",
  payment_pending:
    "Expected delivered COD minus Payment Initiated, Payment in Transit and Payment Success, per order and never below zero. A part-paid order contributes its unpaid remainder. A FAILED remittance moved no money, so its amount is reopened here. It means \"not yet remitted on record\", not \"none issued\": orders never read from Shiprocket are included (see the data notice above).",
} as const

export const PREPAID_DEFINITIONS = {
  unsettled:
    "Cashfree transaction amounts, less completed refunds, on prepaid orders with no completed or unverified settlement line. Only captures since the synced settlement history began are counted; earlier ones are shown as unknown.",
  gateway_unidentified:
    "Paid prepaid orders with no Cashfree transaction mapping, no settlement line and only a platform name (Shopify or none) for a gateway. Part of the amount collected, not in addition to it.",
  unsettled_unknown:
    "Captured through Cashfree before the synced settlement history began and on no settlement line. It may or may not have settled.",
  awaiting_bank:
    "Gateway-reported settlement minus the part covered by bank credits, per order and never below zero.",
  gross: "Captured payments recorded for these orders. A payment is not a settlement.",
  reported_settlement:
    "Successful net settlement reported by Cashfree and other gateways' uploaded reports for orders in view. Only recognised success statuses count; failed, pending and unverified lines do not. Not proof of a bank credit.",
  bank_settlement:
    "Successful gateway-reported net settlement covered by actual bank credits (statement-matched or manually verified). Never more than was credited.",
  pending:
    "Gross amount captured on orders with no successful gateway-reported settlement and no adjustment.",
  charges: "Gateway charges from Cashfree settlements / uploaded reports.",
  gst: "GST on gateway charges, as reported.",
  refunds: "Completed refunds on these orders.",
  difference:
    "Expected net (gross − charges − GST − refunds) − Total Settlement Received. Includes amounts still pending; bank credits and adjustments do not change it.",
  unmatched:
    "Gateway-reported settlement lines not matched to a prepaid order. Unsuccessful lines are listed but add nothing to the amount. Bank credits are shown separately.",
  unmatched_bank_credits:
    "Bank credit amounts not linked to any remittance or settlement reference (COD or prepaid).",
  reconciled:
    "Settlement received plus manual adjustments equals expected net, and the bank covers the gateway-reported settlement. Adjustments are not bank money.",
  orders: "All prepaid orders in the period.",
  expected_net: "Gross − charges − GST − refunds, for paid orders.",
  bank_remaining:
    "Total expected − amount bank confirmed, per order and never below zero.",
  partially_confirmed:
    "Some, but not all, of the expected amount is bank confirmed. The actual credited amount counts; a credit covering several orders is split pro rata.",
  adjusted:
    "Orders with reasoned manual adjustments. Adjustments change the per-order status difference, never bank-confirmed money.",
  unverified:
    "Orders with a settlement line whose status is blank, unknown or unfamiliar. These lines count toward no settlement total.",
} as const

export function definitionOf(
  module: "cod" | "prepaid",
  drill: string
): string | undefined {
  const table: Record<string, string> =
    module === "cod" ? COD_DEFINITIONS : PREPAID_DEFINITIONS
  return table[drill]
}

/** Must match `SUCCESS_LINE_STATES` in the API. */
export const SUCCESS_STATUSES = [
  "success",
  "successful",
  "settled",
  "processed",
  "completed",
] as const
