/**
 * Demo Mode role catalog.
 *
 * Mirrors `ROLE_PERMISSIONS` in `apps/api/scripts/seed.py` exactly, so a
 * fake demo user of a given role sees the same nav/permission-gated UI a
 * real user of that role would (`SidebarNav`/`hasPermission` in
 * `lib/auth-context.tsx` are never modified for demo mode -- they just
 * read whatever is in this table through the fake `CurrentUser`
 * `DemoAuthProvider` supplies).
 *
 * `INVENTORY_MANAGER`/`INVENTORY_STAFF`/`IMS_USER` are deliberately left
 * out of the demo role list: `RoleRedirect` (components/layout/
 * role-redirect.tsx, untouched) sends those roles to `/ims`, which has
 * its own completely separate real `AuthProvider` (`app/ims/layout.tsx`)
 * outside the `/demo`-aware `(dashboard)` group -- out of scope for this
 * fast pass.
 *
 * `OPERATIONS`/`CUSTOMER_SUPPORT`/`MARKETING` were cut from the demo role
 * list (UI refinement pass) to keep the role switcher to exactly the six
 * roles the product wants showcased: Admin, Manager, Telecaller,
 * Shipmentor, Team Leader, Fulfillment. They're still real seeded roles
 * in `apps/api/scripts/seed.py` -- only the demo catalog drops them.
 */

export type DemoRoleCode =
  | "ADMIN"
  | "MANAGEMENT"
  | "TEAM_LEADER"
  | "TELECALLER"
  | "FULFILLMENT"
  | "SHIPMENT_STAFF"

export interface DemoRoleDef {
  code: DemoRoleCode
  /** Display label. Four of these are the user's requested names,
   * mapped onto the closest real role code (see module doc / final
   * report): Admin -> ADMIN, Manager -> MANAGEMENT, Telecaller ->
   * TELECALLER, Shipmentor -> SHIPMENT_STAFF.
   */
  label: string
  description: string
  /** "*" mirrors seed.py's ADMIN row exactly (superuser, every
   * permission) -- resolved via `is_superuser`, not a literal
   * permission list, same as the real backend/`hasPermission`.
   */
  permissions: string[] | "*"
}

export const DEMO_ROLES: DemoRoleDef[] = [
  {
    code: "ADMIN",
    label: "Admin",
    description: "Full access to every module, exactly like a real superuser.",
    permissions: "*",
  },
  {
    code: "MANAGEMENT",
    label: "Manager",
    description: "Company-wide analytics and read access across operations.",
    permissions: [
      "analytics.read",
      "orders.read",
      "customers.read",
      "shipments.read",
      "ndr.read",
      "rto.read",
      "returns.read",
      "refunds.read",
      "payments.read",
      "couriers.read",
      "integrations.read",
      "sync_jobs.read",
      "webhooks.read",
      "reconciliation.read",
      "chat.use",
    ],
  },
  {
    code: "TELECALLER",
    label: "Telecaller",
    description: "Own assigned orders, checkout leads, and call history.",
    permissions: ["calls.manage", "orders.read", "orders.confirm"],
  },
  {
    code: "SHIPMENT_STAFF",
    label: "Shipmentor",
    description: "Scoped shipment processing for orders confirmed by their Telecallers.",
    permissions: ["shipment_staff.manage"],
  },
  {
    code: "TEAM_LEADER",
    label: "Team Leader",
    description: "Supervises the Telecalling team: leads, checkouts, telecallers.",
    permissions: ["telecalling.manage"],
  },
  {
    code: "FULFILLMENT",
    label: "Fulfillment",
    description: "Org-wide shipment processing, NDR/RTO, couriers.",
    permissions: [
      "orders.read",
      "shipments.read",
      "shipments.update",
      "inventory.read",
      "ndr.read",
      "ndr.update",
      "rto.read",
      "rto.update",
      "couriers.read",
    ],
  },
]

export const DEFAULT_DEMO_ROLE: DemoRoleCode = "ADMIN"

export function getDemoRoleDef(code: DemoRoleCode): DemoRoleDef {
  return DEMO_ROLES.find((role) => role.code === code) ?? DEMO_ROLES[0]
}
