"""
BED startup: run bbsengine6 startup then ensure the bed role exists.

This module is the entry point for ``python -m bed.startup``.  It first
delegates to bbsengine6.startup (which creates the database, core roles,
schema, functions, etc.) and then creates the ``bed`` PostgreSQL role
with LOGIN if it does not already exist, granting it USAGE on the
``engine`` schema.
"""

import sys

import psycopg

from bbsengine6 import database, io
from bbsengine6.database import BBSENGINE6_DBNAME_DEFAULT as BED_DATABASENAME_UNSET
from bbsengine6.startup import lib as startuplib


BED_ROLE = "bed_zoid6"


def _ensure_bed_token_table(args, conn):
    """Create ``engine.__bed_token`` (hashed bearer tokens) as the owner.

    Runs only from ``bed --install``. The service start path never creates it.
    """
    io.echo(
        f"{{var:labelcolor}}bed token table {{var:valuecolor}}engine.__bed_token"
        f"{{var:labelcolor}}: ",
        end="",
    )
    # Order matters: token and sysop functions, message read/send/commit
    # functions, then service grants that revoke install-only rights from bed.
    for sqlfile in (
        "bed_token.sql",
        "bed_token_functions.sql",
        "bed_sysop_check.sql",
        "bed_message_read_functions.sql",
        "bed_message_send.sql",
        "bed_message_commit.sql",
        "bed_group_functions.sql",
        "bed_bank_functions.sql",
        "bed_bank_op_functions.sql",
        "bed_lastlogin_functions.sql",
        "bed_client_exit_functions.sql",
        "bed_login_failed_functions.sql",
        "bed_service_grants.sql",
    ):
        ok = database.importsql(args, sqlfile, conn=conn, rollback=False, package="bed")
        if ok is False:
            io.echo(f"{{level.error}} fail ({sqlfile}) ", level="error")
            return False
    io.echo(f"{{level.ok}} ok  ")
    return True


OWNER_OBJ_ROLE = "bed_obj"


def _ensure_owner_obj_role(args, conn):
    """Create the NOLOGIN ``bed_obj`` owner role if it does not exist. Idempotent.

    Owns bed's objects once zoid6's owner step has transferred them. NOSUPERUSER,
    NOCREATEDB, NOCREATEROLE, NOLOGIN, INHERIT, matching casino_obj.
    """
    io.echo(
        f"{{var:labelcolor}}role {{var:valuecolor}}{OWNER_OBJ_ROLE}{{var:labelcolor}}: ",
        end="",
    )
    if database.rolexists(args, OWNER_OBJ_ROLE, conn=conn) is False:
        io.echo("create ", end="")
        if database.createrol(
            args,
            OWNER_OBJ_ROLE,
            conn=conn,
            superuser=False,
            login=False,
            inherit=True,
            createdb=False,
            createrole=False,
        ) is False:
            io.echo(f"{{level.error}} fail ", level="error")
            return False
        io.echo(f"{{level.ok}} ok  ")
    else:
        io.echo(f"{{level.ok}} ok  ", level="ok")
    return True


def _ensure_bed_role(args, conn):
    """Create the ``bed`` role with LOGIN if it does not exist, and grant
    it USAGE on the ``engine`` schema."""
    io.echo(
        f"{{var:labelcolor}}role {{var:valuecolor}}{BED_ROLE}{{var:labelcolor}}: ",
        end="",
    )
    if database.rolexists(args, BED_ROLE, conn=conn) is False:
        io.echo("create ", end="")
        if database.createrol(
            args,
            BED_ROLE,
            conn=conn,
            superuser=False,
            login=True,
            inherit=False,
            createdb=False,
            createrole=False,
        ) is False:
            io.echo(f"{{level.error}} fail ", level="error")
            return False
        io.echo(f"{{level.ok}} ok  ")
    else:
        io.echo(f"{{level.ok}} ok  ", level="ok")

    io.echo(
        f"{{var:labelcolor}}schema priv {{var:valuecolor}}engine{{var:labelcolor}}"
        f" -> {{var:valuecolor}}{BED_ROLE}{{var:labelcolor}}: ",
        end="",
    )
    if database.manage_schema_priv(
        args, "grant", "usage", "engine", BED_ROLE, conn=conn
    ) is False:
        io.echo(f"{{level.error}} fail ", level="error")
        return False
    io.echo(f"{{level.ok}} ok  ")
    return True


def verify_install(args) -> bool:
    """Read-only check used on the service start path.

    Confirms the target database is reachable and the ``engine`` schema
    exists. Does not run the superuser gate, DDL, or grants; those belong
    to ``bed --install``, run once per install by the owner.
    """
    try:
        pool = database.getpool(args, dbname=args.databasename)
        with database.connect(args, pool=pool) as conn:
            present = database.schemaexists(args, "engine", conn=conn)
    except (
        ConnectionError,
        TimeoutError,
        OSError,
        psycopg.OperationalError,
    ) as exc:
        io.echo(f"bed-startup: cannot verify install: {exc}", level="error")
        return False
    if present is not True:
        io.echo(
            "bed-startup: install not present (schema 'engine' missing). "
            "Run 'bed --install' once as the install owner.",
            level="error",
        )
        return False
    return True


def ensure_startup(args):
    """Start-up entry point.

    With ``args.install`` set, runs the owner bootstrap (bbsengine6 startup,
    the bed role, the token table). Casino's setup is
    not part of it. Otherwise only verifies the install is present via
    :func:`verify_install`, so the service start path needs no superuser
    and no DDL.

    Idempotent: safe to call repeatedly.  Returns True on success, False
    on failure.  Non-interactive: does not parse arguments or call
    sys.exit.

    Connection-level failures (database unreachable, missing database,
    connection refused, OS-level socket errors, psycopg OperationalError
    when the target database is missing) are caught at the top level
    and rendered as a one-line friendly message via
    :func:`bbsengine6.io.echo` with ``level="error"`` so the
    ``bin/bed-startup`` shim exits cleanly with a useful message rather
    than a Python traceback.
    """
    if not getattr(args, "install", False):
        return verify_install(args)

    # 5.3: refuse before any SQL runs when the database name was never configured.
    if getattr(args, "databasename", None) in (None, "", BED_DATABASENAME_UNSET):
        io.echo(
            "bed --install: no database configured. Pass --databasename <db> "
            "(the database bed's objects are created in). Refusing to run.",
            level="error",
        )
        return False

    # require_registration (on by default) makes bbsengine6 refuse a module that has not called register(). The bootstrap
    # module is ours to register for this run, so register it before running it. The check stays on for everything else.
    from bbsengine6 import module as bbs_module
    import importlib
    bootstrap_main = importlib.import_module("bbsengine6.startup.main")

    bbs_module.register("main", "bbsengine6.startup.main", "install", {
        "init": bootstrap_main.init,
        "access": bootstrap_main.access,
        "buildargs": bootstrap_main.buildargs,
        "main": bootstrap_main.main,
    })
    # bbsengine6's startup runs its stages from bbsengine6.backend, and each stage runs its sub-checks the same way. Every
    # one is checked through module.check, so each must be registered. Registering them here is the whole fix.
    import importlib
    bootstrap_checks = (
        "stage_zero", "stage_one",
        # stage_zero's sub-checks
        "checkcreatedb", "checkdatabase", "checkextensions", "checkroles", "checkzoid6role",
        "checkfunctions", "checkzoid6owner", "checksuperuser", "checkwebserverrole",
        # stage_one's sub-checks
        "checkbank", "checkchannel", "checkclasses", "checkengine", "checkmemberflag",
        "checkmember_moniker_format", "checkmessage", "checkpasswordformat",
    )
    for name in bootstrap_checks:
        mod = importlib.import_module(f"bbsengine6.backend.{name}")
        api = {
            "init": getattr(mod, "init", lambda *a, **k: True),
            "access": getattr(mod, "access", lambda *a, **k: True),
            "buildargs": getattr(mod, "buildargs", lambda *a, **k: None),
            "main": mod.main,
        }
        # Stages are looked up by their bare name (runstage); sub-checks by their full backend path (stage_zero's loop).
        bbs_module.register(name, f"bbsengine6.backend.{name}", "install", api)
        bbs_module.register(f"bbsengine6.backend.{name}", f"bbsengine6.backend.{name}", "install", api)
    try:
        result = startuplib.runmodule(args, "main")
    except (
        ConnectionError,
        TimeoutError,
        OSError,
        psycopg.OperationalError,
    ) as exc:
        io.echo(
            f"bed-startup: cannot reach database: {exc}",
            level="error",
        )
        return False
    if result is not True:
        io.echo("bbsengine6 startup failed, skipping bed role setup", level="error")
        return False

    try:
        pool = database.getpool(args, dbname=args.databasename)
    except (
        ConnectionError,
        TimeoutError,
        OSError,
        psycopg.OperationalError,
    ) as exc:
        io.echo(
            f"bed-startup: cannot build database pool: {exc}",
            level="error",
        )
        return False
    try:
        with database.connect(args, pool=pool) as conn:
            ok = _ensure_bed_role(args, conn)
            if not _ensure_owner_obj_role(args, conn):
                conn.rollback()
                io.echo("bed_obj owner role setup failed", level="error")
                return False
            if not ok:
                conn.rollback()
                io.echo("bed role setup failed", level="error")
                return False
            ok = _ensure_bed_token_table(args, conn)
            if not ok:
                conn.rollback()
                io.echo("bed token table setup failed", level="error")
                return False
            conn.commit()
    except (
        ConnectionError,
        TimeoutError,
        OSError,
        psycopg.OperationalError,
    ) as exc:
        io.echo(
            f"bed-startup: database connection failed: {exc}",
            level="error",
        )
        return False
    # Casino setup is not bed's job; it is run by its own install step.

    # 5.2: report bed's own install status from its manifest. Read-only.
    status_ok = _report_bed_status(args)

    io.echo("bed startup complete", level="ok")
    return status_ok


def _report_bed_status(args) -> bool:
    """Print installed / partial / not installed for bed's objects. True only when installed."""
    import json
    from importlib import resources

    from bbsengine6.backend import objects

    try:
        text = resources.files("bed").joinpath("sql/objects.json").read_text(encoding="utf-8")
        manifest = objects.load_manifest(json.loads(text))
        pool = database.getpool(args, dbname=args.databasename)
        with database.connect(args, pool=pool) as conn:
            report = objects.check_objects(args, manifest, conn=conn)
    except Exception as exc:  # noqa: BLE001 - a status failure must be reported, not raised
        io.echo(f"bed: cannot read install status: {exc}", level="error")
        return False
    total = len(manifest.objects)
    if report.status == objects.STATUS_INSTALLED:
        io.echo(f"bed: installed ({len(report.present)}/{total})", level="ok")
        return True
    io.echo(
        f"bed: {report.status} ({len(report.present)}/{total})",
        level="error",
    )
    for obj in report.missing:
        io.echo(f"  missing: {obj.label()}", level="error")
    return False


def main(args=None):
    """CLI entry point for ``bed-startup`` or ``python -m bed.startup``."""
    if args is None:
        parser = startuplib.buildargs()
        args = parser.parse_args()
    return ensure_startup(args)


if __name__ == "__main__":
    sys.exit(0 if main() else 1)
