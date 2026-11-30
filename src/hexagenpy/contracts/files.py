"""``UploadFile``: a file received from a client, usable in any contract.

Over HTTP it arrives as a ``multipart/form-data`` part (see ``Form`` in the HTTP
transport); the OpenAPI document shows it as ``{"type": "string", "format": "binary"}``::

    class AvatarForm(Model):
        user_id: int
        avatar: UploadFile
        extra: list[UploadFile] = []
"""

from typing import ClassVar

from hexagenpy.contracts.model import Model

__all__ = ["UPLOAD_FILE_NAME", "UploadFile"]

UPLOAD_FILE_NAME = "UploadFile"


class UploadFile(Model):
    """An uploaded file, fully read into memory (bounded by the transport's body limit)."""

    __contract_name__: ClassVar[str | None] = UPLOAD_FILE_NAME

    filename: str
    content_type: str = "application/octet-stream"
    data: bytes = b""

    @property
    def size(self) -> int:
        return len(self.data)

    def text(self, encoding: str = "utf-8") -> str:
        return self.data.decode(encoding)
