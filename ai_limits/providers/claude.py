"""Claude (Pro/Max subscription): 5-hour, weekly and model-specific weekly limits (e.g. Weekly Fable).

Source: Claude Code itself, like Codex's app-server. A short-lived `claude` (CLAUDE_ARGS: print mode with
stream-json input and output, safe mode, no saved session) gets one control request, REQUEST: `get_usage` with
`skip_behaviors`, Claude Code's structured /usage data, which it describes as being for callers such as a usage
meter. It is stopped once it answers. Claude Code reads its own sign-in, renews it when needed and asks Anthropic
itself; this tool never sees a credential. The answer's `rate_limits` is the answer of the endpoint behind Claude
Code's /usage screen, with the fields parsed here (`limits`, `seven_day_breakdown`, `weekly_scoped_shares` ...).

Safeguards: REQUEST is the only thing ever written to Claude Code, and no message is ever sent, so no model turn
can run and no tokens are used. Safe mode loads none of the user's hooks, plugins, MCP servers or CLAUDE.md. It
runs with ENV, without stderr, in an empty private folder in the cache folder (WORKSPACE), within the provider's
time and with capped output. A Claude Code that does not know the request answers with an error and the read fails.
"""
import json
import os
import select
import time
from subprocess import DEVNULL, PIPE, Popen, TimeoutExpired

from ai_limits.common import (ENV, NotConfigured, find_tool, loads, private_dir, provider_budget, result, row, shape,
                              shape_key, to_epoch)

CLAUDE_ARGS = ("-p", "--safe-mode", "--no-session-persistence", "--input-format", "stream-json",
               "--output-format", "stream-json", "--verbose")
REQUEST_ID = "ai-limits-bar-usage"
REQUEST = (json.dumps({"type": "control_request", "request_id": REQUEST_ID,
                       "request": {"subtype": "get_usage", "skip_behaviors": True}}) + "\n").encode()
TIMEOUT = 12  # seconds at most; Claude Code answered in 0.7 s, 1.5 s with its start and exit (Nov 2026)
EXIT_WAIT = 3  # seconds for Claude Code to exit by itself once its input is closed; then it is killed
WORKSPACE = "claude-workspace"  # in the cache folder: the empty 0700 working folder of the claude run
MAX_LINE = 2_000_000   # one message from claude
MAX_TOTAL = 5_000_000  # everything claude may print during one exchange
KIND = {"session": "5-hour", "weekly_all": "Weekly"}
LEGACY = {"five_hour": "5-hour", "seven_day": "Weekly", "seven_day_opus": "Weekly Opus",
          "seven_day_sonnet": "Weekly Sonnet", "seven_day_fable": "Weekly Fable"}
# The row's machine-readable window (common.row): only the account's 5-hour and weekly limits, not model-specific ones.
WINDOW = {"session": "5h", "weekly_all": "weekly", "five_hour": "5h", "seven_day": "weekly"}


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
    (no working folder for it) and for anything but a timely answer."""
    claude = find_tool("claude")
    if not claude:
        raise NotConfigured("claude not installed")
    cache = settings.get("cache_dir")
    if not isinstance(cache, str):
        raise RuntimeError("no cache folder")
    cwd = private_dir(cache, WORKSPACE)
    deadline = time.monotonic() + min(TIMEOUT, provider_budget(settings))
    p = Popen([claude, *CLAUDE_ARGS], stdin=PIPE, stdout=PIPE, stderr=DEVNULL, bufsize=0, env=ENV, cwd=cwd)
    try:
        return exchange(p.stdout.fileno(), p.stdin.fileno(), deadline)
    finally:
        try:
            p.stdin.close()  # end of input: Claude Code exits by itself
        except OSError:
            pass
        try:
            p.wait(timeout=max(0.1, min(EXIT_WAIT, deadline - time.monotonic())))
        except TimeoutExpired:
            p.kill()
            p.wait(timeout=5)
        p.stdout.close()


def _model_name(limit):
    scope = limit.get("scope") if isinstance(limit.get("scope"), dict) else {}
    model = scope.get("model") if isinstance(scope.get("model"), dict) else {}
    name = model.get("display_name") or model.get("id") or scope.get("surface")
    return str(name).replace("Claude ", "")[:20] if name else None


def rows_from_limits(limits):
    """Current shape (Nov 2026): limits = [{kind: session|weekly_all|weekly_scoped, percent, resets_at,
    scope: {model: {display_name}}}]. weekly_scoped is a model-specific weekly limit (e.g. Opus); it is only
    present for accounts that have one, so nothing is shown otherwise."""
    rows = []
    for limit in limits if isinstance(limits, list) else []:
        if not isinstance(limit, dict) or limit.get("percent") is None:
            continue
        kind = limit.get("kind")
        if kind in KIND:
            label = KIND[kind]
        elif kind == "weekly_scoped":
            label = f"Weekly {_model_name(limit) or 'model'}"
        else:
            label = str(kind or "Limit").replace("_", " ").capitalize()
        rows.append(row(label, percent=float(limit["percent"]), resets=to_epoch(limit.get("resets_at")),
                        window=WINDOW.get(kind) if isinstance(kind, str) else None))
    return rows


def _legacy_rows(d):
    """Older shape: five_hour / seven_day / seven_day_<model> = {utilization, resets_at}."""
    rows = []
    for key, value in d.items():
        if isinstance(value, dict) and value.get("utilization") is not None:
            label = LEGACY.get(key) or key.replace("seven_day_", "Weekly ").replace("_", " ").capitalize()[:24]
            rows.append(row(label, percent=float(value["utilization"]), resets=to_epoch(value.get("resets_at")),
                            window=WINDOW.get(key)))
    order = {"5-hour": 0, "Weekly": 1}
    rows.sort(key=lambda x: order.get(x["label"], 2))
    return rows


def breakdown(data):
    """Where this week's usage came from: Claude Code, chats, Cowork, other (percent of the weekly limit)."""
    items = data.get("rows") if isinstance(data, dict) else None
    parts = []
    for x in items if isinstance(items, list) else []:
        if isinstance(x, dict) and x.get("percent_of_limit") is not None:
            parts.append(f"{str(x.get('display_name') or x.get('key') or '?')[:20]} {x['percent_of_limit']}%")
    return ["This week by surface (% of limit): " + ", ".join(parts)] if parts else []


def shares(items, limits):
    """A model-specific limit's share of the weekly limit (e.g. Opus: 40% of the weekly limit)."""
    out = []
    for s in items if isinstance(items, list) else []:
        if not isinstance(s, dict) or s.get("allowance_percent_of_weekly") is None:
            continue
        i = s.get("limit_index")
        limit = limits[i] if isinstance(limits, list) and isinstance(i, int) and 0 <= i < len(limits) else {}
        name = _model_name(limit) if isinstance(limit, dict) else None
        out.append(f"{name or 'Model'} share: {s['allowance_percent_of_weekly']}% of the weekly limit, "
                   f"{s.get('used_percent_of_weekly', '?')}% used")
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
