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

from fastapi import HTTPException, WebSocketException, status
from fastapi.dependencies.utils import get_flat_dependant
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


def _reject(request: HTTPConnection, name: str) -> None:
    if request.scope.get("type") == "websocket":
        # HTTPException cannot answer a websocket handshake; policy-violation close.
        raise WebSocketException(status.WS_1008_POLICY_VIOLATION, f"{name} is out of range")
    raise HTTPException(422, f"{name} is out of range")


def reject_out_of_range_ints(request: HTTPConnection) -> None:
    # HTTPConnection, not Request: this is a router-level dependency, so it also
    # runs for the router's websocket routes (chat), where a ``Request`` param
    # cannot be injected and every handshake failed with a TypeError.
    route = request.scope.get("route")
    dependant = getattr(route, "dependant", None)
    if dependant is None:
        return
    flat = get_flat_dependant(dependant, skip_repeats=True)
    for field in flat.path_params:
        raw = request.path_params.get(field.alias)
        if isinstance(raw, str) and _is_int_annotation(field.field_info.annotation) and _out_of_range(raw):
            _reject(request, field.alias)
    for field in flat.query_params:
        if not _is_int_annotation(field.field_info.annotation):
            continue
        for raw in request.query_params.getlist(field.alias):
            if _out_of_range(raw):
                _reject(request, field.alias)
