import { render, screen } from "@testing-library/react";
import { describe, expect, it } from "vitest";
import type { PropertyFormatRule } from "../../api/knowledge";
import { FormattedValue } from "./PropertyFormat";

function renderValue(rule: PropertyFormatRule, value: unknown) {
  return render(<FormattedValue rule={rule} value={value} />);
}

describe("FormattedValue with an invalid rule", () => {
  it.each<[string, PropertyFormatRule]>([
    ["unit style without a unit", { kind: "numeric", style: "unit" }],
    ["unknown unit", { kind: "numeric", style: "unit", unit: "kilo" }],
    ["partial currency code", { kind: "currency", currency: "E" }],
  ])("renders the raw number for %s", (_label, rule) => {
    renderValue(rule, 42);
    expect(screen.getByText("42")).toBeInTheDocument();
  });

  it("renders the raw date for an unknown timezone", () => {
    renderValue({ kind: "datetime", style: "date", timezone: "Paris" }, "2024-01-02");
    expect(screen.getByText("2024-01-02")).toBeInTheDocument();
  });

  it("still formats a valid currency", () => {
    renderValue({ kind: "currency", currency: "EUR" }, 5);
    expect(screen.getByText(/€/)).toBeInTheDocument();
  });
});
