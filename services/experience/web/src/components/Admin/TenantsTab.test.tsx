import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { render, screen } from "@testing-library/react";
import { afterEach, describe, expect, it, vi } from "vitest";
import { ApiError } from "../../api/client";
import { identityApi } from "../../api/identity";
import { TenantsTab } from "./TenantsTab";

function renderTab() {
  const client = new QueryClient({ defaultOptions: { queries: { retryDelay: 0 } } });
  return render(
    <QueryClientProvider client={client}>
      <TenantsTab />
    </QueryClientProvider>,
  );
}

describe("TenantsTab", () => {
  afterEach(() => vi.restoreAllMocks());

  it("explains the restriction instead of crashing when the caller is not bootstrap admin", async () => {
    const list = vi.spyOn(identityApi, "listTenants").mockRejectedValue(new ApiError(403, { detail: "forbidden" }));

    renderTab();

    expect(await screen.findByText(/Only the bootstrap workspace administrator/)).toBeInTheDocument();
    expect(screen.queryByRole("button", { name: /Create tenant/ })).not.toBeInTheDocument();
    expect(list).toHaveBeenCalledOnce();
  });

  it("lists tenants for the bootstrap admin", async () => {
    vi.spyOn(identityApi, "listTenants").mockResolvedValue([
      { tenant_id: "filiale-a", display_name: "Filiale A", status: "active" },
    ] as Awaited<ReturnType<typeof identityApi.listTenants>>);

    renderTab();

    expect(await screen.findByText("Filiale A")).toBeInTheDocument();
    expect(screen.getByRole("button", { name: /Create tenant/ })).toBeInTheDocument();
  });
});
