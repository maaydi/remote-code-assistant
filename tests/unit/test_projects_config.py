"""R5 (3.4): ``[projects.<name>]``, ``[execution]``, the project list a server starts with, and where state goes."""

from pathlib import Path

import pytest
from conftest import init_repo

from remote_code_assistant.config import (
    AgentConfig,
    ProjectSettings,
    Settings,
    check_project_name,
    load_settings,
    write_settings,
)
from remote_code_assistant.config.loader import render_toml
from remote_code_assistant.config.paths import default_state_dir
from remote_code_assistant.domain.exceptions import ConfigurationError, NotAGitRepositoryError
from remote_code_assistant.server.operations import build_operations, resolve_state_dir
from remote_code_assistant.server.projects import ProjectSpec, resolve_specs


def settings_from(tmp_path: Path, toml: str, **overrides) -> Settings:
    path = tmp_path / "server.toml"
    path.write_text(toml, encoding="utf-8")
    return load_settings(path, overrides)


def toml_path(path: Path) -> str:
    return path.as_posix()  # forward slashes are valid in TOML basic strings on every platform


@pytest.fixture
def trio(tmp_path):
    return {name: init_repo(tmp_path / "srv" / name) for name in ("alpha", "beta", "gamma")}


# ---------------------------------------------------------------- names
@pytest.mark.parametrize("name", ["a", "my-api", "my_api", "api.v2", "A1", "x" * 64])
def test_valid_project_names(name):
    assert check_project_name(name) == name


@pytest.mark.parametrize("name", ["", "../x", "a b", "a/b", "-x", ".x", "x.", "con", "NUL", "com1.txt", "x" * 65, "é"])
def test_invalid_project_names(name):
    with pytest.raises(ValueError, match="not allowed"):
        check_project_name(name)


def test_the_configuration_rejects_an_invalid_project_name(tmp_path):
    with pytest.raises(ConfigurationError, match="not allowed"):
        settings_from(tmp_path, '[projects."bad name"]\npath = "/x"\n')


# ---------------------------------------------------------------- reading the tables
def test_server_and_client_entries_share_one_table_shape(tmp_path, trio):
    settings = settings_from(
        tmp_path,
        f"""
[projects.alpha]
path = "{toml_path(trio["alpha"])}"

[projects.beta]
path = "{toml_path(trio["beta"])}"
enabled = false

[projects.laptop-only]
local_path = "C:/dev/laptop-only"
""",
    )
    assert list(settings.projects) == ["alpha", "beta", "laptop-only"]
    assert settings.projects["alpha"].enabled is True and settings.projects["beta"].enabled is False
    assert settings.projects["laptop-only"].local_path == Path("C:/dev/laptop-only")


def test_unknown_keys_in_a_project_table_are_errors(tmp_path):
    with pytest.raises(ConfigurationError, match="invalid configuration"):
        settings_from(tmp_path, '[projects.alpha]\npaht = "/typo"\n')


def test_client_use_comes_from_the_file_the_environment_or_the_command_line(tmp_path):
    assert settings_from(tmp_path, '[client]\nuse = "alpha"\n').client.use == "alpha"
    assert load_settings(env={"RCA_CLIENT_USE": "beta"}).client.use == "beta"
    assert load_settings(env={"RCA_CLIENT_USE": "beta"}, overrides={"client": {"use": "gamma"}}).client.use == "gamma"
    assert load_settings(env={}).client.use is None


# ---------------------------------------------------------------- [execution]
def test_parallel_jobs_need_docker_runtime(tmp_path):
    assert load_settings(env={}).execution.max_concurrent_jobs == 1
    docker = settings_from(tmp_path, "[execution]\nmax_concurrent_jobs = 3\n")
    assert docker.execution.max_concurrent_jobs == 3
    with pytest.raises(ConfigurationError, match="requires at least one docker-runtime agent"):
        Settings(agents=[AgentConfig(name="gemini", runtime="host")])
    # one job at a time is fine with any runtime
    assert settings_from(tmp_path, "").execution.max_concurrent_jobs == 1
    with pytest.raises(ConfigurationError, match="invalid configuration"):
        settings_from(tmp_path, "[execution]\nmax_concurrent_jobs = 0\n")


def test_environment_can_set_concurrency_agent_runtime_checked(tmp_path):
    assert load_settings(env={"RCA_EXECUTION_MAX_CONCURRENT_JOBS": "2"}).execution.max_concurrent_jobs == 2
    with pytest.raises(ConfigurationError, match="requires at least one docker-runtime agent"):
        Settings(agents=[AgentConfig(name="agent", runtime="host")])


# ---------------------------------------------------------------- which projects a server starts with
def test_without_a_projects_table_the_single_project_is_named_after_its_folder(tmp_path, trio):
    [spec] = resolve_specs(load_settings(overrides={"server": {"project": trio["alpha"]}}, env={}))
    assert (spec.name, spec.root.resolve()) == ("alpha", trio["alpha"].resolve())


def test_the_current_directory_is_the_default_single_project(trio, monkeypatch):
    monkeypatch.chdir(trio["beta"])
    [spec] = resolve_specs(load_settings(env={}))
    assert spec.name == "beta"


def test_projects_are_served_under_their_configured_names_in_order(tmp_path, trio):
    settings = settings_from(
        tmp_path,
        f"""
[projects.web]
path = "{toml_path(trio["alpha"])}"
[projects.api]
path = "{toml_path(trio["beta"])}"
""",
    )
    specs = resolve_specs(settings)
    assert [(s.name, s.root.resolve()) for s in specs] == [
        ("web", trio["alpha"].resolve()),
        ("api", trio["beta"].resolve()),
    ]


def test_disabled_projects_are_not_served_and_all_disabled_is_an_error(tmp_path, trio):
    def table(name, disabled):
        extra = "enabled = false\n" if disabled else ""
        return f'[projects.{name}]\npath = "{toml_path(trio[name])}"\n{extra}'

    assert [s.name for s in resolve_specs(settings_from(tmp_path, table("alpha", True) + table("beta", False)))] == [
        "beta"
    ]
    with pytest.raises(ConfigurationError, match="every .* disabled"):
        resolve_specs(settings_from(tmp_path, table("alpha", True) + table("beta", True)))


def test_server_project_and_projects_entries_cannot_be_mixed(tmp_path, trio):
    settings = settings_from(
        tmp_path,
        f'[projects.alpha]\npath = "{toml_path(trio["alpha"])}"\n',
        server={"project": trio["beta"]},
    )
    with pytest.raises(ConfigurationError, match="either \\[server\\].project .* or \\[projects"):
        resolve_specs(settings)


def test_client_only_entries_do_not_conflict_with_the_single_project_shorthand(tmp_path, trio):
    settings = settings_from(
        tmp_path,
        '[projects.alpha]\nlocal_path = "C:/dev/alpha"\n',
        server={"project": trio["beta"]},
    )
    [spec] = resolve_specs(settings)
    assert spec.name == "beta"


def test_a_project_must_be_a_git_working_tree(tmp_path, trio):
    plain = tmp_path / "plain"
    plain.mkdir()
    settings = settings_from(
        tmp_path,
        f"""
[projects.alpha]
path = "{toml_path(trio["alpha"])}"
[projects.broken]
path = "{toml_path(plain)}"
""",
    )
    with pytest.raises(NotAGitRepositoryError):
        resolve_specs(settings)


def test_two_projects_may_not_share_or_nest_repositories(tmp_path, trio):
    nested = init_repo(trio["alpha"] / "vendor" / "inner")
    same = f"""
[projects.one]
path = "{toml_path(trio["alpha"])}"
[projects.two]
path = "{toml_path(trio["alpha"])}"
"""
    with pytest.raises(ConfigurationError, match="'one' and 'two' are the same repository"):
        resolve_specs(settings_from(tmp_path, same))

    def pair(outer_name, inner_name):
        return (
            f'[projects.{outer_name}]\npath = "{toml_path(trio["alpha"])}"\n'
            f'[projects.{inner_name}]\npath = "{toml_path(nested)}"\n'
        )

    with pytest.raises(ConfigurationError, match="overlap"):
        resolve_specs(settings_from(tmp_path, pair("outer", "inner")))
    # the order they are listed in does not matter
    with pytest.raises(ConfigurationError, match="overlap"):
        resolve_specs(settings_from(tmp_path, pair("zzz", "aaa")))


def test_names_that_differ_only_in_case_collide_on_case_insensitive_disks(tmp_path, trio):
    settings = settings_from(
        tmp_path,
        f"""
[projects.Alpha]
path = "{toml_path(trio["alpha"])}"
[projects.alpha]
path = "{toml_path(trio["beta"])}"
""",
    )
    with pytest.raises(ConfigurationError, match="differ only in letter case"):
        resolve_specs(settings)


# ---------------------------------------------------------------- writing the configuration back
def test_nested_project_tables_survive_writing_and_reading(tmp_path):
    settings = Settings(
        projects={
            "my-api": ProjectSettings(local_path=Path("C:/dev/my-api")),
            "dotted.name": ProjectSettings(path=Path("/srv/x"), enabled=False),
        }
    )
    target = tmp_path / "out.toml"
    write_settings(target, settings)
    text = target.read_text(encoding="utf-8")
    assert "[projects.my-api]" in text and '[projects."dotted.name"]' in text
    reloaded = load_settings(target, env={})
    assert reloaded.projects == settings.projects


def test_render_toml_keeps_flat_sections_and_skips_empty_tables():
    text = render_toml({"client": {"timeout": 5.0, "use": None}, "projects": {"a": {"local_path": None}}})
    assert text.strip() == "[client]\ntimeout = 5.0"


# ---------------------------------------------------------------- where state goes
def test_one_project_keeps_the_state_layout_of_earlier_releases(tmp_path, trio, monkeypatch):
    settings = load_settings(env={})
    ops = build_operations(settings, trio["alpha"], "t" * 20)
    expected = default_state_dir(trio["alpha"]).resolve()
    assert ops.state_dir == expected
    assert ops.store is not None and ops.store.directory == expected
    assert (ops.audit.path.parent, ops.audit.path.name) == (expected, "audit.jsonl")
    explicit = load_settings(env={}, overrides={"server": {"state_dir": tmp_path / "state"}})
    assert build_operations(explicit, trio["alpha"], "t" * 20).store.directory == (tmp_path / "state").resolve()


def test_each_of_several_projects_has_its_own_job_history_and_one_audit_log(tmp_path, trio):
    specs = [ProjectSpec("alpha", trio["alpha"]), ProjectSpec("beta", trio["beta"])]
    ops = build_operations(load_settings(env={}), specs, "t" * 20)
    # without a chosen state directory every project keeps the folder it had as a single project ...
    assert ops.stores["alpha"].directory == default_state_dir(trio["alpha"]).resolve()
    assert ops.stores["beta"].directory == default_state_dir(trio["beta"]).resolve()
    assert ops.store is None  # "the" store is ambiguous with two
    # ... and the audit log, which is about the whole server, has a folder of its own
    assert ops.audit.path.parent == ops.state_dir
    assert ops.state_dir not in {s.directory for s in ops.stores.values()}


def test_a_chosen_state_directory_gets_a_folder_per_project(tmp_path, trio):
    specs = [ProjectSpec("alpha", trio["alpha"]), ProjectSpec("beta", trio["beta"])]
    settings = load_settings(env={}, overrides={"server": {"state_dir": tmp_path / "state"}})
    ops = build_operations(settings, specs, "t" * 20)
    base = (tmp_path / "state").resolve()
    assert ops.state_dir == base and ops.audit.path == base / "audit.jsonl"
    assert {n: s.directory for n, s in ops.stores.items()} == {
        "alpha": base / "projects" / "alpha",
        "beta": base / "projects" / "beta",
    }


def test_state_and_token_files_must_stay_out_of_every_project(trio, tmp_path):
    specs = [ProjectSpec("alpha", trio["alpha"]), ProjectSpec("beta", trio["beta"])]
    inside_beta = load_settings(env={}, overrides={"server": {"state_dir": trio["beta"] / ".state"}})
    with pytest.raises(ConfigurationError, match="state directory must be outside"):
        resolve_state_dir(inside_beta, specs)
    tokens_inside = load_settings(env={}, overrides={"security": {"tokens_file": trio["beta"] / "tokens.json"}})
    with pytest.raises(ConfigurationError, match="token file must be outside"):
        build_operations(tokens_inside, specs, "t" * 20)


def test_notifiers_are_per_project_and_only_exist_when_configured(trio):
    specs = [ProjectSpec("alpha", trio["alpha"]), ProjectSpec("beta", trio["beta"])]
    assert build_operations(load_settings(env={}), specs, "t" * 20).notifiers == {}
    configured = load_settings(env={}, overrides={"notifications": {"webhook_url": "https://hooks.example/x"}})
    ops = build_operations(configured, specs, "t" * 20)
    assert {name: n.project for name, n in ops.notifiers.items()} == {"alpha": "alpha", "beta": "beta"}


def test_persistence_off_leaves_no_stores_at_all(trio):
    specs = [ProjectSpec("alpha", trio["alpha"]), ProjectSpec("beta", trio["beta"])]
    settings = load_settings(env={}, overrides={"server": {"persist": False, "audit_log": False}})
    ops = build_operations(settings, specs, "t" * 20)
    assert ops.stores == {} and ops.audit is None and ops.state_dir is None
