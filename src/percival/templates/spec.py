"""Tenant template schemas -> a checked field tree -- specs/output-templates:
Template registration ("Registration SHALL validate the schema and reject
templates with fields lacking descriptions").

A template is one JSON Schema. Everything Percival needs is attached to the
schema's own properties, so a tenant edits a single document:

- `description` (standard JSON Schema) -- the field's semantic description:
  what clinical information it expects, in natural language. Required on
  every leaf field (every string/number/integer/boolean property, including
  the properties of list items) and on every list.
- `x-percival-format` -- optional formatting rules (templates/formatting.py).
- `x-percival-source` -- optional deterministic binding to the canonical
  model (templates/canonical.py). A bound field is copied from the
  extraction without a model call; an unbound one is filled by the mapper.

Supported shape: the root is an object; objects with declared `properties`
(`additionalProperties` absent or boolean); lists (`items`) of scalars or of
flat objects (scalar properties only); scalars string / number / integer /
boolean, optionally with `enum` / `const` and the usual constraints
(minLength, pattern, format, minimum, ...); nullable written as
`"type": [T, "null"]` or as `anyOf`/`oneOf` of T and `{"type": "null"}`;
local `$ref`s into `$defs`/`definitions` (inlined). Rejected, with the
construct and the field named: recursion, remote `$ref`s, other unions
(`anyOf`/`oneOf` beyond nullable, multi-type `type`), `allOf`, `not`,
conditionals, pattern/dependent properties, tuple items, lists of lists,
objects or lists inside list items, free-form maps, unknown keywords (often
a typo: "descripton"). Keywords starting with "x-" other than x-percival-*
are ignored, so tool-generated annotations do not get in the way.

Empty values follow the schema: null when the field is nullable, otherwise
the empty value of its type ("" / []), checked against the field's own
constraints; a field with none (a non-nullable number, boolean or enum, a
string with minLength) is omitted from the document when optional. When
such a field is required, registration answers with a warning -- an output
whose consultation does not provide it cannot be produced.

Pure: no database, no model.
"""

import copy
import dataclasses
import re
from collections.abc import Iterator
from dataclasses import dataclass, field
from typing import Any, Literal, cast

from jsonschema import Draft202012Validator
from jsonschema.exceptions import SchemaError
from jsonschema.protocols import Validator
from jsonschema.validators import validator_for

from percival.errors import ValidationFailedError
from percival.templates.canonical import (
    CanonicalNode,
    SourceError,
    SourceType,
    canonical_root,
    source_type,
)
from percival.templates.formatting import FormatRule, FormatRuleError, parse_rule
from percival.templates.schema import TemplateProblem

FieldKind = Literal["object", "array", "string", "number", "integer", "boolean"]
SCALARS: frozenset[str] = frozenset({"string", "number", "integer", "boolean"})
FORMAT_KEYWORD = "x-percival-format"
SOURCE_KEYWORD = "x-percival-source"
MAX_DEPTH = 8
MAX_FIELDS = 300
MAX_DESCRIPTION = 2000
PROPERTY_NAME = re.compile(r"^[^\s.\[\]\"'`]{1,64}$")

_ANNOTATIONS = frozenset(
    {
        "description",
        "title",
        "default",
        "examples",
        "$comment",
        "deprecated",
        "readOnly",
        "writeOnly",
    }
)
_CONSTRAINTS = frozenset(
    {
        "minLength",
        "maxLength",
        "pattern",
        "format",
        "minimum",
        "maximum",
        "exclusiveMinimum",
        "exclusiveMaximum",
        "multipleOf",
        "minItems",
        "maxItems",
        "uniqueItems",
    }
)
_STRUCTURE = frozenset(
    {
        "type",
        "enum",
        "const",
        "properties",
        "required",
        "additionalProperties",
        "items",
        "anyOf",
        "oneOf",
        "$ref",
        FORMAT_KEYWORD,
        SOURCE_KEYWORD,
    }
)
_ROOT_ONLY = frozenset({"$schema", "$id", "$defs", "definitions"})
_KNOWN = _ANNOTATIONS | _CONSTRAINTS | _STRUCTURE | _ROOT_ONLY
_NULL = {"type": "null"}
_BINDABLE: dict[str, frozenset[str]] = {
    "string": frozenset({"text", "bool", "number", "measurement", "blood_pressure", "item"}),
    "array": frozenset({"text", "bool", "number", "measurement", "blood_pressure", "item"}),
    "number": frozenset({"number", "measurement"}),
    "integer": frozenset({"number", "measurement"}),
    "boolean": frozenset({"bool"}),
}


class _NoEmpty:
    def __repr__(self) -> str:
        return "NO_EMPTY"


NO_EMPTY: Any = _NoEmpty()


class TemplateSchemaError(ValidationFailedError):
    """The template is not a JSON Schema Percival can fill. `problems` names
    every offending field and construct."""

    code = "template_invalid"

    def __init__(self, problems: list[TemplateProblem]) -> None:
        first = "; ".join(p.message for p in problems[:3])
        more = f" (and {len(problems) - 3} more)" if len(problems) > 3 else ""
        super().__init__(
            f"The template schema is invalid: {first}{more}.",
            details={"problems": [p.model_dump() for p in problems]},
        )
        self.problems = problems


@dataclass(frozen=True)
class FieldSpec:
    """One field of a template. `path` uses dots for nested objects and "[]"
    for list items ("indicaciones[].dosis"). `schema` is the field's own
    JSON Schema with references inlined and x-percival-* removed -- what its
    value is validated against."""

    path: str
    name: str
    kind: FieldKind
    nullable: bool
    required: bool
    schema: dict[str, Any]
    description: str | None = None
    enum: tuple[Any, ...] | None = None
    format: FormatRule | None = None
    source: str | None = None
    source_type: SourceType | None = None
    properties: tuple["FieldSpec", ...] = ()
    items: "FieldSpec | None" = None
    empty: Any = NO_EMPTY
    in_list: bool = False

    @property
    def is_scalar(self) -> bool:
        return self.kind in SCALARS

    @property
    def has_empty(self) -> bool:
        return self.empty is not NO_EMPTY

    @property
    def is_bound(self) -> bool:
        return self.source is not None

    @property
    def is_object_list(self) -> bool:
        return self.kind == "array" and self.items is not None and self.items.kind == "object"


@dataclass(frozen=True)
class TemplateSpec:
    root: FieldSpec
    schema: dict[str, Any]
    validator_cls: type[Validator]
    warnings: tuple[TemplateProblem, ...] = field(default_factory=tuple)

    def slots(self) -> list[FieldSpec]:
        """The units a value is produced for, in schema order: every scalar
        outside a list, and every list as a whole."""
        return list(_slots(self.root))

    def validator(self, schema: dict[str, Any] | None = None) -> Validator:
        return self.validator_cls(
            schema if schema is not None else self.schema,
            format_checker=self.validator_cls.FORMAT_CHECKER,
        )

    @property
    def bound_slots(self) -> list[FieldSpec]:
        return [s for s in self.slots() if s.is_bound]

    @property
    def model_slots(self) -> list[FieldSpec]:
        return [s for s in self.slots() if not s.is_bound]

    @property
    def uses_note(self) -> bool:
        return any(s.source_type is not None and s.source_type.note_section for s in self.slots())


def _slots(node: FieldSpec) -> Iterator[FieldSpec]:
    if node.kind == "object":
        for child in node.properties:
            yield from _slots(child)
    else:
        yield node


def order_value(field: FieldSpec, value: Any) -> Any:
    """`value` with every object's keys in the order of `field`'s schema
    `properties`, recursively, list items included (WP6: a document comes
    back in the client's schema order, whatever order a model answered or a
    row was stored in). Keys the schema does not name keep their relative
    order after the named ones; a value whose shape does not match its field
    is returned unchanged."""
    if field.kind == "object" and isinstance(value, dict):
        ordered: dict[str, Any] = {}
        for prop in field.properties:
            if prop.name in value:
                ordered[prop.name] = order_value(prop, value[prop.name])
        for key, item in value.items():
            if key not in ordered:
                ordered[key] = item
        return ordered
    if field.kind == "array" and field.items is not None and isinstance(value, list):
        return [order_value(field.items, item) for item in value]
    return value


def child_path(parent: str, name: str) -> str:
    return f"{parent}.{name}" if parent else name


def strip_extensions(node: dict[str, Any]) -> dict[str, Any]:
    """The schema without x-percival-* keywords, nested ones included."""
    out: dict[str, Any] = {}
    for key, value in node.items():
        if key.startswith("x-percival-"):
            continue
        if isinstance(value, dict):
            out[key] = strip_extensions(value)
        elif isinstance(value, list):
            out[key] = [strip_extensions(v) if isinstance(v, dict) else v for v in value]
        else:
            out[key] = value
    return out


def _non_null(declared: object) -> object:
    if isinstance(declared, list):
        return next((t for t in declared if t != "null"), None)
    return declared


class _Parser:
    def __init__(self, root: dict[str, Any], validator_cls: type[Validator]) -> None:
        self.root = root
        self.validator_cls = validator_cls
        self.problems: list[TemplateProblem] = []
        self.warnings: list[TemplateProblem] = []
        self.count = 0

    def problem(self, path: str, code: str, message: str) -> None:
        where = f"field '{path}'" if path else "the schema root"
        self.problems.append(TemplateProblem(path=path, code=code, message=f"{where}: {message}"))

    def warn(self, path: str, code: str, message: str) -> None:
        self.warnings.append(
            TemplateProblem(path=path, code=code, message=f"field '{path}': {message}")
        )

    # --- references ---------------------------------------------------------------------

    def _pointer(self, ref: str) -> Any:
        node: Any = self.root
        for raw in ref[2:].split("/") if ref not in ("#", "#/") else []:
            part = raw.replace("~1", "/").replace("~0", "~")
            if isinstance(node, dict) and part in node:
                node = node[part]
            elif isinstance(node, list) and part.isdigit() and int(part) < len(node):
                node = node[int(part)]
            else:
                return None
        return node

    def resolve(
        self, node: dict[str, Any], path: str, trail: tuple[str, ...]
    ) -> tuple[dict[str, Any], tuple[str, ...]] | None:
        """`node` with its $ref inlined (siblings override the target), and
        the references followed; None after recording a problem."""
        while "$ref" in node:
            ref = node["$ref"]
            if not isinstance(ref, str) or not ref.startswith("#"):
                self.problem(
                    path,
                    "remote_ref",
                    f"$ref '{ref}' points outside the schema (remote $ref); only local "
                    "references into $defs are supported",
                )
                return None
            if ref in trail:
                self.problem(path, "recursion", f"recursive schema through $ref '{ref}'")
                return None
            target = self._pointer(ref)
            if not isinstance(target, dict):
                self.problem(path, "unresolvable_ref", f"$ref '{ref}' does not resolve")
                return None
            trail = (*trail, ref)
            siblings = {k: v for k, v in node.items() if k != "$ref"}
            node = {**target, **siblings}
        return node, trail

    def peek_kind(self, raw: object, path: str, trail: tuple[str, ...]) -> str | None:
        """The type a sub-schema declares (after references and nullable
        spellings), without recording anything; None when unknown."""
        if not isinstance(raw, dict):
            return None
        probe = _Parser(self.root, self.validator_cls)
        resolved = probe.resolve(raw, path, trail)
        if resolved is None:
            return None
        folded = probe.fold_nullable(resolved[0], path, resolved[1])
        if folded is None:
            return None
        node = folded[0]
        declared = _non_null(node.get("type"))
        if declared is None:
            if "properties" in node:
                return "object"
            if "items" in node:
                return "array"
        return declared if isinstance(declared, str) else None

    # --- nullable and type --------------------------------------------------------------

    def fold_nullable(
        self, node: dict[str, Any], path: str, trail: tuple[str, ...]
    ) -> tuple[dict[str, Any], bool] | None:
        """Folds the nullable spellings into one node whose `type` is
        [T, "null"] (same meaning as the tenant's schema: an anyOf's null
        branch also admits null past an enum/const), and whether a nullable
        spelling was used. Whether null actually validates is decided later,
        against the folded schema itself."""
        nullable = False
        for keyword in ("anyOf", "oneOf"):
            if keyword not in node:
                continue
            branches = node[keyword]
            if not isinstance(branches, list) or len(branches) != 2:
                self.problem(
                    path,
                    "unsupported_union",
                    f"{keyword} is only supported as a nullable type (one schema plus "
                    '{"type": "null"})',
                )
                return None
            resolved = []
            for branch in branches:
                found = self.resolve(branch, path, trail) if isinstance(branch, dict) else None
                if found is None:
                    if not isinstance(branch, dict):
                        self.problem(
                            path, "unsupported_union", f"{keyword} entries must be schemas"
                        )
                    return None
                resolved.append(found[0])
            nulls = [b for b in resolved if b == _NULL]
            others = [b for b in resolved if b != _NULL]
            if len(nulls) != 1 or len(others) != 1:
                self.problem(
                    path,
                    "unsupported_union",
                    f"{keyword} is only supported as a nullable type (one schema plus "
                    '{"type": "null"})',
                )
                return None
            rest = {k: v for k, v in node.items() if k != keyword}
            node = {**others[0], **rest}
            nullable = True
            declared_type = node.get("type")
            if isinstance(declared_type, str) and declared_type != "null":
                node["type"] = [declared_type, "null"]
            if "const" in node:
                node["enum"] = [node.pop("const")]
            if isinstance(node.get("enum"), list) and None not in node["enum"]:
                node["enum"] = [*node["enum"], None]
        declared = node.get("type")
        if isinstance(declared, list):
            non_null = [t for t in declared if t != "null"]
            if len(non_null) != 1 or len(declared) > 2:
                self.problem(
                    path,
                    "unsupported_union",
                    f'type {declared} is a union; only [T, "null"] is supported',
                )
                return None
            nullable = nullable or len(non_null) != len(declared)
        return node, nullable

    def kind_of(self, node: dict[str, Any], path: str) -> FieldKind | None:
        declared = _non_null(node.get("type"))
        if declared is None:
            values = (
                node.get("enum")
                if "enum" in node
                else ([node["const"]] if "const" in node else None)
            )
            if isinstance(values, list) and values:
                kinds = set()
                for v in values:
                    if v is None:
                        continue
                    if isinstance(v, bool):
                        kinds.add("boolean")
                    elif isinstance(v, int):
                        kinds.add("integer")
                    elif isinstance(v, float):
                        kinds.add("number")
                    elif isinstance(v, str):
                        kinds.add("string")
                    else:
                        kinds.add("other")
                if kinds == {"integer", "number"}:
                    kinds = {"number"}
                if len(kinds) == 1 and "other" not in kinds:
                    declared = kinds.pop()
            elif "properties" in node:
                declared = "object"
            elif "items" in node:
                declared = "array"
        if declared == "null":
            self.problem(path, "null_only", "a field that can only be null holds nothing")
            return None
        if declared is None:
            self.problem(path, "missing_type", "has no type")
            return None
        if declared not in ("object", "array", *SCALARS):
            self.problem(path, "unsupported_type", f"type '{declared}' is not supported")
            return None
        return cast("FieldKind", declared)

    def check_keywords(self, node: dict[str, Any], path: str, *, root: bool) -> bool:
        ok = True
        for keyword in node:
            if keyword.startswith("x-") and not keyword.startswith("x-percival-"):
                continue
            if keyword in _ROOT_ONLY:
                continue  # definitions are inlined; $schema/$id only matter at the root
            if keyword not in _KNOWN:
                self.problem(
                    path,
                    "unsupported_keyword",
                    f"'{keyword}' is not supported (see the supported template shape in the "
                    "documentation)",
                )
                ok = False
        additional = node.get("additionalProperties")
        if additional is not None and not isinstance(additional, bool):
            self.problem(
                path,
                "free_form_map",
                "additionalProperties as a schema (a free-form map) is not supported; declare "
                "the properties and use additionalProperties: false",
            )
            ok = False
        if root:
            return ok
        for keyword in ("$schema", "$id"):
            if keyword in node:
                self.problem(
                    path, "unsupported_keyword", f"'{keyword}' is only allowed at the root"
                )
                ok = False
        return ok

    # --- one node -------------------------------------------------------------------------

    def node(
        self,
        raw: Any,
        path: str,
        name: str,
        *,
        required: bool,
        depth: int,
        trail: tuple[str, ...] = (),
        in_list: bool = False,
        list_entry: CanonicalNode | None = None,
        root: bool = False,
    ) -> FieldSpec | None:
        """`list_entry`: inside a bound list of objects, the canonical entry
        the item properties' relative sources are resolved against."""
        self.count += 1
        if self.count > MAX_FIELDS:
            if self.count == MAX_FIELDS + 1:
                self.problem(path, "too_many_fields", f"more than {MAX_FIELDS} fields")
            return None
        if depth > MAX_DEPTH:
            self.problem(path, "too_deep", f"nested deeper than {MAX_DEPTH} levels")
            return None
        if not isinstance(raw, dict):
            self.problem(path, "not_a_schema", "is not a JSON Schema object")
            return None
        resolved = self.resolve(raw, path, trail)
        if resolved is None:
            return None
        node, trail = resolved
        folded = self.fold_nullable(node, path, trail)
        if folded is None:
            return None
        node, nullable = folded
        if not self.check_keywords(node, path, root=root):
            return None
        kind = self.kind_of(node, path)
        if kind is None:
            return None

        description = node.get("description")
        if description is not None and not isinstance(description, str):
            self.problem(path, "invalid_description", "description must be a string")
            description = None
        description = description.strip() if description else None
        if description and len(description) > MAX_DESCRIPTION:
            self.problem(path, "description_too_long", f"description longer than {MAX_DESCRIPTION}")
        is_list_item = path.endswith("[]")
        if not description and not is_list_item and kind in (*SCALARS, "array"):
            what = "list" if kind == "array" else "leaf field"
            self.problem(
                path,
                "missing_description",
                f"has no description: every {what} needs a semantic description of the clinical "
                "information it expects",
            )

        rule: FormatRule | None = None
        if FORMAT_KEYWORD in node:
            try:
                rule = parse_rule(node[FORMAT_KEYWORD])
            except FormatRuleError as exc:
                self.problem(path, "invalid_format_rule", str(exc))
            if rule is not None:
                self.check_rule(rule, kind, node, path, trail)

        enum: tuple[Any, ...] | None = None
        if "enum" in node:
            if not isinstance(node["enum"], list) or not node["enum"]:
                self.problem(path, "invalid_enum", "enum must be a non-empty list")
            else:
                enum = tuple(node["enum"])
        elif "const" in node:
            enum = (node["const"],)

        items_kind = (
            self.peek_kind(node.get("items"), f"{path}[]", trail) if kind == "array" else None
        )
        source = node.get(SOURCE_KEYWORD)
        stype: SourceType | None = None
        entry: CanonicalNode | None = None
        if source is not None:
            checked = self.check_source(source, kind, items_kind, enum, path, in_list, list_entry)
            if checked is None:
                source = None
            else:
                stype, entry = checked

        properties: tuple[FieldSpec, ...] = ()
        items: FieldSpec | None = None
        if kind == "object":
            properties = self.object_properties(node, path, depth, trail, in_list, list_entry)
            if not properties:
                return None
        elif kind == "array":
            items = self.array_items(node, path, depth, trail, in_list, items_kind, entry)
            if items is None:
                return None

        schema = strip_extensions(node)
        if properties:
            schema["properties"] = {p.name: p.schema for p in properties}
        if items is not None:
            schema["items"] = items.schema
        for keyword in ("$defs", "definitions", "$schema", "$id"):
            schema.pop(keyword, None)
        # Nullable is what the schema says, not how it is spelled: a
        # [T, "null"] type whose enum leaves out null does not admit null.
        nullable = nullable and self.validator_cls(schema).is_valid(None)
        return FieldSpec(
            path=path,
            name=name,
            kind=kind,
            nullable=nullable,
            required=required,
            schema=schema,
            description=description,
            enum=enum,
            format=rule,
            source=source,
            source_type=stype,
            properties=properties,
            items=items,
            in_list=in_list,
        )

    def check_rule(
        self,
        rule: FormatRule,
        kind: FieldKind,
        node: dict[str, Any],
        path: str,
        trail: tuple[str, ...],
    ) -> None:
        items_kind = (
            self.peek_kind(node.get("items"), f"{path}[]", trail) if kind == "array" else None
        )
        textual = kind == "string" or (kind == "array" and items_kind == "string")
        if rule.date and not textual:
            self.problem(path, "invalid_format_rule", "a date format applies to text fields only")
        if rule.join is not None and kind != "string":
            self.problem(path, "invalid_format_rule", "'join' applies to text fields only")
        if rule.unit and kind not in ("number", "integer", "string"):
            self.problem(path, "invalid_format_rule", "'unit' applies to numbers and text only")

    def check_source(
        self,
        source: object,
        kind: FieldKind,
        items_kind: str | None,
        enum: tuple[Any, ...] | None,
        path: str,
        in_list: bool,
        list_entry: CanonicalNode | None,
    ) -> tuple[SourceType, CanonicalNode | None] | None:
        """(the source's type, the canonical entry of a bound list of
        objects); None after recording a problem."""
        if not isinstance(source, str) or not source.strip():
            self.problem(path, "invalid_source", "x-percival-source must be a non-empty string")
            return None
        if kind == "object":
            self.problem(
                path,
                "invalid_source",
                "x-percival-source on an object; bind its leaf fields (or bind a list of objects)",
            )
            return None
        if in_list and list_entry is None:
            self.problem(
                path,
                "invalid_source",
                "x-percival-source inside the items of a list that is not bound; put it on the "
                "list itself",
            )
            return None
        if enum is not None:
            self.problem(
                path,
                "invalid_source",
                "an enum field cannot be bound; describe it and the mapper chooses the option",
            )
            return None
        try:
            stype = source_type(source, relative_to=list_entry)
        except SourceError as exc:
            self.problem(path, "invalid_source", f"x-percival-source '{source}': {exc}")
            return None
        if (stype.session or stype.note_section) and kind != "string":
            self.problem(
                path, "invalid_source", f"x-percival-source '{source}' fills text fields only"
            )
            return None
        if kind == "array" and items_kind == "object":
            if not stype.many:
                self.problem(
                    path,
                    "invalid_source",
                    f"x-percival-source '{source}' names a single entry; a list of objects needs "
                    "a list (e.g. 'current_medications')",
                )
                return None
            entry = stype.item if stype.item is not None else _final_node(source)
            if entry is None or entry.kind == "qualifier":
                self.problem(
                    path, "invalid_source", f"x-percival-source '{source}' does not name entries"
                )
                return None
            return stype, entry
        if stype.kind not in _BINDABLE[kind]:
            self.problem(
                path,
                "invalid_source",
                f"x-percival-source '{source}' gives a {stype.kind} value, which cannot fill a "
                f"{kind} field",
            )
            return None
        if kind == "array" and items_kind not in (None, "string"):
            self.problem(
                path, "invalid_source", "a bound list of scalars must be a list of strings"
            )
            return None
        return stype, None

    def object_properties(
        self,
        node: dict[str, Any],
        path: str,
        depth: int,
        trail: tuple[str, ...],
        in_list: bool,
        list_entry: CanonicalNode | None,
    ) -> tuple[FieldSpec, ...]:
        props = node.get("properties")
        if not isinstance(props, dict) or not props:
            self.problem(path, "object_without_properties", "an object must declare its properties")
            return ()
        required = node.get("required", [])
        if not isinstance(required, list) or not all(isinstance(r, str) for r in required):
            self.problem(path, "invalid_required", "required must be a list of property names")
            required = []
        for name in required:
            if name not in props:
                self.problem(
                    path, "invalid_required", f"required property '{name}' is not declared"
                )
        children = []
        for name, child in props.items():
            child_p = child_path(path, name)
            if not PROPERTY_NAME.match(name):
                self.problem(
                    child_p,
                    "invalid_property_name",
                    "property names may not contain spaces, dots, brackets or quotes (max 64 "
                    "characters)",
                )
                continue
            if in_list and self.peek_kind(child, child_p, trail) in ("object", "array"):
                self.problem(
                    child_p,
                    "nested_in_list",
                    "lists of objects may only hold scalar properties (no objects or lists "
                    "inside list items)",
                )
                continue
            spec = self.node(
                child,
                child_p,
                name,
                required=name in required,
                depth=depth + 1,
                trail=trail,
                in_list=in_list,
                list_entry=list_entry,
            )
            if spec is None:
                continue
            if list_entry is not None and spec.source is None:
                self.problem(
                    child_p,
                    "unbound_in_bound_list",
                    "in a bound list (x-percival-source on the list) every item field needs its "
                    "own relative x-percival-source, e.g. 'name' or 'dose'",
                )
            children.append(spec)
        return tuple(children)

    def array_items(
        self,
        node: dict[str, Any],
        path: str,
        depth: int,
        trail: tuple[str, ...],
        in_list: bool,
        items_kind: str | None,
        entry: CanonicalNode | None,
    ) -> FieldSpec | None:
        if in_list:
            self.problem(path, "nested_in_list", "lists inside list items are not supported")
            return None
        items = node.get("items")
        if isinstance(items, list) or "prefixItems" in node:
            self.problem(path, "tuple_items", "tuple-style items are not supported")
            return None
        if not isinstance(items, dict):
            self.problem(path, "missing_items", "a list must declare its items")
            return None
        if items_kind == "array":
            self.problem(path, "nested_list", "lists of lists are not supported")
            return None
        return self.node(
            items,
            f"{path}[]",
            "[]",
            required=True,
            depth=depth + 1,
            trail=trail,
            in_list=True,
            list_entry=entry if items_kind == "object" else None,
        )


def _final_node(source: str) -> CanonicalNode | None:
    """The canonical node a list source ends on (a list of facts), for the
    relative sources of its entries."""
    node = canonical_root()
    for raw in source.split("."):
        child = node.children.get(raw.split("[", 1)[0])
        if child is None:
            return None
        node = child
    return node


def _with_empties(spec: FieldSpec, validator_cls: type[Validator]) -> FieldSpec:
    """Fills in each field's empty value, validated against the field's own
    schema (formats included, as the final document is), bottom-up."""
    properties = tuple(_with_empties(p, validator_cls) for p in spec.properties)
    items = _with_empties(spec.items, validator_cls) if spec.items is not None else None
    empty: Any = NO_EMPTY
    if spec.kind != "object":
        candidates: list[Any] = [None] if spec.nullable else []
        if spec.kind == "string":
            candidates.append("")
        elif spec.kind == "array":
            candidates.append([])
        validator = validator_cls(spec.schema, format_checker=validator_cls.FORMAT_CHECKER)
        empty = next((c for c in candidates if validator.is_valid(c)), NO_EMPTY)
    return dataclasses.replace(spec, properties=properties, items=items, empty=empty)


def _empty_warnings(spec: FieldSpec, parser: _Parser) -> None:
    for prop in spec.properties:
        if prop.kind != "object" and prop.required and not prop.has_empty:
            if prop.in_list:
                parser.warn(
                    prop.path,
                    "no_empty_value",
                    "is required in every list item and has no valid empty value (not nullable, "
                    'and ""/[] does not validate); an item the consultation does not complete is '
                    "left out of the list",
                )
            else:
                parser.warn(
                    prop.path,
                    "no_empty_value",
                    'is required and has no valid empty value (not nullable, and ""/[] does not '
                    "validate); if a consultation does not provide it, no output can be "
                    "produced. Make it nullable or optional",
                )
        _empty_warnings(prop, parser)
    if spec.items is not None:
        _empty_warnings(spec.items, parser)


def _field_of_location(location: list[object]) -> tuple[str, list[str]]:
    """A schema location (["properties", "x", "items", ...]) as the field
    path it falls in ("x[]") and the rest of the location."""
    path = ""
    position = 0
    while position < len(location):
        part = location[position]
        if part == "properties" and position + 1 < len(location):
            path = child_path(path, str(location[position + 1]))
            position += 2
        elif part == "items" and position + 1 < len(location) and location[position + 1] in (
            "properties",
            "items",
        ):
            path = f"{path}[]"
            position += 1
        else:
            break
    return path, [str(p) for p in location[position:]]


def parse_template_schema(schema: object) -> TemplateSpec:
    """Raises TemplateSchemaError listing every problem."""
    if not isinstance(schema, dict):
        raise TemplateSchemaError(
            [TemplateProblem(path="", code="not_a_schema", message="the schema must be an object")]
        )
    validator_cls: type[Validator] = validator_for(schema, default=Draft202012Validator)
    try:
        validator_cls.check_schema(schema)
    except SchemaError as exc:
        field_path, rest = _field_of_location(list(exc.path))
        where = f"field '{field_path}'" if field_path else "the schema root"
        at = f" (at {'/'.join(rest)})" if rest else ""
        raise TemplateSchemaError(
            [
                TemplateProblem(
                    path=field_path,
                    code="invalid_json_schema",
                    message=f"{where}: not a valid JSON Schema{at}: {exc.message}",
                )
            ]
        ) from None
    working = copy.deepcopy(schema)
    parser = _Parser(working, validator_cls)
    root = parser.node(working, "", "", required=True, depth=0, root=True)
    if root is not None and root.kind != "object":
        parser.problem("", "root_not_object", "the root of a template must be an object")
    if parser.problems or root is None:
        if not parser.problems:  # pragma: no cover -- every None path records a problem
            parser.problem("", "invalid_template", "not a supported template")
        raise TemplateSchemaError(parser.problems)
    root = _with_empties(root, validator_cls)
    _empty_warnings(root, parser)
    full = dict(root.schema)
    if "$schema" in schema:
        full["$schema"] = schema["$schema"]
    return TemplateSpec(
        root=root, schema=full, validator_cls=validator_cls, warnings=tuple(parser.warnings)
    )
