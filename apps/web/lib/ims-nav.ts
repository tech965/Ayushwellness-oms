import type { LucideIcon } from "lucide-react"
import {
  ArrowLeftRight,
  BarChart3,
  History,
  LayoutDashboard,
  Tags,
  Warehouse,
  PackageSearch,
} from "lucide-react"

export interface ImsNavItem {
  label: string
  href: string
  icon: LucideIcon
  permission?: string
}

// Only these seven entries are shown in the sidebar. Every other IMS page
// (Products, SKUs, Stock Returns, Packaging Inventory, Stock Adjustments,
// Stock Delivered, Shipment Stock, Reports, Settings) still exists -- its API, DB tables and page are
// untouched, it is just no longer linked from here.
export const imsNav: ImsNavItem[] = [
  { label: "Dashboard", href: "/ims", icon: LayoutDashboard },
  { label: "Categories", href: "/ims/categories", icon: Tags },
  { label: "Warehouses", href: "/ims/warehouses", icon: Warehouse },
  { label: "Stock Overview", href: "/ims/stock", icon: PackageSearch },
  { label: "Stock Transfers", href: "/ims/transfers", icon: ArrowLeftRight, permission: "ims.read" },
  { label: "Delivered & RTO Products", href: "/ims/delivery-report", icon: BarChart3, permission: "ims.read" },
  { label: "Inventory History", href: "/ims/history", icon: History },
]

