import { Suspense, useEffect, useMemo, useState } from "react";
import { useQueryClient } from "@tanstack/react-query";
import { FormGroup, InputGroup, MenuItem, Spinner, Switch } from "@blueprintjs/core";
import { Suggest } from "@blueprintjs/select";
import { useEvaluateObjectSet, useObject, useObjectsPage, useSearch, useValueTypes } from "../../api/hooks";
import { knowledgeApi } from "../../api/knowledge";
import { queryKeys } from "../../api/queryKeys";
import type { ActionParameter, ActionParameterSection } from "../../api/knowledge";
import { prefillActionParameters } from "../ObjectExplorer/actionParameterPrefill";
import { parseSearchHitRef, searchHitDisplay } from "../ObjectExplorer/objectExplorerUtils";
import { isNumericBaseType, parseParameterInput } from "./actionParameterUtils";

function instanceLabel(row: Record<string, unknown>): string {
  const id = String(row.id ?? row.Id ?? "");
  for (const key of ["name", "title", "email", "displayName"]) {
    if (typeof row[key] === "string" && row[key]) return `${id} — ${row[key]}`;
  }
  return id;
}

const BROWSE_PAGE_SIZE = 100;
const SEARCH_SIZE = 20;
const MAX_RENDERED = 50;
const SEARCH_DEBOUNCE_MS = 250;

type ReferenceItem = { id: string; label: string; row: Record<string, unknown> | null };

function rowItem(row: Record<string, unknown>): ReferenceItem {
  return { id: String(row.id), label: instanceLabel(row), row };
}

// Browses one page and searches the server for the rest, instead of walking
// every instance of the ObjectType into memory.
function ObjectReferenceFieldInner({
  objectType,
  objectSet,
  value,
  onChange,
}: {
  objectType: string;
  objectSet?: string;
  value: unknown;
  onChange: (value: unknown, row: Record<string, unknown> | null) => void;
}) {
  const queryClient = useQueryClient();
  const [query, setQuery] = useState("");
  const [searchTerm, setSearchTerm] = useState("");
  useEffect(() => {
    const timer = setTimeout(() => setSearchTerm(query.trim()), SEARCH_DEBOUNCE_MS);
    return () => clearTimeout(timer);
  }, [query]);

  const { data: page } = useObjectsPage(objectType, BROWSE_PAGE_SIZE, null, !objectSet);
  const { data: setEval } = useEvaluateObjectSet(objectSet ?? "", !!objectSet);
  const { data: search } = useSearch(objectSet ? "" : searchTerm, { objectType, size: SEARCH_SIZE });
  const rows = useMemo<Array<Record<string, unknown>>>(
    () => (objectSet ? setEval?.data : page?.data) ?? [],
    [objectSet, setEval, page],
  );

  const hasValue = value !== undefined && value !== null && value !== "";
  const inRows = hasValue && rows.some((r) => String(r.id) === String(value));
  const { data: currentRow } = useObject(
    hasValue && !inRows && !objectSet ? objectType : "",
    hasValue ? (value as string | number) : undefined,
  );

  const items = useMemo(() => {
    const byId = new Map<string, ReferenceItem>();
    for (const row of rows) byId.set(String(row.id), rowItem(row));
    if (currentRow) byId.set(String(currentRow.id), rowItem(currentRow));
    for (const hit of search?.results ?? []) {
      const ref = parseSearchHitRef(hit);
      if (!ref || ref.type !== objectType || byId.has(ref.id)) continue;
      byId.set(ref.id, { id: ref.id, label: `${ref.id} — ${searchHitDisplay(hit).title}`, row: null });
    }
    return [...byId.values()];
  }, [rows, currentRow, search, objectType]);

  const selected = hasValue ? (items.find((i) => i.id === String(value)) ?? null) : null;

  async function select(item: ReferenceItem) {
    if (item.row) {
      onChange(item.row.id, item.row);
      return;
    }
    let row: Record<string, unknown> | null = null;
    try {
      row = await queryClient.fetchQuery({
        queryKey: queryKeys.object(objectType, item.id),
        queryFn: () => knowledgeApi.getObject(objectType, item.id),
      });
    } catch {
      row = null;
    }
    onChange(row?.id ?? item.id, row);
  }

  return (
    <Suggest<ReferenceItem>
      items={items}
      query={query}
      onQueryChange={setQuery}
      itemListPredicate={(q, all) =>
        all.filter((item) => !item.row || item.label.toLowerCase().includes(q.toLowerCase())).slice(0, MAX_RENDERED)
      }
      itemRenderer={(item, { handleClick, modifiers }) => (
        <MenuItem key={item.id} text={item.label} active={modifiers.active} onClick={handleClick} />
      )}
      inputValueRenderer={(item) => item.label}
      onItemSelect={(item) => void select(item)}
      selectedItem={selected}
      noResults={<MenuItem disabled text={objectSet ? `No matches in set ${objectSet}` : "No matches"} />}
      popoverProps={{ minimal: true }}
    />
  );
}

function ObjectReferenceField({
  objectType,
  objectSet,
  value,
  onChange,
}: {
  objectType: string;
  objectSet?: string;
  value: unknown;
  onChange: (value: unknown, row: Record<string, unknown> | null) => void;
}) {
  return (
    <Suspense fallback={<Spinner size={16} />}>
      <ObjectReferenceFieldInner objectType={objectType} objectSet={objectSet} value={value} onChange={onChange} />
    </Suspense>
  );
}

// Keeps the typed text ("3.", "") while the parsed value goes to the form;
// a value set from outside (prefill) replaces the text.
function NumericParameterInput({
  value,
  baseType,
  onChange,
}: {
  value: unknown;
  baseType: string | undefined;
  onChange: (value: unknown) => void;
}) {
  const [draft, setDraft] = useState<string | null>(null);
  const text =
    draft !== null && Object.is(parseParameterInput(draft, baseType), value)
      ? draft
      : value === undefined || value === null
        ? ""
        : String(value);
  return (
    <InputGroup
      inputMode="decimal"
      value={text}
      onChange={(e) => {
        setDraft(e.target.value);
        onChange(parseParameterInput(e.target.value, baseType));
      }}
    />
  );
}

export function ActionParameterFields({
  parameters,
  values,
  onChange,
  sections,
  currentObjectId,
  currentObject,
}: {
  parameters: ActionParameter[];
  values: Record<string, unknown>;
  onChange: (values: Record<string, unknown>) => void;
  sections?: ActionParameterSection[];
  currentObjectId?: string | null;
  currentObject?: Record<string, unknown> | null;
}) {
  const { data: valueTypes = [] } = useValueTypes();

  if (parameters.length === 0) return null;

  function setValue(name: string, value: unknown) {
    onChange({ ...values, [name]: value });
  }

  function setObjectReference(name: string, value: unknown, row: Record<string, unknown> | null) {
    const base = { ...values, [name]: value };
    const dependents = prefillActionParameters(parameters, {
      currentObjectId,
      currentObject,
      objectsByParameter: { [name]: row },
      onlyFromObjectParameter: name,
    });
    onChange({ ...base, ...dependents });
  }

  function renderField(p: ActionParameter) {
    const value = values[p.name];
    const label = p.required ? `${p.name} (required)` : p.name;

    if (p.kind === "object_reference" && p.object_type) {
      return (
        <FormGroup
          key={p.name}
          label={label}
          helperText={p.object_set ? `Filtered by Object Set ${p.object_set}` : undefined}
        >
          <ObjectReferenceField
            objectType={p.object_type}
            objectSet={p.object_set}
            value={value}
            onChange={(v, row) => setObjectReference(p.name, v, row)}
          />
        </FormGroup>
      );
    }

    const valueType = valueTypes.find((vt) => vt.name === p.value_type);
    const baseType = valueType?.base_type;

    if (baseType === "boolean") {
      return (
        <FormGroup key={p.name} label={label}>
          <Switch checked={Boolean(value)} onChange={(e) => setValue(p.name, e.currentTarget.checked)} />
        </FormGroup>
      );
    }

    if (isNumericBaseType(baseType)) {
      return (
        <FormGroup key={p.name} label={label}>
          <NumericParameterInput value={value} baseType={baseType} onChange={(v) => setValue(p.name, v)} />
        </FormGroup>
      );
    }

    return (
      <FormGroup key={p.name} label={label}>
        <InputGroup value={value !== undefined ? String(value) : ""} onChange={(e) => setValue(p.name, e.target.value)} />
      </FormGroup>
    );
  }

  const parametersByName = new Map(parameters.map((p) => [p.name, p]));
  const groupedNames = new Set((sections ?? []).flatMap((s) => s.parameter_names));
  const ungrouped = parameters.filter((p) => !groupedNames.has(p.name));

  return (
    <>
      {ungrouped.map(renderField)}
      {(sections ?? []).map((section) => {
        const sectionParams = section.parameter_names
          .map((n) => parametersByName.get(n))
          .filter((p): p is ActionParameter => p !== undefined);
        if (sectionParams.length === 0) return null;
        return (
          <div key={section.name}>
            <div
              className="hl-text-muted"
              style={{ fontSize: 11, textTransform: "uppercase", letterSpacing: 0.4, marginTop: 12, marginBottom: 4 }}
            >
              {section.name}
            </div>
            {sectionParams.map(renderField)}
          </div>
        );
      })}
    </>
  );
}
