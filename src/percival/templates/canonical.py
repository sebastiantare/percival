"""Deterministic bindings: a template field's `x-percival-source` -> values
copied from the canonical extraction, with their provenance (design.md D8:
"deterministic where possible (typed fields copied straight from the
canonical model), LLM only where semantics require it").

Source grammar (one string per field):

- a canonical path, segments separated by dots, each a field name of the
  canonical model (extraction/schema.py) with an optional index:
  `allergies[].substance`, `vital_signs.blood_pressure[0]`,
  `plan.prescribed_medications`. `[]` (or no index on a list) means every
  entry; `[n]` one entry. After a fact, an attribute of its value may follow:
  `.systolic` / `.diastolic` on a blood pressure, `.value` / `.unit` on a
  measurement, `.value` on any fact (the value itself). `symptoms[].negated`
  reads the qualifier that shares the symptom name's provenance.
- `session.date`: the consultation date (the session's creation time, in the
  template's time zone), formatted by the field's date rule.
- `note.<section key>`: the text of that section of the session's most
  recent note that has it (current version), with the section's provenance.

Inside a bound list of objects, each item property's source is relative to
the list entry: `name`, `dose`, `negated`, or `value` / an attribute when
the entries are facts themselves (e.g. a list bound to `plan.tests_ordered`).

Pure: no database, no model.
"""

import re
from collections.abc import Iterator, Mapping
from dataclasses import dataclass, field
from functools import cache
from typing import Any, Literal, get_args

from pydantic import BaseModel

from percival.extraction.schema import (
    BloodPressure,
    ClinicalExtraction,
    FactRef,
    Measurement,
    Sourced,
    Symptom,
)

SESSION_DATE = "session.date"
NOTE_PREFIX = "note."
NOTE_SECTION_PATTERN = re.compile(r"^[a-z][a-z0-9_]{0,49}$")
_SEGMENT = re.compile(r"^([a-z_]+)(?:\[(\d*)\])?$")

ValueType = Literal["text", "bool", "number", "measurement", "blood_pressure"]
MatchKind = Literal["text", "bool", "number", "measurement", "blood_pressure", "item"]

# Attributes of a fact's value a source may select.
_ATTRIBUTES: dict[ValueType, dict[str, ValueType]] = {
    "text": {"value": "text"},
    "bool": {"value": "bool"},
    "number": {"value": "number"},
    "measurement": {"value": "number", "unit": "text"},
    "blood_pressure": {"systolic": "number", "diastolic": "number"},
}


class SourceError(ValueError):
    """A source string that does not name anything in the canonical model."""


# --- the canonical model as a type tree ----------------------------------------------


@dataclass(frozen=True)
class CanonicalNode:
    """One field of the canonical model.

    kind: fact (a Sourced[T]), item (a model: an entry of a list, or a group
    such as vital_signs), qualifier (a plain value sharing a fact's
    provenance: Symptom.negated)."""

    name: str
    kind: Literal["fact", "item", "qualifier"]
    many: bool
    value_type: ValueType | None = None
    children: Mapping[str, "CanonicalNode"] = field(default_factory=dict)


def _value_type(arg: Any) -> ValueType | None:
    if arg is str:
        return "text"
    if arg is bool:
        return "bool"
    if arg is BloodPressure:
        return "blood_pressure"
    if arg is Measurement:
        return "measurement"
    if arg in (int, float):
        return "number"
    return None


def _sourced_arg(annotation: Any) -> Any:
    metadata = getattr(annotation, "__pydantic_generic_metadata__", None)
    if metadata and metadata.get("origin") is Sourced and metadata.get("args"):
        return metadata["args"][0]
    return None


def _node(name: str, annotation: Any, many: bool = False) -> CanonicalNode | None:
    args = get_args(annotation)
    origin = getattr(annotation, "__origin__", None)
    if origin is list and args:
        return _node(name, args[0], many=True)
    if args and type(None) in args:  # X | None
        inner = [a for a in args if a is not type(None)]
        return _node(name, inner[0], many=many) if len(inner) == 1 else None
    sourced = _sourced_arg(annotation)
    if sourced is not None:
        value_type = _value_type(sourced)
        return CanonicalNode(name, "fact", many, value_type) if value_type else None
    if isinstance(annotation, type) and issubclass(annotation, BaseModel):
        children = _children(annotation)
        # Models without facts (code candidates, normalization) are
        # annotations, not consultation content: not bindable.
        return CanonicalNode(name, "item", many, None, children) if children else None
    if annotation is bool and name == "negated":
        return CanonicalNode(name, "qualifier", False, "bool")
    return None


def _children(model: type[BaseModel]) -> dict[str, CanonicalNode]:
    nodes: dict[str, CanonicalNode] = {}
    for name, info in model.model_fields.items():
        node = _node(name, info.annotation)
        if node is not None:
            nodes[name] = node
    return nodes


@cache
def canonical_root() -> CanonicalNode:
    return CanonicalNode("", "item", False, None, _children(ClinicalExtraction))


# --- parsing and type checking a source ----------------------------------------------


@dataclass(frozen=True)
class SourceType:
    """What a source resolves to, known at registration: the kind of value,
    whether it can match several entries, and (kind item) the entry type
    relative sources are checked against."""

    kind: MatchKind
    many: bool
    item: CanonicalNode | None = None
    session: bool = False
    note_section: str | None = None


def _segments(source: str) -> list[tuple[str, str | None]]:
    parts = []
    for raw in source.split("."):
        match = _SEGMENT.match(raw)
        if match is None:
            raise SourceError(f"'{raw}' is not a field name (lowercase name, optional [] or [n])")
        parts.append((match.group(1), match.group(2)))
    return parts


def source_type(source: str, *, relative_to: CanonicalNode | None = None) -> SourceType:
    """Raises SourceError naming what does not resolve."""
    if relative_to is None and source == SESSION_DATE:
        return SourceType("text", False, session=True)
    if relative_to is None and source.startswith(NOTE_PREFIX):
        key = source[len(NOTE_PREFIX) :]
        if not NOTE_SECTION_PATTERN.match(key):
            raise SourceError(f"'{key}' is not a note section key (e.g. note.subjetivo)")
        return SourceType("text", False, note_section=key)
    if not source:
        raise SourceError("the source is empty")

    node = relative_to if relative_to is not None else canonical_root()
    many = False
    value_type: ValueType | None = None
    for position, (name, index) in enumerate(_segments(source)):
        if value_type is not None:
            # After a fact: only an attribute of its value.
            attributes = _ATTRIBUTES[value_type]
            if name not in attributes or index is not None:
                raise SourceError(
                    f"'{name}' is not an attribute of a {value_type} fact "
                    f"(attributes: {', '.join(sorted(attributes))})"
                )
            value_type = attributes[name]
            continue
        if node.kind == "fact" and node.value_type is not None:
            # Relative source on a list of facts: an attribute of the entry.
            attributes = _ATTRIBUTES[node.value_type]
            if position == 0 and name in attributes and index is None:
                value_type = attributes[name]
                continue
        child = node.children.get(name)
        if child is None:
            known = ", ".join(sorted(node.children)) or "none"
            where = f"'{node.name}'" if node.name else "the canonical model"
            raise SourceError(f"'{name}' is not a field of {where} (fields: {known})")
        if index is not None and not child.many:
            raise SourceError(f"'{name}' is not a list; it takes no index")
        if child.many and index in (None, ""):
            many = True
        if child.kind == "qualifier":
            value_type = child.value_type
            node = child
            continue
        if child.kind == "fact":
            value_type = child.value_type
            node = child
            continue
        node = child

    if value_type is not None:
        return SourceType(value_type, many)
    if relative_to is not None and node is relative_to:
        raise SourceError("the source names the list entry itself")
    return SourceType("item", many, item=node)


# --- runtime matching -----------------------------------------------------------------------


@dataclass(frozen=True)
class Match:
    """One value a source found: where (concrete path), what, and the facts
    that support it. `negated` marks a denied symptom (its name must never
    read as present)."""

    path: str
    kind: MatchKind
    value: Any
    facts: tuple[FactRef, ...]
    negated: bool = False


def facts_under(value: object, path: str) -> Iterator[FactRef]:
    """Every fact inside a model or list, with concrete paths, in payload order."""
    if isinstance(value, Sourced):
        yield FactRef(path=path, fact=value)
        return
    if isinstance(value, BaseModel):
        for name in type(value).model_fields:
            child = getattr(value, name)
            if child is not None:
                yield from facts_under(child, f"{path}.{name}" if path else name)
        return
    if isinstance(value, list):
        for index, item in enumerate(value):
            yield from facts_under(item, f"{path}[{index}]")


def _join(path: str, name: str) -> str:
    return f"{path}.{name}" if path else name


def match_source(
    base: object, source: str, *, base_path: str = "", base_negated: bool = False
) -> list[Match]:
    """The values `source` selects in `base` (the ClinicalExtraction, or a
    list entry for a relative source). A source that does not resolve
    raises SourceError (registration validates every source first)."""
    current: list[tuple[str, object, bool]] = [(base_path, base, base_negated)]
    for name, index in _segments(source):
        nxt: list[tuple[str, object, bool]] = []
        for path, obj, negated in current:
            if isinstance(obj, Sourced):
                if not hasattr(obj.value, name) and name != "value":
                    raise SourceError(f"'{name}' is not an attribute of the fact at {path}")
                nxt.append((path, (obj, name), negated))
                continue
            if isinstance(obj, tuple):  # (fact, attribute): nothing below an attribute
                raise SourceError(f"nothing below the attribute at {path}")
            if not isinstance(obj, BaseModel):
                continue
            if name not in type(obj).model_fields:
                raise SourceError(f"'{name}' is not a field at {path or 'the root'}")
            child = getattr(obj, name)
            child_path = _join(path, name)
            item_negated = negated or (isinstance(obj, Symptom) and obj.negated)
            if name == "negated" and isinstance(obj, Symptom):
                nxt.append((child_path, ("negated", obj), item_negated))
                continue
            if child is None:
                continue
            if isinstance(child, list):
                entries = list(enumerate(child))
                if index not in (None, ""):
                    wanted = int(index or 0)
                    entries = [(i, e) for i, e in entries if i == wanted]
                for i, entry in entries:
                    entry_negated = item_negated or (isinstance(entry, Symptom) and entry.negated)
                    nxt.append((f"{child_path}[{i}]", entry, entry_negated))
            else:
                nxt.append((child_path, child, item_negated))
        current = nxt
    return [_to_match(path, obj, negated) for path, obj, negated in current]


def _to_match(path: str, obj: object, negated: bool) -> Match:
    if isinstance(obj, tuple) and obj[0] == "negated":
        symptom: Symptom = obj[1]
        fact = FactRef(path=path.removesuffix(".negated") + ".name", fact=symptom.name)
        return Match(path, "bool", bool(symptom.negated), (fact,), negated=False)
    if isinstance(obj, tuple):
        sourced, attribute = obj
        ref = FactRef(path=path, fact=sourced)
        value: Any
        if attribute == "value" and isinstance(sourced.value, Measurement):
            value = sourced.value.value
        elif attribute == "value":
            value = sourced.value
        else:
            value = getattr(sourced.value, attribute)
        return Match(path, _kind_of(value), value, (ref,), negated=negated)
    if isinstance(obj, Sourced):
        ref = FactRef(path=path, fact=obj)
        return Match(path, _kind_of(obj.value), obj.value, (ref,), negated=negated)
    return Match(path, "item", obj, tuple(facts_under(obj, path)), negated=negated)


def _kind_of(value: object) -> MatchKind:
    if isinstance(value, bool):
        return "bool"
    if isinstance(value, BloodPressure):
        return "blood_pressure"
    if isinstance(value, Measurement):
        return "measurement"
    if isinstance(value, int | float):
        return "number"
    return "text"
