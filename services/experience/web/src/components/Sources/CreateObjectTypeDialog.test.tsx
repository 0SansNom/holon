import { render, screen } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import type { ReactNode } from "react";
import { beforeEach, describe, expect, it, vi } from "vitest";
import type { IdentityPrincipal } from "../../api/identity";
import { useAuthStore } from "../../store/auth";
import { CreateObjectTypeDialog } from "./CreateObjectTypeDialog";

const hooks = vi.hoisted(() => ({
  createObjectType: vi.fn(),
  syncDataset: vi.fn(),
}));

vi.mock("../../api/hooks", () => ({
  useDatasetPreview: () => ({
    data: { columns: [{ name: "id", sample: 1 }] },
    isLoading: false,
    error: null,
  }),
  useCreateObjectType: () => ({ mutateAsync: hooks.createObjectType, isPending: false }),
  useSyncDataset: () => ({ mutateAsync: hooks.syncDataset, isPending: false }),
}));

vi.mock("@tanstack/react-router", () => ({
  Link: ({ children }: { children: ReactNode }) => <>{children}</>,
}));

const principal: IdentityPrincipal = {
  urn: "hl:globex:global:user:ada",
  type: "user",
  tenant_id: "globex",
  display_name: "Ada",
  on_behalf_of: null,
  country: null,
};

describe("CreateObjectTypeDialog", () => {
  beforeEach(() => {
    hooks.createObjectType.mockReset().mockResolvedValue({});
    hooks.syncDataset.mockReset().mockResolvedValue({});
    useAuthStore.setState({ session: { principal } });
  });

  it("builds the dataset URN from the signed-in principal's tenant", async () => {
    const user = userEvent.setup();
    render(<CreateObjectTypeDialog datasetName="orders" onClose={() => {}} />);

    await user.click(screen.getByRole("button", { name: "Create" }));

    expect(hooks.createObjectType).toHaveBeenCalledWith(
      expect.objectContaining({ source_dataset_urn: "hl:globex:main:dataset:orders" }),
    );
    expect(await screen.findByText(/is browsable now/)).toBeInTheDocument();
  });

  it("reports a failed first sync without claiming the creation failed", async () => {
    hooks.syncDataset.mockRejectedValueOnce(new Error("boom")).mockResolvedValueOnce({});
    const user = userEvent.setup();
    render(<CreateObjectTypeDialog datasetName="orders" onClose={() => {}} />);

    await user.click(screen.getByRole("button", { name: "Create" }));

    expect(await screen.findByText(/its first sync failed/)).toBeInTheDocument();
    expect(screen.queryByText("Couldn't create")).not.toBeInTheDocument();

    await user.click(screen.getByRole("button", { name: "Sync now" }));
    expect(hooks.syncDataset).toHaveBeenCalledTimes(2);
    expect(await screen.findByText(/is browsable now/)).toBeInTheDocument();
    expect(hooks.createObjectType).toHaveBeenCalledOnce();
  });

  it("does not create anything without a session", async () => {
    useAuthStore.setState({ session: null });
    const user = userEvent.setup();
    render(<CreateObjectTypeDialog datasetName="orders" onClose={() => {}} />);

    await user.click(screen.getByRole("button", { name: "Create" }));

    expect(hooks.createObjectType).not.toHaveBeenCalled();
    expect(screen.getByText(/Sign in again/)).toBeInTheDocument();
  });
});
