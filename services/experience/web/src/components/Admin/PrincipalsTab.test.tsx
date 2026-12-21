import { Suspense } from "react";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { render, screen, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { ApiError } from "../../api/client";
import { identityApi, type IdentityPrincipal } from "../../api/identity";
import { PrincipalsTab } from "./PrincipalsTab";

const me: IdentityPrincipal = {
  urn: "hl:acme:main:user:admin",
  type: "user",
  tenant_id: "acme",
  display_name: "Admin",
  on_behalf_of: null,
  country: null,
};
const group: IdentityPrincipal = { ...me, urn: "hl:acme:main:group:ops", type: "group", display_name: "Ops" };

function renderTab() {
  const client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  return render(
    <QueryClientProvider client={client}>
      <Suspense fallback={null}>
        <PrincipalsTab />
      </Suspense>
    </QueryClientProvider>,
  );
}

describe("PrincipalsTab", () => {
  beforeEach(() => {
    vi.spyOn(identityApi, "whoami").mockResolvedValue(me);
    vi.spyOn(identityApi, "listPrincipals").mockResolvedValue([me, group]);
  });
  afterEach(() => vi.restoreAllMocks());

  it("does not show a created client secret again after the dialog is closed", async () => {
    vi.spyOn(identityApi, "createPrincipal").mockResolvedValue({
      ...me,
      urn: "hl:acme:main:service_account:etl",
      type: "service_account",
      client_secret: "s3cret-value",
    } as Awaited<ReturnType<typeof identityApi.createPrincipal>>);
    const user = userEvent.setup();
    renderTab();

    await user.click(await screen.findByRole("button", { name: "Create principal" }));
    let dialog = screen.getByRole("dialog");
    await user.click(within(dialog).getByRole("button", { name: "Create" }));
    expect(await within(dialog).findByText("s3cret-value")).toBeInTheDocument();

    await user.click(within(dialog).getByRole("button", { name: "Close" }));
    await user.click(screen.getByRole("button", { name: "Create principal" }));
    dialog = await screen.findByRole("dialog");
    expect(within(dialog).queryByText("s3cret-value")).not.toBeInTheDocument();
  });

  it("shows why removing a group member failed", async () => {
    vi.spyOn(identityApi, "listGroupMembers").mockResolvedValue([
      { principal_urn: me.urn, display_name: "Admin", type: "user" },
    ] as Awaited<ReturnType<typeof identityApi.listGroupMembers>>);
    vi.spyOn(identityApi, "removeGroupMember").mockRejectedValue(new ApiError(403, { detail: "not a group admin" }));
    const user = userEvent.setup();
    renderTab();

    await user.click(await screen.findByRole("button", { name: "Members" }));
    const dialog = screen.getByRole("dialog");
    await user.click(await within(dialog).findByRole("button", { name: "Remove" }));

    expect(await within(dialog).findByText("not a group admin")).toBeInTheDocument();
  });
});
