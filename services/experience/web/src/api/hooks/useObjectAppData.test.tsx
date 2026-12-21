import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { act, renderHook, waitFor } from "@testing-library/react";
import type { ReactNode } from "react";
import { afterEach, describe, expect, it, vi } from "vitest";
import { experienceApi } from "../experience";
import { useObjectAppData } from "./useExperienceHooks";

function wrapper({ children }: { children: ReactNode }) {
  const client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  return <QueryClientProvider client={client}>{children}</QueryClientProvider>;
}

describe("useObjectAppData", () => {
  afterEach(() => {
    vi.restoreAllMocks();
  });

  it("loads the next page with the server's token and appends its rows", async () => {
    const list = vi.spyOn(experienceApi, "listObjectAppData").mockImplementation(async (_name, token) =>
      token ? { data: [{ id: 2 }], nextPageToken: null } : { data: [{ id: 1 }], nextPageToken: "t1" },
    );
    const { result } = renderHook(() => useObjectAppData("crm"), { wrapper });
    await waitFor(() => expect(result.current.data).toEqual([{ id: 1 }]));
    expect(result.current.hasNextPage).toBe(true);

    await act(async () => {
      await result.current.fetchNextPage();
    });
    expect(list).toHaveBeenLastCalledWith("crm", "t1");
    await waitFor(() => expect(result.current.data).toEqual([{ id: 1 }, { id: 2 }]));
    expect(result.current.hasNextPage).toBe(false);
  });
});
