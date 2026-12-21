import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { render, screen } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { useEffect, useState } from "react";
import { beforeEach, describe, expect, it, vi } from "vitest";
import type { ActionParameter } from "../../api/knowledge";
import { ActionParameterFields } from "./ActionParameterFields";
import { parseParameterInput } from "./actionParameterUtils";

const hooks = vi.hoisted(() => ({
  useObjectsPage: vi.fn(),
  useSearch: vi.fn(),
  useObject: vi.fn(),
}));

vi.mock("../../api/hooks", () => ({
  useValueTypes: () => ({
    data: [
      { name: "Amount", base_type: "double" },
      { name: "Count", base_type: "integer" },
    ],
  }),
  useEvaluateObjectSet: () => ({ data: undefined }),
  useObjectsPage: hooks.useObjectsPage,
  useSearch: hooks.useSearch,
  useObject: hooks.useObject,
}));

let latest: Record<string, unknown> = {};

function Harness({ parameters, initial = {} }: { parameters: ActionParameter[]; initial?: Record<string, unknown> }) {
  const [values, setValues] = useState<Record<string, unknown>>(initial);
  useEffect(() => {
    latest = values;
  });
  return (
    <QueryClientProvider client={new QueryClient()}>
      <ActionParameterFields parameters={parameters} values={values} onChange={setValues} />
    </QueryClientProvider>
  );
}

describe("parseParameterInput", () => {
  it("treats blank numeric input as no value", () => {
    expect(parseParameterInput("", "double")).toBeUndefined();
    expect(parseParameterInput("  ", "integer")).toBeUndefined();
  });

  it("does not truncate a fractional integer", () => {
    expect(parseParameterInput("1.9", "integer")).toBe("1.9");
    expect(parseParameterInput("12", "integer")).toBe(12);
  });

  it("leaves text parameters alone", () => {
    expect(parseParameterInput("", "string")).toBe("");
  });
});

describe("ActionParameterFields", () => {
  beforeEach(() => {
    hooks.useObjectsPage.mockReset().mockReturnValue({ data: { data: [{ id: 1, name: "Ada" }], nextPageToken: "n" } });
    hooks.useSearch.mockReset().mockReturnValue({ data: undefined });
    hooks.useObject.mockReset().mockReturnValue({ data: undefined });
  });

  it("lets a decimal be typed and a numeric field be cleared", async () => {
    const user = userEvent.setup();
    render(<Harness parameters={[{ name: "discount", value_type: "Amount" } as ActionParameter]} />);
    const input = screen.getByRole("textbox");

    await user.type(input, "3.5");
    expect(input).toHaveValue("3.5");
    expect(latest.discount).toBe(3.5);

    await user.clear(input);
    expect(input).toHaveValue("");
    expect(latest.discount).toBeUndefined();
  });

  it("browses one page of objects and looks up a prefilled reference outside it", () => {
    hooks.useObject.mockImplementation((type: string) => ({
      data: type ? { id: 4242, name: "Grace" } : undefined,
    }));
    render(
      <Harness
        parameters={[{ name: "customer", kind: "object_reference", object_type: "Customer" } as ActionParameter]}
        initial={{ customer: 4242 }}
      />,
    );

    expect(hooks.useObjectsPage).toHaveBeenCalledWith("Customer", 100, null, true);
    expect(hooks.useObject).toHaveBeenCalledWith("Customer", 4242);
    expect(screen.getByRole("combobox")).toHaveValue("4242 — Grace");
  });
});
