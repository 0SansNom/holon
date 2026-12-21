import { describe, expect, it } from "vitest";
import type { PropertyFormatRule, SharedPropertyType } from "../../api/knowledge";
import { metaFromSpt, serializeFormat } from "./sharedPropertyTypeMeta";

function spt(format: PropertyFormatRule): SharedPropertyType {
  return {
    tenant_id: "acme",
    api_name: "status",
    display_name: "Status",
    value_type: "string",
    description: "",
    property_format: format,
    created_at: "2026-01-01T00:00:00Z",
  };
}

describe("serializeFormat", () => {
  it.each<PropertyFormatRule>([
    { kind: "badge", colors: { open: "success", closed: "danger" } },
    { kind: "numeric", style: "unit", unit: "kilogram", maximumFractionDigits: 1 },
    { kind: "resource-link", resourceType: "application" },
  ])("keeps the stored $kind rule when its kind is unchanged", (format) => {
    expect(serializeFormat(metaFromSpt(spt(format)))).toEqual(format);
  });

  it("builds a fresh rule when the kind changes", () => {
    const meta = { ...metaFromSpt(spt({ kind: "badge", colors: { open: "success" } })), formatKind: "numeric" as const };
    expect(serializeFormat(meta)).toEqual({ kind: "numeric", style: "decimal" });
  });

  it("applies an edited currency", () => {
    const meta = { ...metaFromSpt(spt({ kind: "currency", currency: "EUR" })), formatCurrency: "USD" };
    expect(serializeFormat(meta)).toEqual({ kind: "currency", currency: "USD" });
  });

  it("clears the format when none is selected", () => {
    const meta = { ...metaFromSpt(spt({ kind: "badge", colors: { open: "success" } })), formatKind: "" as const };
    expect(serializeFormat(meta)).toBeNull();
  });
});
