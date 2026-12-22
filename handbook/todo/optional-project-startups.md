# Optional project startup modules

Status: complete

## Goal

Make the bbsengine6 install/bootstrap honor Bed's `bed.json` project-module
configuration. In particular, do not attempt to import/start `postoffice` when
`postoffice.enabled` is false or the section is absent. Bed-owned services such
as `message_service` and `channel` remain controlled by Bed's existing runtime
configuration.

## Work items

- [x] Pass the already-loaded Bed config into the bbsengine6 bootstrap during
      `bed --install`; define the no-config behavior for standalone startup.
- [x] Replace the unconditional postoffice startup call with an optional
      project-startup dispatcher keyed by Bed config (`postoffice` initially).
- [x] Skip absent/disabled optional modules by default; reject malformed
      enabled/required flags and the contradictory required-but-disabled case.
- [x] For enabled modules, warn and continue on failure when `required=false`,
      but fail startup when `required=true`.
- [x] Preserve startup ordering after bbsengine6 stage_one and before Bed's
      remaining install work.
- [x] Update unit tests for disabled, enabled, missing, required, and optional
      failure cases, plus Bed config propagation.
- [x] Update startup documentation and run focused Bed/bbsengine6 tests.

## Acceptance criteria

- With `postoffice.enabled=false` and `required=false`, `bed --install` never
  imports or runs postoffice startup and completes the rest of Bed setup.
- With the module enabled, startup runs it after the bbsengine6 core stages.
- A required enabled module failure is reported as startup failure; an optional
  enabled module failure is reported but does not abort.
- No changes are made to the database service enablement paths in `bed.main`.

## Verification

- The operator confirmed `bed --install` completes for both `zoid6` and
  `zoid6test`.
- Read-only checks confirmed the message batch/outbox tables, commit functions,
  `bed_zoid6` execute grant, and pending reply metadata are present in both DBs.

## Verification note

The focused startup tests, Bed config handoff tests, Ruff, and compilation pass.
I did not run `bed --install` against `zoid6test`, because it performs persistent
DDL; the optional-module behavior was tested with mocked startup stages instead.
