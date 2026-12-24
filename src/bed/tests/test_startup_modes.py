"""Install-time vs runtime startup modes.

The service start path must not run the bbsengine6 bootstrap (which
includes the superuser gate and DDL). Only ``bed --install``, run once
per install by the owner, runs the full bootstrap.
"""

import argparse
from contextlib import nullcontext
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import bed.startup as bedstartup
from bed.lib import buildargs


def _args(install: bool):
    parser = argparse.ArgumentParser()
    buildargs(parser)
    args = parser.parse_args([])
    args.install = install
    args.databasename = "zoid6"
    return args


def test_buildargs_defines_install_flag():
    parser = argparse.ArgumentParser()
    buildargs(parser)
    assert parser.parse_args([]).install is False
    assert parser.parse_args(["--install"]).install is True


def test_runtime_does_not_run_bootstrap():
    args = _args(install=False)
    with patch.object(bedstartup.startuplib, "runmodule") as bootstrap, \
         patch.object(bedstartup, "verify_install", return_value=True) as verify:
        assert bedstartup.ensure_startup(args) is True
    bootstrap.assert_not_called()
    verify.assert_called_once()


def test_install_runs_full_bootstrap():
    args = _args(install=True)
    with patch("bbsengine6.module.run", return_value=True) as bootstrap, \
         patch.object(bedstartup.database, "getpool") as getpool, \
         patch.object(bedstartup.database, "connect") as connect, \
         patch.object(bedstartup, "_ensure_bed_role", return_value=True), \
         patch.object(bedstartup, "_ensure_owner_obj_role", return_value=True), \
         patch.object(bedstartup, "_report_bed_status", return_value=True), \
         patch.object(bedstartup, "verify_install") as verify:
        connect.return_value.__enter__.return_value = MagicMock()
        assert bedstartup.ensure_startup(args) is True
    bootstrap.assert_called_once_with(args, "bbsengine6.startup", bootstrap=True)
    verify.assert_not_called()


def test_verify_install_true_when_engine_schema_present():
    args = _args(install=False)
    with patch.object(bedstartup.database, "getpool") as getpool, \
         patch.object(bedstartup.database, "connect") as connect, \
         patch.object(bedstartup.database, "schemaexists", return_value=True) as exists:
        connect.return_value.__enter__.return_value = MagicMock()
        assert bedstartup.verify_install(args) is True
    exists.assert_called_once()
    assert exists.call_args.args[1] == "engine"


def test_verify_install_false_when_engine_schema_missing():
    args = _args(install=False)
    with patch.object(bedstartup.database, "getpool"), \
         patch.object(bedstartup.database, "connect") as connect, \
         patch.object(bedstartup.database, "schemaexists", return_value=False):
        connect.return_value.__enter__.return_value = MagicMock()
        assert bedstartup.verify_install(args) is False


def test_report_bed_status_returns_false_for_missing_objects():
    args = _args(install=False)
    pool = object()
    conn = object()
    missing = SimpleNamespace(label=lambda: "table engine.__bed_token")
    manifest = SimpleNamespace(objects=[object()])
    report = SimpleNamespace(status="partial", present=[], missing=[missing])
    resource = MagicMock()
    resource.joinpath.return_value.read_text.return_value = "{}"

    with patch("importlib.resources.files", return_value=resource), \
         patch("bbsengine6.backend.objects.load_manifest", return_value=manifest), \
         patch("bbsengine6.backend.objects.check_objects", return_value=report), \
         patch.object(bedstartup.database, "getpool", return_value=pool), \
         patch.object(bedstartup.database, "connect", return_value=nullcontext(conn)), \
         patch.object(bedstartup.io, "echo"):
        assert bedstartup._report_bed_status(args) is False


def test_install_registers_the_bootstrap_module_before_running_it():
    """The Bed installer registers the bootstrap API before module.run()."""
    from bbsengine6 import module as bbs_module

    bbs_module.set_require_registration(True)
    try:
        args = _args(install=True)
        checked = []

        def fake_run(a, name, **kw):
            checked.append(
                (name, bbs_module.is_module_registered(name), kw.get("bootstrap"))
            )
            return False  # stop after the registration check; the bootstrap itself is not under test

        with patch.object(bbs_module, "run", side_effect=fake_run):
            bedstartup.ensure_startup(args)
        assert checked[0] == ("bbsengine6.startup", True, True)
    finally:
        bbs_module.set_require_registration(True)


def test_the_bootstrap_stages_are_registered_for_the_install_run():
    """bbsengine6's startup runs stage_zero and stage_one from bbsengine6.backend. Each must be registered, or the install
    stops at stage_zero."""
    from bbsengine6 import module as bbs_module

    bbs_module.set_require_registration(True)
    try:
        args = _args(install=True)
        with patch.object(bbs_module, "run", return_value=False):
            bedstartup.ensure_startup(args)
        for name in ("stage_zero", "stage_one"):
            assert bbs_module.is_module_registered(name), name
    finally:
        bbs_module.set_require_registration(True)


def test_every_bootstrap_sub_check_is_registered_for_the_install_run():
    """stage_zero and stage_one run their sub-checks through module.check, which refuses any unregistered module when
    require_registration is on. Each sub-check the install runs must be registered, or bed --install stops at the first one."""
    from bbsengine6 import module as bbs_module

    bbs_module.set_require_registration(True)
    try:
        args = _args(install=True)
        with patch.object(bbs_module, "run", return_value=False):
            bedstartup.ensure_startup(args)
        from bbsengine6.backend import stage_one, stage_zero
        for name in (
            "checkcreatedb", "checkdatabase", "checkextensions", "checkroles", "checkzoid6role",
            "checkfunctions", "checkzoid6owner", "checksuperuser", "checkwebserverrole",
            "checkbank", "checkchannel", "checkclasses", "checkengine", "checkmemberflag",
            "checkmember_moniker_format", "checkmessage", "checkpasswordformat",
        ):
            assert bbs_module.is_module_registered(f"bbsengine6.backend.{name}"), name
    finally:
        bbs_module.set_require_registration(True)


def test_install_defaults_the_database_user_to_the_login_user_when_nothing_sets_it(monkeypatch):
    """bed --install runs the bootstrap, whose superuser steps need the login role. With no --databaseuser and no config
    user, the install uses the OS login user, not the bed role. The service path keeps the bed role."""
    import getpass

    import importlib
    bedmain = importlib.import_module("bed.main")

    monkeypatch.setattr(getpass, "getuser", lambda: "zz_login_user")
    args = _args(install=True)
    args.databaseuser = bedmain._get_bed_defaults()["databaseuser"]
    bedmain._apply_database_config(args, {})
    assert args.databaseuser == "zz_login_user"


def test_the_service_path_keeps_the_bed_role_when_nothing_sets_it(monkeypatch):
    import getpass

    import importlib
    bedmain = importlib.import_module("bed.main")

    monkeypatch.setattr(getpass, "getuser", lambda: "zz_login_user")
    args = _args(install=False)
    args.databaseuser = bedmain._get_bed_defaults()["databaseuser"]
    bedmain._apply_database_config(args, {"databaseuser": "bed"})
    assert args.databaseuser == "bed"


def test_an_explicit_databaseuser_is_never_overridden_by_the_login_user(monkeypatch):
    import getpass

    import importlib
    bedmain = importlib.import_module("bed.main")

    monkeypatch.setattr(getpass, "getuser", lambda: "zz_login_user")
    args = _args(install=True)
    args.databaseuser = "jam"
    bedmain._apply_database_config(args, {})
    assert args.databaseuser == "jam"


def test_install_ignores_the_shipped_config_user_and_uses_the_login_user(monkeypatch):
    """bed.json ships with user 'bed'. The install must still use the login user, or bed --install runs as the bed role,
    whose superuser steps are refused."""
    import getpass
    import importlib

    bedmain = importlib.import_module("bed.main")
    monkeypatch.setattr(getpass, "getuser", lambda: "zz_login_user")
    args = _args(install=True)
    args.databaseuser = bedmain._get_bed_defaults()["databaseuser"]
    bedmain._apply_database_config(args, {"databaseuser": "bed"})
    assert args.databaseuser == "zz_login_user"
