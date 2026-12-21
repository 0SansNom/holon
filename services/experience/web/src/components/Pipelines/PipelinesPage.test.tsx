import { render, screen } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import type { ReactNode } from "react";
import { describe, expect, it, vi } from "vitest";
import { PipelinesPage } from "./PipelinesPage";

const mocks = vi.hoisted(() => ({
  deletePipeline: vi.fn(),
  showError: vi.fn(),
  showSuccess: vi.fn(),
}));

vi.mock("@tanstack/react-router", () => ({
  Link: ({ children }: { children: ReactNode }) => <>{children}</>,
}));
vi.mock("../../api/hooks", () => ({
  usePipelines: () => ({
    data: [{ name: "daily_orders", steps: [], last_run: null, lag_seconds: null, schedule_interval_minutes: null, updated_at: null }],
  }),
  useDeletePipeline: () => ({ mutateAsync: mocks.deletePipeline, isPending: false }),
}));
vi.mock("../../lib/toast", () => ({ showError: mocks.showError, showSuccess: mocks.showSuccess }));
vi.mock("./PipelineEditorDialog", () => ({ PipelineEditorDialog: () => null }));

describe("PipelinesPage delete", () => {
  it("reports a failed delete", async () => {
    mocks.deletePipeline.mockRejectedValue(new Error("forbidden"));
    const user = userEvent.setup();
    const { container } = render(<PipelinesPage />);

    await user.click(container.querySelector<HTMLElement>('[data-icon="trash"]')!.closest("button")!);
    await user.click(screen.getByRole("button", { name: "Delete" }));

    await vi.waitFor(() => expect(mocks.showError).toHaveBeenCalledWith("forbidden"));
    expect(mocks.showSuccess).not.toHaveBeenCalled();
  });
});
