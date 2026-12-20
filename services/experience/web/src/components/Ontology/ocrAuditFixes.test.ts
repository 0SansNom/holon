import { describe, expect, it } from "vitest";
import type { ActionType } from "../../api/knowledge";
import { buildActionTypeBranchDefinition } from "./actionTypeForm";
import { serializeFormat } from "./SharedPropertyTypesTab";

describe("OCR audit fixes — ontology helpers", () => {
  it("preserves notify_webhook when building an ActionType branch definition", () => {
    const at = {
      name: "Customer.close",
      target_object_type: "Customer",
      target_interface: null,
      required_permission: "write",
      risk_level: "high",
      description: "Close account",
      parameters: [],
      edits: [],
      submission_criteria: [],
      function_side_effect: null,
      writeback_dataset: null,
      edit_function: null,
      sections: [],
      type_classes: [],
      lifecycle_status: "active",
      deprecation_reason: null,
      deprecation_deadline: null,
      replacement_urn: null,
      notify_webhook: "https://hooks.example.com/closed",
    } as unknown as ActionType;

    const def = buildActionTypeBranchDefinition(at);
    expect(def.notify_webhook).toBe("https://hooks.example.com/closed");
  });

  it("preserves non-editable property_format subfields when kind matches", () => {
    const baseMeta = {
      visibility: "normal" as const,
      renderHints: ["searchable" as const],
      typeClasses: "",
      aliases: "",
      formatCurrency: "EUR",
      formatDatetimeStyle: "datetime-short" as const,
    };

    expect(
      serializeFormat(
        { ...baseMeta, formatKind: "numeric" },
        { kind: "numeric", style: "percent", minimumFractionDigits: 2, suffix: "%" },
      ),
    ).toEqual({
      kind: "numeric",
      style: "percent",
      minimumFractionDigits: 2,
      suffix: "%",
    });

    expect(
      serializeFormat(
        { ...baseMeta, formatKind: "resource-link" },
        { kind: "resource-link", resourceType: "application" },
      ),
    ).toEqual({ kind: "resource-link", resourceType: "application" });

    expect(
      serializeFormat(
        { ...baseMeta, formatKind: "badge" },
        { kind: "badge", colors: { active: "success" } },
      ),
    ).toEqual({ kind: "badge", colors: { active: "success" } });

    expect(
      serializeFormat(
        { ...baseMeta, formatKind: "datetime", formatDatetimeStyle: "date-only" },
        { kind: "datetime", style: "datetime-short", timezone: "Europe/Paris" },
      ),
    ).toEqual({ kind: "datetime", style: "date-only", timezone: "Europe/Paris" });
  });
});
