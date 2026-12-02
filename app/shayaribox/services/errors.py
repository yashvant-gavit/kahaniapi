from fastapi import HTTPException


class ApiError(HTTPException):
    """{"detail": {"code", "message", ...}}: the same error style as the other routes."""

    def __init__(self, status: int, code: str, message: str, **extra):
        super().__init__(status, {"code": code, "message": message, **extra})
