"""Dashboard API error helpers."""

from fastapi import HTTPException


def forbidden():
    return HTTPException(status_code=403, detail="Manager role required")


def not_found(msg: str):
    return HTTPException(status_code=404, detail=msg)


def bad_request(msg: str):
    return HTTPException(status_code=400, detail=msg)