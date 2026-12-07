import { describe, expect, it } from "vitest"

import { formatDateTime } from "@/lib/format"

describe("date and time display", () => {
  it("shows IST for a UTC instant, including across a date boundary", () => {
    expect(formatDateTime("2026-12-05T09:00:00Z")).toBe("5 Dec 2026, 2:30 PM")
    expect(formatDateTime("2026-12-31T18:45:00Z")).toBe("1 Jan 2027, 12:15 AM")
    expect(formatDateTime("2026-12-05T14:30:00+05:30")).toBe("5 Dec 2026, 2:30 PM")
  })
})
