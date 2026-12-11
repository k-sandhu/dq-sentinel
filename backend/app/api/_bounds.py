"""Reject integer path/query params outside the 64-bit range the app DB can store.

Pydantic happily parses ``/datasets/10000000000000000000000`` into a Python
``int``; the database cannot bind it (SQLite: ``OverflowError``; Postgres:
``NumericValueOutOfRange``), so every by-id route turned a typo'd or hostile id
into an unhandled 500. No real row id can exceed BIGINT, so an out-of-range
integer is a validation error (422), decided once here for every route instead
of per-handler.

Mounted as a router-level dependency, so it runs before the endpoint touches the
DB. Only params the route *declares* as integers are checked — a free-text
``?q=99999999999999999999999`` search is left alone.
"""

import types
import typing

from fastapi import HTTPException
from fastapi.requests import HTTPConnection

INT64_MAX = 2**63 - 1
INT64_MIN = -(2**63)


def _is_int_annotation(annotation: object) -> bool:
    if annotation is int:
        return True
    origin = typing.get_origin(annotation)
    if origin in (typing.Union, types.UnionType, list, set, tuple, typing.Annotated):
        return any(_is_int_annotation(a) for a in typing.get_args(annotation))
    return False


def _out_of_range(raw: str) -> bool:
    try:
        value = int(raw.strip())
    except ValueError:
        return False  # not an integer at all: FastAPI's own validation answers 422
    return not INT64_MIN <= value <= INT64_MAX


def _declared_params(dependant: object) -> tuple[list, list]:
    """(path_params, query_params) of a route's Dependant tree, sub-dependencies
    included. A plain walk over the Dependant's public fields — NOT FastAPI's
    private ``get_flat_dependant``, which newer releases (the pinned 0.141) dropped."""
    path: list = []
    query: list = []
    seen: set[int] = set()
    stack = [dependant]
    while stack:
        dep = stack.pop()
        if dep is None or id(dep) in seen:
            continue
        seen.add(id(dep))
        path.extend(getattr(dep, "path_params", None) or [])
        query.extend(getattr(dep, "query_params", None) or [])
        stack.extend(getattr(dep, "dependencies", None) or [])
    return path, query


def _annotation(field: object) -> object:
    info = getattr(field, "field_info", None)
    return getattr(info, "annotation", None) if info is not None else getattr(field, "annotation", None)


def reject_out_of_range_ints(request: HTTPConnection) -> None:
    # HTTPConnection (not Request) so the dependency also resolves on the router's
    # WebSocket routes; those authenticate in-band and are left to their handler.
    if request.scope.get("type") != "http":
        return
    route = request.scope.get("route")
    dependant = getattr(route, "dependant", None)
    if dependant is None:
        return
    path_params, query_params = _declared_params(dependant)
    for field in path_params:
        raw = request.path_params.get(field.alias)
        if isinstance(raw, str) and _is_int_annotation(_annotation(field)) and _out_of_range(raw):
            raise HTTPException(422, f"{field.alias} is out of range")
    for field in query_params:
        if not _is_int_annotation(_annotation(field)):
            continue
        for raw in request.query_params.getlist(field.alias):
            if _out_of_range(raw):
                raise HTTPException(422, f"{field.alias} is out of range")
