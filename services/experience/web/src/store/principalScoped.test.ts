import { beforeEach, describe, expect, it } from "vitest";
import { useAuthStore } from "./auth";
import { useObjectExplorerFavoritesStore } from "./objectExplorerFavorites";
import { principalScopedKey } from "./principalScoped";
import type { IdentityPrincipal } from "../api/identity";

function signIn(urn: string) {
  useAuthStore.getState().setSession({ principal: { urn, display_name: urn } as IdentityPrincipal });
}

describe("principal-scoped preferences", () => {
  beforeEach(() => {
    useAuthStore.getState().clear();
    localStorage.clear();
    useObjectExplorerFavoritesStore.setState({ objectTypes: [] });
  });

  it("does not show one user's favorites to the next user of the browser", () => {
    signIn("hl:acme:global:user:alice");
    useObjectExplorerFavoritesStore.getState().toggleObjectType("Customer");
    expect(localStorage.getItem(principalScopedKey("hl-oe-favorites", "hl:acme:global:user:alice"))).toContain(
      "Customer",
    );

    useAuthStore.getState().clear();
    signIn("hl:acme:global:user:bob");
    expect(useObjectExplorerFavoritesStore.getState().objectTypes).toEqual([]);
    expect(localStorage.getItem("hl-oe-favorites")).toBeNull();
  });

  it("restores a user's own favorites when they sign in again", async () => {
    signIn("hl:acme:global:user:alice");
    useObjectExplorerFavoritesStore.getState().toggleObjectType("Order");
    signIn("hl:acme:global:user:bob");
    expect(useObjectExplorerFavoritesStore.getState().objectTypes).toEqual([]);

    signIn("hl:acme:global:user:alice");
    await Promise.resolve();
    expect(useObjectExplorerFavoritesStore.getState().objectTypes).toEqual(["Order"]);
  });
});
