import type { PropertyFormatRule, PropertyRenderHint, SharedPropertyType } from "../../api/knowledge";
import { parseAliasesInput, parseTypeClassesInput } from "./propertyEditorUtils";

export const FORMAT_KINDS = ["", "currency", "numeric", "datetime", "principal", "resource-link", "badge"] as const;

export type MetaState = {
  visibility: "prominent" | "normal" | "hidden";
  renderHints: PropertyRenderHint[];
  typeClasses: string;
  aliases: string;
  formatKind: (typeof FORMAT_KINDS)[number];
  formatCurrency: string;
  formatDatetimeStyle: Extract<PropertyFormatRule, { kind: "datetime" }>["style"];
  // The form only edits a format's kind (plus currency / datetime style);
  // the stored rule keeps the rest (units, badge colors, link target).
  loadedFormat?: PropertyFormatRule | null;
};

export const DEFAULT_META: MetaState = {
  visibility: "normal",
  renderHints: ["searchable"],
  typeClasses: "",
  aliases: "",
  formatKind: "",
  formatCurrency: "EUR",
  formatDatetimeStyle: "datetime-short",
  loadedFormat: null,
};

export function metaFromSpt(spt: SharedPropertyType): MetaState {
  const format = spt.property_format;
  return {
    visibility: spt.visibility ?? "normal",
    renderHints: spt.render_hints ? [...spt.render_hints] : ["searchable"],
    typeClasses: (spt.type_classes ?? []).join(", "),
    aliases: (spt.aliases ?? []).join(", "),
    formatKind: format?.kind ?? "",
    formatCurrency: format?.kind === "currency" ? format.currency : "EUR",
    formatDatetimeStyle: format?.kind === "datetime" ? format.style : "datetime-short",
    loadedFormat: format ?? null,
  };
}

export function serializeFormat(
  meta: MetaState,
  existingFormat?: PropertyFormatRule | null,
): PropertyFormatRule | null {
  const loaded = existingFormat ?? meta.loadedFormat ?? null;
  if (meta.formatKind === "currency") {
    const currency = meta.formatCurrency || "EUR";
    if (loaded?.kind === "currency") {
      return { ...loaded, kind: "currency", currency };
    }
    return { kind: "currency", currency };
  }
  if (meta.formatKind === "numeric") {
    if (loaded?.kind === "numeric") return loaded;
    return { kind: "numeric", style: "decimal" };
  }
  if (meta.formatKind === "datetime") {
    if (loaded?.kind === "datetime") {
      return { ...loaded, kind: "datetime", style: meta.formatDatetimeStyle };
    }
    return { kind: "datetime", style: meta.formatDatetimeStyle };
  }
  if (meta.formatKind === "principal") return { kind: "principal" };
  if (meta.formatKind === "resource-link") {
    if (loaded?.kind === "resource-link") return loaded;
    return { kind: "resource-link", resourceType: "object-type" };
  }
  if (meta.formatKind === "badge") {
    if (loaded?.kind === "badge") return loaded;
    return { kind: "badge", colors: {} };
  }
  return null;
}

export function metaPayload(meta: MetaState) {
  const format = serializeFormat(meta);
  return {
    visibility: meta.visibility,
    render_hints: meta.renderHints,
    type_classes: parseTypeClassesInput(meta.typeClasses),
    aliases: parseAliasesInput(meta.aliases),
    property_format: format ?? undefined,
  };
}
