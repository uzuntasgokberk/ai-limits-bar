"""Shared helpers: tool lookup, shell-free subprocesses, localhost JSON, time parsing, result shapes.

Security rules (also in SECURITY.md):
- No account credential is read: every provider is asked through its own tool, which keeps its own sign-in.
  The one secret handled is a local service's CSRF token, sent only in a header to 127.0.0.1.
- Subprocesses run without a shell, with fixed arguments and absolute paths.
- No request to the internet is sent from here; the only request is to 127.0.0.1, which never goes through a proxy
  (environment or macOS system settings), never follows a redirect and reads at most 1 MB.
- Error text never reaches the menu; only fixed messages defined in this code (see `Unavailable`).
"""
import contextlib
import json
import math
import os
import pwd
import re
import signal
import stat
import subprocess
import tempfile
import time
import urllib.error
import urllib.request
from datetime import datetime, timezone

# The home folder comes from the passwd database, never from $HOME (see ENV below).
_USER = pwd.getpwuid(os.getuid())
HOME = _USER.pw_dir
# SwiftBar may not have Homebrew on PATH; tools are looked up in known folders and run by absolute path.
SEARCH_DIRS = ["/opt/homebrew/bin", "/usr/local/bin", os.path.join(HOME, ".local", "bin"), "/usr/bin", "/bin"]
MAX_BODY = 1_000_000
# The limit newer Pythons have built in; Python 3.9 has none and converts a 1 MB integer in seconds.
MAX_INT_DIGITS = 4300


def clean_env():
    """The only environment this tool and its child tools (claude, codex, gh, az, agy, osascript) ever see. It is built
    from scratch and NEVER copied from os.environ: SwiftBar puts the query parameters of a
    `swiftbar://refreshplugin?...&KEY=value` link into the plugin's environment, so inherited variables
    (proxies, HOME, CODEX_HOME, certificate overrides ...) are attacker-controlled."""
    env = {"HOME": HOME, "USER": _USER.pw_name, "LOGNAME": _USER.pw_name,
           "PATH": ":".join(SEARCH_DIRS + ["/usr/sbin", "/sbin"]),
           "LANG": "en_US.UTF-8", "LC_ALL": "en_US.UTF-8"}
    try:
        tmp = os.confstr("CS_DARWIN_USER_TEMP_DIR")  # the per-user temporary folder on macOS
        if tmp and os.path.isdir(tmp):
            env["TMPDIR"] = tmp
    except (OSError, ValueError):
        pass
    return env


ENV = clean_env()


class NotConfigured(Exception):
    """The provider is not installed or not signed in on this Mac: its section is hidden."""


class SessionExpired(Exception):
    """The saved session is no longer valid; the user has to open the provider's own tool."""


class Unavailable(Exception):
    """Temporarily unreadable. The message comes ONLY from this code (no external data) and is shown
    next to the last cached values, e.g. 'Antigravity not running'."""


def write_private_json(folder, filename, data):
    """Atomic write of a 0600 JSON file into a 0700 folder; a symlinked folder is refused."""
    if os.path.islink(folder):
        raise OSError("cache folder is a symlink")
    os.makedirs(folder, mode=0o700, exist_ok=True)
    os.chmod(folder, 0o700, follow_symlinks=False)
    fd, tmp = tempfile.mkstemp(dir=folder, prefix=".tmp-", suffix=".json")  # 0600, O_EXCL
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            json.dump(data, f, ensure_ascii=False)
        os.replace(tmp, os.path.join(folder, filename))
    except Exception:
        with contextlib.suppress(OSError):
            os.remove(tmp)
        raise


def read_json(path):
    """Parsed JSON or None (missing, unreadable or not JSON)."""
    try:
        with open(path, encoding="utf-8") as f:
            return json.load(f)
    except (OSError, ValueError):
        return None


def find_tool(name):
    """Absolute path of a tool (Apple Silicon Homebrew, Intel Homebrew, ~/.local/bin, system), or None."""
    for folder in SEARCH_DIRS:
        path = os.path.join(folder, name)
        if os.path.isfile(path) and os.access(path, os.X_OK):
            return path
    return None


def start(argv, **kwargs):
    """Start a tool without a shell, with ENV, as the leader of a new process group (a new session), so that `stop`
    can end it together with what it started. `start_new_session`, not `process_group`: Python 3.9."""
    return subprocess.Popen(argv, env=ENV, start_new_session=True, **kwargs)


def stop(p, wait=5):
    """Kill a tool from `start` and every process still in its group (one that started its own session is not
    reached), then reap it. The group is signalled only while `p` is not reaped yet: until then its pid, which is
    the group's id, can't be reused, so the signal can't reach another process."""
    if p.returncode is None and p.pid > 1:
        try:
            os.killpg(p.pid, signal.SIGKILL)
        except OSError:  # the group is gone
            pass
    try:
        p.wait(timeout=wait)
    except subprocess.TimeoutExpired:
        pass


def run(argv, timeout, cwd=None):
    """Run a command without a shell, with ENV, no input (stdin is /dev/null) and, if given, `cwd` as its working
    folder; returns (exit code, stdout, stderr). On a timeout, or if anything stops the wait, the command and what
    it started in its process group are killed (see `stop`) and the exception goes on."""
    p = start(argv, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, cwd=cwd)
    try:
        out, err = p.communicate(timeout=timeout)
    except BaseException:
        stop(p)
        raise
    finally:
        p.stdout.close()
        p.stderr.close()
    return p.returncode, out, err


def private_dir(parent, name):
    """`parent/name`, the empty private working folder of a child tool. `parent` is created if needed and made 0700,
    as in write_private_json; the folder is created if needed and made 0700 every time. OSError when `parent` is a
    symlink, when the folder is not a real folder of this user's own, or when it is not empty (nothing in it is
    deleted)."""
    if os.path.islink(parent):
        raise OSError("parent folder is a symlink")
    os.makedirs(parent, mode=0o700, exist_ok=True)
    os.chmod(parent, 0o700, follow_symlinks=False)
    path = os.path.join(parent, name)
    os.makedirs(path, mode=0o700, exist_ok=True)
    st = os.lstat(path)
    if not stat.S_ISDIR(st.st_mode) or st.st_uid != os.getuid():
        raise OSError("working folder is not a private folder")
    os.chmod(path, 0o700, follow_symlinks=False)
    if os.listdir(path):
        raise OSError("working folder is not empty")
    return path


def provider_budget(settings, default=15):
    """Seconds one provider read may take: its timeout_seconds (1-120, `default` when missing or not a number, as
    in main) less half a second, so the read ends before main stops waiting for it."""
    t = settings.get("timeout_seconds")
    if isinstance(t, bool) or not isinstance(t, (int, float)) or not math.isfinite(t):
        t = default
    return min(max(float(t), 1.0), 120.0) - 0.5


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    """Redirects are not followed: urllib would copy the request's headers to the new URL."""

    def redirect_request(self, *args, **kwargs):
        return None


def local_opener():
    """Opener for 127.0.0.1: an empty ProxyHandler replaces the default one, which would send the request (and
    its CSRF header) to an http_proxy or a macOS system proxy, whose default bypass list lacks 127.0.0.1."""
    return urllib.request.build_opener(urllib.request.ProxyHandler({}), _NoRedirect)


_LOCAL_OPENER = local_opener()


def _bounded_int(text):
    """`parse_int` for an answer: an integer literal of more than MAX_INT_DIGITS digits is not converted."""
    if len(text) - text.startswith("-") > MAX_INT_DIGITS:
        raise ValueError("integer too long")
    return int(text)


def loads(text):
    """json.loads (str or bytes) for external text: an answer, another tool's output or file. Text that is not JSON,
    an integer of more than MAX_INT_DIGITS digits and nesting too deep for this Python all raise ValueError."""
    try:
        return json.loads(text, parse_int=_bounded_int)
    except RecursionError:
        raise ValueError("nested too deep") from None


def _read_json(request, timeout, opener):
    try:
        with opener.open(request, timeout=timeout) as response:
            body = response.read(MAX_BODY + 1)
    except urllib.error.HTTPError as e:
        code = e.code
        e.close()
        if code in (401, 403):
            raise SessionExpired(f"HTTP {code}") from None
        if code == 404:
            raise NotConfigured("HTTP 404") from None
        if 300 <= code < 400:
            raise RuntimeError("redirect refused") from None
        raise RuntimeError(f"HTTP {code}") from None
    except Exception:
        raise RuntimeError("request failed") from None
    if len(body) > MAX_BODY:
        raise RuntimeError("response too large")
    try:
        return loads(body)
    except ValueError:  # also an integer too long or nesting too deep (see loads)
        raise RuntimeError("response is not JSON") from None


def localhost_json(port, path, headers, body, timeout=8):
    """JSON POST to a service on this Mac only (127.0.0.1, never through a proxy), e.g. the Antigravity
    language server."""
    if not isinstance(port, int) or isinstance(port, bool) or not 1 <= port <= 65535 or not path.startswith("/"):
        raise ValueError("invalid local address")
    request = urllib.request.Request(f"http://127.0.0.1:{port}{path}", data=json.dumps(body).encode(),
                                     headers={"Content-Type": "application/json", **headers})
    return _read_json(request, timeout, _LOCAL_OPENER)


_FRACTION = re.compile(r"(\.\d{1,6})\d*")


def to_epoch(value):
    """ISO-8601 text or an epoch number (seconds or milliseconds) -> epoch seconds; unreadable, infinite, NaN or
    too large for a float -> None."""
    if value in (None, "", 0) or isinstance(value, bool):
        return None
    if isinstance(value, (int, float)):
        try:
            seconds = float(value / 1000 if value > 1e12 else value)
        except OverflowError:
            return None
        return seconds if math.isfinite(seconds) else None
    text = _FRACTION.sub(r"\1", str(value).strip().replace("Z", "+00:00"))
    try:
        dt = datetime.fromisoformat(text)
    except ValueError:
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.timestamp()


def result(title, status="ok", rows=None, details=None, note=None):
    """The dictionary every provider returns. It only carries numbers, times and short labels."""
    return {"title": title, "status": status, "rows": rows or [], "details": details or [],
            "note": note, "time": time.time()}


def row(label, percent=None, value=None, resets=None, window=None, group=None):
    """One menu line: a percentage bar and/or a value, and an optional reset time. `window` ("5h", "weekly") and
    `group` (e.g. Gemini's "gemini" / "3p") say which limit the row is, for code that must not parse the label;
    None where the provider doesn't say."""
    return {"label": label, "percent": percent, "value": value, "resets": resets, "window": window, "group": group}


def short_number(n):
    """1234567 -> '1.2M'."""
    for div, suffix in ((1e9, "B"), (1e6, "M"), (1e3, "K")):
        if n >= div:
            return f"{n / div:.1f}{suffix}"
    return str(int(n))


_FIELD_NAME = re.compile(r"[a-z][a-z0-9_]{0,39}")


def shape_key(key):
    """A dict key as it may appear in debug output: a plain field name, otherwise `<key>` (keys can be ids)."""
    return key if isinstance(key, str) and _FIELD_NAME.fullmatch(key) else "<key>"


def shape(value, depth=0, max_depth=4):
    """Structure of a JSON value with field names and value types only: dict -> keys (see `shape_key`),
    list -> first items, every other value (strings too: ids, slugs) -> its type name. Used only for optional
    debug output."""
    if isinstance(value, dict) and depth < max_depth:
        items = sorted((shape_key(k), shape(v, depth + 1)) for k, v in value.items())
        return "{" + ",".join(f"{k}={v}" for k, v in items) + "}"
    if isinstance(value, list) and depth < max_depth:
        return "[" + ";".join(shape(v, depth + 1) for v in value[:4]) + "]"
    return type(value).__name__
