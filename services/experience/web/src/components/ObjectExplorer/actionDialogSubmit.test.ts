import { describe, expect, it, vi } from "vitest";
import { submitActionDialog } from "./actionDialogSubmit";

describe("submitActionDialog", () => {
  it("closes the dialog after a successful submit", async () => {
    const close = vi.fn();
    const showError = vi.fn();
    await submitActionDialog(async () => {}, { close, showError });
    expect(close).toHaveBeenCalledOnce();
    expect(showError).not.toHaveBeenCalled();
  });

  it("keeps the dialog open and shows the error when the submit fails", async () => {
    const close = vi.fn();
    const showError = vi.fn();
    await submitActionDialog(
      async () => {
        throw new Error("Submission criteria failed: amount must be positive");
      },
      { close, showError },
    );
    expect(close).not.toHaveBeenCalled();
    expect(showError).toHaveBeenCalledWith("Submission criteria failed: amount must be positive");
  });
});
