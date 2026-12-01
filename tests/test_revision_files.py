"""A rewritten revision file is always the one that runs."""

import importlib.util
import os
import py_compile

import pytest
from click.testing import CliRunner

from ch_migrate import migration_runner, runner
from ch_migrate.cli import main
from ch_migrate.rebase import RebaseChange, apply_rebase, parse_migration
from ch_migrate.revision_files import discard_revision_bytecode, write_revision

_FIRST = "def upgrade():\n    return 'empty!'\n"
_SECOND = "def upgrade():\n    return 'filled'\n"
_WHEN = 1_700_000_000


@pytest.fixture
def stale(tmp_path):
    """A revision rewritten within the second, at the same size, after Python cached it."""
    path = tmp_path / "2026_01_01_0000_add_thing.py"
    _write_at(path, _FIRST)
    py_compile.compile(str(path))
    assert len(_FIRST) == len(_SECOND)
    return path


@pytest.fixture
def stale_project(tmp_path, monkeypatch, stale):
    """A project whose only revision has a stale cache, as an older version left it."""
    versions = tmp_path / "migrations" / "versions"
    versions.mkdir(parents=True)
    path = versions / stale.name
    _write_at(path, _FIRST)
    py_compile.compile(str(path))
    _write_at(path, _SECOND)
    monkeypatch.chdir(tmp_path)
    return path


def test_equal_size_rewrite_in_one_second_would_run_the_old_code(stale):
    # The hazard itself: without dropping the cache, Python runs the first version.
    _write_at(stale, _SECOND)
    assert _load(stale).upgrade() == "empty!"


def test_write_revision_runs_what_is_on_disk(stale):
    write_revision(stale, _SECOND)
    os.utime(stale, (_WHEN, _WHEN))
    assert _load(stale).upgrade() == "filled"


def test_discard_revision_bytecode_covers_every_revision(stale):
    _write_at(stale, _SECOND)
    discard_revision_bytecode(stale.parent)
    assert _load(stale).upgrade() == "filled"


def test_discard_revision_bytecode_ignores_a_cache_it_cannot_remove(stale, monkeypatch):
    def refuse(self, missing_ok=False):
        raise PermissionError(str(self))

    monkeypatch.setattr("pathlib.Path.unlink", refuse)
    discard_revision_bytecode(stale.parent)


def test_discard_revision_bytecode_accepts_a_missing_directory(tmp_path):
    discard_revision_bytecode(tmp_path / "versions")


def test_up_drops_a_stale_cache_before_alembic_loads_a_revision(stale_project, monkeypatch):
    seen = []
    monkeypatch.setattr(migration_runner, "_alembic_config", lambda *args: None)
    monkeypatch.setattr(
        migration_runner.command,
        "upgrade",
        lambda *args: seen.append(_load(stale_project).upgrade()),
    )
    migration_runner.run_upgrade(migration_runner.Upgrade("dev"))
    assert seen == ["filled"]


def test_down_drops_a_stale_cache_before_alembic_loads_a_revision(stale_project, monkeypatch):
    seen = []

    class Process:
        stdout = iter(())

        def __init__(self, *args, **kwargs):
            seen.append(_load(stale_project).upgrade())

        def __enter__(self):
            return self

        def __exit__(self, *exc):
            return None

        def wait(self):
            return 0

    monkeypatch.setattr(runner, "alembic_env", lambda environment: {})
    monkeypatch.setattr(runner.subprocess, "Popen", Process)
    runner.run_migrations("dev", ["downgrade", "-1"], verbose=False)
    assert seen == ["filled"]


def test_rebase_runs_the_new_parent(tmp_path):
    path = tmp_path / "2026_01_01_0000_b.py"
    old, new = "aaaaaaaaaaaa", "bbbbbbbbbbbb"
    _write_at(path, f"revision = 'cccccccccccc'\ndown_revision = '{old}'\n")
    py_compile.compile(str(path))
    migration = parse_migration(path)
    apply_rebase([RebaseChange(migration, old, new)])
    os.utime(path, (_WHEN, _WHEN))
    assert _load(path).down_revision == new


@pytest.mark.parametrize("options", [[], ["--irreversible", "It drops data"], ["--exchange"]])
def test_new_leaves_no_bytecode_from_the_template(tmp_path, monkeypatch, options):
    assert CliRunner().invoke(main, ["init", str(tmp_path), "--name", "demo"]).exit_code == 0
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("CH_DEV_MIGRATION_PASSWORD", "test-only")
    table = ["--table", "logs"]
    result = CliRunner().invoke(main, ["new", "dev", "add_status", *table, *options])
    assert result.exit_code == 0, result.output
    [revision] = (tmp_path / "migrations" / "versions").glob("*.py")
    cached = importlib.util.cache_from_source(str(revision))
    assert not os.path.exists(cached)


def _write_at(path, content):
    path.write_text(content)
    os.utime(path, (_WHEN, _WHEN))


def _load(path):
    spec = importlib.util.spec_from_file_location("revision_under_test", path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module
