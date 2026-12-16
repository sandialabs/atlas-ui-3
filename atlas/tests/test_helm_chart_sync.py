"""Keep the Helm chart (deploy/helm) in sync with the application settings.

Every environment variable ATLAS reads through ``AppSettings`` and every
variable documented in ``.env.example`` must be represented in
``deploy/helm/values.yaml`` (as an ``env`` key, a commented example, a
``secrets.values`` entry or the chart-managed list), and the example config
files the chart ships must load with the same models the server uses. See
AGENTS.md "Helm chart".
"""

import json
import re
from pathlib import Path

import pytest
import yaml
from pydantic import AliasChoices

from atlas.core.compliance import ComplianceLevelManager
from atlas.modules.config.models import LLMConfig, MCPConfig, RAGSourcesConfig
from atlas.modules.config.settings import AppSettings

ROOT = Path(__file__).resolve().parents[2]
CHART = ROOT / "deploy" / "helm"
VALUES = CHART / "values.yaml"
CONFIG = CHART / "files" / "config"
ENV_EXAMPLE = ROOT / ".env.example"

# Env vars whose names end like this are credentials: they belong in
# secrets.values / secrets.existingSecretKeys, never in the `env` ConfigMap.
SECRET_SUFFIXES = ("_KEY", "_SECRET", "_PASSWORD", "_TOKEN", "_SALT")


def _settings_env_names() -> set[str]:
    names = set()
    for field_name, field in AppSettings.model_fields.items():
        alias = field.validation_alias
        if isinstance(alias, str):
            names.add(alias.upper())
        elif isinstance(alias, AliasChoices):
            names.add(str(alias.choices[0]).upper())
        else:
            names.add(field_name.upper())
    return names


def _env_example_names() -> set[str]:
    text = ENV_EXAMPLE.read_text(encoding="utf-8")
    return set(re.findall(r"^#?\s?([A-Z][A-Z0-9_]+)=", text, re.MULTILINE))


def _values_text() -> str:
    return VALUES.read_text(encoding="utf-8")


def _values() -> dict:
    return yaml.safe_load(_values_text())


def _represented_names() -> set[str]:
    """Names values.yaml actually declares: `env` / `secrets.values` keys,
    active or commented out (`# NAME: ...` inside those blocks), plus the explicit "Set by the
    chart" / "Build-time only" notes above `env:`. A name that only appears
    in prose elsewhere does not count."""
    text = _values_text()
    values = _values()
    names = set(values.get("env") or {}) | set((values.get("secrets") or {}).get("values") or {})
    for block in ("env", "secrets"):
        # Commented `# NAME:` keys count only inside the `env:` / `secrets:` blocks.
        start = text.index(f"\n{block}:")
        end = re.compile(r"^[a-zA-Z]", re.MULTILINE).search(text, start + len(block) + 3)
        body = text[start:end.start() if end else len(text)]
        names |= set(re.findall(r"^\s+#\s?([A-Z][A-Z0-9_]+):", body, re.MULTILINE))
    start = text.index("# Set by the chart, not here:")
    end = text.index("\nenv:", start)
    names |= set(re.findall(r"\b([A-Z][A-Z0-9_]{2,})\b", text[start:end]))
    return names


@pytest.mark.parametrize("source", ["AppSettings", ".env.example"])
def test_every_setting_is_represented_in_helm_values(source):
    names = _settings_env_names() if source == "AppSettings" else _env_example_names()
    represented = _represented_names()
    missing = sorted(names - represented)
    assert not missing, (
        f"{len(missing)} environment variable(s) from {source} are not represented in "
        f"deploy/helm/values.yaml: {missing}. Add each one under `env` (active or as a "
        "commented `# NAME: default` line), under `secrets.values` if it is a credential, "
        "or to the chart-managed / build-time notes above `env:`. See AGENTS.md 'Helm chart'."
    )


def test_helm_env_has_no_active_secrets_or_unknown_keys():
    env = _values()["env"]
    known = _settings_env_names() | _env_example_names() | {"HOME"}
    for key, value in env.items():
        assert key in known, f"env.{key} in deploy/helm/values.yaml is not an ATLAS setting"
        assert not key.endswith(SECRET_SUFFIXES), (
            f"env.{key} looks like a credential; move it to secrets.values"
        )
        assert value is None or isinstance(value, str), (
            f"env.{key} must be a quoted string (Kubernetes env values are strings)"
        )


def test_helm_secrets_section_lists_only_credentials():
    # Every commented example under secrets.values must be a real setting.
    block = _values_text().split("\nsecrets:\n", 1)[1].split("\n  existingSecret:", 1)[0]
    listed = set(re.findall(r"#\s*([A-Z][A-Z0-9_]+):", block))
    assert listed, "secrets.values should list the credential settings as comments"
    known = _settings_env_names() | _env_example_names()
    assert listed <= known, f"unknown secret names: {sorted(listed - known)}"


def test_chart_llmconfig_loads():
    data = yaml.safe_load((CONFIG / "llmconfig.yml").read_text(encoding="utf-8"))
    config = LLMConfig(**data)
    assert config.models, "the chart should ship at least one example model"


def test_chart_mcp_config_loads():
    data = json.loads((CONFIG / "mcp.json").read_text(encoding="utf-8"))
    assert isinstance(data, dict), "mcp.json maps server names to server configs"
    MCPConfig(servers=data)


def test_chart_rag_sources_load():
    data = json.loads((CONFIG / "rag-sources.json").read_text(encoding="utf-8"))
    RAGSourcesConfig(sources=data)


def test_chart_compliance_levels_load_and_cover_components():
    manager = ComplianceLevelManager(CONFIG / "compliance-levels.json")
    assert manager.levels, "compliance-levels.json defines no levels"
    llm = yaml.safe_load((CONFIG / "llmconfig.yml").read_text(encoding="utf-8"))
    rag = json.loads((CONFIG / "rag-sources.json").read_text(encoding="utf-8"))
    declared = [
        level
        for entry in list(llm.get("models", {}).values()) + list(rag.values())
        for level in entry.get("allowed_data_classifications", [])
    ]
    for level in declared:
        assert manager.get_canonical_name(level), f"{level} is not defined in compliance-levels.json"


def test_chart_splash_and_personas_parse():
    json.loads((CONFIG / "splash-config.json").read_text(encoding="utf-8"))
    for persona in (CONFIG / "personas").glob("*.md"):
        text = persona.read_text(encoding="utf-8")
        assert text.startswith("---\n"), f"{persona.name} needs YAML front matter"
        front = yaml.safe_load(text.split("---\n", 2)[1])
        assert front.get("name"), f"{persona.name} front matter needs a name"


def test_chart_app_version_matches_release():
    """image.tag defaults to appVersion, so it must name the current release.

    scripts/release_bump.py moves both together; a hand edit to either one
    alone would deploy a different image than the release being installed.
    """
    from atlas.version import VERSION

    chart = yaml.safe_load((CHART / "Chart.yaml").read_text(encoding="utf-8"))
    assert chart["appVersion"] == VERSION, (
        f"deploy/helm/Chart.yaml appVersion {chart['appVersion']!r} != atlas/version.py {VERSION!r}"
    )
