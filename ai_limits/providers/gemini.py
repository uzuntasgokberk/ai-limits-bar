"""Gemini: Antigravity usage limits, from the Antigravity app or its `agy` CLI.

Primary source: the running Antigravity language server. It writes its local port and a CSRF token to
`~/.gemini/antigravity/daemon/hub_<port>.json` (mode 0600). This module only asks 127.0.0.1, with two read
requests; it never touches the Google account token, the server manages its own session (and fetches the
numbers from Google itself):
- `RetrieveUserQuotaSummary` (body `{}`, never `forceRefresh`): the quota groups of Antigravity's Usage screen,
  e.g. Gemini models and Claude/GPT models, each with a 5-hour and a weekly window. Shown as one row per window.
- `GetUserStatus`: the plan line; and, when the summary is missing, fails or has no usable value (an older
  Antigravity, an account without it), each model's `quotaInfo` as before: models sharing one pool are one line.
Each request has its own try, so a failed summary never costs the per-model rows.
When Antigravity is not running (or neither request gives rows), the `agy` CLI is asked next; without an answer
the last values are shown with a note.

Second source: Antigravity's CLI, `agy -p "/usage" --output-format json` (AGY_ARGS, a fixed argument list). agy
signs in to Google with its own session, so this works while the Antigravity app is closed, like Codex's
app-server. `/usage` is one of the read-only slash commands agy answers itself in print mode: no model turn, no
tokens; agy reloads the quota from Google for it. Its JSON `command.data` has the same groups and buckets as the
local summary (other field names), so the rows and labels are the same. Because an agy that did not know this
answer would send "/usage" to a model as a prompt, it is run only when `agy --version` is at least
AGY_MIN_VERSION, and the answer is used only when it is plainly the command's own (exit code 0, SUCCESS, command
`usage`, no turn, no tokens). AGY_OFF_FILE is written before each `/usage` run, as a pause, and deleted only
after such an answer: after a run that did not end that way (a timeout, an error, text that is not the answer,
the plugin stopped meanwhile) agy is not run for AGY_PAUSES (15 minutes, then 1 hour, 6 hours, then 24 hours at
a time). An answer that shows a model turn (turns, tokens, or a SUCCESS reply that is not the command's) turns
this source off until the agy binary changes. It runs with ENV, no input, an empty private working folder (agy
treats it as its workspace), plan mode, its sandbox, its own 8-second limit and its log sent to /dev/null.
`"agy": false` in the Gemini entry of config.json turns this source off.

No Google credential is read here: both sources sign in to Google on their own.
"""
import contextlib
import glob
import itertools
import math
import os
import re
import stat
import time
import unicodedata

from ai_limits.common import (NotConfigured, Unavailable, find_tool, loads, localhost_json, private_dir, provider_budget,
                              read_json, result, row, run, to_epoch, write_private_json)

ANTIGRAVITY_DIR = os.path.expanduser("~/.gemini/antigravity")
HUB = os.path.join(ANTIGRAVITY_DIR, "daemon", "hub_*.json")
STATUS_PATH = "/exa.language_server_pb.LanguageServerService/GetUserStatus"
SUMMARY_PATH = "/exa.language_server_pb.LanguageServerService/RetrieveUserQuotaSummary"
SUMMARY_TIMEOUT = 5  # seconds; with GetUserStatus's 8 this stays under the default 15-second provider timeout
META = {"ideName": "antigravity", "extensionName": "antigravity", "locale": "en"}
# Quota summary rows: label parts from stable ids, never from the server's display texts when the id is known.
GROUPS = {"gemini": "Gemini", "3p": "Claude GPT"}  # bucketId prefix (observed: gemini-5h, 3p-weekly ...)
WINDOWS = {"5h": "5-hour", "weekly": "Weekly"}  # bucket `window` (observed: "5h", "weekly")
WINDOW_ORDER = {"5h": 0, "weekly": 1}  # per group: 5-hour first, like Claude and Codex
LABEL_DROP = re.compile(r"[^A-Za-z0-9 ._-]+")  # what render.CHOICE_LABEL does not allow
KIND = re.compile(r"[a-z0-9][a-z0-9_-]{0,15}")  # a row's `group` / `window` (render.KIND)
# A real answer has 2 groups with 2 buckets each, but it is external text of up to 1 MB: only this much is looked at.
MAX_GROUPS = 12  # the first groups (render.normalize keeps 12 rows)
MAX_BUCKETS = 8  # the first buckets of each group
# The agy source (see the module docstring). Never --dangerously-skip-permissions, never a prompt of our own.
AGY_ARGS = ("-p", "/usage", "--output-format", "json", "--mode", "plan", "--sandbox", "--print-timeout", "8s",
            "--log-file", os.devnull)
AGY_MIN_VERSION = (1, 5, 18)  # the build seen answering `-p "/usage"` itself (Nov 2026); older ones are not run
AGY_VERSION = re.compile(r"(\d{1,4})\.(\d{1,4})\.(\d{1,6})")  # `agy --version` prints e.g. "1.5.18"
AGY_VERSION_TIMEOUT = 3  # seconds
AGY_TIMEOUT = 10  # seconds for the /usage run (it took about 3.5 s; agy stops itself after 8)
AGY_WORKSPACE = "agy-workspace"  # in the cache folder: the empty 0700 working folder of the agy run
AGY_OFF_FILE = "gemini-agy-off.json"  # in the cache folder: a pause, or off for good while the binary is unchanged
# Seconds agy is paused after 1, 2, 3, then 4 or more runs in a row without the command's own answer.
AGY_PAUSES = (15 * 60, 60 * 60, 6 * 3600, 24 * 3600)
AGY_USAGE_NODES = 1000  # values looked at inside an agy answer's `usage` for a token count
AGY_MAX_OUTPUT = 1_000_000  # characters
TEXT_MAX = 200  # the first characters of a displayName, bucketId, window or resetTime (labels take 30, KIND 16)
CSRF = re.compile(r"[A-Za-z0-9_.:-]{8,200}")


def _mtime(path):
    try:
        return os.stat(path).st_mtime
    except OSError:
        return 0.0  # removed since glob() listed it


def _read_hub_file(path):
    """Parsed hub file, or None unless it is a regular file owned by this user that others can't access.
    It is opened first and checked through its descriptor (no symlink is followed, a FIFO can't block)."""
    fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    with os.fdopen(fd, "rb") as f:
        st = os.fstat(f.fileno())
        if not stat.S_ISREG(st.st_mode) or st.st_uid != os.getuid() or st.st_mode & 0o077:
            return None
        return loads(f.read(65536))


def hub():
    """(port, csrf) of a running Antigravity server, or None. Files others could write or read are not trusted."""
    for path in sorted(glob.glob(HUB), key=_mtime, reverse=True):
        try:
            h = _read_hub_file(path)
            if not isinstance(h, dict):
                continue
            pid, port, csrf = h.get("pid"), h.get("httpPort"), h.get("csrfToken")
            if not (isinstance(pid, int) and isinstance(port, int) and isinstance(csrf, str) and CSRF.fullmatch(csrf)):
                continue
            os.kill(pid, 0)  # is the process alive?
            return port, csrf
        except (OSError, ValueError):
            continue
    return None


def _short(label):
    return str(label or "model").replace(" (Thinking)", "").replace("Gemini ", "")[:22]


def _post(port, csrf, path, body, timeout=8):
    return localhost_json(port, path, {"Connect-Protocol-Version": "1", "X-Codeium-Csrf-Token": csrf}, body,
                          timeout=timeout)


def _status(port, csrf, deadline=None):
    """GetUserStatus -> its `userStatus` ({} if missing). Raises when the request fails."""
    d = _post(port, csrf, STATUS_PATH, {"metadata": META}, timeout=_within(deadline, 8))
    return d.get("userStatus") if isinstance(d.get("userStatus"), dict) else {}


def _plan(status):
    tier = status.get("userTier") if isinstance(status.get("userTier"), dict) else {}
    if tier.get("name") or tier.get("id"):
        return [f"Plan: {str(tier.get('name') or tier.get('id'))[:40]}"]
    return []


def model_rows(status):
    """GetUserStatus's per-model rows (the shape before the quota summary): each model's `quotaInfo`, models sharing
    one pool (same fraction and reset time) as one line; plus the plan line."""
    models = (status.get("cascadeModelConfigData") or {}).get("clientModelConfigs") or []
    pools = {}
    for m in models if isinstance(models, list) else []:
        q = m.get("quotaInfo") if isinstance(m, dict) else None
        if not isinstance(q, dict) or q.get("remainingFraction") is None:
            continue
        key = (round(float(q["remainingFraction"]), 3), q.get("resetTime"))
        pools.setdefault(key, []).append(_short(m.get("label") or m.get("modelId")))
    rows, details = [], []
    for (left, resets), names in sorted(pools.items(), key=lambda x: x[0][0]):
        if len(names) == 1:
            label = names[0]
        elif len(pools) == 1:
            label = "All models"
        else:
            label = f"{len(names)} models"
        rows.append(row(label, percent=max(0.0, min(100.0, (1 - left) * 100)), resets=to_epoch(resets)))
        if len(names) > 1:
            details.append(f"{label} share one quota: " + ", ".join(names))
    return rows, details + _plan(status)


def _fraction(x):
    """remainingFraction as a finite number, or None (missing, text, bool, NaN)."""
    if isinstance(x, bool) or not isinstance(x, (int, float)) or not math.isfinite(x):
        return None
    return float(x)


def _cut(x):
    """The first TEXT_MAX characters of a text from the server; "" for anything else (a number, a list ...), so a
    huge value is never turned into text or read to its end."""
    return x[:TEXT_MAX] if isinstance(x, str) else ""


def _label_text(text, limit):
    """Text reduced to what render.CHOICE_LABEL allows: accents folded (é -> e), other characters replaced by a
    space, spaces collapsed, starting with a letter or digit, at most `limit` characters. Only the first TEXT_MAX
    characters are looked at; a value that is not text gives ""."""
    folded = unicodedata.normalize("NFKD", _cut(text)).encode("ascii", "ignore").decode("ascii")
    s = " ".join(LABEL_DROP.sub(" ", folded).split()).lstrip(" ._-")
    return s[:limit].rstrip()


def _window(bucket):
    """The bucket's window ("5h", "weekly" ...): its `window`, else the last part of its bucketId. Both are cut to
    TEXT_MAX characters first."""
    w = _cut(bucket.get("window"))
    if w:
        return w
    b = _cut(bucket.get("bucketId"))
    return b.rsplit("-", 1)[1] if "-" in b else ""


def _group_key(bucket, window):
    """bucketId without its window: "gemini-5h" -> "gemini", "3p-weekly" -> "3p"."""
    b = _cut(bucket.get("bucketId"))
    if window and b.endswith("-" + window):
        return b[:-len(window) - 1]
    return b.rsplit("-", 1)[0]


def _summary_label(group, key, window, index):
    """'Gemini 5-hour', 'Claude GPT Weekly'. Unknown ids: the group's own name without a trailing 'models' (else the
    id, else 'Group N') and the window id as it is. Always passes render.CHOICE_LABEL (30 characters)."""
    name = re.sub(r"(?i)\s*\bmodels?$", "", _label_text(group.get("displayName"), 60))
    name = GROUPS.get(key) or name or _label_text(key, 20).capitalize() or f"Group {index + 1}"
    when = WINDOWS.get(window) or _label_text(window, 12)
    when = when[:1].upper() + when[1:] if when else "Limit"
    return f"{name[:29 - len(when)].rstrip()} {when}"


def _unique(label, used):
    out, n = label, 2
    while out in used:
        out = f"{label[:28 - len(str(n))].rstrip()} {n}"
        n += 1
    used.add(out)
    return out


def _reset(x):
    """A bucket's resetTime as to_epoch gets it: a number as it is, the first characters of a text, else None."""
    return x if isinstance(x, (int, float)) else _cut(x) or None


def summary_rows(d):
    """RetrieveUserQuotaSummary -> (rows, details), or None when it is not that shape or has no usable value.
    Shape (observed Nov 2026): {response: {groups: [{displayName, description, buckets: [{bucketId, displayName,
    description, window, remainingFraction, resetTime?}]}], description}}. A window that has not started yet (no
    usage in it) came as the int 1 without resetTime; once used, as a float below 1 (e.g. 0.9894) with resetTime.
    An exhausted window (0) was not observed. A bucket without a numeric remainingFraction (e.g. only
    remainingAmount) or with `disabled` gets a detail line instead of a row: it is never shown as 0% used.
    Only the first MAX_GROUPS items of `groups`, the first MAX_BUCKETS buckets of each and the first TEXT_MAX
    characters of each text are looked at; the rest of the answer is ignored."""
    response = d.get("response") if isinstance(d, dict) else None
    groups = response.get("groups") if isinstance(response, dict) else None
    if not isinstance(groups, list):
        return None
    rows, details, used = [], [], set()
    for i, group in enumerate(groups[:MAX_GROUPS]):
        buckets = group.get("buckets") if isinstance(group, dict) else None
        buckets = (b for b in buckets if isinstance(b, dict)) if isinstance(buckets, list) else ()
        buckets = list(itertools.islice(buckets, MAX_BUCKETS))  # cut before sorting
        windows = [_window(b) for b in buckets]
        for window, bucket in sorted(zip(windows, buckets), key=lambda x: WINDOW_ORDER.get(x[0], 2)):
            key = _group_key(bucket, window)
            label = _summary_label(group, key, window, i)
            fraction = _fraction(bucket.get("remainingFraction"))
            if fraction is None or bucket.get("disabled") is True:
                details.append(f"{label}: no value reported")
                continue
            resets = to_epoch(_reset(bucket.get("resetTime")))
            if resets is not None and resets <= 0:
                resets = None  # agy sends 1970-01-01T00:00:00Z for a window that has not started
            rows.append(row(_unique(label, used), percent=max(0.0, min(100.0, (1 - fraction) * 100)), resets=resets,
                            window=window if KIND.fullmatch(window) else None,
                            group=key if KIND.fullmatch(key) else None))
    return (rows, details) if rows else None


def _within(deadline, seconds):
    """`seconds`, or less when the provider's deadline (time.monotonic) comes first; TimeoutError when it has come."""
    if deadline is None:
        return seconds
    left = deadline - time.monotonic()
    if left < 0.5:
        raise TimeoutError("no time left")
    return min(seconds, left)


def antigravity(port, csrf, deadline=None):
    """-> (rows, details). The quota summary's rows when it has any (GetUserStatus then adds only the plan line);
    otherwise GetUserStatus's per-model rows, exactly as before. Raises only when GetUserStatus is needed for the
    rows and fails, so read() can try agy. No request outlasts `deadline`."""
    try:
        summary = summary_rows(_post(port, csrf, SUMMARY_PATH, {}, timeout=_within(deadline, SUMMARY_TIMEOUT)))
    except Exception:
        summary = None  # older Antigravity, account without a summary, unreadable answer: per-model rows below
    if summary is None:
        return model_rows(_status(port, csrf, deadline))
    rows, details = summary
    try:
        details = details + _plan(_status(port, csrf, deadline))
    except Exception:
        pass  # the plan line is optional; the summary's rows stay
    return rows, details


def agy_summary(d):
    """`agy -p "/usage" --output-format json` -> the local quota summary's shape (for summary_rows), or None unless
    it is plainly the slash command's own answer: status SUCCESS, command `usage`, no turn and no tokens.
    Shape (observed Nov 2026, agy 1.5.18): {status, num_turns: 0, usage: {..._tokens: 0}, command: {name: "usage",
    data: {groups: [{name, description, buckets: [{id, name, description?, window, remaining_fraction,
    reset_time}]}]}}}; a window that has not started has remaining_fraction 1 and reset_time 1970-01-01T00:00:00Z.
    num_turns must be the number 0 (not False)."""
    if not isinstance(d, dict) or d.get("status") != "SUCCESS" or _agy_ran_a_turn(d):
        return None
    turns = d.get("num_turns")
    if not _number(turns) or turns != 0:
        return None
    command = d.get("command")
    if not isinstance(command, dict) or command.get("name") != "usage" or not isinstance(command.get("data"), dict):
        return None
    groups = command["data"].get("groups")
    out = []
    for g in groups[:MAX_GROUPS] if isinstance(groups, list) else ():
        if not isinstance(g, dict):
            continue
        buckets = g.get("buckets")
        out.append({"displayName": g.get("name"), "buckets": [
            {"bucketId": b.get("id"), "displayName": b.get("name"), "window": b.get("window"),
             "remainingFraction": b.get("remaining_fraction"), "resetTime": b.get("reset_time"),
             "disabled": b.get("disabled")}
            for b in (buckets[:MAX_BUCKETS] if isinstance(buckets, list) else ()) if isinstance(b, dict)]})
    return {"response": {"groups": out}}


def _number(x):
    """True for an int or float that is not a bool (a turn or token count)."""
    return isinstance(x, (int, float)) and not isinstance(x, bool)


def _agy_ran_a_turn(d):
    """True on positive evidence that agy sent "/usage" to a model: num_turns above 0, a number above 0 anywhere
    inside `usage` (nested dicts and lists included; at most AGY_USAGE_NODES values are looked at), or status
    SUCCESS with a reply that is not the `usage` command's. False for anything else, e.g. an error answer without
    turns or tokens."""
    if not isinstance(d, dict):
        return False
    turns = d.get("num_turns")
    if _number(turns) and turns > 0:
        return True
    todo, budget = [d.get("usage")], AGY_USAGE_NODES
    while todo:
        x = todo.pop()
        if _number(x) and x > 0:
            return True
        inner = x.values() if isinstance(x, dict) else x if isinstance(x, list) else ()
        inner = list(itertools.islice(inner, budget))  # never more than the budget is copied or looked at
        budget -= len(inner)
        todo.extend(inner)
    command = d.get("command")
    return d.get("status") == "SUCCESS" and not (isinstance(command, dict) and command.get("name") == "usage")


def _agy_identity(path):
    st = os.stat(path)
    return [st.st_ino, st.st_size, st.st_mtime_ns]


def _agy_workspace(cache):
    """The empty private working folder for the agy run (common.private_dir)."""
    return private_dir(cache, AGY_WORKSPACE)


def _agy_state(cache, identity):
    """-> (blocked, failures) from AGY_OFF_FILE for the agy binary `identity`. A file without `failures` (a model
    turn), a pause not yet over (abs(now - time) below AGY_PAUSES for its count, so a clock set back cannot make it
    longer) and a malformed file (`failures` not an int of at least 1, `time` not a finite number) block it. Only a
    pause that is over gives its count; a missing or unreadable file, one that is not a dict or one for another
    binary gives (False, 0)."""
    off = read_json(os.path.join(cache, AGY_OFF_FILE))
    if not isinstance(off, dict) or off.get("binary") != identity:
        return False, 0
    if "failures" not in off:
        return True, 0  # this agy once answered with a model turn
    failures, since = off["failures"], off.get("time")
    if (isinstance(failures, bool) or not isinstance(failures, int) or failures < 1 or not _number(since)
            or not math.isfinite(since)):
        return True, 0  # not a file this code wrote: off, to be safe
    return abs(time.time() - since) < AGY_PAUSES[min(failures, len(AGY_PAUSES)) - 1], failures


def _agy(settings, deadline):
    """-> (rows, details) from `agy -p "/usage"`, or None (turned off, no cache folder, agy missing or too old, off
    or paused by AGY_OFF_FILE, not enough time left, an answer that is not the command's own). Before the /usage run
    AGY_OFF_FILE gets a pause with one failure more; an answer showing a model turn replaces it with the permanent
    shape, and only the command's own answer (exit code 0, agy_summary) deletes it. Exceptions, a timeout included,
    reach the caller with the pause already written. See the module docstring for the safeguards."""
    cache = settings.get("cache_dir")
    if settings.get("agy") is False or not isinstance(cache, str) or not cache:
        return None
    path = find_tool("agy")
    if not path:
        return None
    identity = _agy_identity(path)
    blocked, failures = _agy_state(cache, identity)
    if blocked:
        return None  # a model turn once, a malformed file, or a pause not yet over
    if deadline - time.monotonic() < AGY_VERSION_TIMEOUT + AGY_TIMEOUT + 1:
        return None  # it would be stopped before its own 8-second limit
    code, out, _ = run([path, "--version"], AGY_VERSION_TIMEOUT)
    version = AGY_VERSION.fullmatch(out[:40].strip()) if code == 0 and isinstance(out, str) else None
    if not version or tuple(int(x) for x in version.groups()) < AGY_MIN_VERSION:
        return None
    left = deadline - time.monotonic()
    if left < AGY_TIMEOUT:
        return None
    workspace = _agy_workspace(cache)
    # Written first: if this run times out, fails, prints something else or the plugin is stopped, the pause stays.
    write_private_json(cache, AGY_OFF_FILE, {"binary": identity, "time": time.time(), "failures": failures + 1})
    code, out, _ = run([path, *AGY_ARGS], AGY_TIMEOUT, cwd=workspace)
    if not isinstance(out, str) or len(out) > AGY_MAX_OUTPUT:
        return None
    try:
        d = loads(out)
    except ValueError:
        return None
    if _agy_ran_a_turn(d):
        write_private_json(cache, AGY_OFF_FILE, {"binary": identity, "time": time.time()})
        return None
    summary = agy_summary(d) if code == 0 else None
    if summary is None:
        return None  # not the command's own answer: the pause stays
    with contextlib.suppress(OSError):
        os.remove(os.path.join(cache, AGY_OFF_FILE))
    return summary_rows(summary)


def read(settings):
    deadline = time.monotonic() + provider_budget(settings)
    server = hub()
    if server:
        try:
            rows, details = antigravity(*server, deadline=deadline)
        except Exception:
            rows = None  # the server did not answer usefully: try agy instead
        if rows:
            return result("GEMINI", rows=rows[:8], details=details + ["Source: Antigravity"])
    try:
        answer = _agy(settings, deadline)
    except Exception:
        answer = None  # agy failed, timed out or gave text that is not its JSON
    if answer:
        rows, details = answer
        return result("GEMINI", rows=rows[:8], details=details + ["Source: Antigravity CLI (agy)"])
    if server:
        raise Unavailable("Antigravity did not answer")
    if os.path.isdir(ANTIGRAVITY_DIR):
        raise Unavailable("Antigravity not running")
    raise NotConfigured("Antigravity is not set up")
