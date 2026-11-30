"""Claude (Pro/Max subscription): 5-hour, weekly and model-specific weekly limits (e.g. Weekly Fable).

Source: Claude Code itself, like Codex's app-server. A short-lived `claude` (CLAUDE_ARGS: print mode with
stream-json input and output, safe mode, no saved session) gets one control request, REQUEST: `get_usage` with
`skip_behaviors`, Claude Code's structured /usage data, which it describes as being for callers such as a usage
meter. Its input is closed once it answers (see usage for the times). Claude Code reads its own sign-in, renews it
when needed and asks Anthropic itself; this tool never sees a credential. The answer's `rate_limits` is the answer of
the endpoint behind Claude Code's /usage screen, with the fields parsed here (`limits`, `seven_day_breakdown`,
`weekly_scoped_shares` ...).

Safeguards: REQUEST is the only thing ever written to Claude Code, and no message is ever sent, so no model turn
can run and no tokens are used. Safe mode loads none of the user's own hooks, plugins, MCP servers or CLAUDE.md
(admin-managed settings and the hooks of managed plugins still apply). It runs with ENV, without stderr, in an empty
private folder in the cache folder (WORKSPACE), within the provider's time and with capped output. A Claude Code
that does not know the request answers with an error and the read fails.
"""
import json
import math
import os
import select
import time
from subprocess import DEVNULL, PIPE, TimeoutExpired

from ai_limits.common import (NotConfigured, find_tool, loads, private_dir, provider_budget, result, row, shape,
                              shape_key, start, stop, to_epoch)

CLAUDE_ARGS = ("-p", "--safe-mode", "--no-session-persistence", "--input-format", "stream-json",
               "--output-format", "stream-json", "--verbose")
REQUEST_ID = "ai-limits-bar-usage"
REQUEST = (json.dumps({"type": "control_request", "request_id": REQUEST_ID,
                       "request": {"subtype": "get_usage", "skip_behaviors": True}}) + "\n").encode()
TIMEOUT = 12  # seconds at most; Claude Code answered in 0.7 s, 1.5 s with its start and exit (Nov 2026)
EXIT_WAIT = 3  # seconds at most for Claude Code to exit by itself once its input is closed (see usage); then killed
EXIT_MARGIN = 0.2  # seconds kept at the end of the provider's time, so the read ends before main stops waiting
WORKSPACE = "claude-workspace"  # in the cache folder: the empty 0700 working folder of the claude run
MAX_LINE = 2_000_000   # one message from claude
MAX_TOTAL = 5_000_000  # everything claude may print during one exchange
KIND = {"session": "5-hour", "weekly_all": "Weekly"}
LEGACY = {"five_hour": "5-hour", "seven_day": "Weekly", "seven_day_opus": "Weekly Opus",
          "seven_day_sonnet": "Weekly Sonnet", "seven_day_fable": "Weekly Fable"}
# The row's machine-readable window (common.row): only the account's 5-hour and weekly limits, not model-specific ones.
WINDOW = {"session": "5h", "weekly_all": "weekly", "five_hour": "5h", "seven_day": "weekly"}
MAX_ITEMS = 12  # entries looked at in each list of the answer (rows of the older shape): render.normalize keeps 12
MAX_KIND = 40  # characters of an unknown kind or key that are made into a label


def _left(deadline):
    left = deadline - time.monotonic()
    if left <= 0:
        raise RuntimeError("claude did not answer in time")
    return left


def _answer(d):
    """The get_usage answer if `d` is the control response to REQUEST, else None; an error response raises."""
    if not isinstance(d, dict) or d.get("type") != "control_response":
        return None
    response = d.get("response")
    if not isinstance(response, dict) or response.get("request_id") != REQUEST_ID:
        return None
    if response.get("subtype") != "success" or not isinstance(response.get("response"), dict):
        raise RuntimeError("claude returned an error")
    return response["response"]


def exchange(read_fd, write_fd, deadline):
    """Write REQUEST, then read Claude Code's messages until its answer (other messages and non-JSON lines are
    skipped). One deadline and one byte budget for the whole exchange; the bytes are read with os.read() after
    select() into an own buffer, as in codex.Channel."""
    data = REQUEST
    while data:
        _, writable, _ = select.select([], [write_fd], [], _left(deadline))
        if writable:
            data = data[os.write(write_fd, data):]
    buffer, received = b"", 0
    while True:
        while b"\n" in buffer:
            line, buffer = buffer.split(b"\n", 1)
            if len(line) > MAX_LINE:
                raise RuntimeError("claude message too long")
            try:
                d = loads(line)
            except ValueError:
                continue
            answer = _answer(d)
            if answer is not None:
                return answer
        if len(buffer) > MAX_LINE:
            raise RuntimeError("claude message too long")
        readable, _, _ = select.select([read_fd], [], [], _left(deadline))
        if not readable:
            continue
        chunk = os.read(read_fd, 65536)
        if not chunk:
            raise RuntimeError("claude closed its output")
        received += len(chunk)
        if received > MAX_TOTAL:
            raise RuntimeError("claude printed too much")
        buffer += chunk


def usage(settings):
    """Claude Code's get_usage answer (a dict). NotConfigured without `claude`; RuntimeError without a cache folder
    (no working folder for it) and for anything but a timely answer. Its input is closed once it has answered or at
    the exchange's deadline (TIMEOUT, less if the provider's time is shorter); it then has up to EXIT_WAIT, within
    the provider's own time less EXIT_MARGIN (at least 0.1 s), to exit by itself, and is killed otherwise, with
    anything it started that is still in its process group (common.stop)."""
    claude = find_tool("claude")
    if not claude:
        raise NotConfigured("claude not installed")
    cache = settings.get("cache_dir")
    if not isinstance(cache, str):
        raise RuntimeError("no cache folder")
    cwd = private_dir(cache, WORKSPACE)
    began, budget = time.monotonic(), provider_budget(settings)
    deadline, provider_end = began + min(TIMEOUT, budget), began + budget
    p = start([claude, *CLAUDE_ARGS], stdin=PIPE, stdout=PIPE, stderr=DEVNULL, bufsize=0, cwd=cwd)
    try:
        return exchange(p.stdout.fileno(), p.stdin.fileno(), deadline)
    finally:
        try:
            p.stdin.close()  # end of input: Claude Code exits by itself
        except OSError:
            pass
        try:
            # After a timeout the exchange's deadline has passed, but the provider's time may still have seconds left.
            p.wait(timeout=max(0.1, min(EXIT_WAIT, provider_end - time.monotonic() - EXIT_MARGIN)))
        except TimeoutExpired:
            stop(p)  # with anything it started in its process group
        p.stdout.close()


def _number(x):
    """A finite float for an int or float that is not a bool; anything else (text, a list, NaN, an integer too large
    for a float) -> None."""
    if isinstance(x, bool) or not isinstance(x, (int, float)):
        return None
    try:
        x = float(x)
    except OverflowError:
        return None
    return x if math.isfinite(x) else None


def _model_name(limit):
    """The first non-empty text of the scope's model display_name, model id and surface, without "Claude " and cut
    to 20 characters; None without one."""
    scope = limit.get("scope") if isinstance(limit.get("scope"), dict) else {}
    model = scope.get("model") if isinstance(scope.get("model"), dict) else {}
    name = next((x for x in (model.get("display_name"), model.get("id"), scope.get("surface"))
                 if isinstance(x, str) and x), None)
    return name.replace("Claude ", "")[:20] if name else None


def rows_from_limits(limits):
    """Current shape (Nov 2026): limits = [{kind: session|weekly_all|weekly_scoped, percent, resets_at,
    scope: {model: {display_name}}}]. weekly_scoped is a model-specific weekly limit (e.g. Opus); it is only
    present for accounts that have one, so nothing is shown otherwise. Only the first MAX_ITEMS entries are looked
    at; one whose percent is not a number (see _number) is skipped, and a kind that is not text counts as none."""
    rows = []
    for limit in limits[:MAX_ITEMS] if isinstance(limits, list) else []:
        percent = _number(limit.get("percent")) if isinstance(limit, dict) else None
        if percent is None:
            continue
        kind = limit.get("kind") if isinstance(limit.get("kind"), str) else None
        if kind in KIND:
            label = KIND[kind]
        elif kind == "weekly_scoped":
            label = f"Weekly {_model_name(limit) or 'model'}"
        else:
            label = (kind or "Limit")[:MAX_KIND].replace("_", " ").capitalize()
        rows.append(row(label, percent=percent, resets=to_epoch(limit.get("resets_at")), window=WINDOW.get(kind)))
    return rows


def _legacy_rows(d):
    """Older shape: five_hour / seven_day / seven_day_<model> = {utilization, resets_at}. At most MAX_ITEMS rows; an
    entry whose key is not text or whose utilization is not a number (see _number) is skipped."""
    rows = []
    for key, value in d.items():
        percent = _number(value.get("utilization")) if isinstance(key, str) and isinstance(value, dict) else None
        if percent is None:
            continue
        label = LEGACY.get(key) or key[:MAX_KIND].replace("seven_day_", "Weekly ").replace("_", " ").capitalize()[:24]
        rows.append(row(label, percent=percent, resets=to_epoch(value.get("resets_at")), window=WINDOW.get(key)))
        if len(rows) == MAX_ITEMS:
            break
    order = {"5-hour": 0, "Weekly": 1}
    rows.sort(key=lambda x: order.get(x["label"], 2))
    return rows


def breakdown(data):
    """Where this week's usage came from: Claude Code, chats, Cowork, other (percent of the weekly limit). Only the
    first MAX_ITEMS items are looked at; one whose percent_of_limit is not a number (see _number) is skipped, and
    one without a display_name or key that is text is named "?"."""
    items = data.get("rows") if isinstance(data, dict) else None
    parts = []
    for x in items[:MAX_ITEMS] if isinstance(items, list) else []:
        percent = _number(x.get("percent_of_limit")) if isinstance(x, dict) else None
        if percent is not None:
            name = next((n for n in (x.get("display_name"), x.get("key")) if isinstance(n, str) and n), "?")
            parts.append(f"{name[:20]} {percent:g}%")
    return ["This week by surface (% of limit): " + ", ".join(parts)] if parts else []


def shares(items, limits):
    """A model-specific limit's share of the weekly limit (e.g. Opus: 40% of the weekly limit). Only the first
    MAX_ITEMS items are looked at; one whose allowance is not a number (see _number) is skipped, and a used share
    that is not a number shows as "?"."""
    out = []
    for s in items[:MAX_ITEMS] if isinstance(items, list) else []:
        allowance = _number(s.get("allowance_percent_of_weekly")) if isinstance(s, dict) else None
        if allowance is None:
            continue
        used = _number(s.get("used_percent_of_weekly"))
        used_text = "?" if used is None else f"{used:g}"
        i = s.get("limit_index")
        limit = limits[i] if isinstance(limits, list) and isinstance(i, int) and 0 <= i < len(limits) else {}
        name = _model_name(limit) if isinstance(limit, dict) else None
        out.append(f"{name or 'Model'} share: {allowance:g}% of the weekly limit, {used_text}% used")
    return out


def read(settings):
    d = usage(settings)
    if d.get("rate_limits_available") is False:
        raise NotConfigured("no subscription limits")  # an API key, Bedrock or Vertex: no plan limits to show
    limits = d.get("rate_limits")
    if not isinstance(limits, dict):
        raise RuntimeError("no rate limits in the answer")
    rows = rows_from_limits(limits.get("limits")) or _legacy_rows(limits)
    if not rows:
        raise RuntimeError("expected fields missing")
    details = breakdown(limits.get("seven_day_breakdown")) + shares(limits.get("weekly_scoped_shares"),
                                                                    limits.get("limits"))
    extra = limits.get("extra_usage")
    if isinstance(extra, dict) and extra.get("is_enabled"):
        details.append("Extra usage is on")
    r = result("CLAUDE", rows=rows, details=details)
    if settings.get("debug_shapes"):
        r["debug"] = [debug_line(k, v) for k, v in limits.items() if v is not None]
    return r


def debug_line(key, value):
    """One top-level field of the response for `debug_shapes`: field names and value types only."""
    return f"{shape_key(key)}={shape(value)}"[:900]
