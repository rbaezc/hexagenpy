"""Compiled HTTP endpoints and their execution (the request hot path)."""

import logging
from collections.abc import Awaitable, Callable, Mapping
from dataclasses import dataclass

from hexagenpy.contracts import ir
from hexagenpy.contracts.endpoint import HttpBinding
from hexagenpy.core.app import App
from hexagenpy.core.context import RequestContext
from hexagenpy.core.error_mapping import ErrorInfo
from hexagenpy.core.invoke import CompiledOperation
from hexagenpy.errors import ContractError, ErrorKind
from hexagenpy.transports.http.binding import OperationBinder, RequestValidationError
from hexagenpy.transports.http.request import HttpError, HttpRequest
from hexagenpy.transports.http.responses import (
    Message,
    Send,
    encode,
    send_bytes,
    send_problem,
    send_stream,
)
from hexagenpy.transports.http.security import SecurityScheme, authenticate

__all__ = ["HttpEndpoint", "RawRoute", "run_endpoint"]

logger = logging.getLogger("hexagenpy.http")


@dataclass(frozen=True, slots=True)
class HttpEndpoint:
    compiled: CompiledOperation
    binding: HttpBinding
    binder: OperationBinder
    is_stream: bool
    is_void: bool
    schemes: tuple[SecurityScheme, ...] | None = None
    """Schemes that may authenticate the call; ``None`` means public."""

    @property
    def operation(self) -> ir.Operation:
        return self.compiled.operation

    @classmethod
    def build(
        cls, app: App, op: ir.Operation, schemes: Mapping[str, SecurityScheme] | None = None
    ) -> "HttpEndpoint":
        binding: HttpBinding = op.bindings["http"]
        return cls(
            compiled=app.invoker.compiled(op.id),
            binding=binding,
            binder=OperationBinder(op, binding),
            is_stream=op.kind == "stream",
            is_void=isinstance(op.returns, ir.Void),
            schemes=_schemes_for(op, schemes or {}),
        )

    @property
    def status(self) -> int:
        """Declared status; ``None``-returning endpoints default to 204 No Content."""
        if self.is_void and self.binding.status == 200:
            return 204
        return self.binding.status


def _schemes_for(
    op: ir.Operation, available: Mapping[str, SecurityScheme]
) -> tuple[SecurityScheme, ...] | None:
    if op.security is None:
        return None
    if not available:
        raise ContractError(f"{op.id} requires auth but HttpApp has no security= schemes")
    unknown = [name for name in op.security if name not in available]
    if unknown:
        raise ContractError(
            f"{op.id}: unknown security scheme(s) {unknown}; configured: {sorted(available)}"
        )
    names = op.security or tuple(available)
    return tuple(available[name] for name in names)


@dataclass(frozen=True, slots=True)
class RawRoute:
    """A framework-internal route (OpenAPI document, docs UI)."""

    handler: Callable[[HttpRequest, Send], Awaitable[None]]


async def run_endpoint(app: App, endpoint: HttpEndpoint, request: HttpRequest, send: Send) -> None:
    started = False

    async def tracking_send(message: Message) -> None:
        nonlocal started
        started = True
        await send(message)

    try:
        if endpoint.schemes is not None:
            await authenticate(request, endpoint.schemes)
        kwargs = await endpoint.binder.bind(request)
        async with app.container.request_scope({RequestContext: request}) as scope:
            result = await app.invoker.call(endpoint.compiled, kwargs, scope)
            status, headers = _response_options(endpoint, request)
            if endpoint.is_stream:
                await send_stream(tracking_send, status, result, headers=headers)
                return
        if endpoint.is_void:
            await send_bytes(send, status, b"", content_type=None, headers=headers)
            return
        body = encode(result)
        await send_bytes(send, status, body, headers=headers, head=request.method == "HEAD")
    except RequestValidationError as exc:
        info = ErrorInfo(ErrorKind.VALIDATION, "request_validation_failed", "invalid request")
        await send_problem(send, info, errors=exc.errors)
    except HttpError as exc:
        info = ErrorInfo(ErrorKind.VALIDATION, exc.code, exc.detail)
        await send_problem(send, info, status=exc.status, headers=exc.headers)
    except Exception as exc:
        if started:  # headers already sent: the only option is to end the stream
            logger.error("error while streaming %s", endpoint.operation.id, exc_info=exc)
            await send({"type": "http.response.body", "body": b""})
            return
        await send_problem(send, app.errors.to_info(exc))


def _response_options(
    endpoint: HttpEndpoint, request: HttpRequest
) -> tuple[int, list[tuple[bytes, bytes]]]:
    meta = request.pending_response()
    if meta is None:
        return endpoint.status, []
    return meta.status or endpoint.status, meta.headers
