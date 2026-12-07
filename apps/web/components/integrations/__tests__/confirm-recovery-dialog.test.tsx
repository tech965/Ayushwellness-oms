import { beforeEach, describe, expect, it, vi } from "vitest"
import { screen } from "@testing-library/react"
import userEvent from "@testing-library/user-event"

import { renderWithProviders } from "@/test-utils/render-with-providers"
import { ConfirmRecoveryDialog } from "@/components/integrations/confirm-recovery-dialog"
import { useRecoveryExecution, useStartRecoveryExecution } from "@/services/shopify-recovery"
import { RECOVERY_CONFIRMATION_PHRASE } from "@/types/shopify-recovery"

vi.mock("@/services/shopify-recovery", async (importOriginal) => {
  const actual = await importOriginal<typeof import("@/services/shopify-recovery")>()
  return {
    ...actual,
    useStartRecoveryExecution: vi.fn(),
    useRecoveryExecution: vi.fn(),
  }
})

const mockedUseStartRecoveryExecution = vi.mocked(useStartRecoveryExecution)
const mockedUseRecoveryExecution = vi.mocked(useRecoveryExecution)

const ROWS = [
  { external_id: "order-1", order_number: "#1001" },
  { external_id: "order-2", order_number: "#1002" },
]

describe("ConfirmRecoveryDialog", () => {
  beforeEach(() => {
    mockedUseStartRecoveryExecution.mockReturnValue({
      mutateAsync: vi.fn(),
      isPending: false,
    } as unknown as ReturnType<typeof useStartRecoveryExecution>)
    mockedUseRecoveryExecution.mockReturnValue({
      data: undefined,
      isLoading: false,
    } as unknown as ReturnType<typeof useRecoveryExecution>)
  })

  it("keeps Confirm & Recover disabled until the exact confirmation phrase is typed", async () => {
    const user = userEvent.setup()
    renderWithProviders(
      <ConfirmRecoveryDialog
        scanId="scan-1"
        open
        onOpenChange={vi.fn()}
        rows={ROWS}
        onDone={vi.fn()}
      />
    )

    const confirmButton = screen.getByRole("button", { name: "Confirm & Recover" })
    expect(confirmButton).toBeDisabled()

    const input = screen.getByLabelText(new RegExp(RECOVERY_CONFIRMATION_PHRASE))
    await user.type(input, "recover missing orders") // wrong case
    expect(confirmButton).toBeDisabled()

    await user.clear(input)
    await user.type(input, RECOVERY_CONFIRMATION_PHRASE.slice(0, -1)) // one char short
    expect(confirmButton).toBeDisabled()

    await user.clear(input)
    await user.type(input, RECOVERY_CONFIRMATION_PHRASE) // exact match
    expect(confirmButton).not.toBeDisabled()
  })

  it("shows the exact ids and count about to be written", () => {
    renderWithProviders(
      <ConfirmRecoveryDialog
        scanId="scan-1"
        open
        onOpenChange={vi.fn()}
        rows={ROWS}
        onDone={vi.fn()}
      />
    )

    expect(screen.getByText(/Recover 2 missing orders\?/i)).toBeInTheDocument()
    expect(screen.getByText(/#1001/)).toBeInTheDocument()
    expect(screen.getByText(/#1002/)).toBeInTheDocument()
  })

  it("starts the execution only after the phrase matches and the button is clicked", async () => {
    const mutateAsync = vi.fn().mockResolvedValue({ id: "exec-1", status: "queued" })
    mockedUseStartRecoveryExecution.mockReturnValue({
      mutateAsync,
      isPending: false,
    } as unknown as ReturnType<typeof useStartRecoveryExecution>)
    const user = userEvent.setup()

    renderWithProviders(
      <ConfirmRecoveryDialog
        scanId="scan-1"
        open
        onOpenChange={vi.fn()}
        rows={ROWS}
        onDone={vi.fn()}
      />
    )

    const input = screen.getByLabelText(new RegExp(RECOVERY_CONFIRMATION_PHRASE))
    await user.type(input, RECOVERY_CONFIRMATION_PHRASE)
    await user.click(screen.getByRole("button", { name: "Confirm & Recover" }))

    expect(mutateAsync).toHaveBeenCalledWith({
      externalIds: ["order-1", "order-2"],
      confirmationPhrase: RECOVERY_CONFIRMATION_PHRASE,
    })
  })

  it("keeps Confirm & Recover disabled -- even with the exact phrase typed -- when coverageVerified is false, and shows the coverage_note", async () => {
    const user = userEvent.setup()
    renderWithProviders(
      <ConfirmRecoveryDialog
        scanId="scan-1"
        open
        onOpenChange={vi.fn()}
        rows={ROWS}
        onDone={vi.fn()}
        coverageVerified={false}
        coverageNote="No expected_start_date/expected_end_date was declared for this export."
      />
    )

    const input = screen.getByLabelText(new RegExp(RECOVERY_CONFIRMATION_PHRASE))
    await user.type(input, RECOVERY_CONFIRMATION_PHRASE)

    expect(screen.getByRole("button", { name: "Confirm & Recover" })).toBeDisabled()
    expect(screen.getByTestId("confirm-dialog-coverage-warning")).toHaveTextContent(
      "No expected_start_date/expected_end_date was declared for this export."
    )
  })

  it("enables Confirm & Recover once the phrase matches when coverageVerified is true (default)", async () => {
    const user = userEvent.setup()
    renderWithProviders(
      <ConfirmRecoveryDialog
        scanId="scan-1"
        open
        onOpenChange={vi.fn()}
        rows={ROWS}
        onDone={vi.fn()}
        coverageVerified={true}
      />
    )

    const input = screen.getByLabelText(new RegExp(RECOVERY_CONFIRMATION_PHRASE))
    await user.type(input, RECOVERY_CONFIRMATION_PHRASE)

    expect(screen.getByRole("button", { name: "Confirm & Recover" })).not.toBeDisabled()
    expect(screen.queryByTestId("confirm-dialog-coverage-warning")).not.toBeInTheDocument()
  })
})
