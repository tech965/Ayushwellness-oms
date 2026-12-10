import { afterEach, describe, expect, it, vi } from "vitest"
import { render, screen } from "@testing-library/react"
import userEvent from "@testing-library/user-event"

import { DemoModeBar } from "@/components/layout/demo-mode-bar"
import { DemoProvider } from "@/lib/demo-context"
import { DEMO_SESSION_KEY } from "@/lib/demo-fixtures"

vi.mock("next/navigation", () => ({
  useRouter: () => ({ push: vi.fn(), replace: vi.fn(), back: vi.fn() }),
}))

const DEMO_ROLE_STORAGE_KEY = "oms_demo_role"

describe("DemoModeBar", () => {
  afterEach(() => {
    window.sessionStorage.removeItem(DEMO_SESSION_KEY)
    window.sessionStorage.removeItem(DEMO_ROLE_STORAGE_KEY)
  })

  it("'Reset demo' fully exits demo mode -- clears the active flag, not just the role", async () => {
    window.sessionStorage.setItem(DEMO_SESSION_KEY, "1")
    window.sessionStorage.setItem(DEMO_ROLE_STORAGE_KEY, "MANAGEMENT")
    const user = userEvent.setup()

    render(
      <DemoProvider>
        <DemoModeBar />
      </DemoProvider>
    )

    await user.click(screen.getByTitle("Reset demo"))

    // The real bug: resetDemo() alone only touched the role key, leaving
    // the visitor permanently stuck in demo mode with no way to exit.
    expect(window.sessionStorage.getItem(DEMO_SESSION_KEY)).toBeNull()
  })
})
