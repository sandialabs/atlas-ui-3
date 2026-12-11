# ATLAS Helm chart

Deploys ATLAS (API + web UI on one port) to Kubernetes or OpenShift, with
optional bundled PostgreSQL and Redis. Full guide:
[docs/admin/helm-chart.md](../../docs/admin/helm-chart.md).

```bash
helm upgrade --install atlas deploy/helm -n atlas --create-namespace \
  --set image.repository=registry.example.com/atlas/atlas-ui-3 \
  --set image.tag=0.16.0 \
  --set secrets.generate=true \
  --set secrets.values.OPENAI_API_KEY=sk-...
helm test atlas -n atlas
```

## Where to change what

| To change | Edit |
|-----------|------|
| Image, replicas, resources | `image`, `replicaCount`, `resources` in `values.yaml` |
| How users reach ATLAS | `publicUrl`, `ingress` or `openshift.route` |
| Any ATLAS setting | `env` in `values.yaml` (every setting is listed, grouped, with its default) |
| API keys and other credentials | `secrets.existingSecret` + `secrets.existingSecretKeys`, or `secrets.values` |
| Models, MCP servers, RAG sources, compliance levels, splash, personas | `files/config/` (or `config.files` / `config.existingConfigMap`) |
| Database / session store | `postgresql` / `externalDatabase`, `redis` / `externalRedis` |
| Files | `env.USE_MOCK_S3: "false"` + `env.S3_*`, `S3_ACCESS_KEY`/`S3_SECRET_KEY` as secrets |
| OpenShift | `openshift.enabled`, `openshift.route`, `openshift.imageStream` |

Examples: [`examples/values-dev.yaml`](examples/values-dev.yaml),
[`examples/values-openshift.yaml`](examples/values-openshift.yaml),
[`examples/values-production.yaml`](examples/values-production.yaml).

## Layout

```
deploy/helm/
  Chart.yaml            chart metadata (appVersion = ATLAS release)
  values.yaml           all settings, documented inline
  files/config/         example config files mounted at /app/config
  templates/            Deployment, Service, ConfigMaps, Secret, PostgreSQL,
                        Redis, Ingress, Route, ImageStream, HPA, PDB,
                        NetworkPolicies, optional nginx, helm test
  examples/             values files for common deployments (not packaged)
```

## Defaults worth knowing

- Images are pinned (no `latest`), `imagePullPolicy: IfNotPresent`.
- Pods run as non-root with `RuntimeDefault` seccomp, no privilege escalation,
  all capabilities dropped, and no service account token.
- `image.repository` has no default: the render fails until you set it.
- Header authentication behind a proxy that sends `PROXY_SECRET` is on by
  default; switch to OIDC for login handled by ATLAS. With the proxy secret
  off, the chart refuses to trust the identity header unless you say so.
- More than one replica requires PostgreSQL, Redis and real S3; the chart
  fails to render otherwise.
- The chart Secret and PersistentVolumeClaims are kept on `helm uninstall`
  (`helm.sh/resource-policy: keep`); delete them by hand to start over.
- `secrets.generate` is off: supply every credential, or opt in to generated
  keys and bundled-service passwords for `helm install/upgrade` (never with
  `helm template`/GitOps renders, which cannot read them back). See
  docs/admin/helm-chart.md "Secrets".
- `appVersion` is bumped by the release workflow, so the default image tag
  follows the latest ATLAS release.

## Keeping the chart current

Every environment variable and config file ATLAS reads must be represented
here (AGENTS.md "Helm chart"). `atlas/tests/test_helm_chart_sync.py` enforces
it and `bash test/helm_render_checks.sh` lints and renders the chart across
configurations.
