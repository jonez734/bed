# Validate the live push against a real connected session

Status: deferred (low priority). Everything below is tested with stubs; nothing has run against a connected terminal.

## What is unverified

- A notify for a member reaches their connected session (the listener's fan-out in `api/message.py`).
- A muted channel gets no push for that member, and the stored message is still pending and in history.
- The push carries `channel`, `reply_required` and `reply_options`, so a client can show the choices.
- A failed mute lookup pushes rather than hides (the fail-open rule in `should_push`).

## What is verified

- Stubbed tests for mute, the wire ops and the payload shape (`tests/test_push_mute.py`, `test_channel_wire.py`).
- The NOTIFY payload names the channel and the reply fields (checked on the test database by listening on the channel).
- The database side of delivery: a news row produces a NOTIFY for the subscriber.

## Steps when resumed

1. Start bed against the test database and sign in a test member from a real client (a terminal, or the client CLI).
2. Subscribe that member to `empyre:news`, then publish one item from another session. Confirm the client receives the push
   with `channel` set.
3. Mute `empyre:news` from the client. Publish again. Confirm no push arrives, and the item is listed as pending and in
   history.
4. Unmute, publish, and confirm the push resumes.
5. Record the result in this file, with the date and the client used.

## Needs

- A signed-in client session. It cannot be run from a non-interactive shell.
