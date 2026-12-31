"""5.0: ``projects_root`` on both sides, project discovery, migration errors, and where state goes."""

import os
import subprocess
import sys
from pathlib import Path

import pytest
from conftest import can_symlink, init_repo

from remote_code_assistant.config import AgentConfig, Settings, check_project_name, load_settings, write_settings
from remote_code_assistant.config.loader import render_toml
from remote_code_assistant.config.paths import default_state_dir
from remote_code_assistant.domain.exceptions import ConfigurationError
from remote_code_assistant.server.operations import build_operations, build_server_operations, resolve_state_dir
from remote_code_assistant.server.projects import ProjectSpec, discover, verify_project


def settings_from(tmp_path: Path, toml: str, **overrides) -> Settings:
    path = tmp_path / "server.toml"
    path.write_text(toml, encoding="utf-8")
    return load_settings(path, overrides, env={})


def toml_path(path: Path) -> str:
    return path.as_posix()  # forward slashes are valid in TOML basic strings on every platform


@pytest.fixture
def root(tmp_path):
    """A projects root with three repositories."""
    base = tmp_path / "srv"
    for name in ("alpha", "beta", "gamma"):
        init_repo(base / name)
    return base


def names(found):
    return [spec.name for spec in found]


# ---------------------------------------------------------------- names
@pytest.mark.parametrize("name", ["a", "my-api", "my_api", "api.v2", "A1", "x" * 64])
def test_valid_project_names(name):
    assert check_project_name(name) == name


@pytest.mark.parametrize("name", ["", "../x", "a b", "a/b", "-x", ".x", "x.", "con", "NUL", "com1.txt", "x" * 65, "é"])
def test_invalid_project_names(name):
    with pytest.raises(ValueError, match="not allowed"):
        check_project_name(name)


# ---------------------------------------------------------------- projects_root in the configuration
def test_both_sides_read_projects_root_from_the_file(tmp_path):
    settings = settings_from(
        tmp_path,
        '[server]\nprojects_root = "/srv/projects"\nexclude = ["archive-*", "tmp"]\n'
        '[client]\nprojects_root = "C:/dev"\n',
    )
    assert settings.server.projects_root == Path("/srv/projects")
    assert settings.server.exclude == ["archive-*", "tmp"]
    assert settings.client.projects_root == Path("C:/dev")


def test_projects_root_comes_from_the_environment_but_exclude_only_from_the_file():
    settings = load_settings(env={
        "RCA_SERVER_PROJECTS_ROOT": "/srv/p", "RCA_CLIENT_PROJECTS_ROOT": "/home/me/p", "RCA_SERVER_EXCLUDE": "x",
    })
    assert settings.server.projects_root == Path("/srv/p")
    assert settings.client.projects_root == Path("/home/me/p")
    assert settings.server.exclude == []


@pytest.mark.parametrize(
    ("toml", "message"),
    [
        ('[server]\nproject = "/srv/my-app"\n', r"\[server\]\.project was removed in 5\.0: set \[server\]\.projects_root"),
        ('[client]\nproject = "C:/dev/my-app"\n', r"\[client\]\.project was removed in 5\.0: set \[client\]\.projects_root"),
        ('[client]\nuse = "my-app"\n', r"\[client\]\.use was removed in 5\.0.*/use NAME"),
        ('[projects.my-app]\npath = "/srv/my-app"\n', r"\[projects\.<name>\] tables were removed in 5\.0.*exclude"),
        ('[projects.my-app]\nlocal_path = "C:/dev/my-app"\n', r"\[projects\.<name>\] tables were removed"),
    ],
)
def test_settings_removed_in_5_say_what_replaces_them(tmp_path, toml, message):
    with pytest.raises(ConfigurationError, match=message):
        settings_from(tmp_path, toml)


@pytest.mark.parametrize(
    ("variable", "replacement"),
    [("RCA_SERVER_PROJECT", "RCA_SERVER_PROJECTS_ROOT"), ("RCA_CLIENT_PROJECT", "RCA_CLIENT_PROJECTS_ROOT"),
     ("RCA_CLIENT_USE", "/use NAME")],
)
def test_environment_variables_removed_in_5_say_what_replaces_them(variable, replacement):
    with pytest.raises(ConfigurationError, match=f"{variable} was removed in 5.0.*{replacement}"):
        load_settings(env={variable: "x"})


def test_projects_root_and_exclude_survive_writing_and_reading(tmp_path):
    settings = load_settings(env={}, overrides={"server": {"projects_root": Path("/srv/p")}})
    settings.server.exclude = ["archive-*"]
    target = tmp_path / "out.toml"
    write_settings(target, settings)
    text = target.read_text(encoding="utf-8")
    assert 'exclude = ["archive-*"]' in text
    reloaded = load_settings(target, env={})
    assert reloaded.server.projects_root == Path("/srv/p") and reloaded.server.exclude == ["archive-*"]


def test_render_toml_writes_lists_of_values_and_skips_empty_ones():
    text = render_toml({"server": {"timeout": 5.0, "exclude": ["a", "b"], "none": [], "unset": None}})
    assert text.strip() == '[server]\ntimeout = 5.0\nexclude = ["a", "b"]'


# ---------------------------------------------------------------- [execution]
def test_parallel_jobs_need_docker_runtime(tmp_path):
    assert load_settings(env={}).execution.max_concurrent_jobs == 1
    docker = settings_from(tmp_path, "[execution]\nmax_concurrent_jobs = 3\n")
    assert docker.execution.max_concurrent_jobs == 3
    with pytest.raises(ConfigurationError, match="requires at least one docker-runtime agent"):
        Settings(agents=[AgentConfig(name="gemini", runtime="host")])
    with pytest.raises(ConfigurationError, match="invalid configuration"):
        settings_from(tmp_path, "[execution]\nmax_concurrent_jobs = 0\n")


def test_environment_can_set_concurrency():
    assert load_settings(env={"RCA_EXECUTION_MAX_CONCURRENT_JOBS": "2"}).execution.max_concurrent_jobs == 2


# ---------------------------------------------------------------- discovery
def test_every_git_repository_directly_inside_the_root_is_a_project_named_after_its_folder(root):
    found = discover(root)
    assert names(found) == ["alpha", "beta", "gamma"]
    assert {spec.root for spec in found} == {(root / name).resolve() for name in ("alpha", "beta", "gamma")}


def test_folders_that_are_not_projects_are_skipped(root):
    (root / "plain-folder").mkdir()  # no .git
    (root / "notes.txt").write_text("x")  # a file
    init_repo(root / ".hidden")
    (root / "has space").mkdir()
    (root / "has space" / ".git").mkdir()  # a valid repository is not enough: the name must be servable
    init_repo(root / "alpha" / "nested")  # never recurses
    assert names(discover(root)) == ["alpha", "beta", "gamma"]


def test_a_worktree_or_submodule_with_a_git_file_is_a_project(root, tmp_path):
    subprocess.run(
        ["git", "-C", str(root / "alpha"), "commit", "-q", "--allow-empty", "-m", "x"], check=True,
        capture_output=True,
    )
    subprocess.run(
        ["git", "-C", str(root / "alpha"), "worktree", "add", "-q", str(root / "alpha-wt")], check=True,
        capture_output=True,
    )
    assert (root / "alpha-wt" / ".git").is_file()
    assert "alpha-wt" in names(discover(root))


def test_exclude_globs_hide_folders_regardless_of_letter_case(root):
    init_repo(root / "Archive-2020")
    assert names(discover(root, ["archive-*", "BETA"])) == ["alpha", "gamma"]


@pytest.mark.skipif(sys.platform == "win32", reason="needs a case-sensitive file system")
def test_names_that_differ_only_in_case_are_both_skipped(root):
    init_repo(root / "Alpha")
    assert names(discover(root)) == ["beta", "gamma"]


def test_symlinks_are_never_followed(root, tmp_path):
    outside = init_repo(tmp_path / "outside" / "secret")
    if not can_symlink(tmp_path):
        pytest.skip("symlinks not available")
    os.symlink(outside, root / "linked", target_is_directory=True)
    assert "linked" not in names(discover(root))


@pytest.mark.skipif(sys.platform != "win32", reason="junctions exist on Windows only")
def test_windows_junctions_are_never_followed(root, tmp_path):
    outside = init_repo(tmp_path / "outside" / "secret")
    subprocess.run(["cmd", "/c", "mklink", "/J", str(root / "junction"), str(outside)], check=True, capture_output=True)
    assert (root / "junction" / ".git").exists()  # it does lead to a repository ...
    assert "junction" not in names(discover(root))  # ... which is outside the root, so it is not served


def test_a_missing_root_discovers_nothing(tmp_path):
    assert discover(tmp_path / "missing") == []


def test_a_project_must_be_the_top_of_its_own_working_tree(root):
    verify_project(ProjectSpec("alpha", (root / "alpha").resolve()))
    fake = root / "fake"
    fake.mkdir()
    (fake / ".git").write_text("gitdir: /nowhere\n")  # looks like a repository, is not one
    with pytest.raises(ConfigurationError, match="not a usable Git working tree"):
        verify_project(ProjectSpec("fake", fake))


# ---------------------------------------------------------------- where state goes
def test_one_in_process_project_keeps_the_state_layout_of_earlier_releases(tmp_path, root):
    ops = build_operations(load_settings(env={}), root / "alpha", "t" * 20)
    expected = default_state_dir(root / "alpha").resolve()
    assert ops.state_dir == expected
    assert ops.store is not None and ops.store.directory == expected
    assert (ops.audit.path.parent, ops.audit.path.name) == (expected, "audit.jsonl")
    explicit = load_settings(env={}, overrides={"server": {"state_dir": tmp_path / "state"}})
    assert build_operations(explicit, root / "alpha", "t" * 20).store.directory == (tmp_path / "state").resolve()


def test_each_project_keeps_the_job_history_it_had_as_a_4x_single_project_server(root):
    ops = build_server_operations(load_settings(env={}), root, "t" * 20)
    alpha = ops.store_for(ProjectSpec("alpha", root / "alpha"))
    beta = ops.store_for(ProjectSpec("beta", root / "beta"))
    assert alpha.directory == default_state_dir(root / "alpha").resolve()
    assert beta.directory == default_state_dir(root / "beta").resolve()
    assert ops.store_for(ProjectSpec("alpha", root / "alpha")) is alpha  # made once
    assert ops.store is None  # "the" store is ambiguous with two
    # the audit log is about the whole server: a folder of its own, keyed by the projects root
    assert ops.audit.path.parent == ops.state_dir
    assert ops.state_dir not in {alpha.directory, beta.directory}
    assert build_server_operations(load_settings(env={}), root, "t" * 20).state_dir == ops.state_dir


def test_a_chosen_state_directory_gets_a_folder_per_project(tmp_path, root):
    settings = load_settings(env={}, overrides={"server": {"state_dir": tmp_path / "state"}})
    ops = build_server_operations(settings, root, "t" * 20)
    base = (tmp_path / "state").resolve()
    assert ops.state_dir == base and ops.audit.path == base / "audit.jsonl"
    assert ops.store_for(ProjectSpec("alpha", root / "alpha")).directory == base / "projects" / "alpha"


def test_state_and_token_files_must_stay_out_of_the_projects_root(root):
    inside = load_settings(env={}, overrides={"server": {"state_dir": root / ".rca-state"}})
    with pytest.raises(ConfigurationError, match="state directory must be outside"):
        resolve_state_dir(inside, root)
    tokens_inside = load_settings(env={}, overrides={"security": {"tokens_file": root / "tokens.json"}})
    with pytest.raises(ConfigurationError, match="token file must be outside"):
        build_server_operations(tokens_inside, root, "t" * 20)


def test_notifiers_are_per_project_and_only_exist_when_configured(root):
    ops = build_server_operations(load_settings(env={}), root, "t" * 20)
    assert ops.notifier_for("alpha") is None and ops.notifiers == {}
    configured = load_settings(env={}, overrides={"notifications": {"webhook_url": "https://hooks.example/x"}})
    ops = build_server_operations(configured, root, "t" * 20)
    assert ops.notifier_for("alpha").project == "alpha" and ops.notifier_for("beta").project == "beta"


def test_persistence_off_leaves_no_stores_at_all(root):
    settings = load_settings(env={}, overrides={"server": {"persist": False, "audit_log": False}})
    ops = build_server_operations(settings, root, "t" * 20)
    assert ops.store_for(ProjectSpec("alpha", root / "alpha")) is None
    assert ops.stores == {} and ops.audit is None and ops.state_dir is None
