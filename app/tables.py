# app/tables.py
"""Strict TOML [[section]] table reader driven by a frozen dataclass's annotations."""
from __future__ import annotations

import os
import tomllib
from dataclasses import MISSING, Field, fields
from typing import Any, Literal, get_args, get_origin, get_type_hints

type _Ctx = tuple[str, str, type[Exception]]

_TYPES: dict[type, tuple[type | tuple[type, ...], str]] = {
    bool: (bool, "true or false"), float: ((int, float), "a number"), str: (str, "text in quotes"),
}


def require(ok: object, why: str, error: type[Exception]) -> None:
    if not ok:
        raise error(why)


def _check(ctx: _Ctx, key: object, name: str, value: object, hint: Any) -> Any:
    label, section, error = ctx
    if get_origin(hint) is Literal:
        choices = get_args(hint)
        msg = (f"{label}: {value!r} is not one of {', '.join(choices)}" if name == "key" else
               f'{label}: {section} "{key}": {name} must be one of {", ".join(choices)}, '
               f"not {value!r}")
        require(isinstance(value, str) and value in choices, msg, error)
        return value
    if hint not in _TYPES:
        return value
    classes, words = _TYPES[hint]
    shown = repr(value) if hint is not str else value
    require(isinstance(value, classes) and (hint is bool or not isinstance(value, bool)),
            f'{label}: {section} "{key}": {name} must be {words}, not {shown}', error)
    return float(value) if hint is float and isinstance(value, int | float) else value


def _parse_row[T](ctx: _Ctx, raw: dict[str, Any], row_type: type[T],
                  dc_fields: tuple[Field[Any], ...], hints: dict[str, Any]) -> tuple[str, T]:
    label, section, error = ctx
    names = ", ".join(f.name for f in dc_fields)
    key: str = _check(ctx, raw.get("key"), "key", raw.get("key"), hints["key"])
    bad = sorted(k for k in raw if k not in hints)
    w = "an unknown field" if len(bad) == 1 else "unknown fields"
    require(not bad, f'{label}: {section} "{key}" has {w} {", ".join(bad)}. '
            f"A row may have {names}", error)
    vals: dict[str, Any] = {}
    for f in dc_fields:
        if f.name in raw:
            vals[f.name] = _check(ctx, key, f.name, raw[f.name], hints[f.name])
        else:
            require(f.default is not MISSING,
                    f'{label}: {section} "{key}" has no {f.name}. A row has {names}', error)
            vals[f.name] = f.default
    return key, row_type(**vals)


def load_table[T](path: str | os.PathLike[str], section: str, row_type: type[T],
                  error: type[Exception]) -> list[T]:
    """Read `[[section]]` rows from a TOML file, checking keys, types and duplicates."""
    label = f"config/{section}s.toml"
    dc_fields, hints = fields(row_type), get_type_hints(row_type)  # type: ignore[arg-type]  # dataclass
    try:
        with open(path, "rb") as f:
            cfg = tomllib.load(f)
    except UnicodeDecodeError as ex:
        raise error(f"{label} cannot be read: it is not UTF-8 text ({ex}). "
                    "Save it as UTF-8.") from ex
    except (OSError, tomllib.TOMLDecodeError) as ex:
        raise error(f"{label} cannot be read: {ex}") from ex
    unknown = sorted(k for k in cfg if k != section)
    names = ", ".join(f.name for f in dc_fields)
    require(not unknown, f"{label} has an unknown key {', '.join(unknown)}. The file holds "
            f"[[{section}]] rows, and a row may have {names}", error)
    rows_in = cfg.get(section, [])
    require(isinstance(rows_in, list) and all(isinstance(r, dict) for r in rows_in),
            f"{label}: {section} must be a list of [[{section}]] tables", error)
    ctx: _Ctx = (label, section, error)
    rows, seen = [], set()
    for raw in rows_in:
        key, item = _parse_row(ctx, raw, row_type, dc_fields, hints)
        require(key not in seen, f"{label}: {key!r} is there twice", error)
        seen.add(key)
        rows.append(item)
    return rows
