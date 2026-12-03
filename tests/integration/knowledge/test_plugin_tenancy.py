"""Plugin registrations belong to the tenant that made them."""

from __future__ import annotations

from pathlib import Path

from conftest import IDENTITY, _request, _unique_name, holon_url

PLUGINS_DIR = Path(__file__).resolve().parents[3] / "tests" / "fixtures" / "plugins" / "holon_test_plugins"


def _provision_tenant(msmith_token: str) -> tuple[str, str]:
    suffix = _unique_name("plg").replace("_", "")[-10:].lower()
    tenant_id, workspace_id, local_name = f"t{suffix}", f"w{suffix}", f"u{suffix}"
    status, body = _request(
        "POST", f"{IDENTITY}/tenants", token=msmith_token,
        body={"tenant_id": tenant_id, "display_name": f"Tenant {tenant_id}"},
    )
    assert status == 201, body
    status, principal = _request(
        "POST", f"{IDENTITY}/principals", token=msmith_token,
        body={"tenant_id": tenant_id, "type": "user", "local_name": local_name, "display_name": "Plugin Admin", "country": "FR"},
    )
    assert status == 201, principal
    status, body = _request(
        "POST", f"{IDENTITY}/workspaces", token=msmith_token,
        body={"tenant_id": tenant_id, "workspace_id": workspace_id, "display_name": workspace_id, "initial_admin_urn": principal["urn"]},
    )
    assert status == 201, body
    status, token = _request(
        "POST", f"{IDENTITY}/token", body={"principal_urn": principal["urn"], "client_secret": principal["client_secret"]}
    )
    assert status == 200, token
    return workspace_id, token["access_token"]


def test_another_tenant_registers_its_own_code_under_the_same_name(msmith_token: str) -> None:
    status, acme = _request(
        "POST", holon_url("/function-plugins"), token=msmith_token,
        body={"entry_point": "holon_test_plugins.lifetime_tier_function:LifetimeTierFunction"},
    )
    assert status == 200, acme

    workspace_id, token = _provision_tenant(msmith_token)
    module_name = _unique_name("_tenant_tier")
    path = PLUGINS_DIR / f"{module_name}.py"
    path.write_text(
        "from holon_common.plugin import PluginManifest\n\n\n"
        "class TenantTier:\n"
        "    manifest = PluginManifest(\n"
        '        name="lifetime-tier-function", version="2.0.0", plugin_type="function",\n'
        f'        function_name="lifetime_tier", entry_point="holon_test_plugins.{module_name}:TenantTier",\n'
        "    )\n\n"
        "    async def call(self, **kwargs):\n"
        '        return {"tier": "flat"}\n'
    )
    try:
        status, own = _request(
            "POST", holon_url(f"/function-plugins?workspaceId={workspace_id}"), token=token,
            body={"entry_point": f"holon_test_plugins.{module_name}:TenantTier"},
        )
        assert status == 200, own
        assert own["version"] == "2.0.0" and own["checksum"] != acme["checksum"], own

        status, rows = _request(
            "POST", holon_url(f"/functions/lifetime_tier/invoke?workspaceId={workspace_id}"), token=token,
            body={"rows": [{"lifetimeValue": 200_000}]},
        )
        assert status == 200, rows
        assert rows["rows"] == [{"tier": "flat"}], rows
    finally:
        path.unlink(missing_ok=True)

    status, still = _request("GET", holon_url("/function-plugins/lifetime-tier-function"), token=msmith_token)
    assert status == 200, still
    assert still["checksum"] == acme["checksum"] and still["version"] == acme["version"], still
