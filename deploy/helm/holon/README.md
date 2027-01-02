# Holon Helm chart

Deploys the 6 app services as Deployments + Services. Deliberately does
**not** bundle Postgres, Kafka, S3, SpiceDB, OPA, OpenSearch, or Qdrant —
bring your own (managed or self-run); point `values.yaml`'s `external.*`
at them.

## Prerequisites (external, not created by this chart)

- Postgres reachable at `external.postgresHost`, with the databases
  already created (the chart creates none): `holon_identity`,
  `holon_connectivity`, `holon_knowledge`, `holon_automation`,
  `holon_intelligence`, `holon_experience`, plus `holon_iceberg_catalog`
  (Iceberg REST JdbcCatalog store) and `holon_spicedb` (SpiceDB
  datastore). The compose/test stack creates them via
  `tests/fixtures/postgres-init/`; production provisioning is yours.
- With `postgres.perServiceCredentials: true` (the production overlay's
  default), one Postgres role per service, each owning its own database:
  `holon_identity`, `holon_connectivity`, `holon_knowledge`,
  `holon_automation`, `holon_intelligence`, `holon_experience`
  (`CREATE ROLE holon_<service> LOGIN PASSWORD '…'`, then
  `ALTER DATABASE holon_<service> OWNER TO holon_<service>`). The
  Knowledge role also needs `CREATEROLE`: it creates one read-only role
  per tenant for execution adapters. `existingSecret` must then hold
  `POSTGRES_PASSWORD_IDENTITY`, `_CONNECTIVITY`, `_KNOWLEDGE`,
  `_AUTOMATION`, `_INTELLIGENCE` and `_EXPERIENCE`; a missing key keeps
  that service's pods from starting. Upgrading an existing release: create
  the roles, transfer ownership of each database and its tables, and add
  the keys before switching the flag on.
- Optional: a gVisor `RuntimeClass` (for example GKE Sandbox) to run the
  Knowledge plugin host under it with `pluginHost.runtimeClassName`. Left
  unset, the plugin host runs under the cluster's default runtime; set to a
  class the cluster lacks, its pod is never scheduled.
- Kafka-compatible bus (Redpanda or real Kafka) at `external.kafkaBootstrap`.
- S3-compatible object store at `external.s3Endpoint`, plus an Iceberg
  REST catalog (`external.icebergCatalogUri`) pointed at a warehouse path
  in it (`external.icebergWarehouse`).
- SpiceDB (`external.spicedbUrl`) — schema is loaded by `identity` only
  at startup from `HOLON_SPICEDB_SCHEMA_PATH`. The chart mounts it itself
  (`templates/spicedb-schema-configmap.yaml`, built from
  `files/spicedb-schema.zed`) into the Identity pod — nothing to
  configure. `files/spicedb-schema.zed` is the single source of truth
  (the compose stack mounts this same file). Knowledge and Experience
  write relationship tuples only; they retry until Identity has applied
  the schema.
- OPA (`external.opaUrl`), OpenSearch (`external.opensearchUrl`), Qdrant
  (`external.qdrantUrl`). This repo no longer ships an OPA policy for
  production — load your own into your OPA; the compose/test stack's
  policy lives in `tests/fixtures/opa/`.
- An OTLP collector (`external.otlpEndpoint`) if you want traces — the
  exporter soft-fails (logged, non-blocking) without one.
- Prometheus Operator CRDs only if you enable `observability.serviceMonitor`
  / `observability.prometheusRule` (see `docs/ops/observability.md` and
  standalone YAML under `deploy/observability/`).

## Secrets

This chart never creates or accepts raw secret material in `values.yaml`
— `existingSecret` (default `holon-secrets`) must be a Secret you create
yourself (directly, via your own GitOps, or via External Secrets) with at
least:

| Key | Used by |
|---|---|
| `HOLON_JWT_SECRET` | every service (HS256 — `values.yaml` default) |
| `HOLON_JWT_PUBLIC_KEYS` | every service when `jwt.algorithm=RS256` (`values-production.yaml` requires this): every kid's public key |
| `HOLON_JWT_PRIVATE_KEYS_<SERVICE>` | that service only, when `jwt.algorithm=RS256`: JSON kid→PEM of its own kids (mounted as `HOLON_JWT_PRIVATE_KEYS`; override the key with `services.<name>.jwtPrivateKeysSecretKey`) |
| `HOLON_SPICEDB_PRESHARED_KEY` | every service |
| `POSTGRES_PASSWORD` | every service |
| `AWS_ACCESS_KEY_ID` / `AWS_SECRET_ACCESS_KEY` | connectivity, knowledge, intelligence (S3/MinIO) |
| `HOLON_OPENSEARCH_PASSWORD` | knowledge |
| `ANTHROPIC_API_KEY` | intelligence |
| `HOLON_OIDC_CLIENT_SECRET` | identity, only if `oidc.enabled` |
| `VOYAGE_API_KEY` | intelligence, only if `HOLON_EMBEDDING_PROVIDER=voyage` |
| `HOLON_BOOTSTRAP_ADMIN_SECRET` | identity — required on first boot of an empty instance (or break-glass repair with `HOLON_BOOTSTRAP_ADMIN_RESET_SECRET=true`, also here); |

Pods receive only the keys listed in `secretEnv.common` and their own
`services.<name>.secretEnv` (each optional), never the whole Secret. To
expose another key, add it to one of those lists.

Under RS256 each non-Identity service signs with its own kids (default: the
service name, `services.<name>.jwtKids`). The ConfigMap publishes them with
`services.<name>.mintablePrincipals` as `HOLON_JWT_SERVICE_KIDS`; every
service then refuses a user token, or a principal outside that list,
signed with a service kid. Only Identity's kids (any kid not listed there)
sign user sessions. Production boot refuses a service that holds a kid
outside `HOLON_JWT_SERVICE_KIDS`.

`secretBackend` (default `kubernetes`) is read by `libs/holon_common`'s
pluggable secret provider — `env` (this chart's actual mechanism, despite
the name: the Secret's keys land as env vars) or `vault` if
you've wired the app side to fetch from Vault directly instead.

## Known chart limitations

- **Connector backends** (`connectorBackends.*` in `values.yaml`) are
  ConfigMap URLs only. Plugins are never auto-registered — use
  `POST /plugins`. Leave empty in production unless you register matching
  plugins.
- **Ingress / NetworkPolicy** are optional (`ingress.enabled`,
  `networkPolicy.enabled`). Use `values-production.yaml` as a starting
  overlay; set `networkPolicy.dataPlaneCidrs` to your SI ranges, and
  optionally `networkPolicy.intelligence.llmEgressCidrs` for Anthropic /
  Voyage instead of open public `:443`.
- **Intelligence sandbox** — production beta requires
  `services.intelligence.runtimeClassName` (overlay defaults to `gvisor`)
  and `intelligenceBetaOptIn: true` when `intelligenceEnabled: true`
  (see `services/intelligence/BETA.md`). The cluster must define that
  RuntimeClass. ConfigMap mirrors the class name into
  `HOLON_INTELLIGENCE_SANDBOX_RUNTIME` for boot posture checks.
  Agent tool plugins use `toolPluginIsolation: subprocess` (mirrored to
  `HOLON_TOOL_PLUGIN_ISOLATION`).
- **Knowledge plugins** — `pluginHost.enabled` (default on) runs Function,
  export-format and execution-adapter plugins in `holon-knowledge-plugins`,
  a pod with none of the service credentials; Knowledge reaches it through
  `HOLON_PLUGIN_HOST_URL`. Put `HOLON_PLUGIN_HOST_TOKEN` in
  `existingSecret`. Production refuses Knowledge without the host. With
  `networkPolicy.enabled`, only Knowledge pods reach the host, and the host
  reaches Postgres only through `networkPolicy.dataPlaneCidrs`.
- **Soak / chaos** — PR e2e excludes `soak`. Nightly workflow
  `.github/workflows/soak-nightly.yml` (`pytest -m soak`) covers
  concurrent Intelligence sessions; treat green PR CI as correctness,
  not capacity.
- **JWT** — ConfigMap sets `HOLON_JWT_ALG` from `jwt.algorithm` (default
  HS256 in `values.yaml`). The production overlay sets RS256 and
  `jwt.requireAsymmetric: true`; keys live in `existingSecret`.
- **Pod security** — services run as UID 10001 with `runAsNonRoot`, no
  privilege escalation, all capabilities dropped, `RuntimeDefault` seccomp
  and no ServiceAccount token (Pod Security `restricted`). Intelligence also
  has a read-only root filesystem (`services.<name>.readOnlyRootFilesystem`)
  with writable `/tmp` and `~/.cache`. The Knowledge plugin host runs as
  root by design, keeping only `pluginHost.capabilities`.
- **Probes and resources** — a `startupProbe` on `/live` allows
  `probes.startupFailureThreshold` × 10 s (default 10 min) for migrations
  and dependency waits before liveness applies. Requests/limits come from
  `resources`, overridable per service.
- **Observability** — `observability.serviceMonitor` /
  `observability.prometheusRule` are off by default (need Prometheus
  Operator CRDs). Standalone YAML: `deploy/observability/`.
