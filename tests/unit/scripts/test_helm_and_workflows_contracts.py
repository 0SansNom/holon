from __future__ import annotations

from pathlib import Path

import pytest

try:
    import yaml  # type: ignore[import-untyped]
except ImportError:  # pragma: no cover
    yaml = None

ROOT = Path(__file__).resolve().parents[3]


@pytest.mark.unit
def test_helm_boolean_defaults_do_not_use_sprig_default_true() -> None:
    configmap = (ROOT / "deploy/helm/holon/templates/configmap.yaml").read_text(encoding="utf-8")
    assert "intelligenceEnabled | default true" not in configmap
    assert 'kindIs "invalid" .Values.intelligenceEnabled' in configmap

    netpol = (ROOT / "deploy/helm/holon/templates/networkpolicy.yaml").read_text(encoding="utf-8")
    assert "allowPublicHttps | default true" not in netpol
    assert 'kindIs "invalid" .Values.networkPolicy.intelligence.allowPublicHttps' in netpol


@pytest.mark.unit
def test_llm_nightly_uses_sync_test_datasets_target() -> None:
    raw = (ROOT / ".github/workflows/llm-nightly.yml").read_text(encoding="utf-8")
    if yaml is not None:
        data = yaml.safe_load(raw)
        assert isinstance(data, dict)
    assert "http://localhost:8003/catalog/datasets" not in raw
    assert "make sync-test-datasets" in raw


@pytest.mark.unit
def test_publish_workflow_sbom_uses_dispatch_tag() -> None:
    raw = (ROOT / ".github/workflows/publish.yml").read_text(encoding="utf-8")
    if yaml is not None:
        data = yaml.safe_load(raw)
        assert isinstance(data, dict)
        steps = data["jobs"]["images"]["steps"]
        sbom_step = next(s for s in steps if s.get("name") == "Generate SBOM")
        image = sbom_step["with"]["image"]
    else:
        lines = [line.strip() for line in raw.splitlines() if line.strip().startswith("image:")]
        assert len(lines) == 1
        image = lines[0]
    assert "inputs.tag" in image
    assert "workflow_dispatch" in image
    assert "github.ref_name" in image
