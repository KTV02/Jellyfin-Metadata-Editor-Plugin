"""Explicit metadata field allowlist, validation and DTO mapping.

Only the fields in FIELDS can ever be changed. Every other value in the
Jellyfin item DTO is passed back unchanged (or omitted where Jellyfin treats
an omitted collection as "do not touch"), which prevents mass assignment.
"""
from __future__ import annotations

import datetime as _dt
import math
import re
import unicodedata

ALLOWED_ITEM_TYPES = ("Movie", "Series", "Season", "Episode")

# Jellyfin 12.2 MetadataField enum (verified against /api-docs/openapi.json).
METADATA_FIELDS = ("Cast", "Genres", "ProductionLocations", "Studios", "Tags",
                   "Name", "Overview", "Runtime", "OfficialRating")

# Provider IDs that may be edited. Other provider IDs are preserved verbatim.
PROVIDER_PATTERNS = {
    "Imdb": re.compile(r"tt\d{7,10}"),
    "Tmdb": re.compile(r"[1-9]\d{0,9}"),
    "Tvdb": re.compile(r"[1-9]\d{0,9}"),
}
PROVIDER_TYPES = {
    "Imdb": {"Movie", "Series", "Episode"},
    "Tmdb": {"Movie", "Series", "Season", "Episode"},
    "Tvdb": {"Series", "Season", "Episode"},
}

# Collections in the DTO that Jellyfin's UpdateItem only touches when they are
# non-null. The app never edits them, so they are sent as null.
UNTOUCHED_WHEN_NULL = ("People", "Studios", "ProductionLocations", "Taglines",
                       "AlbumArtists", "ArtistItems", "AirDays")

_CONTROL = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f​-‏‪-‮⁦-⁩]")


class ValidationError(ValueError):
    def __init__(self, field: str, message: str):
        super().__init__(f"{field}: {message}")
        self.field = field
        self.message = message


class Field:
    kind = "text"

    def __init__(self, label, types=ALLOWED_ITEM_TYPES, help_text=""):
        self.label = label
        self.types = frozenset(types)
        self.help = help_text

    def spec(self):
        return {"label": self.label, "kind": self.kind, "help": self.help}


class Text(Field):
    def __init__(self, label, max_len, required=False, multiline=False, **kw):
        super().__init__(label, **kw)
        self.max_len, self.required, self.multiline = max_len, required, multiline
        self.kind = "textarea" if multiline else "text"

    def validate(self, name, value):
        if value is None:
            value = ""
        if not isinstance(value, str):
            raise ValidationError(name, "must be text")
        value = unicodedata.normalize("NFC", value).replace("\r\n", "\n")
        if not self.multiline and "\n" in value:
            raise ValidationError(name, "must be a single line")
        if _CONTROL.search(value):
            raise ValidationError(name, "contains control characters")
        value = value.strip()
        if len(value) > self.max_len:
            raise ValidationError(name, f"longer than {self.max_len} characters")
        if self.required and not value:
            raise ValidationError(name, "must not be empty")
        return value or None

    def spec(self):
        return {**super().spec(), "max": self.max_len, "required": self.required}


class Date(Field):
    kind = "date"

    def validate(self, name, value):
        if value in (None, ""):
            return None
        if not isinstance(value, str) or not re.fullmatch(r"\d{4}-\d{2}-\d{2}", value):
            raise ValidationError(name, "must be YYYY-MM-DD")
        try:
            d = _dt.date.fromisoformat(value)
        except ValueError:
            raise ValidationError(name, "is not a valid date") from None
        if not 1800 <= d.year <= 2200:
            raise ValidationError(name, "year out of range")
        return value


class Int(Field):
    kind = "int"

    def __init__(self, label, lo, hi, **kw):
        super().__init__(label, **kw)
        self.lo, self.hi = lo, hi

    def validate(self, name, value):
        if value in (None, ""):
            return None
        if isinstance(value, bool) or not isinstance(value, int):
            if isinstance(value, str) and re.fullmatch(r"\d{1,6}", value):
                value = int(value)
            else:
                raise ValidationError(name, "must be a whole number")
        if not self.lo <= value <= self.hi:
            raise ValidationError(name, f"must be between {self.lo} and {self.hi}")
        return value

    def spec(self):
        return {**super().spec(), "min": self.lo, "max": self.hi}


class Rating(Field):
    kind = "rating"

    def validate(self, name, value):
        if value in (None, ""):
            return None
        if isinstance(value, bool):
            raise ValidationError(name, "must be a number")
        if isinstance(value, str):
            if not re.fullmatch(r"\d{1,2}(\.\d{1,3})?", value):
                raise ValidationError(name, "must be a number between 0 and 10")
            value = float(value)
        if not isinstance(value, (int, float)) or not math.isfinite(value):
            raise ValidationError(name, "must be a number")
        if not 0 <= value <= 10:
            raise ValidationError(name, "must be between 0 and 10")
        return round(float(value), 3)

    def spec(self):
        return {**super().spec(), "min": 0, "max": 10}


class StrList(Field):
    kind = "list"

    def __init__(self, label, max_items, max_len, **kw):
        super().__init__(label, **kw)
        self.max_items, self.max_len = max_items, max_len

    def validate(self, name, value):
        if value is None:
            value = []
        if not isinstance(value, list):
            raise ValidationError(name, "must be a list")
        out, seen = [], set()
        for entry in value:
            if not isinstance(entry, str):
                raise ValidationError(name, "entries must be text")
            entry = unicodedata.normalize("NFC", entry).strip()
            if not entry:
                continue
            if _CONTROL.search(entry) or "\n" in entry:
                raise ValidationError(name, "entries contain control characters")
            if len(entry) > self.max_len:
                raise ValidationError(name, f"entries longer than {self.max_len} characters")
            key = entry.casefold()
            if key not in seen:
                seen.add(key)
                out.append(entry)
        if len(out) > self.max_items:
            raise ValidationError(name, f"more than {self.max_items} entries")
        return out

    def spec(self):
        return {**super().spec(), "maxItems": self.max_items, "max": self.max_len}


class Bool(Field):
    kind = "bool"

    def validate(self, name, value):
        if value is None:
            return False
        if not isinstance(value, bool):
            raise ValidationError(name, "must be true or false")
        return value


class EnumList(Field):
    kind = "enumlist"

    def __init__(self, label, options, **kw):
        super().__init__(label, **kw)
        self.options = tuple(options)

    def validate(self, name, value):
        if value is None:
            value = []
        if not isinstance(value, list) or not all(isinstance(v, str) for v in value):
            raise ValidationError(name, "must be a list")
        bad = [v for v in value if v not in self.options]
        if bad:
            raise ValidationError(name, "unsupported value")
        return [o for o in self.options if o in value]

    def spec(self):
        return {**super().spec(), "options": list(self.options)}


class ProviderId(Field):
    kind = "provider"

    def __init__(self, label, key, **kw):
        super().__init__(label, **kw)
        self.key = key

    def validate(self, name, value):
        if value in (None, ""):
            return None
        if not isinstance(value, str):
            raise ValidationError(name, "must be text")
        value = value.strip()
        if not PROVIDER_PATTERNS[self.key].fullmatch(value):
            raise ValidationError(name, "has an invalid format")
        return value


FIELDS: dict[str, Field] = {
    "Name": Text("Title", 500, required=True),
    "OriginalTitle": Text("Original title", 500),
    "ForcedSortName": Text("Sort title", 500, help_text="Leave empty to sort by title"),
    "Overview": Text("Description", 20000, multiline=True),
    "PremiereDate": Date("Release date"),
    "EndDate": Date("End date", types=("Series",)),
    "ProductionYear": Int("Year", 1800, 2200),
    "CommunityRating": Rating("Community rating"),
    "Genres": StrList("Genres", 50, 100),
    "Tags": StrList("Tags", 200, 100),
    "ParentIndexNumber": Int("Season number", 0, 9999, types=("Episode",)),
    "IndexNumber": Int("Number", 0, 99999, types=("Season", "Episode"),
                       help_text="Season or episode number"),
    "IndexNumberEnd": Int("Last episode number", 0, 99999, types=("Episode",),
                          help_text="Only for multi-episode files"),
    "ProviderIds.Imdb": ProviderId("IMDb ID", "Imdb", help_text="Format tt1234567"),
    "ProviderIds.Tmdb": ProviderId("TheMovieDB ID", "Tmdb"),
    "ProviderIds.Tvdb": ProviderId("TheTVDB ID", "Tvdb"),
    "LockedFields": EnumList("Locked fields", METADATA_FIELDS,
                             help_text="Locked fields are not overwritten by refreshes"),
    "LockData": Bool("Lock entire item", help_text="Refreshes will not change this item"),
}


def fields_for(item_type: str, external_keys=None) -> list[str]:
    """Editable field names for this item type.

    external_keys: provider keys Jellyfin reports as supported for the item
    (from MetadataEditor ExternalIdInfos). None means use the static mapping.
    """
    names = []
    for name, spec in FIELDS.items():
        if item_type not in spec.types:
            continue
        if name.startswith("ProviderIds."):
            key = name.split(".", 1)[1]
            # Jellyfin's own per-item list is authoritative when available.
            if external_keys is not None:
                if key not in external_keys:
                    continue
            elif item_type not in PROVIDER_TYPES[key]:
                continue
        names.append(name)
    return names


def _date_from_dto(value):
    if not value or not isinstance(value, str):
        return None
    return value[:10] if re.match(r"\d{4}-\d{2}-\d{2}", value) else None


def _provider_lookup(dto, key):
    ids = dto.get("ProviderIds") or {}
    for k, v in ids.items():
        if k.casefold() == key.casefold() and v:
            return str(v)
    return None


def extract(dto: dict, names) -> dict:
    """Current values of the given allowlisted fields, normalized."""
    out = {}
    for name in names:
        if name.startswith("ProviderIds."):
            out[name] = _provider_lookup(dto, name.split(".", 1)[1])
        elif name in ("PremiereDate", "EndDate"):
            out[name] = _date_from_dto(dto.get(name))
        elif name in ("Genres", "Tags", "LockedFields"):
            out[name] = list(dto.get(name) or [])
        elif name == "LockData":
            out[name] = bool(dto.get(name))
        elif name == "CommunityRating":
            v = dto.get(name)
            out[name] = None if v is None else round(float(v), 3)
        elif name in ("Name", "OriginalTitle", "ForcedSortName", "Overview"):
            out[name] = dto.get(name) or None
        else:
            out[name] = dto.get(name)
    return out


def same(a, b) -> bool:
    if isinstance(a, list) and isinstance(b, list):
        return a == b
    if isinstance(a, float) or isinstance(b, float):
        if a is None or b is None:
            return a is b
        return abs(float(a) - float(b)) < 1e-6
    return a == b


def validate_changes(item_type: str, allowed: list[str], raw) -> dict:
    """Validate a client change set {field: {"from": old, "to": new}}.

    Returns {field: (from_value_as_sent, normalized_new)}. Unknown fields,
    fields not applicable to the item type and malformed values are rejected.
    """
    if not isinstance(raw, dict) or not raw:
        raise ValidationError("changes", "no changes supplied")
    if len(raw) > len(FIELDS):
        raise ValidationError("changes", "too many fields")
    result = {}
    for name, change in raw.items():
        if not isinstance(name, str) or name not in FIELDS:
            raise ValidationError(str(name)[:40], "is not an editable field")
        if name not in allowed:
            raise ValidationError(name, f"cannot be edited on a {item_type}")
        if not isinstance(change, dict) or set(change) - {"from", "to"} or "to" not in change:
            raise ValidationError(name, "change must be {from, to}")
        spec = FIELDS[name]
        new = spec.validate(name, change["to"])
        old = _comparable(name, change["from"]) if "from" in change else _MISSING
        result[name] = (old, new)
    return result


_MISSING = object()


def _comparable(name, value):
    """The client's view of the current value, used only for conflict detection."""
    if value is None or isinstance(value, (bool, int, float)):
        return value
    if isinstance(value, str) and len(value) <= 25000:
        return value
    if isinstance(value, list) and len(value) <= 200 and all(isinstance(v, str) and len(v) <= 500 for v in value):
        return value
    raise ValidationError(name, "has an invalid previous value")


def is_missing(value) -> bool:
    return value is _MISSING


def _to_dto_date(value):
    return None if value is None else value + "T00:00:00.0000000Z"


def apply_to_dto(dto: dict, changes: dict) -> dict:
    """Return a copy of the full DTO with only the allowlisted changes applied.

    changes: {field: new_value} with validated, normalized values.
    """
    out = dict(dto)
    for key in UNTOUCHED_WHEN_NULL:
        out[key] = None
    provider_ids = dict(dto.get("ProviderIds") or {})
    for name, value in changes.items():
        if name not in FIELDS:  # defensive: never reached after validation
            raise ValidationError(name, "is not an editable field")
        if name.startswith("ProviderIds."):
            key = name.split(".", 1)[1]
            for existing in [k for k in provider_ids if k.casefold() == key.casefold()]:
                del provider_ids[existing]
            if value:
                provider_ids[key] = value
        elif name in ("PremiereDate", "EndDate"):
            out[name] = _to_dto_date(value)
        elif name in ("Genres", "Tags", "LockedFields"):
            out[name] = list(value or [])
        elif name == "Name":
            out[name] = value or ""
        else:
            out[name] = value
    out["ProviderIds"] = provider_ids
    return out


def field_specs(names):
    return {n: FIELDS[n].spec() for n in names}
