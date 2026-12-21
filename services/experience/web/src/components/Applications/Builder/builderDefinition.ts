import type { ApplicationDefinition, ApplicationSurface } from "../../../api/experience";
import { isAgentAppSurface, isDashboardSurface, isObjectAppSurface } from "../../../api/experience";
import type { ActionDefinition } from "../../../api/knowledge";
import type { ObjectAppValue } from "./ObjectAppSection";
import type { DashboardValue } from "./DashboardSection";
import type { AgentAppValue } from "./AgentAppSection";

export interface BuilderState {
  objectApp: ObjectAppValue;
  dashboard: DashboardValue;
  agentApp: AgentAppValue;
}

export const DEFAULT_STATE: BuilderState = {
  objectApp: { enabled: false, objectType: "", objectSet: "", route: "", actions: [], links: [] },
  dashboard: { enabled: false, route: "", widgets: [] },
  agentApp: {
    enabled: false,
    route: "",
    systemPrompt: "",
    tools: [],
    maxIterations: 10,
    maxToolCalls: 25,
    maxTokens: 50_000,
  },
};

const BUILT_IN_WIDGETS = new Set(["kpi", "table"]);

export function isBuiltInWidget(component: string): boolean {
  return BUILT_IN_WIDGETS.has(component);
}

function actionObjectType(action: string): string {
  return action.split(".", 2)[0];
}

export function definitionToState(definition: ApplicationDefinition): BuilderState {
  const surfaces = definition.surfaces ?? [];
  const objectAppSurface = surfaces.find(isObjectAppSurface);
  const dashboardSurface = surfaces.find(isDashboardSurface);
  const agentAppSurface = surfaces.find(isAgentAppSurface);

  const objectAppActions = objectAppSurface
    ? (definition.actionRefs ?? []).map((a) => a.action).filter((name) => actionObjectType(name) === objectAppSurface.objectType)
    : [];

  return {
    objectApp: objectAppSurface
      ? {
          enabled: true,
          objectType: objectAppSurface.objectType ?? "",
          objectSet: objectAppSurface.objectSet ?? "",
          route: objectAppSurface.route ?? "",
          actions: objectAppActions,
          links: objectAppSurface.links ?? [],
        }
      : DEFAULT_STATE.objectApp,
    dashboard: dashboardSurface
      ? {
          enabled: true,
          route: dashboardSurface.route ?? "",
          widgets: (dashboardSurface.widgets ?? []).map((w) => ({
            id: crypto.randomUUID(),
            component: w.component,
            objectType: w.objectType ?? "",
            objectSet: w.objectSet ?? "",
            label: w.label ?? "",
            original: w,
          })),
        }
      : DEFAULT_STATE.dashboard,
    agentApp: agentAppSurface
      ? {
          enabled: true,
          route: agentAppSurface.route ?? "",
          systemPrompt: agentAppSurface.systemPrompt ?? "",
          tools: agentAppSurface.tools ?? [],
          maxIterations: agentAppSurface.budget?.max_iterations ?? DEFAULT_STATE.agentApp.maxIterations,
          maxToolCalls: agentAppSurface.budget?.max_tool_calls ?? DEFAULT_STATE.agentApp.maxToolCalls,
          maxTokens: agentAppSurface.budget?.max_tokens ?? DEFAULT_STATE.agentApp.maxTokens,
        }
      : DEFAULT_STATE.agentApp,
  };
}

function withoutKeys(source: object | undefined, keys: string[]): Record<string, unknown> {
  const out: Record<string, unknown> = { ...source };
  for (const key of keys) delete out[key];
  return out;
}

function buildObjectAppSurface(state: BuilderState, existing: ApplicationSurface | undefined): ApplicationSurface | null {
  const { objectApp } = state;
  if (!objectApp.enabled || !objectApp.objectType) return null;
  return {
    ...withoutKeys(existing, ["objectSet", "links"]),
    type: "objectApp",
    objectType: objectApp.objectType,
    ...(objectApp.objectSet ? { objectSet: objectApp.objectSet } : {}),
    ...(objectApp.links.length > 0 ? { links: objectApp.links } : {}),
    route: objectApp.route || "/apps/app",
  };
}

function buildDashboardSurface(state: BuilderState, existing: ApplicationSurface | undefined): ApplicationSurface | null {
  const { dashboard } = state;
  if (!dashboard.enabled) return null;
  return {
    ...existing,
    type: "dashboard",
    route: dashboard.route || "/apps/app/dashboard",
    widgets: dashboard.widgets
      // Plugin widgets may legitimately have no objectType; built-in ones need one to render.
      .filter((w) => w.objectType || !isBuiltInWidget(w.component))
      .map((w) => ({
        ...withoutKeys(w.original, ["objectSet", "objectType"]),
        component: w.component,
        ...(w.objectType ? { objectType: w.objectType } : {}),
        ...(w.objectSet ? { objectSet: w.objectSet } : {}),
        label: w.label || w.objectSet || w.objectType || w.component,
      })),
  };
}

function buildAgentAppSurface(state: BuilderState, existing: ApplicationSurface | undefined): ApplicationSurface | null {
  const { agentApp } = state;
  if (!agentApp.enabled) return null;
  return {
    ...existing,
    type: "agentApp",
    route: agentApp.route || "/apps/app/agent",
    tools: agentApp.tools,
    systemPrompt: agentApp.systemPrompt,
    budget: {
      max_iterations: agentApp.maxIterations,
      max_tool_calls: agentApp.maxToolCalls,
      max_tokens: agentApp.maxTokens,
    },
  };
}

/**
 * Writes the Builder state back into `existing`, replacing only what the Builder owns: the first
 * objectApp / dashboard / agentApp surface, plus the actionRefs and table/detail bindings of the
 * objectApp's type. Everything else (other surfaces, actionRefs, bindings) is kept as-is.
 */
export function stateToDefinition(
  state: BuilderState,
  actions: ActionDefinition[],
  existing: ApplicationDefinition,
): ApplicationDefinition {
  const existingSurfaces = existing.surfaces ?? [];
  const previousObjectApp = existingSurfaces.find(isObjectAppSurface);
  const builders: Array<[(s: ApplicationSurface) => boolean, typeof buildObjectAppSurface]> = [
    [isObjectAppSurface, buildObjectAppSurface],
    [isDashboardSurface, buildDashboardSurface],
    [isAgentAppSurface, buildAgentAppSurface],
  ];

  const surfaces: ApplicationSurface[] = [];
  const handled = new Set<number>();
  for (const surface of existingSurfaces) {
    const index = builders.findIndex(([matches]) => matches(surface));
    if (index === -1 || handled.has(index)) {
      surfaces.push(surface);
      continue;
    }
    handled.add(index);
    const rebuilt = builders[index][1](state, surface);
    if (rebuilt) surfaces.push(rebuilt);
  }
  builders.forEach(([, build], index) => {
    if (handled.has(index)) return;
    const built = build(state, undefined);
    if (built) surfaces.push(built);
  });

  const ownedType = previousObjectApp?.objectType;
  const objectAppActive = state.objectApp.enabled && !!state.objectApp.objectType;
  const builderActions = objectAppActive ? state.objectApp.actions : [];

  const actionRefs: ApplicationDefinition["actionRefs"] = (existing.actionRefs ?? []).filter(
    (ref) => (ownedType === undefined || actionObjectType(ref.action) !== ownedType) && !builderActions.includes(ref.action),
  );
  for (const actionName of builderActions) {
    const riskLevel = actions.find((a) => a.name === actionName)?.risk_level ?? "low";
    actionRefs.push({ action: actionName, riskClass: riskLevel });
  }

  const isOwnedBinding = (b: Record<string, unknown>, type: string | undefined) =>
    type !== undefined && (b.component === "table" || b.component === "detail") && b.objectType === type;
  const bindings: ApplicationDefinition["bindings"] = (existing.bindings ?? []).filter(
    (b) => !isOwnedBinding(b as Record<string, unknown>, ownedType) && !(objectAppActive && isOwnedBinding(b as Record<string, unknown>, state.objectApp.objectType)),
  );
  if (objectAppActive) {
    bindings.push(
      { component: "table", objectType: state.objectApp.objectType },
      { component: "detail", objectType: state.objectApp.objectType },
    );
  }

  return { ...existing, surfaces, bindings, actionRefs };
}
