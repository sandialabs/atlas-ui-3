#!/usr/bin/env python3
"""Offline checks of the Helm chart in deploy/helm.

Runs ``helm lint --strict`` and ``helm template`` (no cluster is contacted)
over the configurations operators are expected to use -- defaults, the
examples/ files, external PostgreSQL/Redis, ingress, OpenShift, nginx,
autoscaling, persistence and secrets from an existing Secret -- and asserts
the properties the chart promises: pinned images, restricted security
contexts, probes and limits on every container, secrets only in Secrets,
shared state wired the same way as deploy/kubernetes, and refusal to render a
multi-replica deployment without shared state.

Set ATLAS_HELM_DRY_RUN_CONTEXT=<kube context> (and optionally
ATLAS_HELM_DRY_RUN_NAMESPACE) to also validate every render with
``kubectl apply --dry-run=server`` against that cluster; nothing is created.

Run by test/helm_render_checks.sh (CI, on the host: the hermetic test image
has no helm). Needs python3 with PyYAML and helm 3.
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
import tempfile
from pathlib import Path
from typing import Callable, Dict, List, Optional

import yaml

ROOT = Path(__file__).resolve().parents[1]
CHART = ROOT / "deploy" / "helm"
EXAMPLES = CHART / "examples"
RELEASE = "rel"
FULL = f"{RELEASE}-atlas"
WORKLOAD_KINDS = ("Deployment", "StatefulSet")
SECRET_SUFFIXES = ("_KEY", "_SECRET", "_PASSWORD", "_TOKEN", "_SALT")

results: List[tuple] = []

# Header auth without the proxy secret is only allowed behind a NetworkPolicy
# that admits nothing but the (header-stripping) auth proxy.
ISOLATED = {"networkPolicy.enabled": True, "networkPolicy.ingressFrom[0].podSelector.matchLabels.app": "auth-proxy"}

# The two settings every install must make: the chart has no default image
# and generates no credentials unless asked. Every render below starts from
# these; a test overrides them with --set when it needs to.
REQUIRED = {"image": {"repository": "registry.example.com/atlas/atlas-ui-3"}, "secrets": {"generate": True}}


def check(name: str) -> Callable:
    def wrap(fn: Callable) -> Callable:
        try:
            fn()
            results.append((name, True, ""))
            print(f"PASSED: {name}")
        except (AssertionError, KeyError, IndexError, ValueError, TypeError, StopIteration) as exc:
            results.append((name, False, repr(exc)))
            print(f"FAILED: {name}: {exc!r}")
        return fn
    return wrap


def helm(args: List[str], expect_ok: bool = True) -> subprocess.CompletedProcess:
    proc = subprocess.run(["helm", *args], capture_output=True, text=True)
    if expect_ok and proc.returncode != 0:
        raise ValueError(f"helm {' '.join(args)} failed:\n{proc.stderr}")
    return proc


def set_args(values: Optional[Dict[str, str]], files: Optional[List[Path]], base: bool = True) -> List[str]:
    args: List[str] = ["-f", str(required_values())] if base else []
    for f in files or []:
        args += ["-f", str(f)]
    for key, value in (values or {}).items():
        args += ["--set-string" if isinstance(value, str) else "--set", f"{key}={value}"]
    return args


def render(values: Optional[Dict[str, str]] = None, files: Optional[List[Path]] = None,
           api_versions: Optional[List[str]] = None) -> List[dict]:
    extra = set_args(values, files)
    for api in api_versions or []:
        extra += ["--api-versions", api]
    out = helm(["template", RELEASE, str(CHART), "--namespace", "atlas", *extra]).stdout
    docs = [d for d in yaml.safe_load_all(out) if d]
    dry_run(out)
    return docs


def render_fails(values: Dict[str, str], message: str, extra: Optional[List[str]] = None,
                 base: bool = True) -> None:
    proc = helm(["template", RELEASE, str(CHART), *set_args(values, None, base), *(extra or [])], expect_ok=False)
    assert proc.returncode != 0, f"render with {values} should have failed"
    assert message in proc.stderr, f"expected {message!r} in: {proc.stderr}"


def dry_run(manifest: str) -> None:
    context = os.environ.get("ATLAS_HELM_DRY_RUN_CONTEXT")
    if not context:
        return
    namespace = os.environ.get("ATLAS_HELM_DRY_RUN_NAMESPACE", "default")
    # Server-side dry run validates against the cluster's schemas. OpenShift
    # kinds are skipped on clusters that do not serve them.
    docs = [d for d in yaml.safe_load_all(manifest) if d]
    keep = [d for d in docs if d["apiVersion"].split("/")[0] not in ("route.openshift.io", "image.openshift.io")]
    proc = subprocess.run(
        ["kubectl", "--context", context, "-n", namespace, "apply", "--dry-run=server", "-f", "-"],
        input=yaml.safe_dump_all(keep), capture_output=True, text=True,
    )
    if proc.returncode != 0:
        raise ValueError(f"kubectl dry-run failed:\n{proc.stderr}")


_required_file: List[Path] = []


def required_values() -> Path:
    if not _required_file:
        _required_file.append(values_file(REQUIRED))
    return _required_file[0]


def values_file(values: dict) -> Path:
    """Write values to a temporary file (for content --set cannot express)."""
    handle = tempfile.NamedTemporaryFile("w", suffix=".yaml", prefix="helm-values-", delete=False)
    with handle:
        yaml.safe_dump(values, handle)
    return Path(handle.name)


def of_kind(docs: List[dict], kind: str) -> List[dict]:
    return [d for d in docs if d["kind"] == kind]


def named(docs: List[dict], kind: str, name: str) -> dict:
    return next(d for d in docs if d["kind"] == kind and d["metadata"]["name"] == name)


def pod_specs(docs: List[dict]) -> List[dict]:
    specs = [d["spec"]["template"]["spec"] for d in docs if d["kind"] in WORKLOAD_KINDS]
    specs += [d["spec"] for d in of_kind(docs, "Pod")]
    return specs


def containers(spec: dict) -> List[dict]:
    return list(spec.get("initContainers", [])) + list(spec["containers"])


def api_deployment(docs: List[dict]) -> dict:
    return named(docs, "Deployment", f"{FULL}")


def api_env(docs: List[dict]) -> Dict[str, dict]:
    container = next(c for c in api_deployment(docs)["spec"]["template"]["spec"]["containers"] if c["name"] == "atlas")
    return {e["name"]: e for e in container.get("env", [])}


def env_configmap(docs: List[dict]) -> Dict[str, str]:
    return named(docs, "ConfigMap", f"{FULL}-env")["data"]


def assert_common(docs: List[dict], openshift: bool = False) -> None:
    """Properties every supported configuration must have."""
    for spec in pod_specs(docs):
        psc = spec.get("securityContext", {})
        assert psc.get("runAsNonRoot") is True, f"pod without runAsNonRoot: {spec['containers'][0]['name']}"
        assert psc.get("seccompProfile", {}).get("type") == "RuntimeDefault"
        if openshift:
            for field in ("runAsUser", "runAsGroup", "fsGroup"):
                assert field not in psc, f"OpenShift render pins {field}"
        assert spec.get("automountServiceAccountToken") is False
        for c in containers(spec):
            image = c["image"]
            assert not image.endswith(":latest") and (":" in image.rsplit("/", 1)[-1] or "@" in image), image
            sc = c.get("securityContext", {})
            assert sc.get("allowPrivilegeEscalation") is False, c["name"]
            assert sc.get("capabilities", {}).get("drop") == ["ALL"], c["name"]
            assert c.get("resources", {}).get("limits", {}).get("memory"), f"no memory limit: {c['name']}"
    for d in docs:
        if d["kind"] in WORKLOAD_KINDS:
            for c in d["spec"]["template"]["spec"]["containers"]:
                assert "readinessProbe" in c and "livenessProbe" in c, f"probes missing: {c['name']}"
    data = env_configmap(docs)
    for key, value in data.items():
        assert value != "", f"empty env value rendered: {key}"
        assert not key.endswith(SECRET_SUFFIXES), f"secret-looking key in ConfigMap: {key}"
    assert data["ATLAS_HOST"] == "0.0.0.0"


@check("helm lint --strict passes for defaults and every example")
def _lint() -> None:
    helm(["lint", "--strict", str(CHART), "-f", str(required_values())])
    for example in sorted(EXAMPLES.glob("*.yaml")):
        helm(["lint", "--strict", str(CHART), "-f", str(example)])


@check("defaults: one replica, bundled PostgreSQL + Redis, migrations, generated secrets")
def _defaults() -> None:
    docs = render()
    assert_common(docs)
    dep = api_deployment(docs)
    assert dep["spec"]["replicas"] == 1
    spec = dep["spec"]["template"]["spec"]
    assert [c["name"] for c in spec["initContainers"]] == ["migrate"]
    assert spec["initContainers"][0]["command"][-1] == "atlas.modules.chat_history.schema_migration"
    env = api_env(docs)
    assert env["CHAT_HISTORY_DB_URL"]["value"].startswith("postgresql://atlas:$(DB_PASSWORD)@rel-atlas-postgresql:5432/")
    assert env["REDIS_URL"]["value"] == "redis://:$(REDIS_PASSWORD)@rel-atlas-redis:6379/0"
    for key in ("MCP_TOKEN_ENCRYPTION_KEY", "CAPABILITY_TOKEN_SECRET", "PROXY_SECRET"):
        assert env[key]["valueFrom"]["secretKeyRef"]["name"] == f"{FULL}", key
    secret = named(docs, "Secret", f"{FULL}")
    assert {"MCP_TOKEN_ENCRYPTION_KEY", "CAPABILITY_TOKEN_SECRET", "PROXY_SECRET",
            "POSTGRES_PASSWORD", "REDIS_PASSWORD"} <= set(secret["data"])
    cm = env_configmap(docs)
    assert cm["SESSION_REPOSITORY_TYPE"] == "redis"
    assert cm["APP_CONFIG_DIR"] == "/app/config"
    assert cm["MCP_TOKEN_STORAGE_DIR"].startswith("/data")
    assert "CHAT_HISTORY_DB_URL" not in cm and "REDIS_URL" not in cm
    assert of_kind(docs, "StatefulSet") and named(docs, "Service", f"{FULL}-redis")
    assert not of_kind(docs, "Ingress") and not of_kind(docs, "PodDisruptionBudget")
    # Config files are mounted with subdirectories preserved.
    vol = next(v for v in spec["volumes"] if v["name"] == "config")
    paths = {i["path"] for i in vol["configMap"]["items"]}
    assert {"llmconfig.yml", "mcp.json", "rag-sources.json", "personas/general-assistant.md"} <= paths


@check("standalone off: no PostgreSQL/Redis, no migrations, heartbeat-only gating of shared state")
def _no_companions() -> None:
    docs = render({"postgresql.enabled": False, "redis.enabled": False})
    assert_common(docs)
    assert not of_kind(docs, "StatefulSet")
    spec = api_deployment(docs)["spec"]["template"]["spec"]
    assert "initContainers" not in spec
    env = api_env(docs)
    assert "CHAT_HISTORY_DB_URL" not in env and "REDIS_URL" not in env
    assert "SESSION_REPOSITORY_TYPE" not in env_configmap(docs)
    probe = spec["containers"][0]["startupProbe"]["exec"]["command"][-1]
    assert "chat_history" not in probe and "session_store" not in probe


@check("external database/redis from URL values land in the chart Secret, not the ConfigMap")
def _external_urls() -> None:
    docs = render({
        "postgresql.enabled": False, "redis.enabled": False,
        "externalDatabase.url": "postgresql://u:p@db.example.com:5432/atlas",
        "externalRedis.url": "rediss://:p@redis.example.com:6380/0",
        "replicaCount": 3, "env.USE_MOCK_S3": "false", "env.S3_ENDPOINT": "https://s3.example.com",
    })
    assert_common(docs)
    env = api_env(docs)
    assert env["CHAT_HISTORY_DB_URL"]["valueFrom"]["secretKeyRef"]["key"] == "CHAT_HISTORY_DB_URL"
    assert env["REDIS_URL"]["valueFrom"]["secretKeyRef"]["key"] == "REDIS_URL"
    secret = named(docs, "Secret", f"{FULL}")
    assert "CHAT_HISTORY_DB_URL" in secret["data"] and "REDIS_URL" in secret["data"]
    rendered = yaml.safe_dump(env_configmap(docs))
    assert "db.example.com" not in rendered and "redis.example.com" not in rendered
    assert named(docs, "PodDisruptionBudget", f"{FULL}")["spec"]["maxUnavailable"] == 1
    assert api_deployment(docs)["spec"]["replicas"] == 3


@check("examples/values-production.yaml: 3 replicas, existing Secret, OIDC, ingress TLS, network policy")
def _production() -> None:
    docs = render(files=[EXAMPLES / "values-production.yaml"])
    assert_common(docs)
    assert not of_kind(docs, "StatefulSet")
    env = api_env(docs)
    for key in ("CHAT_HISTORY_DB_URL", "REDIS_URL", "OIDC_CLIENT_SECRET", "MCP_TOKEN_ENCRYPTION_KEY"):
        assert env[key]["valueFrom"]["secretKeyRef"]["name"] == "atlas-credentials", key
    assert not of_kind(docs, "Secret"), "chart must not create a Secret when everything comes from existingSecret"
    cm = env_configmap(docs)
    assert cm["OIDC_REDIRECT_URI"] == "https://atlas.example.com/auth/oidc/callback"
    assert cm["BACKEND_PUBLIC_URL"] == "https://atlas.example.com"
    ing = named(docs, "Ingress", f"{FULL}")
    assert ing["spec"]["tls"][0]["secretName"] == "atlas-tls"
    assert ing["spec"]["rules"][0]["http"]["paths"][0]["backend"]["service"]["name"] == f"{FULL}"
    assert of_kind(docs, "NetworkPolicy")
    assert "initContainers" in api_deployment(docs)["spec"]["template"]["spec"]


@check("examples/values-openshift.yaml: Route, ImageStream trigger, no pinned UIDs")
def _openshift() -> None:
    docs = render(files=[EXAMPLES / "values-openshift.yaml"])
    assert_common(docs, openshift=True)
    route = named(docs, "Route", f"{FULL}")
    assert route["spec"]["tls"]["termination"] == "edge"
    assert route["spec"]["to"]["name"] == f"{FULL}"
    assert named(docs, "ImageStream", f"{FULL}")
    dep = api_deployment(docs)
    assert "image.openshift.io/triggers" in dep["metadata"]["annotations"]
    assert env_configmap(docs)["BACKEND_PUBLIC_URL"] == "https://atlas.apps.cluster.example.com"


@check("examples/values-dev.yaml renders")
def _dev() -> None:
    docs = render(files=[EXAMPLES / "values-dev.yaml"])
    assert_common(docs)
    sts = of_kind(docs, "StatefulSet")[0]
    assert "volumeClaimTemplates" not in sts["spec"]


@check("secrets.values and existingSecretKeys become one secretKeyRef each")
def _secrets() -> None:
    docs = render({
        "secrets.values.OPENAI_API_KEY": "sk-test-value",
        "secrets.existingSecret": "vault-synced",
        "secrets.existingSecretKeys[0]": "ANTHROPIC_API_KEY",
        "secrets.existingSecretKeys[1]": "MCP_TOKEN_ENCRYPTION_KEY",
    })
    assert_common(docs)
    env = api_env(docs)
    assert env["OPENAI_API_KEY"]["valueFrom"]["secretKeyRef"]["name"] == f"{FULL}"
    assert env["ANTHROPIC_API_KEY"]["valueFrom"]["secretKeyRef"]["name"] == "vault-synced"
    assert env["MCP_TOKEN_ENCRYPTION_KEY"]["valueFrom"]["secretKeyRef"]["name"] == "vault-synced"
    secret = named(docs, "Secret", f"{FULL}")
    assert "MCP_TOKEN_ENCRYPTION_KEY" not in secret["data"], "generated key must yield to the existing Secret"
    assert "sk-test-value" not in yaml.safe_dump(env_configmap(docs))


@check("nginx proxy + ingress + network policy: traffic goes ingress -> nginx -> ATLAS")
def _nginx() -> None:
    docs = render({"nginx.enabled": True, "ingress.enabled": True, "networkPolicy.enabled": True})
    assert_common(docs)
    ing = named(docs, "Ingress", f"{FULL}")
    assert ing["spec"]["rules"][0]["http"]["paths"][0]["backend"]["service"]["name"] == f"{FULL}-nginx"
    conf = named(docs, "ConfigMap", f"{FULL}-nginx")["data"]["default.conf"]
    assert "proxy_set_header Upgrade $http_upgrade" in conf and f"server {RELEASE}-atlas:8000" in conf
    api_policy = named(docs, "NetworkPolicy", f"{FULL}")
    sources = api_policy["spec"]["ingress"][0]["from"]
    assert any(s.get("podSelector", {}).get("matchLabels", {}).get("app.kubernetes.io/component") == "proxy" for s in sources)
    db_policy = named(docs, "NetworkPolicy", f"{FULL}-database")
    assert db_policy["spec"]["ingress"][0]["from"][0]["podSelector"]["matchLabels"]["app.kubernetes.io/component"] == "api"


@check("autoscaling, persistence and config overrides")
def _hpa_persistence() -> None:
    docs = render({
        "autoscaling.enabled": True, "env.USE_MOCK_S3": "false", "env.S3_ENDPOINT": "https://s3.example.com",
        "persistence.runtime.enabled": True, "persistence.runtime.accessModes[0]": "ReadWriteMany",
        "persistence.data.enabled": True, "persistence.data.existingClaim": "atlas-data",
    }, files=[values_file({"config": {"files": {
        "messages.txt": "Scheduled maintenance Friday",
        "mcp.json": '{"demo": {"url": "http://mcp.example.com/mcp", "groups": ["users"]}}',
    }}})])
    assert_common(docs)
    assert "replicas" not in api_deployment(docs)["spec"]
    assert named(docs, "HorizontalPodAutoscaler", f"{FULL}")["spec"]["minReplicas"] == 2
    pvcs = {p["metadata"]["name"]: p for p in of_kind(docs, "PersistentVolumeClaim")}
    assert set(pvcs) == {f"{FULL}-runtime"}, pvcs.keys()
    assert pvcs[f"{FULL}-runtime"]["spec"]["accessModes"] == ["ReadWriteMany"]
    volumes = {v["name"]: v for v in api_deployment(docs)["spec"]["template"]["spec"]["volumes"]}
    assert volumes["data"]["persistentVolumeClaim"]["claimName"] == "atlas-data"
    data = named(docs, "ConfigMap", f"{FULL}-config")["data"]
    assert data["messages.txt"] == "Scheduled maintenance Friday"
    assert json.loads(data["mcp.json"])["demo"]["url"] == "http://mcp.example.com/mcp"


@check("existing ConfigMap replaces the chart config files")
def _existing_configmap() -> None:
    docs = render({"config.existingConfigMap": "my-atlas-config"})
    assert not [d for d in of_kind(docs, "ConfigMap") if d["metadata"]["name"] == f"{FULL}-config"]
    volumes = {v["name"]: v for v in api_deployment(docs)["spec"]["template"]["spec"]["volumes"]}
    assert volumes["config"]["configMap"]["name"] == "my-atlas-config"


@check("chart refuses multi-replica renders without shared state, and conflicting settings")
def _guards() -> None:
    render_fails({"replicaCount": 2, "redis.enabled": False, "env.USE_MOCK_S3": "false"}, "shared session store")
    render_fails({"replicaCount": 2, "postgresql.enabled": False, "env.USE_MOCK_S3": "false"}, "needs PostgreSQL")
    render_fails({"replicaCount": 2}, "real S3 storage")
    render_fails({"autoscaling.enabled": True}, "real S3 storage")
    render_fails({"externalDatabase.url": "postgresql://x"}, "either postgresql.enabled or externalDatabase")
    render_fails({"externalRedis.url": "redis://x"}, "either redis.enabled or externalRedis")
    render_fails({"secrets.values.OPENAI_API_KEY": "x", "env.OPENAI_API_KEY": "x"}, "keep secrets out of env")
    render_fails({"secrets.generate": False}, "MCP_TOKEN_ENCRYPTION_KEY")


@check("review fixes: header auth off with OIDC, namespaced Redis prefix, python preStop, fsGroup, Redis restarts on password change")
def _review_fixes() -> None:
    docs = render({"env.FEATURE_OIDC_AUTH_ENABLED": "true", "env.FEATURE_PROXY_SECRET_ENABLED": "false"})
    cm = env_configmap(docs)
    assert cm["FEATURE_HEADER_AUTH_ENABLED"] == "false"
    assert cm["REDIS_KEY_PREFIX"] == f"atlas-{FULL}", cm["REDIS_KEY_PREFIX"]
    docs = render({"env.FEATURE_OIDC_AUTH_ENABLED": "true", "env.FEATURE_PROXY_SECRET_ENABLED": "false",
                   "env.FEATURE_HEADER_AUTH_ENABLED": "true", **ISOLATED})
    assert env_configmap(docs)["FEATURE_HEADER_AUTH_ENABLED"] == "true", "an explicit value must win"
    assert env_configmap(render())["FEATURE_HEADER_AUTH_ENABLED"] == "true", "validated flags are written out"
    spec = api_deployment(render())["spec"]["template"]["spec"]
    assert spec["securityContext"]["fsGroup"] == 10001
    pre_stop = spec["containers"][0]["lifecycle"]["preStop"]["exec"]["command"]
    assert pre_stop[0] == "python" and "sleep" not in pre_stop[0], pre_stop

    def redis_auth(password: str) -> str:
        d = render({"redis.auth.password": password})
        return named(d, "Deployment", f"{FULL}-redis")["spec"]["template"]["metadata"]["annotations"]["checksum/auth"]
    assert redis_auth("first-password") != redis_auth("second-password")


@check("review fixes: empty secret values are absent; existing ConfigMap items; capability secret guard")
def _review_fixes_secrets() -> None:
    docs = render(files=[values_file({"secrets": {"values": {"OPENAI_API_KEY": "", "MCP_TOKEN_ENCRYPTION_KEY": None}}})])
    env = api_env(docs)
    assert "OPENAI_API_KEY" not in env, "an empty secrets.values entry must not create a secretKeyRef"
    assert env["MCP_TOKEN_ENCRYPTION_KEY"]["valueFrom"]["secretKeyRef"]["name"] == FULL
    assert "MCP_TOKEN_ENCRYPTION_KEY" in named(docs, "Secret", FULL)["data"], "empty entry must fall back to generation"
    docs = render(files=[values_file({"config": {"existingConfigMap": "mine", "existingConfigMapItems": [
        {"key": "personas__a.md", "path": "personas/a.md"}]}})])
    vol = next(v for v in api_deployment(docs)["spec"]["template"]["spec"]["volumes"] if v["name"] == "config")
    assert vol["configMap"]["items"] == [{"key": "personas__a.md", "path": "personas/a.md"}]
    render_fails({"replicaCount": 2, "env.USE_MOCK_S3": "false", "secrets.generate": False,
                  "secrets.values.MCP_TOKEN_ENCRYPTION_KEY": "x" * 40, "secrets.values.PROXY_SECRET": "p" * 40,
                  "postgresql.auth.password": "pg", "redis.auth.password": "rd"}, "shared CAPABILITY_TOKEN_SECRET")


@check("review round 2: credential guards, flag defaults, URL-safe passwords, one generated value per render, upgrade lookup guard")
def _review_round_2() -> None:
    supplied = {"secrets.generate": False, "secrets.values.MCP_TOKEN_ENCRYPTION_KEY": "x" * 40,
                "postgresql.auth.password": "pg", "redis.auth.password": "rd"}
    render_fails({"env.OPENAI_API_KEY": "sk-x"}, "env.OPENAI_API_KEY looks like a credential")
    render_fails({"env.DB_PASSWORD": "x"}, "env.DB_PASSWORD looks like a credential")
    render_fails(supplied, "no PROXY_SECRET is supplied")
    # The app defaults FEATURE_PROXY_SECRET_ENABLED to true: an empty value is not "off".
    render_fails({**supplied, "env.FEATURE_PROXY_SECRET_ENABLED": ""}, "no PROXY_SECRET is supplied")
    render({**supplied, "env.FEATURE_PROXY_SECRET_ENABLED": "false", "env.FEATURE_HEADER_AUTH_ENABLED": "true",
            **ISOLATED})
    render({**supplied, "secrets.values.PROXY_SECRET": "p" * 40})
    render(files=[values_file({**{"secrets": {"generate": False, "values": {"MCP_TOKEN_ENCRYPTION_KEY": "x" * 40},
                                              "extraEnvFromKeys": ["PROXY_SECRET"]}},
                               "postgresql": {"auth": {"password": "pg"}}, "redis": {"auth": {"password": "rd"}},
                               "extraEnvFrom": [{"secretRef": {"name": "proxy"}}]})])
    render_fails({**supplied, "env.FEATURE_PROXY_SECRET_ENABLED": "false", "env.FEATURE_OIDC_AUTH_ENABLED": "true"},
                 "no OIDC_SESSION_SECRET is supplied")
    render_fails({"postgresql.auth.password": "p@ss"}, "postgresql.auth.password may only contain")
    render_fails({"redis.auth.password": "a/b"}, "redis.auth.password may only contain")
    render({"postgresql.auth.password": "Ok-pass_1.2~3", "redis.auth.password": "Ok-pass_1.2~3"})
    # An empty FEATURE_HEADER_AUTH_ENABLED is dropped (app default true), so OIDC still turns it off.
    cm = env_configmap(render({"env.FEATURE_OIDC_AUTH_ENABLED": "true", "env.FEATURE_PROXY_SECRET_ENABLED": "false",
                               "env.FEATURE_HEADER_AUTH_ENABLED": ""}))
    assert cm["FEATURE_HEADER_AUTH_ENABLED"] == "false", cm.get("FEATURE_HEADER_AUTH_ENABLED")
    # The Redis checksum covers the same generated password the Secret stores:
    # rendering again with that password set explicitly gives the same annotation.
    import base64

    def redis_checksum(d: List[dict]) -> str:
        return named(d, "Deployment", f"{FULL}-redis")["spec"]["template"]["metadata"]["annotations"]["checksum/auth"]
    docs = render()
    stored = base64.b64decode(named(docs, "Secret", FULL)["data"]["REDIS_PASSWORD"]).decode()
    assert redis_checksum(docs) == redis_checksum(render({"redis.auth.password": stored}))
    # An upgrade that cannot read the stored Secret must not regenerate it.
    render_fails({}, "Cannot read Secret", extra=["--is-upgrade"])
    proc = helm(["template", RELEASE, str(CHART), "--is-upgrade",
                 *set_args({**supplied, "secrets.values.PROXY_SECRET": "p" * 40}, None)])
    assert proc.returncode == 0
    probe = api_deployment(docs)["spec"]["template"]["spec"]["containers"][0]["startupProbe"]["exec"]["command"][2]
    assert "print(" in probe and "not ready" in probe
    nginx = named(render({"nginx.enabled": True}), "Deployment", f"{FULL}-nginx")
    assert "@sha256:" in nginx["spec"]["template"]["spec"]["containers"][0]["image"]


@check("review rounds 3-5: URL credentials, extraEnv credential sources, extraEnvFrom sources, null env, upgrade opt-in, generated-keys record")
def _review_round_3() -> None:
    render_fails({"env.CHAT_HISTORY_DB_URL": "postgresql://u:p@h/db"}, "env.CHAT_HISTORY_DB_URL is managed by the chart")
    render_fails({"env.REDIS_URL": "redis://h:6379/0"}, "env.REDIS_URL is managed by the chart")
    render_fails({"env.HELP_CONTENT_URL": "https://user:pw@host/help"}, "is a URL with a password")
    render({"env.HELP_CONTENT_URL": "https://host/help?ref=a@b"})
    render_fails({"env.SOME_CREDENTIALS": "x"}, "looks like a credential")
    render_fails({"extraEnv[0].name": "OPENAI_API_KEY", "extraEnv[0].value": "sk-x"}, "does not come from a Secret")
    render_fails({"extraEnv[0].name": "PROXY_SECRET", "extraEnv[0].valueFrom.configMapKeyRef.name": "cm",
                  "extraEnv[0].valueFrom.configMapKeyRef.key": "k"}, "does not come from a Secret")
    render({"extraEnv[0].name": "OPENAI_API_KEY", "extraEnv[0].valueFrom.secretKeyRef.name": "s",
            "extraEnv[0].valueFrom.secretKeyRef.key": "k"})
    no_generate = {"secrets.generate": False, "env.FEATURE_PROXY_SECRET_ENABLED": "false",
                   "env.FEATURE_HEADER_AUTH_ENABLED": "true", "postgresql.auth.password": "pg", **ISOLATED,
                   "redis.auth.password": "rd"}
    # A configMapRef cannot supply a credential; a secretRef the chart cannot
    # read counts only for the keys listed in secrets.extraEnvFromKeys.
    render_fails({**no_generate, "extraEnvFrom[0].configMapRef.name": "cm"}, "MCP_TOKEN_ENCRYPTION_KEY")
    render_fails({**no_generate, "extraEnvFrom[0].secretRef.name": "atlas-keys"}, "MCP_TOKEN_ENCRYPTION_KEY")
    render({**no_generate, "extraEnvFrom[0].secretRef.name": "atlas-keys",
            "secrets.extraEnvFromKeys[0]": "MCP_TOKEN_ENCRYPTION_KEY"})
    render_fails({**no_generate, "extraEnvFrom[0].secretRef.name": "atlas-keys",
                  "extraEnvFrom[0].prefix": "OTHER_",
                  "secrets.extraEnvFromKeys[0]": "MCP_TOKEN_ENCRYPTION_KEY"}, "MCP_TOKEN_ENCRYPTION_KEY")
    render_fails({"secrets.extraEnvFromKeys[0]": "PROXY_SECRET"}, "extraEnvFrom has no secretRef")
    # extraEnvFromKeys lists env var names, after the secretRef's prefix.
    render({**no_generate, "extraEnvFrom[0].secretRef.name": "atlas-keys", "extraEnvFrom[0].prefix": "MCP_",
            "secrets.extraEnvFromKeys[0]": "MCP_TOKEN_ENCRYPTION_KEY"})
    render(files=[values_file({"env": None})])
    render_fails({}, "Set secrets.allowGenerateOnUpgrade=true only", extra=["--is-upgrade"])
    assert helm(["template", RELEASE, str(CHART), "--is-upgrade", "-f", str(required_values()),
                 "--set", "secrets.allowGenerateOnUpgrade=true"]).returncode == 0

    # The Secret records which keys the chart generated (the upgrade guard reads it back).
    secret = next(d for d in render() if d["kind"] == "Secret")
    recorded = secret["metadata"]["annotations"]["atlas/generated-keys"].split(",")
    assert recorded == sorted(["CAPABILITY_TOKEN_SECRET", "MCP_TOKEN_ENCRYPTION_KEY", "POSTGRES_PASSWORD",
                               "PROXY_SECRET", "REDIS_PASSWORD"]), recorded
    secret = next(d for d in render({"redis.auth.password": "supplied"}) if d["kind"] == "Secret")
    assert "REDIS_PASSWORD" not in secret["metadata"]["annotations"]["atlas/generated-keys"]


@check("review round 6: no default image, opt-in generation, gated bundled passwords, header auth without proxy secret, S3 endpoint")
def _review_round_6() -> None:
    # The chart's own defaults do not render: no image, no generated credentials.
    render_fails({}, "image.repository is required", base=False)
    render_fails({"image.repository": "quay.io/your-org/atlas-ui-3"}, "image.repository is required", base=False)
    render_fails({"image.repository": "registry.example.com/atlas"}, "MCP_TOKEN_ENCRYPTION_KEY", base=False)
    keys = {"secrets.generate": False, "secrets.values.MCP_TOKEN_ENCRYPTION_KEY": "x" * 40,
            "secrets.values.PROXY_SECRET": "p" * 40}
    # Without generation the bundled services need a supplied password.
    render_fails({**keys, "redis.auth.password": "rd"}, "bundled PostgreSQL needs a password")
    render_fails({**keys, "postgresql.auth.password": "pg"}, "bundled Redis needs a password")
    docs = render({**keys, "postgresql.auth.existingSecret": "pg", "redis.auth.existingSecret": "rd"})
    secret = named(docs, "Secret", FULL)
    assert set(secret["data"]) == {"MCP_TOKEN_ENCRYPTION_KEY", "PROXY_SECRET"}, set(secret["data"])
    assert "atlas/generated-keys" not in secret["metadata"]["annotations"], "nothing was generated"
    # Proxy secret off, OIDC off: header identity must be accepted explicitly.
    render_fails({"env.FEATURE_PROXY_SECRET_ENABLED": "false"}, "would trust the X-User-Email header")
    header_only = {"env.FEATURE_PROXY_SECRET_ENABLED": "false", "env.FEATURE_HEADER_AUTH_ENABLED": "true"}
    cm = env_configmap(render({**header_only, **ISOLATED}))
    # ...and then only behind a NetworkPolicy naming the proxy, without the bundled nginx.
    render_fails(header_only, "set networkPolicy.enabled=true")
    render_fails({**header_only, "networkPolicy.enabled": True}, "set networkPolicy.enabled=true")
    render_fails({**header_only, **ISOLATED, "nginx.enabled": True}, "cannot use the bundled nginx")
    assert cm["FEATURE_HEADER_AUTH_ENABLED"] == "true"
    render_fails({"env.FEATURE_HEADER_AUTH_ENABLED": "false"}, "no way to sign anyone in")
    # Scaled deployments need a real S3 endpoint, in env or extraEnv.
    scaled = {"replicaCount": 2, "env.USE_MOCK_S3": "false"}
    render_fails(scaled, "shared S3 endpoint")
    render({**scaled, "env.S3_ENDPOINT": "https://s3.example.com"})
    render({**scaled, "extraEnv[0].name": "S3_ENDPOINT", "extraEnv[0].value": "https://s3.example.com"})
    # OIDC login sessions must be shared too (#1293): "memory" is one replica only.
    oidc = {**scaled, "env.S3_ENDPOINT": "https://s3.example.com", "env.FEATURE_OIDC_AUTH_ENABLED": "true",
            "env.FEATURE_PROXY_SECRET_ENABLED": "false", "image.tag": "0.17.0"}
    render_fails({**oidc, "env.OIDC_SESSION_STORE": "memory"}, "shared login sessions")
    render_fails({**oidc, "env.OIDC_SESSION_STORE": " Memory "}, "shared login sessions")
    # Shared OIDC sessions need 0.17.0+ (#1293); non-release tags and digests are not compared.
    render_fails({**oidc, "image.tag": "0.16.0"}, "needs ATLAS 0.17.0 or later")
    render_fails({**oidc, "image.tag": "v0.16.2"}, "needs ATLAS 0.17.0 or later")
    render({**oidc, "image.tag": "0.17.0"})
    render({**oidc, "image.tag": "main-571d256"})
    cm = env_configmap(render(oidc))
    assert cm["SESSION_REPOSITORY_TYPE"] == "redis" and cm["OIDC_SESSION_STORE"] == "auto", "auto must resolve to Redis"


@check("review round 6: credentials from extraEnv / extraEnvFrom are never generated over")
def _review_round_6_precedence() -> None:
    by_ref = {"extraEnv[0].name": "PROXY_SECRET", "extraEnv[0].valueFrom.secretKeyRef.name": "proxy",
              "extraEnv[0].valueFrom.secretKeyRef.key": "secret"}
    docs = render(by_ref)
    assert "PROXY_SECRET" not in named(docs, "Secret", FULL)["data"]
    container = next(c for c in api_deployment(docs)["spec"]["template"]["spec"]["containers"] if c["name"] == "atlas")
    refs = [e for e in container["env"] if e["name"] == "PROXY_SECRET"]
    assert len(refs) == 1 and refs[0]["valueFrom"]["secretKeyRef"]["name"] == "proxy", refs
    docs = render({"extraEnvFrom[0].secretRef.name": "atlas-keys",
                   "secrets.extraEnvFromKeys[0]": "MCP_TOKEN_ENCRYPTION_KEY",
                   "secrets.extraEnvFromKeys[1]": "PROXY_SECRET"})
    env = api_env(docs)
    assert "MCP_TOKEN_ENCRYPTION_KEY" not in env and "PROXY_SECRET" not in env, "chart env would win over envFrom"
    data = named(docs, "Secret", FULL)["data"]
    assert "MCP_TOKEN_ENCRYPTION_KEY" not in data and "CAPABILITY_TOKEN_SECRET" in data
    render_fails({"secrets.values.OPENAI_API_KEY": "sk", "extraEnv[0].name": "OPENAI_API_KEY",
                  "extraEnv[0].valueFrom.secretKeyRef.name": "s", "extraEnv[0].valueFrom.secretKeyRef.key": "k"},
                 "keep one source")


@check("PR #1298 review: guarded settings win over extraEnv/extraEnvFrom, names, DuckDB rollout, migrate mounts, helm test")
def _review_pr1298() -> None:
    # The chart ConfigMap is the last envFrom source; the validated settings are always in it.
    docs = render({"extraEnvFrom[0].configMapRef.name": "site-env"})
    container = next(c for c in api_deployment(docs)["spec"]["template"]["spec"]["containers"] if c["name"] == "atlas")
    assert container["envFrom"][-1]["configMapRef"]["name"] == f"{FULL}-env", container["envFrom"]
    cm = env_configmap(docs)
    for key, value in {"FEATURE_PROXY_SECRET_ENABLED": "true", "FEATURE_OIDC_AUTH_ENABLED": "false",
                       "USE_MOCK_S3": "true", "OIDC_SESSION_STORE": "auto"}.items():
        assert cm[key] == value, (key, cm.get(key))
    assert env_configmap(render({"env.USE_MOCK_S3": " TRUE "}))["USE_MOCK_S3"] == "true"
    for name in ("USE_MOCK_S3", "OIDC_SESSION_STORE", "FEATURE_PROXY_SECRET_ENABLED", "REDIS_URL"):
        render_fails({"extraEnv[0].name": name, "extraEnv[0].value": "x"}, "a setting the chart validates")
    render_fails({"extraEnv[0].name": "SEARCH_BACKEND_URL", "extraEnv[0].value": "https://u:pw@search.example.com"},
                 "is a URL with a password")
    # Companion names keep their suffix under a 63-character fullname.
    long_name = "a" * 63
    docs = render({"fullnameOverride": long_name, "nginx.enabled": True})
    services = sorted(d["metadata"]["name"] for d in of_kind(docs, "Service"))
    assert len(set(services)) == len(services) == 4 and all(len(n) <= 63 for n in services), services
    assert any(n.endswith("-postgresql") for n in services) and any(n.endswith("-redis") for n in services)
    # DuckDB history on a persistent volume cannot overlap pods during a rollout.
    duck = {"postgresql.enabled": False, "persistence.data.enabled": True}
    assert api_deployment(render(duck))["spec"]["strategy"] == {"type": "Recreate"}
    assert api_deployment(render())["spec"]["strategy"]["type"] == "RollingUpdate"
    # Migrations see the same extra mounts (database CA bundles).
    docs = render(files=[values_file({"extraVolumes": [{"name": "db-ca", "secret": {"secretName": "db-ca"}}],
                                      "extraVolumeMounts": [{"name": "db-ca", "mountPath": "/etc/db-ca"}]})])
    migrate = api_deployment(docs)["spec"]["template"]["spec"]["initContainers"][0]
    assert {"name": "db-ca", "mountPath": "/etc/db-ca"} in migrate["volumeMounts"], migrate["volumeMounts"]
    # Chart-managed names are refused in secret sources too, and the session store is checked.
    render_fails({"secrets.values.DB_PASSWORD": "x"}, "is a setting the chart validates or manages")
    render_fails({"secrets.existingSecret": "s", "secrets.existingSecretKeys[0]": "PORT"},
                 "is a setting the chart validates or manages")
    render_fails({"env.OIDC_SESSION_STORE": "redsi"}, "is not one of auto, memory, redis")
    render_fails({"env.OIDC_SESSION_STORE": "redis", "redis.enabled": False}, "needs the shared Redis")
    render({"env.OIDC_SESSION_STORE": " Redis "})
    render_fails({"env.OIDC_SESSION_STORE": "   "}, "is not one of auto, memory, redis")
    render_fails({"env.SESSION_REPOSITORY_TYPE": "redis", "redis.enabled": False}, "needs Redis: set redis.enabled")
    render_fails({"env.SESSION_REPOSITORY_TYPE": "postgres"}, "is not memory or redis")
    render({"env.SESSION_REPOSITORY_TYPE": "memory", "redis.enabled": False})
    # helm test fails a degraded deployment.
    test_pod = next(d for d in render() if d["kind"] == "Pod")
    assert 'status != "healthy"' in test_pod["spec"]["containers"][0]["command"][-1]


@check("workspaces without chat history still get migrations, a strict user_data probe and DuckDB Recreate (issue #1306)")
def _workspaces_without_chat_history() -> None:
    only_ws = {"env.FEATURE_CHAT_HISTORY_ENABLED": "false", "env.FEATURE_WORKSPACES_ENABLED": "true"}
    docs = render(only_ws)
    spec = api_deployment(docs)["spec"]["template"]["spec"]
    assert spec["initContainers"][0]["command"][-1] == "atlas.modules.chat_history.schema_migration"
    probe = spec["containers"][0]["startupProbe"]["exec"]["command"][-1]
    assert '.get("user_data") == "ok"' in probe and '.get("chat_history") == "ok"' not in probe, probe
    assert env_configmap(docs)["FEATURE_WORKSPACES_ENABLED"] == "true"
    # Neither feature: no migrations. Chat history alone: no user_data gate.
    neither = render({"env.FEATURE_CHAT_HISTORY_ENABLED": "false"})
    assert "initContainers" not in api_deployment(neither)["spec"]["template"]["spec"]
    history_only = api_deployment(render())["spec"]["template"]["spec"]["containers"][0]["startupProbe"]["exec"]["command"][-1]
    assert '.get("chat_history") == "ok"' in history_only and "user_data" not in history_only
    # DuckDB workspaces on a volume cannot overlap pods; multi-replica needs PostgreSQL.
    duck = {**only_ws, "postgresql.enabled": False, "persistence.data.enabled": True}
    assert api_deployment(render(duck))["spec"]["strategy"] == {"type": "Recreate"}
    render_fails({**only_ws, "replicaCount": 2, "postgresql.enabled": False, "env.USE_MOCK_S3": "false"},
                 "chat history or workspaces needs PostgreSQL")


@check("tls: Secret mounted, probes and helm test over HTTPS, refused without a Secret, with nginx or through env")
def _server_tls() -> None:
    tls = {"tls.enabled": True, "tls.secretName": "atlas-server-tls"}
    docs = render(tls)
    assert_common(docs)
    cm = env_configmap(docs)
    assert cm["ATLAS_TLS_CERT_FILE"] == "/etc/atlas/tls/tls.crt" and cm["ATLAS_TLS_KEY_FILE"] == "/etc/atlas/tls/tls.key"
    spec = api_deployment(docs)["spec"]["template"]["spec"]
    atlas = spec["containers"][0]
    assert {"name": "server-tls", "mountPath": "/etc/atlas/tls", "readOnly": True} in atlas["volumeMounts"]
    assert {"name": "server-tls", "secret": {"secretName": "atlas-server-tls"}} in spec["volumes"]
    for probe in ("readinessProbe", "livenessProbe"):
        assert atlas[probe]["httpGet"]["scheme"] == "HTTPS"
    assert "https://127.0.0.1" in atlas["startupProbe"]["exec"]["command"][-1]
    relaxed = api_deployment(render({**tls, "probes.startup.strict": False}))["spec"]["template"]["spec"]["containers"][0]
    assert relaxed["startupProbe"]["httpGet"]["scheme"] == "HTTPS"
    test_pod = next(d for d in docs if d["kind"] == "Pod")
    assert f'"https://{FULL}:8000"' in test_pod["spec"]["containers"][0]["command"][-1]
    assert cm["CHATUI_BACKEND_BASE_URL"].startswith(f"https://{FULL}.") and cm["CHATUI_BACKEND_BASE_URL"].endswith(".svc:8000")
    own = env_configmap(render({**tls, "env.CHATUI_BACKEND_BASE_URL": "https://files.example.com"}))
    assert own["CHATUI_BACKEND_BASE_URL"] == "https://files.example.com"
    # Off: nothing of it is rendered.
    plain = render()
    assert not {"ATLAS_TLS_CERT_FILE", "CHATUI_BACKEND_BASE_URL"} & set(env_configmap(plain))
    # ... except to override an extraEnvFrom source (the ConfigMap comes last), which the probes would not follow.
    cm = env_configmap(render({"extraEnvFrom[0].secretRef.name": "site-env"}))
    assert cm["ATLAS_TLS_CERT_FILE"] == "" and cm["ATLAS_TLS_KEY_FILE"] == ""
    assert "scheme" not in api_deployment(plain)["spec"]["template"]["spec"]["containers"][0]["readinessProbe"]["httpGet"]
    render_fails({"tls.enabled": True}, "tls.enabled needs tls.secretName")
    render_fails({**tls, "nginx.enabled": True}, "does not work with the bundled nginx")
    render_fails({"env.ATLAS_TLS_CERT_FILE": "/x"}, "Set tls.enabled and tls.secretName")
    route = {**tls, "openshift.route.enabled": True}
    needs_reencrypt = "tls.enabled needs openshift.route.tls.termination=reencrypt"
    render_fails(route, needs_reencrypt)  # edge is the default
    for termination in ("", "passthrough"):  # OpenShift refuses passthrough with the chart's path
        render_fails({**route, "openshift.route.tls.termination": termination}, needs_reencrypt)
    render({**route, "openshift.route.tls.termination": "reencrypt"})


def main() -> int:
    total = len(results)
    failed = [r for r in results if not r[1]]
    print(f"\n{total - len(failed)}/{total} Helm chart checks passed")
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
