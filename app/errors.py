"""One error shape everywhere: {"code": ..., "message": ..., "request_id": ...}."""


class ApiError(Exception):
    def __init__(self, status: int, code: str, message: str):
        super().__init__(message)
        self.status = status
        self.code = code
        self.message = message

    def body(self, request_id: str) -> dict:
        return {"code": self.code, "message": self.message, "request_id": request_id}


def not_found(what: str) -> ApiError:
    return ApiError(404, "NOT_FOUND", f"{what} not found")
