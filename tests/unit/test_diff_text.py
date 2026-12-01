import pytest

from remote_code_assistant.sync.diff import BINARY_NOTICE, clean_selector, unified_diff, within


def diff(old, new, **kwargs):
    return unified_diff("a.txt", "a.txt", old, new, **kwargs)


def test_modification_is_a_git_style_unified_diff():
    binary, text = diff(b"one\ntwo\n", b"one\n2\n")
    assert not binary
    assert text.splitlines()[:2] == ["--- a/a.txt", "+++ b/a.txt"]
    assert "-two" in text and "+2" in text


def test_added_and_deleted_files_use_dev_null():
    _, added = diff(None, b"x\n")
    _, deleted = diff(b"x\n", None)
    assert added.startswith("--- /dev/null\n+++ b/a.txt\n") and "+x" in added
    assert deleted.startswith("--- a/a.txt\n+++ /dev/null\n") and "-x" in deleted


def test_labels_name_the_sides():
    _, text = diff(b"1\n", b"2\n", old_label=" (local)", new_label=" (remote)")
    assert "--- a/a.txt (local)" in text and "+++ b/a.txt (remote)" in text


def test_line_ending_differences_alone_are_not_a_change():
    assert diff(b"a\r\nb\r\n", b"a\nb\n") == (False, "")


def test_missing_final_newline_does_not_glue_lines_together():
    _, text = diff(b"a\nb", b"a\nc")
    assert "-b\n\\ No newline at end of file\n+c\n\\ No newline at end of file\n" in text


@pytest.mark.parametrize("data", [b"\x00\x01binary", b"\xff\xfe\xfa not utf-8"])
def test_binary_content_is_reported_not_dumped(data):
    assert diff(b"text\n", data) == (True, BINARY_NOTICE)
    assert diff(data, data) == (True, "")


def test_empty_new_file_has_no_body():
    assert diff(None, b"") == (False, "")


@pytest.mark.parametrize("path, selector, expected", [
    ("src/a.py", "src/a.py", True),
    ("src/a.py", "src", True),
    ("src/a.py", "sr", False),
    ("src/a.py", "src/a.py/x", False),
])
def test_within_matches_whole_path_components(path, selector, expected):
    assert within(path, selector) is expected


@pytest.mark.parametrize("text, expected", [
    (None, ""), ("", ""), ("./src/", "src"), ("src\\api\\users.py", "src/api/users.py"), ("  /src  ", "src"),
])
def test_clean_selector(text, expected):
    assert clean_selector(text) == expected
