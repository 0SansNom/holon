import type { ResourceBranchKind } from "./knowledge";

/** Centralised React Query keys — keeps invalidation consistent across hooks. */
export const queryKeys = {
  objectTypes: () => ["objectTypes"] as const,
  objectType: (name: string) => ["objectType", name] as const,
  objectTypeVersions: (name: string) => ["objectTypeVersions", name] as const,
  objects: (objectType: string) => ["objects", objectType] as const,
  objectsPage: (objectType: string, pageSize: number, cursor: string | null) =>
    ["objectsPage", objectType, pageSize, cursor] as const,
  object: (objectType: string, id: string | number) => ["object", objectType, id] as const,
  datasets: () => ["datasets"] as const,
  datasetPreview: (datasetName: string) => ["datasetPreview", datasetName] as const,
  datasetVersions: (datasetName: string) => ["datasetVersions", datasetName] as const,
  datasetStats: (datasetName: string) => ["datasetStats", datasetName] as const,
  datasetSchema: (datasetName: string) => ["datasetSchema", datasetName] as const,

  relationTypes: () => ["relationTypes"] as const,
  actions: () => ["actions"] as const,
  valueTypes: () => ["valueTypes"] as const,
  sharedPropertyTypes: () => ["sharedPropertyTypes"] as const,
  actionTypes: () => ["actionTypes"] as const,
  actionTypeObservability: (name: string, days: number) =>
    ["actionTypeObservability", name, days] as const,
  interfaces: () => ["interfaces"] as const,
  interfaceObjects: (name: string) => ["interfaceObjects", name] as const,
  markings: () => ["markings"] as const,
  markingCategories: () => ["markingCategories"] as const,
  objectTypeGroups: () => ["objectTypeGroups"] as const,
  objectSets: () => ["objectSets"] as const,
  ontologyHealthCheck: () => ["ontologyHealthCheck"] as const,
  ontologyVersions: () => ["ontologyVersions"] as const,
  ontologyRestorePlan: (version: number) => ["ontologyRestorePlan", version] as const,
  ontologyVersionDiff: (from: number, to: number) => ["ontologyVersionDiff", from, to] as const,
  typeClasses: () => ["typeClasses"] as const,

  branches: (kind: string, resourceName: string) => ["branches", kind, resourceName] as const,
  branchReviews: (kind: string, resourceName: string, branchName: string) =>
    ["branchReviews", kind, resourceName, branchName] as const,

  lineage: (urn: string) => ["lineage", urn] as const,
  lineageGraph: (urn: string, depth: number, direction: string) => ["lineageGraph", urn, depth, direction] as const,
  objectGraph: (objectType: string, id: string | number, hops: number) =>
    ["objectGraph", objectType, id, hops] as const,
  objectTimeline: (objectType: string, id: string | number) => ["objectTimeline", objectType, id] as const,
  objectLinks: (objectType: string, id: string | number, linkName: string) =>
    ["objectLinks", objectType, id, linkName] as const,

  search: (
    q: string,
    objectType?: string,
    from?: number,
    size?: number,
    propFilters?: Record<string, string>,
    interfaceName?: string,
  ) =>
    [
      "search",
      q,
      objectType,
      from,
      size,
      propFilters ? JSON.stringify(propFilters) : "",
      interfaceName ?? "",
    ] as const,
  glossary: () => ["glossary"] as const,
  approvals: (status?: string) => ["approvals", status ?? "all"] as const,

  applications: () => ["applications"] as const,
  application: (name: string) => ["application", name] as const,
  applicationDashboard: (name: string) => ["applicationDashboard", name] as const,
  objectAppData: (name: string) => ["objectAppData", name] as const,
  objectAppDetail: (name: string, id: string | number) => ["objectAppDetail", name, id] as const,

  collections: () => ["collections"] as const,
  collection: (id: number) => ["collection", id] as const,
  resourceCollections: (urn: string) => ["resourceCollections", urn] as const,

  principals: () => ["principals"] as const,
  groupMembers: (groupUrn: string) => ["groupMembers", groupUrn] as const,
  tenants: () => ["tenants"] as const,
  workspaces: (tenantId?: string) => ["workspaces", tenantId ?? "all"] as const,
  projects: () => ["projects"] as const,
  projectPins: (projectUrn: string) => ["projectPins", projectUrn] as const,

  sources: () => ["sources"] as const,
  plugins: () => ["plugins"] as const,
  kafkaStreams: () => ["kafkaStreams"] as const,
  syncs: () => ["syncs"] as const,
  connections: () => ["connections"] as const,
  sqlConnections: () => ["sqlConnections"] as const,
  sqlSources: () => ["sqlSources"] as const,
  objectConnections: () => ["objectConnections"] as const,
  objectSources: () => ["objectSources"] as const,
  sftpConnections: () => ["sftpConnections"] as const,
  sftpSources: () => ["sftpSources"] as const,
  salesforceConnections: () => ["salesforceConnections"] as const,
  salesforceSources: () => ["salesforceSources"] as const,
  writeTargets: () => ["writeTargets"] as const,
  pipelines: () => ["pipelines"] as const,
  pipeline: (name: string) => ["pipeline", name] as const,
  pipelineRuns: (name: string) => ["pipelineRuns", name] as const,

  resourceTags: () => ["resourceTags"] as const,
  tools: () => ["tools"] as const,
  bootstrapConfig: () => ["bootstrapConfig"] as const,
} as const;

export type BranchKind = "object_type" | ResourceBranchKind;

export const BRANCH_KIND_LIST_QUERY_KEY: Record<BranchKind, readonly [string]> = {
  object_type: queryKeys.objectTypes(),
  interface_type: queryKeys.interfaces(),
  relation_type: queryKeys.relationTypes(),
  value_type: queryKeys.valueTypes(),
  shared_property_type: queryKeys.sharedPropertyTypes(),
  action_type: queryKeys.actionTypes(),
};
