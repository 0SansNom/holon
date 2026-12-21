import { afterEach, describe, expect, it, vi } from "vitest";
import { connectivityApi } from "./connectivity";
import { experienceApi } from "./experience";
import { knowledgeApi } from "./knowledge";

function stubFetch() {
  const fetchMock = vi.fn().mockImplementation(async () =>
    new Response(JSON.stringify({ data: [], nextPageToken: null }), { headers: { "content-type": "application/json" } }),
  );
  vi.stubGlobal("fetch", fetchMock);
  return () => String(fetchMock.mock.calls.at(-1)?.[0]);
}

describe("dynamic path segments are percent-encoded", () => {
  afterEach(() => {
    vi.unstubAllGlobals();
  });

  it("encodes object keys and action names for Knowledge", async () => {
    const lastUrl = stubFetch();
    await knowledgeApi.getObject("Customer", "x/../9");
    expect(lastUrl()).toBe("/api/knowledge/api/ontologies/main/objects/Customer/x%2F..%2F9");
    await knowledgeApi.invokeAction("Customer", "a?b#c", "closeAccount", "r");
    expect(lastUrl()).toBe("/api/knowledge/api/ontologies/main/objects/Customer/a%3Fb%23c/actions/closeAccount");
  });

  it("encodes Connectivity source names", async () => {
    const lastUrl = stubFetch();
    await connectivityApi.disableSource("prod?x");
    expect(lastUrl()).toBe("/api/connectivity/sources/prod%3Fx/disable");
  });

  it("encodes application names and instance ids, and pages the objectApp list", async () => {
    const lastUrl = stubFetch();
    await experienceApi.getObjectAppDetail("my app", "a/b");
    expect(lastUrl()).toBe("/api/applications/my%20app/data/a%2Fb");
    await experienceApi.listObjectAppData("crm", "tok=1");
    expect(lastUrl()).toBe("/api/applications/crm/data?pageToken=tok%3D1");
    await experienceApi.listObjectAppData("crm");
    expect(lastUrl()).toBe("/api/applications/crm/data");
  });
});
