"""Check and apply JSON Schemas that tenants or remote tool servers wrote.

An agent's output schema, a workflow's schemas and an imported tool's input schema
are written by someone other than Weaves, then applied by a worker every tenant
shares. Two properties of the stock ``jsonschema`` validator make that unsafe:

* It fetches any ``$ref`` it cannot resolve locally, over ``http(s)`` or ``file``,
  from inside the network (server-side request forgery). Here no reference is
  ever retrieved: a schema may point only inside itself.
* It runs ``pattern`` and ``patternProperties`` with Python's backtracking ``re``,
  which cannot be interrupted, so one pattern can stall a worker for hours. Here
  patterns run on the ``regex`` engine under a time budget per validation.

Saving a schema calls :func:`check_untrusted_schema`; applying one calls
:func:`validate_with_untrusted_schema`, which re-checks, so schemas stored before
these rules existed are held to them too.
"""

from __future__ import annotations

import time
from collections.abc import Iterator, Mapping
from contextvars import ContextVar
from typing import Any

import regex
from jsonschema import Draft202012Validator, validators
from jsonschema.exceptions import SchemaError, ValidationError
from referencing import Registry
from referencing.exceptions import Unresolvable

from contracts.v1.json_data import thaw_json_value

PATTERN_BUDGET_SECONDS = 1.0
"""Total time every pattern match of one validation may take together."""

_NO_RETRIEVAL: Registry[Any] = Registry()
_deadline: ContextVar[float] = ContextVar("untrusted_schema_deadline")

_SUBSCHEMA_KEYWORDS = (
    "additionalProperties",
    "contains",
    "contentSchema",
    "else",
    "if",
    "items",
    "not",
    "propertyNames",
    "then",
    "unevaluatedItems",
    "unevaluatedProperties",
)
_SUBSCHEMA_LIST_KEYWORDS = ("allOf", "anyOf", "oneOf", "prefixItems")
_SUBSCHEMA_MAP_KEYWORDS = (
    "$defs",
    "definitions",
    "dependentSchemas",
    "patternProperties",
    "properties",
)


class PatternBudgetExceeded(ValueError):
    """The schema's patterns used up the validation's time budget."""

    def __init__(self) -> None:
        """Say what ran out, without the pattern or the instance."""
        super().__init__("the schema's patterns took too long to evaluate")


def check_untrusted_schema(schema: Any) -> None:
    """Refuse a schema that is invalid or that could not be applied safely.

    Raises ``ValueError`` with a message that says what to change.
    """
    try:
        Draft202012Validator.check_schema(schema)
    except SchemaError as exc:
        raise ValueError(f"must be a valid JSON Schema: {exc.message}") from exc
    uses_pattern_properties = False
    uses_unevaluated_properties = False
    for subschema in _subschemas(schema):
        for keyword in ("$ref", "$dynamicRef"):
            reference = subschema.get(keyword)
            if reference is not None and not str(reference).startswith("#"):
                raise ValueError(
                    f"{keyword} may only point inside the schema (start with '#'), "
                    f"not to {reference!r}"
                )
        if "pattern" in subschema:
            _compile(subschema["pattern"])
        for name in subschema.get("patternProperties", {}):
            _compile(name)
        uses_pattern_properties |= "patternProperties" in subschema
        uses_unevaluated_properties |= "unevaluatedProperties" in subschema
    if uses_pattern_properties and uses_unevaluated_properties:
        raise ValueError(
            "unevaluatedProperties cannot be combined with patternProperties; "
            "use additionalProperties instead"
        )


def validate_with_untrusted_schema(instance: Any, schema: Any) -> None:
    """Validate ``instance``; raise ``ValidationError`` if it does not conform.

    Raises ``ValueError`` if the schema itself breaks the rules above, cannot
    resolve one of its own references, or its patterns run out of time
    (``PatternBudgetExceeded``).
    """
    schema = thaw_json_value(schema)  # stored schemas are frozen read-only views
    check_untrusted_schema(schema)
    token = _deadline.set(time.monotonic() + PATTERN_BUDGET_SECONDS)
    try:
        _BoundedValidator(schema, registry=_NO_RETRIEVAL).validate(instance)
    except Unresolvable as exc:
        raise ValueError("a $ref in the schema points to nothing inside it") from exc
    finally:
        _deadline.reset(token)


def _subschemas(schema: Any) -> Iterator[Mapping[str, Any]]:
    """Yield the schema and every schema nested in it, never instance data."""
    if not isinstance(schema, Mapping):
        return
    yield schema
    for keyword in _SUBSCHEMA_KEYWORDS:
        yield from _subschemas(schema.get(keyword))
    for keyword in _SUBSCHEMA_LIST_KEYWORDS:
        nested = schema.get(keyword)
        for item in nested if isinstance(nested, list) else ():
            yield from _subschemas(item)
    for keyword in _SUBSCHEMA_MAP_KEYWORDS:
        nested = schema.get(keyword)
        for item in nested.values() if isinstance(nested, Mapping) else ():
            yield from _subschemas(item)


def _compile(pattern: Any) -> None:
    try:
        regex.compile(pattern)
    except (regex.error, TypeError) as exc:
        message = f"pattern {pattern!r} is not a valid regular expression"
        raise ValueError(message) from exc


def _matches(pattern: str, text: str) -> bool:
    remaining = _deadline.get() - time.monotonic()
    if remaining <= 0:
        raise PatternBudgetExceeded
    try:
        return (
            regex.search(pattern, text, timeout=remaining, concurrent=True) is not None
        )
    except TimeoutError as exc:
        raise PatternBudgetExceeded from exc


def _pattern(
    validator: Any, pattern: str, instance: Any, schema: Any
) -> Iterator[ValidationError]:
    if validator.is_type(instance, "string") and not _matches(pattern, instance):
        yield ValidationError(f"{instance!r} does not match {pattern!r}")


def _pattern_properties(
    validator: Any, pattern_properties: Mapping[str, Any], instance: Any, schema: Any
) -> Iterator[ValidationError]:
    if not validator.is_type(instance, "object"):
        return
    for pattern, subschema in pattern_properties.items():
        for name, value in instance.items():
            if _matches(pattern, name):
                yield from validator.descend(
                    value, subschema, path=name, schema_path=pattern
                )


def _additional_properties(
    validator: Any, additional: Any, instance: Any, schema: Mapping[str, Any]
) -> Iterator[ValidationError]:
    if not validator.is_type(instance, "object"):
        return
    declared = schema.get("properties", {})
    patterns = tuple(schema.get("patternProperties", {}))
    extras = sorted(
        name
        for name in instance
        if name not in declared
        and not any(_matches(pattern, name) for pattern in patterns)
    )
    if validator.is_type(additional, "object"):
        for name in extras:
            yield from validator.descend(instance[name], additional, path=name)
    elif not additional and extras:
        yield ValidationError(
            f"Additional properties are not allowed ({', '.join(map(repr, extras))})"
        )


_BoundedValidator = validators.extend(
    Draft202012Validator,
    {
        "additionalProperties": _additional_properties,
        "pattern": _pattern,
        "patternProperties": _pattern_properties,
    },
)
