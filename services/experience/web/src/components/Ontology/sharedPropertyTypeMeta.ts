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
  loadedFormat: PropertyFormatRule | null;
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

export function serializeFormat(meta: MetaState): PropertyFormatRule | null {
  const loaded = meta.loadedFormat;
  if (loaded && loaded.kind === meta.formatKind && !["currency", "datetime"].includes(loaded.kind)) return loaded;
  if (meta.formatKind === "currency") return { kind: "currency", currency: meta.formatCurrency || "EUR" };
  if (meta.formatKind === "numeric") return { kind: "numeric", style: "decimal" };
  if (meta.formatKind === "datetime") return { kind: "datetime", style: meta.formatDatetimeStyle };
  if (meta.formatKind === "principal") return { kind: "principal" };
  if (meta.formatKind === "resource-link") return { kind: "resource-link", resourceType: "object-type" };
  if (meta.formatKind === "badge") return { kind: "badge", colors: {} };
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
