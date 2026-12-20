import { render, screen } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import type { ReactNode } from "react";
import { beforeEach, describe, expect, it, vi } from "vitest";
import { PipelineDetailPage } from "./PipelineDetailPage";

const state = vi.hoisted(() => ({
  pipeline: undefined as Record<string, unknown> | undefined,
  isPending: true,
  setSchedule: vi.fn(),
}));

vi.mock("@tanstack/react-router", () => ({
  Link: ({ children }: { children: ReactNode }) => <>{children}</>,
  useNavigate: () => vi.fn(),
  useParams: () => ({ name: "daily_orders" }),
}));

vi.mock("./PipelineEditorDialog", () => ({ PipelineEditorDialog: () => null }));

vi.mock("../../api/hooks", () => ({
  usePipeline: () => ({ data: state.pipeline, isPending: state.isPending }),
  usePipelineRuns: () => ({ data: [], isLoading: false, refetch: vi.fn() }),
  useRunPipeline: () => ({ mutateAsync: vi.fn(), isPending: false }),
  useDeletePipeline: () => ({ mutateAsync: vi.fn(), isPending: false }),
  useSetPipelineSchedule: () => ({ mutateAsync: state.setSchedule, isPending: false }),
}));

describe("PipelineDetailPage schedule", () => {
  beforeEach(() => {
    state.pipeline = undefined;
    state.isPending = true;
    state.setSchedule.mockReset().mockResolvedValue({});
  });

  it("shows the loaded schedule and does not clear it on focus/blur after a cold load", async () => {
    const user = userEvent.setup();
    const { rerender } = render(<PipelineDetailPage />);

    state.isPending = false;
    state.pipeline = {
      name: "daily_orders",
      steps: [],
      updated_at: null,
      last_run: null,
      lag_seconds: null,
      schedule_interval_minutes: 60,
    };
    rerender(<PipelineDetailPage />);

    const input = screen.getByPlaceholderText("manual");
    expect(input).toHaveValue(60);
    await user.click(input);
    await user.tab();
    expect(state.setSchedule).not.toHaveBeenCalled();

    await user.clear(input);
    await user.tab();
    expect(state.setSchedule).toHaveBeenCalledWith({ name: "daily_orders", scheduleIntervalMinutes: null });
  });
});
