import { describe, expect, it } from "vitest";
import { resolveIframeUrl } from "../components/ObjectExplorer/objectViewDefinition";
import { safeExternalHttpUrl } from "./safeUrl";

describe("safeExternalHttpUrl", () => {
  it("allows https and http by default and rejects dangerous schemes", () => {
    expect(safeExternalHttpUrl("https://cdn.example.com/a.png")).toBe("https://cdn.example.com/a.png");
    expect(safeExternalHttpUrl("http://cdn.example.com/a.png")).toBe("http://cdn.example.com/a.png");
    expect(safeExternalHttpUrl("javascript:alert(1)")).toBeNull();
    expect(safeExternalHttpUrl("data:text/html,<script>alert(1)</script>")).toBeNull();
    expect(safeExternalHttpUrl("file:///etc/passwd")).toBeNull();
    expect(safeExternalHttpUrl("")).toBeNull();
  });

  it("enforces httpsOnly when requested", () => {
    expect(safeExternalHttpUrl("https://widget.example.com/embed", { httpsOnly: true })).toBe(
      "https://widget.example.com/embed",
    );
    expect(safeExternalHttpUrl("http://widget.example.com/embed", { httpsOnly: true })).toBeNull();
  });
});

describe("resolveIframeUrl", () => {
  it("encodes interpolated values and requires https", () => {
    expect(resolveIframeUrl("https://widget.example.com/{{objectType}}/{{objectId}}", "Order", "a/b?x=1")).toBe(
      "https://widget.example.com/Order/a%2Fb%3Fx%3D1",
    );
    expect(resolveIframeUrl("javascript:alert('{{objectId}}')", "Order", "1")).toBe("");
    expect(resolveIframeUrl("http://widget.example.com/{{objectId}}", "Order", "1")).toBe("");
  });
});
