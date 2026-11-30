from fastapi import HTTPException

from app.shayaribox.services.content import Conflict, NotFound


def http_error(e: NotFound) -> HTTPException:
    """Same error style as the Kahani routes that return a code: {"detail": {"code", "message"}}."""
    return HTTPException(409 if isinstance(e, Conflict) else 404, {"code": e.code, "message": e.message})
