import { Suspense, useState } from "react";
import { Tab, Tabs, type TabId } from "@blueprintjs/core";
import { DataSourcesTab } from "./DataSourcesTab";
import { ConnectionsTab } from "./ConnectionsTab";
import { WriteTargetsTab } from "./WriteTargetsTab";
import { type PaletteIntent, usePaletteIntentStore } from "../../store/paletteIntent";
import { RegistryPage } from "../common/PageLayout";
import { RegistryTabSkeleton } from "../common/Skeleton";

const TAB_SKELETON = <RegistryTabSkeleton cards={3} />;

const TAB_BY_INTENT: Partial<Record<PaletteIntent, TabId>> = {
  "connect-source": "data-sources",
  "connect-sql-source": "data-sources",
  "connect-object-source": "data-sources",
  "connect-sftp-source": "data-sources",
  "connect-salesforce-source": "data-sources",
  "connect-stream": "data-sources",
  "create-connection": "connections",
  "create-sql-connection": "connections",
  "create-object-connection": "connections",
  "create-sftp-connection": "connections",
  "create-salesforce-connection": "connections",
};

export function SourcesPage() {
  const intent = usePaletteIntentStore((s) => s.intent);
  const [selectedTabId, setSelectedTabId] = useState<TabId>(() => (intent && TAB_BY_INTENT[intent]) || "data-sources");

  // The page stays mounted when the palette navigates here again, so an
  // intent for the other tab has to switch to it.
  const [seenIntent, setSeenIntent] = useState(intent);
  if (intent !== seenIntent) {
    setSeenIntent(intent);
    const tab = intent ? TAB_BY_INTENT[intent] : undefined;
    if (tab) setSelectedTabId(tab);
  }

  return (
    <RegistryPage
      title="Sources"
      description="Connect REST, SQL, object storage, SFTP, Salesforce, Kafka, and plugins. Manage credentials and map synced data to object types."
    >
      <Tabs id="sources-tabs" selectedTabId={selectedTabId} onChange={setSelectedTabId} renderActiveTabPanelOnly>
        <Tab id="data-sources" title="Data Sources" panel={<Suspense fallback={TAB_SKELETON}><DataSourcesTab /></Suspense>} />
        <Tab id="connections" title="Connections" panel={<Suspense fallback={TAB_SKELETON}><ConnectionsTab /></Suspense>} />
        <Tab id="write-targets" title="Writeback" panel={<Suspense fallback={TAB_SKELETON}><WriteTargetsTab /></Suspense>} />
      </Tabs>
    </RegistryPage>
  );
}

