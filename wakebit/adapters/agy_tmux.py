# Copyright (c) 2026 Ibusa-T
# SPDX-License-Identifier: AGPL-3.0-or-later
"""
wakebit.adapters.agy_tmux — Wake `agy` on Linux through tmux.

Only an `agy` started with `wakebit launch agy` can be woken this way. `launch` runs
it in a private tmux server (one server per launch, never the user's own tmux) and
marks the pane; `AgyTmuxDeliveryAdapter` types the fixed wake text into a marked pane.

Rules this module keeps:
- `wake(target_id)` takes the conversation id only. The typed text is the fixed local
  wake text; nothing a sender wrote ever reaches tmux.
- The pane is looked up again on every wake (lock holder -> program name -> start
  time -> marked pane). No pane id is stored.
- It types only when the screen is a plain, empty input prompt. A half-written
  sentence, a permission question, a menu or any unknown screen means "do not type".
- tmux is always called with an argument list, never through a shell.
- When a wake is refused, the message stays in the inbox.
"""
from __future__ import annotations

import os
from pathlib import Path
import re
import secrets
import shutil
import signal
import socket as socketlib
import stat
import subprocess
import sys
import time
from typing import Any, Final, Mapping, NamedTuple, Optional, Sequence
import unicodedata

from wakebit._contract import UUID_REGEX, Capabilities, DeliveryAdapter
from wakebit.adapters import _linux_proc
from wakebit.adapters.agy import DEFAULT_PRESENCE_DIR, resolve_wake_prompt

ENV_TMUX_SOCKET: Final[str] = "WAKEBIT_TMUX_SOCKET"
PANE_MARK_OPTION: Final[str] = "@wakebit"
PANE_VERSION_OPTION: Final[str] = "@wakebit_agy_version"

# agy 1.3.3 does not react when a background command ends while unread mail is
# already there, so a wait notice from such a version must not be trusted.
WAIT_NOTICE_MIN_AGY_VERSION: Final[tuple[int, int, int]] = (1, 6, 7)
# Newest version checked on a real machine. Raise it after checking a newer one.
WAIT_NOTICE_LAST_VERIFIED_AGY_VERSION: Final[tuple[int, int, int]] = (1, 6, 7)
# Versions found not to react. Senders ignore their wait notice.
WAIT_NOTICE_UNTRUSTED_AGY_VERSIONS: Final[frozenset[tuple[int, int, int]]] = frozenset()

_UUID_RE = re.compile(UUID_REGEX)
_SOCKET_OVERRIDE_RE = re.compile(r"[A-Za-z0-9_][A-Za-z0-9._-]{0,63}")
_LAUNCH_SOCKET_RE = re.compile(r"wakebit-[0-9a-f]{16}")
_PANE_ID_RE = re.compile(r"%[0-9]+")
_VERSION_RE = re.compile(r"[0-9]{1,6}\.[0-9]{1,6}\.[0-9]{1,6}")

_TMUX_TIMEOUT_SEC: Final[float] = 3.0
_FIND_BUDGET_SEC: Final[float] = 10.0
_CONNECT_TIMEOUT_SEC: Final[float] = 0.5
_MAX_SOCKETS: Final[int] = 64
_TYPED_WAIT_SEC: Final[float] = 2.0
_POLL_SEC: Final[float] = 0.05
_VERSION_TIMEOUT_SEC: Final[float] = 5.0

_PROMPT_COLUMN: Final[int] = 2
_EMPTY_PROMPT_ROWS: Final[frozenset[str]] = frozenset(
    {
        ">",
        "> Auto mode: edits & safe commands auto-approved (shift+tab to cycle)",
    }
)


# ============================================================================
# tmux calls
# ============================================================================
class TmuxError(Exception):
    """A tmux call failed, timed out, or tmux could not be started."""


def _child_env() -> dict[str, str]:
    """Environment for tmux: `TMUX` would connect us to the user's own server."""
    env = dict(os.environ)
    env.pop("TMUX", None)
    env.pop("TMUX_PANE", None)
    return env


def _tmux_argv(socket: str, *args: str) -> list[str]:
    # -u: treat the terminal as UTF-8 even when LANG=C.
    return ["tmux", "-u", "-L", socket, *args]


def _tmux(socket: str, *args: str, timeout: float = _TMUX_TIMEOUT_SEC) -> str:
    try:
        proc = subprocess.run(
            _tmux_argv(socket, *args),
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            env=_child_env(),
            # Closing the terminal must not cut a call short halfway.
            start_new_session=True,
            timeout=max(0.1, timeout),
            check=False,
        )
    except (OSError, subprocess.SubprocessError, ValueError) as exc:
        raise TmuxError(type(exc).__name__) from exc
    if proc.returncode != 0:
        raise TmuxError(proc.stderr.decode("utf-8", errors="replace").strip()[:200])
    return proc.stdout.decode("utf-8", errors="replace")


def _escape_tmux_arg(arg: str) -> str:
    """tmux ends a command at an argument whose last character is `;`; escape it."""
    return arg[:-1] + "\\;" if arg.endswith(";") else arg


def socket_override(environ: Optional[Mapping[str, str]] = None) -> Optional[str]:
    """Socket name from `WAKEBIT_TMUX_SOCKET`, or None if unset.

    Shared by `launch` and the sending side. Raises ValueError for an unusable name.
    """
    value = (os.environ if environ is None else environ).get(ENV_TMUX_SOCKET)
    if value is None or value == "":
        return None
    if not _SOCKET_OVERRIDE_RE.fullmatch(value):
        raise ValueError(
            f"{ENV_TMUX_SOCKET} must be 1-64 letters, digits, '.', '_' or '-', "
            "and start with a letter, a digit or '_'"
        )
    return value


def _socket_dir() -> Path:
    base = os.environ.get("TMUX_TMPDIR") or "/tmp"
    return Path(base) / f"tmux-{os.getuid()}"


def _checked_socket_dir() -> Optional[Path]:
    """The tmux folder, or None if there is none yet.

    Usable only if it is a real directory owned by this user that nobody else can
    write to. Raises TmuxError otherwise.
    """
    folder = _socket_dir()
    try:
        st = os.lstat(folder)
    except FileNotFoundError:
        return None
    except OSError as exc:
        raise TmuxError(type(exc).__name__) from exc
    if not stat.S_ISDIR(st.st_mode) or st.st_uid != os.getuid() or st.st_mode & 0o022:
        raise TmuxError("unsafe socket folder")
    return folder


def _is_own_socket(path: Path) -> bool:
    """True for a real socket (not a link) that belongs to this user."""
    try:
        st = os.lstat(path)
    except OSError:
        return False
    return stat.S_ISSOCK(st.st_mode) and st.st_uid == os.getuid()


def _is_dead(path: Path) -> bool:
    """True only if the system says nobody listens on this socket any more.

    tmux can leave the file behind after its server ended. A server that is merely
    slow to answer is not dead.
    """
    try:
        with socketlib.socket(socketlib.AF_UNIX, socketlib.SOCK_STREAM) as probe:
            probe.settimeout(_CONNECT_TIMEOUT_SEC)
            probe.connect(str(path))
    except ConnectionRefusedError:
        return True
    except OSError:
        return False
    return False


def _launch_sockets(deadline: float) -> list[str]:
    """Names of the tmux servers `wakebit launch` started that still run.

    Files of ended servers are not counted: they would pile up and use up the limit.
    Checking them still counts against the search time (`deadline`).
    """
    folder = _checked_socket_dir()
    if folder is None:
        return []
    try:
        entries = sorted(os.listdir(folder))
    except OSError as exc:
        raise TmuxError(type(exc).__name__) from exc
    names: list[str] = []
    for name in entries:
        if time.monotonic() >= deadline:
            break  # the caller sees the same deadline and gives up
        if (
            _LAUNCH_SOCKET_RE.fullmatch(name)
            and _is_own_socket(folder / name)
            and not _is_dead(folder / name)
        ):
            names.append(name)
    return names


def _sockets_to_search(deadline: float) -> list[str]:
    override = socket_override()
    if override is None:
        return _launch_sockets(deadline)
    folder = _checked_socket_dir()
    if folder is None or not _is_own_socket(folder / override):
        return []
    return [override]


def _remove_dead_socket(name: str) -> None:
    """Delete the socket file of our own ended server; tmux does not always do it."""
    try:
        folder = _checked_socket_dir()
        if folder is None:
            return
        path = folder / name
        if not _is_own_socket(path):
            return
        for _ in range(20):  # the server needs a moment to end
            if _is_dead(path):
                os.unlink(path)
                return
            time.sleep(_POLL_SEC)
    except (OSError, TmuxError):
        pass


class Pane(NamedTuple):
    socket: str
    pane_id: str
    agy_version: str


def find_pane(pid: int) -> tuple[Optional[Pane], str]:
    """Find the one marked pane whose first process is `pid`.

    Returns `(pane, "ok")` or `(None, reason)`; reason is `tmux_unavailable`,
    `no_pane` or `unmarked_pane`. If a limit (number of servers, total time) is hit,
    the search is incomplete, so even a pane already found is not used.
    """
    if shutil.which("tmux") is None:
        return None, "tmux_unavailable"
    deadline = time.monotonic() + _FIND_BUDGET_SEC
    try:
        sockets = _sockets_to_search(deadline)
    except (ValueError, TmuxError):
        return None, "tmux_unavailable"
    if len(sockets) > _MAX_SOCKETS:
        return None, "no_pane"

    found: list[Pane] = []
    unmarked = False
    for socket in sockets:
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            return None, "no_pane"
        try:
            out = _tmux(
                socket,
                "list-panes",
                "-a",
                "-F",
                "#{pane_id} #{pane_pid} #{" + PANE_MARK_OPTION + "} "
                "#{" + PANE_VERSION_OPTION + "}",
                timeout=min(_TMUX_TIMEOUT_SEC, remaining),
            )
        except TmuxError:
            continue  # the server ended in the meantime
        for line in out.splitlines():
            fields = line.split(" ")
            if len(fields) < 2 or fields[1] != str(pid):
                continue
            if not _PANE_ID_RE.fullmatch(fields[0]):
                continue
            if len(fields) < 3 or fields[2] != "1":
                unmarked = True
                continue
            found.append(Pane(socket, fields[0], fields[3] if len(fields) > 3 else ""))
    if time.monotonic() >= deadline:
        return None, "no_pane"
    if len(found) == 1:
        return found[0], "ok"
    if not found and unmarked:
        return None, "unmarked_pane"
    return None, "no_pane"


# ============================================================================
# Screen checks
# ============================================================================
class Screen(NamedTuple):
    in_mode: bool
    cursor_x: int
    cursor_y: int
    width: int
    rows: tuple[str, ...]


def read_screen(pane: Pane) -> Screen:
    """Read cursor, mode and text in one tmux call. Raises TmuxError."""
    out = _tmux(
        pane.socket,
        "display-message",
        "-p",
        "-t",
        pane.pane_id,
        "#{pane_in_mode} #{cursor_x} #{cursor_y} #{pane_width}",
        ";",
        "capture-pane",
        "-p",
        "-t",
        pane.pane_id,
    )
    head, _, body = out.partition("\n")
    fields = head.split()
    if len(fields) != 4 or not all(f.isascii() and f.isdigit() for f in fields):
        raise TmuxError("unexpected display-message output")
    mode, cursor_x, cursor_y, width = (int(f) for f in fields)
    return Screen(
        mode != 0,
        cursor_x,
        cursor_y,
        width,
        tuple(row.rstrip() for row in body.split("\n")),
    )


def text_width(text: str) -> int:
    """Number of terminal columns: full-width characters take two."""
    total = 0
    for ch in text:
        if unicodedata.combining(ch):
            continue
        total += 2 if unicodedata.east_asian_width(ch) in ("W", "F") else 1
    return total


def _input_row(screen: Screen) -> Optional[str]:
    """The cursor row, only if it sits between two horizontal rules."""
    y = screen.cursor_y
    if y < 1 or y + 1 >= len(screen.rows):
        return None
    for rule in (screen.rows[y - 1], screen.rows[y + 1]):
        if not rule or set(rule) != {"─"}:
            return None
    return screen.rows[y]


def is_empty_prompt(screen: Screen) -> bool:
    return (
        not screen.in_mode
        and screen.cursor_x == _PROMPT_COLUMN
        and _input_row(screen) in _EMPTY_PROMPT_ROWS
    )


def is_prompt_holding(screen: Screen, text: str) -> bool:
    """True if the input holds exactly `text` with the cursor right after it."""
    return (
        not screen.in_mode
        and screen.cursor_x == _PROMPT_COLUMN + text_width(text)
        and _input_row(screen) == f"> {text}"
    )


# ============================================================================
# Adapter
# ============================================================================
class AgyTmuxDeliveryAdapter(DeliveryAdapter):
    """Wake an `agy` that was started with `wakebit launch agy` (Linux)."""

    def __init__(
        self,
        *,
        presence_dir: Optional[Path] = None,
        wake_locale: Optional[str] = None,
        output_locale: Optional[str] = None,
        respect_user_typing: bool = True,
    ) -> None:
        self.presence_dir = presence_dir or DEFAULT_PRESENCE_DIR
        self.wake_locale = wake_locale
        self.output_locale = output_locale
        # Accepted so callers can pass the same arguments as on Windows. The screen
        # check always runs; it cannot be turned off here.
        self.respect_user_typing = bool(respect_user_typing)
        self.last_wake_detail: Optional[dict[str, Any]] = None

    @property
    def capabilities(self) -> Capabilities:
        return {
            "surface_custom_json": False,
            "honor_sender_locale": False,
            "injected_input_trust_label": "USER_EXPLICIT",
        }

    @property
    def consumes_marker_on_wake(self) -> bool:
        """agy reads the marker itself later, so the watcher must keep it (R-M1)."""
        return False

    def _result(
        self, reason: str, identity: Optional[tuple[int, int]] = None, **extra: Any
    ) -> bool:
        detail: dict[str, Any] = {"reason": reason, "backend": "tmux"}
        if identity is not None:
            detail["pid"], detail["verified_start_time"] = identity
        detail.update(extra)
        self.last_wake_detail = detail
        return reason == "ok"

    def _same_process(self, identity: tuple[int, int]) -> bool:
        pid, start_time = identity
        return (
            _linux_proc.read_start_time(pid) == start_time
            and _linux_proc.read_exe_name(pid) in _linux_proc.DEFAULT_LINUX_IMAGES
        )

    def wake(self, target_id: str) -> bool:
        self.last_wake_detail = None
        if not isinstance(target_id, str) or not _UUID_RE.fullmatch(target_id):
            return self._result("invalid_conversation_id")

        lock_path = self.presence_dir / f"{target_id}.lock"
        identity, why = _linux_proc.find_lock_holder(lock_path)
        if identity is None:
            return self._result(why)
        pane, why = find_pane(identity[0])
        if pane is None:
            return self._result(why, identity)

        prompt = resolve_wake_prompt(
            wake_locale=self.wake_locale, output_locale=self.output_locale
        )
        try:
            screen = read_screen(pane)
            if screen.in_mode:
                return self._result("pane_in_mode", identity)
            if not is_empty_prompt(screen):
                return self._result("not_empty_prompt", identity)
            if screen.width < _PROMPT_COLUMN + text_width(prompt) + 1:
                return self._result("pane_too_narrow", identity)

            # Look at everything once more right before typing.
            if _linux_proc.find_lock_holder(lock_path)[0] != identity:
                return self._result("identity_changed", identity)
            screen = read_screen(pane)
            if screen.in_mode:
                return self._result("pane_in_mode", identity)
            if not is_empty_prompt(screen):
                return self._result("not_empty_prompt", identity)
        except TmuxError:
            return self._result("no_pane", identity)

        # From here on text may be in the input, so every failure cleans it up.
        try:
            _tmux(
                pane.socket, "send-keys", "-t", pane.pane_id, "-l", "--",
                _escape_tmux_arg(prompt),
            )
            why = self._wait_until_typed(pane, prompt, identity)
            if why == "ok":
                _tmux(pane.socket, "send-keys", "-t", pane.pane_id, "Enter")
                return self._result("ok", identity)
        except TmuxError:
            why = "no_pane"
        return self._result(why, identity, input_cleared=self._clear_input(pane))

    def _wait_until_typed(
        self, pane: Pane, prompt: str, identity: tuple[int, int]
    ) -> str:
        """`ok` once the input holds exactly the wake text, else the reason not to."""
        deadline = time.monotonic() + _TYPED_WAIT_SEC
        while True:
            screen = read_screen(pane)
            if screen.in_mode:
                return "pane_in_mode"
            if is_prompt_holding(screen, prompt):
                return "ok" if self._same_process(identity) else "identity_changed"
            if time.monotonic() >= deadline:
                return "not_empty_prompt"
            time.sleep(_POLL_SEC)

    def _clear_input(self, pane: Pane) -> bool:
        """Delete the wake text again (never presses Enter). True if the input is empty."""
        try:
            _tmux(pane.socket, "send-keys", "-t", pane.pane_id, "C-u")
            deadline = time.monotonic() + _TYPED_WAIT_SEC
            while time.monotonic() < deadline:
                if is_empty_prompt(read_screen(pane)):
                    return True
                time.sleep(_POLL_SEC)
        except TmuxError:
            pass
        return False


# ============================================================================
# Wait notice: is this agy version known to react?
# ============================================================================
def parse_agy_version(text: str) -> Optional[tuple[int, int, int]]:
    value = text.strip()
    if not _VERSION_RE.fullmatch(value):
        return None
    major, minor, patch = (int(part) for part in value.split("."))
    return (major, minor, patch)


def is_trusted_agy_version(version: Optional[tuple[int, int, int]]) -> bool:
    return (
        version is not None
        and version >= WAIT_NOTICE_MIN_AGY_VERSION
        and version not in WAIT_NOTICE_UNTRUSTED_AGY_VERSIONS
    )


def wait_notice_trusted(target_id: str, *, presence_dir: Optional[Path] = None) -> bool:
    """False only for an `agy` from `wakebit launch` whose version is not trusted.

    An `agy` started another way has no recorded version. Its notice is trusted,
    because waiting is the only way such an `agy` can be woken.
    """
    if not isinstance(target_id, str) or not _UUID_RE.fullmatch(target_id):
        return True
    lock_path = (presence_dir or DEFAULT_PRESENCE_DIR) / f"{target_id}.lock"
    identity, _ = _linux_proc.find_lock_holder(lock_path)
    if identity is None:
        return True
    pane, _ = find_pane(identity[0])
    if pane is None:
        return True
    return is_trusted_agy_version(parse_agy_version(pane.agy_version))


def has_unverified_agy_version() -> bool:
    """True if a running `wakebit launch` agy is newer than the last checked version."""
    if shutil.which("tmux") is None:
        return False
    try:
        deadline = time.monotonic() + _FIND_BUDGET_SEC
        for name in _sockets_to_search(deadline)[:_MAX_SOCKETS]:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                break
            try:
                out = _tmux(
                    name,
                    "list-panes",
                    "-a",
                    "-F",
                    "#{" + PANE_VERSION_OPTION + "}",
                    timeout=min(_TMUX_TIMEOUT_SEC, remaining),
                )
            except TmuxError:
                continue
            for line in out.splitlines():
                version = parse_agy_version(line)
                if version is not None and version > WAIT_NOTICE_LAST_VERIFIED_AGY_VERSION:
                    return True
    except (ValueError, TmuxError):
        pass
    return False


# ============================================================================
# wakebit launch agy
# ============================================================================
def _read_agy_version(agy_path: str) -> str:
    """Version text such as `1.6.7`, or an empty string if it cannot be read."""
    try:
        proc = subprocess.run(
            [agy_path, "--version"],
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
            timeout=_VERSION_TIMEOUT_SEC,
            check=False,
        )
    except (OSError, subprocess.SubprocessError):
        return ""
    text = proc.stdout.decode("utf-8", errors="replace").strip()
    return text if proc.returncode == 0 and parse_agy_version(text) else ""


def _launch_error(message: str) -> int:
    print(f"wakebit launch: {message}", file=sys.stderr)
    return 1


def launch_agy(agy_args: Sequence[str]) -> int:
    """Run `agy` in the foreground inside its own private tmux server.

    Closing the terminal window ends the session and `agy`, as usual. If anything
    fails before the window is attached, the session is removed again.
    """
    if not sys.platform.startswith("linux"):
        return _launch_error("only needed on Linux. Start agy as usual on this system.")
    if not (sys.stdin.isatty() and sys.stdout.isatty()):
        return _launch_error("run this from a terminal.")
    if shutil.which("tmux") is None:
        return _launch_error("tmux is not installed. Install tmux, then try again.")
    agy_path = shutil.which("agy")
    if agy_path is None:
        return _launch_error("agy was not found on PATH.")
    agy_path = os.path.abspath(agy_path)
    if "=" in agy_path:
        return _launch_error("the path of agy must not contain '='.")
    try:
        socket = socket_override() or f"wakebit-{secrets.token_hex(8)}"
    except ValueError as exc:
        return _launch_error(str(exc))

    version_text = _read_agy_version(agy_path)
    version = parse_agy_version(version_text)
    if version is not None and version > WAIT_NOTICE_LAST_VERIFIED_AGY_VERSION:
        checked = ".".join(str(n) for n in WAIT_NOTICE_LAST_VERIFIED_AGY_VERSION)
        print(
            f"wakebit launch: note: waiting for mail was last checked with agy {checked}; "
            f"this is agy {version_text}.",
            file=sys.stderr,
        )

    session = f"wakebit-{secrets.token_hex(4)}"
    size = shutil.get_terminal_size()
    # A terminal closed during setup must not leave an agy nobody can see. Stopping in
    # the middle of `new-session` could: tmux may create the session after our cleanup.
    # So a signal is only remembered during setup, and acted on right after it.
    pending: list[int] = []
    attaching = False

    def on_signal(signum: int, _frame: object) -> None:
        if attaching:
            raise SystemExit(128 + signum)
        pending.append(signum)

    previous = {
        sig: signal.signal(sig, on_signal)
        for sig in (signal.SIGHUP, signal.SIGTERM, signal.SIGINT)
    }
    try:
        try:
            pane_id = _tmux(
                socket,
                "-f", "/dev/null",
                "start-server", ";",
                "set-option", "-g", "default-terminal", "screen-256color", ";",
                "set-option", "-g", "-a", "terminal-overrides", ",*:Tc", ";",
                "set-option", "-s", "escape-time", "10", ";",
                "new-session", "-d", "-P", "-F", "#{pane_id}",
                "-s", session, "-x", str(size.columns), "-y", str(size.lines),
                "--",
                # tmux runs a single word through a shell. `env` avoids that and is
                # replaced by agy, so the first process of the pane is agy itself.
                "env", _escape_tmux_arg(agy_path),
                *(_escape_tmux_arg(a) for a in agy_args),
            ).strip()
            if not _PANE_ID_RE.fullmatch(pane_id):
                raise TmuxError("unexpected new-session output")
            _tmux(socket, "set-option", "-t", session, "status", "off")
            _tmux(socket, "set-option", "-t", session, "prefix", "None")
            if version_text:
                _tmux(socket, "set-option", "-p", "-t", pane_id, PANE_VERSION_OPTION, version_text)
            _tmux(socket, "set-option", "-p", "-t", pane_id, PANE_MARK_OPTION, "1")
        except TmuxError as exc:
            return _launch_error(f"could not start agy in tmux ({exc}).")

        # `destroy-unattached` must be set after attaching: tmux removes a session
        # that has it and no window at once.
        attaching = True
        if pending:
            raise SystemExit(128 + pending[0])
        try:
            code = subprocess.call(
                _tmux_argv(
                    socket,
                    "attach-session", "-t", session, ";",
                    "set-option", "-t", session, "destroy-unattached", "on",
                ),
                env=_child_env(),
            )
        except OSError as exc:
            return _launch_error(f"could not open the tmux window ({type(exc).__name__}).")
        return 0 if code == 0 else _launch_error("could not open the tmux window.")
    finally:
        # Closing a window can send the signal twice; do not stop halfway here.
        for sig in previous:
            signal.signal(sig, signal.SIG_IGN)
        try:
            _tmux(socket, "kill-session", "-t", session)
        except TmuxError:
            pass  # already gone, which is the normal case
        _remove_dead_socket(socket)
        for sig, handler in previous.items():
            signal.signal(sig, handler)
