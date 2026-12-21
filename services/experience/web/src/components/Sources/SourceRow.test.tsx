import { render, screen } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { beforeEach, describe, expect, it, vi } from "vitest";
import { ApiError } from "../../api/client";
import type { GenericSource } from "../../api/connectivity";
import { SourceRow } from "./SourceRow";

const hooks = vi.hoisted(() => ({ deleteSource: vi.fn() }));

vi.mock("../../api/hooks", () => ({
  useSyncDataset: () => ({ mutateAsync: vi.fn(), isPending: false }),
  useDisableSource: () => ({ mutateAsync: vi.fn(), isPending: false }),
  useEnableSource: () => ({ mutateAsync: vi.fn(), isPending: false }),
  useDeleteSource: () => ({ mutateAsync: hooks.deleteSource, isPending: false }),
}));
vi.mock("./CreateObjectTypeDialog", () => ({ CreateObjectTypeDialog: () => null }));

const source = { name: "hubspot_contacts", base_url: "https://api.example.com", status: "active" } as GenericSource;

describe("SourceRow delete", () => {
  beforeEach(() => {
    hooks.deleteSource.mockReset();
  });

  it("closes the confirmation and shows why a delete failed", async () => {
    hooks.deleteSource.mockRejectedValue(new ApiError(409, { detail: "source is referenced by an ObjectType" }));
    const user = userEvent.setup();
    const { container } = render(<SourceRow source={source} lastSync={undefined} onEdit={() => {}} />);

    await user.click(container.querySelector<HTMLElement>('[data-icon="trash"]')!.closest("button")!);
    await user.click(screen.getByRole("button", { name: "Delete" }));

    expect(hooks.deleteSource).toHaveBeenCalledWith("hubspot_contacts");
    expect(await screen.findByText("source is referenced by an ObjectType")).toBeInTheDocument();
  });
});
