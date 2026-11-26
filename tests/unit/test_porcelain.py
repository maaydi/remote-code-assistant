import pytest

from remote_code_assistant.sync.inspector import parse_porcelain_v1_z


def test_parses_all_entry_kinds_without_whitespace_splitting():
    raw = (
        b" M src/a file.py\0"
        b"A  new dir/caf\xc3\xa9.txt\0"
        b"R  src/api/new route.py\0src/api/old route.py\0"
        b"?? untracked \xe2\x9c\x93.bin\0"
        b"MM both.txt\0"
        b" D gone.txt\0"
    )
    entries = parse_porcelain_v1_z(raw)
    assert [(e.code, e.path, e.orig_path) for e in entries] == [
        (" M", "src/a file.py", None),
        ("A ", "new dir/café.txt", None),
        ("R ", "src/api/new route.py", "src/api/old route.py"),
        ("??", "untracked ✓.bin", None),
        ("MM", "both.txt", None),
        (" D", "gone.txt", None),
    ]
    assert entries[2].is_rename and entries[3].is_untracked


def test_paths_with_leading_spaces_and_newlines_are_preserved():
    entries = parse_porcelain_v1_z(b"??  leading space\nnewline\0")
    assert entries[0].path == " leading space\nnewline"


def test_rejects_rename_without_source():
    with pytest.raises(ValueError):
        parse_porcelain_v1_z(b"R  new.txt\0")


def test_rejects_malformed_record():
    with pytest.raises(ValueError):
        parse_porcelain_v1_z(b"XYZ\0")
