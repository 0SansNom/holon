import { useState } from "react";
import { Callout, Card, FormGroup, HTMLSelect, Tag } from "@blueprintjs/core";
import { useOntologyVersionDiff, useOntologyVersions } from "../../api/hooks";
import { EmptyState } from "../common/ListPrimitives";
import { OntologyTabHeader } from "./OntologyTabLayout";
import type { OntologyChanges } from "../../api/knowledge";

const REGISTRY_LABELS: Record<string, string> = {
  object_types: "ObjectTypes",
  relation_types: "RelationTypes",
  interfaces: "Interfaces",
  action_types: "Action Types",
  value_types: "Value Types",
  shared_property_types: "Shared Property Types",
  object_type_groups: "Object Type Groups",
  object_sets: "Object Sets",
};

export function ChangesList({ changes }: { changes: OntologyChanges }) {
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
            {Object.entries(changed).map(([name, fields]) => (
              <Tag key={`~${name}`} minimal intent="warning" className="hl-mr-xs" title={fields.join(", ")}>
                ~ {name} ({fields.join(", ")})
              </Tag>
            ))}
          </li>
        );
      })}
    </ul>
  );
}

export function OntologyHistoryTab() {
  const { data: versions } = useOntologyVersions();
  const latest = versions[0]?.version;
  const [from, setFrom] = useState<number | undefined>(versions[1]?.version);
  const [to, setTo] = useState<number | undefined>(latest);
  const diff = useOntologyVersionDiff(from, to);

  return (
    <>
      <OntologyTabHeader description="Every change to the live ontology is recorded as a numbered version of the whole ontology. Drafts and branches appear once published." />
      {versions.length === 0 ? (
        <EmptyState>No ontology versions yet — one is recorded on the next change to a definition.</EmptyState>
      ) : (
        <>
          {versions.length > 1 && (
            <Card className="hl-mb-sm">
              <div style={{ display: "flex", gap: 12, flexWrap: "wrap" }}>
                <FormGroup label="Compare from" inline>
                  <HTMLSelect value={from ?? ""} onChange={(e) => setFrom(Number(e.target.value))}>
                    {versions.map((v) => (
                      <option key={v.version} value={v.version}>
                        v{v.version}
                      </option>
                    ))}
                  </HTMLSelect>
                </FormGroup>
                <FormGroup label="to" inline>
                  <HTMLSelect value={to ?? ""} onChange={(e) => setTo(Number(e.target.value))}>
                    {versions.map((v) => (
                      <option key={v.version} value={v.version}>
                        v{v.version}
                      </option>
                    ))}
                  </HTMLSelect>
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
              <div>
                <Tag minimal intent={v.version === latest ? "primary" : "none"}>v{v.version}</Tag>{" "}
                <span className="hl-text-muted">{new Date(v.created_at).toLocaleString()}</span>
              </div>
              <ChangesList changes={v.changes} />
            </Card>
          ))}
        </>
      )}
    </>
  );
}
