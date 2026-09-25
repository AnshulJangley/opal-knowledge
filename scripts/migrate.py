"""
Migration runner for the opal RAG database.

Usage:
    python scripts/migrate.py                  # REFUSED without sign-off (safe default)
    python scripts/migrate.py --status         # list applied / pending migrations
    python scripts/migrate.py --dry-run        # show SQL without executing
    python scripts/migrate.py --apply-signed-off 001_tenants_rls.sql   # apply one
    python scripts/migrate.py --apply-signed-off all                   # apply all pending

Migrations live in sql/migrations/ and are applied in filename order.
Applied migrations are recorded in the schema_migrations table so the runner
is idempotent — re-running never replays an already-applied file.

SIGN-OFF GATE (read this before running against a live database):
    Applying a migration is DANGEROUS by default here. The box carries gated
    migrations — 001_tenants_rls.sql (tenants/RLS; roadmap D3) and
    002_document_delete.sql (tombstone delete) — and the standing operator
    rule is: migrations 001/002 are NEVER applied to the live `agentic_rag`
    database without explicit sign-off.

    Therefore a bare `python scripts/migrate.py` (no --status, no --dry-run)
    REFUSES before it even opens a connection: it exits non-zero, names every
    pending migration, and tells you the exact sign-off command. To actually
    apply, you must pass --apply-signed-off <filename> (repeatable) or
    --apply-signed-off all — that flag IS the operator sign-off. Only the
    named migrations are applied; any other pending migration is skipped and
    reported. Unauthorized apply attempts never touch the database.

    `--status` and `--dry-run` are read-only and need no sign-off.

Connection: reads DATABASE_URL from the environment (or .env via python-dotenv).
"""

import argparse
import asyncio
import os
import re
import sys
from pathlib import Path

import asyncpg
from dotenv import load_dotenv

load_dotenv()

MIGRATIONS_DIR = Path(__file__).parent.parent / "sql" / "migrations"

# DDL that creates the tracking table if it doesn't exist yet.
BOOTSTRAP_SQL = """
CREATE TABLE IF NOT EXISTS schema_migrations (
    filename   TEXT        PRIMARY KEY,
    applied_at TIMESTAMPTZ NOT NULL DEFAULT now()
);
"""


def _migration_files() -> list[Path]:
    """Return migration files sorted by filename (lexicographic = numeric prefix order)."""
    files = sorted(MIGRATIONS_DIR.glob("*.sql"))
    if not files:
        print(f"No migration files found in {MIGRATIONS_DIR}", file=sys.stderr)
    return files


async def _applied(conn: asyncpg.Connection) -> set[str]:
    rows = await conn.fetch("SELECT filename FROM schema_migrations")
    return {r["filename"] for r in rows}


# A migration may declare how to tell whether its effect is already present:
#
#     -- @probe: SELECT to_regclass('public.idx_documents_active') IS NOT NULL
#
# The probe must be a single expression returning a boolean. Declaring one is
# opt-in: a migration without a probe is reported exactly as before, so this
# adds information and never guesses.
PROBE_RE = re.compile(r"^\s*--\s*@probe:\s*(?P<sql>.+?)\s*$", re.MULTILINE)


def _probe_sql(path: Path) -> str | None:
    """The probe expression a migration declares, or None."""
    match = PROBE_RE.search(path.read_text(encoding="utf-8"))
    return match.group("sql") if match else None


async def _in_effect(conn: asyncpg.Connection, path: Path) -> bool | None:
    """Whether a pending migration's effect is already present.

    Returns None when the migration declares no probe (unknown, not "no"), so
    the caller can tell "we cannot say" from "we checked and it is absent".
    A probe that errors is False rather than an exception: a probe naming a
    table that does not exist is the normal way to express "not applied yet".
    """
    sql = _probe_sql(path)
    if not sql:
        return None
    try:
        return bool(await conn.fetchval(sql))
    except Exception as exc:  # noqa: BLE001 - any failure means "not in effect"
        print(
            f"  probe for {path.name} failed ({type(exc).__name__}); "
            "treating as not applied",
            file=sys.stderr,
        )
        return False


async def run_status(conn: asyncpg.Connection) -> None:
    applied = await _applied(conn)
    files = _migration_files()
    if not files:
        return
    print(f"{'STATUS':<20} FILENAME")
    print("-" * 60)
    drifted = []
    for f in files:
        if f.name in applied:
            status = "applied"
        else:
            # The ledger says pending. That is not the same as "its effect is
            # missing": a migration can be applied by hand, by an earlier
            # runner, or by a schema.sql that already carries its DDL, leaving
            # the file unrecorded while the database is correct. Reporting a
            # bare "pending" there is what misled an operator into thinking a
            # live column was missing -- see U6.
            present = await _in_effect(conn, f)
            if present:
                status = "pending (IN EFFECT)"
                drifted.append(f.name)
            else:
                status = "pending"
        print(f"{status:<20} {f.name}")

    if drifted:
        print()
        print(
            "The following are unrecorded in schema_migrations, but their "
            "declared effect is already present in this database:"
        )
        for name in drifted:
            print(f"  {name}")
        print(
            "Re-applying is only safe for an idempotent migration. To "
            "reconcile the ledger without running any DDL:"
        )
        print(
            f"    python scripts/migrate.py "
            f"{' '.join('--mark-applied ' + n for n in drifted)}"
        )


def _refuse(files: list[Path]) -> int:
    """Print the sign-off refusal and return a non-zero exit code.

    Runs BEFORE any database connection, so an unauthorized apply can never
    touch the database even accidentally.
    """
    names = " ".join(f"--apply-signed-off {f.name}" for f in files)
    print("REFUSED: applying migrations requires explicit sign-off.", file=sys.stderr)
    print(file=sys.stderr)
    print(f"{'FILENAME':<40} STATUS", file=sys.stderr)
    for f in files:
        print(f"{f.name:<40} pending (no sign-off)", file=sys.stderr)
    print(file=sys.stderr)
    print(
        "Nothing was applied and no database connection was opened.", file=sys.stderr
    )
    print(
        "To apply a migration you must sign off on it explicitly, e.g.:",
        file=sys.stderr,
    )
    print(f"    python scripts/migrate.py {names}", file=sys.stderr)
    print("    python scripts/migrate.py --apply-signed-off all", file=sys.stderr)
    print(file=sys.stderr)
    print(
        "Standing rule: migrations 001/002 are NEVER applied to the live "
        "agentic_rag database without sign-off.",
        file=sys.stderr,
    )
    return 2


async def run_migrate(
    conn: asyncpg.Connection, dry_run: bool = False, signed_off: set[str] | None = None
) -> int:
    applied = await _applied(conn)
    files = _migration_files()
    pending = [f for f in files if f.name not in applied]
    signed_off = signed_off or set()

    if not pending:
        print("All migrations already applied - nothing to do.")
        return 0

    if dry_run:
        for path in pending:
            # Print a trimmed preview of the SQL.
            sql = path.read_text(encoding="utf-8")
            preview = re.sub(r"\s+", " ", sql).strip()[:200]
            print(f"[dry-run] Would apply {path.name}")
            print(f"  {preview}{'...' if len(sql) > 200 else ''}")
        return 0

    authorize_all = "all" in signed_off
    to_apply = [
        p
        for p in pending
        if authorize_all or p.name in signed_off
    ]
    skipped = [p for p in pending if p not in to_apply]

    for path in to_apply:
        sql = path.read_text(encoding="utf-8")
        print(f"SIGNED OFF - applying {path.name} ...")
        async with conn.transaction():
            await conn.execute(sql)
            await conn.execute(
                "INSERT INTO schema_migrations (filename) VALUES ($1)", path.name
            )
        print(f"  OK  {path.name}")

    for path in skipped:
        print(f"SKIPPED (no sign-off): {path.name}")

    if skipped:
        print(
            f"\n{len(to_apply)} migration(s) applied, "
            f"{len(skipped)} skipped (no sign-off). "
            "Re-run with --apply-signed-off <file> to apply the skipped ones.",
            file=sys.stderr,
        )
        return 3

    print(f"\n{len(to_apply)} migration(s) applied.")
    return 0


async def run_mark_applied(
    conn: asyncpg.Connection, names: set[str]
) -> int:
    """Record migrations as applied WITHOUT executing their DDL.

    This exists because the ledger and the database can disagree in the
    honest direction: the effect is live but the file was never recorded
    (U6). Re-running the DDL is the usual remedy, but it is only safe for an
    idempotent migration, and it is the wrong tool when the migration is
    already fully in effect.

    The guard is the point: a migration can only be marked applied when it
    declares a probe AND that probe confirms the effect is present. A
    migration with no probe cannot be marked at all -- "we cannot verify it"
    must never be recorded as "applied". This keeps the primitive from
    becoming a way to silence the runner.
    """
    applied = await _applied(conn)
    files = _migration_files()
    pending = [f for f in files if f.name not in applied]
    authorize_all = "all" in names

    if not pending:
        print("All migrations already recorded - nothing to mark.")
        return 0

    targets = [f for f in pending if authorize_all or f.name in names]
    unknown = [
        n for n in names if n != "all" and n not in {f.name for f in files}
    ]
    for name in unknown:
        print(f"No such migration: {name}", file=sys.stderr)

    confirmed, unverifiable = [], []
    for path in targets:
        if await _in_effect(conn, path) is True:
            confirmed.append(path)
        else:
            unverifiable.append(path)

    for path in confirmed:
        await conn.execute(
            "INSERT INTO schema_migrations (filename) VALUES ($1) "
            "ON CONFLICT (filename) DO NOTHING",
            path.name,
        )
        print(f"MARKED APPLIED (probe confirms it is in effect): {path.name}")

    for path in unverifiable:
        why = (
            "declares no @probe, so its effect cannot be verified"
            if _probe_sql(path) is None
            else "its @probe reports the effect is NOT present"
        )
        print(f"REFUSED: {path.name} -- {why}", file=sys.stderr)

    if unverifiable or unknown:
        print(
            f"\n{len(confirmed)} marked, {len(unverifiable)} refused. "
            "A refused migration was NOT recorded; apply it normally if it "
            "should be.",
            file=sys.stderr,
        )
        return 3

    print(f"\n{len(confirmed)} migration(s) marked applied.")
    return 0


async def main(args: argparse.Namespace) -> None:
    database_url = os.getenv("DATABASE_URL")
    if not database_url:
        print("Error: DATABASE_URL is not set.", file=sys.stderr)
        sys.exit(1)

    # Refuse unauthorized applies BEFORE connecting, so the refusal is safe
    # even against a live DATABASE_URL with unrecorded gated migrations.
    # Naming what to mark applied is itself the operator's explicit intent,
    # exactly as --apply-signed-off is.
    if not args.status and not args.dry_run and not args.mark_applied:
        files = _migration_files()
        if files and not args.apply_signed_off:
            sys.exit(_refuse(files))

    conn = await asyncpg.connect(database_url)
    try:
        # Ensure tracking table exists before anything else.
        await conn.execute(BOOTSTRAP_SQL)

        if args.status:
            await run_status(conn)
        elif args.mark_applied:
            sys.exit(await run_mark_applied(conn, set(args.mark_applied)))
        else:
            code = await run_migrate(
                conn,
                dry_run=args.dry_run,
                signed_off=set(args.apply_signed_off or []),
            )
            sys.exit(code)
    finally:
        await conn.close()


if __name__ == "__main__":
    # Windows consoles default to cp1252; never let a stray non-ASCII glyph in
    # a filename or message turn a successful run into a UnicodeEncodeError.
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(errors="replace")
    if hasattr(sys.stderr, "reconfigure"):
        sys.stderr.reconfigure(errors="replace")
    parser = argparse.ArgumentParser(description="opal database migration runner")
    parser.add_argument(
        "--status", action="store_true", help="List applied and pending migrations"
    )
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="Print SQL that would be applied without executing",
    )
    parser.add_argument(
        "--apply-signed-off",
        action="append",
        metavar="FILE_OR_all",
        help="Apply ONLY this pending migration (operator sign-off); repeatable, "
        "or pass `all` to apply every pending migration. Without it, apply is refused.",
    )
    parser.add_argument(
        "--mark-applied",
        action="append",
        metavar="FILE_OR_all",
        help="Record a migration as applied WITHOUT running its DDL (repeatable, "
        "or `all`). Refused unless the migration declares an @probe and that "
        "probe confirms its effect is already present in the database. Use when "
        "the ledger and the database disagree in the honest direction: the "
        "effect is live but the file was never recorded.",
    )
    asyncio.run(main(parser.parse_args()))
