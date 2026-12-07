"""GraphQL Admin API query documents.

Authored against the documented 2026-01 GraphQL Admin API schema shape.
Shopify's schema evolves quarterly — re-verify field/enum names against
a live shop's introspection (`shopify.dev/docs/api/admin-graphql`)
before pointing this at a real store for the first time; the normalizer
(`app.integrations.shopify.normalizer`) reads every field defensively
via `.get()` so a renamed/missing field degrades that one value to
`None` instead of crashing the sync.
"""

from __future__ import annotations

SHOP_PING_QUERY = """
query ShopPing {
  shop {
    name
    myshopifyDomain
  }
}
"""

CUSTOMERS_QUERY = """
query Customers($first: Int!, $after: String, $query: String) {
  customers(first: $first, after: $after, query: $query, sortKey: UPDATED_AT) {
    pageInfo { hasNextPage endCursor }
    edges {
      node {
        id
        firstName
        lastName
        email
        phone
        state
        createdAt
        updatedAt
        defaultAddress {
          id
          name
          address1
          address2
          city
          province
          country
          zip
          phone
        }
        addresses {
          id
          name
          address1
          address2
          city
          province
          country
          zip
          phone
        }
      }
    }
  }
}
"""

PRODUCTS_QUERY = """
query Products($first: Int!, $after: String, $query: String) {
  products(first: $first, after: $after, query: $query, sortKey: UPDATED_AT) {
    pageInfo { hasNextPage endCursor }
    edges {
      node {
        id
        title
        descriptionHtml
        vendor
        productType
        status
        tags
        createdAt
        updatedAt
        featuredImage {
          url
        }
        variants(first: 100) {
          edges {
            node {
              id
              sku
              title
              price
              compareAtPrice
              inventoryQuantity
              barcode
              selectedOptions { name value }
              image {
                url
              }
            }
          }
        }
      }
    }
  }
}
"""

ORDERS_QUERY = """
query Orders($first: Int!, $after: String, $query: String) {
  orders(first: $first, after: $after, query: $query, sortKey: UPDATED_AT) {
    pageInfo { hasNextPage endCursor }
    edges {
      node {
        id
        name
        email
        createdAt
        updatedAt
        cancelledAt
        currencyCode
        displayFinancialStatus
        displayFulfillmentStatus
        tags
        note
        subtotalPriceSet { shopMoney { amount } }
        totalDiscountsSet { shopMoney { amount } }
        totalTaxSet { shopMoney { amount } }
        totalPriceSet { shopMoney { amount } }
        shippingLine { originalPriceSet { shopMoney { amount } } }
        paymentGatewayNames
        # Payment transactions: needed ONLY to read the Cashfree payment id
        # (`receiptJson.payment_id`) of Cashfree-paid orders. `Order.transactions`
        # is a plain list, not a connection (verified against the 2026-01 schema:
        # no cursor or pageInfo; its `first` argument merely truncates the array).
        # So the argument is deliberately NOT passed: omitting it returns every
        # transaction, which is what stops a successful sale from being silently
        # cut off on an order with many payment attempts. `authorizationCode` is
        # deprecated in 2026-01 and unused here, so it is not requested. The
        # normalizer drops this key from the stored raw payload, so receiptJson
        # is never persisted.
        transactions {
          gateway
          kind
          status
          receiptJson
          amountSet { shopMoney { amount } }
        }
        customer { id }
        shippingAddress {
          name
          address1
          address2
          city
          province
          country
          zip
          phone
        }
        billingAddress {
          name
          address1
          address2
          city
          province
          country
          zip
          phone
        }
        lineItems(first: 100) {
          edges {
            node {
              id
              sku
              title
              quantity
              originalUnitPriceSet { shopMoney { amount } }
              discountedTotalSet { shopMoney { amount } }
              variant { id }
            }
          }
        }
        # Plain list (not a connection — no edges/node), confirmed against
        # the live schema. `displayStatus` is the actual delivery-progress
        # status (IN_TRANSIT/OUT_FOR_DELIVERY/DELIVERED/... — 18 values),
        # distinct from `displayFulfillmentStatus` above (only
        # UNFULFILLED/PARTIALLY_FULFILLED/FULFILLED/...). An order can have
        # more than one fulfillment (split shipments); the normalizer takes
        # the last one as "current", matching `_to_list_response`'s existing
        # `order.shipments[-1]` convention for Shiprocket shipments.
        fulfillments(first: 10) {
          displayStatus
        }
      }
    }
  }
}
"""

# Read-only batch lookup used by the historical Cashfree transaction backfill:
# up to 50 orders per request via `nodes(ids:)`, transactions only (no customer,
# address or line-item data). Same unbounded `transactions` selection as
# `ORDERS_QUERY` (see the note there): every transaction is returned.
ORDER_TRANSACTIONS_BY_IDS_QUERY = """
query OrderTransactions($ids: [ID!]!) {
  nodes(ids: $ids) {
    ... on Order {
      id
      transactions {
        gateway
        kind
        status
        receiptJson
        amountSet { shopMoney { amount } }
      }
    }
  }
}
"""

ABANDONED_CHECKOUTS_QUERY = """
query AbandonedCheckouts($first: Int!, $after: String, $query: String) {
  abandonedCheckouts(first: $first, after: $after, query: $query, sortKey: UPDATED_AT) {
    pageInfo { hasNextPage endCursor }
    edges {
      node {
        id
        name
        email
        phone
        abandonedCheckoutUrl
        completedAt
        createdAt
        updatedAt
        totalPriceSet { shopMoney { amount } }
        subtotalPriceSet { shopMoney { amount } }
        customer {
          id
          firstName
          lastName
          email
          phone
        }
        billingAddress {
          name
          phone
        }
        # Kept intentionally minimal (title/quantity only) -- this is
        # display-only data for the calling workflow ("Products,
        # Quantity" per spec), and every extra field requested here is
        # one more chance to reference a field name this schema version
        # doesn't actually have (unlike REST, an unknown GraphQL field
        # fails the whole query, not just that one value -- see this
        # file's module docstring).
        lineItems(first: 100) {
          edges {
            node {
              title
              quantity
            }
          }
        }
      }
    }
  }
}
"""

ENTITY_QUERIES: dict[str, str] = {
    "customers": CUSTOMERS_QUERY,
    "products": PRODUCTS_QUERY,
    "orders": ORDERS_QUERY,
    "abandoned_checkouts": ABANDONED_CHECKOUTS_QUERY,
}


def updated_since_filter(since_iso: str) -> str:
    """Shopify search-syntax filter for the `query` argument — the
    mechanism the GraphQL Admin API uses for incremental sync (no
    separate "changes since" endpoint exists).
    """
    return f"updated_at:>'{since_iso}'"


# Refund READ, verified against shopify.dev (Admin GraphQL, version 2026-10
# docs): `Order.refunds(first: Int)` returns `[Refund!]!`; `Refund` exposes
# `id`, `createdAt`, `processedAt`, `note` and `totalRefundedSet: MoneyBag!`;
# `Order.totalRefundedSet`, `cancelledAt` and `cancelReason` exist.
# Scope: read_orders (orders older than 60 days additionally need
# read_all_orders). NOT yet run against a real store.
ORDER_REFUNDS_QUERY = """
query OrderRefunds($id: ID!) {
  order(id: $id) {
    id
    cancelledAt
    cancelReason
    totalRefundedSet { shopMoney { amount currencyCode } }
    refunds(first: 50) {
      id
      createdAt
      processedAt
      note
      totalRefundedSet { shopMoney { amount currencyCode } }
    }
  }
}
"""
