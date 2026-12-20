import { describe, expect, it } from "vitest";
import type { ActionType } from "../../api/knowledge";
import {
  actionTypeBranchDefinition,
  DEFAULT_ACTION_TYPE_FORM,
  isActionTypeCreateValid,
  parseActionTypeJsonFields,
} from "./actionTypeForm";

describe("parseActionTypeJsonFields", () => {
  it("parses valid JSON fields", () => {
    const result = parseActionTypeJsonFields(DEFAULT_ACTION_TYPE_FORM);
    expect(result.ok).toBe(true);
    if (result.ok) {
      expect(result.parameters).toEqual([]);
      expect(result.edits).toEqual(JSON.parse(DEFAULT_ACTION_TYPE_FORM.editsJson));
    }
  });

  it("rejects invalid JSON", () => {
    const result = parseActionTypeJsonFields({ ...DEFAULT_ACTION_TYPE_FORM, parametersJson: "{" });
    expect(result.ok).toBe(false);
  });
});

describe("isActionTypeCreateValid", () => {
  it("requires target, local name, description, and function name when needed", () => {
    expect(isActionTypeCreateValid(DEFAULT_ACTION_TYPE_FORM)).toBe(false);
    expect(
      isActionTypeCreateValid({
        ...DEFAULT_ACTION_TYPE_FORM,
        localName: "setPriority",
        description: "Sets priority",
        targetObjectType: "Ticket",
      }),
    ).toBe(true);
  });
});

describe("actionTypeBranchDefinition", () => {
  it("carries notify_webhook so approving a branch does not clear it", () => {
    const at: ActionType = {
      tenant_id: "acme",
      name: "Ticket.escalate",
      target_object_type: "Ticket",
      required_permission: "write",
      risk_level: "low",
      description: "Escalate",
      parameters: [],
      edits: [],
      submission_criteria: [],
      function_side_effect: null,
      writeback_dataset: null,
      notify_webhook: "https://hooks.slack.example/T1",
      created_at: "2026-01-01T00:00:00Z",
    };

    const definition = actionTypeBranchDefinition(at);

    expect(definition.notify_webhook).toBe("https://hooks.slack.example/T1");
    expect(definition).not.toHaveProperty("tenant_id");
    expect(definition).not.toHaveProperty("created_at");
  });
});
