import type { ActionType } from "../../api/knowledge";

export const RISK_LEVELS = ["low", "high"] as const;
export const DEFAULT_EDITS = '[\n  { "property": "reviewStatus", "source": "literal", "value": "reviewed" }\n]';
export const DEFAULT_PARAMETERS = "[]";
export const DEFAULT_CRITERIA = "[]";
export const DEFAULT_SECTIONS = "[]";

export interface ActionTypeFormState {
  targetKind: "object_type" | "interface";
  targetObjectType: string;
  targetInterface: string;
  localName: string;
  requiredPermission: string;
  riskLevel: string;
  description: string;
  parametersJson: string;
  editsKind: "declarative" | "function";
  editsJson: string;
  editFunctionName: string;
  criteriaJson: string;
  sectionsJson: string;
  typeClasses: string;
  lifecycleStatus: string;
  deprecationReason: string;
  deprecationDeadline: string;
  replacementUrn: string;
  functionSideEffect?: string;
  writebackDataset?: string;
  notifyWebhook?: string;
}

export const DEFAULT_ACTION_TYPE_FORM: ActionTypeFormState = {
  targetKind: "object_type",
  targetObjectType: "",
  targetInterface: "",
  localName: "",
  requiredPermission: "write",
  riskLevel: "low",
  description: "",
  parametersJson: DEFAULT_PARAMETERS,
  editsKind: "declarative",
  editsJson: DEFAULT_EDITS,
  editFunctionName: "",
  criteriaJson: DEFAULT_CRITERIA,
  sectionsJson: DEFAULT_SECTIONS,
  typeClasses: "",
  lifecycleStatus: "experimental",
  deprecationReason: "",
  deprecationDeadline: "",
  replacementUrn: "",
  functionSideEffect: "",
  writebackDataset: "",
  notifyWebhook: "",
};

export function actionTypeFormFromRecord(at: ActionType): ActionTypeFormState {
  return {
    targetKind: at.target_interface ? "interface" : "object_type",
    targetObjectType: at.target_object_type ?? "",
    targetInterface: at.target_interface ?? "",
    localName: at.name.includes(".") ? at.name.split(".").slice(1).join(".") : at.name,
    requiredPermission: at.required_permission,
    riskLevel: at.risk_level,
    description: at.description ?? "",
    parametersJson: JSON.stringify(at.parameters ?? [], null, 2),
    editsKind: at.edit_function ? "function" : "declarative",
    editsJson: JSON.stringify(at.edits ?? [], null, 2),
    editFunctionName: at.edit_function ?? "",
    criteriaJson: JSON.stringify(at.submission_criteria ?? [], null, 2),
    sectionsJson: JSON.stringify(at.sections ?? [], null, 2),
    typeClasses: (at.type_classes ?? []).join(", "),
    lifecycleStatus: at.lifecycle_status ?? "experimental",
    deprecationReason: at.deprecation_reason ?? "",
    deprecationDeadline: (at.deprecation_deadline ?? "").toString().slice(0, 10),
    replacementUrn: at.replacement_urn ?? "",
    functionSideEffect: at.function_side_effect ?? "",
    writebackDataset: at.writeback_dataset ?? "",
    notifyWebhook: at.notify_webhook ?? "",
  };
}

export function parseActionTypeJsonFields(state: Pick<
  ActionTypeFormState,
  "parametersJson" | "editsKind" | "editsJson" | "criteriaJson" | "sectionsJson"
>) {
  try {
    const parameters = JSON.parse(state.parametersJson);
    const edits = state.editsKind === "declarative" ? JSON.parse(state.editsJson) : [];
    const submission_criteria = JSON.parse(state.criteriaJson);
    const sections = JSON.parse(state.sectionsJson);
    return { ok: true as const, parameters, edits, submission_criteria, sections };
  } catch {
    return { ok: false as const, error: "Parameters/Edits/Submission criteria/Sections must each be valid JSON." };
  }
}

export function isActionTypeCreateValid(state: ActionTypeFormState): boolean {
  const hasTarget = state.targetKind === "object_type" ? !!state.targetObjectType : !!state.targetInterface;
  return !!(
    state.localName &&
    state.description &&
    hasTarget &&
    (state.editsKind !== "function" || state.editFunctionName)
  );
}

/**
 * The full Action Type definition a branch starts from. Approving a branch replaces the whole
 * Action Type, so every writable field must be here or it is silently cleared on merge.
 */
export function actionTypeBranchDefinition(at: ActionType): Record<string, unknown> {
  return {
    target_object_type: at.target_object_type,
    target_interface: at.target_interface,
    required_permission: at.required_permission,
    risk_level: at.risk_level,
    description: at.description,
    parameters: at.parameters,
    edits: at.edits,
    submission_criteria: at.submission_criteria,
    function_side_effect: at.function_side_effect,
    writeback_dataset: at.writeback_dataset,
    notify_webhook: at.notify_webhook,
    edit_function: at.edit_function,
    sections: at.sections,
    type_classes: at.type_classes ?? [],
    lifecycle_status: at.lifecycle_status,
    deprecation_reason: at.deprecation_reason,
    deprecation_deadline: at.deprecation_deadline,
    replacement_urn: at.replacement_urn,
  };
}
