import { Fragment, useEffect, useMemo, useState } from "react";
import { Link } from "@tanstack/react-router";
import {
  Button,
  Callout,
  Dialog,
  DialogBody,
  DialogFooter,
  FormGroup,
  HTMLSelect,
  Icon,
  InputGroup,
} from "@blueprintjs/core";
import { useDatasetPreview, useCreateObjectType, useSyncDataset } from "../../api/hooks";
import { ApiError } from "../../api/client";
import { WORKSPACE_ID } from "../../api/config";
import { useAuthStore } from "../../store/auth";
import { SkeletonBlock } from "../common/Skeleton";
import { CLASSIFICATIONS, snakeToCamel, toPascalCase } from "./shared";

export function CreateObjectTypeDialog({
  datasetName,
  workspaceId,
  onClose,
}: {
  datasetName: string;
  workspaceId?: string;
  onClose: () => void;
}) {
  const resolvedWorkspaceId = workspaceId ?? WORKSPACE_ID;
  const { data: preview, isLoading: previewLoading, error: previewError } = useDatasetPreview(datasetName);
  const [name, setName] = useState(toPascalCase(datasetName));
  const [description, setDescription] = useState("");
  const [primaryKey, setPrimaryKey] = useState("id");
  const [titleKey, setTitleKey] = useState("");
  const [pluralDisplayName, setPluralDisplayName] = useState("");
  const [propertyNames, setPropertyNames] = useState<Record<string, string>>({});
  const [classifications, setClassifications] = useState<Record<string, string>>({});
  const [error, setError] = useState<string | null>(null);
  const [created, setCreated] = useState<string | null>(null);
  const [syncError, setSyncError] = useState<string | null>(null);
  const tenantId = useAuthStore((s) => s.session?.principal.tenant_id);

  const createType = useCreateObjectType();
  const sync = useSyncDataset();
  const busy = createType.isPending || sync.isPending;

  useEffect(() => {
    if (!preview) return;
    setPropertyNames((current) => {
      if (Object.keys(current).length > 0) return current;
      const suggested: Record<string, string> = {};
      preview.columns.forEach((c) => {
        suggested[c.name] = snakeToCamel(c.name);
      });
      return suggested;
    });
    setClassifications((current) => {
      if (Object.keys(current).length > 0) return current;
      const defaults: Record<string, string> = {};
      preview.columns.forEach((c) => {
        defaults[c.name] = "internal";
      });
      return defaults;
    });
  }, [preview]);

  const propertyMapping = useMemo(() => {
    const mapping: Record<string, string> = {};
    Object.entries(propertyNames).forEach(([column, property]) => {
      if (property.trim()) mapping[property.trim()] = column;
    });
    return mapping;
  }, [propertyNames]);

  const propertyKeys = useMemo(() => Object.keys(propertyMapping), [propertyMapping]);

  useEffect(() => {
    if (propertyKeys.length === 0) return;
    if (!propertyKeys.includes(primaryKey)) {
      setPrimaryKey(propertyKeys.includes("id") ? "id" : propertyKeys[0]!);
    }
    if (titleKey && !propertyKeys.includes(titleKey)) {
      setTitleKey("");
    }
  }, [propertyKeys, primaryKey, titleKey]);

  async function runSync() {
    setSyncError(null);
    try {
      await sync.mutateAsync(datasetName);
    } catch (err) {
      setSyncError(err instanceof ApiError ? err.message : "Couldn't sync the source");
    }
  }

  async function create() {
    setError(null);
    if (!tenantId) {
      setError("Your session has expired. Sign in again.");
      return;
    }
    const columnClassification: Record<string, string> = {};
    Object.keys(propertyMapping).forEach((property) => {
      const column = propertyMapping[property];
      columnClassification[column] = classifications[column] ?? "internal";
    });
    try {
      await createType.mutateAsync({
        name,
        source_dataset_urn: `hl:${tenantId}:${resolvedWorkspaceId}:dataset:${datasetName}`,
        property_mapping: propertyMapping,
        description,
        column_classification: columnClassification,
        primary_key: primaryKey,
        title_key: titleKey || null,
        plural_display_name: pluralDisplayName || undefined,
      });
    } catch (err) {
      setError(err instanceof ApiError ? err.message : "Couldn't create the Object Type");
      return;
    }
    await runSync();
    setCreated(name);
  }

  if (created) {
    return (
      <Dialog isOpen title="Create Object Type" onClose={onClose} style={{ width: 480 }}>
        <DialogBody>
          <div className="hl-dialog-success">
            <Icon icon="tick-circle" size={36} intent="success" />
            <p className="hl-dialog-success-title">Created</p>
            <p className="hl-dialog-success-text">
              {syncError ? (
                <>
                  <span className="hl-mono">{created}</span> exists, but its first sync failed, so it has no objects
                  yet.
                </>
              ) : (
                <>
                  <span className="hl-mono">{created}</span> is browsable now, under Objects.
                </>
              )}
            </p>
          </div>
          {syncError && (
            <Callout intent="warning" title="Sync failed">
              {syncError}
            </Callout>
          )}
        </DialogBody>
        <DialogFooter
          actions={
            <>
              <Button onClick={onClose}>Close</Button>
              {syncError && (
                <Button loading={sync.isPending} onClick={() => void runSync()}>
                  Sync now
                </Button>
              )}
              <Link to="/objects/$type" params={{ type: created }}>
                <Button intent="primary" onClick={onClose}>
                  View {created}
                </Button>
              </Link>
            </>
          }
        />
      </Dialog>
    );
  }

  return (
    <Dialog isOpen title="Create Object Type" onClose={onClose} style={{ width: 580 }}>
      <DialogBody>
        <p className="hl-dialog-desc">
          Turn <span className="hl-mono">{datasetName}</span>'s synced data into a real, browsable Object Type —
          name its properties below, suggested from the columns actually in the data.
        </p>
        <FormGroup label="Object Type name">
          <InputGroup value={name} onChange={(e) => setName(e.target.value)} placeholder="MyObjectType" />
        </FormGroup>
        <FormGroup label="Description (optional)">
          <InputGroup value={description} onChange={(e) => setDescription(e.target.value)} placeholder="What is this?" />
        </FormGroup>
        <FormGroup label="Plural display name (optional)">
          <InputGroup
            value={pluralDisplayName}
            onChange={(e) => setPluralDisplayName(e.target.value)}
            placeholder="e.g. Customers"
          />
        </FormGroup>
        {propertyKeys.length > 0 && (
          <>
            <FormGroup label="Primary key" helperText="Must be one of the mapped properties">
              <HTMLSelect fill value={primaryKey} onChange={(e) => setPrimaryKey(e.target.value)}>
                {propertyKeys.map((p) => (
                  <option key={p} value={p}>
                    {p}
                  </option>
                ))}
              </HTMLSelect>
            </FormGroup>
            <FormGroup label="Title key" helperText="Property shown as the instance label in explorers">
              <HTMLSelect fill value={titleKey} onChange={(e) => setTitleKey(e.target.value)}>
                <option value="">(fallback to primary key)</option>
                {propertyKeys.map((p) => (
                  <option key={p} value={p}>
                    {p}
                  </option>
                ))}
              </HTMLSelect>
            </FormGroup>
          </>
        )}

        {previewLoading && (
          <div aria-busy aria-label="Loading columns">
            {Array.from({ length: 4 }, (_, i) => (
              <SkeletonBlock key={i} width="100%" height={28} className="hl-mb-xs" />
            ))}
          </div>
        )}
        {previewError && (
          <Callout intent="warning" icon="warning-sign">
            Couldn't read this source's columns — sync it at least once first (use "Sync now" on its row), then try
            again.
          </Callout>
        )}
        {preview && preview.columns.length > 0 && (
          <>
            <div className="hl-mapping-grid hl-mapping-grid-header">
              <span>Column</span>
              <span>Property</span>
              <span>Sensitivity</span>
            </div>
            <div className="hl-mapping-grid">
              {preview.columns.map((c) => (
                <Fragment key={c.name}>
                  <span className="hl-mono hl-text-muted">{c.name}</span>
                  <InputGroup
                    small
                    value={propertyNames[c.name] ?? ""}
                    onChange={(e) => setPropertyNames((p) => ({ ...p, [c.name]: e.target.value }))}
                    placeholder="(skip this column)"
                  />
                  <HTMLSelect
                    fill
                    minimal
                    disabled={!propertyNames[c.name]?.trim()}
                    value={classifications[c.name] ?? "internal"}
                    onChange={(e) => setClassifications((cls) => ({ ...cls, [c.name]: e.target.value }))}
                  >
                    {CLASSIFICATIONS.map((level) => (
                      <option key={level} value={level}>
                        {level}
                      </option>
                    ))}
                  </HTMLSelect>
                </Fragment>
              ))}
            </div>
            <p className="hl-mapping-hint">
              "Confidential"/"restricted" columns are actually masked from principals without clearance — not just a
              label, enforced on every read.
            </p>
          </>
        )}

        {error && (
          <Callout intent="danger" className="hl-mt-sm" title="Couldn't create">
            {error}
          </Callout>
        )}
      </DialogBody>
      <DialogFooter
        actions={
          <>
            <Button onClick={onClose} disabled={busy}>
              Cancel
            </Button>
            <Button
              intent="primary"
              loading={busy}
              disabled={
                !name ||
                !preview ||
                preview.columns.length === 0 ||
                Object.keys(propertyMapping).length === 0 ||
                !primaryKey ||
                !propertyKeys.includes(primaryKey)
              }
              onClick={() => void create()}
            >
              Create
            </Button>
          </>
        }
      />
    </Dialog>
  );
}
