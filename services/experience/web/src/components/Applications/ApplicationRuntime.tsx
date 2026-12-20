import type { Application } from "../../api/experience";
import { isAgentAppSurface } from "../../api/experience";
import { AgentAppView } from "./AgentAppView";
import { ObjectAppView } from "./ObjectAppView";

/**
 * The App tab's runtime. Keyed by application name: the router reuses the page when `$name`
 * changes, and an agent session or selected row must not carry over to another application.
 */
export function ApplicationRuntime({ application }: { application: Application }) {
  return application.definition.surfaces.some(isAgentAppSurface) ? (
    <AgentAppView key={application.name} application={application} />
  ) : (
    <ObjectAppView key={application.name} application={application} />
  );
}
