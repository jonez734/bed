"""Shared authentication utilities for Bed-connected applications."""

from __future__ import annotations

from typing import Any, Optional

from bbsengine6 import io


def _reconnect_stored_token(token: str, bed_args: Any) -> dict:
    import asyncio

    from bed.client.authservice import BedAuthServiceClient
    from bed.client.singleton import get_bed_connection

    return asyncio.run(BedAuthServiceClient(get_bed_connection(bed_args)).reconnect(token))


def authenticate(
    *,
    directory: str | None = None,
    title: str = "login",
    header: Optional[str] = None,
    fd: int = 0,
    store_token: bool = True,
    moniker: str = "",
    debug: bool = False,
    token_file: str | None = None,
    account: str | None = None,
    bed_args: Any = None,
    **kwargs: dict,
) -> tuple[str, str, str]:
    """Reuse a valid stored Bed token, prompting if it is missing or rejected.

    Returns ``(status, token, moniker)``. ``bed.tools.authenticate`` remains
    the prompt-only API for the explicit ``bed auth login`` command; front-end
    applications should use this function for the common session flow.
    """
    from bed.client.exceptions import BedUnavailable
    from bed.tools import _token, authenticate as bed_tools_auth, store, token_name

    endpoint = bed_args if bed_args is not None else bed_tools_auth._default_bed_args()
    token_directory = directory or bed_tools_auth.token_directory(endpoint)
    explicit_path = bool(token_file or account)
    token_path: Optional[str] = None
    stored_moniker: Optional[str] = None
    token = ""

    try:
        if explicit_path:
            token_path = _token.token_path_for(
                account=account, token_file=token_file
            )
            token = _token.read_token_file(token_path)
        else:
            stored = bed_tools_auth.stored_session_token(
                directory=token_directory, fd=fd
            )
            if stored is not None:
                stored_moniker, token = stored
                token_path = token_name.token_file_path(
                    token_directory, stored_moniker, fd=fd
                )
    except (OSError, ValueError) as exc:
        io.echo(f"Bed token file cannot be used: {exc}", level="error")
        return "token_file_invalid", "", moniker

    if token:
        try:
            reply = _reconnect_stored_token(token, endpoint)
        except BedUnavailable:
            return "bed_unavailable", "", stored_moniker or moniker

        if reply.get("ok"):
            returned_moniker = str(reply.get("moniker") or "")
            requested_moniker = (moniker or stored_moniker or "").strip()
            if (
                requested_moniker
                and returned_moniker
                and returned_moniker.casefold() != requested_moniker.casefold()
            ):
                io.echo(
                    "stored Bed token identity changed; prompting for sign-in",
                    level="warning",
                )
            else:
                resolved_moniker = returned_moniker or requested_moniker
                resolved_token = str(reply.get("token") or "")
                if resolved_moniker and resolved_token:
                    if store_token and token_path and resolved_token != token:
                        try:
                            store.store_token(token_path, resolved_token)
                        except OSError as exc:
                            io.echo(f"could not store rotated Bed token: {exc}", level="error")
                    return "ok", resolved_token, resolved_moniker
                io.echo(
                    "Bed accepted a stored token but returned an incomplete session",
                    level="warning",
                )
        elif reply.get("code") == "bed_unavailable":
            return "bed_unavailable", "", stored_moniker or moniker
        else:
            io.echo(
                "stored Bed token was rejected; prompting for sign-in",
                level="warning",
            )

    prompt_store = store_token and not explicit_path
    try:
        status, new_token, logged_in = bed_tools_auth.authenticate_status(
            directory=token_directory,
            title=title,
            header=header,
            fd=fd,
            store_token=prompt_store,
            moniker=moniker or stored_moniker or "",
            debug=debug,
            bed_args=endpoint,
        )
    except BedUnavailable:
        return "bed_unavailable", "", stored_moniker or moniker

    if status == "ok" and new_token and logged_in and explicit_path and store_token:
        if token_path is not None:
            try:
                store.store_token(token_path, new_token)
            except OSError as exc:
                io.echo(f"could not store Bed token: {exc}", level="error")
                return "token_store_error", "", logged_in
    return status, new_token, logged_in
