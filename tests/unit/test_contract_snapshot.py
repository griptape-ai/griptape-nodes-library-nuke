"""Version 1 as it shipped must stay a subset of the current surface.

The snapshot is recorded once and never regenerated: overwriting it would erase the baseline.
It pins shapes only; v1's behavior is pinned by the version 1 tests in the handler suites.
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest

from tests.unit.contract_surface import current_surface

FROZEN: dict[str, Any] = json.loads((Path(__file__).parent / "fixtures" / "host_api_contract_v1.json").read_text())
CURRENT = current_surface()


def test_the_version_assumed_for_a_silent_host_is_unchanged() -> None:
    assert CURRENT["protocol_version"] == FROZEN["protocol_version"]


def test_no_supported_version_leaves_the_window() -> None:
    assert set(FROZEN["supported_protocol_versions"]) <= set(CURRENT["supported_protocol_versions"])


@pytest.mark.parametrize("enum_name", sorted(FROZEN["enums"]))
def test_no_wire_name_is_removed_or_renamed(enum_name: str) -> None:
    frozen, current = FROZEN["enums"][enum_name], CURRENT["enums"][enum_name]
    assert {key: current.get(key) for key in frozen} == frozen


@pytest.mark.parametrize("payload", sorted(FROZEN["payloads"]))
def test_no_payload_field_is_removed(payload: str) -> None:
    assert payload in CURRENT["payloads"], f"{payload} was removed or renamed"
    missing = set(FROZEN["payloads"][payload]) - set(CURRENT["payloads"][payload])
    assert not missing, f"{payload} lost {sorted(missing)}"


@pytest.mark.parametrize("payload", sorted(FROZEN["payloads"]))
def test_no_optional_field_becomes_required(payload: str) -> None:
    current = CURRENT["payloads"].get(payload, {})
    tightened = [name for name, required in FROZEN["payloads"][payload].items() if not required and current.get(name)]
    assert not tightened, f"{payload} made {tightened} required"


def test_no_new_payload_field_is_required() -> None:
    """A version 1 host never sends a field added after it shipped."""
    added = {
        payload: [
            name for name, required in fields.items() if required and name not in FROZEN["payloads"].get(payload, {})
        ]
        for payload, fields in CURRENT["payloads"].items()
    }
    assert not {payload: names for payload, names in added.items() if names}


@pytest.mark.parametrize("descriptor", ["value_descriptor_keys", "declared_parameter_keys"])
def test_no_descriptor_key_is_removed(descriptor: str) -> None:
    assert set(FROZEN[descriptor]) <= set(CURRENT[descriptor])
