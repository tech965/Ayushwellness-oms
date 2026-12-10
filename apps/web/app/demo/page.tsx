"use client"

import { useRouter } from "next/navigation"
import {
  CheckCircle2,
  ChevronRight,
  Lock,
  PackageSearch,
  ShieldCheck,
  ShieldOff,
  Sparkles,
  Truck,
  UsersRound,
  Wallet,
} from "lucide-react"

import { Button } from "@/components/ui/button"
import { Card, CardContent } from "@/components/ui/card"
import { useDemoMode } from "@/lib/demo-context"
import { DEFAULT_DEMO_ROLE, DEMO_ROLES } from "@/lib/demo-roles"

/**
 * Public, unauthenticated Demo Mode landing page. No login/OTP/
 * registration step: "Start Exploring Demo" / "Start Demo" below call
 * `startDemo()` (lib/demo-context.tsx), which only sets a sessionStorage
 * flag + the selected role, then navigates straight into the real
 * `/dashboard` route -- which doubles as the demo experience once that
 * flag is set (see `app/(dashboard)/layout.tsx`). No request of any
 * kind is made here.
 */

const FEATURES = [
  {
    icon: PackageSearch,
    title: "Order Management",
    bullets: [
      "Create, track and update orders end-to-end",
      "Unified view across COD and prepaid orders",
      "Fast search, filters and bulk actions",
    ],
  },
  {
    icon: Wallet,
    title: "Payments & Reconciliation",
    bullets: [
      "COD collection and prepaid payment tracking",
      "Cashfree settlement reconciliation",
      "Clear visibility into payment mismatches",
    ],
  },
  {
    icon: Truck,
    title: "Shipping & Returns",
    bullets: [
      "Shipment creation, tracking and NDR handling",
      "Returns and RTO workflows in one place",
      "Courier performance at a glance",
    ],
  },
  {
    icon: UsersRound,
    title: "Role-Based Access",
    bullets: [
      "Every role sees exactly what they need",
      "Admin, Manager, Telecaller and more",
      "Switch roles instantly to compare views",
    ],
  },
]

const ASSURANCES = [
  { icon: ShieldCheck, text: "100% fictional sample data." },
  { icon: Lock, text: "No production data access." },
  { icon: ShieldOff, text: "No real payments, shipments or messages." },
]

export default function DemoLandingPage() {
  const router = useRouter()
  const { startDemo } = useDemoMode()

  function handleStart() {
    startDemo(DEFAULT_DEMO_ROLE)
    router.push("/dashboard")
  }

  return (
    <div className="bg-background min-h-dvh overflow-x-hidden">
      {/* Header */}
      <header className="border-border flex items-center justify-between gap-3 border-b px-4 py-4 sm:px-6 lg:px-8">
        <div className="flex min-w-0 items-center gap-2">
          <div className="bg-primary text-primary-foreground flex size-8 shrink-0 items-center justify-center rounded-lg">
            <Sparkles className="size-4" />
          </div>
          <span className="truncate text-sm font-semibold sm:text-base">
            AyushWellness OMS
          </span>
        </div>
        <div className="flex shrink-0 items-center gap-2">
          <span className="border-amber-500 bg-amber-500/10 text-amber-700 dark:text-amber-400 inline-flex h-5 items-center gap-1 rounded-full border px-2 text-xs font-medium">
            DEMO MODE
          </span>
          <span className="text-muted-foreground hidden text-xs sm:inline">
            Interactive Product Tour
          </span>
        </div>
      </header>

      {/* Hero */}
      <section className="from-primary/10 via-background to-background relative bg-gradient-to-b px-4 py-16 sm:px-6 sm:py-20 lg:px-8 lg:py-28">
        <div
          className="animate-in fade-in slide-in-from-bottom-4 mx-auto flex max-w-3xl flex-col items-center gap-5 text-center duration-700 motion-reduce:animate-none"
        >
          <h1 className="text-3xl font-semibold tracking-tight sm:text-4xl lg:text-5xl">
            Explore AyushWellness OMS
          </h1>
          <p className="text-foreground/80 text-lg font-medium sm:text-xl">
            Your complete Order Management System, experienced live.
          </p>
          <p className="text-muted-foreground max-w-2xl text-sm sm:text-base">
            Explore how AyushWellness OMS manages orders, customers, COD and prepaid
            payments, shipments, returns, RTO and reconciliation — all through one
            platform.
          </p>
          <Button size="lg" className="mt-2 px-8" onClick={handleStart}>
            Start Exploring Demo
            <ChevronRight className="size-4" />
          </Button>
        </div>
      </section>

      {/* Feature preview cards */}
      <section className="mx-auto max-w-6xl px-4 py-14 sm:px-6 sm:py-16 lg:px-8">
        <div className="grid grid-cols-1 gap-4 sm:grid-cols-2 lg:grid-cols-4">
          {FEATURES.map(({ icon: Icon, title, bullets }, i) => (
            <Card
              key={title}
              style={{ animationDelay: `${i * 75}ms` }}
              className="animate-in fade-in slide-in-from-bottom-2 border-border fill-mode-both duration-700 motion-reduce:animate-none"
            >
              <CardContent className="flex flex-col gap-3 pt-6">
                <div className="bg-primary/10 text-primary flex size-9 items-center justify-center rounded-lg">
                  <Icon className="size-5" />
                </div>
                <h3 className="text-sm font-semibold">{title}</h3>
                <ul className="text-muted-foreground flex flex-col gap-1.5 text-xs">
                  {bullets.map((b) => (
                    <li key={b} className="flex items-start gap-1.5">
                      <CheckCircle2 className="text-primary mt-0.5 size-3.5 shrink-0" />
                      <span>{b}</span>
                    </li>
                  ))}
                </ul>
              </CardContent>
            </Card>
          ))}
        </div>
      </section>

      {/* Role preview */}
      <section className="bg-muted/30 px-4 py-14 sm:px-6 sm:py-16 lg:px-8">
        <div className="mx-auto max-w-6xl">
          <h2 className="text-center text-2xl font-semibold tracking-tight sm:text-3xl">
            Explore OMS from different roles
          </h2>
          <p className="text-muted-foreground mx-auto mt-3 max-w-2xl text-center text-sm sm:text-base">
            Switch between roles instantly inside the demo. No separate accounts or
            login required.
          </p>
          <div className="mt-8 grid grid-cols-2 gap-3 sm:grid-cols-3 lg:grid-cols-6">
            {DEMO_ROLES.map((r, i) => (
              <Card
                key={r.code}
                style={{ animationDelay: `${i * 60}ms` }}
                className="animate-in fade-in zoom-in-95 border-border fill-mode-both text-center duration-500 motion-reduce:animate-none"
              >
                <CardContent className="flex flex-col items-center gap-1.5 px-2 pt-5 pb-4">
                  <span className="text-sm font-semibold">{r.label}</span>
                  <span className="text-muted-foreground text-[0.7rem] leading-snug">
                    {r.description}
                  </span>
                </CardContent>
              </Card>
            ))}
          </div>
        </div>
      </section>

      {/* Safety / privacy */}
      <section className="mx-auto max-w-6xl px-4 py-14 sm:px-6 sm:py-16 lg:px-8">
        <Card className="border-border">
          <CardContent className="grid grid-cols-1 gap-6 pt-6 sm:grid-cols-3">
            {ASSURANCES.map(({ icon: Icon, text }) => (
              <div key={text} className="flex flex-col items-center gap-2 text-center">
                <div className="bg-success/10 text-success flex size-10 items-center justify-center rounded-full">
                  <Icon className="size-5" />
                </div>
                <p className="text-sm font-medium">{text}</p>
              </div>
            ))}
          </CardContent>
        </Card>
      </section>

      {/* Final CTA + footer */}
      <section className="from-primary/10 via-background to-background bg-gradient-to-b px-4 py-16 text-center sm:px-6 sm:py-20 lg:px-8">
        <h2 className="text-2xl font-semibold tracking-tight sm:text-3xl">
          Ready to explore AyushWellness OMS?
        </h2>
        <Button size="lg" className="mt-6 px-8" onClick={handleStart}>
          Start Demo
          <ChevronRight className="size-4" />
        </Button>
      </section>

      <footer className="border-border text-muted-foreground border-t px-4 py-6 text-center text-xs sm:px-6">
        © AyushWellness OMS – Interactive Demo
      </footer>
    </div>
  )
}
