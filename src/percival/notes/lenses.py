"""Lens registry -- specs/note-generation: Specialty and format lenses;
execution plan D10 (data-driven lens registry).

A lens is the section layout of a note plus the instruction text the note
model receives. Lenses are data: they live in notes/lenses.toml (shipped
inside the package, like aimodels/default_models.toml) and are validated
here when first used. Code never branches on a lens key; the stage builds
the model-facing schema from the lens (notes/draft.py) and the stored note
records which lens and lens version produced it.

    lens = get_lens("gastroenterology")      # UnknownLensError if absent
    for section in lens.sections: section.key, section.heading
"""

import re
import tomllib
from functools import cache
from importlib import resources

from pydantic import BaseModel, ConfigDict, Field, ValidationError, model_validator

from percival.errors import PercivalError, ValidationFailedError

LENS_FILENAME = "lenses.toml"
_DATA_ANCHOR = "percival.notes"
# Section keys become JSON property names in the model-facing schema and
# URL path segments (PATCH /v1/notes/{id}/sections/{key}).
SECTION_KEY_PATTERN = r"^[a-z][a-z0-9_]{0,49}$"
_SECTION_KEY = re.compile(SECTION_KEY_PATTERN)
# A section key must not shadow a BaseModel attribute in the dynamic schema.
_RESERVED_KEYS = frozenset(name for name in dir(BaseModel) if not name.startswith("_"))


class LensConfigError(PercivalError):
    """notes/lenses.toml is malformed -- a packaging error, caught by the
    test suite and at the first use of the registry."""

    code = "lens_config_invalid"


class UnknownLensError(ValidationFailedError):
    code = "unknown_lens"


class _Frozen(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")


class LensSection(_Frozen):
    key: str
    heading: str = Field(min_length=1, max_length=200)
    instruction: str = Field(min_length=1)

    @model_validator(mode="after")
    def _check_key(self) -> "LensSection":
        if not _SECTION_KEY.match(self.key):
            raise ValueError(
                f"section key {self.key!r} must be snake_case ASCII (pattern {SECTION_KEY_PATTERN})"
            )
        if self.key in _RESERVED_KEYS:
            raise ValueError(f"section key {self.key!r} is reserved")
        return self


class Lens(_Frozen):
    key: str
    version: int = Field(ge=1)
    name: str = Field(min_length=1)
    description: str = Field(min_length=1)
    default_title: str = Field(min_length=1, max_length=200)
    instruction: str = Field(min_length=1)
    sections: tuple[LensSection, ...] = Field(min_length=1)

    @model_validator(mode="after")
    def _check_sections(self) -> "Lens":
        keys = [s.key for s in self.sections]
        duplicates = sorted({k for k in keys if keys.count(k) > 1})
        if duplicates:
            raise ValueError(f"duplicate section keys: {', '.join(duplicates)}")
        return self

    def section(self, key: str) -> LensSection | None:
        return next((s for s in self.sections if s.key == key), None)


class LensRegistry(_Frozen):
    default_lens: str
    lenses: dict[str, Lens]

    @model_validator(mode="after")
    def _check_default(self) -> "LensRegistry":
        if self.default_lens not in self.lenses:
            raise ValueError(f"default_lens {self.default_lens!r} is not a defined lens")
        return self


def parse_lenses(text: str, *, source: str = LENS_FILENAME) -> LensRegistry:
    """TOML text -> validated registry (the lens key is the table name)."""
    try:
        data = tomllib.loads(text)
    except tomllib.TOMLDecodeError as exc:
        raise LensConfigError(f"Lens file ({source}) is not valid TOML: {exc}") from exc
    raw_lenses = data.get("lenses")
    if not isinstance(raw_lenses, dict) or not raw_lenses:
        raise LensConfigError(f"Lens file ({source}) defines no [lenses.<key>] table.")
    try:
        return LensRegistry.model_validate(
            {
                "default_lens": data.get("default_lens"),
                "lenses": {
                    key: {"key": key, **value} if isinstance(value, dict) else value
                    for key, value in raw_lenses.items()
                },
            }
        )
    except ValidationError as exc:
        problems = "; ".join(
            f"{'.'.join(str(p) for p in err['loc'])}: {err['msg']}"
            for err in exc.errors(include_url=False, include_input=False)
        )
        raise LensConfigError(f"Lens file ({source}) is invalid: {problems}") from None


@cache
def get_registry() -> LensRegistry:
    text = resources.files(_DATA_ANCHOR).joinpath(LENS_FILENAME).read_text("utf-8")
    return parse_lenses(text)


def default_lens_key() -> str:
    return get_registry().default_lens


def list_lenses() -> list[Lens]:
    """Every lens, the default first, then in file order."""
    registry = get_registry()
    default = registry.lenses[registry.default_lens]
    return [default, *(lens for lens in registry.lenses.values() if lens is not default)]


def get_lens(key: str) -> Lens:
    lens = get_registry().lenses.get(key)
    if lens is None:
        available = ", ".join(lens.key for lens in list_lenses())
        raise UnknownLensError(
            f"Unknown lens {key!r}. Available lenses: {available}.",
            details={"lens": key, "available": [lens.key for lens in list_lenses()]},
        )
    return lens
