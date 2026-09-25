"""
Tests for the effect-aware half of scripts/migrate.py (U6).

The runner trusted the ledger absolutely: a migration whose filename was not
in `schema_migrations` was reported `pending`, full stop. That is not the same
claim as "its effect is missing". Migration 002 is fully live in the
`agentic_rag` database -- column, index, view filter and all -- while the
ledger records only 003 and 004, so `--status` told an operator that a column
which exists was pending. That misreading is the defect.

Two behaviours are pinned here, and the second is the one that matters:

  * `--status` distinguishes "pending" from "pending, but its effect is
    already present" by running a probe the migration declares itself.
  * `--mark-applied` can reconcile the ledger WITHOUT running DDL, but only
    for a migration that declares a probe AND whose probe confirms the effect
    is live. "We cannot verify it" must never be recordable as "applied" --
    otherwise the primitive is just a way to silence the runner.

No database is required: the connection is faked and the migrations directory
is a tmp_path, so the real `sql/migrations/` and the live DB are untouched.
"""

import importlib.util
from pathlib import Path

import pytest

SCRIPT = Path(__file__).resolve().parents[2] / "scripts" / "migrate.py"
_spec = importlib.util.spec_from_file_location("migrate", SCRIPT)
migrate = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(migrate)


class FakeConn:
    """Minimal asyncpg stand-in.

    `probe_map` is matched by substring against the probe SQL. A probe with no
    entry raises, which is how a probe naming a table that does not exist
    behaves in reality -- and is the path `_in_effect` must treat as "not
    applied" rather than letting it escape.
    """

    def __init__(self, applied=(), probe_map=None):
        self.applied = set(applied)
        self.probe_map = probe_map or {}
        self.executed = []

    async def fetch(self, sql, *args):
        assert "FROM schema_migrations" in sql
        return [{"filename": f} for f in sorted(self.applied)]

    async def fetchval(self, sql, *args):
        for token, value in self.probe_map.items():
            if token in sql:
                return value
        raise RuntimeError('relation "nope" does not exist')

    async def execute(self, sql, *args):
        self.executed.append((sql, args))
        if "INSERT INTO schema_migrations" in sql:
            self.applied.add(args[0])


def write_migration(dirpath: Path, name: str, probe: str | None = None) -> Path:
    lines = [f"-- {name} -- a migration for testing\n"]
    if probe is not None:
        lines.append(f"-- @probe: {probe}\n")
    lines.append("SELECT 1;\n")
    path = dirpath / name
    path.write_text("".join(lines), encoding="utf-8")
    return path


@pytest.fixture
def migrations(tmp_path, monkeypatch):
    """Point the runner at a throwaway migrations directory."""
    monkeypatch.setattr(migrate, "MIGRATIONS_DIR", tmp_path)
    return tmp_path


class TestProbeParsing:
    def test_reads_a_declared_probe(self, migrations):
        path = write_migration(
            migrations, "001_x.sql", probe="SELECT to_regclass('public.t') IS NOT NULL"
        )
        assert migrate._probe_sql(path) == (
            "SELECT to_regclass('public.t') IS NOT NULL"
        )

    def test_absent_probe_is_none_not_empty(self, migrations):
        # None means "cannot say", and the callers depend on that distinction.
        path = write_migration(migrations, "001_x.sql")
        assert migrate._probe_sql(path) is None

    def test_ignores_prose_that_merely_mentions_probe(self, migrations):
        path = migrations / "001_x.sql"
        path.write_text(
            "-- This migration has no @probe of its own.\n"
            "-- @probe-not-really: SELECT 1\n"
            "SELECT 1;\n",
            encoding="utf-8",
        )
        assert migrate._probe_sql(path) is None

    def test_real_migrations_all_declare_a_probe(self):
        # The shipped set is the thing operators actually run -- a migration
        # that forgot its probe would be silently unmarkable.
        real = Path(__file__).resolve().parents[2] / "sql" / "migrations"
        missing = [
            f.name for f in sorted(real.glob("*.sql")) if migrate._probe_sql(f) is None
        ]
        assert missing == []


class TestInEffect:
    # Marked explicitly, as every other async test in this repo is. pytest.ini
    # declares `asyncio_mode = auto`, but its section is named `[tool:pytest]`
    # -- the setup.cfg spelling, which pytest ignores in a file called
    # pytest.ini -- so auto mode has never actually been in force here. An
    # explicit mark is correct either way and does not depend on that being
    # fixed.
    pytestmark = pytest.mark.asyncio

    async def test_true_when_probe_confirms(self, migrations):
        path = write_migration(migrations, "001_x.sql", probe="SELECT true")
        conn = FakeConn(probe_map={"SELECT true": True})
        assert await migrate._in_effect(conn, path) is True

    async def test_false_when_probe_denies(self, migrations):
        path = write_migration(migrations, "001_x.sql", probe="SELECT false")
        conn = FakeConn(probe_map={"SELECT false": False})
        assert await migrate._in_effect(conn, path) is False

    async def test_none_when_no_probe_declared(self, migrations):
        path = write_migration(migrations, "001_x.sql")
        assert await migrate._in_effect(FakeConn(), path) is None

    async def test_a_raising_probe_is_false_not_an_exception(self, migrations, capsys):
        # A probe naming a table that does not exist is the normal way to say
        # "not applied yet" -- it must not take the runner down.
        path = write_migration(migrations, "001_x.sql", probe="SELECT from nowhere")
        assert await migrate._in_effect(FakeConn(), path) is False
        assert "treating as not applied" in capsys.readouterr().err


class TestStatusReportsDrift:
    pytestmark = pytest.mark.asyncio

    async def test_pending_but_in_effect_is_labelled_distinctly(
        self, migrations, capsys
    ):
        write_migration(migrations, "001_new.sql", probe="SELECT fresh")
        write_migration(migrations, "002_live.sql", probe="SELECT present")
        conn = FakeConn(
            applied={"003_done.sql"},
            probe_map={"SELECT fresh": False, "SELECT present": True},
        )
        write_migration(migrations, "003_done.sql", probe="SELECT done")

        await migrate.run_status(conn)
        out = capsys.readouterr().out

        assert "pending (IN EFFECT)  002_live.sql" in out
        assert "pending              001_new.sql" in out
        assert "applied              003_done.sql" in out

    async def test_names_the_reconcile_command(self, migrations, capsys):
        write_migration(migrations, "002_live.sql", probe="SELECT present")
        await migrate.run_status(
            FakeConn(probe_map={"SELECT present": True})
        )
        out = capsys.readouterr().out
        assert "--mark-applied 002_live.sql" in out

    async def test_says_nothing_extra_when_there_is_no_drift(
        self, migrations, capsys
    ):
        write_migration(migrations, "001_new.sql", probe="SELECT fresh")
        await migrate.run_status(FakeConn())
        out = capsys.readouterr().out
        assert "IN EFFECT" not in out
        assert "mark-applied" not in out


class TestMarkAppliedGuard:
    pytestmark = pytest.mark.asyncio

    async def test_marks_a_probe_confirmed_migration(self, migrations, capsys):
        write_migration(migrations, "002_live.sql", probe="SELECT present")
        conn = FakeConn(probe_map={"SELECT present": True})

        code = await migrate.run_mark_applied(conn, {"002_live.sql"})

        assert code == 0
        assert conn.applied == {"002_live.sql"}
        assert "MARKED APPLIED" in capsys.readouterr().out

    async def test_REFUSES_a_migration_with_no_probe(self, migrations, capsys):
        # The property that keeps this from being a way to silence the runner:
        # unverifiable must never become "applied".
        write_migration(migrations, "001_noprobe.sql")
        conn = FakeConn()

        code = await migrate.run_mark_applied(conn, {"001_noprobe.sql"})

        assert code != 0
        assert conn.applied == set()
        assert conn.executed == []
        assert "declares no @probe" in capsys.readouterr().err

    async def test_REFUSES_a_migration_whose_probe_denies(self, migrations, capsys):
        write_migration(migrations, "001_new.sql", probe="SELECT fresh")
        conn = FakeConn(probe_map={"SELECT fresh": False})

        code = await migrate.run_mark_applied(conn, {"001_new.sql"})

        assert code != 0
        assert conn.applied == set()
        assert "NOT present" in capsys.readouterr().err

    async def test_all_marks_only_what_it_can_verify(self, migrations, capsys):
        write_migration(migrations, "001_live.sql", probe="SELECT present")
        write_migration(migrations, "002_new.sql", probe="SELECT fresh")
        write_migration(migrations, "003_noprobe.sql")
        conn = FakeConn(probe_map={"SELECT present": True, "SELECT fresh": False})

        code = await migrate.run_mark_applied(conn, {"all"})

        assert code != 0
        assert conn.applied == {"001_live.sql"}
        err = capsys.readouterr().err
        assert "002_new.sql" in err and "003_noprobe.sql" in err

    async def test_is_a_no_op_when_everything_is_recorded(self, migrations, capsys):
        write_migration(migrations, "001_live.sql", probe="SELECT present")
        conn = FakeConn(applied={"001_live.sql"})

        code = await migrate.run_mark_applied(conn, {"001_live.sql"})

        assert code == 0
        assert conn.executed == []
        assert "nothing to mark" in capsys.readouterr().out

    async def test_reports_an_unknown_filename(self, migrations, capsys):
        write_migration(migrations, "001_live.sql", probe="SELECT present")
        conn = FakeConn(probe_map={"SELECT present": True})

        code = await migrate.run_mark_applied(conn, {"999_typo.sql"})

        assert code != 0
        assert "No such migration" in capsys.readouterr().err

    async def test_never_runs_the_migration_ddl(self, migrations):
        # The whole point versus applying: only the ledger row is written.
        write_migration(migrations, "001_live.sql", probe="SELECT present")
        conn = FakeConn(probe_map={"SELECT present": True})

        await migrate.run_mark_applied(conn, {"001_live.sql"})

        sqls = " ".join(sql for sql, _ in conn.executed)
        assert "INSERT INTO schema_migrations" in sqls
        assert "SELECT 1" not in sqls
