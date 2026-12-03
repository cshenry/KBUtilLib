"""``kbu token`` -- find, validate and cache your KBase auth token.

The token the BERDL hub, KIND and the KBDL job service all accept is the
``kbase_session`` cookie KBase sets when you log in (see
:mod:`kbutillib.domains.kbase.kbase_token` for why). This command finds it --
in ``$KBASE_AUTH_TOKEN``, in a BERDL pod's Jupyter server, or in your
browser's cookie jar -- checks it against the KBase auth service, and with
``--write`` caches it at ``~/.kbase/token``, where KBUtilLib's clients read it.

Ported from AIAssistant's ``assistant kind token`` (``5160bdd2``), with the
same options, output and exit codes: 0 usable, 1 nothing found, 2 found but
rejected (expired -- log in again).
"""

from __future__ import annotations

import dataclasses
import json
import sys
from typing import Any, Optional

import click

from ...domains.kbase import kbase_token


@click.command("token")
@click.option(
    "--source",
    type=click.Choice(["auto", *kbase_token.ALL_SOURCES]),
    default="auto",
    show_default=True,
    help=(
        "Where to look. auto = env -> jupyter -> browser (live sources only; "
        "`file` is the refresh destination, so it is used only when named)."
    ),
)
@click.option(
    "--browser",
    default="auto",
    show_default=True,
    help="Browser for the browser source: auto, chrome, safari, firefox, edge, brave, arc, ...",
)
@click.option(
    "--endpoint",
    default=None,
    help="KBase auth endpoint (default: $KBASE_ENDPOINT or https://kbase.us).",
)
@click.option("--no-validate", is_flag=True, help="Skip the auth-service round trip.")
@click.option(
    "--show",
    is_flag=True,
    help="Print the raw token on stdout (default prints only a masked fingerprint).",
)
@click.option(
    "--write",
    is_flag=True,
    help="Cache the token at --write-path (mode 0600); refuses if validation failed.",
)
@click.option(
    "--write-path",
    default=kbase_token.TOKEN_FILE,
    show_default=True,
    help="Where --write puts the token.",
)
@click.option("--json", "json_out", is_flag=True, help="Machine-readable output.")
def token_cmd(
    source: str,
    browser: str,
    endpoint: Optional[str],
    no_validate: bool,
    show: bool,
    write: bool,
    write_path: str,
    json_out: bool,
) -> None:
    """Find, validate and cache your KBase auth token (BERDL / KBDL)."""
    endpoint = endpoint or kbase_token.DEFAULT_ENDPOINT
    candidate, notes = kbase_token.discover(source=source, browser=browser)

    if candidate is None:
        if json_out:
            click.echo(json.dumps({"found": False, "notes": notes}, indent=2))
        else:
            click.echo("no KBase token found")
            for note in notes:
                click.echo(f"  - {note}")
            click.echo("  remediation:")
            click.echo("    - log in at https://narrative.kbase.us, then re-run")
            click.echo("    - pin a browser you are logged into, e.g. --browser chrome")
            click.echo("    - reading a browser needs: pip install 'kbutillib[browser]'")
            click.echo("    - on the BERDL pod: --source jupyter (or run in a notebook)")
        sys.exit(1)

    validation = (
        kbase_token.validate(candidate.token, endpoint=endpoint) if not no_validate else None
    )

    written = None
    # Refuse to cache a token we know is dead -- that is how a good token in
    # ~/.kbase/token gets clobbered by an expired one.
    if write:
        if validation is not None and not validation.valid:
            click.echo(f"refusing to write: {validation.reason}")
            sys.exit(1)
        written = str(kbase_token.write_token_file(candidate.token, write_path))

    if json_out:
        payload: dict[str, Any] = {
            "found": True,
            "source": candidate.source,
            "detail": candidate.detail,
            "fingerprint": candidate.fingerprint,
            "notes": notes,
            "written": written,
        }
        if validation is not None:
            payload["validation"] = dataclasses.asdict(validation)
        if show:
            payload["token"] = candidate.token
        click.echo(json.dumps(payload, indent=2))
        return

    if show:
        # Bare token on stdout so `export KB_AUTH_TOKEN=$(kbu token --show)`
        # works; everything else goes to stderr to keep that pipe clean.
        click.echo(candidate.token)
        click.echo(f"source: {candidate.source} ({candidate.detail})", err=True)
        if validation is not None and not validation.valid:
            click.echo(f"WARNING: {validation.reason}", err=True)
            sys.exit(2)
        return

    click.echo(f"source: {candidate.source} ({candidate.detail})")
    click.echo(f"token: {candidate.fingerprint}")
    for note in notes:
        click.echo(f"  - {note}")
    if validation is not None:
        if validation.valid:
            click.echo(f"valid: yes  user={validation.user}  type={validation.token_type}")
            if validation.expires_in_days is not None:
                click.echo(f"  expires in: {validation.expires_in_days} days")
            if validation.berdl_authorized is not None:
                verdict = "yes" if validation.berdl_authorized else "NO"
                click.echo(f"  BERDL authorized: {verdict}  roles={validation.roles}")
            if validation.reason:
                click.echo(f"  note: {validation.reason}")
        else:
            click.echo(f"valid: no -- {validation.reason}")
    if written:
        click.echo(f"wrote: {written} (mode 0600)")

    # 1 = nothing found anywhere, 2 = found but the service rejected it, 0 = usable.
    if validation is not None and not validation.valid:
        sys.exit(2)
