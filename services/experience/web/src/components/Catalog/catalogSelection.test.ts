import { describe, expect, it } from "vitest";
import { resolveCatalogSelection } from "./catalogSelection";

const datasets = [
  { urn: "hl:acme:main:dataset:orders", display_name: "orders" },
  { urn: "hl:acme:main:dataset:customers", display_name: "customers" },
];

describe("resolveCatalogSelection", () => {
  it("starts on the ?dataset= preselection", () => {
    expect(resolveCatalogSelection(datasets, "customers", null)).toBe("hl:acme:main:dataset:customers");
  });

  it("lets a clicked row override the preselection", () => {
    expect(resolveCatalogSelection(datasets, "customers", "hl:acme:main:dataset:orders")).toBe(
      "hl:acme:main:dataset:orders",
    );
  });

  it("falls back to the first dataset", () => {
    expect(resolveCatalogSelection(datasets, undefined, null)).toBe("hl:acme:main:dataset:orders");
    expect(resolveCatalogSelection(datasets, "unknown", "hl:acme:main:dataset:gone")).toBe("hl:acme:main:dataset:orders");
    expect(resolveCatalogSelection([], "customers", null)).toBeNull();
  });
});
