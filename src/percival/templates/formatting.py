"""Per-field formatting rules -- specs/output-templates: Template registration
("optional per-field formatting rules (e.g. date formats, text vs list)").

A field's rules live in its `x-percival-format` object:

  date          "DD-MM-YYYY", "YYYY-MM-DD", "DD/MM/YY", ... -- tokens YYYY, YY,
                MM, DD and any separators that are not letters or digits.
                A bound `session.date` is rendered with it; a value the mapper
                fills must match it (checked like the JSON Schema itself).
  timezone      IANA zone the consultation date is shown in (with `date`).
                Default: the template locale's zone (America/Santiago for
                es-CL), else UTC.
  join          separator used when several values fill one text field
                (default "; ").
  unit          the unit a numeric value must be in (e.g. "bpm", "mmHg"); a
                bound measurement in another unit is not converted -- the field
                is left empty as `ambiguous`. Told to the mapper as well.
  instructions  free text for the mapper (e.g. "en mayúsculas"); not checked.

Text vs list is the JSON Schema type itself: a "string" field receives one
text (several values joined), an "array" of strings one entry per value.
"""

import re
import zoneinfo
from dataclasses import dataclass
from datetime import UTC, datetime, tzinfo

from percival.extraction.schema import BloodPressure, Measurement
from percival.text.folding import fold

FORMAT_KEYS = frozenset({"date", "timezone", "join", "unit", "instructions"})
DEFAULT_JOIN = "; "
ISO_DATE = "YYYY-MM-DD"
MAX_RULE_LENGTH = 500
_DATE_PATTERN = re.compile(r"^(?:YYYY|YY|MM|DD|[^A-Za-z0-9])+$")
_DATE_TOKEN = re.compile(r"YYYY|YY|MM|DD")
_STRFTIME = {"YYYY": "%Y", "YY": "%y", "MM": "%m", "DD": "%d"}
_REGEX = {
    "YYYY": r"\d{4}",
    "YY": r"\d{2}",
    "MM": r"(?:0[1-9]|1[0-2])",
    "DD": r"(?:0[1-9]|[12]\d|3[01])",
}
# The clinic's zone by template locale, for the consultation date.
LOCALE_TIMEZONES = {"es-CL": "America/Santiago"}


class FormatRuleError(ValueError):
    pass


@dataclass(frozen=True)
class FormatRule:
    date: str | None = None
    timezone: str | None = None
    join: str | None = None
    unit: str | None = None
    instructions: str | None = None

    def describe(self) -> str:
        """The rule as instructions for the mapper (Spanish, like the prompt)."""
        parts = []
        if self.date:
            parts.append(f"fecha con el formato {self.date}")
        if self.join:
            parts.append(f"si hay varios valores en un texto, sepáralos con «{self.join}»")
        if self.unit:
            parts.append(f"unidad {self.unit}")
        if self.instructions:
            parts.append(self.instructions)
        return "; ".join(parts)


def parse_rule(raw: object) -> FormatRule:
    """Raises FormatRuleError naming the offending key."""
    if not isinstance(raw, dict):
        raise FormatRuleError("x-percival-format must be an object")
    unknown = sorted(set(raw) - FORMAT_KEYS)
    if unknown:
        raise FormatRuleError(
            f"unknown formatting rule(s) {', '.join(unknown)} "
            f"(supported: {', '.join(sorted(FORMAT_KEYS))})"
        )
    values: dict[str, str] = {}
    for key, value in raw.items():
        if not isinstance(value, str) or not value.strip() and key != "join":
            raise FormatRuleError(f"formatting rule '{key}' must be a non-empty string")
        if len(value) > MAX_RULE_LENGTH:
            raise FormatRuleError(f"formatting rule '{key}' is longer than {MAX_RULE_LENGTH}")
        values[key] = value
    if "date" in values and not _DATE_PATTERN.match(values["date"]):
        raise FormatRuleError(
            f"date format '{values['date']}' may only use YYYY, YY, MM, DD and separators"
        )
    if "date" in values and not _DATE_TOKEN.search(values["date"]):
        raise FormatRuleError(f"date format '{values['date']}' has no YYYY, YY, MM or DD")
    if "timezone" in values:
        if "date" not in values:
            raise FormatRuleError("formatting rule 'timezone' only applies with 'date'")
        try:
            zoneinfo.ZoneInfo(values["timezone"])
        except (zoneinfo.ZoneInfoNotFoundError, ValueError):
            raise FormatRuleError(f"unknown time zone '{values['timezone']}'") from None
    return FormatRule(**values)


def _zone(rule: FormatRule | None, locale: str) -> tzinfo:
    name = (rule.timezone if rule else None) or LOCALE_TIMEZONES.get(locale)
    if not name:
        return UTC
    try:
        return zoneinfo.ZoneInfo(name)
    except zoneinfo.ZoneInfoNotFoundError:  # pragma: no cover -- tzdata is a dependency
        return UTC


def format_date(moment: datetime, rule: FormatRule | None, *, locale: str) -> str:
    pattern = (rule.date if rule else None) or ISO_DATE
    local = (moment if moment.tzinfo else moment.replace(tzinfo=UTC)).astimezone(
        _zone(rule, locale)
    )
    return _DATE_TOKEN.sub(lambda m: local.strftime(_STRFTIME[m.group(0)]), pattern)


def date_regex(pattern: str) -> re.Pattern[str]:
    parts = []
    position = 0
    for match in _DATE_TOKEN.finditer(pattern):
        parts.append(re.escape(pattern[position : match.start()]))
        parts.append(_REGEX[match.group(0)])
        position = match.end()
    parts.append(re.escape(pattern[position:]))
    return re.compile("^" + "".join(parts) + "$")


def date_violations(value: object, rule: FormatRule | None) -> list[str]:
    """Strings in `value` (a text or a list of texts) that do not follow
    the date rule. Messages carry the expected pattern, not the value."""
    if rule is None or not rule.date:
        return []
    regex = date_regex(rule.date)
    texts = [value] if isinstance(value, str) else value if isinstance(value, list) else []
    bad = [t for t in texts if isinstance(t, str) and t and not regex.match(t.strip())]
    return [f"no sigue el formato de fecha {rule.date}" for _ in bad]


def number(value: float) -> int | float:
    return int(value) if float(value).is_integer() else value


def number_text(value: float) -> str:
    return str(int(value)) if float(value).is_integer() else format(value, "g")


def same_unit(stated: str, wanted: str) -> bool:
    return fold(stated).replace(" ", "") == fold(wanted).replace(" ", "")


def value_text(value: object) -> str:
    """A canonical value as one line of text (the extraction's own wording;
    numbers as digits with their unit)."""
    if isinstance(value, bool):
        return "sí" if value else "no"
    if isinstance(value, str):
        return " ".join(value.split())
    if isinstance(value, BloodPressure):
        return f"{number_text(value.systolic)}/{number_text(value.diastolic)} {value.unit}"
    if isinstance(value, Measurement):
        return f"{number_text(value.value)} {value.unit}".strip()
    if isinstance(value, int | float):
        return number_text(value)
    return str(value)
