import { render, screen, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { describe, expect, it, vi } from "vitest";
import type { ValueType } from "../../api/knowledge";
import { ValueTypesTab } from "./ValueTypesTab";

const fixtures = vi.hoisted(() => ({
  email: {
  name: "Email",
  api_name: "emailAddress",
  display_name: "Email",
  base_type: "string",
  format_regex: "^.+@.+$",
  description: "An email address",
  version: 1,
    lifecycle_status: "active",
  } as ValueType,
  mutation: () => ({ mutateAsync: vi.fn(), isPending: false }),
}));

vi.mock("../../api/hooks", () => ({
  useValueTypes: () => ({ data: [fixtures.email] }),
  useCreateValueType: fixtures.mutation,
  useUpdateValueType: fixtures.mutation,
  useDeprecateValueType: fixtures.mutation,
  useValueTypeRevisions: () => ({ data: [] }),
  useValueTypePermissions: () => ({ data: undefined }),
}));
vi.mock("../../hooks/usePaletteCreateIntent", () => ({ usePaletteCreateIntent: () => {} }));
vi.mock("../../hooks/useMonacoEditorTheme", () => ({ useMonacoEditorTheme: () => "vs" }));
vi.mock("@monaco-editor/react", () => ({ default: () => null }));
vi.mock("./BranchesDialog", () => ({ BranchesDialog: () => null }));

describe("ValueTypesTab", () => {
  it("opens a blank create form after editing another value type", async () => {
    const user = userEvent.setup();
    const { container } = render(<ValueTypesTab />);

    await user.click(container.querySelector<HTMLElement>('[data-icon="edit"]')!.closest("button")!);
    expect(screen.getByDisplayValue("emailAddress")).toBeInTheDocument();
    await user.click(screen.getByRole("button", { name: "Close" }));

    await user.click(screen.getByRole("button", { name: "New value type" }));
    const createForm = within(screen.getByPlaceholderText("Email address").closest<HTMLElement>(".bp6-dialog")!);
    expect(createForm.queryByDisplayValue("emailAddress")).not.toBeInTheDocument();
    expect(createForm.queryByDisplayValue("^.+@.+$")).not.toBeInTheDocument();
    expect(createForm.queryByDisplayValue("An email address")).not.toBeInTheDocument();
  });
});
