"""A third example **Function** plugin — the one that closes platform's
loop ("callable from a  Function as a derived-property
computation"): where `lifetime_tier_function.py` computes a tier with
hand-written thresholds, this one asks an actually-registered scikit-
learn model (Intelligence's `POST /models/{name}/predict`, Phase F) for
the same kind of answer — a real cross-service call, not a second copy
of the same logic. Calls Intelligence with the short-lived token the
plugin sandbox hands it (`HOLON_PLUGIN_TOKEN`): plugin code never sees the
platform's signing keys.

Expects a model already registered under `MODEL_NAME` — this plugin
does not train or register anything itself, matching platform's own
"no training infrastructure" scope note; if the model isn't registered,
`call()` surfaces whatever error Intelligence's own `/predict` endpoint
returns, the same as any other unmet dependency in this build.
"""

from __future__ import annotations

import os

import httpx

from holon_common.plugin import PluginManifest

MODEL_NAME = "customer-value-classifier"


class CustomerValueModelFunction:
    manifest = PluginManifest(
        name="customer-value-model-function",
        version="1.0.0",
        plugin_type="function",
        function_name="predict_customer_value_tier",
        input_schema={
            "type": "object",
            "properties": {"lifetimeValue": {"type": "number"}},
            "required": ["lifetimeValue"],
        },
        entry_point="holon_test_plugins.customer_value_model_function:CustomerValueModelFunction",
    )

    async def call(self, **kwargs) -> dict:
        intelligence_url = os.environ["HOLON_INTELLIGENCE_URL"]
        lifetime_value = float(kwargs.get("lifetimeValue") or 0)
        token = os.environ["HOLON_PLUGIN_TOKEN"]
        async with httpx.AsyncClient(timeout=10.0) as client:
            response = await client.post(
                f"{intelligence_url}/models/{MODEL_NAME}/predict",
                headers={"Authorization": f"Bearer {token}"},
                json={"features": {"lifetimeValue": lifetime_value}},
            )
        response.raise_for_status()
        return {"mlValueTier": response.json()["prediction"]}
