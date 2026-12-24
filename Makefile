PROJECT = bed
OUTDIR = /srv/repo/$(PROJECT)/
# Build tooling. venv deploys stamp their wheel with a fresh 0.6.0.dev version in a scratch
# tree; the checked-in VERSION remains for explicit `make version` / release workflows.
# Override WHEELS_DIR when building outside the meta-repo.
WHEELS_DIR ?= $(CURDIR)/../dist-wheels
VERSION_SCRIPT ?= $(CURDIR)/../scripts/next_version.sh
BED_DEV_VERSION_PREFIX ?= 0.6.0.dev
# Removes build.stale.*, dist.stale.*, *.egg-info.stale.*, and (with --build) the live build/.
RM_STALE_BUILDS ?= $(CURDIR)/../scripts/rm-stale-builds.sh
VERSION ?= 0.6.0.dev20261218164342

PYTHON ?= python3.12
# Interpreter for the --no-isolation wheel builds: a private build venv that holds
# build and setuptools, created under the per-user wheel dir. It does not depend on
# which user runs the deploy, or on user-site installs (`build` lives only in one
# user's ~/.local). Override with BUILD_PYTHON=... to use an existing interpreter.
BUILD_VENV ?= $(WHEEL_DIR)/buildenv
BUILD_PYTHON ?= $(BUILD_VENV)/bin/python
RSYNC = rsync --chmod=F0644 --mkpath --archive --verbose

.PHONY: all help clean build build-env ensure-repo ensure-build-dir version rename-sdist sign release install uninstall install-venv uninstall-venv install-systemd uninstall-systemd install-sysusers uninstall-sysusers install-tmpfiles uninstall-tmpfiles restorecon setup-db deploy deploy-venv deploy-prod commit-version clean-egg-info stale-build

all: help

help:
	@echo "bed - BBS Engine Daemon"
	@echo ""
	@echo "Targets:"
	@echo "  install            Full install: sysusers + tmpfiles + venv + systemd"
	@echo "  version            Stamp src/bed/_version.py with date + git hash"
	@echo "  build              Build sdist+wheel into $(OUTDIR)"
	@echo "  rename-sdist       Rename built sdist to include -src suffix"
	@echo "  sign               GPG-detach-sign every artifact in $(OUTDIR)"
	@echo "  release            clean + version + build + rename-sdist + sign"
	@echo "  install-sysusers   Create bed user and group via systemd-sysusers"
	@echo "  uninstall-sysusers Remove sysusers.d/bed.conf"
	@echo "  install-tmpfiles   Create /var/log/bed via systemd-tmpfiles"
	@echo "  uninstall-tmpfiles Remove tmpfiles.d/bed.conf"
	@echo "  install-venv       Install bed wheel into per-service venv at $(VENV_DIR)"
	@echo "  uninstall-venv     Remove $(VENV_DIR)"
	@echo "  restorecon         Relabel venv binaries for SELinux (Fedora/RHEL)"
	@echo "  install-systemd    Install bed.service (@VENV_DIR@ templated) and daemon-reload"
	@echo "  uninstall-systemd  Stop, disable, and remove the bed.service unit"
	@echo "  setup-db           Bootstrap database: bbsengine6 startup + bed role"
	@echo "  deploy                          Non-sudo: build wheels + pip install into active venv (alias for deploy-venv)"
	@echo "  deploy EDITABLE=1               Like deploy, but install bed editable from src/ (live edits)"
	@echo "  deploy DEPLOY_EDITABLE=1        Same as EDITABLE=1 (deploytool --editable sets this)"
	@echo "  deploy DEV=1                    Same as EDITABLE=1 (legacy alias; will be removed in a future release)"
	@echo "  deploy-venv                     Non-sudo: build wheels + pip install into active venv"
	@echo "  deploy-prod                     Full prod install (sysusers + tmpfiles + venv + systemd)"
	@echo "  clean                           Remove build artifacts"
	@echo "  clean-egg-info                  Remove in-tree *.egg-info/ dirs (defensive)"

# `make deploy EDITABLE=1` installs bed editable from src/ (live edits).
# `make deploy`             installs bed from a freshly-built wheel.
# EDITABLE=1 is a no-op for `install-venv` / `deploy-prod` / `build` —
# those paths always produce wheel artifacts. EDITABLE is set on the
# make command line via variable override (GNU make treats unknown
# flags like --foo as errors before target parsing, so a CLI flag idiom
# is not portable across make implementations).
#
# Accepted names (in order of preference):
#   EDITABLE=1          — canonical, recommended
#   DEPLOY_EDITABLE=1   — set by `deploytool --editable`
#   DEV=1               — legacy alias, kept for one release
#
# Behavior change vs. the previous DEV=1 form: editable mode installs
# into the **active** venv (the one that called `make deploy`), not
# into the per-service venv ($(BED_HOME)/venv). This matches the spirit of
# the dev/edit loop (test changes against the venv you're already in)
# and avoids surprising the operator with a separate install location
# during iteration.
ifeq ($(DEPLOY_EDITABLE),1)
EDITABLE := 1
else ifeq ($(EDITABLE),1)
EDITABLE := 1
else ifeq ($(DEV),1)
EDITABLE := 1
else
EDITABLE :=
endif

# DEPLOY_UPGRADE is set by `deploytool --upgrade` (default true) and
# unset by `--no-upgrade`. When "1", every `pip install` in this
# Makefile (except the `pip install --upgrade pip` line, which always
# upgrades pip itself — that's not gated because a stale pip breaks
# everything downstream and is unrelated to the project wheel) passes
# `--upgrade` so the install replaces any prior version of the same
# distribution and pulls the newest transitive deps from PyPI. When
# empty, the prior behavior holds: pip is a no-op if the wheel
# version already matches what's installed. Same env-var contract as
# the per-project Makefiles for the other projects.
DEPLOY_UPGRADE ?=
PIP_UPGRADE_FLAG := $(if $(filter 1,$(DEPLOY_UPGRADE)),--upgrade,)

# Wipe in-tree *.egg-info/ dirs that a prior `pip install -e .` may have
# left behind. Such egg-infos bake absolute paths into SOURCES.txt and
# poison any later `python -m build`, which trips the setuptools
# "no absolute paths" guard with messages like:
#   "setup script specifies an absolute path:
#    /home/opencode/data/work/bed/src/bed/__init__.py"
clean-egg-info:
	-rm -rf *.egg-info src/*.egg-info

# Move aside any build/dist/egg-info directory the project holds before a build.
# A tree left by another user cannot be deleted, but renaming it needs only write
# access to this project directory. The stale tree is kept under *.stale.<timestamp>.
stale-build:
	@ts=$$(date +%Y%m%d%H%M%S); \
	for d in build dist src/*.egg-info *.egg-info; do \
		for x in $$d; do \
			[ -e "$$x" ] || continue; \
			mv "$$x" "$$x.stale.$$ts" && echo "stale-build: moved $$x -> $$x.stale.$$ts"; \
		done; \
	done

clean: stale-build clean-egg-info
	-rm -rf dist build.old
	-rm -rf *.egg-info
	-find . -type d -name __pycache__ -exec rm -rf {} +
	-find . -type d -name .pytest_cache -exec rm -rf {} +
	-find . -type d -name .ruff_cache -exec rm -rf {} +
	-find . -type d -name .mypy_cache -exec rm -rf {} +

version:
	@echo '__version__ = "$(VERSION)"' > src/$(PROJECT)/_version.py
	@echo '__datestamp__ = "$(VERSION)"' >> src/$(PROJECT)/_version.py
	@echo '__githash__ = "'`git log -1 --format='%H' 2>/dev/null | cut -c 1-16`'"' >> src/$(PROJECT)/_version.py
	@cat src/$(PROJECT)/_version.py

.PHONY: ensure-repo
ensure-repo:
	@stat -c '%G' /srv/repo 2>/dev/null | grep -qx repo || sudo chgrp repo /srv/repo
	@stat -c '%a' /srv/repo 2>/dev/null | grep -q '^2775$$' || sudo chmod 2775 /srv/repo

.PHONY: ensure-build-dir
ensure-build-dir: ensure-repo
	@mkdir -p /srv/repo/$(PROJECT)/
	@stat -c '%G' /srv/repo/$(PROJECT)/ 2>/dev/null | grep -qx repo || sudo chgrp repo /srv/repo/$(PROJECT)/
	@stat -c '%a' /srv/repo/$(PROJECT)/ 2>/dev/null | grep -q '^2775$$' || sudo chmod 2775 /srv/repo/$(PROJECT)/

build: clean version ensure-build-dir
	$(call PREPARE_BUILD,$(CURDIR))
	$(PYTHON) -m build --outdir $(OUTDIR)

rename-sdist:
	@for f in $(OUTDIR)/*.tar.gz; do \
		if [ -f "$$f" ] && echo "$$f" | grep -vq '\-src\.tar\.gz' ; then \
			mv "$$f" "$${f%.tar.gz}-src.tar.gz"; \
			echo "Renamed $$f -> $${f%.tar.gz}-src.tar.gz"; \
		fi \
	done

sign:
	@for f in $(OUTDIR)/*; do \
		if [ -f "$$f" ] && [ ! -f "$$f.asc" ] && [ "$${f##*.}" != "asc" ]; then \
			gpg --armor --detach-sign "$$f"; \
			echo "Signed $$f"; \
		fi \
	done

release: clean version build rename-sdist sign

UNIT_SRC = src/$(PROJECT)/daemon/$(PROJECT).service
UNIT_DST = /usr/lib/systemd/system/$(PROJECT).service

# BED_HOME is the bed account's home: the sysusers home, the tmpfiles state dir, and the
# default venv parent. Change it here (or pass BED_HOME=...) and every install follows.
# bed reads nothing from /etc, so there is no /etc directory to create.
BED_HOME ?= /home/NEEDINFO

SYSUSERS_SRC = src/$(PROJECT)/daemon/$(PROJECT).sysusers
SYSUSERS_DST = /usr/lib/sysusers.d/$(PROJECT).conf
SYSUSERS_RENDERED = $(WHEEL_DIR)/$(PROJECT).sysusers

TMPFILES_SRC = src/$(PROJECT)/daemon/$(PROJECT).tmpfiles
TMPFILES_DST = /usr/lib/tmpfiles.d/$(PROJECT).conf
TMPFILES_RENDERED = $(WHEEL_DIR)/$(PROJECT).tmpfiles

install-sysusers:
	@mkdir -p $(WHEEL_DIR)
	sed 's|@BED_HOME@|$(BED_HOME)|g' $(SYSUSERS_SRC) > $(SYSUSERS_RENDERED)
	sudo $(RSYNC) $(SYSUSERS_RENDERED) $(SYSUSERS_DST)
	sudo systemd-sysusers
	@echo "Created bed user (home $(BED_HOME)) via $(SYSUSERS_DST)"

uninstall-sysusers:
	-sudo rm -f $(SYSUSERS_DST)
	@echo "Removed $(SYSUSERS_DST)"

install-tmpfiles: install-sysusers
	@mkdir -p $(WHEEL_DIR)
	sed 's|@BED_HOME@|$(BED_HOME)|g' $(TMPFILES_SRC) > $(TMPFILES_RENDERED)
	sudo $(RSYNC) $(TMPFILES_RENDERED) $(TMPFILES_DST)
	sudo systemd-tmpfiles --create
	@echo "Created /var/log/bed and $(BED_HOME) via $(TMPFILES_DST)"

uninstall-tmpfiles:
	-sudo rm -f $(TMPFILES_DST)
	@echo "Removed $(TMPFILES_DST)"

# deploytool's --prefix arrives as DEPLOY_PREFIX and wins. Otherwise the
# installer's active venv (VIRTUAL_ENV, as deploytool's get_venv_layout uses).
# The last-resort path applies only when no venv is active, so make
# and deploytool agree on the same venv.
VENV_DIR ?= $(or $(DEPLOY_PREFIX),$(VIRTUAL_ENV),$(BED_HOME)/venv)
VENV_OWNER ?= bed

# Prints the resolved venv path and runs no recipe. Used by the Makefile tests.
print-venv-dir:
	@echo $(VENV_DIR)

# Prints the per-user wheel staging directory. Used by the Makefile tests.
print-wheel-dir:
	@echo $(WHEEL_DIR)
VENV_GROUP ?= bed

# Per-user wheel staging under /tmp. $$ in a Makefile variable is a literal $, so the
# user name is taken from `id -un` at parse time instead.
WHEEL_DIR = /tmp/$(PROJECT)-$(shell id -un)
BBSENGINE_DIR = $(CURDIR)/../bbsengine6/py

# Make sure $(1)/build/ exists with mode 1775 (sticky + rwxrwxr-x) before
# invoking `python -m build`. Mode 1775 is intentional:
#   - sticky (t): only the owner of a file inside may delete/rename it,
#     so concurrent builds under a shared group can't stomp each other.
#   - setgid (s) is intentionally NOT set: setuptools' shutil.copystat
#     mirrors build/'s mode onto the freshly-created dist-info dir, and
#     a setgid'd dist-info EPERMs the subsequent bdist_wheel step in
#     SELinux-enforcing + NoNewPrivs containers (we lack CAP_FSETID).
#   - group write (g+w): any user in the build group can rebuild
#     without needing to chown.
#   - no sticky bit: with +t, a user can only remove entries it owns, so the
#     deploy user cannot clear build/ files left by another account.
# The chmod is expressed as `chmod g-s,+t` (drop the setgid bit the
# parent dir inherited onto the freshly-mkdir'd build/, then add the
# sticky bit). The numeric form `chmod 1775` is functionally equivalent
# but fails on BTRFS+SELinux setups where the parent directory's
# setgid bit blocks the owner from clearing it via the numeric mode
# (`chmod: Operation not permitted` on a dir the caller owns). The
# symbolic form works because the kernel only restricts numeric-mode
# changes that would remove the inherited setgid bit; `g-s` is
# permitted regardless of where the bit came from.
#
# If $(1)/build/ exists but is owned by a different user (e.g. left over
# from a prior build run as a different uid), rename it out of the way
# first. The parent dir is group-writable in this tree so the rename is
# permitted even when we don't own the build/ contents. Without this,
# the subsequent chmod fails with EPERM and the build aborts.
#
# The stale name uses $$$$ (Make -> $$ -> shell PID) so it is unique per
# run. Earlier this was $$, which Make reduced to a literal `$`, leaving
# build.stale.$ dirs behind. The rename must succeed: a failed mv is a
# hard error, not something to hide with `|| true`, because the chmod
# that follows then fails with a less useful EPERM.
#
# CHECK_CONFIGURED: bed refuses to install unless its packaged configuration is present
# in the wheel. bed reads nothing from /etc, so the configuration is the bundled bed.json
# (bed/data/bed.json). A wheel without a valid bed.json is a broken build, and installing
# it would start a daemon with no configuration.
CHECK_CONFIGURED = \
	whl="$$(ls $(1)/bed-*.whl 2>/dev/null | head -1)"; \
	test -n "$$whl" || { echo "bed: no bed wheel in $(1)" >&2; exit 1; }; \
	python3 -c 'import json,sys,zipfile; z=zipfile.ZipFile(sys.argv[1]); n=[x for x in z.namelist() if x.endswith("bed/data/bed.json")]; assert n, "bed.json missing from wheel"; json.loads(z.read(n[0]))' "$$whl" \
		|| { echo "bed: refusing to install $$whl: the packaged configuration bed/data/bed.json is missing or invalid" >&2; exit 1; }; \
	echo "bed: configuration present in $$whl"

PREPARE_BUILD = \
	if [ -d $(1)/build ] && { [ ! -O $(1)/build ] || [ ! -w $(1)/build ]; }; then \
		mv $(1)/build $(1)/build.stale.$$$$ || exit 1; \
	fi; \
	for e in $(1)/src/*.egg-info; do \
		[ -e "$$e" ] || continue; \
		if [ ! -O "$$e" ] || [ ! -w "$$e" ]; then mv "$$e" "$$e.stale.$$$$" || exit 1; fi; \
	done; \
	mkdir -p $(1)/build && chmod g-s,g+w,-t $(1)/build

# Identd mapping for the rollback login on the PostgreSQL server (root). Forwards to src.
install-pgsql:
	$(MAKE) -C src install-pgsql

install-venv: clean-egg-info
	@command -v sudo >/dev/null 2>&1 || { echo "Error: sudo required"; exit 1; }
	@sudo -u $(VENV_OWNER) test -d "$(VENV_DIR)" || sudo -u $(VENV_OWNER) $(PYTHON) -m venv "$(VENV_DIR)"
	sudo -u $(VENV_OWNER) $(VENV_DIR)/bin/pip install --upgrade pip
	$(PYTHON) -m ensurepip --upgrade >/dev/null 2>&1 || true
	$(PYTHON) -m pip install $(PIP_UPGRADE_FLAG) build setuptools wheel
	mkdir -p $(WHEEL_DIR)
	rm -f $(WHEEL_DIR)/*.whl
	$(MAKE) -C $(BBSENGINE_DIR) version
	$(call PREPARE_BUILD,$(BBSENGINE_DIR))
	$(BUILD_PYTHON) -m build --no-isolation --wheel --outdir $(WHEEL_DIR) $(BBSENGINE_DIR)
	$(MAKE) version
	$(call PREPARE_BUILD,$(CURDIR))
	$(BUILD_PYTHON) -m build --no-isolation --wheel --outdir $(WHEEL_DIR) $(CURDIR)
	$(call CHECK_CONFIGURED,$(WHEEL_DIR))
	sudo -u $(VENV_OWNER) $(VENV_DIR)/bin/pip install $(PIP_UPGRADE_FLAG) $(WHEEL_DIR)/*.whl
	# TODO(verify-install): this `sudo -u <owner> pip install` runs as
	# VENV_OWNER, not the active operator, so the verify check has to be
	# either (a) re-sudoed to inspect the owner venv, or (b) accept that
	# silent no-ops here won't be caught from this Makefile. Compare the
	# wheel's METADATA Version against `pip show bbsengine6` AND
	# `pip show bed` (both get installed by the *.whl glob above). See
	# zoidoffice/src/Makefile's VERIFY_INSTALL variable for the reference
	# implementation; that one is operator-side and doesn't need the
	# sudo wrapper. Editable mode (EDITABLE/DEPLOY_EDITABLE/DEV=1) skips
	# the wheel install entirely so no check applies here.
	rm -rf $(WHEEL_DIR)
	@command -v semanage >/dev/null 2>&1 && \
		sudo semanage fcontext -a -t bin_t "$(VENV_DIR)/bin(/.*)?" 2>/dev/null || true
	@command -v restorecon >/dev/null 2>&1 && sudo restorecon -R $(VENV_DIR)/bin/ || true
	@echo "Installed bed into $(VENV_DIR)"

uninstall-venv:
	-rm -rf $(VENV_DIR)
	@echo "Removed $(VENV_DIR)"

restorecon:
	@command -v semanage >/dev/null 2>&1 && \
		sudo semanage fcontext -a -t bin_t "$(VENV_DIR)/bin(/.*)?" 2>/dev/null || true
	sudo restorecon -R $(VENV_DIR)/bin/
	@echo "Relabeled $(VENV_DIR)/bin/ for SELinux"

install: install-sysusers install-tmpfiles install-venv install-systemd
	@echo "bed fully installed. Run: systemctl enable --now $(PROJECT)"

setup-db:
	$(VENV_DIR)/bin/bed-startup
	@echo "Database bootstrapped. Run: systemctl enable --now $(PROJECT)"

install-systemd:
	sed -e 's|@VENV_DIR@|$(VENV_DIR)|g' -e 's|@BED_HOME@|$(BED_HOME)|g' $(UNIT_SRC) | sudo tee $(UNIT_DST) > /dev/null
	sudo chmod 0644 $(UNIT_DST)
	sudo chown root:root $(UNIT_DST)
	sudo systemctl daemon-reload
	@echo "Installed $(UNIT_DST). Run: systemctl enable --now $(PROJECT)"

uninstall-systemd:
	-sudo systemctl stop $(PROJECT)
	-sudo systemctl disable $(PROJECT)
	-sudo rm -f $(UNIT_DST)
	-sudo systemctl daemon-reload
	@echo "Removed $(UNIT_DST)"

uninstall: uninstall-systemd uninstall-venv uninstall-tmpfiles uninstall-sysusers
	@echo "bed fully uninstalled"

# Non-sudo: build wheels for bbsengine6 + bed, then pip install into
# the active venv. Mirrors install-venv (lines 120-138) minus the
# sudo -u $(VENV_OWNER) venv bootstrap (122-123) and the SELinux
# relabel (135-137). WHEEL_DIR lives in /tmp (user-owned) so no sudo
# is needed for the build either.
# getdate_next is intentionally NOT built here. `bbsengine6/py/
# pyproject.toml` declares `getdate-next` as a runtime dep and pip
# resolves it (typically from PyPI) when the freshly-built bbsengine6
# wheel is installed. To use local getdate_next source instead, run
# `make -C $(CURDIR)/../getdate_next deploy-venv` before invoking
# this target.
# With EDITABLE=1 (or DEPLOY_EDITABLE=1 from `deploytool --editable`,
# or DEV=1 legacy alias), bed is installed editable from src/ instead
# of from a freshly-built wheel. See the EDITABLE detection block
# above `clean-egg-info` for accepted names and the venv-targeting
# behavior change.
# Create the build venv (once per user) with build + setuptools + wheel.
build-env:
	@mkdir -p $(WHEEL_DIR)
	@if [ ! -x "$(BUILD_VENV)/bin/python" ]; then \
		$(PYTHON) -m venv "$(BUILD_VENV)" || { echo "build-env: cannot create $(BUILD_VENV)" >&2; exit 1; }; \
	fi
	@$(BUILD_VENV)/bin/python -m pip install --quiet --upgrade build setuptools wheel

deploy-venv: clean stale-build build-env
	@mkdir -p $(WHEEL_DIR)
	@rm -f $(WHEEL_DIR)/*.whl
	# Clear the stale copies and the live build/ of bbsengine6 before it builds. A failure here stops
	# the deploy: a build over a tree that could not be cleared would fail later and less clearly.
	$(RM_STALE_BUILDS) --build $(BBSENGINE_DIR)
	# bbsengine6 defaults to its 0.4 line; bed and its dependents pin 0.5, so build the 0.5 line.
	$(MAKE) -C $(BBSENGINE_DIR) version VERSION_PREFIX=0.5.1.dev
	$(call PREPARE_BUILD,$(BBSENGINE_DIR))
	$(BUILD_PYTHON) -m build --no-isolation --wheel --outdir $(WHEEL_DIR) $(BBSENGINE_DIR)
	$(VENV_DIR)/bin/pip install $(PIP_UPGRADE_FLAG) $(WHEEL_DIR)/*.whl 2>/dev/null
	# TODO(verify-install): after this `pip install` of bbsengine6's
	# wheel, compare the wheel's METADATA Version against
	# `pip show bbsengine6`. Catches silent no-ops where pip reports
	# "already installed" without actually installing. See
	# zoidoffice/src/Makefile's VERIFY_INSTALL variable for the reference.
	# Note: stderr is dropped (`2>/dev/null`) here, so the verbatim pip
	# show output should also be captured when this gets implemented.
ifeq ($(EDITABLE),1)
	$(MAKE) -C src install
else
	# Build from a scratch copy. setuptools writes build/ and src/bed.egg-info into the tree it
	# builds, and a deploy run as another account (zoid6) cannot rewrite what a different account
	# created there. Stamp the scratch copy with a unique version too: pip otherwise skips a wheel
	# whose version matches the installed one, even if its source files differ.
	$(RM_STALE_BUILDS) --build $(CURDIR)
	@set -eu; \
	work="$$(mktemp -d)"; \
	trap 'rm -rf "$$work"' EXIT; \
	tar -C "$(CURDIR)" --exclude=./build --exclude='./build.stale.*' --exclude='*.egg-info' \
		--exclude='*.stale.*' --exclude=__pycache__ --exclude=./dist -cf - . | tar -C "$$work" -xf -; \
	version="$$("$(VERSION_SCRIPT)" --dry-run "$(BED_DEV_VERSION_PREFIX)" bed \
		--wheels-dir "$(WHEEL_DIR)" | sed -n 's/^Version: //p' | head -1)"; \
	if [ -z "$$version" ]; then echo "bed deploy: could not determine a unique wheel version" >&2; exit 1; fi; \
	githash="$$(git -C "$(CURDIR)" log -1 --format='%H' 2>/dev/null | cut -c 1-16)"; \
	printf '__version__ = "%s"\n__datestamp__ = "%s"\n__githash__ = "%s"\n' \
		"$$version" "$$version" "$$githash" > "$$work/src/bed/_version.py"; \
	$(BUILD_PYTHON) -m build --no-isolation --wheel --outdir "$(WHEEL_DIR)" "$$work"
	$(call CHECK_CONFIGURED,$(WHEEL_DIR))
	# Snapshot the wheel before pip installs it; then verify the installed package against that snapshot.
	@set -eu; \
	verify="$$(mktemp -d)"; trap 'rm -rf "$$verify"' EXIT; \
	wheel=""; \
	for candidate in "$(WHEEL_DIR)"/bed-*.whl; do \
		if [ -f "$$candidate" ]; then wheel="$$candidate"; break; fi; \
	done; \
	if [ -z "$$wheel" ]; then echo "bed deploy: no bed wheel found in $(WHEEL_DIR)" >&2; exit 1; fi; \
	want="$$(unzip -p "$$wheel" '*/METADATA' | sed -n 's/^Version: //p' | head -1)"; \
	wheel_name="$$(basename "$$wheel")"; wheel_copy="$$verify/$$wheel_name"; \
	cp "$$wheel" "$$wheel_copy"; unzip -q "$$wheel" -d "$$verify"; \
	$(VENV_DIR)/bin/pip install $(PIP_UPGRADE_FLAG) $(WHEEL_DIR)/*.whl; \
	$(VENV_DIR)/bin/pip install --no-deps --force-reinstall "$$wheel_copy"; \
	have="$$($(VENV_DIR)/bin/python -m pip show bed | sed -n 's/^Version: //p')"; \
	if [ -z "$$want" ] || [ "$$have" != "$$want" ]; then \
		echo "bed deploy: installed version '$$have' does not match wheel version '$$want'" >&2; exit 1; \
	fi; \
	site="$$($(VENV_DIR)/bin/python -c 'import sysconfig; print(sysconfig.get_paths()["purelib"])')"; \
	(cd "$$verify" && find bed -type f -not -path '*/__pycache__/*' | sort) > "$$verify/files"; \
	while IFS= read -r f; do \
		if ! cmp -s "$$verify/$$f" "$$site/$$f"; then \
			echo "bed deploy: installed $$f differs from wheel contents" >&2; exit 1; \
		fi; \
	done < "$$verify/files"; \
	$(VENV_DIR)/bin/python -c 'from bed.util import authenticate; assert callable(authenticate)' || { \
		echo "bed deploy: installed Bed wheel does not provide bed.util.authenticate" >&2; exit 1; }; \
	echo "bed $$want installed and verified in $(VENV_DIR)"
endif
	-rm -rf $(WHEEL_DIR)
	@echo "bed installed into $(VENV_DIR)$(if $(EDITABLE), in dev/editable mode)"

# Umbrella prod install: includes everything that needs sudo
# AND the per-service venv. Reuses the existing install target.
deploy-prod: install
	@echo "bed installed (production)"

# Non-sudo default — mirrors the `deploy-venv` shape (build wheels for
# bbsengine6 + bed, then pip install into the active venv). The sudo
# umbrella is `deploy-prod` (alias for `install`).
deploy: deploy-venv

commit-version:
	git add src/$(PROJECT)/_version.py
	git diff --cached --quiet || git commit -m "Bump $(PROJECT) version to $(VERSION)"
