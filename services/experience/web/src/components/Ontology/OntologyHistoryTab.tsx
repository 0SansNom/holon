import { useState } from "react";
import { Button, Callout, Card, Dialog, DialogBody, DialogFooter, FormGroup, NumericInput, Tag } from "@blueprintjs/core";
import {
  useOntologyRestorePlan,
  useOntologyVersionDiff,
  useOntologyVersions,
  useRestoreOntologyVersion,
} from "../../api/hooks";
import { EmptyState } from "../common/ListPrimitives";
import { OntologyTabHeader } from "./OntologyTabLayout";
import type { FieldChange, RegistryChanges } from "../../api/knowledge";

const REGISTRY_LABELS: Record<string, string> = {
  object_types: "ObjectTypes",
  relation_types: "RelationTypes",
  interfaces: "Interfaces",
  action_types: "Action Types",
  value_types: "Value Types",
  shared_property_types: "Shared Property Types",
  object_type_groups: "Object Type Groups",
  object_sets: "Object Sets",
  marking_categories: "Marking Categories",
  markings: "Markings",
};

function show(value: unknown): string {
  if (value === undefined) return "—";
  const text = typeof value === "string" ? value : JSON.stringify(value);
  return text.length > 120 ? `${text.slice(0, 117)}…` : text;
}

function changedFields(changed: string[] | Record<string, FieldChange>): string[] {
  return Array.isArray(changed) ? changed : Object.keys(changed);
}

export function ChangesList({
  changes,
}: {
  changes: Record<string, RegistryChanges<string[] | Record<string, FieldChange>>>;
}) {
  const registries = Object.keys(changes);
  if (registries.length === 0) {
    return <span className="hl-text-muted">No changes.</span>;
  }
  return (
    <ul className="hl-mt-xs" style={{ margin: 0, paddingLeft: 16 }}>
      {registries.map((registry) => {
        const { added, removed, changed } = changes[registry];
        return (
          <li key={registry}>
            <strong>{REGISTRY_LABELS[registry] ?? registry}</strong>{" "}
            {added.map((name) => (
              <Tag key={`+${name}`} minimal intent="success" className="hl-mr-xs">
                + {name}
              </Tag>
            ))}
            {removed.map((name) => (
              <Tag key={`-${name}`} minimal intent="danger" className="hl-mr-xs">
                − {name}
              </Tag>
            ))}
            {Object.entries(changed).map(([name, detail]) => (
              <span key={`~${name}`}>
                <Tag minimal intent="warning" className="hl-mr-xs">
                  ~ {name} ({changedFields(detail).join(", ")})
                </Tag>
                {!Array.isArray(detail) && (
                  <ul style={{ margin: "2px 0 4px", paddingLeft: 16 }}>
                    {Object.entries(detail).map(([field, { before, after }]) => (
                      <li key={field} className="hl-text-muted">
                        <code>{field}</code>: {show(before)} → {show(after)}
                      </li>
                    ))}
                  </ul>
                )}
              </span>
            ))}
          </li>
        );
      })}
    </ul>
  );
}

function RestoreDialog({ version, onClose }: { version: number; onClose: () => void }) {
  const plan = useOntologyRestorePlan(version);
  const restore = useRestoreOntologyVersion();
  const blocked = (plan.data?.blockers.length ?? 0) > 0;
  const empty = plan.data !== undefined && Object.keys(plan.data.changes).length === 0;
  return (
    <Dialog isOpen onClose={onClose} title={`Restore ontology version v${version}`}>
      <DialogBody>
        {plan.isError ? (
          <Callout intent="danger">Could not prepare the restore (you need approval on every affected workspace).</Callout>
        ) : !plan.data ? (
          <span className="hl-text-muted">Preparing…</span>
        ) : empty ? (
          <span>The live ontology already matches v{version}.</span>
        ) : (
          <>
            <p>The live ontology will change as follows, in one step, recorded as a new version:</p>
            <ChangesList changes={plan.data.changes} />
            {blocked && (
              <Callout intent="danger" className="hl-mt-xs" title="Blocked">
                <ul style={{ margin: 0, paddingLeft: 16 }}>
                  {plan.data.blockers.map((b) => (
                    <li key={b}>{b}</li>
                  ))}
                </ul>
              </Callout>
            )}
          </>
        )}
        {restore.isError && (
          <Callout intent="danger" className="hl-mt-xs">
            {restore.error instanceof Error ? restore.error.message : "Restore failed."}
          </Callout>
        )}
      </DialogBody>
      <DialogFooter
        actions={
          <>
            <Button onClick={onClose}>Cancel</Button>
            <Button
              intent="danger"
              disabled={!plan.data || blocked || empty}
              loading={restore.isPending}
              onClick={() => restore.mutate(version, { onSuccess: onClose })}
            >
              Restore v{version}
            </Button>
          </>
        }
      />
    </Dialog>
  );
}

export function OntologyHistoryTab() {
  const { data, fetchNextPage, hasNextPage, isFetchingNextPage } = useOntologyVersions();
  const versions = data.pages.flat();
  const latest = versions[0]?.version;
  const [from, setFrom] = useState<number | undefined>(versions[1]?.version);
  const [to, setTo] = useState<number | undefined>(latest);
  const [restoring, setRestoring] = useState<number | undefined>(undefined);
  const diff = useOntologyVersionDiff(from, to);

  return (
    <>
      <OntologyTabHeader description="Every change to the live ontology is recorded as a numbered version of the whole ontology. Drafts and branches appear once published." />
      {versions.length === 0 ? (
        <EmptyState>No ontology versions yet — one is recorded on the next change to a definition.</EmptyState>
      ) : (
        <>
          {latest !== undefined && latest > 1 && (
            <Card className="hl-mb-sm">
              <div style={{ display: "flex", gap: 12, flexWrap: "wrap" }}>
                <FormGroup label="Compare from" inline>
                  <NumericInput min={1} max={latest} value={from ?? ""} onValueChange={(v) => setFrom(v || undefined)} />
                </FormGroup>
                <FormGroup label="to" inline>
                  <NumericInput min={1} max={latest} value={to ?? ""} onValueChange={(v) => setTo(v || undefined)} />
                </FormGroup>
              </div>
              {from === to ? (
                <span className="hl-text-muted">Pick two different versions.</span>
              ) : diff.isError ? (
                <Callout intent="danger">Could not load the comparison.</Callout>
              ) : diff.data ? (
                <ChangesList changes={diff.data.changes} />
              ) : null}
            </Card>
          )}
          {versions.map((v) => (
            <Card key={v.version} className="hl-mb-xs">
              <div style={{ display: "flex", gap: 8, alignItems: "center", flexWrap: "wrap" }}>
                <Tag minimal intent={v.version === latest ? "primary" : "none"}>v{v.version}</Tag>
                <span className="hl-text-muted">{new Date(v.created_at).toLocaleString()}</span>
                <span className="hl-text-muted">by {v.actor_urn}</span>
                {v.restored_from !== null && <Tag minimal>restored from v{v.restored_from}</Tag>}
                {v.version !== latest && (
                  <Button small minimal icon="history" onClick={() => setRestoring(v.version)}>
                    Restore
                  </Button>
                )}
              </div>
              <ChangesList changes={v.changes} />
            </Card>
          ))}
          {hasNextPage && (
            <Button onClick={() => void fetchNextPage()} loading={isFetchingNextPage}>
              Load older versions
            </Button>
          )}
        </>
      )}
      {restoring !== undefined && <RestoreDialog version={restoring} onClose={() => setRestoring(undefined)} />}
    </>
  );
}
