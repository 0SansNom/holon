import { render, screen } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { useEffect, useState } from "react";
import { describe, expect, it } from "vitest";
import { ObjectTypePropertyEditor } from "./PropertyEditor";
import { buildEditableProperties, type EditableProperty } from "./propertyEditorUtils";

let latest: EditableProperty[] = [];

function Harness({ initialSelected }: { initialSelected: string }) {
  const [properties, setProperties] = useState(() =>
    buildEditableProperties({ id: "id", status: "status", status_code: "status_code" }),
  );
  const [selected, setSelected] = useState<string | null>(initialSelected);
  useEffect(() => {
    latest = properties;
  });
  return (
    <ObjectTypePropertyEditor
      properties={properties}
      selectedName={selected}
      onSelect={setSelected}
      onChange={setProperties}
      primaryKey="id"
      valueTypes={[]}
      sharedPropertyTypes={[]}
    />
  );
}

describe("ObjectTypePropertyEditor", () => {
  it("never renames a property onto another property's name", async () => {
    const user = userEvent.setup();
    render(<Harness initialSelected="status_code" />);
    const [input] = screen.getAllByDisplayValue("status_code");

    await user.type(input!, "{Backspace>5/}");
    expect(screen.getByText('Another property is already named "status"')).toBeInTheDocument();
    expect(latest.map((p) => p.name)).toEqual(["id", "status", "status_"]);

    await user.type(input!, "{Backspace}");
    expect(latest.map((p) => p.name)).toEqual(["id", "status", "statu"]);
  });

  it("lets a trailing comma through while typing type classes", async () => {
    const user = userEvent.setup();
    render(<Harness initialSelected="status" />);
    const input = screen.getByPlaceholderText("display:media_url, priority");

    await user.type(input, "display:media_url, geo:Point");
    expect(input).toHaveValue("display:media_url, geo:Point");
    expect(latest.find((p) => p.name === "status")?.typeClasses).toEqual(["display:media_url", "geo:Point"]);
  });
});
