"""Schemas written by tenants or tool servers never fetch URLs or stall a worker.

An agent's ``output_schema`` used to be applied with the stock validator, which
fetched any remote ``$ref`` from inside the network (``http``, ``https`` and
``file``) and ran ``pattern`` on Python's uninterruptible backtracking ``re``.
"""

from __future__ import annotations

import http.server
import threading
import time
from collections.abc import Iterator
from types import MappingProxyType

import pytest
from jsonschema.exceptions import ValidationError

from contracts.v1 import untrusted_schemas
from contracts.v1.json_data import validate_json_schema
from contracts.v1.untrusted_schemas import (
    PatternBudgetExceeded,
    check_untrusted_schema,
    validate_with_untrusted_schema,
)

CATASTROPHIC = r"^(a|aa)+$"
EVIL_TEXT = "a" * 60 + "!"


@pytest.fixture
def internal_service() -> Iterator[tuple[str, list[str]]]:
    """A local HTTP server standing in for a metadata or internal endpoint."""
    hits: list[str] = []

    class Handler(http.server.BaseHTTPRequestHandler):
        def do_GET(self) -> None:
            hits.append(self.path)
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.end_headers()
            self.wfile.write(b'{"type": "object"}')

        def log_message(self, *_args: object) -> None:
            return

    server = http.server.HTTPServer(("127.0.0.1", 0), Handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    try:
        yield f"http://127.0.0.1:{server.server_port}", hits
    finally:
        server.shutdown()


@pytest.mark.parametrize(
    "reference",
    [
        "http://169.254.169.254/computeMetadata/v1/",
        "https://internal.example/schema.json",
        "file:///etc/passwd",
        "other.json#/defs/x",
    ],
)
def test_saving_a_schema_with_an_outside_reference_is_refused(reference) -> None:
    with pytest.raises(ValueError, match="may only point inside the schema"):
        validate_json_schema({"$ref": reference}, "output_schema")


def test_a_nested_outside_reference_is_refused_too() -> None:
    schema = {
        "type": "object",
        "properties": {"a": {"anyOf": [{"$dynamicRef": "https://x.example/s"}]}},
    }

    with pytest.raises(ValueError, match=r"\$dynamicRef may only point inside"):
        check_untrusted_schema(schema)


def test_references_inside_the_schema_still_work() -> None:
    schema = {
        "$defs": {"name": {"type": "string", "minLength": 1}},
        "type": "object",
        "properties": {"name": {"$ref": "#/$defs/name"}},
    }
    validate_json_schema(schema, "output_schema")

    validate_with_untrusted_schema({"name": "ok"}, schema)
    with pytest.raises(ValidationError):
        validate_with_untrusted_schema({"name": ""}, schema)


def test_a_stored_outside_reference_is_never_fetched(internal_service) -> None:
    """Schemas saved before the rule existed are re-checked, not fetched."""
    base_url, hits = internal_service
    stored = MappingProxyType({"$ref": f"{base_url}/latest/meta-data"})

    with pytest.raises(ValueError):
        validate_with_untrusted_schema({}, stored)

    assert hits == []


def test_property_names_are_not_mistaken_for_keywords() -> None:
    schema = {
        "type": "object",
        "properties": {
            "$ref": {"type": "string"},
            "pattern": {"type": "string"},
        },
    }
    check_untrusted_schema(schema)

    validate_with_untrusted_schema({"$ref": "x", "pattern": "("}, schema)


def test_an_invalid_pattern_is_refused_when_saved() -> None:
    with pytest.raises(ValueError, match=r"regex|regular expression"):
        validate_json_schema({"type": "string", "pattern": "("}, "output_schema")


@pytest.mark.parametrize(
    ("schema", "instance"),
    [
        ({"type": "string", "pattern": CATASTROPHIC}, EVIL_TEXT),
        (
            {"type": "object", "patternProperties": {CATASTROPHIC: {}}},
            {EVIL_TEXT: 1},
        ),
        (
            {
                "type": "object",
                "patternProperties": {CATASTROPHIC: {}},
                "additionalProperties": False,
            },
            {EVIL_TEXT: 1},
        ),
    ],
    ids=["pattern", "patternProperties", "additionalProperties"],
)
def test_a_catastrophic_pattern_stops_within_the_budget(schema, instance) -> None:
    started = time.monotonic()

    with pytest.raises(PatternBudgetExceeded):
        validate_with_untrusted_schema(instance, schema)

    assert time.monotonic() - started < 3


def test_the_budget_is_a_value_error_so_callers_report_invalid_output() -> None:
    assert issubclass(PatternBudgetExceeded, ValueError)


def test_unevaluated_properties_with_pattern_properties_is_refused() -> None:
    """jsonschema matches those with ``re`` directly, outside the budget."""
    schema = {
        "type": "object",
        "patternProperties": {"^x": {}},
        "unevaluatedProperties": False,
    }

    with pytest.raises(ValueError, match="unevaluatedProperties cannot apply where"):
        validate_json_schema(schema, "output_schema")


def test_ordinary_patterns_and_additional_properties_behave_as_before() -> None:
    schema = {
        "type": "object",
        "properties": {"id": {"type": "string", "pattern": "^[a-z]+-[0-9]+$"}},
        "patternProperties": {"^x-": {"type": "integer"}},
        "additionalProperties": False,
        "required": ["id"],
    }

    validate_with_untrusted_schema({"id": "task-12", "x-count": 3}, schema)
    for invalid in (
        {"id": "Task 12"},
        {"id": "task-12", "x-count": "three"},
        {"id": "task-12", "extra": True},
    ):
        with pytest.raises(ValidationError):
            validate_with_untrusted_schema(invalid, schema)


def test_a_reference_to_nothing_inside_the_schema_is_refused_when_saved() -> None:
    schema = {"type": "object", "properties": {"a": {"$ref": "#/$defs/missing"}}}

    with pytest.raises(ValueError, match="points to nothing inside the schema"):
        validate_json_schema(schema, "output_schema")


def test_references_resolve_against_a_nested_id_and_dynamic_anchors() -> None:
    schema = {
        "$defs": {"node": {"$dynamicAnchor": "node", "type": "object"}},
        "properties": {
            "tree": {"$dynamicRef": "#node"},
            "part": {
                "$id": "https://schemas.example/part",
                "$defs": {"name": {"type": "string"}},
                "properties": {"name": {"$ref": "#/$defs/name"}},
            },
        },
    }

    check_untrusted_schema(schema)


def test_pattern_properties_elsewhere_do_not_block_unevaluated_properties() -> None:
    schema = {
        "type": "object",
        "properties": {
            "labels": {"type": "object", "patternProperties": {"^x-": {}}},
        },
        "unevaluatedProperties": False,
    }
    check_untrusted_schema(schema)

    validate_with_untrusted_schema({"labels": {"x-a": 1}}, schema)
    with pytest.raises(ValidationError):
        validate_with_untrusted_schema({"labels": {}, "extra": 1}, schema)


@pytest.mark.parametrize(
    "schema",
    [
        {"allOf": [{"patternProperties": {"^x": {}}}], "unevaluatedProperties": False},
        {
            "$defs": {"tagged": {"patternProperties": {"^x": {}}}},
            "anyOf": [{"$ref": "#/$defs/tagged"}],
            "unevaluatedProperties": False,
        },
    ],
    ids=["allOf", "through-ref"],
)
def test_pattern_properties_at_the_same_object_still_block_it(schema) -> None:
    with pytest.raises(ValueError, match="unevaluatedProperties cannot apply where"):
        check_untrusted_schema(schema)


def test_additional_properties_true_runs_no_extra_pattern_matches(monkeypatch) -> None:
    calls = []
    original = untrusted_schemas._matches

    def counting(pattern: str, text: str) -> bool:
        calls.append(text)
        return original(pattern, text)

    monkeypatch.setattr(untrusted_schemas, "_matches", counting)
    schema = {"patternProperties": {"^x-": {}}, "additionalProperties": True}

    validate_with_untrusted_schema({"x-a": 1, "b": 2}, schema)

    assert sorted(calls) == ["b", "x-a"]  # patternProperties only, once per key
