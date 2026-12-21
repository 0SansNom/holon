import { render } from "@testing-library/react";
import { useState } from "react";
import { describe, expect, it, vi } from "vitest";
import type { Application } from "../../api/experience";
import { ApplicationRuntime } from "./ApplicationRuntime";

const mounts: string[] = [];

vi.mock("./AgentAppView", () => ({
  AgentAppView: ({ application }: { application: Application }) => {
    const [mountedFor] = useState(() => {
      mounts.push(application.name);
      return application.name;
    });
    return <p>session of {mountedFor}</p>;
  },
}));
vi.mock("./ObjectAppView", () => ({ ObjectAppView: () => null }));

function agentApp(name: string): Application {
  return {
    id: 1,
    tenant_id: "acme",
    urn: `hl:acme:main:application:${name}`,
    name,
    version: 1,
    definition: { surfaces: [{ type: "agentApp", systemPrompt: "Help" }], bindings: [], actionRefs: [] },
    dependencies: { objectTypes: [], actions: [] },
    status: "promoted",
    created_at: "2026-01-01T00:00:00Z",
    promoted_at: null,
    project_urn: null,
  };
}

describe("ApplicationRuntime", () => {
  it("starts a fresh agent view when the application changes", () => {
    const { rerender, getByText } = render(<ApplicationRuntime application={agentApp("support")} />);
    rerender(<ApplicationRuntime application={agentApp("billing")} />);

    expect(mounts).toEqual(["support", "billing"]);
    expect(getByText("session of billing")).toBeInTheDocument();
  });
});
