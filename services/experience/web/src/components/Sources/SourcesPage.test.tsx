import { act, render, screen } from "@testing-library/react";
import { beforeEach, describe, expect, it, vi } from "vitest";
import { usePaletteIntentStore } from "../../store/paletteIntent";
import { SourcesPage } from "./SourcesPage";

vi.mock("./DataSourcesTab", () => ({ DataSourcesTab: () => <p>data sources panel</p> }));
vi.mock("./ConnectionsTab", () => ({ ConnectionsTab: () => <p>connections panel</p> }));
vi.mock("./WriteTargetsTab", () => ({ WriteTargetsTab: () => <p>writeback panel</p> }));

describe("SourcesPage palette intents", () => {
  beforeEach(() => usePaletteIntentStore.setState({ intent: null }));

  it("switches to the tab that owns an intent arriving while mounted", () => {
    render(<SourcesPage />);
    expect(screen.getByText("data sources panel")).toBeInTheDocument();

    act(() => usePaletteIntentStore.getState().trigger("create-sql-connection"));
    expect(screen.getByText("connections panel")).toBeInTheDocument();

    act(() => usePaletteIntentStore.getState().trigger("connect-stream"));
    expect(screen.getByText("data sources panel")).toBeInTheDocument();
  });
});
