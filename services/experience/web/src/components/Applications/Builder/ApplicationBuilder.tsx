import { useRef, useState } from "react";
import { DndContext, type DragEndEvent } from "@dnd-kit/core";
import { arrayMove } from "@dnd-kit/sortable";
import { Button, Callout } from "@blueprintjs/core";
import type { ApplicationDefinition } from "../../../api/experience";
import type { ObjectSet, ObjectType, ActionDefinition, RelationType } from "../../../api/knowledge";
import type { ToolDefinition } from "../../../api/intelligence";
import { WidgetPalette } from "./WidgetPalette";
import { ObjectAppSection } from "./ObjectAppSection";
import { DashboardSection, type DashboardWidgetConfig } from "./DashboardSection";
import { AgentAppSection } from "./AgentAppSection";
import { type BuilderState, definitionToState, stateToDefinition } from "./builderDefinition";

export function ApplicationBuilder({
  definition,
  objectTypes,
  objectSets,
  actions,
  relationTypes,
  tools,
  onSave,
  saving,
  saveError,
}: {
  definition: ApplicationDefinition;
  objectTypes: ObjectType[];
  objectSets: ObjectSet[];
  actions: ActionDefinition[];
  relationTypes: RelationType[];
  tools: ToolDefinition[];
  onSave: (definition: ApplicationDefinition) => void;
  saving: boolean;
  saveError: string | null;
}) {
  const definitionKey = JSON.stringify(definition);
  const prevDefinitionKey = useRef(definitionKey);
  const [state, setState] = useState<BuilderState>(() => definitionToState(definition));

  if (prevDefinitionKey.current !== definitionKey) {
    prevDefinitionKey.current = definitionKey;
    setState(definitionToState(definition));
  }

  function handleDragEnd(event: DragEndEvent) {
    const { active, over } = event;
    if (!over) return;
    const draggedKind = active.data.current?.kind as "kpi" | "table" | undefined;

    if (draggedKind) {
      const widgetIds = state.dashboard.widgets.map((w) => w.id);
      if (over.id === "dashboard-canvas" || widgetIds.includes(over.id as string)) {
        const newWidget: DashboardWidgetConfig = {
          id: crypto.randomUUID(),
          component: draggedKind,
          objectType: "",
          objectSet: "",
          label: "",
        };
        setState((s) => ({ ...s, dashboard: { ...s.dashboard, enabled: true, widgets: [...s.dashboard.widgets, newWidget] } }));
      }
      return;
    }

    const widgetIds = state.dashboard.widgets.map((w) => w.id);
    if (active.id !== over.id && widgetIds.includes(active.id as string) && widgetIds.includes(over.id as string)) {
      const oldIndex = widgetIds.indexOf(active.id as string);
      const newIndex = widgetIds.indexOf(over.id as string);
      setState((s) => ({ ...s, dashboard: { ...s.dashboard, widgets: arrayMove(s.dashboard.widgets, oldIndex, newIndex) } }));
    }
  }

  return (
    <DndContext onDragEnd={handleDragEnd}>
      <p className="hl-ontology-tab-desc hl-mb-sm">
        A visual editor over the same definition the Definition tab edits as raw JSON — enable the surfaces this
        application needs, drag widgets onto the dashboard canvas, bind Object Sets for filtered views, and save.
      </p>
      {saveError && (
        <Callout intent="danger" className="hl-mb-sm">
          {saveError}
        </Callout>
      )}
      <div className="hl-flex-row hl-gap-lg hl-items-start">
        <div className="hl-builder-palette">
          <WidgetPalette />
        </div>
        <div className="hl-flex-col hl-gap-md hl-flex-1 hl-min-w-0">
          <ObjectAppSection
            value={state.objectApp}
            objectTypes={objectTypes}
            objectSets={objectSets}
            actions={actions}
            relationTypes={relationTypes}
            onChange={(objectApp) => setState((s) => ({ ...s, objectApp }))}
          />
          <DashboardSection
            value={state.dashboard}
            objectTypes={objectTypes}
            objectSets={objectSets}
            onChange={(dashboard) => setState((s) => ({ ...s, dashboard }))}
          />
          <AgentAppSection value={state.agentApp} tools={tools} onChange={(agentApp) => setState((s) => ({ ...s, agentApp }))} />
          <Button
            intent="primary"
            loading={saving}
            className="hl-self-start"
            onClick={() => onSave(stateToDefinition(state, actions, definition))}
          >
            Save draft
          </Button>
        </div>
      </div>
    </DndContext>
  );
}
