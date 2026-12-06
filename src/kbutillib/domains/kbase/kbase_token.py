"""Extract, validate and cache a KBase auth token (BERDL, KIND, the KBDL job service).

Canonical home since 2026-12-02: moved here from AIAssistant
(``src/assistant/kbase_token.py`` at ``5160bdd2``) so anyone with KBUtilLib --
including collaborators outside the group -- can get the token the BERDL hub
and the KBDL job service (:mod:`kbutillib.domains.external.kbdl_service_utils`)
both accept. The command-line entry point is ``kbu token``. The code below is
unchanged from that commit; only this header was edited.

Reading a browser cookie jar needs the optional ``browser`` extra
(``pip install "kbutillib[browser]"``, i.e. ``browser_cookie3``); everything
else is standard library.

Why this module exists
----------------------
``hub.berdl.kbase.us`` is a JupyterHub (5.3.0) that does **not** own an
identity of its own. Its login page (``/hub/login``) authenticates by reading
a browser cookie and replaying it as a bearer credential:

    getCookie('kbase_session') ?? getCookie('kbase_session_backup')
    fetch('https://narrative.kbase.us/services/auth/api/V2/me',
          {headers: {Authorization: tokenCookie}})

Two facts follow from that snippet, and this module is built on both:

1. **The "BERDL token" is just a KBase auth token.** The cookie value IS the
   credential -- it is passed verbatim as the ``Authorization`` header, with
   no ``Bearer`` prefix and no exchange step. There is no BERDL-specific
   token to extract.
2. **The cookie is not ``HttpOnly``.** ``document.cookie`` can see it, which
   is why a browser-cookie read is a legitimate extraction path rather than a
   workaround. It is scoped to ``Domain=.kbase.us``, which is how a page on
   ``hub.berdl.kbase.us`` reads a cookie minted by ``narrative.kbase.us``.

The hub additionally gates on the ``BERDL_KIND_USER`` / ``KBASE_STAFF``
custom roles returned by ``/me``, so a token can be perfectly valid and still
not admit you to BERDL. :func:`validate` reports that distinctly.

Source order
------------
KIND's own resolver (``king_backend/config.kbase_token()``) reads
``~/.kbase/token`` FIRST, because for KIND that file is the source of truth.
This module deliberately uses the **opposite** order: ``~/.kbase/token`` is
the *destination* of a refresh, not an input to it, and preferring it would
make the tool re-report the stale token it is supposed to replace. So live
sources are tried first and the cache file is only read when asked for
explicitly (``--source file``).

The live sources, in order:

``env``
    ``$KBASE_AUTH_TOKEN`` / ``$KBASE_TOKEN``. Present inside a BERDL Jupyter
    *kernel*; NOT present in an interactive pod terminal, which is a bare
    shell without the injected berdl env. This is the source the manual
    notebook-cell recipe uses.
``jupyter``
    Pod only (Linux). Reads the token out of the running Jupyter server
    process's environment via ``/proc/<pid>/environ``. Same value the kernel
    would inherit, obtained without opening a notebook -- which is the whole
    point, since the manual recipe's only real constraint is "must run
    somewhere that carries the spawner env".
``browser``
    Laptop. The ``kbase_session`` cookie, via ``browser_cookie3``. The only
    source that exists on a machine with no pod env at all.

Freshness caveat
----------------
A KBase **Login** token expires: about 30 days after login (measured
2026-10-23 and again 2026-11-22, 29.97 days left on a fresh one; an earlier
revision of this note said ~1 day, which was wrong). ``env`` and ``jupyter`` both read the value captured when the pod was
spawned, so once that token expires neither source can produce a fresh one --
only a new login can. ``browser`` tracks re-logins, and a **Developer** token
(narrative.kbase.us -> Account -> Developer Tokens) avoids the cycle
entirely; :func:`validate` reports ``type`` so you can tell which you have.

Nothing here prints a whole token unless explicitly asked (``--show``);
default output is a masked fingerprint, so routine runs are safe to paste
into a terminal transcript or an agent session.
"""

from __future__ import annotations


import hashlib
import json
import os
import urllib.error
import urllib.request
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Any, Optional

#: KBase auth service. KIND validates against prod ``kbase.us`` (NOT
#: ``ci.kbase.us``); the hub login page names ``narrative.kbase.us``, which
#: fronts the same service. Overridable for CI testing.
DEFAULT_ENDPOINT = os.environ.get("KBASE_ENDPOINT", "https://kbase.us").rstrip("/")

#: Cookie names the hub login page checks, in its own order.
COOKIE_NAMES = ("kbase_session", "kbase_session_backup")

#: Cookie domain. ``.kbase.us`` so every ``*.kbase.us`` host can read it.
COOKIE_DOMAIN = "kbase.us"

#: Where KIND reads its token from. Written by :func:`write_token_file`.
TOKEN_FILE = "~/.kbase/token"

#: Secondary file KIND falls back to (third in its own ladder).
TOKEN_FILE_ALT = "~/.berdl_kbase_session"

#: Custom roles the BERDL hub requires (from its login page's ``kindRoles``).
BERDL_ROLES = ("KBASE_STAFF", "BERDL_KIND_USER")

_ENV_VARS = ("KBASE_AUTH_TOKEN", "KBASE_TOKEN")

#: Live sources, tried in this order when ``--source auto``. ``file`` is
#: excluded on purpose -- see "Source order" above.
LIVE_SOURCES = ("env", "jupyter", "browser")
ALL_SOURCES = LIVE_SOURCES + ("file",)


# ---------------------------------------------------------------------------
# Results
# ---------------------------------------------------------------------------


@dataclass
class Candidate:
    """A token found somewhere, before any validation."""

    token: str
    source: str
    detail: str

    @property
    def fingerprint(self) -> str:
        return fingerprint(self.token)


@dataclass
class Validation:
    """Result of replaying a candidate against the KBase auth service."""

    valid: bool
    reason: str = ""
    user: Optional[str] = None
    token_type: Optional[str] = None
    token_name: Optional[str] = None
    expires_epoch_s: Optional[float] = None
    expires_in_days: Optional[float] = None
    roles: Optional[list[str]] = None
    berdl_authorized: Optional[bool] = None


def fingerprint(token: str) -> str:
    """A maskable identity for a token: safe to print, stable across runs.

    Enough to tell "did the token change?" and "do these two machines hold
    the same one?" without disclosing the credential.
    """
    token = (token or "").strip()
    if not token:
        return "<empty>"
    digest = hashlib.sha256(token.encode("utf-8")).hexdigest()[:8]
    head, tail = token[:4], token[-4:]
    return f"{head}...{tail} (len={len(token)} sha256:{digest})"


# ---------------------------------------------------------------------------
# Sources
# ---------------------------------------------------------------------------


def from_env(env: Optional[dict[str, str]] = None) -> Optional[Candidate]:
    """``$KBASE_AUTH_TOKEN`` / ``$KBASE_TOKEN`` from the current process."""
    env = os.environ if env is None else env
    for var in _ENV_VARS:
        value = (env.get(var) or "").strip()
        if value:
            return Candidate(token=value, source="env", detail=f"${var}")
    return None


def from_file(paths: Optional[list[str]] = None) -> Optional[Candidate]:
    """``~/.kbase/token`` then ``~/.berdl_kbase_session``.

    Read only on explicit request: this is KIND's cache, i.e. the thing a
    refresh overwrites.
    """
    for raw in paths or [TOKEN_FILE, TOKEN_FILE_ALT]:
        path = Path(raw).expanduser()
        try:
            value = path.read_text(encoding="utf-8").strip()
        except (OSError, UnicodeDecodeError):
            continue
        if value:
            return Candidate(token=value, source="file", detail=str(path))
    return None


def from_jupyter(proc_root: str = "/proc") -> Optional[Candidate]:
    """Read the token out of the running Jupyter server's environment.

    On the BERDL pod the singleuser Jupyter server is spawned with the berdl
    env, so it carries ``KBASE_AUTH_TOKEN``; every notebook kernel inherits
    that, which is why the manual recipe works from a notebook cell but not
    from a terminal. Reading ``/proc/<pid>/environ`` gets the same value with
    no notebook involved.

    Linux-only and same-uid-only by construction (``/proc/<pid>/environ`` is
    ``0400`` and owned by the process owner), so this silently returns
    ``None`` on macOS. Never raises.
    """
    root = Path(proc_root)
    if not root.is_dir():
        return None

    for entry in sorted(root.iterdir(), key=lambda p: p.name):
        if not entry.name.isdigit():
            continue
        try:
            cmdline = (entry / "cmdline").read_bytes().replace(b"\0", b" ").decode(
                "utf-8", "replace"
            )
        except OSError:
            continue
        if "jupyter" not in cmdline.lower():
            continue
        try:
            raw = (entry / "environ").read_bytes()
        except OSError:
            # Not ours (different uid) -- expected, keep scanning.
            continue
        for chunk in raw.split(b"\0"):
            if b"=" not in chunk:
                continue
            key, _, value = chunk.partition(b"=")
            name = key.decode("utf-8", "replace")
            if name in _ENV_VARS:
                token = value.decode("utf-8", "replace").strip()
                if token:
                    return Candidate(
                        token=token,
                        source="jupyter",
                        detail=f"pid {entry.name} (${name}) -- {cmdline.strip()[:60]}",
                    )
    return None


class BrowserCookieUnavailable(RuntimeError):
    """``browser_cookie3`` missing, or no readable cookie store at all."""


#: Browsers tried under ``--browser auto``, in order. Order only breaks ties
#: that :func:`from_browser` cannot settle by cookie expiry.
AUTO_BROWSER_ORDER = (
    "chrome",
    "safari",
    "firefox",
    "edge",
    "brave",
    "arc",
    "chromium",
    "vivaldi",
    "librewolf",
    "opera",
    "opera_gx",
)

#: macOS profile roots for the Chromium-family loaders whose ``browser_cookie3``
#: 0.20.1 search paths miss the modern layout. Chromium moved each profile's
#: jar from ``<profile>/Cookies`` to ``<profile>/Network/Cookies``; that
#: release looks only at the old name on macOS (``Default/Cookies``, then
#: ``Profile */Cookies``), so with an old jar lying in a second profile it
#: silently opens the stale file and reports "no token" -- seen 2026-11-22
#: with a live ``Default/Network/Cookies`` and a September ``Profile 1/Cookies``.
CHROMIUM_PROFILE_ROOTS_MACOS = {
    "chrome": "~/Library/Application Support/Google/Chrome",
    "chromium": "~/Library/Application Support/Chromium",
    "edge": "~/Library/Application Support/Microsoft Edge",
    "brave": "~/Library/Application Support/BraveSoftware/Brave-Browser",
    "arc": "~/Library/Application Support/Arc/User Data",
    "vivaldi": "~/Library/Application Support/Vivaldi",
}


def _chromium_cookie_files(name: str, platform: Optional[str] = None) -> list[str]:
    """Every profile's cookie jar for a Chromium-family browser on macOS.

    One path per profile (``Default`` and ``Profile N``), preferring
    ``Network/Cookies`` over the legacy ``Cookies`` in the same profile.
    Returns ``[]`` off macOS or for a browser without a known root, which
    means "let ``browser_cookie3`` pick its own default".
    """
    import sys

    if (platform or sys.platform) != "darwin":
        return []
    root = CHROMIUM_PROFILE_ROOTS_MACOS.get(name)
    if root is None:
        return []
    base = Path(root).expanduser()
    if not base.is_dir():
        return []
    profiles = [base / "Default"] + sorted(base.glob("Profile *"))
    files: list[str] = []
    for profile in profiles:
        for candidate in (profile / "Network" / "Cookies", profile / "Cookies"):
            if candidate.is_file():
                files.append(str(candidate))
                break
    return files


def _profile_label(cookie_file: str) -> str:
    """``[Default]`` / ``[Profile 1]`` for a jar path, for notes and details."""
    path = Path(cookie_file)
    profile = path.parent.parent if path.parent.name == "Network" else path.parent
    return f"[{profile.name}]"


def _browser_hint(name: str, exc: BaseException) -> str:
    """Turn a cookie-jar exception into something actionable."""
    kind = type(exc).__name__
    if isinstance(exc, PermissionError):
        if name == "safari":
            return (
                "macOS blocked the read (TCC) -- grant Full Disk Access to your "
                "terminal in System Settings > Privacy & Security > Full Disk "
                "Access, or just use --browser chrome"
            )
        return f"{kind}: {exc} -- may need Full Disk Access for your terminal"
    if "Safe Storage" in str(exc) or "keychain" in str(exc).lower():
        return (
            f"{kind}: {exc} -- Keychain denied the '{name} Safe Storage' key; "
            "re-run in your own GUI session and click Always Allow"
        )
    return f"{kind}: {exc}"


def from_browser(
    browser: str = "auto",
    notes: Optional[list[str]] = None,
) -> Optional[Candidate]:
    """The ``kbase_session`` cookie, read from a local browser's cookie jar.

    The direct machine equivalent of what the hub login page does in
    JavaScript. ``browser`` is ``auto`` (see :data:`AUTO_BROWSER_ORDER`) or a
    single ``browser_cookie3`` loader name.

    **Each browser is isolated.** ``browser_cookie3.load()`` is NOT usable
    here: it catches only ``BrowserCookieError``, so a macOS ``PermissionError``
    on Safari's sandboxed ``Cookies.binarycookies`` escapes and aborts the
    whole sweep -- masking a perfectly readable Chrome jar. This function
    catches per browser and keeps going.

    When several browsers hold a ``kbase_session``, the one with the **latest
    expiry wins**: cookie lifetime is anchored at mint time, so the furthest
    expiry is the most recent login. Without that, a stale cookie in a browser
    earlier in the order would shadow the fresh one you just logged in with.

    Platform notes that will bite:

    - **macOS Chrome/Edge/Brave/Arc**: cookies are AES-encrypted under a
      Keychain key ("<Browser> Safe Storage"); the first run raises a Keychain
      prompt -- click *Always Allow*. Must run as the logged-in user in their
      own GUI session; a background agent cannot do this, and should not.
    - **macOS Safari**: needs Full Disk Access for the calling terminal.
    - **Firefox**: ``cookies.sqlite`` is unencrypted; no prompt.
    - **macOS Chromium family, several profiles**: every profile's jar is
      read (see :func:`_chromium_cookie_files`), so a stale jar in one
      profile cannot hide a login in another; the expiry rule above settles
      which cookie wins.

    Non-fatal per-browser problems are appended to ``notes`` when given.

    :raises BrowserCookieUnavailable: dependency missing, unknown loader name,
        or *every* candidate browser failed to open.
    """
    try:
        import browser_cookie3  # type: ignore[import-not-found]
    except ImportError as exc:  # pragma: no cover - environment-dependent
        raise BrowserCookieUnavailable(
            "browser_cookie3 is not installed -- run: pip install browser_cookie3"
        ) from exc

    if browser == "auto":
        names = [n for n in AUTO_BROWSER_ORDER if hasattr(browser_cookie3, n)]
    else:
        if not hasattr(browser_cookie3, browser):
            raise BrowserCookieUnavailable(
                f"browser_cookie3 has no loader named {browser!r}; "
                f"try one of: {', '.join(AUTO_BROWSER_ORDER)}"
            )
        names = [browser]

    found: list[tuple[float, Candidate]] = []
    errors: list[str] = []
    opened = 0

    # One entry per jar: (browser, cookie file or None for the library default).
    jars: list[tuple[str, Optional[str]]] = []
    for name in names:
        files = _chromium_cookie_files(name)
        jars.extend((name, f) for f in files) if files else jars.append((name, None))

    for name, cookie_file in jars:
        loader = getattr(browser_cookie3, name)
        label = name if cookie_file is None else f"{name} {_profile_label(cookie_file)}"
        try:
            if cookie_file is None:
                jar = loader(domain_name=COOKIE_DOMAIN)
            else:
                jar = loader(cookie_file=cookie_file, domain_name=COOKIE_DOMAIN)
            cookies = list(jar)
        except Exception as exc:  # noqa: BLE001 - the library raises many types
            errors.append(f"{label}: {_browser_hint(name, exc)}")
            continue

        opened += 1
        by_name = {c.name: c for c in cookies}
        for cookie_name in COOKIE_NAMES:
            cookie = by_name.get(cookie_name)
            if cookie is None or not (cookie.value or "").strip():
                continue
            # Session cookies carry expires=None; sort them last rather than
            # crashing the comparison.
            expires = float(cookie.expires) if cookie.expires else 0.0
            found.append(
                (
                    expires,
                    Candidate(
                        token=cookie.value.strip(),
                        source="browser",
                        detail=f"{label}: {cookie_name} @ {cookie.domain}",
                    ),
                )
            )
            break  # kbase_session beats kbase_session_backup within a jar

    if notes is not None:
        notes.extend(errors)

    if not found:
        if opened == 0 and errors:
            raise BrowserCookieUnavailable("; ".join(errors))
        return None

    found.sort(key=lambda pair: pair[0], reverse=True)
    best = found[0][1]
    if notes is not None and len(found) > 1:
        others = ", ".join(c.detail for _, c in found[1:])
        notes.append(
            f"browser: {len(found)} browsers held a cookie; took the "
            f"latest-expiring ({best.detail}), ignored: {others}"
        )
    return best


def discover(
    source: str = "auto",
    browser: str = "auto",
) -> tuple[Optional[Candidate], list[str]]:
    """Find a token. Returns ``(candidate, notes)``; ``notes`` explains misses.

    ``source`` is ``auto`` (the live ladder: env -> jupyter -> browser) or one
    specific source name from :data:`ALL_SOURCES`.
    """
    order = LIVE_SOURCES if source == "auto" else (source,)
    notes: list[str] = []

    for name in order:
        try:
            if name == "env":
                found = from_env()
            elif name == "file":
                found = from_file()
            elif name == "jupyter":
                found = from_jupyter()
            elif name == "browser":
                # Per-browser problems are advisory: Safari being unreadable
                # must not hide a good Chrome cookie, but it should still be
                # visible in the report.
                found = from_browser(browser, notes=notes)
            else:
                notes.append(f"{name}: unknown source")
                continue
        except BrowserCookieUnavailable as exc:
            notes.append(f"{name}: {exc}")
            continue

        if found is not None:
            return found, notes
        notes.append(f"{name}: no token")

    return None, notes


# ---------------------------------------------------------------------------
# Validation
# ---------------------------------------------------------------------------


def _auth_get(path: str, token: str, endpoint: str, timeout: float) -> tuple[int, Any]:
    """GET an auth-service path with the token as ``Authorization``.

    KBase takes the raw token, with no ``Bearer`` prefix -- exactly as the
    hub's login page sends it.
    """
    request = urllib.request.Request(
        f"{endpoint}/services/auth/api/V2/{path}",
        headers={"Authorization": token, "Accept": "application/json"},
        method="GET",
    )
    try:
        with urllib.request.urlopen(request, timeout=timeout) as response:
            return response.status, json.loads(response.read().decode("utf-8"))
    except urllib.error.HTTPError as exc:
        try:
            body = json.loads(exc.read().decode("utf-8"))
        except Exception:  # noqa: BLE001
            body = None
        return exc.code, body
    except (urllib.error.URLError, TimeoutError, json.JSONDecodeError) as exc:
        return 0, {"_transport_error": f"{type(exc).__name__}: {exc}"}


def validate(
    token: str,
    endpoint: str = DEFAULT_ENDPOINT,
    timeout: float = 15.0,
) -> Validation:
    """Replay the token against the KBase auth service.

    Hits ``/token`` (identity, type and expiry of the token itself) and
    ``/me`` (user profile and custom roles, which is where BERDL entitlement
    actually lives).
    """
    import time

    status, body = _auth_get("token", token, endpoint, timeout)
    if status == 0:
        detail = (body or {}).get("_transport_error", "unreachable")
        return Validation(valid=False, reason=f"auth service unreachable -- {detail}")
    if status == 401:
        return Validation(valid=False, reason="token expired or invalid (401)")
    if status != 200 or not isinstance(body, dict):
        return Validation(valid=False, reason=f"unexpected auth response (HTTP {status})")

    # KBase auth V2 reports epoch MILLISECONDS. Coerce defensively: a plain
    # seconds value would otherwise read as a date ~50,000 years out.
    expires_raw = body.get("expires")
    expires_s: Optional[float] = None
    if isinstance(expires_raw, (int, float)):
        expires_s = expires_raw / 1000.0 if expires_raw > 1e11 else float(expires_raw)

    result = Validation(
        valid=True,
        user=body.get("user"),
        token_type=body.get("type"),
        token_name=body.get("name"),
        expires_epoch_s=expires_s,
        expires_in_days=(
            round((expires_s - time.time()) / 86400.0, 2) if expires_s else None
        ),
    )

    me_status, me_body = _auth_get("me", token, endpoint, timeout)
    if me_status == 200 and isinstance(me_body, dict):
        roles = list(me_body.get("customroles") or [])
        result.roles = roles
        result.berdl_authorized = any(r in roles for r in BERDL_ROLES)
        result.user = me_body.get("user") or result.user
    else:
        result.reason = f"token valid; /me unavailable (HTTP {me_status})"

    return result


# ---------------------------------------------------------------------------
# Cache write
# ---------------------------------------------------------------------------


def write_token_file(token: str, path: str = TOKEN_FILE) -> Path:
    """Write the token where KIND reads it, mode ``0600``.

    This is the programmatic equivalent of the manual notebook cell::

        import os; p=os.path.expanduser('~/.kbase/token')
        open(p,'w').write(os.environ['KBASE_AUTH_TOKEN'].strip()); os.chmod(p,0o600)

    KIND picks the new value up within its 300 s auth cache, so a refresh
    normally needs no server bounce.

    **No trailing newline**, deliberately. The recipe above is the one known
    to work against KIND's reader, and it writes the bare token. Whether
    ``config.kbase_token()`` strips what it reads is unverified, and a stray
    ``\\n`` reaching an ``Authorization`` header is not a clean 401 -- most
    HTTP clients reject the header value outright. A reader that *does* strip
    is unaffected either way, so omitting the newline strictly dominates.
    """
    target = Path(path).expanduser()
    target.parent.mkdir(parents=True, exist_ok=True)
    # Create restricted, then write -- never leave a world-readable window.
    fd = os.open(target, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w", encoding="utf-8") as handle:
        handle.write(token.strip())
    os.chmod(target, 0o600)
    return target


def report(
    source: str = "auto",
    browser: str = "auto",
    endpoint: str = DEFAULT_ENDPOINT,
    do_validate: bool = True,
) -> dict[str, Any]:
    """Discover + optionally validate, as a JSON-able dict. Token NOT included."""
    candidate, notes = discover(source=source, browser=browser)
    out: dict[str, Any] = {"found": candidate is not None, "notes": notes}
    if candidate is None:
        return out
    out["source"] = candidate.source
    out["detail"] = candidate.detail
    out["fingerprint"] = candidate.fingerprint
    if do_validate:
        out["validation"] = asdict(validate(candidate.token, endpoint=endpoint))
    return out
