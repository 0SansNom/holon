import { fireEvent, render, screen } from "@testing-library/react";
import { describe, expect, it, vi } from "vitest";
import { PipelineScheduleInput, validatePipelineScheduleMinutes } from "./PipelineDetailPage";

describe("PipelineScheduleInput", () => {
  it("validates positive integer minutes only", () => {
    expect(validatePipelineScheduleMinutes(null)).toBeNull();
    expect(validatePipelineScheduleMinutes(15)).toBeNull();
    expect(validatePipelineScheduleMinutes(0)).toMatch(/positive whole number/);
    expect(validatePipelineScheduleMinutes(-5)).toMatch(/positive whole number/);
    expect(validatePipelineScheduleMinutes(1.5)).toMatch(/positive whole number/);
    expect(validatePipelineScheduleMinutes(Number.NaN)).toMatch(/positive whole number/);
  });

  it("initializes from scheduleMinutes and commits parsed value on blur", () => {
    const onCommit = vi.fn().mockResolvedValue(undefined);
    render(<PipelineScheduleInput scheduleMinutes={30} disabled={false} onCommit={onCommit} />);
    const input = screen.getByPlaceholderText("manual") as HTMLInputElement;
    expect(input.value).toBe("30");

    fireEvent.change(input, { target: { value: "60" } });
    fireEvent.blur(input);
    expect(onCommit).toHaveBeenCalledWith(60);

    fireEvent.change(input, { target: { value: "" } });
    fireEvent.blur(input);
    expect(onCommit).toHaveBeenCalledWith(null);
  });
});
