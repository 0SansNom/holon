import { beforeEach, describe, expect, it, vi } from "vitest";

describe("theme store hydration", () => {
  beforeEach(() => {
    vi.resetModules();
    localStorage.clear();
    document.documentElement.dataset.theme = "";
    document.documentElement.classList.remove("bp6-dark");
    Object.defineProperty(window, "matchMedia", {
      writable: true,
      value: vi.fn().mockImplementation((query: string) => ({
        matches: false,
        media: query,
        addEventListener: vi.fn(),
        removeEventListener: vi.fn(),
      })),
    });
  });

  it("rehydrates persisted dark preference without TDZ error", async () => {
    localStorage.setItem(
      "holon-theme",
      JSON.stringify({ state: { preference: "dark" }, version: 0 }),
    );
    const { useThemeStore, initTheme } = await import("./theme");
    initTheme();
    expect(useThemeStore.persist.hasHydrated()).toBe(true);
    expect(useThemeStore.getState().preference).toBe("dark");
    expect(useThemeStore.getState().resolved).toBe("dark");
    expect(document.documentElement.dataset.theme).toBe("dark");
    expect(document.documentElement.classList.contains("bp6-dark")).toBe(true);
  });
});
