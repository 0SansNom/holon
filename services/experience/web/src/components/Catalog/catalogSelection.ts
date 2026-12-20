import { urnShortName } from "../ObjectExplorer/objectExplorerUtils";

/**
 * Dataset shown in the Catalog detail pane: the row the user clicked, else the `?dataset=`
 * preselection, else the first dataset.
 */
export function resolveCatalogSelection(
  datasets: Array<{ urn: string; display_name?: string | null }>,
  preselect: string | undefined,
  clickedUrn: string | null,
): string | null {
  if (clickedUrn && datasets.some((d) => d.urn === clickedUrn)) return clickedUrn;
  if (preselect) {
    const match = datasets.find((d) => d.display_name === preselect || urnShortName(d.urn) === preselect);
    if (match) return match.urn;
  }
  return datasets[0]?.urn ?? null;
}
