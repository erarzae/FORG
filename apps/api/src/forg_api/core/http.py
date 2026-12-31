"""What every HTTP request and answer of the API goes through, before any route."""

import json

from starlette.types import ASGIApp, Message, Receive, Scope, Send

# Far above the largest JSON request that any route accepts, even fully escaped.
MAX_BODY_BYTES = 1024 * 1024
UPLOAD_PATH = "/api/v1/repositories/zip"
_HEADERS = (
    (b"x-content-type-options", b"nosniff"),
    (b"referrer-policy", b"no-referrer"),
    (b"cache-control", b"no-store"),
)


class _TooLarge(Exception):
    pass


class RequestGuard:
    """Refuses oversized requests before they are read, and adds security headers.

    FastAPI reads a JSON body before it checks who is calling, so without this anyone could
    make the process hold a body of any size.
    """

    def __init__(self, app: ASGIApp, *, max_upload_bytes: int) -> None:
        self.app = app
        self.max_upload_bytes = max_upload_bytes

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return
        limit = self.max_upload_bytes if scope["path"] == UPLOAD_PATH else MAX_BODY_BYTES
        started = too_large = False
        received = 0

        async def guarded_receive() -> Message:
            nonlocal received, too_large
            message = await receive()
            received += len(message.get("body", b""))
            if received > limit:
                too_large = True
                raise _TooLarge
            return message

        async def guarded_send(message: Message) -> None:
            nonlocal started
            if too_large and not started:
                return  # Whatever the application made of the cut-off body.
            if message["type"] == "http.response.start":
                started = True
                present = {name.lower() for name, _ in message.get("headers", [])}
                message = {
                    **message,
                    "headers": [
                        *message.get("headers", []),
                        *(item for item in _HEADERS if item[0] not in present),
                    ],
                }
            await send(message)

        declared = next(
            (value for name, value in scope["headers"] if name == b"content-length"), b""
        )
        if declared.isdigit() and int(declared) > limit:
            await self._refuse(guarded_send)
            return
        try:
            await self.app(scope, guarded_receive, guarded_send)
        except Exception:
            if not too_large or started:
                raise
        if too_large and not started:
            too_large = False
            await self._refuse(guarded_send)

    @staticmethod
    async def _refuse(send: Send) -> None:
        body = json.dumps({"detail": "The request is too large."}).encode()
        await send(
            {
                "type": "http.response.start",
                "status": 413,
                "headers": [
                    (b"content-type", b"application/json"),
                    (b"content-length", str(len(body)).encode()),
                    (b"connection", b"close"),
                ],
            }
        )
        await send({"type": "http.response.body", "body": body})
