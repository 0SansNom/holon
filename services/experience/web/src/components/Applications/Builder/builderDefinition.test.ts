import { describe, expect, it } from "vitest";
import type { ApplicationDefinition } from "../../../api/experience";
import type { ActionDefinition } from "../../../api/knowledge";
import { definitionToState, stateToDefinition } from "./builderDefinition";

const actions = [
  { name: "Customer.archive", target_object_type: "Customer", risk_level: "low" },
  { name: "Customer.merge", target_object_type: "Customer", risk_level: "high" },
] as ActionDefinition[];

const definition: ApplicationDefinition = {
  surfaces: [
    { type: "form", action: "Ticket.close", fields: [] },
    { type: "objectApp", objectType: "Customer", route: "/apps/crm" },
    {
      type: "dashboard",
      route: "/apps/crm/dashboard",
      widgets: [
        { component: "kpi", objectType: "Customer", label: "Customers" },
        { component: "myPluginChart", label: "Revenue", props: { period: "q" } },
      ],
    },
  ],
  bindings: [
    { component: "table", objectType: "Customer" },
    { component: "detail", objectType: "Customer" },
    { component: "detail", objectType: "Ticket" },
  ],
  actionRefs: [
    { action: "Ticket.close", riskClass: "low" },
    { action: "Customer.archive", riskClass: "low" },
  ],
};

describe("Builder definition round-trip", () => {
  it("keeps surfaces, actionRefs and bindings the Builder does not own", () => {
    const state = definitionToState(definition);
    state.objectApp = { ...state.objectApp, actions: [...state.objectApp.actions, "Customer.merge"] };

    const saved = stateToDefinition(state, actions, definition);

    expect(saved.surfaces[0]).toEqual({ type: "form", action: "Ticket.close", fields: [] });
    expect(saved.actionRefs).toEqual([
      { action: "Ticket.close", riskClass: "low" },
      { action: "Customer.archive", riskClass: "low" },
      { action: "Customer.merge", riskClass: "high" },
    ]);
    expect(saved.bindings).toContainEqual({ component: "detail", objectType: "Ticket" });
    expect(saved.bindings.filter((b) => (b as { objectType?: string }).objectType === "Customer")).toHaveLength(2);
  });

  it("drops only the objectApp's own actionRefs and bindings when it is disabled", () => {
    const state = definitionToState(definition);
    state.objectApp = { ...state.objectApp, enabled: false };

    const saved = stateToDefinition(state, actions, definition);

    expect(saved.surfaces.some((s) => s.type === "objectApp")).toBe(false);
    expect(saved.actionRefs).toEqual([{ action: "Ticket.close", riskClass: "low" }]);
    expect(saved.bindings).toEqual([{ component: "detail", objectType: "Ticket" }]);
  });

  it("keeps plugin dashboard widgets and their extra fields", () => {
    const saved = stateToDefinition(definitionToState(definition), actions, definition);
    const dashboard = saved.surfaces.find((s) => s.type === "dashboard") as { widgets: unknown[] };

    expect(dashboard.widgets).toEqual([
      { component: "kpi", objectType: "Customer", label: "Customers" },
      { component: "myPluginChart", label: "Revenue", props: { period: "q" } },
    ]);
  });

  it("is a no-op for an untouched definition", () => {
    const saved = stateToDefinition(definitionToState(definition), actions, definition);
    expect(saved.surfaces).toEqual(definition.surfaces);
    expect(saved.actionRefs).toEqual(definition.actionRefs);
    expect(saved.bindings).toHaveLength(definition.bindings.length);
    expect(saved.bindings).toEqual(expect.arrayContaining(definition.bindings));
  });

  it("re-targets owned actionRefs when the objectApp type changes", () => {
    const state = definitionToState(definition);
    state.objectApp = { ...state.objectApp, objectType: "Ticket", actions: ["Ticket.close"] };

    const saved = stateToDefinition(state, actions, definition);

    expect(saved.actionRefs.map((a) => a.action)).toEqual(["Ticket.close"]);
    expect(saved.bindings).toEqual([
      { component: "table", objectType: "Ticket" },
      { component: "detail", objectType: "Ticket" },
    ]);
  });
});
