"""Form bodies: ``application/x-www-form-urlencoded`` and ``multipart/form-data``.

The whole body is read first (bounded by ``HttpApp(max_body_size=...)``) and then split
into fields; files become :class:`~hexagenpy.contracts.files.UploadFile` values. The
fields are validated against the form Model with one ``msgspec.convert`` pass.
"""

from email.message import Message
from typing import Any
from urllib.parse import parse_qsl

import msgspec

from hexagenpy.contracts.files import UploadFile
from hexagenpy.transports.http.request import HttpError, HttpRequest

__all__ = ["FORM_MEDIA_TYPES", "FormDecoder", "parse_multipart", "parse_urlencoded"]

URLENCODED = "application/x-www-form-urlencoded"
MULTIPART = "multipart/form-data"
FORM_MEDIA_TYPES = (MULTIPART, URLENCODED)
MAX_PARTS = 1000

FormValue = str | UploadFile


def _malformed(detail: str) -> HttpError:
    return HttpError(400, f"malformed form body: {detail}", code="malformed_form")


def parse_urlencoded(body: bytes) -> list[tuple[str, FormValue]]:
    try:
        text = body.decode()
    except UnicodeDecodeError:
        raise _malformed("not valid UTF-8") from None
    return list(parse_qsl(text, keep_blank_values=True, max_num_fields=MAX_PARTS))


def _header_param(headers: Message, header: str, name: str) -> str | None:
    value = headers.get_param(name, header=header)
    if value is None or isinstance(value, str):
        return value
    return str(value[2])  # RFC 2231 (charset, language, value)


def parse_multipart(body: bytes, content_type: str) -> list[tuple[str, FormValue]]:
    envelope = Message()
    envelope["content-type"] = content_type
    boundary = _header_param(envelope, "content-type", "boundary")
    if not boundary:
        raise _malformed("missing multipart boundary")
    chunks = (b"\r\n" + body).split(b"\r\n--" + boundary.encode("latin-1"))
    if len(chunks) < 2 or not chunks[-1].startswith(b"--"):
        raise _malformed("missing closing boundary")
    if len(chunks) - 2 > MAX_PARTS:
        raise _malformed(f"more than {MAX_PARTS} parts")
    fields: list[tuple[str, FormValue]] = []
    for chunk in chunks[1:-1]:
        head, sep, content = chunk.partition(b"\r\n\r\n")
        if not sep:
            raise _malformed("part without headers")
        headers = Message()
        for line in head.decode("latin-1").split("\r\n"):
            key, colon, value = line.partition(":")
            if colon:
                headers[key.strip()] = value.strip()
        field = _header_param(headers, "content-disposition", "name")
        if field is None:
            raise _malformed("part without a name")
        filename = _header_param(headers, "content-disposition", "filename")
        if filename is None:
            try:
                fields.append((field, content.decode()))
            except UnicodeDecodeError:
                raise _malformed(f"field {field!r} is not valid UTF-8") from None
        elif filename or content:  # browsers send an empty part for "no file chosen"
            media = headers.get("content-type", "application/octet-stream")
            upload = UploadFile(filename=filename, content_type=media, data=content)
            fields.append((field, upload))
    return fields


def _unwrap(info: Any) -> Any:
    while True:
        if isinstance(info, msgspec.inspect.Metadata):
            info = info.type
        elif isinstance(info, msgspec.inspect.UnionType):
            rest = [t for t in info.types if not isinstance(t, msgspec.inspect.NoneType)]
            if len(rest) != 1:
                return info
            info = rest[0]
        else:
            return info


_SEQUENCES = (
    msgspec.inspect.ListType,
    msgspec.inspect.SetType,
    msgspec.inspect.FrozenSetType,
    msgspec.inspect.VarTupleType,
)


def _is_file(info: Any) -> bool:
    info = _unwrap(info)
    if isinstance(info, _SEQUENCES):
        info = _unwrap(info.item_type)
    return isinstance(info, msgspec.inspect.StructType) and issubclass(info.cls, UploadFile)


class FormDecoder:
    """Decodes a form body into the form Model of one operation."""

    def __init__(self, py_type: Any) -> None:
        self.py_type = py_type
        info = _unwrap(msgspec.inspect.type_info(py_type))
        if not isinstance(info, msgspec.inspect.StructType):
            raise TypeError("a Form() parameter must be a Model")
        self.list_fields = frozenset(
            f.encode_name for f in info.fields if isinstance(_unwrap(f.type), _SEQUENCES)
        )
        self.has_files = any(_is_file(f.type) for f in info.fields)
        self.media_types = (MULTIPART,) if self.has_files else FORM_MEDIA_TYPES

    async def decode(self, request: HttpRequest) -> Any:
        """Return the validated Model; raises ``msgspec.ValidationError`` or ``HttpError``."""
        content_type = request.content_type
        body = await request.body()
        if content_type == MULTIPART:
            fields = parse_multipart(body, request.headers.get("content-type", ""))
        elif content_type == URLENCODED or (not content_type and not body):
            fields = parse_urlencoded(body)
        else:
            raise HttpError(
                415,
                f"unsupported media type {content_type!r}; send {MULTIPART} or {URLENCODED}",
                code="unsupported_media_type",
            )
        data: dict[str, Any] = {}
        for name, value in fields:
            if name in self.list_fields:
                data.setdefault(name, []).append(value)
            else:
                data[name] = value
        return msgspec.convert(data, self.py_type, strict=False)
