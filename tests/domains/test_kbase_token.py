"""Tests for ``kbu token`` and ``kbutillib.domains.kbase.kbase_token``.

Ported 2026-12-02 from AIAssistant ``tests/test_assistant_kbase_token.py``
(``5160bdd2``) along with the module; the CLI tests now drive the click
command instead of AIAssistant's argparse ``main``.

Everything here is offline and credential-free: the auth service is stubbed,
the pod's ``/proc`` is synthesised under ``tmp_path``, and the only tokens in
play are obvious fakes. No test reads a real browser cookie jar, a real
``~/.kbase/token``, or the network -- by design, since the whole point of the
module is that touching those is the *user's* action, not an agent's.

Covers:

- Source precedence: the ``auto`` ladder is env -> jupyter -> browser, and it
  does NOT consult ``~/.kbase/token`` (that file is the refresh destination;
  reading it would make the tool re-report the stale value it should replace).
- ``from_jupyter`` picks the Jupyter server process and ignores other
  processes that happen to carry the variable.
- ``fingerprint`` never discloses the middle of a token.
- Epoch-milliseconds coercion in ``validate`` (KBase reports ms).
- ``--write`` refuses to cache a token the service rejected, and writes 0600
  when it does write.
- Exit codes: 0 usable / 1 not found / 2 found-but-rejected.
"""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from kbutillib.domains.kbase import kbase_token as kt
from kbutillib.interfaces.cli import main as kbu_main
from kbutillib.interfaces.cli.token import token_cmd


FAKE = "FAKE-TOKEN-0001"


# ---------------------------------------------------------------------------
# Fixtures
# ---------------------------------------------------------------------------


@pytest.fixture()
def fake_proc(tmp_path: Path) -> str:
    """A synthetic ``/proc`` with a Jupyter server and a decoy bash process."""
    root = tmp_path / "proc"

    decoy = root / "7"
    decoy.mkdir(parents=True)
    (decoy / "cmdline").write_bytes(b"bash\0-l\0")
    (decoy / "environ").write_bytes(b"KBASE_AUTH_TOKEN=DECOY-MUST-NOT-WIN\0")

    server = root / "42"
    server.mkdir(parents=True)
    (server / "cmdline").write_bytes(
        b"/opt/conda/bin/python\0/opt/conda/bin/jupyterhub-singleuser\0"
    )
    (server / "environ").write_bytes(
        b"HOME=/home/chenry\0KBASE_AUTH_TOKEN=POD-TOKEN-9\0"
    )

    # A non-numeric entry and an unreadable-looking one must not break the scan.
    (root / "notapid").mkdir()
    return str(root)


@pytest.fixture()
def no_env(monkeypatch):
    for var in ("KBASE_AUTH_TOKEN", "KBASE_TOKEN"):
        monkeypatch.delenv(var, raising=False)


@pytest.fixture()
def stub_valid(monkeypatch):
    """Stub the auth service as accepting any token, with BERDL roles."""

    def _get(path, token, endpoint, timeout):
        if path == "token":
            return 200, {
                "user": "chenry",
                "type": "Login",
                "name": None,
                # Epoch MILLISECONDS, as KBase actually reports it.
                "expires": 1790000000000,
            }
        return 200, {"user": "chenry", "customroles": ["BERDL_KIND_USER"]}

    monkeypatch.setattr(kt, "_auth_get", _get)


@pytest.fixture()
def stub_expired(monkeypatch):
    monkeypatch.setattr(kt, "_auth_get", lambda *a, **k: (401, None))


# ---------------------------------------------------------------------------
# Sources
# ---------------------------------------------------------------------------


def test_fingerprint_hides_the_middle():
    token = "ABCD" + "S" * 30 + "WXYZ"
    printed = kt.fingerprint(token)
    assert "ABCD" in printed and "WXYZ" in printed
    assert "S" * 10 not in printed
    assert "len=38" in printed
    assert kt.fingerprint("") == "<empty>"


def test_from_env_prefers_kbase_auth_token():
    found = kt.from_env({"KBASE_AUTH_TOKEN": "a", "KBASE_TOKEN": "b"})
    assert found is not None
    assert (found.token, found.source) == ("a", "env")
    assert kt.from_env({"KBASE_TOKEN": "b"}).token == "b"
    assert kt.from_env({}) is None
    assert kt.from_env({"KBASE_AUTH_TOKEN": "   "}) is None


def test_from_jupyter_picks_the_server_not_the_decoy(fake_proc):
    found = kt.from_jupyter(fake_proc)
    assert found is not None
    assert found.token == "POD-TOKEN-9"
    assert found.source == "jupyter"
    assert "42" in found.detail


def test_from_jupyter_returns_none_without_proc(tmp_path):
    assert kt.from_jupyter(str(tmp_path / "absent")) is None


def test_from_file_reads_and_strips(tmp_path):
    path = tmp_path / "token"
    path.write_text(f"  {FAKE}\n", encoding="utf-8")
    found = kt.from_file([str(path)])
    assert found is not None
    assert found.token == FAKE
    assert found.source == "file"


def test_from_file_skips_empty_and_missing(tmp_path):
    empty = tmp_path / "empty"
    empty.write_text("\n", encoding="utf-8")
    good = tmp_path / "good"
    good.write_text(FAKE, encoding="utf-8")
    assert kt.from_file([str(tmp_path / "nope"), str(empty), str(good)]).token == FAKE


# ---------------------------------------------------------------------------
# Ladder
# ---------------------------------------------------------------------------


def test_auto_ladder_excludes_the_cache_file(tmp_path, monkeypatch, no_env):
    """``auto`` must not surface ~/.kbase/token -- it is the write target."""
    cached = tmp_path / "cached"
    cached.write_text("STALE-CACHED-TOKEN", encoding="utf-8")
    monkeypatch.setattr(kt, "TOKEN_FILE", str(cached))
    monkeypatch.setattr(kt, "from_jupyter", lambda *a, **k: None)
    monkeypatch.setattr(
        kt, "from_browser", lambda *a, **k: (_ for _ in ()).throw(
            kt.BrowserCookieUnavailable("no jar")
        )
    )

    candidate, notes = kt.discover(source="auto")
    assert candidate is None
    assert "file" not in " ".join(notes)

    # ...but it is reachable when named.
    named, _ = kt.discover(source="file")
    assert named is not None and named.token == "STALE-CACHED-TOKEN"


def test_auto_ladder_prefers_env_over_jupyter(monkeypatch, fake_proc):
    monkeypatch.setenv("KBASE_AUTH_TOKEN", "ENV-WINS")
    # Make the jupyter source productive too, so this proves precedence
    # rather than merely the absence of a competitor.
    monkeypatch.setattr(
        kt,
        "from_jupyter",
        lambda *a, **k: kt.Candidate("POD-LOSES", "jupyter", "pid 42"),
    )
    candidate, notes = kt.discover(source="auto")
    assert candidate is not None and candidate.token == "ENV-WINS"
    assert notes == []  # env hit first, nothing else was consulted


def test_discover_records_browser_failure_as_a_note(monkeypatch, no_env):
    monkeypatch.setattr(kt, "from_jupyter", lambda *a, **k: None)

    def _boom(*a, **k):
        raise kt.BrowserCookieUnavailable("browser_cookie3 is not installed")

    monkeypatch.setattr(kt, "from_browser", _boom)
    candidate, notes = kt.discover(source="auto")
    assert candidate is None
    assert any("browser_cookie3" in n for n in notes)


# ---------------------------------------------------------------------------
# Validation
# ---------------------------------------------------------------------------


def test_validate_coerces_epoch_milliseconds(stub_valid):
    result = kt.validate(FAKE)
    assert result.valid is True
    assert result.user == "chenry"
    assert result.token_type == "Login"
    # 1790000000000 ms -> 1790000000 s, not a year-50000 date.
    assert result.expires_epoch_s == 1790000000.0
    assert result.berdl_authorized is True
    assert result.roles == ["BERDL_KIND_USER"]


def test_validate_flags_missing_berdl_role(monkeypatch):
    def _get(path, token, endpoint, timeout):
        if path == "token":
            return 200, {"user": "someone", "type": "Login", "expires": 1790000000000}
        return 200, {"user": "someone", "customroles": ["SOME_OTHER_ROLE"]}

    monkeypatch.setattr(kt, "_auth_get", _get)
    result = kt.validate(FAKE)
    assert result.valid is True
    assert result.berdl_authorized is False


def test_validate_reports_expiry(stub_expired):
    result = kt.validate(FAKE)
    assert result.valid is False
    assert "401" in result.reason


def test_validate_reports_unreachable(monkeypatch):
    monkeypatch.setattr(
        kt, "_auth_get", lambda *a, **k: (0, {"_transport_error": "URLError: down"})
    )
    result = kt.validate(FAKE)
    assert result.valid is False
    assert "unreachable" in result.reason


# ---------------------------------------------------------------------------
# Cache write
# ---------------------------------------------------------------------------


def test_write_token_file_is_0600_and_bare(tmp_path):
    """No trailing newline: matches the recipe known to work with KIND's
    reader, and cannot leak a \\n into an Authorization header."""
    target = tmp_path / "nested" / "token"
    written = kt.write_token_file(f"  {FAKE}  ", str(target))
    assert written.read_text(encoding="utf-8") == FAKE
    assert not written.read_text(encoding="utf-8").endswith("\n")
    assert oct(written.stat().st_mode)[-3:] == "600"


def test_write_token_file_truncates_a_longer_previous_token(tmp_path):
    target = tmp_path / "token"
    kt.write_token_file("A" * 100, str(target))
    kt.write_token_file("B" * 5, str(target))
    assert target.read_text(encoding="utf-8") == "BBBBB"


# ---------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------


def _run(argv: list[str]) -> int:
    """Run ``kbu token <argv>``; return its exit code. Output reaches capsys."""
    try:
        token_cmd.main(argv, prog_name="kbu token", standalone_mode=True)
    except SystemExit as exc:
        return int(exc.code or 0)
    return 0


def test_kbu_group_registers_token():
    assert kbu_main.get_command(None, "token") is token_cmd


def test_cli_exit_0_when_usable(monkeypatch, capsys, stub_valid):
    monkeypatch.setenv("KBASE_AUTH_TOKEN", FAKE)
    assert _run(["--source", "env"]) == 0
    out = capsys.readouterr().out
    assert "valid: yes" in out
    assert "BERDL authorized: yes" in out
    # The default report must never print the whole token.
    assert FAKE not in out


def test_cli_exit_1_when_nothing_found(monkeypatch, capsys, no_env):
    monkeypatch.setattr(kt, "from_jupyter", lambda *a, **k: None)
    monkeypatch.setattr(kt, "from_browser", lambda *a, **k: None)
    assert _run([]) == 1
    assert "no KBase token found" in capsys.readouterr().out


def test_cli_exit_2_when_rejected(monkeypatch, capsys, stub_expired):
    monkeypatch.setenv("KBASE_AUTH_TOKEN", FAKE)
    assert _run(["--source", "env"]) == 2
    assert "valid: no" in capsys.readouterr().out


def test_cli_write_refuses_a_rejected_token(monkeypatch, capsys, tmp_path, stub_expired):
    monkeypatch.setenv("KBASE_AUTH_TOKEN", FAKE)
    target = tmp_path / "token"
    code = _run(
        ["--source", "env", "--write", "--write-path", str(target)]
    )
    assert code == 1
    assert "refusing to write" in capsys.readouterr().out
    assert not target.exists()


def test_cli_write_persists_a_good_token(monkeypatch, tmp_path, stub_valid):
    monkeypatch.setenv("KBASE_AUTH_TOKEN", FAKE)
    target = tmp_path / "token"
    assert (
        _run(["--source", "env", "--write", "--write-path", str(target)])
        == 0
    )
    assert target.read_text(encoding="utf-8") == FAKE


def test_cli_show_emits_bare_token_on_stdout(monkeypatch, capsys, stub_valid):
    monkeypatch.setenv("KBASE_AUTH_TOKEN", FAKE)
    _run(["--source", "env", "--show", "--no-validate"])
    captured = capsys.readouterr()
    assert captured.out.strip() == FAKE
    # Provenance goes to stderr so `$(... --show)` stays clean.
    assert "source: env" in captured.err


def test_cli_json_omits_token_unless_show(monkeypatch, capsys, stub_valid):
    monkeypatch.setenv("KBASE_AUTH_TOKEN", FAKE)
    _run(["--source", "env", "--json"])
    payload = json.loads(capsys.readouterr().out)
    assert payload["found"] is True
    assert "token" not in payload
    assert payload["validation"]["berdl_authorized"] is True

    _run(["--source", "env", "--json", "--show"])
    payload = json.loads(capsys.readouterr().out)
    assert payload["token"] == FAKE


def test_cli_show_still_signals_an_expired_token(monkeypatch, capsys, stub_expired):
    """`$(... --show)` must not silently hand back a dead token."""
    monkeypatch.setenv("KBASE_AUTH_TOKEN", FAKE)
    assert _run(["--source", "env", "--show"]) == 2
    captured = capsys.readouterr()
    assert captured.out.strip() == FAKE  # still emitted, for inspection
    assert "WARNING" in captured.err


# ---------------------------------------------------------------------------
# Browser source: per-browser isolation (regression -- see below)
# ---------------------------------------------------------------------------
#
# Shipped bug: from_browser() delegated to browser_cookie3.load(), which
# catches only BrowserCookieError. On macOS, Safari's sandboxed
# Cookies.binarycookies raises PermissionError, which escaped and aborted the
# whole sweep -- reporting "no KBase token found" even with a readable Chrome
# jar holding a valid cookie.


class _FakeCookie:
    def __init__(self, name, value, domain=".kbase.us", expires=None):
        self.name = name
        self.value = value
        self.domain = domain
        self.expires = expires


class _FakeBCookie3:
    """Stand-in for the browser_cookie3 module."""

    def __init__(self, jars: dict):
        self._jars = jars
        self.calls: list = []
        for name, payload in jars.items():
            setattr(self, name, self._make(name, payload))

    def _make(self, name, payload):
        def loader(cookie_file=None, domain_name=""):
            self.calls.append((name, cookie_file))
            # A dict payload maps cookie_file -> jar (one per profile).
            if isinstance(payload, dict):
                payload_for = payload[cookie_file]
            else:
                payload_for = payload
            if isinstance(payload_for, Exception):
                raise payload_for
            return list(payload_for)

        return loader

    def load(self, domain_name=""):  # pragma: no cover - must never be used
        raise AssertionError("from_browser must not call load(); it hides failures")


@pytest.fixture()
def fake_bc3(monkeypatch):
    # Never let a test find this machine's real browser profiles.
    monkeypatch.setattr(kt, "CHROMIUM_PROFILE_ROOTS_MACOS", {})

    def _install(jars: dict):
        module = _FakeBCookie3(jars)
        monkeypatch.setitem(__import__("sys").modules, "browser_cookie3", module)
        return module

    return _install


def test_safari_permission_error_does_not_mask_chrome(fake_bc3):
    fake_bc3(
        {
            "chrome": [_FakeCookie("kbase_session", "CHROME-TOKEN", expires=2_000_000_000)],
            "safari": PermissionError(
                1, "Operation not permitted", "Cookies.binarycookies"
            ),
        }
    )
    notes: list[str] = []
    found = kt.from_browser("auto", notes=notes)
    assert found is not None
    assert found.token == "CHROME-TOKEN"
    # The Safari failure is still reported, just not fatal.
    assert any("safari" in n and "Full Disk Access" in n for n in notes)


def test_all_browsers_unreadable_raises(fake_bc3):
    fake_bc3(
        {
            "chrome": PermissionError(1, "Operation not permitted", "Cookies"),
            "safari": PermissionError(1, "Operation not permitted", "Cookies"),
        }
    )
    with pytest.raises(kt.BrowserCookieUnavailable):
        kt.from_browser("auto")


def test_readable_jar_without_the_cookie_is_not_an_error(fake_bc3):
    """Jar opens fine, no kbase_session -> "not logged in", not a failure."""
    fake_bc3({"chrome": [_FakeCookie("other_cookie", "x")]})
    notes: list[str] = []
    assert kt.from_browser("auto", notes=notes) is None


def test_latest_expiry_wins_across_browsers(fake_bc3):
    fake_bc3(
        {
            # chrome is earlier in AUTO_BROWSER_ORDER but holds the STALE cookie
            "chrome": [_FakeCookie("kbase_session", "STALE", expires=1_000_000_000)],
            "safari": [_FakeCookie("kbase_session", "FRESH", expires=2_000_000_000)],
        }
    )
    notes: list[str] = []
    found = kt.from_browser("auto", notes=notes)
    assert found is not None
    assert found.token == "FRESH", "order must not beat expiry"
    assert any("ignored" in n for n in notes)


def test_session_cookie_without_expiry_does_not_crash(fake_bc3):
    fake_bc3({"chrome": [_FakeCookie("kbase_session", "NOEXP", expires=None)]})
    found = kt.from_browser("auto")
    assert found is not None and found.token == "NOEXP"


def test_primary_cookie_beats_backup_within_one_browser(fake_bc3):
    fake_bc3(
        {
            "chrome": [
                _FakeCookie("kbase_session_backup", "BACKUP", expires=9_000_000_000),
                _FakeCookie("kbase_session", "PRIMARY", expires=1_000_000_000),
            ]
        }
    )
    found = kt.from_browser("auto")
    assert found is not None and found.token == "PRIMARY"


def test_unknown_browser_name_is_rejected(fake_bc3):
    fake_bc3({"chrome": []})
    with pytest.raises(kt.BrowserCookieUnavailable, match="no loader named"):
        kt.from_browser("netscape")


def test_pinned_browser_ignores_the_others(fake_bc3):
    fake_bc3(
        {
            "chrome": [_FakeCookie("kbase_session", "CHROME", expires=1_000_000_000)],
            "safari": [_FakeCookie("kbase_session", "SAFARI", expires=9_000_000_000)],
        }
    )
    found = kt.from_browser("chrome")
    assert found is not None and found.token == "CHROME"


# Shipped bug (2026-11-22): Chrome keeps each profile's jar at
# <profile>/Network/Cookies. browser_cookie3 0.20.1 looks on macOS only at
# Default/Cookies then Profile */Cookies, so it opened a stale September
# "Profile 1/Cookies" and reported "no KBase token found" for a live login.


def _chrome_tree(tmp_path, layout):
    """Build a fake Chrome profile root; layout maps relative path -> True."""
    root = tmp_path / "Chrome"
    for rel in layout:
        path = root / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(b"")
    return root


def test_cookie_files_prefer_network_and_cover_every_profile(tmp_path, monkeypatch):
    root = _chrome_tree(
        tmp_path,
        ["Default/Network/Cookies", "Default/Cookies", "Profile 1/Cookies"],
    )
    monkeypatch.setattr(kt, "CHROMIUM_PROFILE_ROOTS_MACOS", {"chrome": str(root)})
    files = kt._chromium_cookie_files("chrome", platform="darwin")
    assert files == [
        str(root / "Default" / "Network" / "Cookies"),
        str(root / "Profile 1" / "Cookies"),
    ]


def test_cookie_files_empty_off_macos_or_unknown_browser(tmp_path, monkeypatch):
    root = _chrome_tree(tmp_path, ["Default/Network/Cookies"])
    monkeypatch.setattr(kt, "CHROMIUM_PROFILE_ROOTS_MACOS", {"chrome": str(root)})
    assert kt._chromium_cookie_files("chrome", platform="linux") == []
    assert kt._chromium_cookie_files("safari", platform="darwin") == []


def test_live_network_jar_beats_stale_legacy_profile(tmp_path, monkeypatch, fake_bc3):
    root = _chrome_tree(tmp_path, ["Default/Network/Cookies", "Profile 1/Cookies"])
    live = str(root / "Default" / "Network" / "Cookies")
    stale = str(root / "Profile 1" / "Cookies")
    module = fake_bc3(
        {
            "chrome": {
                live: [_FakeCookie("kbase_session", "LIVE", expires=2_000_000_000)],
                stale: [_FakeCookie("other_cookie", "x")],
            }
        }
    )
    monkeypatch.setattr(kt, "CHROMIUM_PROFILE_ROOTS_MACOS", {"chrome": str(root)})
    monkeypatch.setattr(kt, "_chromium_cookie_files",
                        lambda name, platform=None, _f=kt._chromium_cookie_files:
                        _f(name, platform="darwin"))
    found = kt.from_browser("chrome")
    assert found is not None and found.token == "LIVE"
    assert "[Default]" in found.detail
    assert {f for _, f in module.calls} == {live, stale}


def test_one_unreadable_profile_does_not_mask_another(tmp_path, monkeypatch, fake_bc3):
    root = _chrome_tree(tmp_path, ["Default/Network/Cookies", "Profile 1/Cookies"])
    live = str(root / "Default" / "Network" / "Cookies")
    broken = str(root / "Profile 1" / "Cookies")
    fake_bc3(
        {
            "chrome": {
                live: [_FakeCookie("kbase_session", "LIVE", expires=2_000_000_000)],
                broken: PermissionError(1, "Operation not permitted", "Cookies"),
            }
        }
    )
    monkeypatch.setattr(kt, "CHROMIUM_PROFILE_ROOTS_MACOS", {"chrome": str(root)})
    monkeypatch.setattr(kt, "_chromium_cookie_files",
                        lambda name, platform=None, _f=kt._chromium_cookie_files:
                        _f(name, platform="darwin"))
    notes: list[str] = []
    found = kt.from_browser("chrome", notes=notes)
    assert found is not None and found.token == "LIVE"
    assert any("[Profile 1]" in n for n in notes)
