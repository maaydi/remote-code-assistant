import base64
import hashlib

import pytest
from pydantic import ValidationError

from remote_code_assistant.domain.enums import FileOperation
from remote_code_assistant.domain.exceptions import ChecksumMismatchError
from remote_code_assistant.domain.models import FileChange


def _change(data: bytes, **overrides) -> FileChange:
    fields = dict(
        path="a.bin",
        operation=FileOperation.ADDED,
        mode="100644",
        size=len(data),
        sha256=hashlib.sha256(data).hexdigest(),
        oid="0" * 40,
        content=base64.b64encode(data).decode(),
        encoding="base64",
    )
    fields.update(overrides)
    return FileChange(**fields)


def test_decodes_binary_and_empty_content():
    assert _change(b"\x00\xff\x10").decoded_content() == b"\x00\xff\x10"
    assert _change(b"").decoded_content() == b""


def test_detects_checksum_mismatch():
    tampered = base64.b64encode(b"evil").decode()
    with pytest.raises(ChecksumMismatchError, match="checksum"):
        _change(b"good", content=tampered).decoded_content()


def test_detects_size_mismatch_and_invalid_base64():
    with pytest.raises(ChecksumMismatchError, match="size"):
        _change(b"abc", size=4).decoded_content()
    with pytest.raises(ChecksumMismatchError, match="base64"):
        _change(b"abc", content="!!not base64!!").decoded_content()


def test_validation_of_operation_specific_fields():
    with pytest.raises(ValidationError):
        _change(b"x", operation=FileOperation.RENAMED)  # missing old_path
    with pytest.raises(ValidationError):
        _change(b"x", content=None)  # added without content
    with pytest.raises(ValidationError):
        _change(b"x", mode="160000")  # submodules are not transferable
    deleted = FileChange(path="gone.txt", operation=FileOperation.DELETED, base_oid="1" * 40)
    assert deleted.content is None
