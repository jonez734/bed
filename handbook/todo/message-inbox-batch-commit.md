# Bed `message inbox` batch and auth integration

Status: complete (component of the unified `message inbox` workflow)

## Work items

- [x] Add an `inbox` subcommand to the existing Bed `message` parser and route it
      to `bbsengine6.message.inbox`; preserve existing one-shot subcommands.
- [x] Prompt for Bed authentication on all Bed-backed `message` operations when
      the stored token is missing or rejected; retain `--direct` behavior.
- [x] Reuse the shared inbox transport and Bed atomic `message_commit` protocol;
      do not add a separate `msg` console script.
- [x] Keep exact-payload idempotency, sysop checks, transaction-held outbox row
      claims, pending reply metadata, and direct grants to `bed` and `bed_zoid6`.
- [x] Remove the Bed `msg` project entrypoint and the generated
      `/home/opencode/.venv/bin/msg` wrapper without affecting the locale tool.
- [x] Update Bed docs/tests for `message inbox`, auth prompting, old client
      compatibility, SQL ownership, and one-shot command compatibility.
- [x] ISO-serialize pending-message timestamps/cursors and echo request IDs on
      handler/dispatch serialization errors to prevent client-side receive
      timeouts.
- [x] Serialize pending timestamps as ISO strings and echo request IDs on
      response-serialization errors so clients receive errors instead of timing
      out.

## Acceptance criteria

- `message inbox` opens the shared staged inbox after reconnecting a valid
  token or prompting for login.
- Existing `message pending/send/mark_read/watch` commands remain available.
- A rejected Bed login starts no message operation; an outage is reported.
- Direct mode does not prompt and remains a separate local-operation path.
- All batch changes are atomic and admin operations are server-authorized.
