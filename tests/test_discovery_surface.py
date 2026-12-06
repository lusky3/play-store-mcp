"""Guard the Google API surface the client relies on.

The bundled Android Publisher discovery document (shipped inside
``google-api-python-client``) is the definition ``build()`` uses at runtime.
These tests fail if the pinned library drifts behind the live API, or if
``client.py`` calls a method the definition does not have or has deprecated.
"""

import json
import re
from importlib import resources
from pathlib import Path

import pytest

CLIENT_SOURCE = Path(__file__).parent.parent / "src" / "play_store_mcp" / "client.py"

# service.<resource>()[.<sub>()...].<method>( -- chains may span lines.
CHAIN_PATTERN = re.compile(r"service\s*\.\s*(\w+)\(\)((?:\s*\.\s*\w+\(\))*)\s*\.\s*(\w+)\(")
SEGMENT_PATTERN = re.compile(r"\.\s*(\w+)\(\)")


def _load_discovery() -> dict:
    document = (
        resources.files("googleapiclient")
        .joinpath("discovery_cache", "documents", "androidpublisher.v3.json")
        .read_text(encoding="utf-8")
    )
    return json.loads(document)


def _flatten_methods(resource: dict, prefix: str = "") -> dict[str, dict]:
    """Map dotted ``resource.sub.method`` names to their method definitions."""
    methods: dict[str, dict] = {}
    for method_name, definition in resource.get("methods", {}).items():
        methods[f"{prefix}{method_name}"] = definition
    for name, child in resource.get("resources", {}).items():
        methods.update(_flatten_methods(child, f"{prefix}{name}."))
    return methods


def _client_chains() -> set[str]:
    source = CLIENT_SOURCE.read_text(encoding="utf-8")
    chains: set[str] = set()
    for match in CHAIN_PATTERN.finditer(source):
        first, middle, method = match.groups()
        segments = [first, *SEGMENT_PATTERN.findall(middle), method]
        chains.add(".".join(segments))
    return chains


@pytest.fixture(scope="module")
def bundled_methods() -> dict[str, dict]:
    return _flatten_methods(_load_discovery())


def test_bundled_discovery_has_subscriptionsv2_offer_and_plan_methods(
    bundled_methods: dict[str, dict],
) -> None:
    expected = {
        "purchases.subscriptionsv2.activateoffertargeting",
        "purchases.subscriptionsv2.deactivateoffertargeting",
        "purchases.subscriptionsv2.scheduleplantransition",
        "purchases.subscriptionsv2.cancelplantransition",
    }
    missing = sorted(expected - bundled_methods.keys())
    assert not missing, f"Bundled discovery document is missing: {missing}"


def test_every_client_call_chain_exists_in_bundled_discovery(
    bundled_methods: dict[str, dict],
) -> None:
    chains = _client_chains()
    assert chains, "No service call chains found in client.py; the pattern is stale"
    unknown = sorted(chains - bundled_methods.keys())
    assert not unknown, f"client.py calls methods absent from the bundled API: {unknown}"


def test_no_client_call_uses_a_deprecated_method(
    bundled_methods: dict[str, dict],
) -> None:
    deprecated = sorted(
        chain
        for chain in _client_chains()
        if bundled_methods.get(chain, {}).get("deprecated") is True
    )
    assert not deprecated, f"client.py calls deprecated API methods: {deprecated}"
