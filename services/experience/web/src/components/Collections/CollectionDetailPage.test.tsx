import { render, screen, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { beforeEach, describe, expect, it, vi } from "vitest";
import { CollectionDetailPage } from "./CollectionDetailPage";

const deleteMutate = vi.fn();
const navigate = vi.fn();

vi.mock("@tanstack/react-router", () => ({
  useParams: () => ({ id: "7" }),
  useNavigate: () => navigate,
}));

vi.mock("../common/PageLayout", () => ({
  DetailPage: ({ actions, children }: { actions: React.ReactNode; children: React.ReactNode }) => (
    <div>
      {actions}
      {children}
    </div>
  ),
}));

vi.mock("../../api/hooks", () => ({
  useCollection: () => ({ data: { id: 7, name: "Finance", description: "", members: [] } }),
  useObjectTypes: () => ({ data: [] }),
  useApplications: () => ({ data: [] }),
  useToggleCollectionMember: () => ({ mutate: vi.fn(), isPending: false }),
  useDeleteCollection: () => ({ mutate: deleteMutate, isPending: false }),
}));

describe("CollectionDetailPage", () => {
  beforeEach(() => {
    deleteMutate.mockReset();
    navigate.mockReset();
  });

  it("asks for confirmation before deleting", async () => {
    const user = userEvent.setup();
    render(<CollectionDetailPage />);

    await user.click(screen.getByRole("button", { name: /Delete collection/ }));

    expect(deleteMutate).not.toHaveBeenCalled();
    const dialog = screen.getByRole("dialog");
    await user.click(within(dialog).getByRole("button", { name: "Delete" }));
    expect(deleteMutate).toHaveBeenCalledWith(7, expect.anything());
  });

  it("shows the error when the delete is refused", async () => {
    deleteMutate.mockImplementation((_id: number, opts: { onError: (err: unknown) => void }) =>
      opts.onError(new Error("collection is referenced by a project")),
    );
    const user = userEvent.setup();
    render(<CollectionDetailPage />);

    await user.click(screen.getByRole("button", { name: /Delete collection/ }));
    await user.click(within(screen.getByRole("dialog")).getByRole("button", { name: "Delete" }));

    expect(await screen.findByText("collection is referenced by a project")).toBeInTheDocument();
    expect(navigate).not.toHaveBeenCalled();
  });
});
