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
from typing import Any, Protocol

import regex
from jsonschema import Draft202012Validator, validators
from jsonschema.exceptions import SchemaError, ValidationError
from referencing import Registry
from referencing.exceptions import Unresolvable
from referencing.jsonschema import DRAFT202012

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
# Applicators that evaluate the same instance location as the schema holding them,
# and so feed its unevaluatedProperties (with $ref and $dynamicRef, followed below).
_IN_PLACE_KEYWORDS = ("if", "then", "else")
_IN_PLACE_LIST_KEYWORDS = ("allOf", "anyOf", "oneOf")
_IN_PLACE_MAP_KEYWORDS = ("dependentSchemas",)
_REFERENCE_KEYWORDS = ("$ref", "$dynamicRef")


class _Resolver(Protocol):
    """The part of ``referencing``'s resolver used here (it exports no public type)."""

    def lookup(self, ref: str) -> Any:
        """Resolve a reference against the current base URI."""
        ...

    def in_subresource(self, subresource: Any) -> _Resolver:
        """Return a resolver whose base URI is the subresource's ``$id``."""
        ...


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
    if not isinstance(schema, Mapping):
        return  # true or false: nothing to resolve or match
    root = DRAFT202012.create_resource(schema)
    base = root.id() or ""
    registry = _NO_RETRIEVAL.with_resource(base, root).crawl()
    _check_subschema(schema, registry.resolver(base))


def _check_subschema(schema: Any, resolver: _Resolver) -> None:
    """Check one schema object, then every schema nested in it."""
    if not isinstance(schema, Mapping):
        return
    if "$id" in schema:
        resolver = resolver.in_subresource(DRAFT202012.create_resource(schema))
    for keyword in _REFERENCE_KEYWORDS:
        if keyword in schema:
            _require_target_inside(keyword, schema[keyword], resolver)
    if "pattern" in schema:
        _compile(schema["pattern"])
    for name in schema.get("patternProperties", {}):
        _compile(name)
    if "unevaluatedProperties" in schema and _patterns_apply_here(
        schema, resolver, set()
    ):
        raise ValueError(
            "unevaluatedProperties cannot apply where patternProperties does; "
            "use additionalProperties instead"
        )
    for child in _children(schema):
        _check_subschema(child, resolver)


def _require_target_inside(keyword: str, reference: Any, resolver: _Resolver) -> None:
    """A reference must point inside the schema, at something that is there."""
    if not str(reference).startswith("#"):
        raise ValueError(
            f"{keyword} may only point inside the schema (start with '#'), "
            f"not to {reference!r}"
        )
    try:
        resolver.lookup(reference)
    except Unresolvable as exc:
        raise ValueError(
            f"{keyword} {reference!r} points to nothing inside the schema"
        ) from exc


def _patterns_apply_here(schema: Any, resolver: _Resolver, seen: set[int]) -> bool:
    """Whether patternProperties is evaluated at this schema's own instance location.

    jsonschema answers unevaluatedProperties by matching those patterns with ``re``
    directly, outside the time budget, so the two may not meet. Elsewhere in the
    schema they apply to different objects and are fine together.
    """
    if not isinstance(schema, Mapping) or id(schema) in seen:
        return False
    seen.add(id(schema))
    if "$id" in schema:
        resolver = resolver.in_subresource(DRAFT202012.create_resource(schema))
    if "patternProperties" in schema:
        return True
    for keyword in _REFERENCE_KEYWORDS:
        reference = schema.get(keyword)
        if not isinstance(reference, str):
            continue
        try:
            resolved = resolver.lookup(reference)
        except Unresolvable:
            continue  # reported by _require_target_inside
        if _patterns_apply_here(resolved.contents, resolved.resolver, seen):
            return True
    return any(
        _patterns_apply_here(child, resolver, seen) for child in _in_place(schema)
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


def _children(schema: Mapping[str, Any]) -> Iterator[Any]:
    """Yield the schemas nested directly in ``schema``, never instance data."""
    yield from _nested(schema, _SUBSCHEMA_KEYWORDS, _SUBSCHEMA_LIST_KEYWORDS)
    for keyword in _SUBSCHEMA_MAP_KEYWORDS:
        nested = schema.get(keyword)
        yield from nested.values() if isinstance(nested, Mapping) else ()


def _in_place(schema: Mapping[str, Any]) -> Iterator[Any]:
    """Yield the subschemas evaluated at the same instance location."""
    yield from _nested(schema, _IN_PLACE_KEYWORDS, _IN_PLACE_LIST_KEYWORDS)
    for keyword in _IN_PLACE_MAP_KEYWORDS:
        nested = schema.get(keyword)
        yield from nested.values() if isinstance(nested, Mapping) else ()


def _nested(
    schema: Mapping[str, Any], single: tuple[str, ...], listed: tuple[str, ...]
) -> Iterator[Any]:
    for keyword in single:
        if keyword in schema:
            yield schema[keyword]
    for keyword in listed:
        nested = schema.get(keyword)
        yield from nested if isinstance(nested, list) else ()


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
    if not validator.is_type(instance, "object") or additional is True:
        return  # nothing to check, so no pattern needs to run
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
