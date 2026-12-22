"""Bed's venv wheel gets a fresh version and is verified after installation.

The shared next_version.sh avoids wheel-name collisions. The version is stamped in the
scratch build tree so a deploy by zoid6 never mutates the shared source checkout. The
installer also force-reinstalls Bed itself and compares the installed package tree with
the wheel, guarding against same-version pip no-ops.
"""

import pathlib
import re

import pytest

MAKEFILE = pathlib.Path(__file__).resolve().parents[3] / "Makefile"


def _text():
    return MAKEFILE.read_text()


@pytest.mark.unit
def test_version_uses_the_shared_next_version_script():
    block = _deploy_venv_block()
    assert "$(VERSION_SCRIPT)" in block
    assert "--dry-run" in block
    assert "$(BED_DEV_VERSION_PREFIX)" in block


@pytest.mark.unit
def test_version_is_not_minute_resolution():
    assert not re.search(r"VERSION\s*=\s*\$\(shell date \+%Y%m%d%H%M\)", _text())


@pytest.mark.unit
def test_bbsengine6_dependency_uses_0_5_1_dev():
    text = _text()
    assert "0.5.1.dev" in text
    assert "0.4.0.dev" not in text
    assert "0.0.3.dev" not in text


@pytest.mark.unit
def test_deploy_venv_stamps_version_in_scratch_not_source():
    block = _deploy_venv_block()
    assert '"$$work/src/bed/_version.py"' in block
    assert "$(MAKE) version" not in block


@pytest.mark.unit
def test_deploy_venv_force_reinstalls_bed_and_verifies_wheel_contents():
    block = _deploy_venv_block()
    assert '--no-deps --force-reinstall "$$wheel_copy"' in block
    assert 'cp "$$wheel" "$$wheel_copy"' in block
    assert 'for candidate in "$(WHEEL_DIR)"/bed-*.whl' in block
    assert 'wheel="$(WHEEL_DIR)"/bed-*.whl' not in block
    assert "no bed wheel found in $(WHEEL_DIR)" in block
    assert block.index('cp "$$wheel" "$$wheel_copy"') < block.index(
        "$(VENV_DIR)/bin/pip install --no-deps --force-reinstall"
    )
    assert "pip show bed" in block
    assert "installed $$f differs from wheel contents" in block


@pytest.mark.unit
def test_deploy_is_an_alias_for_deploy_venv():
    assert re.search(r"^deploy:\s*deploy-venv\s*$", _text(), re.MULTILINE)


@pytest.mark.unit
def test_deploy_venv_builds_bbsengine6_before_bed():
    text = _text()
    deploy_venv = text[text.index("deploy-venv: clean"):]
    assert deploy_venv.index("$(BBSENGINE_DIR)") < deploy_venv.index("$(CURDIR)")


def _deploy_venv_block():
    text = _text()
    return text[text.index("deploy-venv: clean"):text.index("# Umbrella prod install")]


@pytest.mark.unit
def test_deploy_venv_installs_into_the_service_venv_by_default():
    block = _deploy_venv_block()
    assert "$(VENV_DIR)/bin/pip install" in block
    assert "$(VIRTUAL_ENV)/bin/pip" not in block


@pytest.mark.unit
def test_deploy_venv_does_not_use_sudo():
    # The venv under $(BED_HOME) is writable by its owner, so deploy needs no sudo.
    assert "sudo" not in _deploy_venv_block()


@pytest.mark.unit
def test_venv_dir_is_the_single_source_of_truth():
    # install and deploy-venv must agree on the venv path: one VENV_DIR definition. It takes
    # deploytool's DEPLOY_PREFIX, then the active venv, then $(BED_HOME)/venv.
    assert re.search(
        r"^VENV_DIR\s*\?=\s*\$\(or \$\(DEPLOY_PREFIX\),\$\(VIRTUAL_ENV\),\$\(BED_HOME\)/venv\)\s*$",
        _text(),
        re.MULTILINE,
    )


@pytest.mark.unit
def test_deploy_venv_builds_bbsengine6_on_the_0_5_line():
    """bed pins bbsengine6 on the 0.5 line, and so does every dependent project. bbsengine6's own
    default prefix is 0.4, so the deploy's bbsengine6 build must pass the 0.5.1 prefix; otherwise pip
    cannot satisfy bed's pin and the venv install fails."""
    block = _deploy_venv_block()
    assert "$(MAKE) -C $(BBSENGINE_DIR) version VERSION_PREFIX=0.5.1.dev" in block, block
