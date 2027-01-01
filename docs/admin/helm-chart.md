# Deploying ATLAS with Helm

Last updated: 2026-12-10

The Helm chart in [`deploy/helm/`](../../deploy/helm/) deploys ATLAS to
Kubernetes or OpenShift. It is the configurable, general-purpose way to run
ATLAS in a cluster; [`deploy/kubernetes/`](kubernetes-staging.md) remains the
fixed three-replica staging overlay used to validate multi-replica behavior.
Both use the same image, probes, migration init container and shared-state
layout.

## What the chart deploys

| Resource | When | Notes |
|----------|------|-------|
| ATLAS Deployment + Service | always | The API also serves the web UI on one port (8000). One `migrate` init container per pod runs Alembic under a PostgreSQL advisory lock. |
| ConfigMap `<release>-atlas-env` | always | Every non-secret setting from `values.yaml` `env`. |
| ConfigMap `<release>-atlas-config` | `config.enabled` | Config files mounted read-only at `APP_CONFIG_DIR` (`/app/config`). |
| Secret `<release>-atlas` | when the chart holds any secret | `secrets.values`, generated keys, bundled database/Redis passwords. Kept on uninstall. |
| PostgreSQL StatefulSet + Service | `postgresql.enabled` (default) | Single instance, `postgres:16-alpine` pinned by digest, 8Gi volume. |
| Redis Deployment + Service | `redis.enabled` (default) | Single instance, password protected, no persistence, `noeviction`. |
| Ingress / Route / ImageStream | `ingress.enabled` / `openshift.route.enabled` / `openshift.imageStream.enabled` | |
| HPA, PodDisruptionBudget | `autoscaling.enabled`; PDB with more than one replica | |
| NetworkPolicies | `networkPolicy.enabled` | PostgreSQL/Redis reachable only from ATLAS pods. |
| nginx proxy | `nginx.enabled` | Optional; most clusters do not need it. |
| `helm test` Pod | `tests.enabled` | Calls `/api/heartbeat` and `/api/health` through the Service. |

## Quick start

```bash
helm upgrade --install atlas deploy/helm \
  --namespace atlas --create-namespace \
  --set image.repository=registry.example.com/atlas/atlas-ui-3 \
  --set image.tag=0.16.0 \
  --set secrets.generate=true \
  --set secrets.values.OPENAI_API_KEY=sk-... \
  --set-file config.files.llmconfig\\.yml=./my-llmconfig.yml

kubectl -n atlas rollout status deploy/atlas
helm test atlas -n atlas
kubectl -n atlas port-forward svc/atlas 8000:8000
```

`image.repository` has no default (the render fails without it), and
`secrets.generate=true` lets the chart create the keys and passwords this
install needs; see [Secrets](#secrets) before using it with GitOps.

Worked examples live in [`deploy/helm/examples/`](../../deploy/helm/examples/):
`values-dev.yaml` (smallest install), `values-openshift.yaml` (Route,
ImageStream, restricted-v2 SCC) and `values-production.yaml` (three replicas,
managed PostgreSQL/Redis/S3, OIDC, secrets from an existing Secret).

## Configuring ATLAS

### Environment variables

Every ATLAS setting is an environment variable, and every one of them appears
in `values.yaml` under `env` (credentials under `secrets.values`), grouped by
area with its default. Uncomment and set what you need; a key set to `""` or
`null` is not rendered, so the application default applies. The long-form
description of each variable is in [`.env.example`](../../.env.example).

A few variables are set by the chart and must not be set in `env`:
`ATLAS_HOST`, `PORT`, `APP_CONFIG_DIR`, `CHAT_HISTORY_DB_URL`, `REDIS_URL` and
`SESSION_REPOSITORY_TYPE`. `BACKEND_PUBLIC_URL` and, with OIDC on,
`OIDC_REDIRECT_URI` / `OIDC_POST_LOGOUT_REDIRECT_URI` are derived from
`publicUrl` (or the ingress/route host) unless you set them in `env`.

The settings the chart validates (`FEATURE_PROXY_SECRET_ENABLED`,
`FEATURE_HEADER_AUTH_ENABLED`, `FEATURE_OIDC_AUTH_ENABLED`,
`FEATURE_CHAT_HISTORY_ENABLED`, `USE_MOCK_S3`, `OIDC_SESSION_STORE`) are always
written to the env ConfigMap with the normalized value the checks used. That
ConfigMap is the last `envFrom` source, so an `extraEnvFrom` source cannot
override any key it sets, and `extraEnv` may not set these keys or the
chart-managed ones at all: set them under `env`. The same keys (and
`DB_PASSWORD` / `REDIS_PASSWORD`) are refused in `secrets.values` and
`secrets.existingSecretKeys`. `OIDC_SESSION_STORE` must be `auto`, `memory`
or `redis` (whitespace-only is refused, as ATLAS refuses it), and `redis` needs
the chart's Redis or `externalRedis`; likewise `SESSION_REPOSITORY_TYPE`, which
the chart sets itself, may only be `memory` without Redis. A literal `extraEnv` value
that is a URL with a password is refused like one in `env`.

`VITE_*` flags are compiled into the frontend: set them as build arguments
when you build the image, not in the chart.

### Secrets

Four sources, which can be combined:

1. `secrets.existingSecret` + `secrets.existingSecretKeys`: a Secret you
   manage (External Secrets, Sealed Secrets, Vault). Recommended for
   production. Each listed key becomes the environment variable of the same
   name.
2. `secrets.values`: the chart creates the Secret. Convenient for test
   clusters; the values end up in the Helm release record.
3. `extraEnv` entries with `valueFrom.secretKeyRef`, and `extraEnvFrom`
   `secretRef`s (see below).
4. `secrets.generate` (default `false`, opt in): `MCP_TOKEN_ENCRYPTION_KEY`
   and `CAPABILITY_TOKEN_SECRET` (plus `PROXY_SECRET` when
   `FEATURE_PROXY_SECRET_ENABLED` and `OIDC_SESSION_SECRET` when
   `FEATURE_OIDC_AUTH_ENABLED`), and the bundled PostgreSQL/Redis passwords,
   are generated once and kept across upgrades. A key supplied by any other
   source is never generated: the chart's own `env` entry would win over
   `extraEnvFrom` and silently replace your value.

With `secrets.generate=false` the render fails, naming the setting, when a
required credential has no source: `MCP_TOKEN_ENCRYPTION_KEY` (ATLAS refuses
to start without it), `PROXY_SECRET` / `OIDC_SESSION_SECRET` when their
feature is on, and `postgresql.auth.password` / `redis.auth.password` (or
their `existingSecret`) for the bundled services.

More than one replica requires a shared `CAPABILITY_TOKEN_SECRET` (generated
or supplied); the chart refuses to render without one. An `extraEnv` entry
may not repeat a key that `secrets.values` or `secrets.existingSecretKeys`
already sets. Empty entries in
`secrets.values` count as not set. Changing `redis.auth.password` restarts the
bundled Redis with it; the bundled PostgreSQL only reads its password when the
volume is first initialized, so change it with `ALTER USER` before updating
the chart.

Secrets are injected one `secretKeyRef` per key, so nothing else stored in a
Secret reaches the process environment (or stdio MCP servers it starts).

Generated values are read back from the release's Secret with Helm `lookup`,
which needs cluster access. On `helm upgrade` the chart refuses to render if
that Secret is missing or unreadable (deleted by hand, client-side `--dry-run`,
no RBAC to get Secrets), rather than silently replacing `MCP_TOKEN_ENCRYPTION_KEY` (stored MCP tokens
become unreadable) or the database/Redis passwords. Use `--dry-run=server` to
preview upgrades. `helm template` never sees the cluster, so GitOps tools that
render with it (Argo CD, Flux post-rendering) would generate new values on every
sync: keep `secrets.generate=false` (the default) and supply every credential
through `secrets.existingSecret`, plus `postgresql.auth.existingSecret` and
`redis.auth.existingSecret` for the bundled services. A key missing from an
existing Secret is generated normally when the chart never generated it before
(a feature turned on later); the Secret's `atlas/generated-keys` annotation
records which keys it did generate (or reused from the Secret), and an
upgrade refuses to replace one of those that was removed by hand. The record
is read from the stored Secret and only grows, so an upgrade that generates
nothing (every key supplied, or `secrets.generate` turned off) keeps it.
Recorded keys stay in the Secret when their feature is turned off or the key
is now supplied elsewhere, so going back reuses them. Set
`secrets.allowGenerateOnUpgrade=true` only to upgrade a release that never had
a chart Secret.

The render also fails, with the fix in the message, when:

- an `env` key ends in `_KEY`, `_SECRET`, `_PASSWORD`, `_TOKEN`, `_SALT`,
  `_CREDENTIALS` or `_DSN`, an `env` value is a URL with a password, or `env`
  sets the chart-managed `CHAT_HISTORY_DB_URL` / `REDIS_URL` (all would land in
  the plain ConfigMap); likewise an `extraEnv` credential that does not use
  `valueFrom.secretKeyRef` (a literal `value`, a `configMapKeyRef`);
- `FEATURE_PROXY_SECRET_ENABLED` (default on) is on with header auth and no
  `PROXY_SECRET` source, or OIDC is on with no `OIDC_SESSION_SECRET` source
  (ATLAS would reject every request, or turn OIDC off). `extraEnv` entries
  count as sources, and so do `extraEnvFrom` `secretRef`s whose Secret the
  chart can read and that hold the key. When the chart cannot read it
  (`helm template`, a Secret created later), list the keys it provides in
  `secrets.extraEnvFromKeys` (env var names, after any `prefix`);
- `postgresql.auth.password`, `username`, `database` or `redis.auth.password`
  contain characters other than letters, digits and `. _ ~ -` (they are
  embedded unescaped in the connection URLs).

A boolean `env` entry that is empty or null is dropped from the ConfigMap, so
the application default applies; the chart's own checks use the same defaults.

### Config files

The files in [`deploy/helm/files/config/`](../../deploy/helm/files/config/)
(`llmconfig.yml`, `mcp.json`, `rag-sources.json`, `compliance-levels.json`,
`splash-config.json`, `splash-screen.md`, `personas/`) are generic examples:
edit them in place, override single files with `config.files` (`--set-file`
works well), or mount your own ConfigMap with `config.existingConfigMap`. Any
file you do not provide falls back to the default packaged in the image
(`atlas/config/`), so you only ship what you change. `${VAR}` placeholders
inside the files resolve from the container environment, which is how API
keys reach `llmconfig.yml` and `rag-sources.json`.

The mount is read-only: edits through the admin UI do not persist in a
cluster. Change the files and run `helm upgrade`; pods roll automatically when
a config file, setting or chart-managed secret changes.

### Authentication

The default is header authentication behind an authenticating reverse proxy
(`FEATURE_PROXY_SECRET_ENABLED=true`): the proxy sets `X-User-Email` and sends
the generated `PROXY_SECRET` in `X-Proxy-Secret`; requests without it are
rejected. For login handled by ATLAS itself, set
`FEATURE_PROXY_SECRET_ENABLED=false`, `FEATURE_HEADER_AUTH_ENABLED=false`,
`FEATURE_OIDC_AUTH_ENABLED=true`,
`OIDC_ISSUER`, `OIDC_CLIENT_ID` and the client secret, and register
`<publicUrl>/auth/oidc/callback` with the identity provider. Header
authentication defaults to on in ATLAS and is a fallback when no OIDC session
exists, so without the proxy secret any client could claim an identity by
sending the header; the chart therefore sets `FEATURE_HEADER_AUTH_ENABLED=false`
when OIDC is on and the proxy secret is off, unless you set it yourself. With
the proxy secret off and OIDC off, the render fails unless you set
`FEATURE_HEADER_AUTH_ENABLED: "true"` explicitly, and then also requires
`networkPolicy.enabled` with `networkPolicy.ingressFrom` naming only your
header-stripping auth proxy. The bundled nginx is refused in that mode: it is
a transport proxy that forwards identity headers unchanged (so an
authenticating proxy in front of the ingress can set them) and is reachable
from inside the cluster;
with both header auth and OIDC off it fails because nobody could sign in. See
[Authentication](authentication.md).

## Scaling and shared state

One replica works with the defaults. More than one replica (or the HPA)
requires the shared state described in AGENTS.md "Horizontal Scaling", and the
chart refuses to render otherwise:

- PostgreSQL: `postgresql.enabled` (bundled) or `externalDatabase`.
- Redis: `redis.enabled` (bundled) or `externalRedis`. Use a single logical
  primary, not Redis Cluster, with `maxmemory-policy noeviction` (see
  [Session Store](session-store.md)).
- S3: `env.USE_MOCK_S3: "false"` with the `S3_*` settings, including
  `S3_ENDPOINT` (in `env` or `extraEnv`); without it ATLAS would use
  `http://localhost:9000`, which nothing in the pod serves.
- OIDC login sessions: `OIDC_SESSION_STORE` defaults to `auto`, which uses the
  chart's Redis; the chart refuses `memory` with more than one replica. Shared
  OIDC sessions need ATLAS 0.17.0 or later, so a scaled OIDC render also
  refuses an older release tag (`image.tag` or the default `appVersion`).
  Non-release tags and digests are not compared.

Per-pod paths (`/data`, `/app/runtime`, `/app/logs`) are `emptyDir` by
default (pods get `fsGroup: 10001`, so enabled claims are writable). MCP
per-user OAuth tokens (`MCP_TOKEN_STORAGE_DIR=/data/tokens`) are per replica,
and sharing them is not supported: the token store caches per process and
rewrites its file, so replicas on one `ReadWriteMany` claim would overwrite
each other's tokens. With several replicas, a user may have to authorize an
MCP server again on another replica. User feedback files can be collected
from every replica with a `ReadWriteMany` claim on `persistence.runtime`. The connection budgets in `values.yaml`
(`REDIS_MAX_CONNECTIONS`, `CHAT_HISTORY_DB_POOL_SIZE` +
`CHAT_HISTORY_DB_MAX_OVERFLOW`) are per replica; keep replicas x budget (plus
one surge replica) below `redis.maxClients` and `postgresql.maxConnections`.

## Probes and rollouts

The startup probe reads `/api/health` and admits a pod only when it is
`healthy` and, when configured, chat history and the Redis session store
answer (3 minutes for MCP discovery). Readiness and liveness use the cheap
`/api/heartbeat`, so a database blip degrades `/api/health` without removing
every replica. Rollouts add one pod at a time with `maxUnavailable: 0`, and
pods drain for `preStopSleepSeconds` before shutdown. With chat history on
DuckDB on a persistent `/data` claim (no PostgreSQL), the Deployment uses
`Recreate` instead: DuckDB's file lock admits one process, so an overlapping
new pod could never start. `helm test` fails unless `/api/health` reports
`healthy`. The `migrate` init container gets the same `extraVolumeMounts` as
ATLAS, for database CA bundles referenced by `sslrootcert`. When the strict probe
fails, its message (`kubectl describe pod`) includes the `/api/health` report,
so a stuck rollout shows which check is failing. Set
`probes.startup.strict=false` to gate on `/api/heartbeat` only.

The image tag defaults to the chart's `appVersion`, which the release workflow
(`scripts/release_bump.py apply`) sets to each released ATLAS version. The
chart's own `version` changes only when the chart does.

## HTTPS between the ingress and ATLAS

By default the pods serve plain HTTP behind the ingress controller or router. To
encrypt that hop too, put a certificate for the Service name
(`<release>-atlas.<namespace>.svc`, for example from cert-manager) in a Secret:

```yaml
tls:
  enabled: true
  secretName: atlas-server-tls   # keys tls.crt and tls.key
```

The port then serves only HTTPS, and the probes and `helm test` follow. Kubernetes updates the
mounted files after a renewal, and ATLAS uses them for new connections without a
restart. Tell the ingress controller to use HTTPS towards the Service, with its own
annotation (ingress-nginx: `nginx.ingress.kubernetes.io/backend-protocol: "HTTPS"`), or
use a Route with `tls.termination: reencrypt`, the only kind the chart accepts here. Give it
the certificate's CA as `destinationCACertificate`, unless OpenShift's service CA issued the
certificate, which the router trusts already. The bundled nginx does not support this.

`CHATUI_BACKEND_BASE_URL`, which bundled MCP servers download files from when there is no
public URL, defaults to the Service's `https` URL. They need the certificate's CA, see
[HTTPS on the ATLAS Port](configuration.md#https-on-the-atlas-port).

## OpenShift

Set `openshift.enabled=true`: the ATLAS pods never pin a UID, and the bundled
PostgreSQL/Redis drop their fixed UIDs so the restricted-v2 SCC can assign
one. Use `openshift.route.enabled` instead of (or as well as) an Ingress, and
`openshift.imageStream.enabled` to import the image and roll the Deployment
when the tag moves.

## Validating changes to the chart

```bash
bash test/helm_render_checks.sh                 # helm lint --strict + helm template matrix
./test/run_tests.sh backend                     # includes atlas/tests/test_helm_chart_sync.py
# Optional: schema-validate every render against a cluster (creates nothing)
ATLAS_HELM_DRY_RUN_CONTEXT=<context> ATLAS_HELM_DRY_RUN_NAMESPACE=<ns> bash test/helm_render_checks.sh
```

`test_helm_chart_sync.py` fails when a setting in `AppSettings` or
`.env.example` is missing from `values.yaml`, when a credential is placed in
`env`, or when a chart config file no longer loads with the server's models.
New settings and config files must be added to the chart in the same PR (see
AGENTS.md "Helm chart").
