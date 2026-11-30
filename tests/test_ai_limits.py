"""Offline tests: rendering rules, safety of menu output, provider parsing and the plugin's failure paths.

Run: python3 -I tests/test_ai_limits.py   (add --gui for the tests that open the Providers… and prices windows)
No test may reach a real provider. Two structural guards enforce it: setUpModule replaces every way a provider
module reaches the outside (its subprocess, HTTP and tool-lookup functions, and the home-folder paths it reads) with
a guard, and load_main() replaces main.call with one, so a test that wants provider data installs its own fake; a
guard raises RealProviderRead, which no `except Exception` in the plugin can swallow. The windows' osascript call
(panel.run) and the menu bar strip's drawing (ring.run) are guarded the same way; only the opt-in --gui tests put the
real ones back. load_main() also makes main's menu_bar_strip return None, and the user's logo folder (ring.LOGO_DIR)
points into the empty guard folder. Every run of the plugin as a process goes through run_launcher(), which skips
all providers except those forced to fail, passes --no-image (no drawing) and refuses the window switches.
The default run opens no window and needs no Keychain, network or ~/Library/Caches; it runs on any macOS with
Python 3.9 or later (CI: GitHub's macOS runner, with the system Python and the latest Python). Time limits are
generous for slow machines but always shorter than the wrong behaviour they rule out.

Every run of the plugin or of main.main() here passes a temporary --config and --cache, and every enabled
provider is skipped, forced to fail or replaced: no test reads a real account. Network use is loopback only.
All sample values are made up.
"""
import contextlib
import fcntl
import http.server
import importlib.util
import inspect
import io
import json
import os
import pwd
import re
import select
import shlex
import shutil
import signal
import stat
import struct
import subprocess
import sys
import tempfile
import threading
import time
import tracemalloc
import unicodedata
import unittest
import urllib.request
import zlib
from datetime import datetime, timezone
from unittest import mock

sys.dont_write_bytecode = True  # keep __pycache__ out of the plugin folder
ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)

from ai_limits import common, panel, render, ring  # noqa: E402
from ai_limits.providers import NAMES, claude, codex, copilot, foundry, gemini  # noqa: E402

PLUGIN = os.path.join(ROOT, "plugin", "ai-limits.5m.sh")
# Folder permissions don't stop root, so the "read-only folder" checks only make sense for a normal user.
IS_ROOT = os.geteuid() == 0
NOW = 1_800_000_000.0
ALL = ",".join(NAMES)


class RealProviderRead(BaseException):
    """A test reached a real provider read. A BaseException, so the plugin's own `except Exception` (per provider in
    main, around the Antigravity call, in the Foundry history) cannot turn it into a quiet "Couldn't read"."""


def provider_guard(where):
    def guard(*args, **kwargs):
        raise RealProviderRead(f"{where} was called: a test reached a real provider read; install a fake first")
    return guard


# Every way a provider module reaches the outside, as bound in that module (tests that need one patch it themselves,
# and the guard is back when their patch ends). common's own functions stay real: the loopback tests use them.
GUARDED_CALLS = [(claude, "find_tool"), (claude, "start"), (codex, "find_tool"), (copilot, "run"),
                 (copilot, "find_tool"), (foundry, "run"), (foundry, "find_tool"),
                 (gemini, "localhost_json"), (gemini, "run"), (gemini, "find_tool"),  # gemini: agy
                 (panel, "run"),  # panel.run: a real window
                 (ring, "run")]  # ring.run: osascript drawing the menu bar strip
_GUARD_HOME = tempfile.TemporaryDirectory()


def setUpModule():
    """The suite-wide guard against real provider reads (see the module docstring). The home-folder paths the
    providers read without a tool (Antigravity's hub files and Codex session files) point into an empty temporary
    folder."""
    for module, name in GUARDED_CALLS:
        mock.patch.object(module, name, provider_guard(f"{module.__name__}.{name}")).start()
    empty = _GUARD_HOME.name
    for module, name, path in [(gemini, "ANTIGRAVITY_DIR", os.path.join(empty, "antigravity")),
                               (gemini, "HUB", os.path.join(empty, "antigravity", "daemon", "hub_*.json")),
                               (codex, "SESSIONS", os.path.join(empty, "sessions")),
                               (ring, "LOGO_DIR", os.path.join(empty, "logos"))]:
        mock.patch.object(module, name, path).start()


def tearDownModule():
    mock.patch.stopall()
    _GUARD_HOME.cleanup()


def run_launcher(args, *, config, cache, env=None, command=(PLUGIN,), allow_real_providers=False):
    """The only way tests start the plugin as a process. --skip is added LAST, so it wins over a --skip the test
    passed itself, and skips every provider except those the test forces to fail with --fail (main.call raises for
    them before any provider code runs). allow_real_providers=True is the explicit opt-out; no test uses it.
    --config and --cache must be inside the temporary folder. --choose and --prices are refused: in a process the
    window guard does not hold, so they would open a real window."""
    temp = os.path.realpath(tempfile.gettempdir())
    for path in (config, cache):
        assert os.path.realpath(path).startswith(temp + os.sep), f"not a temporary path: {path}"
    assert not {"--choose", "--prices"} & set(args), "a window switch: test it in-process with a fake window"
    argv = [*command, "--config", config, "--cache", cache, *args, "--no-image"]
    if not allow_real_providers:
        failing = set()
        for i, arg in enumerate(args):
            if arg == "--fail" and i + 1 < len(args):
                failing |= set(args[i + 1].split(","))
            elif arg.startswith("--fail="):
                failing |= set(arg.split("=", 1)[1].split(","))
        argv += ["--skip", ",".join(n for n in NAMES if n not in failing)]
    return subprocess.run(argv, capture_output=True, encoding="utf-8",
                          env=env if env is not None else dict(os.environ), timeout=30)


def res(title="X", rows=None, status="ok", **k):
    return {"title": title, "status": status, "rows": rows or [], "details": k.get("details", []),
            "note": k.get("note"), "time": NOW - 60}


def row(label, percent=None, value=None, resets=None):
    return {"label": label, "percent": percent, "value": value, "resets": resets}


def long_ints():
    """Integer literals common.loads refuses: one digit over common.MAX_INT_DIGITS, and 1 MB (Python 3.9 took over
    7 s to convert it)."""
    return ["7" * (common.MAX_INT_DIGITS + 1), "7" * common.MAX_BODY]


# ---- SwiftBar's menu parser, ported ------------------------------------------------------------------------

LINE_BREAKS = re.compile("[\n\x0b\x0c\r\x85\u2028\u2029]")


def menu_lines(text):
    """Lines as SwiftBar splits the output: U+000A-U+000D, U+0085, U+2028, U+2029."""
    return LINE_BREAKS.split(text)


def swiftbar_params(line):
    """Port of SwiftBar's parameter parser. The first `|` ends the title. Key: everything up to the next `=`,
    trimmed and lower-cased; spaces after `=` are skipped. Value: if it starts with `"` or `'`, everything up to
    the matching quote (a backslash escapes the next character, both are kept), otherwise everything up to the
    next space or tab. A later duplicate key overwrites an earlier one."""
    if "|" not in line:
        return {}
    text, params, i = line.split("|", 1)[1], {}, 0
    while True:
        while i < len(text) and text[i] in " \t":
            i += 1
        eq = text.find("=", i)
        if i >= len(text) or eq < 0:
            return params
        key, i = text[i:eq].strip().lower(), eq + 1
        while i < len(text) and text[i] in " \t":
            i += 1
        if i < len(text) and text[i] in "\"'":
            quote, start = text[i], i + 1
            i = start
            while i < len(text) and text[i] != quote:
                i += 2 if text[i] == "\\" else 1
            value, i = text[start:i], i + 1
        else:
            start = i
            while i < len(text) and text[i] not in " \t":
                i += 1
            value = text[start:i]
        params[key] = value


def params_of(line):
    return list(swiftbar_params(line))


def top_level(text):
    """Main-menu lines (no submenu items, no separators): where a provider's section would be."""
    return [x for x in menu_lines(text) if not x.startswith("--")]


def providers_line(text):
    """The "Providers…" line of a menu (exactly one)."""
    found = [x for x in menu_lines(text) if x.split(" | ")[0] == render.PROVIDERS_ITEM]
    assert len(found) == 1, found
    return found[0]


def is_submenu(line):
    """SwiftBar tests the `--` prefix per grapheme: a combining mark after the second dash merges with it."""
    return line.startswith("--") and not (len(line) > 2 and (unicodedata.category(line[2])[0] == "M"
                                                             or line[2] in render.JOINERS))


class SwiftBarParser(unittest.TestCase):
    def test_port_follows_the_rules(self):
        self.assertEqual(swiftbar_params('T | a=1 B="x y" c=\'p "q\' a=2'), {"a": "2", "b": "x y", "c": 'p "q'})
        self.assertEqual(swiftbar_params('T | k="a\\"b" z=1'), {"k": 'a\\"b', "z": "1"})
        self.assertEqual(swiftbar_params("no parameters"), {})
        self.assertEqual(menu_lines("a\u2028b\x85c\rd"), ["a", "b", "c", "d"])

    def test_port_skips_spaces_after_the_equals_sign(self):
        self.assertEqual(swiftbar_params('T | a= "x y" b=  z'), {"a": "x y", "b": "z"})

    def test_port_sees_the_old_settings_injection(self):
        # What the old code printed for a crafted path: the command is replaced. The tests below rely on this.
        old = 'Open settings | bash=/usr/bin/open param1="x" bash=/bin/sh param1=-c x="" terminal=false'
        self.assertEqual(swiftbar_params(old)["bash"], "/bin/sh")


# ---- render -----------------------------------------------------------------------------------------------

class Render(unittest.TestCase):
    def test_bar(self):
        self.assertEqual(render.bar(37), "████░░░░░░")
        self.assertEqual(render.bar(0), "░" * 10)
        self.assertEqual(render.bar(140), "█" * 10)

    def test_colour_thresholds(self):
        self.assertIsNone(render.color(74.9))
        self.assertEqual(render.color(75), render.ORANGE)
        self.assertEqual(render.color(90), render.RED)

    def test_reset_text_has_date_and_countdown(self):
        self.assertEqual(render.reset_text(NOW - 1, NOW), "↻ reset time passed (stale data)")
        day = r"(Mon|Tue|Wed|Thu|Fri|Sat|Sun) \w{3} \d{1,2} \d\d:\d\d"
        self.assertRegex(render.reset_text(NOW + 600, NOW), rf"^↻ {day} · in 10m$")
        self.assertRegex(render.reset_text(NOW + 3630, NOW), rf"^↻ {day} · in 1h 0m$")
        self.assertRegex(render.reset_text(NOW + 3 * 86400 + 120, NOW), rf"^↻ {day} · in 3d 0h$")

    def test_stale_percent_is_not_shown(self):
        text = render.menu([("codex", res("CODEX", [row("5-hour", 44.0, resets=NOW - 86400)]))], NOW)
        self.assertNotIn("44%", text)
        self.assertIn("reset time passed", text)
        self.assertTrue(text.startswith("–"))

    def test_title_shows_highest_percent(self):
        text = render.menu([("claude", res("CLAUDE", [row("5-hour", 33.0), row("Weekly", 94.0)])),
                            ("copilot", res("GITHUB COPILOT", [row("AI credits", 57.0)]))], NOW)
        first = text.splitlines()[0]
        self.assertTrue(first.startswith("94%"))
        self.assertIn(f"color={render.RED}", first)
        self.assertIn('tooltip="Highest: Claude Weekly 94% · Claude 94% · Copilot 57%"', first)

    def test_long_label_does_not_touch_bar(self):
        text = render.menu([("claude", res("CLAUDE", [row("5-hour", 81.0), row("Weekly Opus", 83.0)]))], NOW)
        long_line = next(x for x in text.splitlines() if x.startswith("Weekly Opus"))
        short_line = next(x for x in text.splitlines() if x.startswith("5-hour"))
        self.assertRegex(long_line, r"^Weekly Opus {2,}█")
        self.assertEqual(long_line.index("█"), short_line.index("█"))

    def test_value_without_budget_has_no_percent(self):
        text = render.menu([("foundry", res("FOUNDRY", [row("This month", value="$3.40")]))], NOW)
        self.assertIn("This month  $3.40", text)
        self.assertNotIn("%", text.split("\n", 1)[1])

    def test_foundry_says_how_many_models_have_no_price(self):
        rows = [row("Today", value="≥$3.00"), row("This month", value="≥$9.00"), row("All time", value="≥$9.50")]
        for count, text in ((1, "1 model has no price (see Details)"), (2, "2 models have no price (see Details)")):
            r = render.normalize(dict(res("MICROSOFT FOUNDRY", rows), unpriced=count))
            lines = top_level(render.menu([("foundry", r)], NOW))
            line = next(x for x in lines if x.split(" | ")[0] == text)
            self.assertLess(lines.index(next(x for x in lines if x.startswith("All time"))), lines.index(line))
            self.assertLess(lines.index(line), lines.index(next(x for x in lines if x.startswith("Details"))))
            self.assertEqual(swiftbar_params(line), {"size": "12", "color": render.ORANGE,
                                                     "href": render.LINKS["foundry"]})
        tooltip = swiftbar_params(render.menu([("foundry", r)], NOW).splitlines()[0])["tooltip"]
        self.assertEqual(tooltip, "Foundry ≥$3.00")  # the tooltip still reads the first row
        for count in (0, None, "2", True, -1, 2.5, float("nan"), 10**6):
            r = render.normalize(dict(res("MICROSOFT FOUNDRY", rows), unpriced=count))
            self.assertIn(r["unpriced"], (0, None), repr(count))
            self.assertNotIn("no price", render.menu([("foundry", r)], NOW), repr(count))
        other = render.normalize(dict(res("GITHUB COPILOT", [row("AI credits", 26.0)]), unpriced=3))
        self.assertNotIn("no price", render.menu([("copilot", other)], NOW))  # a Foundry line only

    def test_refresh_item_runs_no_command(self):
        lines = render.menu([], NOW, True, "/tmp/config.json").splitlines()
        line = next(x for x in lines if x.startswith("Refresh now"))
        self.assertEqual(params_of(line), ["refresh"])

    def test_headers_are_bold_fixed_names(self):
        text = render.menu([("copilot", res("ANYTHING FROM DATA", [row("AI credits", 26.0)])),
                            ("foundry", res("x | bash=/bin/sh", [row("Today", value="$7")]))], NOW)
        lines = text.splitlines()
        copilot_line = next(x for x in lines if x.startswith("GitHub Copilot"))
        self.assertIn("font=HelveticaNeue-Bold", copilot_line)
        self.assertNotIn("sfimage=", copilot_line)
        self.assertNotIn("color=", copilot_line)  # normal text colour, readable in light and dark mode
        self.assertTrue(any(x.startswith("Microsoft Foundry | ") for x in lines))
        self.assertNotIn("ANYTHING FROM DATA", text)  # the header never comes from provider data

    def test_no_providers(self):
        self.assertIn("No supported AI tool found", render.menu([], NOW))

    def test_injection_is_neutralised(self):
        bad = res("FOUNDRY | bash=/bin/sh", [row("a\n--INJ | bash=/bin/sh", value="1 | bash=/bin/sh param1=-c")],
                  details=["--hidden | href=file:///etc", "x\u2028--INJ | bash=/bin/sh"])
        lines = menu_lines(render.menu([("foundry", bad)], NOW, True, "/Users/demo/config.json"))
        for line in lines:
            params = swiftbar_params(line)
            if line.startswith("Open settings"):
                self.assertEqual(params["bash"], "/usr/bin/open")
                continue
            self.assertFalse({"bash", "shell", "param1", "terminal"} & set(params), line)
            self.assertIn(params.get("href"), (None, *render.LINKS.values()), line)
        self.assertFalse(any(x.startswith(("INJ", "-INJ", "--INJ")) for x in lines))  # no injected line
        self.assertEqual(sum(1 for x in lines if x.startswith("Open settings")), 1)

    def test_settings_path_cannot_inject(self):
        for bad in ('/tmp/x" bash=/bin/sh param1=-c param2="id" x="', "/tmp/a\nInjected | bash=/bin/sh",
                    '/tmp/a\\" bash=/bin/sh x="', "/tmp/a\\b", "/tmp/a\u2028b", "/tmp/a\rb", "/tmp/a\u200eb",
                    "config.json", "-n/x", "", None, 5):
            self.assertIsNone(render.param_path(bad), repr(bad))
            text = render.menu([], NOW, True, bad)
            self.assertNotIn("Open settings", text)
            self.assertFalse(any("bash" in swiftbar_params(x) for x in menu_lines(text)), repr(bad))

    def test_settings_path_with_space_and_apostrophe(self):
        path = "/Users/demo/My Folder/it's config.json"
        self.assertEqual(render.param_path(path), f'"{path}"')
        line = next(x for x in menu_lines(render.menu([], NOW, True, path)) if x.startswith("Open settings"))
        self.assertEqual(swiftbar_params(line), {"bash": "/usr/bin/open", "param1": path, "terminal": "false"})

    def test_config_error_line(self):
        lines = render.menu([], NOW, True, "/Users/demo/config.json", True).splitlines()
        warning = lines.index("config.json could not be read: using defaults"
                              f" | size=12 color={render.ORANGE}")
        self.assertTrue(lines[warning + 1].startswith("Open settings"))
        self.assertNotIn("could not be read", render.menu([], NOW, True, "/Users/demo/config.json"))

    def test_unicode_separators_removed(self):
        for c in ("\u2028", "\u2029", "\u0085", "\x0b", "\x0c", "\u200e", "\ud800"):
            self.assertNotIn(c, render.clean(f"a{c}---b{c}--c"))
        self.assertEqual(render.clean("a---b--c-d"), "a-b-c-d")
        self.assertNotIn("--", render.quoted("x --- y"))

    def test_leading_combining_marks_cannot_leave_the_submenu(self):
        self.assertEqual(render.clean("\u0301\u0301- -\u20ddx\u0301"), "x\u0301")
        for mark in ("\u0301", "\u20dd", "\u0903", "\U0001F3FB", "\uff9e"):
            details = [f"{mark}x", f"-{mark}y", f" {mark}{mark}-z", f"{mark}--|w"]
            text = render.menu([("claude", res("CLAUDE", [row("5-hour", 12.0)], details=details))], NOW)
            subs = [x for x in menu_lines(text) if x.startswith("--") and x != "---"]
            self.assertEqual(len(subs), len(details) + 1)  # + "Last read"
            self.assertTrue(all(is_submenu(x) for x in subs), subs)

    def test_normalize_repairs_broken_data(self):
        broken = {"title": 5, "status": "bad", "rows": [
            {"label": "a", "percent": float("nan"), "resets": "2031-02-11T00:00:00Z"},
            {"label": "b", "percent": 1e309, "resets": 1e20}, 7, "x"], "details": "text", "time": -5}
        n = render.normalize(broken)
        self.assertEqual(n["status"], "unknown")
        self.assertEqual(len(n["rows"]), 2)
        self.assertTrue(all(x["percent"] is None and x["resets"] is None for x in n["rows"]))
        self.assertEqual(n["details"], [])
        self.assertIsNone(n["time"])
        self.assertIsNone(render.normalize([1]))
        self.assertEqual(render.normalize({"rows": [{"resets": 1_900_000_000_000}]})["rows"][0]["resets"], 1.9e9)

    def test_broken_section_does_not_break_menu(self):
        bad = {"title": "X", "status": "ok", "rows": [{"label": "a", "percent": float("nan")}], "details": []}
        text = render.menu([("claude", bad), ("copilot", res("GITHUB COPILOT", [row("AI credits", 26.0)]))], NOW)
        self.assertIn("Claude · could not be displayed", text)
        self.assertIn("AI credits", text)


class ProvidersMenu(unittest.TestCase):
    LAUNCHER = "/Users/demo/ai-limits-bar/plugin/ai-limits.5m.sh"
    STATE = [("claude", True), ("codex", True), ("gemini", False), ("copilot", True), ("foundry", False)]

    def menu(self, providers=None, launcher=LAUNCHER, toggle_config=None):
        return render.menu([], NOW, True, "/Users/demo/config.json", False,
                           self.STATE if providers is None else providers, launcher, toggle_config)

    def test_item_opens_the_panel_through_the_launcher(self):
        text = self.menu()
        lines = menu_lines(text)
        line = providers_line(text)
        self.assertLess(lines.index("Refresh now | refresh=true"), lines.index(line))
        self.assertLess(lines.index(line), next(i for i, x in enumerate(lines) if x.startswith("Open settings")))
        self.assertEqual(swiftbar_params(line), {"bash": self.LAUNCHER, "param1": "--choose", "terminal": "false",
                                                 "refresh": "true"})
        submenus = [x for x in lines if x.startswith("--") and x != "---"]
        self.assertEqual([x.split(" | ")[0] for x in submenus], ["--Highest of all"])  # only the menu bar chooser
        for name in render.HEADERS.values():
            self.assertNotIn(name, text)  # the provider list lives in the panel

    def test_item_carries_a_custom_config(self):
        path = "/Users/demo/My Folder/it's (a) $test.json"  # arguments are quoted safely by SwiftBar
        params = swiftbar_params(providers_line(self.menu(toggle_config=path)))
        self.assertEqual((params["bash"], params["param1"], params["param2"], params["param3"]),
                         (self.LAUNCHER, "--choose", "--config", path))

    def test_refused_paths_leave_the_item_without_action(self):
        launchers = ['/x/a" bash=/bin/sh x="', "/x/a\nInjected | bash=/bin/sh", "/x/a\\b", "plugin/x.sh", None]
        launchers += [f"/Users/demo/ai{c}limits/plugin/ai-limits.5m.sh" for c in "'$`;&|<>"]
        launchers += [f"/Users/demo/my ai{c}x/ai-limits.5m.sh" for c in "'$`;&|<>"]
        cases = [(x, None) for x in launchers] + [(self.LAUNCHER, '/tmp/c" bash=/bin/sh x="'),
                                                 (self.LAUNCHER, "/tmp/a\nb")]
        for launcher, config in cases:
            text = self.menu(launcher=launcher, toggle_config=config)
            self.assertEqual(providers_line(text), render.PROVIDERS_ITEM, (launcher, config))
            self.assertFalse(any("bash=/bin/sh" in x for x in menu_lines(text)))
        for c in "'$`;&|<>":
            path = f"/Users/demo/ai{c}limits/plugin/ai-limits.5m.sh"
            self.assertIsNone(render.command_path(path))
            self.assertIsNotNone(render.param_path(path))  # only the command is stricter

    def test_spaces_parentheses_and_letters_are_fine(self):
        launcher = "/Users/demo/My Tools (2031)/Çalışma ai-limits/plugin/ai-limits.5m.sh"
        self.assertEqual(render.command_path(launcher), f'"{launcher}"')
        self.assertEqual(swiftbar_params(providers_line(self.menu(launcher=launcher)))["bash"], launcher)

    def test_all_off_text(self):
        off = self.menu([(k, False) for k in NAMES])
        self.assertIn(f"All providers are off: turn one on under Providers… | size=12 color={render.GREY}", off)
        self.assertNotIn("No supported AI tool found", off)
        some_on = self.menu([(k, k == "codex") for k in NAMES])
        self.assertIn("No supported AI tool found on this Mac", some_on)
        self.assertNotIn("All providers are off", some_on)
        self.assertNotIn(render.PROVIDERS_ITEM, render.menu([], NOW, True, "/Users/demo/config.json"))  # no data


class MenuBarChoice(unittest.TestCase):
    """Which limit the menu bar number shows: "highest" (default) or one pinned provider row."""

    LAUNCHER = "/Users/demo/ai-limits-bar/plugin/ai-limits.5m.sh"
    STATE = [(n, True) for n in NAMES]
    FUTURE = NOW + 3600

    def results(self, claude=None, codex=None):
        claude = [row("5-hour", 31.0, resets=self.FUTURE), row("Weekly", 57.0, resets=self.FUTURE),
                  row("Weekly Opus", 44.0, resets=self.FUTURE)] if claude is None else claude
        if codex is None:
            codex = [row("5-hour", 12.0, resets=self.FUTURE), row("Weekly", 62.0, resets=self.FUTURE)]
        return [("claude", res("CLAUDE", claude)), ("codex", res("CODEX", codex))]

    def menu(self, menu_bar=None, results=None, launcher=LAUNCHER, toggle_config=None, config_error=False):
        return render.menu(self.results() if results is None else results, NOW, True, "/Users/demo/config.json",
                           config_error, self.STATE, launcher, toggle_config, menu_bar)

    @staticmethod
    def title(text):
        first = menu_lines(text)[0]
        return first.split(" | ")[0], swiftbar_params(first)

    @staticmethod
    def chooser(text):
        lines = menu_lines(text)
        start = end = lines.index(render.CHOOSER_ITEM) + 1
        while end < len(lines) and lines[end].startswith("--") and lines[end] != "---":
            end += 1
        return lines[start:end]

    def action(self, value, checked=False, config=None):
        params = {"bash": self.LAUNCHER, "param1": "--show", "param2": value, "terminal": "false", "refresh": "true"}
        if config:
            params.update(param3="--config", param4=config)
        if checked:
            params["checked"] = "true"
        return params

    def assert_no_action(self, line):
        params = swiftbar_params(line)
        self.assertFalse([k for k in params if k.startswith("param") or k in ("bash", "shell", "refresh", "href")],
                         line)

    def test_highest_is_the_default_and_says_what_it_is(self):
        for menu_bar in (None, "highest"):
            text = self.menu(menu_bar)
            title, params = self.title(text)
            self.assertEqual(title, "62%")
            self.assertEqual(params, {"sfimage": render.icon(62.0),
                                      "tooltip": "Highest: Codex Weekly 62% · Claude 57% · Codex 62%"})
            entries = self.chooser(text)
            self.assertEqual([x.split(" | ")[0] for x in entries],
                             ["--Highest of all", "--Claude · 5-hour", "--Claude · Weekly", "--Claude · Weekly Opus",
                              "--Codex · 5-hour", "--Codex · Weekly"])
            self.assertEqual(swiftbar_params(entries[0]), self.action("highest", checked=True))
            self.assertEqual(swiftbar_params(entries[1]), self.action("claude:5-hour"))
            self.assertEqual(swiftbar_params(entries[3]), self.action("claude:Weekly Opus"))
            self.assertEqual(swiftbar_params(entries[5]), self.action("codex:Weekly"))

    def test_chooser_sits_next_to_providers(self):
        lines = menu_lines(self.menu())
        providers = lines.index(providers_line(self.menu()))
        self.assertEqual(lines[providers + 1], render.CHOOSER_ITEM)
        self.assertEqual(swiftbar_params(render.CHOOSER_ITEM), {})  # the submenu header does nothing
        self.assertTrue(lines[providers + 8].startswith("Open settings"))
        self.assertNotIn(render.CHOOSER_ITEM, render.menu(self.results(), NOW, True, "/Users/demo/config.json"))

    def test_pinned_row_drives_title_icon_colour_and_tooltip(self):
        text = self.menu({"provider": "claude", "limit": "5-hour"})
        title, params = self.title(text)
        self.assertEqual(title, "31%")  # not the highest (62%)
        self.assertEqual(params, {"sfimage": render.icon(31.0),
                                  "tooltip": "Showing Claude 5-hour 31% · Claude 57% · Codex 62%"})
        entries = self.chooser(text)
        self.assertEqual(swiftbar_params(entries[0]), self.action("highest"))
        self.assertEqual(swiftbar_params(entries[1]), self.action("claude:5-hour", checked=True))
        self.assertEqual(sum("checked" in swiftbar_params(x) for x in entries), 1)
        hot = self.results(codex=[row("Weekly", 95.0, resets=self.FUTURE)])
        self.assertEqual(self.title(self.menu(None, hot))[1].get("color"), render.RED)  # highest: red
        pinned = self.title(self.menu({"provider": "claude", "limit": "5-hour"}, hot))
        self.assertEqual(pinned[0], "31%")
        self.assertNotIn("color", pinned[1])  # the colour follows the shown limit, not the 95% one
        for percent, colour in ((92.0, render.RED), (80.0, render.ORANGE)):
            mine = self.results(claude=[row("5-hour", percent, resets=self.FUTURE)])
            self.assertEqual(self.title(self.menu({"provider": "claude", "limit": "5-hour"}, mine))[1]["color"], colour)
        spaced = self.menu({"provider": "claude", "limit": "Weekly Opus"})
        self.assertEqual(self.title(spaced)[0], "44%")
        self.assertEqual(swiftbar_params(self.chooser(spaced)[3]), self.action("claude:Weekly Opus", checked=True))

    def test_first_matching_row_wins_and_each_row_is_listed_once(self):
        twice = self.results(claude=[row("5-hour", value="n/a"), row("5-hour", 31.0, resets=self.FUTURE),
                                     row("5-hour", 50.0, resets=self.FUTURE)])
        text = self.menu({"provider": "claude", "limit": "5-hour"}, twice)
        self.assertEqual(self.title(text)[0], "31%")  # rows without a percentage don't count
        self.assertEqual([x.split(" | ")[0] for x in self.chooser(text)].count("--Claude · 5-hour"), 1)

    def test_pinned_but_unavailable_shows_a_dash(self):
        pin = {"provider": "claude", "limit": "5-hour"}
        cases = {
            "provider off, hidden or not set up": [("codex", res("CODEX", [row("Weekly", 62.0, resets=self.FUTURE)]))],
            "row gone": self.results(claude=[row("Weekly", 57.0, resets=self.FUTURE)]),
            "no percentage": self.results(claude=[row("5-hour", value="unlimited")]),
            "reset time passed": self.results(claude=[row("5-hour", 31.0, resets=NOW - 60)]),
            "nothing at all": [],
        }
        for cause, results in cases.items():
            text = self.menu(pin, results)
            title, params = self.title(text)
            self.assertEqual(title, "–", cause)  # never the highest in its place
            self.assertEqual(params["sfimage"], render.icon(None), cause)
            self.assertNotIn("color", params, cause)
            self.assertTrue(params["tooltip"].startswith("Claude 5-hour not available"), (cause, params["tooltip"]))
            entries = self.chooser(text)
            checked = [x for x in entries if "checked" in swiftbar_params(x)]
            self.assertEqual(len(checked), 1, cause)
            if cause == "reset time passed":  # the row is still listed: its own entry is the checked one
                self.assertEqual(swiftbar_params(checked[0]), self.action("claude:5-hour", checked=True))
            else:
                self.assertEqual(checked[0], "--Claude · 5-hour (not available) | checked=true", cause)
                self.assert_no_action(checked[0])
        self.assertEqual(self.title(self.menu(pin, []))[1]["tooltip"], "Claude 5-hour not available")

    def test_invalid_values_mean_highest(self):
        for value in (5, [], {}, "lowest", "", None, True, {"provider": "evil", "limit": "5-hour"},
                      {"provider": "claude"}, {"provider": "claude", "limit": 5}, {"provider": "claude", "limit": ""},
                      {"provider": "claude", "limit": "x" * 31}, {"provider": "claude", "limit": "a\nb"},
                      {"provider": "claude", "limit": "a\u200eb"}, {"provider": ["claude"], "limit": "5-hour"},
                      {"provider": "Claude", "limit": "5-hour"}):
            text = self.menu(value)
            title, params = self.title(text)
            self.assertEqual(title, "62%", value)
            self.assertTrue(params["tooltip"].startswith("Highest: Codex Weekly 62%"), value)
            entries = self.chooser(text)
            self.assertEqual(swiftbar_params(entries[0]), self.action("highest", checked=True), value)
            self.assertFalse(any("(not available)" in x for x in entries), value)

    def test_hand_pinned_label_outside_the_allow_list_matches_but_is_not_clickable(self):
        results = [("gemini", res("GEMINI", [row("Demo (High)", 47.0, resets=self.FUTURE)]))]
        text = self.menu({"provider": "gemini", "limit": "Demo (High)"}, results)
        self.assertEqual(self.title(text)[0], "47%")
        entry = self.chooser(text)[1]
        self.assertTrue(entry.startswith("--Gemini · Demo (High) | checked=true"))
        self.assert_no_action(entry)

    def test_hostile_labels_add_no_action_and_no_line(self):
        labels = ["a|b", "a'b", 'a"b', "a\\b", "a\nb", "a\u2028b", "-lead", "x bash=/bin/sh", "x param1=-c",
                  "x refresh=true", "a:b", "Demo (High)", "x$(touch y)", "a\tb", "é-umlaut", "x" * 31]
        for label in labels:
            results = self.results(claude=[row(label, 99.0, resets=self.FUTURE),
                                           row("5-hour", 31.0, resets=self.FUTURE)])
            for menu_bar in (None, {"provider": "claude", "limit": label}):
                text = self.menu(menu_bar, results)
                lines = menu_lines(text)
                self.assertLessEqual(set(swiftbar_params(lines[0])), {"sfimage", "color", "tooltip"}, (label, lines[0]))
                for line in lines:
                    params = swiftbar_params(line)
                    if "bash" in params:
                        self.assertIn(params["bash"], (self.LAUNCHER, "/usr/bin/open"), line)
                    self.assertNotIn("/bin/sh", params.get("bash", ""), line)
                entries = self.chooser(text)
                self.assertEqual(len(entries), 1 + 2 + 2, (label, entries))  # highest + 2 Claude + 2 Codex rows
                self.assert_no_action(entries[1])
                self.assertEqual(swiftbar_params(entries[2])["param2"], "claude:5-hour")  # the next item is intact

    def test_refused_paths_or_unreadable_config_leave_entries_without_action(self):
        launchers = ['/x/a" bash=/bin/sh x="', "/x/a\nb", "plugin/x.sh", None, "/Users/demo/ai;limits/x.sh",
                     "/Users/demo/my ai$x/x.sh"]
        cases = [dict(launcher=x) for x in launchers] + [dict(toggle_config='/tmp/c" bash=/bin/sh x="'),
                                                         dict(config_error=True)]
        for case in cases:
            entries = self.chooser(self.menu(**case))
            self.assertEqual(len(entries), 6, case)
            for line in entries:
                self.assert_no_action(line)
            self.assertIn("checked", swiftbar_params(entries[0]), case)  # the current choice is still shown
        launcher = "/Users/demo/My Tools (2031)/Çalışma ai-limits/plugin/ai-limits.5m.sh"
        self.assertEqual(swiftbar_params(self.chooser(self.menu(launcher=launcher))[1])["bash"], launcher)
        config = "/Users/demo/My Folder/it's (a) $test.json"
        entries = self.chooser(self.menu(toggle_config=config))
        self.assertEqual(swiftbar_params(entries[0]), self.action("highest", checked=True, config=config))
        self.assertEqual(swiftbar_params(entries[1]), self.action("claude:5-hour", config=config))

    def test_choice_param_and_allow_list(self):
        self.assertEqual(render.choice_param("claude", "Weekly Opus 4.5"), '"claude:Weekly Opus 4.5"')
        for label in ("5-hour", "Weekly", "All models", "2 models", "AI credits", "This month", "2.5-pro input",
                      "Weekly claude-opus_4", "x" * 30):
            self.assertIsNotNone(render.choice_param("claude", label), label)
        for label in ("", "x" * 31, " lead", "-lead", ".lead", "a:b", "a'b", 'a"b', "a\\b", "a|b", "a$b", "a(b)",
                      "a\nb", "a\tb", "é", "a\u200eb", 5, None):
            self.assertIsNone(render.choice_param("claude", label), repr(label))
        self.assertIsNone(render.choice_param("evil", "5-hour"))


class PricesMenu(unittest.TestCase):
    """The "Foundry prices…" item and the clickable "no price" line in the Foundry section."""

    LAUNCHER = "/Users/demo/ai-limits-bar/plugin/ai-limits.5m.sh"
    STATE = [(n, True) for n in NAMES]

    @staticmethod
    def foundry(unpriced=2):
        return render.normalize(dict(res("MICROSOFT FOUNDRY", [row("Today", value="≥$3.00")]), unpriced=unpriced))

    def menu(self, results=None, launcher=LAUNCHER, toggle_config=None, config_error=False, providers=STATE):
        results = [("foundry", self.foundry())] if results is None else results
        return render.menu(results, NOW, True, "/Users/demo/config.json", config_error, providers, launcher,
                           toggle_config)

    def action(self, config=None):
        params = {"bash": self.LAUNCHER, "param1": "--prices", "terminal": "false", "refresh": "true"}
        if config:
            params.update(param2="--config", param3=config)
        return params

    @staticmethod
    def find(text, title):
        found = [x for x in menu_lines(text) if x.split(" | ")[0] == title]
        assert len(found) == 1, (title, found)
        return found[0]

    def test_item_opens_the_window_through_the_launcher(self):
        text = self.menu()
        lines = menu_lines(text)
        item = self.find(text, render.PRICES_ITEM)
        self.assertEqual(swiftbar_params(item), self.action())
        chooser_end = max(i for i, x in enumerate(lines) if x.startswith("--Highest of all"))
        self.assertLess(chooser_end, lines.index(item))  # after Providers… and the Menu bar shows submenu
        self.assertLess(lines.index(item), next(i for i, x in enumerate(lines) if x.startswith("Open settings")))
        line = self.find(text, "2 models have no price: set prices…")
        self.assertEqual(swiftbar_params(line), {"size": "12", "color": render.ORANGE, **self.action()})
        self.assertIn(line, top_level(text))  # in the section itself, not in Details
        config = "/Users/demo/My Folder/it's (a) $test.json"
        custom = self.menu(toggle_config=config)
        self.assertEqual(swiftbar_params(self.find(custom, render.PRICES_ITEM)), self.action(config))
        one = self.menu([("foundry", self.foundry(1))])
        self.assertEqual(swiftbar_params(self.find(one, "1 model has no price: set prices…"))["param1"], "--prices")

    def test_only_with_a_foundry_section(self):
        copilot = [("copilot", render.normalize(res("GITHUB COPILOT", [row("AI credits", 26.0)])))]
        for text in (self.menu(copilot), self.menu([]), self.menu(providers=None)):
            self.assertNotIn(render.PRICES_ITEM, text)
        self.assertNotIn("set prices", self.menu(providers=None))  # no launcher data: the line keeps its link
        self.assertIn(render.PRICES_ITEM, self.menu([("foundry", self.foundry(0))]))  # all priced: still editable
        self.assertNotIn("no price", self.menu([("foundry", self.foundry(0))]))

    def test_refused_paths_or_unreadable_config_leave_no_action(self):
        launchers = ['/x/a" bash=/bin/sh x="', "/x/a\nb", "plugin/x.sh", None, "/Users/demo/ai;limits/x.sh"]
        cases = [dict(launcher=x) for x in launchers] + [dict(toggle_config='/tmp/c" bash=/bin/sh x="'),
                                                         dict(config_error=True)]
        for case in cases:
            text = self.menu(**case)
            self.assertEqual(self.find(text, render.PRICES_ITEM), render.PRICES_ITEM, case)
            line = self.find(text, "2 models have no price (see Details)")
            self.assertEqual(swiftbar_params(line), {"size": "12", "color": render.ORANGE,
                                                     "href": render.LINKS["foundry"]}, case)
            self.assertFalse(any("bash=/bin/sh" in x for x in menu_lines(text)), case)

    def test_window_action_is_fixed(self):
        self.assertIsNone(render.window_action("--show", self.LAUNCHER))
        self.assertIsNone(render.window_action("--prices x", self.LAUNCHER))
        self.assertEqual(render.window_action("--choose", self.LAUNCHER),
                         [f'bash="{self.LAUNCHER}"', "param1=--choose", "terminal=false", "refresh=true"])


class Panel(unittest.TestCase):
    """The panel's pure parts: its argument list and the strict parsing of its output. No window is opened."""

    ROWS = [("claude", "Claude", True, ""), ("codex", "Codex (GPT)", False, ""),
            ("copilot", "GitHub Copilot", True, render.NOT_SET_UP)]

    def test_script_is_fixed_and_data_are_arguments(self):
        nasty = [("claude", "x'); $.NSTask.launch(); ('", True, "\n\"\\`${x}"),
                 ("codex", "line\nbreak", False, "' + run() + '")]
        plain = panel.arguments(self.ROWS)
        hostile = panel.arguments(nasty)
        self.assertEqual(plain[:5], ["/usr/bin/osascript", "-l", "JavaScript", "-e", panel.SCRIPT])
        self.assertIs(hostile[4], panel.SCRIPT)  # byte-identical whatever the input
        self.assertEqual(hostile[5:], ["panel", "on", "gemini", "claude", "x'); $.NSTask.launch(); ('", "on",
                                       "\n\"\\`${x}", "codex", "line\nbreak", "off", "' + run() + '"])
        self.assertEqual(plain[5:11], ["panel", "on", "gemini", "claude", "Claude", "on"])
        self.assertEqual(plain[-4:], ["copilot", "GitHub Copilot", "on", render.NOT_SET_UP])
        self.assertEqual(panel.arguments(self.ROWS, gauge=False, groups={"gemini": "3p"})[5:8], ["panel", "off", "3p"])
        with self.assertRaises(ValueError):
            panel.arguments(self.ROWS, "anything")
        for groups in ({"gemini": "evil"}, {"gemini": "3p\nx"}, {"gemini": ""}):
            with self.assertRaises(ValueError):
                panel.arguments(self.ROWS, groups=groups)  # only the fixed choices reach the script
        self.assertNotIn("argv[", panel.SCRIPT.split("function run(argv)")[0])  # no code before run()

    def test_output_is_parsed_strictly(self):
        names = ("claude", "codex", "copilot")
        providers = "claude=on\ncodex=off\ncopilot=on\n"
        good = providers + "gauge=off\nring_gemini=3p\n"
        expected = {"providers": {"claude": True, "codex": False, "copilot": True}, "gauge": False,
                    "groups": {"gemini": "3p"}}
        self.assertEqual(panel.parse(0, good, names), expected)
        self.assertEqual(panel.parse(0, good.rstrip("\n"), names), expected)
        self.assertEqual(panel.parse(0, providers + "gauge=on\nring_gemini=gemini\n", names)["gauge"], True)
        for code, out in [(1, good), (0, "cancel\n"), (0, ""), (0, "\n"), (0, "garbage"),
                          (0, "claude=on\ncodex=off\ngauge=on\nring_gemini=3p\n"),     # missing key
                          (0, providers),                                                # no settings lines
                          (0, providers + "gauge=on\n"), (0, providers + "ring_gemini=3p\n"),
                          (0, providers + "ring_gemini=3p\ngauge=on\n"),                 # settings swapped
                          (0, providers + "gauge=on\nring_gemini=evil\n"), (0, providers + "gauge=x\nring_gemini=3p\n"),
                          (0, providers + "gauge=on\ngauge=on\nring_gemini=3p\n"),      # gauge twice
                          (0, good + "evil=on\n"), (0, good.replace("copilot", "gemini")),  # unknown key
                          (0, "claude=off\n" + good),                                    # repeated key
                          (0, good.replace("off", "maybe")), (0, good.replace("=", " = ")),
                          (0, good.replace("\n", "\r\n")), (0, good + "\n"), (0, " " + good),
                          (0, good + "#active=true\n"), (0, None), (-9, "")]:
            self.assertIsNone(panel.parse(code, out, names), repr((code, out)))

    def test_show_runs_osascript_without_a_shell(self):
        with mock.patch.object(panel, "run", return_value=(0, "cancel\n", "")) as run:
            self.assertEqual(panel.show(self.ROWS), (0, "cancel\n", ""))
        argv, = run.call_args.args
        self.assertEqual(argv, panel.arguments(self.ROWS))
        self.assertEqual(run.call_args.kwargs, {"timeout": panel.TIMEOUT})
        for failure in (subprocess.TimeoutExpired("osascript", 600), OSError("missing")):
            with mock.patch.object(panel, "run", side_effect=failure):
                self.assertEqual(panel.show(self.ROWS), (1, "", ""))

    PRICE_ROWS = [("demo-model", "no price", ["", "", "", "", ""]),
                  ("other-model", "", ["1.25", "10", "0.125", "3.75", ""])]

    def test_prices_script_is_fixed_and_data_are_arguments(self):
        nasty = [("x'); $.NSTask.launch(); ('", "\n\"\\`${x}", ["' + run() + '", "1", "", "", " "])]
        plain = panel.price_arguments(self.PRICE_ROWS, "Demo message")
        hostile = panel.price_arguments(nasty, "'); evil(); ('")
        self.assertEqual(plain[:5], ["/usr/bin/osascript", "-l", "JavaScript", "-e", panel.PRICES_SCRIPT])
        self.assertIs(hostile[4], panel.PRICES_SCRIPT)  # byte-identical whatever the input
        self.assertEqual(hostile[5:], ["panel", "'); evil(); ('", "x'); $.NSTask.launch(); ('", "\n\"\\`${x}",
                                       "' + run() + '", "1", "", "", " "])
        self.assertEqual(plain[5:], ["panel", "Demo message", "demo-model", "no price", "", "", "", "", "",
                                     "other-model", "", "1.25", "10", "0.125", "3.75", ""])
        self.assertEqual(panel.price_arguments([], "No rows")[5:], ["panel", "No rows"])
        with self.assertRaises(ValueError):
            panel.price_arguments(self.PRICE_ROWS, "x", "anything")
        with self.assertRaises(ValueError):
            panel.price_arguments([("demo-model", "", ["1", "2"])], "x")  # five prices per row
        self.assertNotIn("argv[", panel.PRICES_SCRIPT.split("function run(argv)")[0])  # no code before run()
        self.assertEqual(panel.PRICE_COLUMNS, len(foundry.PRICE_KEYS))
        self.assertIn("var headings = ['Input', 'Output', 'Cache read', 'Write 5m', 'Write 1h'];", panel.PRICES_SCRIPT)

    def test_prices_output_is_parsed_strictly(self):
        good = json.dumps([["1,5", "", "", "", ""], ["1.25", "10", "0.125", "3.75", ""]])
        self.assertEqual(panel.parse_prices(0, good + "\n", 2), json.loads(good))
        self.assertEqual(panel.parse_prices(0, good, 2), json.loads(good))
        self.assertEqual(panel.parse_prices(0, '[["anything typed", "", "", "", ""]]', 1)[0][0], "anything typed")
        for code, out, count in [(1, good, 2), (0, "cancel\n", 2), (0, "", 2), (0, "\n", 2), (0, "[]", 2),
                                 (0, good, 1), (0, good, 3),                                # wrong number of rows
                                 (0, good + "\n#active=true\n", 2), (0, good + "\n\n", 2),  # extra lines
                                 (0, " " + good, 2), (0, '{"a": 1}', 1), (0, "[1]", 1), (0, "[[1, 2, 3, 4, 5]]", 1),
                                 (0, '[["", "", "", ""]]', 1), (0, '[["", "", "", "", "", ""]]', 1),
                                 (0, json.dumps([["x" * 41, "", "", "", ""]]), 1), (0, "[NaN]", 1),
                                 (0, "[[", 1), (0, None, 1), (-9, "", 0), (0, "cancel", 0)]:
            self.assertIsNone(panel.parse_prices(code, out, count), repr((code, out, count)))

    def test_show_prices_runs_osascript_without_a_shell(self):
        with mock.patch.object(panel, "run", return_value=(0, "cancel\n", "")) as run:
            self.assertEqual(panel.show_prices(self.PRICE_ROWS, "Demo"), (0, "cancel\n", ""))
        argv, = run.call_args.args
        self.assertEqual(argv, panel.price_arguments(self.PRICE_ROWS, "Demo"))
        self.assertEqual(run.call_args.kwargs, {"timeout": panel.TIMEOUT})
        for failure in (subprocess.TimeoutExpired("osascript", 600), OSError("missing")):
            with mock.patch.object(panel, "run", side_effect=failure):
                self.assertEqual(panel.show_prices(self.PRICE_ROWS, "Demo"), (1, "", ""))


# ---- common -----------------------------------------------------------------------------------------------

class _Recorder(http.server.BaseHTTPRequestHandler):
    """Records every request and sends the server's fixed reply."""

    def log_message(self, *args):
        pass

    def _answer(self):
        self.server.seen.append((self.command, self.path, dict(self.headers)))
        length = int(self.headers.get("Content-Length") or 0)
        if length:
            self.rfile.read(length)
        status, headers, body = self.server.reply
        self.send_response(status)
        for key, value in headers.items():
            self.send_header(key, value)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        with contextlib.suppress(OSError):
            self.wfile.write(body)

    do_GET = do_POST = _answer


class _Server(http.server.HTTPServer):
    def handle_error(self, request, client_address):
        pass  # the client closing early (body cap) is expected


@contextlib.contextmanager
def loopback_server(status=200, headers=None, body=b"{}"):
    server = _Server(("127.0.0.1", 0), _Recorder)
    server.seen, server.reply = [], (status, headers or {}, body)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        yield server
    finally:
        server.shutdown()
        server.server_close()
        thread.join(5)


class Common(unittest.TestCase):
    def test_every_tool_starts_in_its_own_process_group(self):
        """Tools start only through common.start (common.run uses it), so stopping one ends its process group."""
        popen, run, system = "Popen" + "(", "subprocess." + "run(", "os." + "system("
        package = os.path.dirname(common.__file__)
        for folder, _, names in os.walk(package):
            for name in names:
                if not name.endswith(".py"):
                    continue
                with open(os.path.join(folder, name), encoding="utf-8") as f:
                    source = f.read()
                self.assertEqual(source.count(popen), 1 if name == "common.py" else 0, name)
                self.assertNotIn(run, source, name)
                self.assertNotIn(system, source, name)
        self.assertIn("start_new_session=True", inspect.getsource(common.start))

    def test_stop_signals_a_group_only_before_the_tool_is_reaped(self):
        signals = []
        with mock.patch.object(common.os, "killpg", lambda pid, sig: signals.append((pid, sig))):
            for returncode, pid in ((0, 4242), (-9, 4242), (None, 1), (None, 0)):
                common.stop(mock.Mock(returncode=returncode, pid=pid))
            self.assertEqual(signals, [])  # reaped (its pid may be reused), or no real group
            common.stop(mock.Mock(returncode=None, pid=4242))
        self.assertEqual(signals, [(4242, signal.SIGKILL)])

    def test_redirects_are_not_followed(self):
        self.assertIsNone(common._NoRedirect().redirect_request(None, None, 302, "", {}, "http://x"))

    def test_no_provider_sends_a_request_to_the_internet_itself(self):
        """Every provider is asked through its own tool (Foundry's Cost Management URL goes to `az rest`, which sends
        it); the only request this code sends itself is common.localhost_json, to 127.0.0.1."""
        self.assertFalse(hasattr(common, "https_json"))
        for module in (claude, codex, copilot, foundry, gemini):
            with open(module.__file__, encoding="utf-8") as f:
                source = f.read()
            for client in ("urllib", "http.client", "import socket", "_read_json"):
                self.assertNotIn(client, source, module.__name__)

    def test_localhost_only(self):
        for port in (0, 70000, "80", True):
            with self.assertRaises(ValueError):
                common.localhost_json(port, "/x", {}, {})
        with self.assertRaises(ValueError):
            common.localhost_json(80, "@evil.com/x", {}, {})

    def test_localhost_never_uses_a_proxy(self):
        with loopback_server() as proxy, loopback_server(body=b'{"ok": true}') as target:
            proxy_url = f"http://127.0.0.1:{proxy.server_port}"
            probe = f"http://127.0.0.1:{target.server_port}/probe"
            # 1. http_proxy in the environment.
            with mock.patch.dict(os.environ, {"http_proxy": proxy_url, "HTTP_PROXY": proxy_url}, clear=True):
                with urllib.request.build_opener(common._NoRedirect).open(probe, timeout=5) as r:
                    r.read()  # the module's old opener: goes to the proxy
                self.assertEqual((len(proxy.seen), len(target.seen)), (1, 0))
                answer = common.localhost_json(target.server_port, "/env", {"X-Codeium-Csrf-Token": "demo-csrf"}, {})
            # 2. A macOS system proxy without 127.0.0.1 in its bypass list, opener built while it is set.
            with mock.patch.object(urllib.request, "getproxies", return_value={"http": proxy_url}), \
                    mock.patch.object(urllib.request, "proxy_bypass", return_value=False):
                with urllib.request.build_opener(common._NoRedirect).open(probe, timeout=5) as r:
                    r.read()
                self.assertEqual((len(proxy.seen), len(target.seen)), (2, 1))
                request = urllib.request.Request(f"http://127.0.0.1:{target.server_port}/system", data=b"{}")
                system = common._read_json(request, 5, common.local_opener())
        self.assertEqual((answer, system), ({"ok": True}, {"ok": True}))
        self.assertEqual(len(proxy.seen), 2)  # only the two probes of the old opener
        self.assertEqual([path for _, path, _ in target.seen], ["/env", "/system"])
        self.assertEqual(target.seen[0][2].get("X-Codeium-Csrf-Token"), "demo-csrf")

    def test_real_redirect_is_refused_and_not_followed(self):
        with loopback_server() as elsewhere:
            location = {"Location": f"http://127.0.0.1:{elsewhere.server_port}/next"}
            for status in (301, 302, 303, 307, 308):
                with loopback_server(status, location) as start:
                    with self.assertRaisesRegex(RuntimeError, "redirect refused"):
                        common.localhost_json(start.server_port, "/x", {"X-Codeium-Csrf-Token": "demo"}, {})
                    self.assertEqual(len(start.seen), 1)
        self.assertEqual(elsewhere.seen, [])

    def test_body_over_1_mb_is_refused(self):
        with loopback_server(body=b" " * common.MAX_BODY + b"{}") as big:
            with self.assertRaisesRegex(RuntimeError, "too large"):
                common.localhost_json(big.server_port, "/x", {}, {})
        with loopback_server(body=b" " * (common.MAX_BODY - 2) + b"{}") as fits:
            self.assertEqual(common.localhost_json(fits.server_port, "/x", {}, {}), {})

    def assert_not_json(self, server):
        """The server's answer is refused with the fixed message, an exact RuntimeError without a chained cause."""
        with self.assertRaises(RuntimeError) as caught:
            common.localhost_json(server.server_port, "/x", {}, {})
        self.assertIs(type(caught.exception), RuntimeError)  # RecursionError is a RuntimeError too
        self.assertEqual(str(caught.exception), "response is not JSON")
        self.assertIsNone(caught.exception.__cause__)
        self.assertTrue(caught.exception.__suppress_context__)

    def test_integer_over_the_digit_limit_is_not_json(self):
        digits = "7" * (common.MAX_INT_DIGITS + 1)
        bodies = {"bare": digits, "negative": "-" + digits,
                  "nested": '{"response": {"groups": [{"name": "demo", "used": ' + digits + "}]}}",
                  "in a list": "[1, 2.5, -" + digits + "]"}
        with loopback_server() as server:
            for what, text in bodies.items():
                with self.subTest(what):
                    server.reply = (200, {}, text.encode())
                    self.assert_not_json(server)

    def test_integer_at_the_digit_limit_is_read(self):
        digits = "7" * common.MAX_INT_DIGITS
        with loopback_server() as server:
            for text in (digits, "-" + digits):  # the sign is not a digit
                server.reply = (200, {}, text.encode())
                value = common.localhost_json(server.server_port, "/x", {}, {})
                self.assertIs(type(value), int)
                self.assertTrue(value == int(text), text[:8])
            server.reply = (200, {}, ('{"response": {"groups": [' + digits + "]}}").encode())
            value = common.localhost_json(server.server_port, "/x", {}, {})["response"]["groups"][0]
            self.assertTrue(type(value) is int and value == int(digits))

    def test_ordinary_numbers_are_read_as_before(self):
        fraction = "0." + "1" * 5000
        whole = "1" * 5000 + ".0"  # over the digit limit, but a float: read as before (inf), never converted as an int
        texts = ["0", "42", "-7", "1234567890123456789012", "0.25", "-12.5", "1e3", "-2.5E-3", "1E+2", fraction, whole]
        expected = [0, 42, -7, 1234567890123456789012, 0.25, -12.5, 1000.0, -0.0025, 100.0, float(fraction),
                    float(whole)]
        with loopback_server(body=('{"values": [' + ", ".join(texts) + "]}").encode()) as server:
            values = common.localhost_json(server.server_port, "/x", {}, {})["values"]
        self.assertEqual([type(v) for v in values], [int] * 4 + [float] * 7)
        self.assertEqual(values, expected)

    def test_1_mb_integer_is_refused_quickly(self):
        with loopback_server(body=b"9" * common.MAX_BODY) as server:  # took over 7 s to convert on Python 3.9
            start = time.monotonic()
            self.assert_not_json(server)
            seconds = time.monotonic() - start
        self.assertLess(seconds, 1.0)

    def test_deep_nesting_is_read_or_is_not_json(self):
        with loopback_server(body=b"[" * 100000 + b"]" * 100000) as server:
            try:
                value = common.localhost_json(server.server_port, "/x", {}, {})
            except RuntimeError:
                self.assert_not_json(server)  # too deep for this Python: the fixed error, never a RecursionError
            else:
                self.assertIs(type(value), list)  # (never printed or compared: that would recurse as deep)

    def assert_loads_refuses(self, text):
        """common.loads raises a ValueError (json.JSONDecodeError is one), never another type."""
        with self.assertRaises(Exception) as caught:
            common.loads(text)
        self.assertIsInstance(caught.exception, ValueError)
        return caught.exception

    def test_loads_refuses_text_that_is_not_json(self):
        for text in ("{not json", "", "[1, 2", '{"a": 1} extra', b"{not json", b"\xff\xfe{"):
            with self.subTest(text):
                self.assert_loads_refuses(text)

    def test_loads_refuses_an_integer_over_the_digit_limit(self):
        digits = "7" * (common.MAX_INT_DIGITS + 1)
        texts = {"bare": digits, "negative": "-" + digits,
                 "nested": '{"response": {"groups": [{"name": "demo", "used": ' + digits + "}]}}",
                 "in a list": "[1, 2.5, -" + digits + "]"}
        for what, text in texts.items():
            for value in (text, text.encode()):
                with self.subTest(what, type=type(value).__name__):
                    self.assert_loads_refuses(value)

    def test_loads_reads_ordinary_values_as_before(self):
        digits = "7" * common.MAX_INT_DIGITS
        text = ('{"a": [0, 42, -7, ' + digits + ", -" + digits + ', 0.25, -12.5, 1e3, -2.5E-3, "x", true, null], '
                '"b": {"c": "d\\u00e9"}}')
        expected = {"a": [0, 42, -7, int(digits), -int(digits), 0.25, -12.5, 1000.0, -0.0025, "x", True, None],
                    "b": {"c": "dé"}}
        for value in (text, text.encode(), text.encode("utf-16")):  # bytes as json.loads takes them
            with self.subTest(type=type(value).__name__):
                found = common.loads(value)
                self.assertTrue(found == expected)  # (not assertEqual: a failure would print 4300 digits)
                self.assertEqual([type(v) for v in found["a"]], [type(v) for v in expected["a"]])
        self.assertEqual(common.loads("1" * 5000 + ".0"), float("inf"))  # a float, never converted as an int

    def test_loads_refuses_a_1_mb_integer_quickly(self):
        start = time.monotonic()
        for text in (b"9" * common.MAX_BODY, '{"n": -' + "9" * common.MAX_BODY + "}"):
            self.assert_loads_refuses(text)
        self.assertLess(time.monotonic() - start, 1.0)

    def test_loads_deep_nesting_is_read_or_refused(self):
        text = "[" * 100000 + "]" * 100000
        for value in (text, text.encode()):
            try:
                found = common.loads(value)
            except Exception as e:  # too deep for this Python: a fixed ValueError, never a RecursionError
                self.assertIs(type(e), ValueError)
                self.assertEqual(str(e), "nested too deep")
                self.assertIsNone(e.__cause__)
                self.assertTrue(e.__suppress_context__)
            else:
                self.assertIs(type(found), list)

    def test_to_epoch(self):
        import calendar
        expected = float(calendar.timegm((2031, 5, 17, 6, 41, 23)))
        self.assertEqual(common.to_epoch("2031-05-17T06:41:23Z"), expected)
        self.assertAlmostEqual(common.to_epoch("2031-05-17T06:41:23.123456789+00:00"), expected + 0.123456, places=5)
        self.assertEqual(common.to_epoch(expected * 1000), expected)
        self.assertIsNone(common.to_epoch("not a date"))
        self.assertIsNone(common.to_epoch(True))

    def test_to_epoch_overflow_and_non_finite(self):
        for value in (10 ** 400, -10 ** 400, 10 ** 320, float("inf"), float("-inf"), float("nan")):
            self.assertIsNone(common.to_epoch(value), value if isinstance(value, float) else "huge int")

    def test_debug_shape_has_no_values(self):
        uuid = "3f2b8c1e-9d4a-4e7b-8a6c-1b2d3e4f5a6b"
        data = {"account": {"uuid": uuid, "slug": "demo-team_01"}, uuid: {"percent": 12},
                "Mixed": True, "items": [{"id": "abc"}, 4.5]}
        text = common.shape(data)
        for value in (uuid, "demo-team_01", "abc", "Mixed", "12", "4.5"):
            self.assertNotIn(value, text)
        self.assertEqual(text, "{<key>=bool,<key>={percent=int},account={slug=str,uuid=str},items=[{id=str};float]}")
        self.assertEqual(claude.debug_line(uuid, {"k": "v"}), "<key>={k=str}")
        self.assertEqual(claude.debug_line("five_hour", {"utilization": 12.0, "resets_at": "2031-03-10T14:20:00Z"}),
                         "five_hour={resets_at=str,utilization=float}")

    def test_env_is_fixed_and_home_comes_from_passwd(self):
        home = pwd.getpwuid(os.getuid()).pw_dir
        hostile = {"HOME": "/tmp/not-the-home", "PATH": "/tmp/evil-bin", "http_proxy": "http://127.0.0.1:9",
                   "CODEX_HOME": "/tmp/evil", "SSL_CERT_FILE": "/tmp/evil.pem"}
        with mock.patch.dict(os.environ, hostile):
            spec = importlib.util.spec_from_file_location("ai_limits_common_copy",
                                                          os.path.join(ROOT, "ai_limits", "common.py"))
            copy = importlib.util.module_from_spec(spec)
            spec.loader.exec_module(copy)
            rebuilt = common.clean_env()
        expected = {"HOME", "USER", "LOGNAME", "PATH", "LANG", "LC_ALL"}
        for env in (copy.ENV, common.ENV, rebuilt):
            self.assertLessEqual(expected, set(env))
            self.assertLessEqual(set(env), expected | {"TMPDIR"})
            self.assertEqual(env["HOME"], home)
            self.assertNotIn("evil", env["PATH"])
        self.assertEqual(copy.HOME, home)
        self.assertIn(os.path.join(home, ".local", "bin"), copy.SEARCH_DIRS)


class PrivateDir(unittest.TestCase):
    """common.private_dir: the empty 0700 working folder of the claude and agy runs, inside the 0700 cache folder."""

    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.tmp = folder.name
        self.cache = os.path.join(folder.name, "cache")
        self.addCleanup(os.umask, os.umask(0o022))  # the usual umask: a new folder is 0755 unless made private

    def test_a_working_folder_that_is_not_empty_is_refused_and_nothing_in_it_is_deleted(self):
        for i, name in enumerate(("notes.txt", ".DS_Store")):  # a hidden file counts too
            with self.subTest(name):
                work = os.path.join(self.cache, f"work{i}")
                os.makedirs(work)
                with open(os.path.join(work, name), "w") as f:
                    f.write("demo")
                with self.assertRaisesRegex(OSError, "not empty"):
                    common.private_dir(self.cache, f"work{i}")
                self.assertEqual(os.listdir(work), [name])

    def test_a_missing_cache_folder_is_created_private(self):
        self.assertEqual(common.private_dir(self.cache, "work"), os.path.join(self.cache, "work"))
        self.assertEqual(stat.S_IMODE(os.stat(self.cache).st_mode), 0o700)

    def test_an_existing_cache_folder_open_to_others_is_made_private(self):
        os.makedirs(self.cache)
        os.chmod(self.cache, 0o755)
        common.private_dir(self.cache, "work")
        self.assertEqual(stat.S_IMODE(os.stat(self.cache).st_mode), 0o700)

    def test_the_working_folder_is_made_private_every_time(self):
        path = common.private_dir(self.cache, "work")
        self.assertEqual(stat.S_IMODE(os.lstat(path).st_mode), 0o700)
        os.chmod(path, 0o755)
        self.assertEqual(common.private_dir(self.cache, "work"), path)  # still empty: accepted again
        self.assertEqual(stat.S_IMODE(os.lstat(path).st_mode), 0o700)

    def test_a_symlinked_cache_folder_is_refused(self):
        elsewhere = os.path.join(self.tmp, "elsewhere")
        os.makedirs(elsewhere)
        os.symlink(elsewhere, self.cache)
        with self.assertRaisesRegex(OSError, "symlink"):
            common.private_dir(self.cache, "work")
        self.assertEqual(os.listdir(elsewhere), [])

    def test_a_symlinked_working_folder_is_refused(self):
        elsewhere = os.path.join(self.tmp, "elsewhere")
        os.makedirs(elsewhere)
        os.makedirs(self.cache)
        os.symlink(elsewhere, os.path.join(self.cache, "work"))
        with self.assertRaisesRegex(OSError, "not a private folder"):
            common.private_dir(self.cache, "work")


# ---- providers --------------------------------------------------------------------------------------------

class Providers(unittest.TestCase):
    def test_claude_limits_include_model_specific_weekly(self):
        limits = [{"kind": "session", "percent": 27, "resets_at": "2031-03-10T14:20:00Z"},
                  {"kind": "weekly_all", "percent": 53, "resets_at": "2031-03-14T08:00:00Z"},
                  {"kind": "weekly_scoped", "percent": 68, "resets_at": "2031-03-14T08:00:00Z",
                   "scope": {"model": {"display_name": "Opus", "id": None}, "surface": None}}]
        self.assertEqual([x["label"] for x in claude.rows_from_limits(limits)], ["5-hour", "Weekly", "Weekly Opus"])
        self.assertEqual([x["label"] for x in claude.rows_from_limits(limits[:2])], ["5-hour", "Weekly"])
        self.assertIn("Opus share", claude.shares([{"allowance_percent_of_weekly": 40, "limit_index": 2,
                                                    "used_percent_of_weekly": 21}], limits)[0])

    def test_codex_allow_list_is_read_only(self):
        self.assertEqual(codex.REQUESTS, {"initialize", "account/rateLimits/read"})
        self.assertEqual(codex.NOTIFICATIONS, {"initialized"})

    def test_codex_parse(self):
        data = {"rateLimits": {"primary": {"usedPercent": 23, "windowDurationMins": 300, "resetsAt": 1_800_003_600},
                               "secondary": {"usedPercent": 62, "windowDurationMins": 10080,
                                             "resetsAt": 1_800_345_600},
                               "planType": "example", "credits": {"hasCredits": False}},
                "rateLimitResetCredits": {"credits": [{"status": "available", "title": "Example reset"}]}}
        rows, details = codex.parse(data)
        self.assertEqual([x["label"] for x in rows], ["5-hour", "Weekly"])
        self.assertIn("Plan: example", details)
        self.assertFalse(any("reset" in (x["label"] + str(x["value"])).lower() for x in rows))  # not shown
        with self.assertRaises(RuntimeError):
            codex.parse({})

    def test_gemini_antigravity_pools(self):
        reset_a, reset_b = "2031-06-01T10:00:00Z", "2031-05-28T00:00:00Z"
        answer = {"userStatus": {"userTier": {"id": "demo-tier", "name": "Example Plan"},
                                 "cascadeModelConfigData": {"clientModelConfigs": [
                                     {"label": "Gemini Demo Fast (High)",
                                      "quotaInfo": {"remainingFraction": 1, "resetTime": reset_a}},
                                     {"label": "Example Model (Thinking)",
                                      "quotaInfo": {"remainingFraction": 1, "resetTime": reset_a}},
                                     {"label": "Gemini Demo Pro",
                                      "quotaInfo": {"remainingFraction": 0.35, "resetTime": reset_b}},
                                     {"label": "Gemini Demo Lite"}]}}}
        with mock.patch.object(gemini, "localhost_json", lambda *a, **k: answer):
            rows, details = gemini.antigravity(1234, "csrf-token")
            answer["userStatus"]["cascadeModelConfigData"]["clientModelConfigs"].pop(2)
            single_pool, _ = gemini.antigravity(1234, "csrf-token")
        self.assertEqual([x["label"] for x in rows], ["Demo Pro", "2 models"])
        self.assertAlmostEqual(rows[0]["percent"], 65.0)
        self.assertIn("Plan: Example Plan", details)
        self.assertEqual([x["label"] for x in single_pool], ["All models"])

    def test_gemini_hub_file_must_be_own_private_regular_file(self):
        hub = {"pid": os.getpid(), "httpPort": 1234, "csrfToken": "abcdefgh12"}
        with tempfile.TemporaryDirectory() as d, mock.patch.object(gemini, "HUB", os.path.join(d, "hub_*.json")):
            elsewhere = os.path.join(d, "elsewhere.json")
            with open(elsewhere, "w") as f:
                json.dump(hub, f)
            os.chmod(elsewhere, 0o600)
            os.symlink(elsewhere, os.path.join(d, "hub_1.json"))
            os.mkfifo(os.path.join(d, "hub_2.json"), 0o600)
            self.assertIsNone(gemini.hub())  # a symlink and a FIFO (which must not block): both ignored
            path = os.path.join(d, "hub_3.json")
            with open(path, "w") as f:
                json.dump(hub, f)
            os.chmod(path, 0o644)
            self.assertIsNone(gemini.hub())  # readable by others
            os.chmod(path, 0o600)
            self.assertEqual(gemini.hub(), (1234, "abcdefgh12"))
            with mock.patch("os.getuid", return_value=os.getuid() + 1):
                self.assertIsNone(gemini.hub())  # owned by someone else

    def test_gemini_says_antigravity_did_not_answer_when_it_fails_and_agy_has_nothing(self):
        with mock.patch.object(gemini, "hub", return_value=(1234, "demo-csrf-token")), \
                mock.patch.object(gemini, "antigravity", side_effect=RuntimeError("request failed")), \
                self.assertRaisesRegex(common.Unavailable, "Antigravity did not answer"):
            gemini.read({})

    def test_gemini_never_reads_a_google_token_or_sends_a_request_itself(self):
        """Both sources sign in on their own: the module has no HTTPS client and no credentials path (the old Gemini
        CLI fallback read ~/.gemini/oauth_creds.json and sent its token to Google)."""
        for name in ("https_json", "CLI_CREDENTIALS", "CODE_ASSIST", "_gemini_cli"):
            self.assertFalse(hasattr(gemini, name), name)
        with open(gemini.__file__, encoding="utf-8") as f:
            self.assertNotIn("oauth_creds", f.read())

    def test_copilot_parse(self):
        r = copilot.parse({"token_based_billing": True, "quota_reset_date_utc": "2032-02-01T00:00:00.000Z",
                           "quota_snapshots": {"premium_interactions": {"entitlement": 6000, "remaining": 4740,
                                                                        "percent_remaining": 79.0,
                                                                        "credits_used": 1260}}})
        self.assertEqual(r["rows"][0]["label"], "AI credits")
        self.assertEqual(r["rows"][0]["value"], "1,260 / 6,000")
        self.assertAlmostEqual(r["rows"][0]["percent"], 21.0)
        with self.assertRaises(common.NotConfigured):
            copilot.parse({"quota_snapshots": {}})

    def test_copilot_errors(self):
        cases = [("gh: API rate limit exceeded (HTTP 403)", common.Unavailable),
                 ("gh: API rate limit exceeded for user ID 4014040, request 404:401. (HTTP 403)", common.Unavailable),
                 ("HTTP 401: Bad credentials", common.NotConfigured),
                 ("To get started with GitHub CLI, please run:  gh auth login", common.NotConfigured),
                 ("gh: Not Found (HTTP 404)", common.NotConfigured),
                 ("connection reset", RuntimeError)]
        with mock.patch.object(copilot, "find_tool", return_value="/opt/demo/gh"):
            for err, expected in cases:
                with mock.patch.object(copilot, "run", return_value=(1, "", err)):
                    with self.assertRaises(expected, msg=err) as caught:
                        copilot.read({})
                    if expected is common.Unavailable:
                        self.assertEqual(str(caught.exception), "GitHub refused the request")

    def test_foundry_names_and_estimate(self):
        self.assertEqual(foundry.valid_name("my-resource_group.1"), "my-resource_group.1")
        for bad in ("@~/.ssh/id_rsa", "-x", "a b", "x=@y", "", None, 5):
            self.assertIsNone(foundry.valid_name(bad))
        self.assertIsNone(foundry.valid_budget(float("inf")))
        self.assertIsNone(foundry.valid_budget(True))
        prices = {"input": 2.0, "output": 7.0, "cache_read": 0.25, "cache_write_5m": 3.0}
        tokens = {"InputTokens": 4000, "OutputTokens": 250000, "cacheReadInputTokens": 3000000,
                  "ephemeral5mInputTokens": 300000}
        self.assertAlmostEqual(foundry.estimate(tokens, prices), 0.008 + 1.75 + 0.75 + 0.9)
        self.assertIsNone(foundry.estimate({"ephemeral1hInputTokens": 5}, prices))  # unpriced type

    # Text from other tools with one integer over common.MAX_INT_DIGITS (otherwise valid JSON) ends exactly where text
    # that is not JSON ends. Python 3.9 used to convert it (and a 1 MB one took over 7 s).

    def test_codex_session_record_with_too_long_an_integer_is_skipped_like_one_that_is_not_json(self):
        record = ('{"type": "event_msg", "payload": {"rate_limits": {"primary": {"used_percent": %s, '
                  '"window_minutes": 300, "resets_at": 1800003600}, "demo_count": %s}}}')
        bad = {"not JSON": (record % (88, 7))[:-1],
               "nested too deep": '{"rate_limits": ' + "[" * 5000 + "]" * 5000 + "}"}
        bad.update((f"{len(digits)} digits", record % (88, digits)) for digits in long_ints())
        with tempfile.TemporaryDirectory() as d, mock.patch.object(codex, "SESSIONS", d):
            folder = os.path.join(d, "2031", "05", "26")
            os.makedirs(folder)
            path = os.path.join(folder, "rollout-demo.jsonl")
            for what, newest in [("valid", record % (88, 7))] + list(bad.items()):
                with self.subTest(what):
                    with open(path, "w", encoding="utf-8") as f:
                        f.write(record % (12, 7) + "\n" + newest + "\n")
                    start = time.monotonic()
                    r = codex._fallback()
                    self.assertLess(time.monotonic() - start, 1.0)
                    self.assertEqual([x["percent"] for x in r["rows"]], [88.0 if what == "valid" else 12.0])

    def test_copilot_output_with_too_long_an_integer_fails_like_output_that_is_not_json(self):
        answer = ('{"quota_reset_date_utc": "2032-02-01T00:00:00.000Z", "demo_id": %s, '
                  '"quota_snapshots": {"premium_interactions": {"entitlement": 300, "remaining": 120}}}')
        with mock.patch.object(copilot, "find_tool", return_value="/opt/demo/gh"):
            with mock.patch.object(copilot, "run", return_value=(0, answer % 7, "")):
                self.assertEqual(copilot.read({})["rows"][0]["value"], "180 / 300")
            for what, out in [("not JSON", "{not json")] + [(f"{len(d)} digits", answer % d) for d in long_ints()]:
                with self.subTest(what), mock.patch.object(copilot, "run", return_value=(0, out, "")):
                    start = time.monotonic()
                    with self.assertRaises(ValueError):  # main shows its fixed "Couldn't read"
                        copilot.read({})
                    self.assertLess(time.monotonic() - start, 1.0)

    def test_gemini_hub_file_with_too_long_an_integer_is_skipped_like_one_that_is_not_json(self):
        hub = '{"pid": %d, "httpPort": %d, "csrfToken": "abcdefgh12", "demoCount": %s}'
        digits = "7" * (common.MAX_INT_DIGITS + 1)  # only the first 64 KB are read
        bad = {"not JSON": (hub % (os.getpid(), 2222, 7))[:-1],
               f"{len(digits)} digits": hub % (os.getpid(), 2222, digits),
               "nested too deep": "[" * 30000 + "]" * 30000}
        with tempfile.TemporaryDirectory() as d, mock.patch.object(gemini, "HUB", os.path.join(d, "hub_*.json")):
            older, newest = os.path.join(d, "hub_1111.json"), os.path.join(d, "hub_2222.json")
            for path, text, when in ((older, hub % (os.getpid(), 1111, 7), NOW - 60),
                                     (newest, hub % (os.getpid(), 2222, 7), NOW)):
                with open(path, "w") as f:
                    f.write(text)
                os.chmod(path, 0o600)
                os.utime(path, (when, when))
            self.assertEqual(gemini.hub(), (2222, "abcdefgh12"))
            for what, text in bad.items():
                with self.subTest(what):
                    with open(newest, "w") as f:
                        f.write(text)
                    os.utime(newest, (NOW, NOW))
                    self.assertEqual(gemini.hub(), (1111, "abcdefgh12"))  # the newest file is skipped


def gemini_summary():
    """RetrieveUserQuotaSummary as observed on one Google AI Pro account with every limit untouched (Nov 2026): the
    same keys, value types and order (weekly before 5h; remainingFraction the int 1; resetTime on the Gemini buckets
    only: the 3p windows had not started yet). The texts of the descriptions and the times are made up. After light
    use the same account answered as in gemini_summary_used()."""
    return {"response": {"groups": [
        {"displayName": "Gemini Models", "description": "Example group description.", "buckets": [
            {"bucketId": "gemini-weekly", "displayName": "Weekly Limit Remaining", "window": "weekly",
             "remainingFraction": 1, "resetTime": "2031-05-30T08:00:00Z"},
            {"bucketId": "gemini-5h", "displayName": "Five Hour Limit Remaining", "window": "5h",
             "remainingFraction": 1, "resetTime": "2031-05-26T13:00:00Z"}]},
        {"displayName": "Claude and GPT models", "description": "Example group description.", "buckets": [
            {"bucketId": "3p-weekly", "displayName": "Weekly Limit Remaining", "window": "weekly",
             "remainingFraction": 1},
            {"bucketId": "3p-5h", "displayName": "Five Hour Limit Remaining", "window": "5h",
             "remainingFraction": 1}]}],
        "description": "Example summary description."}}


def gemini_summary_used():
    """RetrieveUserQuotaSummary as observed on the same account after one short message to a Gemini model and one to
    a Claude model (Nov 2026): every bucket has a float remainingFraction below 1, a resetTime and its own
    `description`. The fractions are of the observed kind (0.9894 and 0.9566 were seen); the texts and times are made
    up."""
    def bucket(bucket_id, window, fraction, reset):
        return {"bucketId": bucket_id, "displayName": "Weekly Limit Remaining" if window == "weekly"
                else "Five Hour Limit Remaining", "description": "Example bucket description.", "window": window,
                "remainingFraction": fraction, "resetTime": reset}
    return {"response": {"groups": [
        {"displayName": "Gemini Models", "description": "Example group description.", "buckets": [
            bucket("gemini-weekly", "weekly", 0.9894, "2031-05-30T08:00:00Z"),
            bucket("gemini-5h", "5h", 0.9566, "2031-05-26T13:00:00Z")]},
        {"displayName": "Claude and GPT models", "description": "Example group description.", "buckets": [
            bucket("3p-weekly", "weekly", 0.9917, "2031-05-30T09:30:00Z"),
            bucket("3p-5h", "5h", 0.9701, "2031-05-26T14:30:00Z")]}],
        "description": "Example summary description."}}


def gemini_status():
    """GetUserStatus in the shape the per-model rows have always read (made-up values)."""
    return {"userStatus": {"userTier": {"id": "demo-tier", "name": "Example Plan"},
                           "cascadeModelConfigData": {"clientModelConfigs": [
                               {"label": "Gemini Demo Pro", "quotaInfo": {"remainingFraction": 0.35,
                                                                          "resetTime": "2031-05-28T00:00:00Z"}},
                               {"label": "Example Model (Thinking)",
                                "quotaInfo": {"remainingFraction": 1, "resetTime": "2031-06-01T10:00:00Z"}}]}}}


SUMMARY_LABELS = ["Gemini 5-hour", "Gemini Weekly", "Claude GPT 5-hour", "Claude GPT Weekly"]


class GeminiQuotaSummary(unittest.TestCase):
    """Antigravity's quota summary (two groups with a 5-hour and a weekly window) and the fallback to the per-model
    rows. Tests whose shape was not observed on a real account say so ("assumed shape")."""

    def read(self, summary=None, status=None):
        """antigravity() against a fake local server: `summary` and `status` are the answers to the two requests
        (an exception instance is raised instead). Returns (rows, details, calls)."""
        calls = []

        def fake(port, path, headers, body, timeout=8):
            calls.append((path, headers, body))
            answer = summary if path == gemini.SUMMARY_PATH else status if path == gemini.STATUS_PATH else None
            if answer is None:
                raise AssertionError(f"unexpected request {path}")
            if isinstance(answer, Exception):
                raise answer
            return answer

        with mock.patch.object(gemini, "localhost_json", fake):
            rows, details = gemini.antigravity(1234, "demo-csrf-token")
        return rows, details, calls

    def summary_with(self, *buckets, display="Gemini Models"):
        return {"response": {"groups": [{"displayName": display, "buckets": list(buckets)}]}}

    def test_observed_summary_gives_four_rows(self):
        rows, details, calls = self.read(gemini_summary(), gemini_status())
        self.assertEqual([x["label"] for x in rows], SUMMARY_LABELS)  # per group 5-hour first, though sent second
        self.assertEqual([x["percent"] for x in rows], [0.0] * 4)
        self.assertEqual(rows[0]["resets"], common.to_epoch("2031-05-26T13:00:00Z"))
        self.assertEqual(rows[1]["resets"], common.to_epoch("2031-05-30T08:00:00Z"))
        self.assertEqual([rows[2]["resets"], rows[3]["resets"]], [None, None])  # 3p windows had not started yet
        self.assertEqual([(x["group"], x["window"]) for x in rows],
                         [("gemini", "5h"), ("gemini", "weekly"), ("3p", "5h"), ("3p", "weekly")])
        self.assertEqual(details, ["Plan: Example Plan"])  # GetUserStatus adds only the plan line, no model rows
        for label in SUMMARY_LABELS:
            self.assertTrue(render.CHOICE_LABEL.fullmatch(label), label)
        self.assertEqual(gemini.KIND.pattern, render.KIND.pattern)  # else normalize would drop the machine fields

    def test_summary_request_comes_first_with_an_empty_body(self):
        _, _, calls = self.read(gemini_summary(), gemini_status())
        self.assertEqual([c[0] for c in calls], [gemini.SUMMARY_PATH, gemini.STATUS_PATH])
        self.assertEqual(calls[0][2], {})  # never forceRefresh
        self.assertEqual(calls[1][2], {"metadata": gemini.META})
        for _, headers, _ in calls:
            self.assertEqual(headers, {"Connect-Protocol-Version": "1", "X-Codeium-Csrf-Token": "demo-csrf-token"})
        self.assertTrue(gemini.SUMMARY_PATH.startswith("/exa.language_server_pb.LanguageServerService/"))

    def test_observed_partly_used_summary(self):
        """Observed shape, not assumed (second probe, after light use): float fractions below 1, a resetTime on all
        four buckets including 3p, and a `description` on each bucket, which is ignored."""
        rows, details, _ = self.read(gemini_summary_used(), gemini_status())
        self.assertEqual([x["label"] for x in rows], SUMMARY_LABELS)
        for x, fraction in zip(rows, (0.9566, 0.9894, 0.9701, 0.9917)):
            self.assertAlmostEqual(x["percent"], (1 - fraction) * 100)
        self.assertEqual([x["resets"] for x in rows],
                         [common.to_epoch(t) for t in ("2031-05-26T13:00:00Z", "2031-05-30T08:00:00Z",
                                                       "2031-05-26T14:30:00Z", "2031-05-30T09:30:00Z")])
        self.assertEqual([(x["group"], x["window"]) for x in rows],
                         [("gemini", "5h"), ("gemini", "weekly"), ("3p", "5h"), ("3p", "weekly")])
        self.assertEqual(details, ["Plan: Example Plan"])  # no description text reaches the menu
        r = render.normalize(gemini.result("GEMINI", rows=rows, details=details))
        lines = menu_lines(render.menu([("gemini", r)], NOW))
        for label, shown in zip(SUMMARY_LABELS, ("4%", "1%", "3%", "1%")):
            line = next(x for x in lines if x.startswith(label + " "))
            self.assertRegex(line.split(" | ")[0], rf" +{shown}$")
            self.assertIn("↻", lines[lines.index(line) + 1])  # every window has a reset line now
        self.assertNotIn("Example bucket description", "\n".join(lines))

    def test_exhausted_and_out_of_range_limits_assumed_shape(self):
        """Assumed shape, not observed: an explicit 0 (exhausted) and values outside 0..1. A fraction below 1 is
        observed (test_observed_partly_used_summary); 0.35 here only checks the arithmetic."""
        rows, _, _ = self.read(self.summary_with(
            {"bucketId": "gemini-5h", "window": "5h", "remainingFraction": 0, "resetTime": "2031-05-26T13:00:00Z"},
            {"bucketId": "gemini-weekly", "window": "weekly", "remainingFraction": 0.35}), gemini_status())
        self.assertEqual([x["label"] for x in rows], ["Gemini 5-hour", "Gemini Weekly"])
        self.assertAlmostEqual(rows[0]["percent"], 100.0)
        self.assertAlmostEqual(rows[1]["percent"], 65.0)
        rows, _, _ = self.read(self.summary_with({"bucketId": "gemini-5h", "window": "5h", "remainingFraction": 1.7},
                                                 {"bucketId": "gemini-weekly", "window": "weekly",
                                                  "remainingFraction": -0.5}), gemini_status())
        self.assertEqual([x["percent"] for x in rows], [0.0, 100.0])  # clamped

    def test_limit_without_a_value_is_a_detail_line_not_zero_assumed_shape(self):
        """Assumed shape, not observed: only remainingAmount, no remaining value at all, or disabled."""
        rows, details, _ = self.read(self.summary_with(
            {"bucketId": "gemini-5h", "window": "5h", "remainingAmount": "40"},
            {"bucketId": "gemini-weekly", "window": "weekly", "remainingFraction": 0.5},
            display="Gemini Models"), gemini_status())
        self.assertEqual([x["label"] for x in rows], ["Gemini Weekly"])
        self.assertEqual(details, ["Gemini 5-hour: no value reported", "Plan: Example Plan"])
        summary = gemini_summary()
        groups = summary["response"]["groups"]
        del groups[1]["buckets"][0]["remainingFraction"]  # 3p-weekly: no value at all
        groups[1]["buckets"][1]["disabled"] = True  # 3p-5h: off
        groups[1]["buckets"][1]["remainingFraction"] = "0.5"  # text, not a number
        rows, details, _ = self.read(summary, gemini_status())
        self.assertEqual([x["label"] for x in rows], ["Gemini 5-hour", "Gemini Weekly"])
        self.assertEqual(details, ["Claude GPT 5-hour: no value reported", "Claude GPT Weekly: no value reported",
                                   "Plan: Example Plan"])
        for bad in (True, None, float("nan"), float("inf"), [0.5], {"v": 1}):
            rows, details, _ = self.read(self.summary_with(
                {"bucketId": "gemini-5h", "window": "5h", "remainingFraction": bad},
                {"bucketId": "gemini-weekly", "window": "weekly", "remainingFraction": 1}), gemini_status())
            self.assertEqual([x["label"] for x in rows], ["Gemini Weekly"], repr(bad))
            self.assertIn("Gemini 5-hour: no value reported", details, repr(bad))

    def test_unknown_prefix_and_window_get_safe_labels_assumed_shape(self):
        """Assumed shape, not observed: group and window names the code does not know."""
        cases = [
            ({"bucketId": "img-daily", "window": "daily"}, "Image tools", "Image tools Daily"),
            ({"bucketId": "img-daily", "window": "daily"}, "Image Models", "Image Daily"),
            ({"bucketId": "x-5h", "window": "5h"}, "Ünïcode | bash=/bin/sh \"q\" (beta) $x",
             "Unicode bash bin sh q b 5-hour"),
            ({"bucketId": "gemini-monthly", "window": "monthly"}, "ignored", "Gemini Monthly"),
            ({"bucketId": "3p-5h"}, "ignored", "Claude GPT 5-hour"),  # no window: the bucketId's last part
            ({"bucketId": "odd", "window": "w" * 40}, "", "Odd " + "W" + "w" * 11),
            ({"window": "5h"}, None, "Group 1 5-hour"),
            ({"bucketId": "--", "window": "..."}, "-- . --", "Group 1 Limit"),
            ({"bucketId": "z-5h", "window": "5h"}, "A" * 40, "A" * 23 + " 5-hour"),
        ]
        for bucket, display, label in cases:
            group = {"buckets": [dict(bucket, remainingFraction=0.5)]}
            if display is not None:
                group["displayName"] = display
            rows, _, _ = self.read({"response": {"groups": [group]}}, gemini_status())
            self.assertEqual([x["label"] for x in rows], [label], (bucket, display))
            self.assertTrue(render.CHOICE_LABEL.fullmatch(rows[0]["label"]), rows[0]["label"])
            self.assertIsNotNone(render.choice_param("gemini", rows[0]["label"]))
            self.assertLessEqual(len(rows[0]["label"]), 30)

    def test_same_label_twice_is_numbered_assumed_shape(self):
        """Assumed shape, not observed: two groups that would get the same label."""
        summary = {"response": {"groups": [
            {"displayName": "Extra", "buckets": [{"bucketId": "a-5h", "window": "5h", "remainingFraction": 1}]},
            {"displayName": "Extra models", "buckets": [{"bucketId": "b-5h", "window": "5h",
                                                          "remainingFraction": 0.5}]}]}}
        rows, _, _ = self.read(summary, gemini_status())
        self.assertEqual([x["label"] for x in rows], ["Extra 5-hour", "Extra 5-hour 2"])
        self.assertEqual([x["group"] for x in rows], ["a", "b"])
        self.assertTrue(all(render.CHOICE_LABEL.fullmatch(x["label"]) for x in rows))
        many = {"response": {"groups": [{"displayName": "B" * 40, "buckets": [
            {"bucketId": f"g{i}-5h", "window": "5h", "remainingFraction": 1}]} for i in range(12)]}}
        rows, _, _ = self.read(many, gemini_status())
        labels = [x["label"] for x in rows]
        self.assertEqual(len(set(labels)), 12)  # numbered up to "... 12", still within 30 characters
        self.assertTrue(all(render.CHOICE_LABEL.fullmatch(x) for x in labels), labels)

    def test_machine_fields_only_take_short_lowercase_ids_assumed_shape(self):
        """Assumed shape, not observed: ids that are not short lowercase tokens give no machine field."""
        rows, _, _ = self.read(self.summary_with(
            {"bucketId": "Gemini Pro-5H", "window": "5H", "remainingFraction": 1},
            {"bucketId": "x" * 20 + "-weekly", "window": "weekly", "remainingFraction": 1}), gemini_status())
        self.assertEqual([(x["label"], x["group"], x["window"]) for x in rows],
                         [("Gemini Weekly", None, "weekly"), ("Gemini 5H", None, None)])  # known windows first
        rows, _, _ = self.read(self.summary_with({"bucketId": "3p-5h", "remainingFraction": 1}), gemini_status())
        self.assertEqual([(x["label"], x["group"], x["window"]) for x in rows], [("Claude GPT 5-hour", "3p", "5h")])

    def assert_well_formed(self, rows, details):
        """What any summary must give, however large the answer: few rows and lines, and unique labels the menu
        accepts."""
        self.assertLessEqual(len(rows) + len(details), gemini.MAX_GROUPS * gemini.MAX_BUCKETS)
        labels = [x["label"] for x in rows]
        self.assertEqual(len(set(labels)), len(labels), labels)
        for x in rows:
            self.assertTrue(render.CHOICE_LABEL.fullmatch(x["label"]), x["label"])
            for field in ("window", "group"):
                self.assertTrue(x[field] is None or render.KIND.fullmatch(x[field]), x[field])
        for line in details:
            self.assertLessEqual(len(line), 50)  # a label of at most 30 characters and ": no value reported"

    def test_thousands_of_buckets_give_only_the_first_rows_assumed_shape(self):
        """Assumed shape, not observed: one group with far more buckets than a real answer (which has two). Only its
        first MAX_BUCKETS buckets are looked at; the cut comes before the sorting."""
        same = {"bucketId": "x-5h", "window": "5h", "remainingFraction": 0.5}
        weekly = {"bucketId": "x-weekly", "window": "weekly", "remainingFraction": 0.25}
        numbered = ["Extra 5-hour"] + [f"Extra 5-hour {n}" for n in range(2, gemini.MAX_BUCKETS + 1)]
        rows, details = gemini.summary_rows(self.summary_with(*[dict(same) for _ in range(4000)], display="Extra"))
        self.assertEqual(([x["label"] for x in rows], details), (numbered, []))
        self.assert_well_formed(rows, details)
        buckets = [dict(weekly) for _ in range(gemini.MAX_BUCKETS)] + [dict(same) for _ in range(4000)]
        rows, details = gemini.summary_rows(self.summary_with(*buckets, display="Extra"))
        self.assertEqual([x["window"] for x in rows], ["weekly"] * gemini.MAX_BUCKETS)  # 5-hour ones: after the cut
        self.assert_well_formed(rows, details)
        buckets = [dict(same)] + [{"bucketId": "x-5h", "window": "5h"} for _ in range(4000)]  # no value: a line each
        rows, details = gemini.summary_rows(self.summary_with(*buckets, display="Extra"))
        self.assertEqual(([x["label"] for x in rows], details),
                         (["Extra 5-hour"], ["Extra 5-hour: no value reported"] * (gemini.MAX_BUCKETS - 1)))
        self.assert_well_formed(rows, details)
        buckets = [None, 5, "x", []] * 1000 + [dict(weekly), dict(same)]  # only dictionaries count as buckets
        rows, details = gemini.summary_rows(self.summary_with(*buckets, display="Extra"))
        self.assertEqual(([x["label"] for x in rows], details), (["Extra 5-hour", "Extra Weekly"], []))
        # The largest answer common.localhost_json lets through (about 1 MB of JSON). Numbering 16,000 equal labels
        # one by one took about 20 seconds, longer than the provider's whole time limit.
        summary = self.summary_with(*[dict(same) for _ in range(16000)], display="Extra")
        start = time.monotonic()
        rows, details = gemini.summary_rows(summary)
        self.assertLess(time.monotonic() - start, 2.0)
        self.assertEqual(([x["label"] for x in rows], details), (numbered, []))
        with mock.patch.object(gemini, "hub", return_value=(1234, "demo-csrf-token")), \
                mock.patch.object(gemini, "localhost_json", lambda port, path, *a, **k: summary
                                  if path == gemini.SUMMARY_PATH else gemini_status()):
            r = render.normalize(gemini.read({}))
        self.assertEqual([x["label"] for x in r["rows"]], numbered[:8])
        self.assertEqual(r["details"], ["Plan: Example Plan", "Source: Antigravity"])

    def test_hundreds_of_groups_give_only_the_first_rows_assumed_shape(self):
        """Assumed shape, not observed: far more groups than a real answer (which has two). Only the first MAX_GROUPS
        items of the list are looked at, whatever they are."""
        def group(i):
            return {"displayName": f"Pool {i} models", "buckets": [
                {"bucketId": f"p{i}-weekly", "window": "weekly", "remainingFraction": 1},
                {"bucketId": f"p{i}-5h", "window": "5h", "remainingFraction": 0.5}]}

        groups = [group(i) for i in range(500)]
        rows, details = gemini.summary_rows({"response": {"groups": groups}})
        self.assertEqual([(x["label"], x["group"], x["window"]) for x in rows],
                         [(f"Pool {i} {name}", f"p{i}", window) for i in range(gemini.MAX_GROUPS)
                          for name, window in (("5-hour", "5h"), ("Weekly", "weekly"))])
        self.assertEqual(details, [])
        self.assert_well_formed(rows, details)
        odd = ([None, 5, "x", [], {}, {"buckets": "x"}] * gemini.MAX_GROUPS)[:gemini.MAX_GROUPS]  # these count too
        self.assertIsNone(gemini.summary_rows({"response": {"groups": odd + groups}}))  # per-model rows instead
        rows, details = gemini.summary_rows({"response": {"groups": odd[1:] + groups}})
        self.assertEqual([x["label"] for x in rows], ["Pool 0 5-hour", "Pool 0 Weekly"])
        # Many groups with many buckets that all get the same label: every kept row has its own number.
        same = {"bucketId": "x-5h", "window": "5h", "remainingFraction": 0.5}
        groups = [{"displayName": "Extra", "buckets": [dict(same) for _ in range(40)]} for _ in range(40)]
        rows, details = gemini.summary_rows({"response": {"groups": groups}})
        count = gemini.MAX_GROUPS * gemini.MAX_BUCKETS
        self.assertEqual([x["label"] for x in rows],
                         ["Extra 5-hour"] + [f"Extra 5-hour {n}" for n in range(2, count + 1)])
        self.assert_well_formed(rows, details)

    def test_huge_texts_are_cut_before_any_work_assumed_shape(self):
        """Assumed shape, not observed: a name or id of hundreds of thousands of characters, or a list, dictionary
        or number where a name belongs. Only the first TEXT_MAX characters of a text are looked at, and a value
        that is not text is no name at all. `gemini.unicodedata` is replaced by a recording stand-in for each call."""
        huge = 300_000

        def folded(summary):
            """summary_rows(summary) and the lengths of the texts it handed to unicodedata.normalize."""
            stand_in = mock.Mock(wraps=unicodedata)
            with mock.patch.object(gemini, "unicodedata", stand_in):
                rows, details = gemini.summary_rows(summary)
            return rows, details, [len(c.args[1]) for c in stand_in.normalize.call_args_list]

        daily = {"bucketId": "img-daily", "window": "daily"}
        cases = [
            ({"bucketId": "z-5h", "window": "5h"}, "N" * huge, ("N" * 23 + " 5-hour", "z", "5h")),
            ({"bucketId": "z-5h", "window": "5h"}, "é" * huge, ("e" * 23 + " 5-hour", "z", "5h")),
            ({"bucketId": "b" * huge + "-5h", "window": "5h"}, "", ("B" + "b" * 19 + " 5-hour", None, "5h")),
            # An id is cut like any text: the window at the end of an overlong bucketId is not seen.
            ({"bucketId": "b" * huge + "-5h"}, "Extra", ("Extra Limit", None, None)),
            ({"bucketId": "odd", "window": "w" * huge}, "", ("Odd W" + "w" * 11, "odd", None)),
            ({"bucketId": "-" * huge, "window": "." * huge}, " " * huge, ("Group 1 Limit", None, None)),
            (daily, ["Image tools"], ("Img Daily", "img", "daily")),
            (daily, [["Image tools"] * 1000] * 300, ("Img Daily", "img", "daily")),
            (daily, {"name": {"text": ["Image tools"] * huge}}, ("Img Daily", "img", "daily")),
            (daily, 12345, ("Img Daily", "img", "daily")),
        ]
        for bucket, display, expected in cases:
            summary = {"response": {"groups": [{"displayName": display,
                                                "buckets": [dict(bucket, remainingFraction=0.5)]}]}}
            rows, details, lengths = folded(summary)
            self.assertEqual([(x["label"], x["group"], x["window"]) for x in rows], [expected], repr(display)[:40])
            self.assert_well_formed(rows, details)
            self.assertTrue(lengths)  # the stand-in was asked
            self.assertLessEqual(max(lengths), gemini.TEXT_MAX, repr(display)[:40])
        # Many buckets under one huge name: the work per bucket does not grow with the name.
        buckets = [{"bucketId": f"z{i}-w{i}", "window": f"w{i}", "remainingFraction": 0.5} for i in range(200)]
        rows, details, lengths = folded(self.summary_with(*buckets, display="N" * huge))
        self.assertEqual([x["label"] for x in rows], ["N" * 27 + f" W{i}" for i in range(gemini.MAX_BUCKETS)])
        self.assert_well_formed(rows, details)
        self.assertLessEqual(sum(lengths), gemini.MAX_BUCKETS * 3 * gemini.TEXT_MAX)
        self.assertIs(gemini.unicodedata, unicodedata)  # no stand-in is left behind

    def test_huge_reset_time_is_cut_assumed_shape(self):
        """Assumed shape, not observed: a resetTime that is a huge text, a list or a dictionary. to_epoch gets a
        number as it is, the first TEXT_MAX characters of a text and nothing else."""
        resets = ["2" * 300_000, [["2031-05-26T13:00:00Z"] * 1000] * 300, {"time": "2031-05-26T13:00:00Z"},
                  1_900_000_000, "2031-05-26T13:00:00Z"]
        seen = []
        with mock.patch.object(gemini, "to_epoch", wraps=common.to_epoch) as to_epoch:
            for reset in resets:
                rows, _ = gemini.summary_rows(self.summary_with(
                    {"bucketId": "gemini-5h", "window": "5h", "remainingFraction": 0.5, "resetTime": reset}))
                seen.append(rows[0]["resets"])
        self.assertEqual([c.args[0] for c in to_epoch.call_args_list],
                         ["2" * gemini.TEXT_MAX, None, None, 1_900_000_000, "2031-05-26T13:00:00Z"])
        self.assertEqual(seen, [None, None, None, 1_900_000_000.0, common.to_epoch("2031-05-26T13:00:00Z")])

    def test_long_group_labels_are_shown_whole(self):
        r = render.normalize(self.summary_result())
        lines = menu_lines(render.menu([("gemini", r), ("claude", res("CLAUDE", [row("5-hour", 12.0)]))], NOW))
        bars = {}
        for label in SUMMARY_LABELS + ["5-hour"]:
            line = next(x for x in lines if x.startswith(label + " "))
            bars[label] = min(i for i, c in enumerate(line) if c in "█░")
        self.assertEqual(len(set(bars.values())), 1, bars)  # one bar column, after the longest label
        self.assertEqual(bars["5-hour"], len("Claude GPT Weekly") + 2)
        long_label = "Weekly " + "x" * 20  # longer than the column: cut, and the bar still lines up
        lines = menu_lines(render.menu([("claude", res("CLAUDE", [row(long_label, 5.0), row("5-hour", 9.0)]))], NOW))
        cut = next(x for x in lines if x.startswith("Weekly x"))
        self.assertTrue(cut.startswith(long_label[:render.LABEL_MAX] + "  █") or
                        cut.startswith(long_label[:render.LABEL_MAX] + "  ░"), cut)

    def test_fallback_to_per_model_rows_assumed_shape(self):
        """Assumed shapes, not observed: an empty, missing or odd summary, or one without any usable value. The
        per-model rows from GetUserStatus come back exactly as before, with the plan line."""
        with mock.patch.object(gemini, "localhost_json", lambda *a, **k: gemini_status()):
            expected = gemini.model_rows(gemini_status()["userStatus"])
        self.assertEqual([x["label"] for x in expected[0]], ["Demo Pro", "Example Model"])
        no_value = self.summary_with({"bucketId": "gemini-5h", "window": "5h", "remainingAmount": "3"})
        only_disabled = self.summary_with({"bucketId": "gemini-5h", "window": "5h", "remainingFraction": 1,
                                           "disabled": True})
        for summary in ({}, {"response": {}}, {"response": {"groups": []}}, {"response": {"groups": "x"}},
                        {"response": {"groups": [None, 5, "x"]}}, {"response": {"groups": [{"buckets": "x"}]}},
                        {"response": {"groups": [{"buckets": [None, 1]}]}}, [], "text", None, no_value,
                        only_disabled, {"response": []}, {"groups": gemini_summary()["response"]["groups"]}):
            rows, details, _ = self.read({"unexpected": True} if summary is None else summary, gemini_status())
            self.assertEqual((rows, details), expected, repr(summary)[:60])
            self.assertIn("Plan: Example Plan", details)
            self.assertEqual([(x["group"], x["window"]) for x in rows], [(None, None)] * 2)

    def test_summary_failure_keeps_the_per_model_rows_assumed_shape(self):
        """Assumed shape, not observed: what an older server or an account without a summary answers is unknown,
        so any failure of the summary request falls back."""
        expected = gemini.model_rows(gemini_status()["userStatus"])
        for error in (common.NotConfigured("HTTP 404"), common.SessionExpired("HTTP 401"), RuntimeError("HTTP 500"),
                      RuntimeError("request failed"), ValueError("x")):
            rows, details, calls = self.read(error, gemini_status())
            self.assertEqual((rows, details), expected, repr(error))
            self.assertEqual(len(calls), 2)

    def test_status_failure_costs_only_the_plan_line_assumed_shape(self):
        """Assumed shape, not observed: the summary answers but GetUserStatus fails."""
        for error in (RuntimeError("request failed"), common.SessionExpired("HTTP 401")):
            rows, details, _ = self.read(gemini_summary(), error)
            self.assertEqual([x["label"] for x in rows], SUMMARY_LABELS)
            self.assertEqual(details, [])
        rows, details, _ = self.read(gemini_summary(), {"userStatus": "odd"})
        self.assertEqual(([x["label"] for x in rows], details), (SUMMARY_LABELS, []))

    def test_both_requests_failing_is_unavailable_without_agy(self):
        """Assumed shape, not observed: both local requests fail and there is no agy to ask."""
        def fail(*args, **kwargs):
            raise RuntimeError("request failed")

        with mock.patch.object(gemini, "hub", return_value=(1234, "demo-csrf-token")), \
                mock.patch.object(gemini, "localhost_json", fail), \
                self.assertRaisesRegex(common.Unavailable, "Antigravity did not answer"):
            gemini.read({})

    def test_read_returns_the_summary_rows(self):
        def fake(port, path, headers, body, timeout=8):
            return gemini_summary() if path == gemini.SUMMARY_PATH else gemini_status()

        with mock.patch.object(gemini, "hub", return_value=(1234, "demo-csrf-token")), \
                mock.patch.object(gemini, "localhost_json", fake):
            r = gemini.read({})
        self.assertEqual([x["label"] for x in r["rows"]], SUMMARY_LABELS)
        self.assertEqual(r["details"], ["Plan: Example Plan", "Source: Antigravity"])

    def summary_result(self):
        rows, details, _ = self.read(gemini_summary(), gemini_status())
        with mock.patch.object(time, "time", return_value=NOW):
            return gemini.result("GEMINI", rows=rows, details=details + ["Source: Antigravity"])

    def test_row_without_reset_time_renders_and_survives_the_cache(self):
        r = render.normalize(self.summary_result())
        text = render.menu([("gemini", r)], NOW)
        lines = menu_lines(text)
        line = next(x for x in lines if x.startswith("Claude GPT 5-hour"))
        self.assertRegex(line, r"^Claude GPT 5-hour +░{10} +0% \|")
        following = lines[lines.index(line) + 1]
        self.assertTrue(following.startswith("Claude GPT Weekly"), following)  # no reset line in between
        gemini_line = next(x for x in lines if x.startswith("Gemini 5-hour"))
        self.assertIn("↻", lines[lines.index(gemini_line) + 1])  # the Gemini rows do have one
        self.assertEqual(render.current_percent(r["rows"][2], NOW), 0.0)  # current, not stale
        main = load_main()
        with tempfile.TemporaryDirectory() as d:
            main.cache_write(d, "gemini", r)
            cached = main.cache_read(d, "gemini")
        self.assertEqual(cached["rows"], r["rows"])
        self.assertEqual([(x["group"], x["window"], x["resets"] is None) for x in cached["rows"]],
                         [("gemini", "5h", False), ("gemini", "weekly", False), ("3p", "5h", True),
                          ("3p", "weekly", True)])

    def test_old_cache_entries_without_the_machine_fields_still_work(self):
        old = {"title": "GEMINI", "status": "ok", "details": [], "note": None, "time": NOW - 60,
               "rows": [{"label": "All models", "percent": 0.0, "value": None, "resets": NOW + 3600}]}
        main = load_main()
        with tempfile.TemporaryDirectory() as d:
            common.write_private_json(d, "gemini.json", old)
            cached = main.cache_read(d, "gemini")
        self.assertEqual(cached["rows"], [{"label": "All models", "percent": 0.0, "value": None, "resets": NOW + 3600,
                                           "window": None, "group": None}])
        self.assertIn("All models", render.menu([("gemini", cached)], NOW))

    def test_menu_bar_shows_lists_and_selects_the_four_rows(self):
        r = render.normalize(self.summary_result())
        launcher = "/Users/demo/ai-limits-bar/plugin/ai-limits.5m.sh"
        state = [(n, True) for n in NAMES]
        for limit in SUMMARY_LABELS:
            text = render.menu([("gemini", r)], NOW, True, "/Users/demo/config.json", False, state, launcher, None,
                               {"provider": "gemini", "limit": limit})
            lines = menu_lines(text)
            self.assertEqual(lines[0].split(" | ")[0], "0%")
            self.assertTrue(swiftbar_params(lines[0])["tooltip"].startswith(f"Showing Gemini {limit} 0%"))
            start = lines.index(render.CHOOSER_ITEM) + 1
            entries = lines[start:start + 5]
            self.assertEqual([x.split(" | ")[0] for x in entries],
                             ["--Highest of all"] + [f"--Gemini · {x}" for x in SUMMARY_LABELS])
            for entry, label in zip(entries[1:], SUMMARY_LABELS):
                params = swiftbar_params(entry)
                self.assertEqual(params["param2"], f"gemini:{label}")
                self.assertEqual(params.get("checked") == "true", label == limit)
            self.assertEqual(load_main().parse_choice(f"gemini:{limit}"), {"provider": "gemini", "limit": limit})

    def test_old_pinned_gemini_line_is_not_available(self):
        """Documented behaviour: a line pinned before (e.g. All models) no longer matches; no migration."""
        r = render.normalize(self.summary_result())
        text = render.menu([("gemini", r)], NOW, True, "/Users/demo/config.json", False, [(n, True) for n in NAMES],
                           "/Users/demo/ai-limits-bar/plugin/ai-limits.5m.sh", None,
                           {"provider": "gemini", "limit": "All models"})
        self.assertEqual(menu_lines(text)[0].split(" | ")[0], "–")
        self.assertIn("--Gemini · All models (not available) | checked=true", menu_lines(text))


def agy_usage(groups=None, **top):
    """`agy -p "/usage" --output-format json` as observed with agy 1.5.18 (Nov 2026): the same keys, value types and
    order; a window that has not started had remaining_fraction 1 and reset_time 1970-01-01T00:00:00Z. The fractions
    are of the observed kind; texts and times are made up."""
    def bucket(bucket_id, name, window, fraction, reset):
        return {"id": bucket_id, "name": name, "description": "Example bucket description.", "window": window,
                "remaining_fraction": fraction, "reset_time": reset}
    if groups is None:
        groups = [
            {"name": "Gemini Models", "description": "Example group description.", "buckets": [
                bucket("gemini-weekly", "Weekly Limit Remaining", "weekly", 0.9378467798233032, "2031-05-30T08:00:00Z"),
                bucket("gemini-5h", "Five Hour Limit Remaining", "5h", 0.7979056239128113, "2031-05-26T13:00:00Z")]},
            {"name": "Claude and GPT models", "description": "Example group description.", "buckets": [
                bucket("3p-weekly", "Weekly Limit Remaining", "weekly", 0.9783058166503906, "2031-05-30T09:30:00Z"),
                {"id": "3p-5h", "name": "Five Hour Limit Remaining", "window": "5h", "remaining_fraction": 1,
                 "reset_time": "1970-01-01T00:00:00Z"}]}]
    d = {"conversation_id": "", "status": "SUCCESS", "response": "Gemini Models\tWeekly Limit Remaining\t94%\n",
         "duration_seconds": 0, "num_turns": 0,
         "usage": {"input_tokens": 0, "output_tokens": 0, "thinking_tokens": 0, "cache_read_tokens": 0,
                   "total_tokens": 0},
         "command": {"name": "usage", "data": {"description": "Example description.", "groups": groups}}}
    d.update(top)
    return d


def claude_usage(**top):
    """Claude Code's get_usage answer as observed (Claude Code 2.1.330, Nov 2026): the same keys and nesting where
    this tool reads them, made-up numbers, texts and times. rate_limits is the answer of /api/oauth/usage."""
    future = "2031-05-30T08:00:00.000000+00:00"
    limits = [{"kind": "session", "group": "session", "percent": 37, "severity": "normal", "resets_at": future,
               "scope": None, "is_active": False},
              {"kind": "weekly_all", "group": "weekly", "percent": 64, "severity": "warning", "resets_at": future,
               "scope": None, "is_active": True},
              {"kind": "weekly_scoped", "group": "weekly", "percent": 40, "severity": "normal", "resets_at": future,
               "scope": {"model": {"id": None, "display_name": "Fable"}, "surface": None}, "is_active": False}]
    rate_limits = {
        "five_hour": {"utilization": 37, "resets_at": future, "limit_dollars": None, "used_dollars": None},
        "seven_day": {"utilization": 64, "resets_at": future, "limit_dollars": None, "used_dollars": None},
        "seven_day_oauth_apps": None, "seven_day_opus": None, "seven_day_sonnet": None,
        "extra_usage": {"is_enabled": False, "monthly_limit": None, "used_credits": None, "utilization": None},
        "limits": limits,
        "spend": {"used": {"amount_minor": 0, "currency": "XXX", "exponent": 2}, "percent": 0, "enabled": False},
        "seven_day_breakdown": {"as_of": future, "window_started_at": future, "rows": [
            {"key": "claude_code", "display_name": "Claude Code", "percent": 60, "percent_of_limit": 50},
            {"key": "chat", "display_name": "Chats", "percent": 40, "percent_of_limit": 33}]},
        "weekly_scoped_shares": [{"limit_index": 2, "used_percent_of_weekly": 40, "allowance_percent_of_weekly": 50}]}
    d = {"session": {"total_cost_usd": 0, "total_api_duration_ms": 0, "total_duration_ms": 0, "total_lines_added": 0,
                     "total_lines_removed": 0, "model_usage": {}},
         "subscription_type": "team", "rate_limits_available": True, "rate_limits": rate_limits}
    d.update(top)
    return d


def control_response(answer, request_id=None, subtype="success"):
    return (json.dumps({"type": "control_response", "response": {
        "subtype": subtype, "request_id": claude.REQUEST_ID if request_id is None else request_id,
        "response": answer}}) + "\n").encode()


class FakeClaude:
    """Stands in for the claude process with real pipes, so select() and os.read() work: it has already printed
    `output`; with `stay_open` its output stays open after that (Claude Code waiting for more input); without
    `exits` it does not exit when its input is closed, so it has to be killed."""

    def __init__(self, output=b"", stay_open=False, exits=True):
        in_r, in_w = os.pipe()
        out_r, out_w = os.pipe()
        self.stdin, self.stdout = os.fdopen(in_w, "wb", buffering=0), os.fdopen(out_r, "rb", buffering=0)
        self.in_r, self.out_w = in_r, out_w
        os.write(out_w, output)  # small: below the pipe's buffer
        if not stay_open:
            os.close(out_w)
            self.out_w = None
        self.exits, self.killed, self.waits = exits, False, []

    def written(self):
        """Everything the plugin wrote; it closed its end, so this ends."""
        data = b""
        while True:
            chunk = os.read(self.in_r, 65536)
            if not chunk:
                return data
            data += chunk

    def wait(self, timeout=None):
        self.waits.append(timeout)
        if not self.exits and not self.killed:
            raise subprocess.TimeoutExpired("claude", timeout)
        return 0

    def kill(self):
        self.killed = True

    def close(self):
        for fd in (self.in_r, self.out_w):
            if fd is not None:
                os.close(fd)
        for f in (self.stdin, self.stdout):
            if not f.closed:
                f.close()


class ClaudeCode(unittest.TestCase):
    """Claude's limits come from Claude Code's own get_usage answer: a fake claude process, never the real one."""

    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.cache = os.path.join(folder.name, "cache")
        os.makedirs(self.cache)
        self.started, self.fake = [], None

    def read(self, output=None, settings=None, tool="/demo/bin/claude", **proc):
        self.fake = FakeClaude(control_response(claude_usage()) if output is None else output, **proc)
        self.addCleanup(self.fake.close)

        def popen(argv, **kwargs):
            self.started.append((argv, kwargs))
            return self.fake

        def stop(p, wait=5):  # common.stop signals a real process group; the fake has none (ProcessGroups tests it)
            p.kill()
            p.wait(wait)
        with mock.patch.object(claude, "find_tool", lambda name: tool if name == "claude" else None), \
                mock.patch.object(claude, "start", popen), mock.patch.object(claude, "stop", stop):
            return claude.read(dict({"cache_dir": self.cache}, **(settings or {})))

    def read_with(self, **rate_limits):
        """read() of the fixture answer with these rate_limits fields replaced."""
        answer = claude_usage()
        answer["rate_limits"].update(rate_limits)
        return self.read(control_response(answer))

    def read_answer(self, answer):
        """claude.read with `answer` as Claude Code's answer, without the fake process: for answers larger than the
        pipe's buffer, which FakeClaude fills before anything reads it."""
        with mock.patch.object(claude, "usage", return_value=answer):
            return claude.read({"cache_dir": self.cache})

    # Values where the answer should have a number: none is one. common.loads lets an integer of 401 digits through,
    # and json reads NaN.
    NOT_NUMBERS = {"text": "abc", "text of a number": "37", "list": [37], "integer too large for a float": 10 ** 400,
                   "true": True, "NaN": float("nan")}
    GOOD_ROWS = [("5-hour", 37.0), ("Weekly", 64.0), ("Weekly Fable", 40.0)]  # those of claude_usage()

    def test_rows_and_details_come_from_claude_codes_answer(self):
        r = render.normalize(self.read())
        self.assertEqual([(x["label"], x["percent"], x["window"]) for x in r["rows"]],
                         [("5-hour", 37.0, "5h"), ("Weekly", 64.0, "weekly"), ("Weekly Fable", 40.0, None)])
        self.assertEqual(r["rows"][0]["resets"], common.to_epoch("2031-05-30T08:00:00.000000+00:00"))
        self.assertEqual(r["details"], ["This week by surface (% of limit): Claude Code 50%, Chats 33%",
                                        "Fable share: 50% of the weekly limit, 40% used"])
        older = claude_usage()
        del older["rate_limits"]["limits"]  # the endpoint's older shape: five_hour / seven_day only
        self.assertEqual([x["label"] for x in self.read(control_response(older))["rows"]], ["5-hour", "Weekly"])

    def test_the_only_input_is_the_fixed_request_in_a_quiet_private_run(self):
        self.read()
        (argv, kwargs), = self.started
        self.assertEqual(argv, ["/demo/bin/claude", "-p", "--safe-mode", "--no-session-persistence",
                                "--input-format", "stream-json", "--output-format", "stream-json", "--verbose"])
        workspace = os.path.join(self.cache, claude.WORKSPACE)
        self.assertEqual(kwargs, {"stdin": subprocess.PIPE, "stdout": subprocess.PIPE, "stderr": subprocess.DEVNULL,
                                  "bufsize": 0, "cwd": workspace})  # common.start adds ENV and the process group
        self.assertEqual((stat.S_IMODE(os.stat(workspace).st_mode), os.listdir(workspace)), (0o700, []))
        self.assertEqual(self.fake.written(), claude.REQUEST)  # no message, so no model turn
        self.assertEqual(json.loads(claude.REQUEST), {"type": "control_request", "request_id": claude.REQUEST_ID,
                                                      "request": {"subtype": "get_usage", "skip_behaviors": True}})
        self.assertTrue(self.fake.stdin.closed)
        self.assertFalse(self.fake.killed)  # it exited by itself once its input was closed
        self.assertLessEqual(self.fake.waits[0], claude.EXIT_WAIT)

    def test_other_messages_and_answers_to_other_requests_are_skipped(self):
        noise = (b"not json\n" + json.dumps({"type": "system", "subtype": "init"}).encode() + b"\n"
                 + control_response({"rate_limits": None}, request_id="someone-else"))
        r = self.read(noise + control_response(claude_usage()))
        self.assertEqual(len(r["rows"]), 3)

    def test_an_error_or_an_answer_without_limits_fails(self):
        no_rows = claude_usage()
        no_rows["rate_limits"] = {"limits": [], "five_hour": None}
        for what, output in [("error", control_response({"error": "unknown request"}, subtype="error")),
                             ("error without answer", control_response(None)),
                             ("no rate limits", control_response(claude_usage(rate_limits=None))),
                             ("no rows", control_response(no_rows)), ("closed output", b""),
                             ("not json", b"{not json\n")]:
            with self.subTest(what), self.assertRaises(RuntimeError):
                self.read(output)

    def test_no_plan_limits_hides_the_section(self):
        with self.assertRaises(common.NotConfigured):  # an API key, Bedrock or Vertex
            self.read(control_response(claude_usage(rate_limits_available=False, rate_limits=None)))

    def test_nothing_runs_without_claude_or_a_cache_folder(self):
        with self.assertRaises(common.NotConfigured):
            self.read(tool=None)
        with mock.patch.object(claude, "find_tool", lambda name: "/demo/bin/claude"), \
                self.assertRaisesRegex(RuntimeError, "no cache folder"):
            claude.read({})
        self.assertEqual(self.started, [])

    def test_a_file_in_the_working_folder_keeps_claude_from_starting(self):
        workspace = os.path.join(self.cache, claude.WORKSPACE)
        os.makedirs(workspace)
        with open(os.path.join(workspace, "CLAUDE.md"), "w") as f:
            f.write("demo")
        with self.assertRaisesRegex(OSError, "not empty"):
            self.read()
        self.assertEqual(self.started, [])
        self.assertEqual(os.listdir(workspace), ["CLAUDE.md"])

    def test_no_answer_in_time_stops_claude(self):
        for settings, patch in [({}, 0.3), ({"timeout_seconds": 1}, 30)]:  # its own limit, or the provider's
            with self.subTest(settings=settings), mock.patch.object(claude, "TIMEOUT", patch):
                start = time.monotonic()
                with self.assertRaisesRegex(RuntimeError, "in time"):
                    self.read(b"", settings, stay_open=True, exits=False)
                self.assertLess(time.monotonic() - start, 1.5)
                self.assertTrue(self.fake.killed)

    def test_after_a_timeout_claude_gets_the_rest_of_the_providers_time_to_exit(self):
        with mock.patch.object(claude, "TIMEOUT", 0.3), self.assertRaisesRegex(RuntimeError, "in time"):
            self.read(b"", stay_open=True, exits=False)  # the default provider timeout: 15 s
        self.assertGreater(self.fake.waits[0], 1)
        self.assertLessEqual(self.fake.waits[0], claude.EXIT_WAIT)
        self.assertTrue(self.fake.killed)  # it did not exit (the fake raises at once instead of waiting)

    def test_after_a_timeout_with_no_provider_time_left_claude_gets_the_shortest_wait(self):
        with self.assertRaisesRegex(RuntimeError, "in time"):
            self.read(b"", {"timeout_seconds": 1}, stay_open=True, exits=False)
        self.assertEqual(self.fake.waits[0], 0.1)

    def test_after_an_answer_in_time_claude_gets_at_most_exit_wait_to_exit(self):
        self.read()
        self.assertEqual(self.fake.waits, [claude.EXIT_WAIT])  # the provider's time has far more left
        self.assertFalse(self.fake.killed)

    def test_too_much_output_fails(self):
        with mock.patch.object(claude, "MAX_LINE", 100), self.assertRaisesRegex(RuntimeError, "too long"):
            self.read(b"x" * 200 + b"\n" + control_response(claude_usage()))
        with mock.patch.object(claude, "MAX_LINE", 100), self.assertRaisesRegex(RuntimeError, "too long"):
            self.read(b"x" * 200, stay_open=True)  # no line end at all
        with mock.patch.object(claude, "MAX_TOTAL", 500), self.assertRaisesRegex(RuntimeError, "too much"):
            self.read(b"{}\n" * 300, stay_open=True)

    def test_a_kind_that_is_not_text_gives_a_limit_row_without_a_window(self):
        limits = claude_usage()["rate_limits"]["limits"]
        r = self.read_with(limits=limits + [{"kind": ["session"], "percent": 5}, {"kind": {"a": 1}, "percent": 6}])
        self.assertEqual([(x["label"], x["percent"], x["window"]) for x in r["rows"]],
                         [("5-hour", 37.0, "5h"), ("Weekly", 64.0, "weekly"), ("Weekly Fable", 40.0, None),
                          ("Limit", 5.0, None), ("Limit", 6.0, None)])

    def test_a_limit_whose_percent_is_not_a_finite_number_is_skipped(self):
        for what, bad in self.NOT_NUMBERS.items():
            with self.subTest(what):
                limits = [{"kind": "session", "percent": bad}] + claude_usage()["rate_limits"]["limits"]
                r = self.read_with(limits=limits)
                self.assertEqual([(x["label"], x["percent"]) for x in r["rows"]], self.GOOD_ROWS)

    def test_a_legacy_limit_whose_utilization_is_not_a_finite_number_is_skipped(self):
        for what, bad in self.NOT_NUMBERS.items():
            with self.subTest(what):
                older = claude_usage()
                del older["rate_limits"]["limits"]
                older["rate_limits"]["seven_day_opus"] = {"utilization": bad, "resets_at": None}
                r = self.read(control_response(older))
                self.assertEqual([(x["label"], x["percent"]) for x in r["rows"]], self.GOOD_ROWS[:2])

    def test_a_legacy_key_that_is_not_text_is_skipped(self):
        rows = claude._legacy_rows({5: {"utilization": 3}, "five_hour": {"utilization": 4}})  # json gives only text
        self.assertEqual([(x["label"], x["percent"]) for x in rows], [("5-hour", 4.0)])

    def test_a_model_name_that_is_not_text_is_ignored(self):
        for model, label in [({"display_name": {"name": "Fable"}, "id": None}, "Weekly model"),
                             ({"display_name": ["Fable"], "id": None}, "Weekly model"),
                             ({"display_name": {"name": "Demo"}, "id": "Fable"}, "Weekly Fable")]:
            with self.subTest(model=model):
                limits = claude_usage()["rate_limits"]["limits"]
                limits[2]["scope"] = {"model": model, "surface": ["Demo"]}
                self.assertEqual(self.read_with(limits=limits)["rows"][2]["label"], label)

    def test_a_surface_whose_percent_of_limit_is_not_a_number_is_left_out(self):
        good = {"key": "claude_code", "display_name": "Claude Code", "percent_of_limit": 50}
        bad = [{"key": "chat", "display_name": "Chats", "percent_of_limit": x}
               for x in ({"demo": "x" * 40}, ["y" * 40], "33", True, float("nan"))]
        r = self.read_with(seven_day_breakdown={"rows": [good] + bad})
        self.assertEqual(r["details"], ["This week by surface (% of limit): Claude Code 50%",
                                        "Fable share: 50% of the weekly limit, 40% used"])

    def test_a_surface_name_that_is_not_text_is_not_shown(self):
        rows = [{"key": "chat", "display_name": {"demo": "x"}, "percent_of_limit": 10},
                {"key": ["demo"], "display_name": ["demo"], "percent_of_limit": 5}]
        r = self.read_with(seven_day_breakdown={"rows": rows})
        self.assertEqual(r["details"][0], "This week by surface (% of limit): chat 10%, ? 5%")

    def test_a_share_whose_allowance_is_not_a_number_is_skipped(self):
        bad = [{"limit_index": 2, "used_percent_of_weekly": 40, "allowance_percent_of_weekly": x}
               for x in ({"demo": 1}, [50], "50", True, float("nan"))]
        r = self.read_with(weekly_scoped_shares=bad + claude_usage()["rate_limits"]["weekly_scoped_shares"])
        self.assertEqual(r["details"][1:], ["Fable share: 50% of the weekly limit, 40% used"])

    def test_a_used_share_that_is_not_a_number_shows_as_a_question_mark(self):
        shares = [{"limit_index": 2, "allowance_percent_of_weekly": 50}]  # none at all
        shares += [dict(shares[0], used_percent_of_weekly=x) for x in ({"demo": 1}, ["40"], "40", True, None)]
        r = self.read_with(weekly_scoped_shares=shares)
        self.assertEqual(r["details"][1:], ["Fable share: 50% of the weekly limit, ?% used"] * 6)

    def test_a_percentage_that_is_a_float_prints_compactly(self):
        rows = [{"display_name": "Claude Code", "percent_of_limit": 50.0},
                {"display_name": "Chats", "percent_of_limit": 100 / 3}]
        r = self.read_with(seven_day_breakdown={"rows": rows}, weekly_scoped_shares=[
            {"limit_index": 2, "used_percent_of_weekly": 12.5, "allowance_percent_of_weekly": 200 / 3}])
        self.assertEqual(r["details"], ["This week by surface (% of limit): Claude Code 50%, Chats 33.3333%",
                                        "Fable share: 66.6667% of the weekly limit, 12.5% used"])

    def test_only_the_first_12_limits_are_looked_at(self):
        answer = claude_usage()
        answer["rate_limits"]["limits"] = [{"kind": "weekly_scoped", "percent": 1,
                                            "scope": {"model": {"display_name": f"M{i}"}}} for i in range(5000)]
        r = self.read_answer(answer)
        self.assertEqual([x["label"] for x in r["rows"]], [f"Weekly M{i}" for i in range(12)])

    def test_only_the_first_12_legacy_limits_become_rows(self):
        answer = claude_usage()
        del answer["rate_limits"]["limits"]
        answer["rate_limits"].update((f"seven_day_m{i}", {"utilization": 1}) for i in range(5000))
        r = self.read_answer(answer)
        self.assertEqual([x["label"] for x in r["rows"]], ["5-hour", "Weekly"] + [f"Weekly m{i}" for i in range(10)])

    def test_only_the_first_12_surfaces_and_shares_are_listed(self):
        answer = claude_usage()
        answer["rate_limits"]["seven_day_breakdown"]["rows"] = [{"key": f"s{i}", "percent_of_limit": 1}
                                                                for i in range(5000)]
        answer["rate_limits"]["weekly_scoped_shares"] = [{"limit_index": 2, "used_percent_of_weekly": 1,
                                                          "allowance_percent_of_weekly": 2}] * 5000
        surfaces, *share_lines = self.read_answer(answer)["details"]
        self.assertEqual(surfaces, "This week by surface (% of limit): " + ", ".join(f"s{i} 1%" for i in range(12)))
        self.assertEqual(share_lines, ["Fable share: 2% of the weekly limit, 1% used"] * 12)

    def test_names_and_kinds_from_the_answer_add_no_menu_line_or_action(self):
        evil = "|\n--\"' | bash=/bin/sh"
        answer = claude_usage()
        answer["rate_limits"].update(
            limits=[{"kind": evil, "percent": 10},
                    {"kind": "weekly_scoped", "percent": 20, "scope": {"model": {"display_name": evil}}}],
            seven_day_breakdown={"rows": [{"display_name": evil, "percent_of_limit": 5},
                                          {"key": evil, "percent_of_limit": 6}]},
            weekly_scoped_shares=[{"limit_index": 1, "used_percent_of_weekly": 1, "allowance_percent_of_weekly": 2}])
        older = json.loads(json.dumps(answer))
        del older["rate_limits"]["limits"]
        older["rate_limits"][evil] = {"utilization": 7}
        for shape, a in (("current", answer), ("older", older)):
            with self.subTest(shape):
                r = render.normalize(self.read(control_response(a)))
                lines = menu_lines(render.menu([("claude", r)], NOW))
                for line in lines:
                    self.assertLessEqual(line.count(" | "), 1, line)
                    self.assertNotIn("bash", swiftbar_params(line), line)
                self.assertTrue(any("bash=/bin" in x.split(" | ")[0] for x in lines))  # shown, as text


class GeminiAgy(unittest.TestCase):
    """The second Gemini source: `agy -p "/usage" --output-format json`, used when Antigravity's local server is not
    running or does not answer. No test runs agy: gemini.run and gemini.find_tool are guarded and faked here."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.cache = os.path.join(self.tmp.name, "cache")
        self.agy = os.path.join(self.tmp.name, "bin", "agy")
        os.makedirs(os.path.dirname(self.agy))
        with open(self.agy, "w") as f:
            f.write("not run")
        self.calls = []

    def fake_run(self, version="1.5.18\n", answer=None, code=0, raw=None, fail=None, during=None):
        """agy: prints `version` for --version; for /usage calls `during`, then raises `fail` if given, else prints
        `raw` or the JSON of `answer` (a good answer by default) with exit code `code`."""
        def run(argv, timeout, cwd=None):
            self.calls.append((list(argv), timeout, cwd))
            if argv[1:] == ["--version"]:
                return 0, version, ""
            if during:
                during()
            if fail is not None:
                raise fail
            return code, json.dumps(agy_usage() if answer is None else answer) if raw is None else raw, ""
        return run

    def read(self, settings=None, **fake):
        with mock.patch.object(gemini, "find_tool", lambda name: self.agy if name == "agy" else None), \
                mock.patch.object(gemini, "run", self.fake_run(**fake)):
            return gemini.read(dict({"cache_dir": self.cache}, **(settings or {})))

    def read_fails(self, **fake):
        """read() with this fake gives no rows (agy not run, or no usable answer); returns the state file after it."""
        with self.assertRaises(common.NotConfigured):
            self.read(**fake)
        return self.state()

    def state(self):
        return common.read_json(os.path.join(self.cache, gemini.AGY_OFF_FILE))

    def set_state(self, **state):
        common.write_private_json(self.cache, gemini.AGY_OFF_FILE, dict({"binary": gemini._agy_identity(self.agy)},
                                                                      **state))

    def age(self, seconds):
        """Moves the state file's time `seconds` back, as if that much time had passed since it was written."""
        state = self.state()
        common.write_private_json(self.cache, gemini.AGY_OFF_FILE, dict(state, time=state["time"] - seconds))

    def assert_not_run(self, **fake):
        """read() starts no process at all, not even `agy --version`."""
        self.calls = []
        self.read_fails(**fake)
        self.assertEqual(self.calls, [])

    def test_rows_and_labels_match_the_local_summary(self):
        r = render.normalize(self.read())
        self.assertEqual([x["label"] for x in r["rows"]], SUMMARY_LABELS)
        self.assertEqual([round(x["percent"], 1) for x in r["rows"]], [20.2, 6.2, 0.0, 2.2])
        self.assertEqual([(x["group"], x["window"]) for x in r["rows"]],
                         [("gemini", "5h"), ("gemini", "weekly"), ("3p", "5h"), ("3p", "weekly")])
        self.assertEqual(r["details"], ["Source: Antigravity CLI (agy)"])

    def test_a_window_not_started_has_no_reset_time(self):
        r = render.normalize(self.read())
        resets = {x["label"]: x["resets"] for x in r["rows"]}
        self.assertIsNone(resets["Claude GPT 5-hour"])  # 1970-01-01T00:00:00Z, not "reset time passed"
        self.assertEqual(resets["Gemini 5-hour"], common.to_epoch("2031-05-26T13:00:00Z"))

    def test_exact_command_no_input_and_a_private_empty_working_folder(self):
        self.read()
        (version, t1, cwd1), (usage, t2, cwd2) = self.calls
        self.assertEqual(version, [self.agy, "--version"])
        self.assertIsNone(cwd1)
        self.assertEqual(usage, [self.agy, "-p", "/usage", "--output-format", "json", "--mode", "plan", "--sandbox",
                                 "--print-timeout", "8s", "--log-file", os.devnull])
        self.assertNotIn("--dangerously-skip-permissions", usage)
        self.assertEqual((t1, t2), (gemini.AGY_VERSION_TIMEOUT, gemini.AGY_TIMEOUT))
        self.assertEqual(cwd2, os.path.join(self.cache, gemini.AGY_WORKSPACE))
        self.assertEqual(os.listdir(cwd2), [])
        self.assertEqual(stat.S_IMODE(os.lstat(cwd2).st_mode), 0o700)

    def test_common_run_gives_no_input(self):
        with mock.patch.object(common.subprocess, "Popen") as popen:
            popen.return_value.communicate.return_value = ("", "")
            popen.return_value.returncode = 0
            self.assertEqual(common.run(["/bin/true"], 5, cwd="/tmp"), (0, "", ""))
        kwargs = popen.call_args.kwargs
        self.assertIs(kwargs["stdin"], subprocess.DEVNULL)
        self.assertEqual((kwargs["cwd"], kwargs["env"], kwargs["start_new_session"]), ("/tmp", common.ENV, True))

    def test_an_older_or_unknown_agy_is_never_asked(self):
        for version in ("1.5.17\n", "1.4.99\n", "0.9.0\n", "agy 1.5.18\n", "", "1.5\n", "x" * 100):
            self.calls = []
            with self.subTest(version=version), self.assertRaises(common.NotConfigured):
                self.read(version=version)
            self.assertEqual([c[0][1:] for c in self.calls], [["--version"]])  # only the version was asked
        for version in ("1.5.18", "1.5.19\n", "1.6.0\n", "2.0.0\n"):
            self.calls = []
            self.assertEqual(len(self.read(version=version)["rows"]), 4)

    def test_a_model_turn_turns_agy_off_until_the_binary_changes(self):
        turn = agy_usage(num_turns=1, command=None, response="Here is your usage ...")
        for answer in (turn, agy_usage(usage={"input_tokens": 12, "output_tokens": 0}), agy_usage(command=None),
                       agy_usage(command={"name": "something-else", "data": {}})):
            shutil.rmtree(self.cache, ignore_errors=True)
            with self.subTest(answer=answer), self.assertRaises(common.NotConfigured):
                self.read(answer=answer)
            self.assertEqual(sorted(self.state()), ["binary", "time"])  # off for good: no failure count, no pause
            self.calls = []
            with self.assertRaises(common.NotConfigured):
                self.read()  # a good answer would be there now, but agy is not run again
            self.assertEqual(self.calls, [])
        with open(self.agy, "a") as f:
            f.write(" changed")  # an updated agy (other size) is tried again
        self.assertEqual(len(self.read()["rows"]), 4)

    def test_answers_that_are_not_the_commands_own_give_no_rows(self):
        for answer in (agy_usage(status="ERROR"), agy_usage(num_turns=None), {"status": "SUCCESS"}, [], "text",
                       agy_usage(groups=[]), agy_usage(groups="x"), agy_usage(groups=[{"name": "G", "buckets": 7}])):
            shutil.rmtree(self.cache, ignore_errors=True)
            with self.subTest(answer=answer), self.assertRaises(common.NotConfigured):
                self.read(answer=answer)
        shutil.rmtree(self.cache, ignore_errors=True)
        self.calls = []
        with self.assertRaises(common.NotConfigured):
            self.read(code=1)  # a failed run, even with a good-looking answer
        self.assertEqual(len(self.calls), 2)

    def test_text_that_is_not_json_or_too_long_is_ignored(self):
        for out in ("not json", "{" * 100000, json.dumps(agy_usage()) + " " * gemini.AGY_MAX_OUTPUT):
            shutil.rmtree(self.cache, ignore_errors=True)  # the pause of the one before would keep agy from running

            def run(argv, timeout, cwd=None, out=out):
                return 0, "1.5.18" if argv[1:] == ["--version"] else out, ""
            with self.subTest(out=out[:20]), \
                    mock.patch.object(gemini, "find_tool", lambda name: self.agy), \
                    mock.patch.object(gemini, "run", run), \
                    self.assertRaises(common.NotConfigured):
                gemini.read({"cache_dir": self.cache})

    def test_turned_off_in_settings_or_without_a_cache_folder(self):
        with self.assertRaises(common.NotConfigured):
            self.read({"agy": False})
        with self.assertRaises(common.NotConfigured):
            gemini.read({})  # no cache folder: no working folder for agy, so agy is not looked for
        self.assertEqual(self.calls, [])

    def test_the_local_server_comes_first_and_agy_follows_when_it_fails(self):
        with mock.patch.object(gemini, "hub", return_value=(1234, "demo-csrf-token")), \
                mock.patch.object(gemini, "localhost_json",
                                  lambda port, path, *a, **k: gemini_summary() if path == gemini.SUMMARY_PATH
                                  else gemini_status()):
            r = self.read()
        self.assertEqual(r["details"], ["Plan: Example Plan", "Source: Antigravity"])
        self.assertEqual(self.calls, [])

        def fail(*args, **kwargs):
            raise ConnectionRefusedError("no server")

        with mock.patch.object(gemini, "hub", return_value=(1234, "demo-csrf-token")), \
                mock.patch.object(gemini, "localhost_json", fail):
            r = self.read()
        self.assertEqual(r["details"], ["Source: Antigravity CLI (agy)"])

    def test_agy_is_skipped_when_it_could_not_finish_in_time(self):
        with self.assertRaises(common.NotConfigured):
            self.read({"timeout_seconds": 10})  # 9.5 s left: less than the version check plus the /usage run
        self.assertEqual(self.calls, [])
        self.assertEqual(len(self.read({"timeout_seconds": 15})["rows"]), 4)

    def test_local_requests_stay_within_the_providers_time(self):
        seen = []

        def slow(port, path, headers, body, timeout=8):
            seen.append(timeout)
            raise TimeoutError("slow")

        with mock.patch.object(gemini, "hub", return_value=(1234, "demo-csrf-token")), \
                mock.patch.object(gemini, "localhost_json", slow), \
                mock.patch.object(gemini.time, "monotonic", side_effect=[100.0, 100.0, 105.0, 105.0, 105.0, 105.0]):
            with self.assertRaisesRegex(common.Unavailable, "Antigravity did not answer"):
                self.read({"timeout_seconds": 8})
        self.assertEqual(seen, [5, 2.5])  # the summary's 5 s, then only what is left of 7.5 s for GetUserStatus

    def test_a_symlinked_working_folder_is_refused(self):
        os.makedirs(self.cache)
        os.symlink(self.tmp.name, os.path.join(self.cache, gemini.AGY_WORKSPACE))
        with self.assertRaises(common.NotConfigured):
            self.read()
        self.assertEqual([c[0][1:] for c in self.calls], [["--version"]])
        self.assertIsNone(self.state())  # nothing recorded for a run that never started

    def test_a_file_in_the_working_folder_keeps_agy_from_starting(self):
        workspace = os.path.join(self.cache, gemini.AGY_WORKSPACE)
        os.makedirs(workspace)
        with open(os.path.join(workspace, "GEMINI.md"), "w") as f:
            f.write("demo")
        state = self.read_fails()
        self.assertEqual([c[0][1:] for c in self.calls], [["--version"]])
        self.assertIsNone(state)  # no gemini-agy-off.json: the run never started
        self.assertEqual(os.listdir(workspace), ["GEMINI.md"])

    def test_a_timeout_pauses_agy_and_the_next_read_starts_no_process(self):
        state = self.read_fails(fail=subprocess.TimeoutExpired(["agy"], gemini.AGY_TIMEOUT))
        self.assertEqual((state["binary"], state["failures"]), (gemini._agy_identity(self.agy), 1))
        self.assertLess(abs(state["time"] - time.time()), 60)
        self.assert_not_run()  # a good answer would be there now, but the pause is not over

    def test_runs_without_the_commands_own_answer_pause_agy_without_turning_it_off(self):
        error = agy_usage(status="ERROR", command=None, response="Example error text.")  # no turn, no tokens
        for name, fake in [("not JSON", dict(raw="not json")),
                           ("too long", dict(raw=json.dumps(agy_usage()) + " " * gemini.AGY_MAX_OUTPUT)),
                           ("a JSON list", dict(answer=[])), ("ERROR status", dict(answer=agy_usage(status="ERROR"))),
                           ("error answer", dict(answer=error)), ("exit code 1", dict(code=1))]:
            shutil.rmtree(self.cache, ignore_errors=True)
            with self.subTest(name):
                self.assertEqual(self.read_fails(**fake)["failures"], 1)  # a pause, not the permanent shape
                self.assert_not_run()

    def test_the_pause_with_one_failure_more_is_on_disk_before_agy_starts(self):
        self.set_state(time=time.time() - 2 * 3600, failures=2)  # an hour-long pause, over
        seen = []
        self.assertEqual(len(self.read(during=lambda: seen.append(self.state()))["rows"]), 4)
        self.assertEqual([s["failures"] for s in seen], [3])

    def test_the_pause_stays_when_the_plugin_stops_while_agy_runs(self):
        with self.assertRaises(KeyboardInterrupt):  # read() does not catch it: the plugin process ends here
            self.read(fail=KeyboardInterrupt())
        self.assertEqual(self.state()["failures"], 1)

    def test_agy_is_not_started_when_the_pause_cannot_be_written(self):
        def refuse(*args, **kwargs):
            raise OSError("cache folder not writable")

        with mock.patch.object(gemini, "write_private_json", refuse):
            self.read_fails()
        self.assertEqual([c[0][1:] for c in self.calls], [["--version"]])

    def test_agy_runs_again_once_the_pause_is_over(self):
        self.read_fails(code=1)
        self.age(14 * 60)
        self.assert_not_run()
        self.age(2 * 60)  # 16 minutes after the failed run
        self.assertEqual(len(self.read()["rows"]), 4)

    def test_a_second_failure_in_a_row_pauses_agy_for_an_hour(self):
        self.read_fails(code=1)
        self.age(16 * 60)
        self.assertEqual(self.read_fails(code=1)["failures"], 2)
        self.age(16 * 60)
        self.assert_not_run()
        self.age(43 * 60)  # 59 minutes after the second failed run
        self.assert_not_run()
        self.age(2 * 60)
        self.assertEqual(len(self.read()["rows"]), 4)

    def test_the_pause_grows_with_each_failure_in_a_row_up_to_a_day(self):
        for failures, pause in [(1, 900), (2, 3600), (3, 6 * 3600), (4, 24 * 3600), (5, 24 * 3600), (6, 24 * 3600)]:
            with self.subTest(failures=failures):
                self.assertEqual(self.read_fails(code=1)["failures"], failures)
                self.age(pause - 60)
                self.assert_not_run()
                self.age(120)  # a minute after the pause: the next run starts (and fails again)
        self.set_state(time=time.time() - 24 * 3600 - 60, failures=1000)
        self.assertEqual(self.read_fails(code=1)["failures"], 1001)

    def test_a_pause_dated_in_the_future_lasts_no_longer_than_its_length(self):
        self.set_state(time=time.time() + 10 * 60, failures=1)  # the clock was set back since it was written
        self.assert_not_run()
        self.set_state(time=time.time() + 20 * 60, failures=1)
        self.assertEqual(len(self.read()["rows"]), 4)

    def test_a_clean_answer_ends_the_pause_and_the_count_starts_again(self):
        self.set_state(time=time.time() - 7 * 3600, failures=3)  # a six-hour pause, over
        self.assertEqual(len(self.read()["rows"]), 4)
        self.assertIsNone(self.state())
        self.assertEqual(self.read_fails(code=1)["failures"], 1)

    def test_a_model_turn_keeps_agy_off_after_any_pause_would_be_over(self):
        self.read_fails(answer=agy_usage(num_turns=1, command=None, response="Here is your usage ..."))
        self.age(30 * 86400)
        self.assert_not_run()

    def test_a_token_count_nested_inside_usage_is_a_model_turn(self):
        for usage in ({"tokens": {"input": 5}}, {"by_model": [{"input_tokens": 0}, {"output_tokens": 0.5}]}):
            shutil.rmtree(self.cache, ignore_errors=True)
            with self.subTest(usage=usage):
                self.assertEqual(sorted(self.read_fails(answer=agy_usage(usage=usage))), ["binary", "time"])

    def test_num_turns_false_is_not_zero_turns(self):
        self.assertIsNone(gemini.agy_summary(agy_usage(num_turns=False)))
        self.assertIsNotNone(gemini.agy_summary(agy_usage(num_turns=0)))
        self.assertEqual(self.read_fails(answer=agy_usage(num_turns=False))["failures"], 1)

    def test_a_changed_binary_ignores_the_pause_of_the_old_one(self):
        self.set_state(time=time.time(), failures=3)
        with open(self.agy, "a") as f:
            f.write(" changed")  # an updated agy (other size)
        state = self.read_fails(code=1)
        self.assertEqual((state["binary"], state["failures"]), (gemini._agy_identity(self.agy), 1))

    def test_a_state_file_that_is_not_one_for_this_binary_is_ignored(self):
        for content in ("[1, 2]", "not json", "", json.dumps({"time": time.time(), "failures": 2})):
            os.makedirs(self.cache, exist_ok=True)
            with open(os.path.join(self.cache, gemini.AGY_OFF_FILE), "w") as f:
                f.write(content)
            with self.subTest(content=content):
                self.assertEqual(self.read_fails(code=1)["failures"], 1)

    def test_a_malformed_state_file_for_this_binary_keeps_agy_off(self):
        old = time.time() - 30 * 86400  # any pause would be over
        for state in (dict(time=old, failures="x"), dict(time=old, failures=True), dict(time=old, failures=0),
                      dict(time=old, failures=2.0), dict(time=old, failures=None), dict(time="y", failures=1),
                      dict(failures=1), dict(time=float("nan"), failures=1), dict(time=float("inf"), failures=1),
                      dict(time=True, failures=1)):
            with self.subTest(state=state):
                self.set_state(**state)
                self.assert_not_run()

    def test_a_successful_read_leaves_no_state_file(self):
        self.assertEqual(len(self.read()["rows"]), 4)
        self.assertFalse(os.path.exists(os.path.join(self.cache, gemini.AGY_OFF_FILE)))


class WindowFields(unittest.TestCase):
    """The machine-readable `window` and `group` of a row: set where the provider says which window a row is."""

    def test_claude_rows(self):
        limits = [{"kind": "session", "percent": 27}, {"kind": "weekly_all", "percent": 53},
                  {"kind": "weekly_scoped", "percent": 68, "scope": {"model": {"display_name": "Opus"}}},
                  {"kind": "new_kind", "percent": 5}]
        self.assertEqual([(x["window"], x["group"]) for x in claude.rows_from_limits(limits)],
                         [("5h", None), ("weekly", None), (None, None), (None, None)])
        legacy = claude._legacy_rows({"five_hour": {"utilization": 3}, "seven_day": {"utilization": 4},
                                      "seven_day_opus": {"utilization": 5}})
        self.assertEqual([(x["label"], x["window"]) for x in legacy],
                         [("5-hour", "5h"), ("Weekly", "weekly"), ("Weekly Opus", None)])

    def test_codex_rows(self):
        rows, _ = codex.parse({"rateLimits": {"primary": {"usedPercent": 23, "windowDurationMins": 300},
                                              "secondary": {"usedPercent": 62, "windowDurationMins": 10080}}})
        self.assertEqual([(x["window"], x["group"]) for x in rows], [("5h", None), ("weekly", None)])
        self.assertEqual([codex.window_kind(m) for m in (300, 10080, 1440, None, 0)],
                         ["5h", "weekly", None, None, None])

    def test_normalize_keeps_only_short_lowercase_ids(self):
        good = render.normalize({"rows": [{"label": "a", "percent": 1, "window": "5h", "group": "3p"}]})["rows"][0]
        self.assertEqual((good["window"], good["group"]), ("5h", "3p"))
        for bad in ("5H", "a b", "x" * 17, "-x", "../x", "", 5, True, None, ["5h"], "5h\n", "é"):
            x = render.normalize({"rows": [{"label": "a", "window": bad, "group": bad}]})["rows"][0]
            self.assertEqual((x["window"], x["group"]), (None, None), repr(bad))

    def test_row_helper_defaults(self):
        self.assertEqual(common.row("a", 1.0), {"label": "a", "percent": 1.0, "value": None, "resets": None,
                                                "window": None, "group": None})


# ---- menu bar rings -------------------------------------------------------------------------------------------

PNG_SIGNATURE = b"\x89PNG\r\n\x1a\n"
PNG_BUILT = 32 * 1024 * 1024  # make_png builds the scanlines of a picture up to this many bytes of them


def png_chunk(kind, body=b"", crc=None):
    """One PNG chunk: length, type, body and checksum (`crc` puts another number in its place)."""
    crc = zlib.crc32(kind + body) if crc is None else crc
    return struct.pack(">I", len(body)) + kind + body + struct.pack(">I", crc)


def png_header(width, height=44, colour_type=6, methods=(0, 0, 0)):
    """The IHDR chunk: 8 bits per sample; methods: compression, filter, interlace."""
    return png_chunk(b"IHDR", struct.pack(">IIBBBBB", width, height, 8, colour_type, *methods))


def png_pixels(width, height=44, samples=4):
    """The zlib stream of a picture with every sample 0 (transparent): per row a filter byte 0, then the samples."""
    return zlib.compress(bytes(height * (1 + samples * width)))


def make_png(width, height=44, colour_type=6, end=True, body=None):
    """A complete PNG (made here, nothing drawn): IHDR with these values, one IDAT with every sample 0, IEND; `body`
    replaces the IDAT chunk with other chunks. Only a picture too large to build (the logo tests' header checks, over
    PNG_BUILT bytes of scanlines) gets a single byte in its IDAT instead."""
    if body is None:
        samples = 3 if colour_type == 2 else 4
        built = height * (1 + samples * width) <= PNG_BUILT
        body = png_chunk(b"IDAT", png_pixels(width, height, samples) if built else zlib.compress(b"\x00"))
    data = PNG_SIGNATURE + png_header(width, height, colour_type) + body
    return data + png_chunk(b"IEND") if end else data


def flipped(data, at):
    """`data` with one bit of its byte at `at` changed."""
    at %= len(data)
    return data[:at] + bytes([data[at] ^ 1]) + data[at + 1:]


def b64(data):
    import base64
    return base64.b64encode(data).decode("ascii")


def ring_results(gemini_group_rows=True):
    """Shown providers in menu order, as main passes them (normalized), with made-up values."""
    future = NOW + 3600
    rows = {
        "claude": [common.row("5-hour", 31.0, resets=future, window="5h"),
                   common.row("Weekly", 57.0, resets=future, window="weekly"),
                   common.row("Weekly Opus", 88.0, resets=future)],
        "codex": [common.row("5-hour", 82.0, resets=future, window="5h"),
                  common.row("Weekly", 40.0, resets=future, window="weekly")],
        "gemini": [common.row("Gemini 5-hour", 12.0, resets=future, window="5h", group="gemini"),
                   common.row("Gemini Weekly", 94.0, resets=future, window="weekly", group="gemini"),
                   common.row("Claude GPT 5-hour", 3.0, window="5h", group="3p"),
                   common.row("Claude GPT Weekly", 1.0, window="weekly", group="3p")]
        if gemini_group_rows else [common.row("All models", 0.0, resets=future)],
        "copilot": [common.row("AI credits", 26.0, value="1,560 / 6,000", resets=future)],
        "foundry": [common.row("This month", value="$3.40")],
    }
    return [(k, render.normalize(res(k.upper(), v))) for k, v in rows.items()]


class RingSpecs(unittest.TestCase):
    """Which values the rings show: picked by the rows' window and group, never by label."""

    def specs(self, results=None, chosen=None):
        return ring.specs(ring_results() if results is None else results,
                          ring.groups(None) if chosen is None else chosen, NOW)

    def test_a_failed_read_marks_the_ring_stale_and_keeps_its_old_values(self):
        """main keeps the last values with status "unknown" when this run's read failed (or timed out)."""
        results = [(k, dict(r, status="unknown", time=NOW - 3600) if k == "gemini" else r) for k, r in ring_results()]
        by_key = {x["key"]: x for x in self.specs(results)}
        self.assertEqual({k: x["stale"] for k, x in by_key.items()},
                         {"claude": False, "codex": False, "gemini": True, "copilot": False})
        self.assertEqual((by_key["gemini"]["right"], by_key["gemini"]["left"]), (12.0, 94.0))

    def test_claude_and_codex_arcs_come_from_their_windows(self):
        by_key = {x["key"]: x for x in self.specs()}
        self.assertEqual((by_key["claude"]["right"], by_key["claude"]["left"]), (31.0, 57.0))  # not Weekly Opus 88
        self.assertEqual((by_key["codex"]["right"], by_key["codex"]["left"]), (82.0, 40.0))
        relabelled = [("claude", render.normalize(res("CLAUDE", [common.row("x", 9.0, window="weekly"),
                                                                  common.row("5-hour", 70.0)])))]
        self.assertEqual([(x["right"], x["left"]) for x in self.specs(relabelled)], [(None, 9.0)])  # labels ignored

    def test_copilot_fills_both_arcs_with_its_one_limit(self):
        copilot = next(x for x in self.specs() if x["key"] == "copilot")
        self.assertEqual((copilot["right"], copilot["left"], copilot["single"]), (26.0, 26.0, True))

    def test_foundry_and_hidden_providers_get_no_ring_and_order_follows_the_menu(self):
        self.assertEqual([x["key"] for x in self.specs()], ["claude", "codex", "gemini", "copilot"])
        shown = [r for r in ring_results() if r[0] in ("copilot", "claude")][::-1]  # hidden ones are not in results
        self.assertEqual([x["key"] for x in self.specs(shown)], ["copilot", "claude"])
        self.assertEqual(self.specs([]), [])

    def test_gemini_follows_the_chosen_group(self):
        gemini = next(x for x in self.specs() if x["key"] == "gemini")
        self.assertEqual((gemini["right"], gemini["left"], gemini["name"]), (12.0, 94.0, "Gemini"))
        gemini = next(x for x in self.specs(chosen={"gemini": "3p"}) if x["key"] == "gemini")
        self.assertEqual((gemini["right"], gemini["left"], gemini["name"]), (3.0, 1.0, "Gemini (Claude GPT)"))
        fallback = next(x for x in self.specs(ring_results(gemini_group_rows=False)) if x["key"] == "gemini")
        self.assertEqual((fallback["right"], fallback["left"]), (None, None))  # per-model rows: track only

    def test_stale_missing_or_unreadable_values_give_no_value(self):
        stale = [("codex", render.normalize(res("CODEX", [common.row("5-hour", 44.0, resets=NOW - 60, window="5h"),
                                                         common.row("Weekly", None, window="weekly")])))]
        self.assertEqual([(x["right"], x["left"]) for x in self.specs(stale)], [(None, None)])
        failed = [("claude", render.normalize({"title": "CLAUDE", "status": "unknown", "note": "Couldn't read"}))]
        self.assertEqual([(x["key"], x["right"], x["left"]) for x in self.specs(failed)], [("claude", None, None)])

    def test_groups_setting_falls_back_to_the_default(self):
        self.assertEqual(ring.groups({"gemini": "3p"}), {"gemini": "3p"})
        for value in (None, [], "3p", {"gemini": "evil"}, {"gemini": ["3p"]}, {"other": "3p"}):
            self.assertEqual(ring.groups(value), {"gemini": "gemini"}, repr(value))


class RingDrawing(unittest.TestCase):
    """The drawing's argument list, its strict output check and the cache. ring.run is faked: no osascript."""

    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.cache = os.path.join(folder.name, "cache")
        self.specs = ring.specs(ring_results(), ring.groups(None), NOW)
        self.pair = (b64(make_png(296)), b64(make_png(296)))
        self.calls = []  # the user's logo folder is the empty guard folder: every ring shows its initials

    def fake_run(self, answer=None):
        def fake(argv, timeout):
            self.calls.append((argv, timeout))
            return answer if answer is not None else (0, f"{self.pair[0]}\n{self.pair[1]}\n", "")
        return mock.patch.object(ring, "run", fake)

    def test_inputs_round_and_classify_the_values(self):
        values = ring.inputs((True, 94.4), self.specs)
        self.assertEqual(values["gauge"], [True, render.icon(94.4), "94%", "r"])
        self.assertEqual(values["rings"][0], ["2", "Cl", None, None, "31", "n", "57", "n"])
        self.assertEqual(values["rings"][1][4:], ["82", "o", "40", "n"])  # orange from 75%
        self.assertEqual(values["rings"][2][4:], ["12", "n", "94", "r"])  # red from 90%
        self.assertEqual(values["rings"][3], ["1", "Cp", None, None, "26", "n", "26", "n"])  # one limit: one arc
        self.assertEqual(ring.inputs((False, None), [dict(self.specs[0], right=None, left=150.0)]),
                         {"gauge": [False, render.icon(None), "–", "n"],
                          "rings": [["2", "Cl", None, None, "", "n", "100", "r"]]})

    def test_a_stale_ring_draws_its_old_values_faded(self):
        """Old values (the last read failed) get the level "s" instead of their colour; a missing one stays empty."""
        stale = [dict(self.specs[0], stale=True), dict(self.specs[2], stale=True, right=None)]
        values = ring.inputs((True, 94.0), stale)
        self.assertEqual([x[4:] for x in values["rings"]], [["31", "s", "57", "s"], ["", "n", "94", "s"]])
        self.assertEqual(ring.arguments(values)[-8:], ["2", "Ge", "", "", "", "n", "94", "s"])
        self.assertIn("level === 's' ? rgb(fg, STALE_ALPHA)", ring.SCRIPT)
        with self.assertRaises(ValueError):  # the gauge has no faded level
            ring.arguments(dict(values, gauge=[True, render.icon(94.0), "94%", "s"]))

    def test_script_is_fixed_and_values_are_arguments(self):
        argv = ring.arguments(ring.inputs((True, 94.0), self.specs))
        self.assertEqual(argv[:5], ["/usr/bin/osascript", "-l", "JavaScript", "-e", ring.SCRIPT])
        self.assertEqual(argv[5:11], ["strip", "1", render.icon(94.0), "94%", "r", "4"])
        self.assertEqual(argv[11:19], ["2", "Cl", "", "", "31", "n", "57", "n"])
        self.assertEqual(argv[-8:], ["1", "Cp", "", "", "26", "n", "26", "n"])
        self.assertEqual(len(argv), 11 + 4 * 8)
        self.assertNotIn("argv[", ring.SCRIPT.split("function run(argv)")[0])  # no code before run()
        good = ring.inputs((True, 50.0), self.specs[:1])
        bad_values = [("gauge", [True, "evil.symbol", "50%", "n"]), ("gauge", [True, render.icon(50), "50%'", "n"]),
                      ("gauge", [True, render.icon(50), "50%", "x"]),
                      ("rings", [["2", "Zz", None, None, "1", "n", "2", "n"]]),
                      ("rings", [["3", "Cl", None, None, "1", "n", "2", "n"]]),
                      ("rings", [["2", "Cl", ("/tmp/claude.svg", 1, 1), None, "1", "n", "2", "n"]]),
                      ("rings", [["2", "Cl", None, (ring.LOGO_DIR + "x/claude.pdf", 1, 1), "1", "n", "2", "n"]]),
                      ("rings", [["2", "Cl", None, None, "101", "n", "2", "n"]]),
                      ("rings", [["2", "Cl", None, None, "5.5", "n", "2", "n"]]),
                      ("rings", [["2", "Cl", None, None, "1", "n", "-2", "n"]]),
                      ("rings", [["2", "Cl", None, None, "1", "x", "2", "n"]]),
                      ("rings", [["2", "Cl", None, None, "1", "n", "2", "n"]] * (ring.MAX_RINGS + 1))]
        for key, value in bad_values:
            with self.assertRaises(ValueError, msg=repr(value)):
                ring.arguments(dict(good, **{key: value}))

    def test_output_is_checked_strictly(self):
        a, b = self.pair
        self.assertEqual(ring.parse(0, f"{a}\n{b}\n"), (a, b))
        self.assertEqual(ring.parse(0, f"{a}\n{b}"), (a, b))
        wide = b64(make_png(ring.MAX_WIDTH * ring.SCALE + 1))
        for code, out in [(1, f"{a}\n{b}\n"), (0, a), (0, f"{a}\n{b}\n{a}\n"), (0, ""), (0, None), (-9, ""),
                          (0, f"{a}!\n{b}\n"), (0, f"{a} \n{b}\n"), (0, f"{a}\n{b}\n\n"),
                          (0, f"{a}\n{b64(make_png(300))}\n"),                     # widths differ
                          (0, f"{b64(make_png(296, height=22))}\n{b}\n"),          # not 44 pixels high
                          (0, f"{wide}\n{wide}\n"),                                # too wide
                          (0, f"{b64(make_png(296, colour_type=2))}\n{b}\n"),      # not RGBA
                          (0, f"{b64(make_png(296, end=False))}\n{b}\n"),          # no IEND
                          (0, f"{b64(b'GIF89a' + bytes(60))}\n{b}\n"), (0, "QUJD\nQUJD\n"), (0, "QQ=\nQQ=\n")]:
            self.assertIsNone(ring.parse(code, out), repr((code, out))[:80])
        with mock.patch.object(ring, "MAX_PNG_BYTES", 40):
            self.assertIsNone(ring.parse(0, f"{a}\n{b}\n"))  # over the byte cap

    def refused(self, cases):
        """Every image of {what: bytes} is within the byte cap, and check_png and parse (on either line) refuse it."""
        good = self.pair[0]
        self.assertEqual([what for what, data in cases.items() if len(data) > ring.MAX_PNG_BYTES], [])
        self.assertEqual([what for what, data in cases.items() if ring.check_png(data) is not None
                          or ring.parse(0, f"{b64(data)}\n{good}\n") or ring.parse(0, f"{good}\n{b64(data)}\n")], [])

    def test_png_needs_more_than_a_header_and_a_trailer(self):
        good = make_png(296)
        self.assertEqual(ring.check_png(good), 296)
        idat, end = png_chunk(b"IDAT", png_pixels(296)), png_chunk(b"IEND")
        other = bytes(range(256)) * 352  # 90 KB
        longer = png_chunk(b"IHDR", struct.pack(">IIBBBBBB", 296, 44, 8, 6, 0, 0, 0, 0))
        cases = {"no IDAT": make_png(296, body=b""),
                 "an IHDR length of 999999": good[:8] + struct.pack(">I", 999999) + good[12:],
                 "an IHDR of 14 bytes": PNG_SIGNATURE + longer + idat + end,
                 "90 KB of other bytes for a body": make_png(296, body=other),
                 "90 KB of other bytes after the pixels": make_png(296, body=idat + other)}
        for methods in ((9, 9, 9), (1, 0, 0), (0, 1, 0), (0, 0, 1)):  # compression, filter, interlace: only 0, 0, 0
            cases[f"methods {methods}"] = PNG_SIGNATURE + png_header(296, methods=methods) + idat + end
        self.assertEqual(len(cases["no IDAT"]), 45)
        self.refused(cases)

    def test_png_chunk_checksums_are_checked(self):
        parts = {"IHDR": png_header(296), "pHYs": png_chunk(b"pHYs", struct.pack(">IIB", 5669, 5669, 1)),
                 "IDAT": png_chunk(b"IDAT", png_pixels(296)), "IEND": png_chunk(b"IEND")}
        good = PNG_SIGNATURE + b"".join(parts.values())
        self.assertEqual(ring.check_png(good), 296)
        cases = {}
        for kind, part in parts.items():
            changes = {"another checksum": flipped(part, -1), "a checksum of 0": part[:-4] + bytes(4)}
            if kind != "IEND":
                changes["a changed body under the old checksum"] = flipped(part, -5)
            for what, changed in changes.items():
                cases[f"{kind}: {what}"] = PNG_SIGNATURE + b"".join(dict(parts, **{kind: changed}).values())
        cases["pHYs: a changed type under the old checksum"] = good.replace(b"pHYs", b"pHYt")
        self.refused(cases)
        for at in range(len(good)):  # a damaged file: whichever byte it is
            self.assertIsNone(ring.check_png(flipped(good, at)), at)

    def test_png_pixel_data_must_unpack_to_exactly_its_size(self):
        row = 1 + 4 * 296
        size = 44 * row
        good = png_pixels(296)
        self.assertEqual(zlib.decompress(good), bytes(size))

        def png(stream):
            return make_png(296, body=png_chunk(b"IDAT", stream))
        mixed = b"".join(bytes([y % 5]) + bytes((x + y) % 256 for x in range(row - 1)) for y in range(44))
        for what, stream in {"every sample 0": good, "every filter type, other samples": zlib.compress(mixed),
                             "stored, not compressed": zlib.compress(mixed, 0)}.items():
            self.assertEqual(ring.check_png(png(stream)), 296, what)
        self.refused({what: png(stream) for what, stream in {
            "one row too few": png_pixels(296, 43),
            "one row too many": png_pixels(296, 45),
            "one byte too few": zlib.compress(bytes(size - 1)),
            "one byte too many": zlib.compress(bytes(size + 1)),
            "a zlib stream of nothing": zlib.compress(b""),
            "an empty IDAT": b"",
            "a zlib stream without its last byte": good[:-1],
            "half a zlib stream": good[:len(good) // 2],
            "a byte after the zlib stream": good + b"\x00",
            "a second zlib stream": good + good,
            "not a zlib stream": b"made up, not compressed",
            "no zlib header and trailer": good[2:-4],
            "another checksum in the zlib stream": flipped(good, -1),
            "filter type 5 in the first row": zlib.compress(b"\x05" + bytes(size - 1)),
            "filter type 5 in the last row": zlib.compress(bytes(size - row) + b"\x05" + bytes(row - 1)),
            "filter type 255": zlib.compress(bytes(row) + b"\xff" + bytes(size - row - 1)),
        }.items()})

    def test_png_pixel_data_is_never_unpacked_past_its_size(self):
        bomb = make_png(296, body=png_chunk(b"IDAT", zlib.compress(bytes(32 * 1024 * 1024))))  # 32 MB from 32 KB
        self.refused({"32 MB of pixel data": bomb})
        text = b64(bomb)
        tracemalloc.start()
        try:
            self.assertIsNone(ring.check_png(bomb))
            self.assertIsNone(ring.parse(0, f"{self.pair[0]}\n{text}\n"))
            peak = tracemalloc.get_traced_memory()[1]
        finally:
            tracemalloc.stop()
        self.assertLess(peak, 4 * 1024 * 1024)  # refused at the expected size: the 32 MB were never unpacked

    def test_png_chunks_must_be_in_their_places(self):
        head, end, text = png_header(296), png_chunk(b"IEND"), png_chunk(b"tEXt", b"made up")
        stream = png_pixels(296)
        idat = png_chunk(b"IDAT", stream)

        def png(*chunks):
            return PNG_SIGNATURE + b"".join(chunks)
        good = png(head, idat, end)
        self.assertEqual(ring.check_png(good), 296)
        self.refused({
            "another critical chunk": png(head, png_chunk(b"PLTE", bytes(3)), idat, end),
            "an unknown critical chunk after the pixels": png(head, idat, png_chunk(b"MADE", b"up"), end),
            "a second IHDR": png(head, head, idat, end),
            "a second IHDR after the pixels": png(head, idat, head, end),
            "IDAT chunks apart": png(head, png_chunk(b"IDAT", stream[:20]), text, png_chunk(b"IDAT", stream[20:]),
                                     end),
            "an empty IDAT after another chunk": png(head, idat, text, png_chunk(b"IDAT"), end),
            "a digit in a chunk type": png(head, png_chunk(b"tEX1", b"made up"), idat, end),
            "a space in a chunk type": png(head, idat, png_chunk(b"tE t", b"made up"), end),
            "a letter outside ASCII in a chunk type": png(head, png_chunk(b"t\xc9Xt", b"made up"), idat, end),
            "a chunk longer than the rest": png(head, idat, struct.pack(">I", 500) + text[4:], end),
            "a chunk length of 4 GB": png(head, struct.pack(">I", 2 ** 32 - 1) + text[4:], idat, end),
            "bytes after IEND": good + bytes(3),
            "a chunk after IEND": good + text,
            "a second IEND": good + end,
            "IEND with a body": png(head, idat, png_chunk(b"IEND", b"x")),
            "no IEND": png(head, idat),
            "no IEND, another chunk last": png(head, idat, text),
            "a chunk before IHDR": png(text, head, idat, end),
            "IDAT before IHDR": png(idat, head, end),
            "no IHDR": png(idat, end),
            "no chunk": PNG_SIGNATURE,
            "no signature": good[8:],
        })

    def test_png_cut_short_is_refused_without_an_error(self):
        end = png_chunk(b"IEND")
        good = make_png(296, body=png_chunk(b"pHYs", struct.pack(">IIB", 5669, 5669, 1))
                        + png_chunk(b"IDAT", png_pixels(296)))
        self.assertEqual(ring.check_png(good), 296)
        for length in range(len(good)):
            self.assertIsNone(ring.check_png(good[:length]), length)
            if length != len(good) - len(end):
                self.assertIsNone(ring.check_png(good[:length] + end), length)  # ... and with the trailer put back
        for other in (None, "text", 5, bytearray(good), [good]):
            self.assertIsNone(ring.check_png(other), type(other))

    def test_png_may_have_other_ancillary_chunks_and_several_idat_chunks(self):
        stream = png_pixels(296)
        whole = png_chunk(b"IDAT", stream)
        cuts = (0, 1, 20, 20, len(stream) - 1, len(stream))  # one of the pieces is empty
        pieces = b"".join(png_chunk(b"IDAT", stream[a:b]) for a, b in zip(cuts, cuts[1:]))
        single = b"".join(png_chunk(b"IDAT", stream[n:n + 1]) for n in range(len(stream)))
        before = b"".join([png_chunk(b"sRGB", b"\x00"), png_chunk(b"eXIf", b"MM\x00*\x00\x00\x00\x08\x00\x00"),
                           png_chunk(b"pHYs", struct.pack(">IIB", 5669, 5669, 1)),
                           png_chunk(b"zzZz", bytes(range(256)))])
        after = b"".join([png_chunk(b"tEXt", b"Comment\x00made up"), png_chunk(b"zzZz"), png_chunk(b"abcd", b"\xff")])
        for what, body in {"chunks before": before + whole, "chunks after": whole + after,
                           "chunks before and after": before + whole + after, "several IDAT": pieces,
                           "an IDAT per byte": single, "both": before + pieces + after}.items():
            data = make_png(296, body=body)
            text = b64(data)
            self.assertEqual(ring.check_png(data), 296, what)
            self.assertEqual(ring.check_png(data, 296), 296, what)
            self.assertIsNone(ring.check_png(data, 298), what)
            self.assertEqual(ring.parse(0, f"{text}\n{self.pair[1]}\n"), (text, self.pair[1]), what)
        for width in (1, ring.MAX_WIDTH * ring.SCALE):  # the narrowest and the widest
            self.assertEqual(ring.check_png(make_png(width)), width)

    def test_draw_runs_osascript_with_a_timeout_and_no_shell(self):
        values = ring.inputs((True, 94.0), self.specs)
        with self.fake_run():
            self.assertEqual(ring.draw(values), self.pair)
        self.assertEqual(self.calls, [(ring.arguments(values), ring.TIMEOUT)])
        for failure in (subprocess.TimeoutExpired("osascript", 5), OSError("missing")):
            with mock.patch.object(ring, "run", side_effect=failure):
                self.assertIsNone(ring.draw(values))
        for answer in ((1, "", "error"), (0, "garbage", "")):
            with self.fake_run(answer):
                self.assertIsNone(ring.draw(values))
        self.calls.clear()
        with self.fake_run():
            self.assertIsNone(ring.draw(dict(values, gauge=[True, "evil", "1%", "n"])))
        self.assertEqual(self.calls, [])  # refused before any process

    def test_logo_paths_must_be_the_fixed_file_names(self):
        good = ring.inputs((True, 50.0), self.specs[:1])

        def values(path, initials="Cl", dark=False):
            logo = (path, 1, 1)
            return dict(good, rings=[["2", initials, None if dark else logo, logo if dark else None,
                                      "1", "n", "2", "n"]])
        other_names = ("evil.png", "claude.png.bak", "claude-big.png", "cursor.pdf", "foundry.png", "claude.gif",
                       "claude", ".png", "-light.svg", "claude-.png", "claude-light-dark.svg", "xclaude.png",
                       "claude.png\n", "claude.pngx", "claude svg", "claudexpng")
        bad_paths = [os.path.join(ring.LOGO_DIR, name) for name in other_names]
        # the fixed names outside the logo folder: next to it, below it, relative, and in a logos folder in the project
        package = os.path.join(ROOT, "ai_limits", "logos")
        bad_paths += [ring.LOGO_DIR + "x/claude.svg", os.path.join(ring.LOGO_DIR, "sub", "claude.svg"),
                      os.path.dirname(ring.LOGO_DIR) + "/claude.svg", "claude.svg",
                      os.path.join(package, "claude.pdf"), os.path.join(package, "codex-light.pdf")]
        for path in bad_paths:
            for dark in (False, True):
                bad = values(path, dark=dark)
                with self.assertRaisesRegex(ValueError, "bad logo path", msg=path):
                    ring.arguments(bad)
                with self.fake_run():
                    self.assertIsNone(ring.draw(bad), path)
        self.assertEqual(self.calls, [])  # refused before any process
        for provider, initials in ring.INITIALS.items():  # every name ring.logos() can return
            for variant in ("",) + tuple(f"-{v}" for v in ring.VARIANTS):
                for ext in ring.LOGO_TYPES:
                    path = os.path.join(ring.LOGO_DIR, f"{provider}{variant}.{ext}")
                    self.assertEqual(ring.arguments(values(path, initials))[13:15], [path, ""])
                    self.assertEqual(ring.arguments(values(path, initials, dark=True))[13:15], ["", path])

    def test_strip_is_cached_by_its_inputs(self):
        with self.fake_run():
            self.assertEqual(ring.strip(self.specs, (True, 94.0), self.cache), self.pair)
            self.assertEqual(ring.strip(self.specs, (True, 94.0), self.cache), self.pair)
            self.assertEqual(len(self.calls), 1)  # the second run starts no process
            ring.strip(self.specs, (True, 94.4), self.cache)  # rounds to the same 94%
            self.assertEqual(len(self.calls), 1)
            ring.strip([dict(self.specs[0], right=32.0)] + self.specs[1:], (True, 94.0), self.cache)
            self.assertEqual(len(self.calls), 2)
            path = os.path.join(self.cache, ring.CACHE_FILE)
            with open(path) as f:
                data = json.load(f)
            common.write_private_json(self.cache, ring.CACHE_FILE, dict(data, light="QUJD"))  # not a PNG
            ring.strip([dict(self.specs[0], right=32.0)] + self.specs[1:], (True, 94.0), self.cache)
            self.assertEqual(len(self.calls), 3)  # checked again, drawn again
            self.assertIsNone(ring.strip([], (True, 94.0), self.cache))
            self.assertEqual(len(self.calls), 3)  # no ring: nothing drawn, the text title is used
        self.assertEqual(stat.S_IMODE(os.stat(path).st_mode), 0o600)
        self.assertEqual(stat.S_IMODE(os.stat(self.cache).st_mode), 0o700)
        with self.fake_run((1, "", "")):
            self.assertIsNone(ring.strip(self.specs, (False, None), self.cache))  # failure: no strip

    def test_cached_image_with_a_broken_body_is_not_used(self):
        good = make_png(296)
        broken = {"a changed byte in the pixel data": flipped(good, -20),
                  "other bytes between header and trailer": make_png(296, body=bytes(range(100))),
                  "no pixel data": make_png(296, body=b"")}
        path = os.path.join(self.cache, ring.CACHE_FILE)
        with self.fake_run():
            self.assertEqual(ring.strip(self.specs, (True, 94.0), self.cache), self.pair)
            with open(path) as f:
                data = json.load(f)
            self.assertEqual((data["light"], data["dark"]), self.pair)
            for what, image in broken.items():
                self.assertEqual((image[:33], image[-12:]), (good[:33], good[-12:]), what)  # header and trailer
                for variant in ring.VARIANTS:
                    common.write_private_json(self.cache, ring.CACHE_FILE, dict(data, **{variant: b64(image)}))
                    drawn = len(self.calls)
                    self.assertEqual(ring.strip(self.specs, (True, 94.0), self.cache), self.pair, what)
                    self.assertEqual(len(self.calls), drawn + 1, what)  # the same key, but drawn again
                    with open(path) as f:
                        self.assertEqual(json.load(f), data, what)  # ... and the cache is whole again
                    self.assertEqual(ring.strip(self.specs, (True, 94.0), self.cache), self.pair, what)
                    self.assertEqual(len(self.calls), drawn + 1, what)


class RingLogos(unittest.TestCase):
    """The middle of a ring: the user's own logo files, by fixed names and strict file checks; without a usable one,
    the provider's initials. The project itself ships no logo files."""

    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.dir = os.path.join(folder.name, "logos")
        os.mkdir(self.dir, 0o700)
        self.none = os.path.join(folder.name, "no-logos")
        patch = mock.patch.object(ring, "LOGO_DIR", self.dir)
        patch.start()
        self.addCleanup(patch.stop)

    def put(self, name, data=None, mode=0o600):
        """Writes a logo file; without `data`, a small one that is usable under that name."""
        if data is None:
            data = make_png(32, 32) if name.endswith(".png") else b"<svg/>"
        path = os.path.join(self.dir, name)
        with open(path, "wb") as f:
            f.write(data)
        os.chmod(path, mode)
        return path

    @staticmethod
    def paths(provider):
        return tuple(x[0] if x else None for x in ring.logos(provider))

    def test_without_user_files_every_ring_shows_its_initials(self):
        specs = ring.specs(ring_results(), ring.groups(None), NOW)
        self.assertEqual([x["key"] for x in specs], list(ring.INITIALS))
        for folder in (self.dir, self.none):  # an empty logo folder, and none at all
            with mock.patch.object(ring, "LOGO_DIR", folder):
                for provider in ring.INITIALS:
                    self.assertEqual(ring.logos(provider), (None, None), (folder, provider))
                values = ring.inputs((True, 50.0), specs)
                self.assertEqual([x[1:4] for x in values["rings"]],
                                 [[initials, None, None] for initials in ring.INITIALS.values()])
                argv = ring.arguments(values)
                for n, initials in enumerate(ring.INITIALS.values()):  # two empty logo paths: the script draws text
                    self.assertEqual(argv[12 + 8 * n:15 + 8 * n], [initials, "", ""], (folder, n))
        for name in ("foundry.svg", "cursor.svg", "claude.svg"):
            self.put(name)
        self.assertEqual(ring.logos("foundry"), (None, None))  # no ring, no logo
        self.assertEqual(ring.logos("cursor"), (None, None))  # not a provider: no logo
        self.assertEqual(ring.logos("../claude"), (None, None))

    def test_the_project_ships_no_logo_files(self):
        package = os.path.join(ROOT, "ai_limits")
        self.assertFalse(os.path.lexists(os.path.join(package, "logos")))
        images = [os.path.join(top, name) for top, _, names in os.walk(package) for name in names
                  if os.path.splitext(name)[1].lower() in (".svg", ".pdf", ".png")]
        self.assertEqual(images, [])

    def test_variant_files_win_over_the_plain_one(self):
        svg = self.put("claude.svg")
        self.assertEqual(self.paths("claude"), (svg, svg))
        dark = self.put("claude-dark.png")
        self.assertEqual(self.paths("claude"), (svg, dark))
        png = self.put("codex.png")
        self.assertEqual(self.paths("codex"), (png, png))  # one file for both menu bars
        light = self.put("codex-light.pdf")
        self.assertEqual(self.paths("codex"), (light, png))
        self.put("gemini.svg.bak")
        self.assertEqual(self.paths("gemini"), (None, None))  # not a fixed name: initials

    def test_type_order_and_files_that_fail_a_check(self):
        self.put("claude.pdf")
        target = self.put("elsewhere.svg")
        os.symlink(target, os.path.join(self.dir, "claude.svg"))
        self.assertEqual(self.paths("claude"), (os.path.join(self.dir, "claude.pdf"),) * 2)  # the link is skipped
        self.put("codex.svg", mode=0o620)
        self.assertEqual(self.paths("codex"), (None, None))  # group-writable
        codex = self.put("codex.pdf")
        self.assertEqual(self.paths("codex"), (codex, codex))  # ... the next type is tried
        self.put("gemini.svg", mode=0o602)
        self.put("copilot.svg", data=b"")
        self.assertEqual(self.paths("gemini"), (None, None))  # writable by others
        self.assertEqual(self.paths("copilot"), (None, None))  # empty
        os.remove(os.path.join(self.dir, "copilot.svg"))
        self.put("copilot.svg", data=b"x" * 11)
        with mock.patch.object(ring, "LOGO_MAX_BYTES", 10):
            self.assertEqual(ring.logos("copilot"), (None, None))  # over the size cap
        os.mkfifo(os.path.join(self.dir, "copilot-dark.svg"), 0o600)
        self.assertEqual(self.paths("copilot"), (os.path.join(self.dir, "copilot.svg"),) * 2)  # FIFO skipped
        with mock.patch("os.getuid", return_value=os.getuid() + 1):
            self.assertEqual(ring.logos("copilot"), (None, None))  # owned by someone else

    def test_png_name_needs_a_png_header(self):
        good = make_png(32, 32)
        others = {"JPEG": b"\xff\xd8\xff\xe0\x00\x10JFIF\x00\x01" + bytes(40),
                  "GIF": b"GIF89a" + bytes(40),
                  "TIFF": b"II*\x00" + bytes(40),
                  "text": b"not an image, only some text\n" * 2,
                  "shorter than the header": good[:20],
                  "signature only": good[:8],
                  "signature without IHDR": good[:12] + b"IDAT" + good[16:],
                  "IHDR of another length": good[:8] + b"\x00\x00\x00\x0e" + good[12:],
                  "signature not at the start": b"\n" + good}
        for what, data in others.items():
            self.put("claude.png", data)
            self.assertEqual(ring.logos("claude"), (None, None), what)
        path = self.put("claude.png", good)
        self.assertEqual(self.paths("claude"), (path, path))
        self.put("codex-light.png", others["JPEG"])
        plain = self.put("codex.png")
        self.assertEqual(self.paths("codex"), (plain, plain))  # skipped like any failed check: the next name
        self.put("gemini.png", others["GIF"])
        self.assertEqual(self.paths("gemini"), (None, None))  # ... else the initials

    def test_png_pixel_size_is_capped(self):
        top = ring.LOGO_MAX_PIXELS
        self.assertEqual(top, 2048)
        for width, height in ((0, 32), (32, 0), (0, 0), (top + 1, 32), (32, top + 1), (top + 1, top + 1),
                              (30000, 30000), (2 ** 32 - 1, 1), (1, 2 ** 31)):
            self.put("claude.png", make_png(width, height))  # a small file: only its header says the size
            self.assertEqual(ring.logos("claude"), (None, None), (width, height))
        for width, height in ((top, top), (top, 1), (1, top), (1, 1)):
            path = self.put("claude.png", make_png(width, height))
            self.assertEqual(self.paths("claude"), (path, path), (width, height))

    def test_svg_and_pdf_names_get_no_content_check(self):
        for name in ("claude.svg", "codex.pdf", "gemini-light.svg", "copilot-dark.pdf"):
            for data in (b"<svg/>", b"%PDF-1.4", b"\xff\xd8\xff\xe0 made up", b"x", make_png(30000, 30000)):
                path = self.put(name, data)
                self.assertIn(path, self.paths(name.split(".")[0].split("-")[0]), (name, data[:8]))

    def test_checks_are_made_on_the_opened_file(self):
        target = self.put("elsewhere.png")
        os.symlink(target, os.path.join(self.dir, "claude.png"))
        os.symlink(self.put("elsewhere.pdf"), os.path.join(self.dir, "claude-light.pdf"))
        self.assertEqual(ring.logos("claude"), (None, None))  # a link is not followed
        os.mkfifo(os.path.join(self.dir, "codex.png"), 0o600)
        os.mkfifo(os.path.join(self.dir, "codex-dark.svg"), 0o600)
        self.assertEqual(ring.logos("codex"), (None, None))  # a FIFO (which must not block)
        os.mkdir(os.path.join(self.dir, "gemini.png"), 0o700)
        self.assertEqual(ring.logos("gemini"), (None, None))  # a folder
        if not IS_ROOT:
            self.put("copilot.svg", mode=0o000)
            self.put("copilot-dark.png", mode=0o000)
            self.assertEqual(ring.logos("copilot"), (None, None))  # can't be opened
            os.chmod(os.path.join(self.dir, "copilot.svg"), 0o400)
        else:
            self.put("copilot.svg", mode=0o400)
        path = os.path.join(self.dir, "copilot.svg")
        self.assertEqual(self.paths("copilot"), (path, path))
        st = os.stat(path)
        self.assertEqual(ring.logos("copilot")[0], (path, st.st_mtime_ns, st.st_size))
        with mock.patch("os.fstat", side_effect=OSError("made up")):
            self.assertEqual(ring.logos("copilot"), (None, None))  # the opened file is what is checked
        png = self.put("copilot.png")
        os.remove(path)
        self.assertEqual(self.paths("copilot"), (png, png))
        with mock.patch("os.read", side_effect=OSError("made up")):
            self.assertEqual(ring.logos("copilot"), (None, None))  # the header is read from the opened file

    def test_no_descriptor_is_left_open(self):
        self.put("claude.png")
        self.put("claude-dark.png", b"GIF89a" + bytes(40))
        self.put("claude-light.png", make_png(ring.LOGO_MAX_PIXELS + 1, 32))
        self.put("codex.svg", mode=0o620)
        self.put("codex.pdf", b"")
        os.symlink(self.put("elsewhere.png"), os.path.join(self.dir, "codex.png"))
        os.mkfifo(os.path.join(self.dir, "gemini.png"), 0o600)
        os.mkdir(os.path.join(self.dir, "gemini.svg"), 0o700)
        self.put("copilot.svg")
        self.put("copilot-light.png")

        def many():
            for _ in range(40):
                for provider in ring.INITIALS:
                    ring.logos(provider)
        before = len(os.listdir("/dev/fd"))
        many()
        with mock.patch("os.fstat", side_effect=OSError("made up")):
            many()
        with mock.patch("os.read", side_effect=OSError("made up")):
            many()
        with mock.patch("os.getuid", return_value=os.getuid() + 1):
            many()
        self.assertEqual(len(os.listdir("/dev/fd")), before)

    def test_folders_must_be_private(self):
        self.put("claude.svg")
        path = os.path.join(self.dir, "claude.svg")
        self.assertEqual(self.paths("claude"), (path, path))
        for mode in (0o777, 0o770, 0o702):  # writable by group or others
            os.chmod(self.dir, mode)
            self.assertEqual(self.paths("claude"), (None, None), oct(mode))
        os.chmod(self.dir, 0o700)
        link = self.dir + "-link"
        os.symlink(self.dir, link)
        with mock.patch.object(ring, "LOGO_DIR", link):
            self.assertEqual(self.paths("claude"), (None, None))  # a linked folder
        with mock.patch.object(ring, "LOGO_DIR", path):
            self.assertEqual(ring.logos("claude"), (None, None))  # not a folder
        with mock.patch.object(ring, "LOGO_DIR", self.none):
            self.assertEqual(ring.logos("claude"), (None, None))  # no folder

    def test_logo_paths_reach_the_script_and_the_cache_key(self):
        path = self.put("claude.svg")
        specs = ring.specs(ring_results(), ring.groups(None), NOW)
        values = ring.inputs((True, 50.0), specs)
        argv = ring.arguments(values)
        self.assertEqual(argv[11:15], ["2", "Cl", path, path])
        self.assertEqual(argv[19:23], ["2", "Cx", "", ""])  # no file of its own: initials
        before = ring._key(values)
        os.utime(path, ns=(1, 1))
        self.assertNotEqual(ring._key(ring.inputs((True, 50.0), specs)), before)  # a changed file is drawn again


class RingMenu(unittest.TestCase):
    """render.menu with the strip: the image line, its tooltip, and the text title whenever there is no strip."""

    PAIR = ("QUJDRA==", "RUZHSA==")

    def setUp(self):
        self.results = ring_results()
        self.specs = ring.specs(self.results, ring.groups(None), NOW)

    def first(self, **kwargs):
        line = menu_lines(render.menu(self.results, NOW, rings=self.specs, **kwargs))[0]
        return line, swiftbar_params(line)

    def test_strip_is_the_whole_item_with_a_tooltip(self):
        line, params = self.first(strip=self.PAIR)
        self.assertTrue(line.startswith("| image=QUJDRA==,RUZHSA== tooltip="), line[:60])
        self.assertEqual(set(params), {"image", "tooltip"})  # no title text, no sfimage, no colour
        self.assertEqual(params["image"], "QUJDRA==,RUZHSA==")
        self.assertEqual(params["tooltip"],
                         "Highest: Gemini Gemini Weekly 94% · Claude 5-hour 31%, weekly 57% · "
                         "Codex 5-hour 82%, weekly 40% · Gemini 5-hour 12%, weekly 94% · Copilot 26% · "
                         "Foundry $3.40")

    def test_tooltip_names_the_group_and_says_when_there_is_no_value(self):
        specs = ring.specs(self.results, {"gemini": "3p"}, NOW)
        specs[0] = dict(specs[0], left=None)
        tooltip = swiftbar_params(menu_lines(render.menu(self.results, NOW, rings=specs, strip=self.PAIR))[0])
        self.assertIn("Claude 5-hour 31%, weekly – ·", tooltip["tooltip"])
        self.assertIn("Gemini (Claude GPT) 5-hour 3%, weekly 1%", tooltip["tooltip"])

    def test_tooltip_says_when_a_faded_rings_values_were_read(self):
        read_at = NOW - 3600
        results = [(k, dict(r, status="unknown", time=read_at) if k in ("codex", "copilot") else r)
                   for k, r in self.results]
        specs = ring.specs(results, ring.groups(None), NOW)
        tooltip = swiftbar_params(menu_lines(render.menu(results, NOW, rings=specs, strip=self.PAIR))[0])["tooltip"]
        when = render.clock(read_at)
        self.assertIn(f"Codex 5-hour 82%, weekly 40% (last read {when}) ·", tooltip)
        self.assertIn(f"Copilot 26% (last read {when})", tooltip)
        self.assertIn("Claude 5-hour 31%, weekly 57% ·", tooltip)  # read now: no time

    def test_anything_but_base64_falls_back_to_the_text_title(self):
        for strip in (("QUJD!", "RUZH"), ("QUJD", None), ("QU JD", "RUZH"), ("QUJD,RUZH", "RUZH"), "QUJD",
                      ("QUJD",), ("QUJD", "RUZH", "SUpL"), ("QUJD\n--x | bash=/bin/sh", "RUZH"), None, ("", "")):
            line, params = self.first(strip=strip)
            self.assertTrue(line.startswith("94% | "), repr(strip))
            self.assertEqual(params["sfimage"], render.icon(94.0))
            self.assertNotIn("image", params)
            self.assertEqual(len(menu_lines(render.menu(self.results, NOW, rings=self.specs, strip=strip))[1:2]), 1)

    def test_text_title_when_drawing_failed_keeps_the_gauge(self):
        line, params = self.first(strip=None, gauge=False)  # rings exist: the fallback still shows the number
        self.assertTrue(line.startswith("94% | "))
        self.assertTrue(params["tooltip"].startswith("Highest: Gemini Gemini Weekly 94% · Claude 5-hour 31%"))

    def test_gauge_off_without_rings_shows_a_dash(self):
        foundry_only = [r for r in self.results if r[0] == "foundry"]
        line = menu_lines(render.menu(foundry_only, NOW, rings=[], gauge=False))[0]
        self.assertTrue(line.startswith("– | "), line)
        self.assertEqual(swiftbar_params(line)["sfimage"], render.icon(None))
        self.assertTrue(menu_lines(render.menu(foundry_only, NOW, rings=[], gauge=True))[0].startswith("– | "))
        self.assertTrue(menu_lines(render.menu([], NOW, gauge=False))[0].startswith("– | "))


class RingSettings(unittest.TestCase):
    """--gauge and --ring on temporary config files only: every call passes --config and --cache."""

    def setUp(self):
        self.main = load_main()
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.dir = os.path.join(folder.name, "settings")
        os.mkdir(self.dir)
        self.cache = os.path.join(folder.name, "cache")
        self.config = os.path.join(self.dir, "config.json")
        self.text = '{"providers": [{"name": "gemini", "enabled": true}], "menu_bar": "highest"}'
        with open(self.config, "w") as f:
            f.write(self.text)

    def run_main(self, *args):
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            self.main.main([*args, "--config", self.config, "--cache", self.cache])
        self.assertEqual(out.getvalue(), "")  # prints nothing
        with open(self.config) as f:
            return f.read()

    def test_gauge_switch(self):
        self.assertEqual(self.run_main("--gauge", "on"), self.text)  # shown is the default: nothing written
        data = json.loads(self.run_main("--gauge", "off"))
        self.assertIs(data["menu_bar_gauge"], False)
        self.assertEqual(list(data), ["providers", "menu_bar", "menu_bar_gauge"])
        self.assertTrue(os.path.exists(os.path.join(self.cache, self.main.KEEP_FILE)))  # no re-read after it
        self.assertIs(json.loads(self.run_main("--gauge", "on"))["menu_bar_gauge"], True)

    def test_ring_switch(self):
        self.assertEqual(self.run_main("--ring", "gemini:gemini"), self.text)  # the default: nothing written
        self.assertEqual(json.loads(self.run_main("--ring", "gemini:3p"))["ring_group"], {"gemini": "3p"})
        self.assertEqual(json.loads(self.run_main("--ring", "gemini:gemini"))["ring_group"], {"gemini": "gemini"})
        with open(self.config, "w") as f:
            f.write('{"ring_group": "odd", "providers": []}')
        self.assertEqual(json.loads(self.run_main("--ring", "gemini:3p"))["ring_group"], {"gemini": "3p"})

    def test_panel_choices_match_the_ring_groups(self):
        for group in ring.GROUPS["gemini"]:
            self.assertTrue(panel._RING_LINE.fullmatch(f"ring_gemini={group}"), group)
            self.assertEqual(panel.arguments([], groups={"gemini": group})[7], group)
        self.assertEqual(set(ring.GROUP_LABELS["gemini"]), set(ring.GROUPS["gemini"]))
        self.assertIn("'Gemini models'", panel.SCRIPT)
        self.assertIn("'Claude and GPT models'", panel.SCRIPT)

    def test_bad_values_are_refused_before_the_config_is_opened(self):
        for args in (("--gauge", "maybe"), ("--gauge", ""), ("--gauge", "ON"), ("--ring", "gemini"),
                     ("--ring", "gemini:evil"), ("--ring", "claude:3p"), ("--ring", ":3p"), ("--ring", ""),
                     ("--ring", "gemini:3p:x"), ("--ring", "gemini:3p\n")):
            with mock.patch.object(self.main, "load_config", side_effect=AssertionError("opened")):
                with self.assertRaises(self.main.ArgumentError, msg=args):
                    self.main.main([*args, "--config", self.config, "--cache", self.cache])
        with open(self.config) as f:
            self.assertEqual(f.read(), self.text)
        self.assertEqual(self.main.parse_ring("gemini:3p"), ("gemini", "3p"))
        self.assertEqual((self.main.parse_gauge("on"), self.main.parse_gauge("off")), (True, False))


class RingMain(unittest.TestCase):
    """main.main() hands the rings and the strip to the menu; menu_bar_strip and call are fakes (no osascript)."""

    def setUp(self):
        self.main = load_main()
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.cache = os.path.join(folder.name, "cache")
        self.config = os.path.join(folder.name, "config.json")
        self.write({})
        self.strips = []
        data = dict(ring_results())
        self.main.call = lambda name, settings, forced: dict(data[name], time=time.time())

    def write(self, extra):
        providers = [{"name": n, "enabled": n in ("claude", "copilot", "foundry")} for n in NAMES]
        with open(self.config, "w") as f:
            json.dump(dict({"providers": providers}, **extra), f)

    def run_main(self, *args, strip=("QUJDRA==", "RUZHSA==")):
        def fake(rings, gauge, cache):
            self.strips.append(([x["key"] for x in rings], gauge, cache))
            if isinstance(strip, Exception):
                raise strip
            return strip
        self.main.menu_bar_strip = fake
        out = io.StringIO()
        with contextlib.redirect_stdout(out), mock.patch.object(time, "time", return_value=NOW):
            self.main.main(["--config", self.config, "--cache", self.cache, *args])
        return menu_lines(out.getvalue())

    def test_rings_and_strip_reach_the_menu(self):
        lines = self.run_main()
        self.assertEqual(self.strips, [(["claude", "copilot"], (True, 88.0), self.cache)])  # Foundry: no ring
        self.assertEqual(swiftbar_params(lines[0])["image"], "QUJDRA==,RUZHSA==")
        self.assertIn("Claude 5-hour 31%, weekly 57% · Copilot 26% · Foundry $3.40",
                      swiftbar_params(lines[0])["tooltip"])
        self.write({"menu_bar_gauge": False, "menu_bar": {"provider": "copilot", "limit": "AI credits"}})
        self.run_main()
        self.assertEqual(self.strips[-1][1], (False, 26.0))  # gauge off; its value follows "Menu bar shows"

    def test_no_image_and_failures_keep_the_text_title(self):
        lines = self.run_main("--no-image")
        self.assertEqual(self.strips, [])  # not even asked
        self.assertTrue(lines[0].startswith("88% | sfimage="))  # the highest: Weekly Opus
        for strip in (None, RuntimeError("drawing broke")):
            lines = self.run_main(strip=strip)
            self.assertTrue(lines[0].startswith("88% | sfimage="), strip)
            self.assertIn("Copilot 26%", swiftbar_params(lines[0])["tooltip"])
        self.assertTrue(any(x.startswith("Claude") for x in lines))  # the rest of the menu is intact


class CodexChannel(unittest.TestCase):
    """The app-server reader and writer on plain pipes: codex is never started."""

    def setUp(self):
        self.fds = []

    def tearDown(self):
        for fd in list(self.fds):
            self.close(fd)

    def close(self, fd):
        self.fds.remove(fd)  # never closed twice: the number could already belong to another file
        os.close(fd)

    def channel(self, timeout=2.0, **caps):
        """(channel, write end of its input, read end of its output)."""
        from_codex, to_us = os.pipe()
        from_us, to_codex = os.pipe()
        self.fds += [from_codex, to_us, from_us, to_codex]
        return codex.Channel(from_codex, to_codex, time.monotonic() + timeout, **caps), to_us, from_us

    def test_two_lines_in_one_chunk_are_both_found(self):
        ch, to_us, _ = self.channel()
        data = b'{"id": 1, "result": {}}\n{"method": "note"}\nnot json\n{"id": 2, "result": {"x": 3}}\n'
        os.write(to_us, data)
        self.close(to_us)  # if the second answer were not taken from the buffer, the next read would hit EOF
        self.assertEqual(ch.wait(1), {"id": 1, "result": {}})
        self.assertEqual(ch.wait(2), {"id": 2, "result": {"x": 3}})
        self.assertEqual(ch.received, len(data))

    def test_partial_line_hits_the_deadline(self):
        ch, to_us, _ = self.channel(timeout=0.3)
        os.write(to_us, b'{"id": 1, "result": {"half')
        start = time.monotonic()
        with self.assertRaisesRegex(RuntimeError, "in time"):
            ch.wait(1)
        self.assertLess(time.monotonic() - start, 3.0)  # stops at its deadline instead of waiting for a newline

    def test_end_of_output_stops_at_once(self):
        ch, to_us, _ = self.channel(timeout=10)
        os.write(to_us, b'{"id": 1, "res')
        self.close(to_us)
        start = time.monotonic()
        with self.assertRaisesRegex(RuntimeError, "closed"):
            ch.wait(1)
        self.assertLess(time.monotonic() - start, 5.0)  # well before the 10 s deadline

    def test_size_caps_span_the_whole_exchange(self):
        ch, to_us, _ = self.channel(max_line=40)
        os.write(to_us, b"x" * 80)
        with self.assertRaisesRegex(RuntimeError, "too long"):
            ch.wait(1)
        ch, to_us, _ = self.channel(max_total=100)
        os.write(to_us, b'{"id": 1}\n' + b'{"method": "note"}\n' * 3)
        self.assertEqual(ch.wait(1), {"id": 1})  # 67 bytes so far
        os.write(to_us, b'{"method": "note"}\n' * 3)
        with self.assertRaisesRegex(RuntimeError, "too much"):
            ch.wait(2)  # the budget did not start again for this wait

    def test_only_allowed_messages_are_written(self):
        ch, _, from_us = self.channel()
        for method, msg_id in (("account/rateLimitResetCredit/consume", 3), ("initialize", None),
                               ("initialized", 4), ("account/rateLimits/read", None)):
            with self.assertRaises(ValueError):
                ch.send(method, msg_id)
        self.assertEqual(select.select([from_us], [], [], 0)[0], [])  # nothing was written
        ch.send("initialize", 1, {"clientInfo": {"name": "test"}})
        ch.send("initialized")
        ch.send("account/rateLimits/read", 2)
        sent = [json.loads(x) for x in os.read(from_us, 65536).splitlines()]
        self.assertEqual([(m.get("id"), m["method"]) for m in sent],
                         [(1, "initialize"), (None, "initialized"), (2, "account/rateLimits/read")])
        self.assertNotIn("id", sent[1])

    def test_a_line_with_too_long_an_integer_is_skipped_like_one_that_is_not_json(self):
        digits = b"7" * (common.MAX_INT_DIGITS + 1)  # small enough for the pipe's buffer, like the deep nesting
        good = b'{"id": 1, "result": {"ok": true}}\n'
        for what, bad in (("valid", b'{"id": 1, "result": {"n": 7}}'), ("not JSON", b'{"id": 1, "result": {"n": 7'),
                          ("digits", b'{"id": 1, "result": {"n": ' + digits + b"}}"),
                          ("nested too deep", b"[" * 5000 + b"]" * 5000)):
            with self.subTest(what):
                ch, to_us, _ = self.channel()
                os.write(to_us, bad + b"\n" + good)
                start = time.monotonic()
                found = ch.wait(1)
                self.assertLess(time.monotonic() - start, 1.0)
                self.assertTrue(found == ({"id": 1, "result": {"n": 7}} if what == "valid" else
                                          {"id": 1, "result": {"ok": True}}), what)


FAKE_CODEX = """#!{python} -I
import json, os, shlex, sys
if {mode!r} == "child":  # starts a helper that stays, holding the output open; otherwise like "normal"
    os.system("sleep 30 & echo $! > " + shlex.quote({log!r} + ".child"))
with open({log!r}, "a") as log:
    log.write(json.dumps(sys.argv[1:]) + "\\n")
    for line in sys.stdin:
        log.write(line)
        log.flush()
        msg = json.loads(line)
        if {mode!r} == "silent":
            continue
        if msg.get("method") == "initialize":
            print(json.dumps({{"id": msg["id"], "result": {{}}}}), flush=True)
        elif msg.get("method") == "account/rateLimits/read":
            answer = {{"id": msg["id"], "result": {{"rateLimits": {{"primary": {{
                "usedPercent": 29, "windowDurationMins": 300, "resetsAt": 1800003600}}}}}}}}
            if {mode!r} == "signed-out":
                answer = {{"id": msg["id"], "error": {{"message": "Unauthorized: login required"}}}}
            # a notification and the answer in one write
            sys.stdout.write(json.dumps({{"method": "note"}}) + "\\n" + json.dumps(answer) + "\\n")
            sys.stdout.flush()
"""


class CodexAppServer(unittest.TestCase):
    """_app_server() with a fake `codex` script: the real process, pipes and handshake, no real Codex."""

    def run_fake(self, mode, timeout=10):
        with tempfile.TemporaryDirectory() as d:
            log, script = os.path.join(d, "log"), os.path.join(d, "codex")
            with open(script, "w") as f:
                f.write(FAKE_CODEX.format(python=sys.executable, log=log, mode=mode))
            os.chmod(script, 0o700)
            try:
                with mock.patch.object(codex, "find_tool", return_value=script):
                    return codex._app_server(timeout=timeout), None, self.read_log(log)
            except Exception as e:
                return None, e, self.read_log(log)

    @staticmethod
    def read_log(path):
        with contextlib.suppress(OSError), open(path) as f:
            return [json.loads(x) for x in f.read().splitlines()]
        return []

    def test_handshake_and_answer(self):
        result, error, log = self.run_fake("normal")
        self.assertIsNone(error)
        self.assertEqual(result["rateLimits"]["primary"]["usedPercent"], 29)
        self.assertEqual(log[0], ["app-server"])
        self.assertEqual([(m.get("id"), m["method"]) for m in log[1:]],
                         [(1, "initialize"), (None, "initialized"), (2, "account/rateLimits/read")])
        rows, _ = codex.parse(result)
        self.assertEqual([x["label"] for x in rows], ["5-hour"])

    def test_signed_out_and_silent(self):
        _, error, _ = self.run_fake("signed-out")
        self.assertIsInstance(error, common.SessionExpired)
        start = time.monotonic()
        _, error, log = self.run_fake("silent", timeout=0.5)
        self.assertIsInstance(error, RuntimeError)
        self.assertLess(time.monotonic() - start, 8)  # the fake's start-up plus the 0.5 s deadline, not a hang
        self.assertEqual([m["method"] for m in log[1:]], ["initialize"])  # nothing more without an answer


GRANDCHILD_TOOL = """#!/bin/sh
sleep 30 &
echo $! > {pidfile}
sleep 30
"""


class ProcessGroups(unittest.TestCase):
    """A tool that is stopped takes along what it started in its process group. Real throwaway scripts, each starting
    a `sleep` that stays and holds the tool's output open, as a helper of a real tool could; never a real tool."""

    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.dir = folder.name

    def tool(self, name="tool"):
        script, pidfile = os.path.join(self.dir, name), os.path.join(self.dir, "child.pid")
        with open(script, "w") as f:
            f.write(GRANDCHILD_TOOL.format(pidfile=shlex.quote(pidfile)))
        os.chmod(script, 0o700)
        return script, pidfile

    def pid(self, pidfile):
        """The pid of the helper the tool started."""
        with open(pidfile) as f:
            return int(f.read())

    def assert_gone(self, pid, seconds=3):
        deadline = time.monotonic() + seconds
        while time.monotonic() < deadline:
            try:
                os.kill(pid, 0)
            except (ProcessLookupError, PermissionError):  # gone (a PermissionError would be another user's)
                return
            time.sleep(0.05)
        with contextlib.suppress(OSError):
            os.kill(pid, signal.SIGKILL)  # don't leave it running
        self.fail(f"the helper {pid} the tool started is still running")

    def test_a_command_that_timed_out_is_stopped_with_what_it_started(self):
        script, pidfile = self.tool()
        start = time.monotonic()
        with self.assertRaises(subprocess.TimeoutExpired):
            common.run([script], 0.5)
        self.assertLess(time.monotonic() - start, 5)  # the helper holding the output open doesn't hold the read
        self.assert_gone(self.pid(pidfile))

    def test_claude_code_that_did_not_answer_is_stopped_with_what_it_started(self):
        script, pidfile = self.tool("claude")
        cache = os.path.join(self.dir, "cache")
        with mock.patch.object(claude, "find_tool", lambda name: script if name == "claude" else None), \
                mock.patch.object(claude, "start", common.start), \
                self.assertRaisesRegex(RuntimeError, "in time"):  # the suite-wide guard is lifted here only
            claude.usage({"cache_dir": cache, "timeout_seconds": 1})
        self.assert_gone(self.pid(pidfile))
        self.assertEqual(os.listdir(os.path.join(cache, claude.WORKSPACE)), [])

    def test_codex_app_server_is_stopped_with_what_it_started(self):
        log, script = os.path.join(self.dir, "log"), os.path.join(self.dir, "codex")
        with open(script, "w") as f:
            f.write(FAKE_CODEX.format(python=sys.executable, log=log, mode="child"))
        os.chmod(script, 0o700)
        with mock.patch.object(codex, "find_tool", return_value=script):
            result = codex._app_server(timeout=10)
        self.assertEqual(result["rateLimits"]["primary"]["usedPercent"], 29)  # answered as usual
        self.assert_gone(self.pid(log + ".child"))


class FoundrySpend(unittest.TestCase):
    def setUp(self):
        self.now = datetime(2031, 8, 7, 12, 0, tzinfo=timezone.utc)  # a Thursday; the month began on a Friday

    def test_period_starts(self):
        self.assertEqual(foundry.period_starts(self.now), {"today": "2031-08-07", "week": "2031-08-04",
                                                           "month": "2031-08-01"})

    def test_meter_items(self):
        self.assertEqual(foundry.meter_item("9 demo ShortCo Opt Std Gl 1M Tokens", "Azure OpenAI GPT5"), "GPT-9 demo")
        self.assertEqual(foundry.meter_item("model-x 3 Inp glbl Tokens", "Azure OpenAI"), "model-x 3")
        self.assertEqual(foundry.meter_item("demo-listen-aud-inp-glbl Tokens", "Azure OpenAI"), "demo-listen")
        self.assertEqual(foundry.meter_item("y - example-units", "Claude in Microsoft Foundry (Example hosted)"),
                         "Claude (Example hosted)")
        self.assertEqual(foundry.meter_item("Operations", "Example Service"), "Example Service")
        # Long-context meters name the same model as short-context ones (two spellings each).
        for meter in ("9.1-demo LongCo Inp Std Gl 1M Tokens", "9.1-demo LoCo Opt Std Gl 1M Tokens",
                      "9.1-demo ShCo Cd Inp Flex Gl 1M Tokens", "9.1-demo ShortCo Opt PP DZ 1M Tokens"):
            self.assertEqual(foundry.meter_item(meter, "Azure OpenAI GPT9"), "9.1-demo", meter)

    def test_meter_items_of_other_publishers_fall_back_to_the_service(self):
        # A made-up third publisher sold by Azure: the subcategory names the model family, readable and short.
        for meter, sub in (("Demo-Chat-V3 Inp glbl 1M Tokens", "Azure Demo Models"),
                           ("demo-mini-2 Outp DZ 1M Tokens", "Azure Demo Models")):
            self.assertEqual(foundry.meter_item(meter, sub), "Azure Demo Models")
        self.assertEqual(foundry.meter_item("x", "Demo Partner Models | bash=/bin/sh " + "y" * 60),
                         "Demo Partner Models | bash=/bin/sh yyyyy")  # cut to 40; render.clean makes it safe
        self.assertEqual(foundry.meter_item("", ""), "Other")

    def test_model_lines_four_periods_and_history(self):
        prices = {"m": {"input": 0, "output": 3.0}}
        live = {"m": {"2031-08-07": {"OutputTokens": 2_000_000}, "2031-08-04": {"OutputTokens": 3_000_000},
                      "2031-08-01": {"OutputTokens": 5_000_000}},
                "unpriced": {"2031-08-07": {"OutputTokens": 7}}}
        saved = {"m": {"2031-07": {"OutputTokens": 10_000_000}, "2031-08": {"OutputTokens": 333}},  # month ignored
                 "old": {"2031-05": {"OutputTokens": 2500}}}
        lines, est, names = foundry.model_lines(live, saved, prices, self.now)
        self.assertEqual(est["today"], (6.0, False))  # unpriced deployment used today -> "at least"
        self.assertEqual(est["week"][0], 15.0)        # Monday Aug 4 .. Aug 7
        self.assertEqual(est["month"][0], 30.0)
        self.assertEqual(lines[0], "m (price from settings): ≈$6.00 · ≈$15.00 · ≈$30.00 · ≈$60.00")
        self.assertIn("old (no price): – · – · – · 2.5K out", lines)
        self.assertIn("unpriced (no price): 7 out · 7 out · 7 out · 7 out", lines)
        self.assertEqual(names["unpriced"], ["unpriced"])  # tokens in a shown period, no usable price
        self.assertEqual(names["unpriced_older"], ["old"])  # only earlier tokens: no shown row depends on it
        _, est, names = foundry.model_lines({"m": live["m"]}, {}, prices, self.now)
        self.assertEqual((est["today"], names["unpriced"]), ((6.0, True), []))

    def test_priced_input_without_cache_reads_is_named(self):
        prices = {p: {"input": 2.0, "output": 8.0, "cache_read": 0.2} for p in ("plain", "cached", "no-input")}
        live = {"plain": {"2031-08-07": {"InputTokens": 900, "OutputTokens": 50}},
                "cached": {"2031-08-07": {"InputTokens": 900, "cacheReadInputTokens": 9000, "OutputTokens": 50}},
                "no-input": {"2031-08-07": {"OutputTokens": 50}},
                "unpriced": {"2031-08-07": {"InputTokens": 900}}}
        _, _, names = foundry.model_lines(live, {}, prices, self.now)
        # Azure reports cache tokens for Claude deployments only: elsewhere all input is priced as uncached input.
        self.assertEqual(names["uncached_input"], ["plain"])
        _, _, names = foundry.model_lines(live, {}, prices, self.now, {"plain": {"2031-08-07": 0.5}})
        self.assertEqual(names["uncached_input"], [])  # Azure's own estimate replaces the price from settings
        self.assertEqual(names["unpriced"], ["unpriced"])

    def test_only_models_that_change_a_shown_row_are_counted(self):
        now = datetime(2031, 8, 1, 12, 0, tzinfo=timezone.utc)  # a Friday: this week began on Monday, July 28
        live = {"this-month": {"2031-08-01": {"OutputTokens": 10}},
                "this-week": {"2031-07-29": {"OutputTokens": 20}},  # last month, but this week's row
                "priced-now": {"2031-08-01": {"InputTokens": 1_000_000, "OutputTokens": 1_000_000}}}
        saved = {"old-only": {"2031-05": {"OutputTokens": 30}},
                 "priced-now": {"2031-06": {"ephemeral1hInputTokens": 40}}}  # an old token type without a price
        prices = {"priced-now": {"input": 1.0, "output": 2.0}}
        lines, est, names = foundry.model_lines(live, saved, prices, now)
        self.assertEqual(names["unpriced"], ["this-month", "this-week"])
        self.assertEqual(names["unpriced_older"], ["old-only", "priced-now"])
        self.assertEqual((est["today"][1], est["week"][1], est["month"][1]), (False, False, False))
        self.assertIn("old-only (no price): – · – · – · 30 out", lines)  # Details keeps it, with its tokens
        self.assertEqual(names["current"], {"this-month": ["OutputTokens"], "this-week": ["OutputTokens"],
                                            "priced-now": ["InputTokens", "OutputTokens"]})
        _, est, names = foundry.model_lines({"priced-now": live["priced-now"]}, saved, prices, now)
        self.assertEqual((est["today"], names["unpriced"]), ((3.0, True), []))  # every shown row is exact

    PRICED = {"today": (6.0, True), "week": (15.0, True), "month": (30.0, True)}

    @staticmethod
    def spend(est, invoiced=None, tokens_read=True, budget=None):
        return {r["label"]: r["value"] for r in foundry.spend_rows(est, invoiced, tokens_read, budget, "USD")}

    def test_spend_rows_are_exact_only_when_every_used_model_is_priced(self):
        nothing = {"today": 0.0, "week": 0.0, "month": 0.0, "earlier": 5.0}
        self.assertEqual(self.spend(self.PRICED, nothing), {"Today": "≈$6.00", "This week": "≈$15.00",
                                                            "This month": "≈$30.00", "All time": "≈$35.00"})
        # The reported case: a new deployment without a price. 0 estimated versus 0 invoiced is not exact.
        unpriced = {p: (0.0, False) for p in ("today", "week", "month")}
        self.assertEqual(self.spend(unpriced, dict(nothing, earlier=0.0)),
                         {"Today": "≥$0.00", "This week": "≥$0.00", "This month": "≥$0.00", "All time": "≥$0.00"})
        # An invoice larger than the estimate may still lack the unpriced usage (it arrives hours to days late).
        late = {"today": 2.5, "week": 2.5, "month": 40.0, "earlier": 5.0}
        self.assertEqual(self.spend(unpriced, late),
                         {"Today": "≥$2.50", "This week": "≥$2.50", "This month": "≥$40.00", "All time": "≥$45.00"})
        # Unpriced tokens only earlier this month: today and this week stay exact; the month and all time don't.
        earlier = {"today": (1.0, True), "week": (15.0, True), "month": (30.0, False)}
        self.assertEqual(self.spend(earlier, late),
                         {"Today": "≈$2.50", "This week": "≈$15.00", "This month": "≥$40.00", "All time": "≥$45.00"})
        self.assertEqual(self.spend(self.PRICED), {"Today": "≈$6.00", "This week": "≈$15.00", "This month": "≈$30.00",
                                                   "All time": "waiting for Azure Cost Management"})

    def test_spend_rows_without_token_metrics_are_at_least(self):
        late = {"today": 2.5, "week": 2.5, "month": 40.0, "earlier": 5.0}
        # Token metrics not read (failed, or no `resource`): the invoice alone, which is late, and estimates ignored.
        self.assertEqual(self.spend(self.PRICED, late, tokens_read=False),
                         {"Today": "≥$2.50", "This week": "≥$2.50", "This month": "≥$40.00", "All time": "≥$45.00"})
        self.assertEqual(self.spend(self.PRICED, None, tokens_read=False), {"Spend": "unknown"})

    def test_spend_rows_budget_keeps_the_sign(self):
        unpriced = {p: (0.0, False) for p in ("today", "week", "month")}
        month = foundry.spend_rows(unpriced, {"today": 0.0, "week": 0.0, "month": 25.0, "earlier": 0.0}, True, 100.0,
                                   "USD")[2]
        self.assertEqual((month["label"], month["percent"], month["value"]),
                         ("This month", 25.0, "≥$25.00 / $100.00"))
        priced = foundry.spend_rows(self.PRICED, None, True, 100.0, "USD")[2]
        self.assertEqual((priced["percent"], priced["value"]), (30.0, "≈$30.00 / $100.00"))

    def read_with(self, settings, tokens, estimates=None, hist=None):
        """foundry.read with Azure replaced: az answers the subscription and resource id, the token metrics are
        `tokens`, Azure's estimated cost is `estimates` (None: that query fails), the invoice history is `hist`, and
        today is self.now."""
        now = self.now

        class FixedNow(datetime):
            @classmethod
            def now(cls, tz=None):
                return now
        answers = iter(["demo-subscription",
                        "/subscriptions/demo/resourceGroups/rg/providers/Microsoft.CognitiveServices/accounts/demo"])
        with mock.patch.object(foundry, "find_tool", return_value="/opt/homebrew/bin/az"), \
                mock.patch.object(foundry, "_az", side_effect=lambda *a, **k: next(answers)), \
                mock.patch.object(foundry, "_tokens", return_value=tokens), \
                mock.patch.object(foundry, "_estimates", side_effect=[estimates if estimates is not None
                                                                      else RuntimeError("az failed")]) as fake, \
                mock.patch.object(foundry, "history", return_value=hist), \
                mock.patch.object(foundry, "datetime", FixedNow):
            r = foundry.read(settings)
        self.estimate_calls = fake.call_count
        return r

    def test_read_marks_unpriced_usage_and_counts_it(self):
        live = {"demo-model": {"2031-08-07": {"InputTokens": 900, "OutputTokens": 271_800}},
                "priced-model": {"2031-08-07": {"OutputTokens": 1_000_000}}}
        settings = {"resource_group": "demo-rg", "resource": "demo-resource",
                    "prices_usd_per_million": {"priced-model": {"input": 1.0, "output": 3.0}}}
        for tokens, expected, count in ((live, "≥$3.00", 1), ({"priced-model": live["priced-model"]}, "≈$3.00", 0)):
            r = self.read_with(settings, tokens)
            values = {x["label"]: x["value"] for x in r["rows"]}
            self.assertEqual([values[k] for k in ("Today", "This week", "This month", "All time")],
                             [expected, expected, expected, "waiting for Azure Cost Management"])
            self.assertEqual(r["unpriced"], count)
            self.assertEqual(render.normalize(r)["unpriced"], count)  # survives the cache
        details = self.read_with(settings, live)["details"]
        self.assertIn("· demo-model (no price): 271.8K out · 271.8K out · 271.8K out · 271.8K out", details)
        footnote = ("(no price): counted in tokens only; with tokens this week or month it makes those totals ≥. "
                    "Set prices under Foundry prices…")
        self.assertIn(footnote, details)
        self.assertLessEqual(len(footnote), 140)
        hist = {"monthly": {}, "daily": {}, "currency": "USD", "fetched": time.time(),
                "tokens": {"old-model": {"2031-05": {"OutputTokens": 3000}}}}
        r = self.read_with(settings, {"priced-model": live["priced-model"]}, hist=hist)
        self.assertEqual(r["unpriced"], 0)  # used only in May: no orange line, every row "≈"
        self.assertEqual({x["label"]: x["value"] for x in r["rows"]}["Today"], "≈$3.00")
        self.assertIn("· old-model (no price): – · – · – · 3.0K out", r["details"])
        self.assertIn(footnote, r["details"])
        self.assertFalse(any("uncached" in x for x in details))  # the priced model has no input tokens
        live["priced-model"]["2031-08-07"]["InputTokens"] = 5000
        details = self.read_with(settings, live)["details"]
        caveat = [x for x in details if "uncached" in x]
        self.assertEqual(caveat, ["Priced from settings, without cache tokens: all input is priced as uncached, too "
                                  "high if it includes cached input (OpenAI models)"])
        self.assertLessEqual(len(caveat[0]), 140)  # render.section's limit for a detail line

    def test_invoice_lines(self):
        hist = {"currency": "USD",
                "monthly": {"Example Service": {"2031-07": 1.25, "2031-08": 2.0},
                            "Claude (Demo hosted)": {"2031-05": 3.75}},
                "daily": {"Example Service": {"2031-08-07": 1.75, "2031-08-01": 0.25}}}
        lines, totals, first = foundry.invoice_lines(hist, self.now)
        self.assertEqual(lines[0], "Claude (Demo hosted): $0.00 · $0.00 · $0.00 · $3.75")
        self.assertEqual(lines[1], "Example Service: $1.75 · $1.75 · $2.00 · $3.25")
        self.assertEqual(totals, {"today": 1.75, "week": 1.75, "month": 2.0, "earlier": 5.0})
        self.assertEqual(first, "2031-05")

    def save(self, folder, **data):
        common.write_private_json(folder, foundry.HISTORY_FILE, {"monthly": {"x": {"2031-07": 2.75}}, **data})

    def history(self, folder, force=False, resource_id=None):
        return foundry.history("az", "sub", "rg", resource_id, folder, 6, force, self.now)

    def test_history_uses_fresh_file_without_calling_azure(self):
        with tempfile.TemporaryDirectory() as d:
            self.save(d, daily={}, currency="USD", fetched=time.time())
            h = foundry.history(None, "sub", "rg", None, d, 6, False, self.now)
        self.assertEqual(h["monthly"], {"x": {"2031-07": 2.75}})

    def test_history_keeps_saved_file_on_any_failure(self):
        failures = (foundry.Throttled(), RuntimeError("az failed"), subprocess.TimeoutExpired("az", 40),
                    ValueError("not JSON"), KeyError("properties"))
        for failure in failures:
            with tempfile.TemporaryDirectory() as d, mock.patch.object(foundry, "_invoices", side_effect=failure):
                self.save(d, fetched=0)
                self.assertEqual(self.history(d, force=True)["monthly"], {"x": {"2031-07": 2.75}}, repr(failure))
                self.assertIsNone(self.history(None), repr(failure))  # no saved file: nothing to fall back to
        with tempfile.TemporaryDirectory() as d, \
                mock.patch.object(foundry, "_invoices", side_effect=common.SessionExpired("az session")):
            self.save(d, fetched=0)
            with self.assertRaises(common.SessionExpired):
                self.history(d)

    def test_history_pauses_after_a_failure(self):
        path = None
        with tempfile.TemporaryDirectory() as d, \
                mock.patch.object(foundry, "_invoices", side_effect=RuntimeError("az failed")) as invoices:
            path = os.path.join(d, foundry.HISTORY_FILE)
            self.save(d, fetched="not a number")  # unreadable time stamp: treated as old, no crash
            self.history(d)
            self.assertEqual(invoices.call_count, 1)
            self.assertAlmostEqual(common.read_json(path)["failed"], time.time(), delta=60)
            self.history(d)
            self.history(d, force=True)  # not even "Refresh now" retries within 15 minutes
            self.assertEqual(invoices.call_count, 1)
            self.save(d, fetched=0, failed=time.time() - foundry.FAILURE_PAUSE - 1)
            self.history(d)
            self.assertEqual(invoices.call_count, 2)
        with tempfile.TemporaryDirectory() as d, mock.patch.object(foundry, "_invoices", side_effect=RuntimeError):
            self.assertIsNone(self.history(d))
            self.assertEqual(os.listdir(d), [])  # without a saved file nothing is recorded

    def test_history_is_saved_before_the_token_queries(self):
        class Killed(BaseException):
            """Stands in for the process exiting when the provider's time budget ends."""

        invoices = {"monthly": {"Example Service": {"2031-08": 0.75}}, "daily": {}, "currency": "USD"}
        old_tokens = {"my-deployment": {"2031-04": {"OutputTokens": 7}}}
        resource = "/subscriptions/demo/resourceGroups/rg/providers/x/accounts/demo"
        for failure in (Killed(), RuntimeError("az failed")):
            with tempfile.TemporaryDirectory() as d, \
                    mock.patch.object(foundry, "_invoices", side_effect=lambda *a: json.loads(json.dumps(invoices))), \
                    mock.patch.object(foundry, "_tokens", side_effect=failure), \
                    mock.patch.object(foundry, "_estimates", side_effect=RuntimeError("az failed")):
                self.save(d, fetched=0, tokens=old_tokens)
                with contextlib.suppress(Killed):
                    self.history(d, resource_id=resource)
                on_disk = common.read_json(os.path.join(d, foundry.HISTORY_FILE))
            self.assertEqual(on_disk["monthly"], invoices["monthly"], repr(failure))
            self.assertEqual(on_disk["tokens"], old_tokens)  # older months are kept
            self.assertAlmostEqual(on_disk["fetched"], time.time(), delta=60)
        recent = {"my-deployment": {"2031-08-05": {"OutputTokens": 9}}}
        with tempfile.TemporaryDirectory() as d, \
                mock.patch.object(foundry, "_invoices", side_effect=lambda *a: json.loads(json.dumps(invoices))), \
                mock.patch.object(foundry, "_tokens", return_value=recent), \
                mock.patch.object(foundry, "_estimates", return_value={}):
            self.save(d, fetched=0, tokens=old_tokens)
            self.history(d, resource_id=resource)
            merged = common.read_json(os.path.join(d, foundry.HISTORY_FILE))["tokens"]
        self.assertEqual(merged, {"my-deployment": {"2031-04": {"OutputTokens": 7}, "2031-08": {"OutputTokens": 9}}})

    def test_az_output_with_too_long_an_integer_fails_like_output_that_is_not_json(self):
        answer = '{"id": "/subscriptions/demo", "demoCount": %s}'
        with mock.patch.object(foundry, "run", return_value=(0, answer % 7, "")):
            self.assertEqual(foundry._az("/opt/demo/az", ["account", "show"]),
                             {"id": "/subscriptions/demo", "demoCount": 7})
        with mock.patch.object(foundry, "find_tool", return_value="/opt/demo/az"):
            for what, out in [("not JSON", "{not json")] + [(f"{len(d)} digits", answer % d) for d in long_ints()]:
                with self.subTest(what), mock.patch.object(foundry, "run", return_value=(0, out, "")):
                    start = time.monotonic()
                    with self.assertRaises(ValueError):  # the history and token reads catch it as any failure
                        foundry._az("/opt/demo/az", ["account", "show"])
                    with self.assertRaises(ValueError):  # main shows its fixed "Couldn't read"
                        foundry.read({"resource_group": "demo-rg"})
                    self.assertLess(time.monotonic() - start, 1.0)

    def test_saved_time_stamps(self):
        for bad in ("yesterday", None, True, float("nan"), float("inf"), 1e30, -5):
            self.assertEqual(foundry._epoch_seconds(bad), 0.0)
        self.assertEqual(foundry._epoch_seconds(1.9e9), 1.9e9)


def metrics_answer(series):
    """What `az monitor metrics list -o json` answers: series = {(metric, deployment): {'YYYY-MM-DD': total}}."""
    found = {}
    for (metric, deployment), points in series.items():
        m = found.setdefault(metric, {"name": {"value": metric, "localizedValue": metric}, "timeseries": []})
        m["timeseries"].append({"metadatavalues": [{"name": {"value": "modeldeploymentname"}, "value": deployment}],
                                "data": [{"timeStamp": f"{day}T00:00:00Z", "total": t} for day, t in points.items()]})
    return {"value": list(found.values())}


class FoundryEstimates(unittest.TestCase):
    """Azure's own estimated cost per deployment (FoundryModelEstimatedCost, preview) and how it combines with prices
    from settings. All names are made up: "demo-model" stands for a model Azure estimates, "cache-model" for one with
    cache metrics (as Anthropic deployments have), "partner-…" for a third publisher."""

    TODAY = {"2031-08-07": {"InputTokens": 4_000_000, "OutputTokens": 500_000}}

    def setUp(self):
        self.now = datetime(2031, 8, 7, 12, 0, tzinfo=timezone.utc)
        self.spend = FoundrySpend("test_period_starts")
        self.spend.setUp()

    def test_estimate_query_and_values_that_are_no_data(self):
        answer = metrics_answer({
            ("FoundryModelEstimatedCost", "demo-model"): {"2031-08-07": 4.25, "2031-08-06": 2.5, "2031-08-05": None,
                                                          "2031-08-04": 0},
            ("FoundryModelEstimatedCost", "odd-model"): {"2031-08-07": -1.0, "2031-08-06": float("nan"),
                                                         "2031-08-05": "7", "2031-08-04": True, "2031-08-03": 5e6,
                                                         "2031-08-02": float("inf")}})
        start = datetime(2031, 8, 1, tzinfo=timezone.utc)
        with mock.patch.object(foundry, "_az", return_value=answer) as az:
            self.assertEqual(foundry._estimates("az", "/subscriptions/demo/x", start, self.now),
                             {"demo-model": {"2031-08-07": 4.25, "2031-08-06": 2.5}})
        argv = az.call_args.args[1]
        self.assertEqual(argv[argv.index("--metrics") + 1:argv.index("--aggregation")], ["FoundryModelEstimatedCost"])
        self.assertEqual(argv[argv.index("--filter") + 1], "ModelDeploymentName eq '*'")
        for broken in ({}, {"value": []}, {"value": [{"name": {"value": "x"}}]}):
            with mock.patch.object(foundry, "_az", return_value=broken):
                self.assertEqual(foundry._estimates("az", "/x", start, self.now), {}, broken)

    def test_token_points_that_are_not_counts_are_skipped(self):
        answer = metrics_answer({("OutputTokens", "demo-model"): {"2031-08-07": 50, "2031-08-06": "x",
                                                                  "2031-08-05": float("nan"), "2031-08-04": -3}})
        with mock.patch.object(foundry, "_az", return_value=answer):
            self.assertEqual(foundry._tokens("az", "/x", datetime(2031, 8, 1, tzinfo=timezone.utc), self.now),
                             {"demo-model": {"2031-08-07": {"OutputTokens": 50}}})

    def test_azure_estimate_wins_over_a_price_from_settings(self):
        live = {"demo-model": {"2031-08-07": {"InputTokens": 9_000_000, "OutputTokens": 100_000},
                               "2031-08-05": {"InputTokens": 1_000_000}}}
        estimates = {"demo-model": {"2031-08-07": 3.25, "2031-08-05": 1.5}}
        prices = {"demo-model": {"input": 2.0, "output": 10.0}}  # tokens x price would be $19.00 today
        lines, est, names = foundry.model_lines(live, {}, prices, self.now, estimates)
        self.assertEqual((est["today"], est["week"], est["month"]), ((3.25, True), (4.75, True), (4.75, True)))
        self.assertEqual(lines, ["demo-model (Azure estimate): ≈$3.25 · ≈$4.75 · ≈$4.75 · ≈$4.75"])
        self.assertEqual((names["unpriced"], names["by_settings"], names["pending"]), ([], {}, []))

    def test_a_deployment_with_cache_metrics_and_a_price_is_unchanged(self):
        live = {"cache-model": {"2031-08-07": {"InputTokens": 1000, "cacheReadInputTokens": 1_000_000,
                                               "ephemeral5mInputTokens": 100_000, "OutputTokens": 200_000}}}
        prices = {"cache-model": {"input": 3, "output": 15, "cache_read": 0.3, "cache_write_5m": 3.75}}
        lines, est, names = foundry.model_lines(live, {}, prices, self.now, {"demo-model": {"2031-08-07": 1.0}})
        self.assertEqual(est["today"][1], True)
        self.assertAlmostEqual(est["today"][0], 0.003 + 0.3 + 0.375 + 3.0)
        self.assertEqual(lines, ["cache-model (price from settings): ≈$3.68 · ≈$3.68 · ≈$3.68 · ≈$3.68"])
        self.assertEqual(names["by_settings"], {"cache-model": ["InputTokens", "OutputTokens", "cacheReadInputTokens",
                                                                "ephemeral5mInputTokens"]})

    def test_a_third_publisher_in_each_state(self):
        live = {"partner-a": self.TODAY, "partner-b": self.TODAY, "partner-c": self.TODAY}
        estimates = {"partner-a": {"2031-08-07": 1.2}}           # Azure estimates it
        prices = {"partner-b": {"input": 0.5, "output": 1.5}}    # no estimate, a price from settings: $2.75
        lines, est, names = foundry.model_lines(live, {}, prices, self.now, estimates)  # partner-c: neither
        self.assertEqual(lines, ["partner-b (price from settings): ≈$2.75 · ≈$2.75 · ≈$2.75 · ≈$2.75",
                                 "partner-a (Azure estimate): ≈$1.20 · ≈$1.20 · ≈$1.20 · ≈$1.20",
                                 "partner-c (no price): 500.0K out · 500.0K out · 500.0K out · 500.0K out"])
        self.assertEqual(est["today"], (3.95, False))
        self.assertEqual(names["unpriced"], ["partner-c"])
        self.assertEqual(list(names["by_settings"]), ["partner-b", "partner-c"])  # what the prices window lists

    def test_token_days_without_an_azure_estimate_are_at_least(self):
        live = {"demo-model": {"2031-08-07": {"OutputTokens": 50_000}, "2031-08-06": {"OutputTokens": 70_000}}}
        prices = {"demo-model": {"output": 10.0}}  # never used for a deployment that Azure estimates
        lines, est, names = foundry.model_lines(live, {}, prices, self.now, {"demo-model": {"2031-08-06": 2.0}})
        self.assertEqual((est["today"], est["week"]), ((0.0, False), (2.0, False)))  # today's estimate not there yet
        self.assertEqual(lines, ["demo-model (Azure estimate): 50.0K out · ≥$2.00 · ≥$2.00 · ≥$2.00"])
        self.assertEqual((names["pending"], names["unpriced"], names["by_settings"]), (["demo-model"], [], {}))
        # Known from the saved history alone (this run's estimate query failed): still not priced from settings.
        lines, est, names = foundry.model_lines(live, {}, prices, self.now, {}, {"demo-model": {"2031-07": 30.0}})
        self.assertEqual((est["today"], names["unpriced"]), ((0.0, False), []))
        self.assertEqual(lines, ["demo-model (Azure estimate): 50.0K out · 120.0K out · 120.0K out · ≥$30.00"])

    def test_all_time_adds_saved_monthly_estimates_and_ignores_garbage(self):
        live = {"demo-model": {"2031-08-07": {"OutputTokens": 5}}}
        saved_tokens = {"demo-model": {"2031-07": {"OutputTokens": 9}, "2031-05": {"OutputTokens": 4}}}
        saved_estimates = {"demo-model": {"2031-07": 4.5, "2031-08": 99.0, "2031-06": "x", "2031-04": -2.0,
                                          "2031-03": float("nan"), "2031-02": 5e9}, "other": "garbage"}
        lines, _, names = foundry.model_lines(live, saved_tokens, {}, self.now, {"demo-model": {"2031-08-07": 1.0}},
                                              saved_estimates)
        # This month comes from the live query; May has tokens but no estimate, so all time is "at least".
        self.assertEqual(lines, ["demo-model (Azure estimate): ≈$1.00 · ≈$1.00 · ≈$1.00 · ≥$5.50"])
        self.assertEqual(names["pending"], ["demo-model"])
        lines, _, _ = foundry.model_lines(live, {"demo-model": {"2031-07": {"OutputTokens": 9}}}, {}, self.now,
                                          {"demo-model": {"2031-08-07": 1.0}}, {"demo-model": {"2031-07": 4.5}})
        self.assertEqual(lines, ["demo-model (Azure estimate): ≈$1.00 · ≈$1.00 · ≈$1.00 · ≈$5.50"])

    def test_history_keeps_monthly_estimates(self):
        invoices = {"monthly": {"Example Service": {"2031-08": 0.75}}, "daily": {}, "currency": "USD"}
        resource = "/subscriptions/demo/resourceGroups/rg/providers/x/accounts/demo"
        recent = {"demo-model": {"2031-08-05": 1.25, "2031-08-06": 2.0, "2031-07-30": 0.5}}
        for answer, expected in ((recent, {"demo-model": {"2031-04": 3.0, "2031-07": 0.5, "2031-08": 3.25}}),
                                 (RuntimeError("az failed"), {"demo-model": {"2031-04": 3.0}})):
            with tempfile.TemporaryDirectory() as d, \
                    mock.patch.object(foundry, "_invoices", side_effect=lambda *a: json.loads(json.dumps(invoices))), \
                    mock.patch.object(foundry, "_tokens", return_value={}), \
                    mock.patch.object(foundry, "_estimates", side_effect=[answer]):  # returned, or raised
                self.spend.save(d, fetched=0, estimates={"demo-model": {"2031-04": 3.0}})
                hist = self.spend.history(d, resource_id=resource)
                on_disk = common.read_json(os.path.join(d, foundry.HISTORY_FILE))
            self.assertEqual(on_disk["estimates"], expected, repr(answer))
            self.assertEqual(hist["estimates"], expected)
        with tempfile.TemporaryDirectory() as d:
            self.spend.save(d, fetched=time.time(), estimates=[1, 2])  # a broken part of a saved file
            self.assertEqual(foundry.history(None, "sub", "rg", None, d, 6, False, self.now)["estimates"], {})

    def test_read_uses_the_estimate_and_lists_only_models_that_need_a_price(self):
        live = {"demo-model": {"2031-08-07": {"InputTokens": 9_000_000, "OutputTokens": 100_000}},
                "cache-model": {"2031-08-07": {"InputTokens": 1000, "cacheReadInputTokens": 1_000_000,
                                               "OutputTokens": 100_000}},
                "partner-c": self.TODAY}
        prices = {"demo-model": {"input": 2.0, "output": 10.0},
                  "cache-model": {"input": 3, "output": 15, "cache_read": 0.3}}  # 0.003 + 0.3 + 1.5
        with tempfile.TemporaryDirectory() as d:
            settings = {"resource_group": "demo-rg", "resource": "demo-resource", "cache_dir": d,
                        "prices_usd_per_million": prices}
            r = self.spend.read_with(settings, live, {"demo-model": {"2031-08-07": 3.5}})
            values = {x["label"]: x["value"] for x in r["rows"]}
            self.assertEqual(values["Today"], "≥$5.30")  # 3.50 + 1.80; partner-c has no price
            self.assertEqual(r["unpriced"], 1)
            self.assertIn("· demo-model (Azure estimate): ≈$3.50 · ≈$3.50 · ≈$3.50 · ≈$3.50", r["details"])
            self.assertEqual(sorted(foundry.load_deployments(d)), ["cache-model", "partner-c"])  # not demo-model
            # The estimate query fails (preview metric, or none on this resource): prices from settings, no error.
            r = self.spend.read_with(settings, live, None)
            self.assertEqual({x["label"]: x["value"] for x in r["rows"]}["Today"], "≥$20.80")  # 19.00 + 1.80
            self.assertIn("· demo-model (price from settings): ≈$19.00 · ≈$19.00 · ≈$19.00 · ≈$19.00", r["details"])
            # The token query fails: the estimate query is not even tried, and every row is "at least".
            r = self.spend.read_with(settings, None, {"demo-model": {"2031-08-07": 3.5}})
            self.assertEqual(self.spend.estimate_calls, 0)
            self.assertEqual({x["label"]: x["value"] for x in r["rows"]}, {"Spend": "unknown"})
        details = self.spend.read_with(dict(settings, cache_dir=None), {"demo-model": live["demo-model"]},
                                       {})["details"]
        self.assertFalse(any("Azure estimate" in x for x in details[2:]))  # no data: back to the price from settings
        self.assertIn("Each total = max(model estimates, invoice); weeks start Monday; days are UTC", details)


class FoundryPrices(unittest.TestCase):
    """Prices typed in the window or with --set-price, and the deployments file the window reads."""

    def test_parse_price(self):
        for text, value in (("2", 2), ("2.5", 2.5), ("2,5", 2.5), ("0.075", 0.075), (" 3 ", 3), (".5", 0.5),
                            (",5", 0.5), ("0", 0), ("10000", 10000), ("0.000001", 0.000001), ("007", 7)):
            parsed = foundry.parse_price(text)
            self.assertEqual(parsed, value, text)
            self.assertIs(type(parsed), type(value), text)  # whole numbers stay int
        for text in ("", " ", "\t"):
            self.assertIsNone(foundry.parse_price(text), repr(text))  # empty: no price
        for text in ("nan", "NaN", "inf", "Infinity", "1e3", "1E3", "1_0", "-1", "+1", "１", "١", "1.2.3", "10001",
                     "10000.5", "1.1234567", "abc", "1,000.5", "$1", "1 000", "5.", "0x1", "1\n", " 1",
                     "123456", None, 5):
            with self.assertRaises(ValueError, msg=repr(text)):
                foundry.parse_price(text)

    def test_prices_above_the_bound_are_no_price(self):
        self.assertEqual(foundry.valid_price(10000), 10000.0)
        for bad in (10000.01, -0.01, float("nan"), float("inf"), True, "2", None):
            self.assertIsNone(foundry.valid_price(bad), repr(bad))
        tokens = {"OutputTokens": 1_000_000}
        self.assertEqual(foundry.estimate(tokens, {"output": 10000}), 10000.0)
        self.assertIsNone(foundry.estimate(tokens, {"output": 20000}))  # a typo-sized price counts as none

    def test_price_text(self):
        for value, text in ((2, "2"), (2.0, "2"), (2.5, "2.5"), (0.075, "0.075"), (10000, "10000"), (0, "0"),
                            (1e-7, "0"), (-1, ""), ("2", ""), (None, ""), (float("nan"), ""), (True, "")):
            self.assertEqual(foundry.price_text(value), text, repr(value))

    def test_deployments_file_round_trip_and_checks(self):
        with tempfile.TemporaryDirectory() as d:
            used = {"demo-model": ["InputTokens", "OutputTokens"], "other.model_2": ["cacheReadInputTokens"],
                    "@~/x": ["OutputTokens"], "?": ["OutputTokens"], "a b": ["OutputTokens"]}
            foundry.save_deployments(d, used)
            path = os.path.join(d, foundry.DEPLOYMENTS_FILE)
            self.assertEqual(stat.S_IMODE(os.stat(path).st_mode), 0o600)
            saved = common.read_json(path)
            self.assertEqual(sorted(saved), ["deployments", "time"])
            self.assertEqual(saved["deployments"], {"demo-model": ["InputTokens", "OutputTokens"],
                                                    "other.model_2": ["cacheReadInputTokens"]})  # no amounts
            self.assertEqual(foundry.load_deployments(d), saved["deployments"])
            common.write_private_json(d, foundry.DEPLOYMENTS_FILE, {"deployments": {
                "demo-model": ["OutputTokens", "evil", 5, "InputTokens"], "-x": ["OutputTokens"], "x" * 91: [],
                "ok-model": "OutputTokens", "fine": []}})
            self.assertEqual(foundry.load_deployments(d), {"demo-model": ["InputTokens", "OutputTokens"], "fine": []})
            for broken in ([1], "x", {"deployments": [1]}, {"deployments": "demo-model"}, {}):
                common.write_private_json(d, foundry.DEPLOYMENTS_FILE, broken)
                self.assertEqual(foundry.load_deployments(d), {}, broken)
            many = {f"model-{i:03d}": ["OutputTokens"] for i in range(80)}
            foundry.save_deployments(d, many)
            self.assertEqual(len(foundry.load_deployments(d)), foundry.MAX_DEPLOYMENTS)
            os.remove(path)
            self.assertEqual(foundry.load_deployments(d), {})
        self.assertEqual(foundry.load_deployments(None), {})

    def test_deployments_file_says_which_have_tokens_in_a_shown_period(self):
        with tempfile.TemporaryDirectory() as d:
            used = {"demo-model": ["InputTokens", "OutputTokens"], "old-model": ["OutputTokens"]}
            foundry.save_deployments(d, used, {"demo-model": ["OutputTokens"], "@x": ["OutputTokens"],
                                               "not-in-used": ["OutputTokens"]})
            self.assertEqual(foundry.load_deployments(d), used)
            self.assertEqual(foundry.load_current(d), {"demo-model": ["OutputTokens"]})
            foundry.save_deployments(d, used, {})
            self.assertEqual(foundry.load_current(d), {})  # nothing in a shown period
            foundry.save_deployments(d, used)  # an older file without the part: unknown, not "nothing"
            self.assertIsNone(foundry.load_current(d))
            common.write_private_json(d, foundry.DEPLOYMENTS_FILE, {"deployments": used, "current": [1]})
            self.assertIsNone(foundry.load_current(d))
        self.assertIsNone(foundry.load_current(None))

    def test_read_saves_deployments_only_after_a_token_read(self):
        spend = FoundrySpend("test_period_starts")
        spend.setUp()
        live = {"demo-model": {"2031-08-07": {"InputTokens": 900, "OutputTokens": 50}}}
        with tempfile.TemporaryDirectory() as d:
            settings = {"resource_group": "demo-rg", "resource": "demo-resource", "cache_dir": d}
            spend.read_with(settings, live)
            self.assertEqual(foundry.load_deployments(d), {"demo-model": ["InputTokens", "OutputTokens"]})
            spend.read_with(settings, None)  # the token read failed: the last list stays
            self.assertEqual(foundry.load_deployments(d), {"demo-model": ["InputTokens", "OutputTokens"]})
            spend.read_with(dict(settings, resource=None), {})  # no `resource`: no token metrics, nothing written
            self.assertEqual(foundry.load_deployments(d), {"demo-model": ["InputTokens", "OutputTokens"]})


# ---- main.py in this process ------------------------------------------------------------------------------

def file_state(path):
    with open(path, "rb") as f:
        return os.stat(path).st_mtime_ns, f.read()


def load_main():
    """main.py as a fresh module, with main.call replaced by the provider guard: a test that wants provider data
    sets its own fake. Its default CACHE and CONFIG point into the guard's temporary folder, so a run without --cache
    or --config never touches ~/Library/Caches/ai-limits-bar or the real config.json. Importing main.py replaces
    os.environ, so this process's environment is restored."""
    saved = dict(os.environ)
    try:
        spec = importlib.util.spec_from_file_location("ai_limits_main", os.path.join(ROOT, "ai_limits", "main.py"))
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
    finally:
        os.environ.clear()
        os.environ.update(saved)
    module.call = provider_guard("main.call")
    module.menu_bar_strip = lambda *args, **kwargs: None  # no drawing; a test that wants the strip sets its own
    defaults = tempfile.mkdtemp(dir=_GUARD_HOME.name)
    module.CACHE = os.path.join(defaults, "cache")
    module.CONFIG = os.path.join(defaults, "config.json")
    return module


class Version(unittest.TestCase):
    def test_launcher_metadata_matches_the_package_version(self):
        import ai_limits
        with open(PLUGIN, encoding="utf-8") as f:
            found = re.findall(r"^# <xbar\.version>v([0-9.]+)</xbar\.version>$", f.read(), re.MULTILINE)
        self.assertEqual(found, [ai_limits.__version__])


class ProviderGuard(unittest.TestCase):
    """Proof that the suite-wide guard holds: without a fake, a test hits the guard, not a provider."""

    def test_main_without_a_fake_hits_the_guard(self):
        m = load_main()
        with tempfile.TemporaryDirectory() as d:
            config = os.path.join(d, "config.json")
            with open(config, "w") as f:
                json.dump({"providers": [{"name": n, "enabled": True} for n in NAMES]}, f)
            with self.assertRaisesRegex(RealProviderRead, "main.call"), contextlib.redirect_stdout(io.StringIO()):
                m.main(["--config", config, "--cache", os.path.join(d, "cache")])

    def test_the_real_call_still_cannot_reach_a_provider(self):
        # What the real main.call runs (each provider's read) stops at the provider modules' own guards.
        for provider, settings, where in [(claude, {}, "claude.find_tool"), (codex, {}, "codex.find_tool"),
                                          (copilot, {}, "copilot.find_tool"),
                                          (foundry, {"resource_group": "rg"}, "foundry.find_tool")]:
            with self.assertRaisesRegex(RealProviderRead, where):
                provider.read(settings)
        with self.assertRaises(common.NotConfigured):
            gemini.read({})  # no hub file in the empty guard folder and no cache folder for agy: nothing real is read
        with tempfile.TemporaryDirectory() as d, self.assertRaisesRegex(RealProviderRead, "gemini.find_tool"):
            gemini.read({"cache_dir": d})  # with a cache folder, as main passes one, agy is looked for: guarded
        self.assertTrue(gemini.HUB.startswith(_GUARD_HOME.name))
        self.assertTrue(codex.SESSIONS.startswith(_GUARD_HOME.name))
        m = load_main()
        self.assertTrue(m.CACHE.startswith(_GUARD_HOME.name) and m.CONFIG.startswith(_GUARD_HOME.name))

    def test_no_test_opens_a_real_window(self):
        with self.assertRaisesRegex(RealProviderRead, "panel.run"):
            panel.show([("claude", "Claude", True, "")])
        with self.assertRaisesRegex(RealProviderRead, "panel.run"):
            panel.show_prices([("demo-model", "", ["", "", "", "", ""])], "x")
        with tempfile.TemporaryDirectory() as d:
            for switch in ("--choose", "--prices"):
                with self.assertRaises(AssertionError):
                    run_launcher([switch], config=os.path.join(d, "config.json"), cache=os.path.join(d, "c"))

    def test_every_process_run_goes_through_run_launcher(self):
        with open(os.path.abspath(__file__), encoding="utf-8") as f:
            source = f.read()
        run, popen = "subprocess." + "run(", "subprocess." + "Popen("  # split, so this line doesn't count itself
        self.assertEqual(source.count(run), 1)  # the one in run_launcher
        self.assertEqual(source.count(popen), 0)
        with tempfile.TemporaryDirectory() as d:
            with self.assertRaises(AssertionError):
                run_launcher([], config=os.path.join(ROOT, "config.json"), cache=os.path.join(d, "c"))


class Main(unittest.TestCase):
    """main.main() with `call` replaced, so no provider is ever really read."""

    def setUp(self):
        self.main = load_main()
        self.calls = []
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.dir = folder.name
        self.cache = os.path.join(self.dir, "cache")
        self.config = os.path.join(self.dir, "config.json")
        with open(self.config, "w") as f:
            json.dump({"providers": [{"name": "copilot", "enabled": True, "refresh_minutes": 5}]}, f)

    def run_main(self, *args, outcome=None):
        def fake(name, settings, forced):
            self.calls.append((name, settings["force"]))
            if isinstance(outcome, BaseException):
                raise outcome
            return {"title": "GITHUB COPILOT", "status": "ok", "rows": [row("AI credits", 23.0)], "details": [],
                    "note": None, "time": time.time()}
        self.main.call = fake
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            self.main.main(["--config", self.config, "--cache", self.cache, *args])
        return out.getvalue()

    def write_cache(self, age):
        common.write_private_json(self.cache, "copilot.json", {
            "title": "GITHUB COPILOT", "status": "ok", "details": [], "note": None, "time": time.time() - age,
            "rows": [row("AI credits", 31.0, resets=time.time() + 86400 * 5)]})

    def test_refresh_has_a_60_second_floor(self):
        self.write_cache(30)
        self.assertIn("31%", self.run_main("--refresh"))
        self.assertEqual(self.calls, [])  # younger than 60 seconds: served from the cache
        self.write_cache(120)
        self.run_main()
        self.assertEqual(self.calls, [])  # a normal run uses it for almost 5 minutes
        self.assertIn("23%", self.run_main("--refresh"))
        self.assertEqual(self.calls, [("copilot", True)])

    def test_unavailable_shows_cached_values_or_hides(self):
        self.write_cache(3600)
        out = self.run_main(outcome=common.Unavailable("GitHub refused the request"))
        self.assertIn("GitHub refused the request · last read", out)
        self.assertIn("31%", out)
        os.remove(os.path.join(self.cache, "copilot.json"))
        out = self.run_main(outcome=common.Unavailable("GitHub refused the request"))
        self.assertFalse(any("GitHub Copilot" in x for x in top_level(out)))
        self.assertIn("No supported AI tool found", out)
        self.assertEqual(self.main.load_not_set_up(self.cache), set())  # unavailable is not "not set up"

    def write_config(self, providers):
        with open(self.config, "w") as f:
            json.dump({"providers": providers}, f)

    def test_disabled_provider_is_never_read(self):
        self.write_config([{"name": "copilot", "enabled": True}, {"name": "gemini", "enabled": False}])
        for name in ("copilot", "gemini"):
            common.write_private_json(self.cache, f"{name}.json", {
                "title": name.upper(), "status": "ok", "details": [], "note": None, "time": time.time() - 3600,
                "rows": [row("Quota", 31.0)]})
        gemini_cache = os.path.join(self.cache, "gemini.json")
        before = file_state(gemini_cache)
        with mock.patch.object(self.main, "cache_read", wraps=self.main.cache_read) as reads:
            for args in ((), ("--fail", "gemini"), ("--refresh",)):
                out = self.run_main(*args)
                self.assertFalse(any(x.startswith("Gemini") for x in top_level(out)), args)
                self.assertNotIn("Couldn't read", out)  # --fail gemini would have shown a note had it been read
                self.assertNotIn("Gemini", out)  # not in the menu at all
        self.assertEqual({name for name, _ in self.calls}, {"copilot"})
        self.assertNotIn("gemini", {c.args[1] for c in reads.call_args_list})  # its cache is not even read
        self.assertEqual(file_state(gemini_cache), before)

    def test_missing_entry_is_off(self):
        out = self.run_main()  # setUp's config lists only copilot
        self.assertEqual({name for name, _ in self.calls}, {"copilot"})
        self.assertNotIn("All providers are off", out)

    def test_not_set_up_is_saved_for_the_panel(self):
        out = self.run_main(outcome=common.NotConfigured("gh not installed"))
        self.assertNotIn("GitHub Copilot", out)  # hidden; the panel explains it
        self.assertEqual(self.main.load_not_set_up(self.cache), {"copilot"})
        path = os.path.join(self.cache, self.main.STATE_FILE)
        self.assertEqual(stat.S_IMODE(os.stat(path).st_mode), 0o600)
        self.run_main()  # read fine this time: no longer "not set up"
        self.assertEqual(self.main.load_not_set_up(self.cache), set())

    def test_state_file_is_checked(self):
        path = os.path.join(self.cache, self.main.STATE_FILE)
        for state in ({"not_set_up": ["copilot"], "time": time.time() - 2 * 3600},  # stale
                      {"not_set_up": ["copilot"], "time": time.time() + 3600},      # from the future
                      {"not_set_up": "copilot", "time": time.time()}, {"time": time.time()}, [1], "x"):
            common.write_private_json(self.cache, self.main.STATE_FILE, state)
            self.assertEqual(self.main.load_not_set_up(self.cache), set(), state)
        common.write_private_json(self.cache, self.main.STATE_FILE,
                                  {"not_set_up": ["copilot", "evil", 5, "../x"], "time": time.time()})
        self.assertEqual(self.main.load_not_set_up(self.cache), {"copilot"})
        os.remove(path)
        self.assertEqual(self.main.load_not_set_up(self.cache), set())

    def test_first_entry_of_a_name_decides(self):
        self.write_config([{"name": "gemini", "enabled": False}, {"name": "gemini", "enabled": True}])
        self.run_main()
        self.assertEqual(self.calls, [])
        with contextlib.redirect_stdout(io.StringIO()):
            self.main.main(["--toggle", "gemini", "--config", self.config])
        with open(self.config) as f:
            self.assertEqual(json.load(f)["providers"], [{"name": "gemini", "enabled": True},
                                                         {"name": "gemini", "enabled": True}])
        self.run_main()
        self.assertEqual([name for name, _ in self.calls], ["gemini"])

    def test_menu_offers_the_real_launcher(self):
        params = swiftbar_params(providers_line(self.run_main("--skip", ALL)))
        self.assertEqual(params, {"bash": self.main.LAUNCHER, "param1": "--choose", "param2": "--config",
                                  "param3": self.config, "terminal": "false", "refresh": "true"})
        self.assertTrue(os.path.isfile(self.main.LAUNCHER))

    def test_arguments(self):
        args = self.main.parse_args(["--bogus", "x", "--skip", "a,b", "--conf", "y", "-h", "--refresh"])
        self.assertEqual((args.skip, args.config, args.refresh, args.debug), ("a,b", None, True, False))
        for bad in (["--config"], ["--cache", "--refresh"], ["--config", ""], ["--debug=yes"]):
            with self.assertRaises(self.main.ArgumentError, msg=bad):
                self.main.parse_args(bad)

    def test_relative_config_path_is_made_absolute(self):
        here = os.getcwd()
        os.chdir(self.dir)
        try:
            out = io.StringIO()
            self.main.call = lambda *a: self.fail("no provider may be read")
            with contextlib.redirect_stdout(out):
                self.main.main(["--config", "config.json", "--cache", "cache", "--skip", ALL])
        finally:
            os.chdir(here)
        line = next(x for x in out.getvalue().splitlines() if x.startswith("Open settings"))
        self.assertEqual(os.path.realpath(swiftbar_params(line)["param1"]), os.path.realpath(self.config))

    def test_broken_config_falls_back_with_a_note(self):
        for text in ("{not json", "[1, 2]", '"text"'):
            with open(self.config, "w") as f:
                f.write(text)
            config, unreadable = self.main.load_config(self.config, create=False)
            self.assertTrue(unreadable, text)
            self.assertIsInstance(config.get("providers"), list)
        missing = os.path.join(self.dir, "missing.json")
        self.assertFalse(self.main.load_config(missing, create=False)[1])
        self.assertFalse(os.path.exists(missing))  # created only for the default config.json

    def test_cache_permissions_and_cleanup(self):
        folder = os.path.join(self.dir, "private")
        self.main.cache_write(folder, "copilot", {"time": 1})
        self.assertEqual(os.stat(folder).st_mode & 0o777, 0o700)
        self.assertEqual(os.stat(os.path.join(folder, "copilot.json")).st_mode & 0o777, 0o600)
        self.assertEqual(sorted(os.listdir(folder)), ["copilot.json"])  # no temp file left behind
        link = os.path.join(self.dir, "link")
        os.symlink(folder, link)
        with self.assertRaises(OSError):
            self.main.cache_write(link, "copilot", {"time": 1})


class Toggle(unittest.TestCase):
    """--toggle on temporary config files only: every call goes through `toggle()` below, which always passes
    --config."""

    ORIGINAL = ('{"providers": [{"name": "claude", "enabled": true, "refresh_minutes": 5, '
                '"zz_unknown": [1, 2.5, null, "x", {"b": 2, "a": 1}], "timeout_seconds": 15}, '
                '{"timeout_seconds": 9, "name": "gemini", "enabled": true, "note": "caf\u00e9"}, "not an entry"], '
                '"debug_shapes": false, "custom": {"z": 1, "a": [true]}, "number": 2.5e-3, "text": "x"}')

    def setUp(self):
        self.main = load_main()
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.dir = os.path.join(folder.name, "settings")
        os.mkdir(self.dir)
        self.config = os.path.join(self.dir, "config.json")
        self.write(self.ORIGINAL)

    def write(self, text, path=None):
        with open(path or self.config, "w", encoding="utf-8") as f:
            f.write(text)

    def read(self, path=None):
        with open(path or self.config, "rb") as f:
            return f.read()

    def toggle(self, name, config=None):
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            self.main.main(["--toggle", name, "--config", config or self.config, "--cache",
                            os.path.join(self.dir, "..", "cache")])
        self.assertEqual(out.getvalue(), "")  # a toggle prints nothing
        self.files_now(config)

    def files_now(self, config=None):
        folder = os.path.dirname(os.path.realpath(config or self.config))
        names = os.listdir(folder)
        self.assertFalse([x for x in names if x.endswith(".tmp")], names)  # no temp file left behind
        return names

    def test_round_trip_keeps_everything_else(self):
        original = json.loads(self.ORIGINAL)
        self.toggle("gemini")
        once = json.loads(self.read())
        self.assertIs(once["providers"][1]["enabled"], False)
        once["providers"][1]["enabled"] = True
        self.assertEqual(json.dumps(once), json.dumps(original))  # same values, types and key order
        self.toggle("gemini")
        self.assertEqual(json.dumps(json.loads(self.read())), json.dumps(original))
        self.toggle("claude")
        self.assertIs(json.loads(self.read())["providers"][0]["enabled"], False)

    def test_file_format_is_one_provider_per_line(self):
        self.toggle("gemini")
        data = json.loads(self.read())
        lines = self.read().decode("utf-8").splitlines()
        entries = [json.dumps(p, ensure_ascii=False) for p in data["providers"]]
        self.assertEqual(lines[:2], ["{", '  "providers": ['])
        self.assertEqual(lines[2:5], [f"    {entries[0]},", f"    {entries[1]},", f"    {entries[2]}"])
        self.assertEqual(lines[5], "  ],")
        self.assertEqual(lines[6:], ['  "debug_shapes": false,', '  "custom": {"z": 1, "a": [true]},',
                                     '  "number": 0.0025,', '  "text": "x"', "}"])
        self.assertIn('"note": "café"', lines[3])  # ensure_ascii=False

    def test_missing_entry_and_missing_list(self):
        self.write('{"providers": [{"name": "claude", "enabled": false}]}')
        self.toggle("codex")
        self.assertEqual(json.loads(self.read())["providers"],
                         [{"name": "claude", "enabled": False}, {"name": "codex", "enabled": True}])
        self.write('{"debug_shapes": true}')
        self.toggle("claude")
        self.assertEqual(json.loads(self.read()), {"debug_shapes": True, "providers": [{"name": "claude",
                                                                                        "enabled": True}]})
        self.write('{"providers": "oops", "debug_shapes": true}')
        self.toggle("claude")
        self.assertEqual(list(json.loads(self.read()).items()),
                         [("providers", [{"name": "claude", "enabled": True}]), ("debug_shapes", True)])
        for value in ("yes", 1, None):
            self.write(json.dumps({"providers": [{"name": "codex", "enabled": value}]}))
            self.toggle("codex")
            self.assertIs(json.loads(self.read())["providers"][0]["enabled"], True)  # anything but true -> true

    def test_unreadable_file_and_unknown_names_are_left_alone(self):
        for text in ("{not json", "[1, 2]", '"text"', ""):
            self.write(text)
            before = self.read()
            self.toggle("gemini")
            self.assertEqual(self.read(), before, text)
        self.write(self.ORIGINAL)
        for name in ("evil", "", "../config", "gemini,claude", "GEMINI", "gemini\n"):
            self.toggle(name)
            self.assertEqual(self.read().decode("utf-8"), self.ORIGINAL, repr(name))

    def test_mode_is_kept(self):
        for mode in (0o644, 0o600, 0o640):
            os.chmod(self.config, mode)
            self.toggle("gemini")
            self.assertEqual(stat.S_IMODE(os.stat(self.config).st_mode), mode)

    def test_symlinked_config_keeps_the_link(self):
        elsewhere = os.path.join(os.path.dirname(self.dir), "linked")
        os.mkdir(elsewhere)
        link = os.path.join(elsewhere, "config.json")
        os.symlink(self.config, link)
        self.toggle("gemini", config=link)
        self.assertTrue(os.path.islink(link))
        self.assertIs(json.loads(self.read())["providers"][1]["enabled"], False)  # the target was updated
        self.assertEqual(os.listdir(elsewhere), ["config.json"])

    def test_cache_is_not_touched(self):
        cache = os.path.join(os.path.dirname(self.dir), "cache")
        common.write_private_json(cache, "gemini.json", {"time": 1, "rows": []})
        path = os.path.join(cache, "gemini.json")
        before = (os.stat(path).st_mtime_ns, self.read(path))
        self.toggle("gemini")
        self.toggle("gemini")
        self.assertEqual((os.stat(path).st_mtime_ns, self.read(path)), before)
        self.assertEqual(os.listdir(cache), ["gemini.json"])

    def test_new_file_starts_from_the_example(self):
        example = os.path.join(self.dir, "example.json")
        self.write('{"providers": [{"name": "claude", "enabled": true}, {"name": "gemini", "enabled": true}]}',
                   example)
        target = os.path.join(self.dir, "new.json")
        with mock.patch.object(self.main, "EXAMPLE", example):
            self.toggle("gemini", config=target)  # --config to a file that is not there: what the menu showed
            self.assertEqual(json.loads(self.read(target))["providers"],
                             [{"name": "claude", "enabled": True}, {"name": "gemini", "enabled": False}])
            self.assertEqual(stat.S_IMODE(os.stat(target).st_mode), 0o600)
            default = os.path.join(self.dir, "default.json")
            self.assertTrue(self.main.toggle(default, "claude", create=True))  # the default config.json rule
            self.assertEqual(json.loads(self.read(default))["providers"][0], {"name": "claude", "enabled": False})
            self.assertEqual(stat.S_IMODE(os.stat(default).st_mode), 0o600)

    def test_default_config_as_swiftbar_uses_it(self):
        """No --config, as in SwiftBar's own runs and clicks; CONFIG and EXAMPLE point into the temp folder."""
        default, example = os.path.join(self.dir, "default.json"), os.path.join(self.dir, "example.json")
        self.write(json.dumps({"providers": [{"name": n, "enabled": n != "foundry"} for n in NAMES]}), example)
        cache = os.path.join(os.path.dirname(self.dir), "cache")
        outputs = []
        with mock.patch.object(self.main, "CONFIG", default), mock.patch.object(self.main, "EXAMPLE", example):
            for args in (["--cache", cache, "--skip", ALL], ["--toggle", "gemini"], ["--cache", cache, "--skip", ALL]):
                self.assertEqual(os.path.dirname(self.main.CONFIG), self.dir)  # never the real config.json
                out = io.StringIO()
                with contextlib.redirect_stdout(out):
                    self.main.main(args)
                outputs.append(out.getvalue())
        self.assertEqual(outputs[1], "")
        self.assertEqual(stat.S_IMODE(os.stat(default).st_mode), 0o600)  # created from the example on first run
        self.assertIs(json.loads(self.read(default))["providers"][2]["enabled"], False)
        for menu in (outputs[0], outputs[2]):
            params = swiftbar_params(providers_line(menu))
            self.assertEqual(params, {"bash": self.main.LAUNCHER, "param1": "--choose", "terminal": "false",
                                      "refresh": "true"})  # the default file needs no --config
        self.files_now(default)

    def test_set_enabled_writes_several_changes_at_once(self):
        with mock.patch.object(self.main, "_write_atomic", wraps=self.main._write_atomic) as writes:
            self.assertTrue(self.main.set_enabled(self.config, {"claude": False, "gemini": False, "codex": True,
                                                                "foundry": False, "evil": True}, False))
        self.assertEqual(writes.call_count, 1)
        data = json.loads(self.read())
        self.assertEqual([(p["name"], p["enabled"]) for p in data["providers"] if isinstance(p, dict)],
                         [("claude", False), ("gemini", False), ("codex", True)])  # foundry: no entry, stays off
        original = json.loads(self.ORIGINAL)
        data["providers"][0]["enabled"] = data["providers"][1]["enabled"] = True
        del data["providers"][3]
        self.assertEqual(json.dumps(data), json.dumps(original))  # everything else as it was
        before = self.read()
        with mock.patch.object(self.main, "_write_atomic") as writes:
            self.assertFalse(self.main.set_enabled(self.config, {"claude": False, "codex": True, "copilot": False},
                                                   False))
        writes.assert_not_called()  # nothing changes: nothing is written
        self.assertEqual(self.read(), before)
        self.files_now()

    def test_nan_infinity_and_lone_surrogates(self):
        self.write('{"providers": [{"name": "gemini", "enabled": true, "x": NaN, "y": -Infinity}], '
                   '"label": "a\\ud800b"}')
        self.toggle("gemini")
        text = self.read().decode("utf-8")
        data = json.loads(text)
        self.assertIs(data["providers"][0]["enabled"], False)
        self.assertIn('"x": NaN, "y": -Infinity', text)
        self.assertEqual(data["label"], "a\ud800b")

    def test_failures_leave_the_file_unchanged(self):
        before = self.read()
        lock = os.open(self.dir, os.O_RDONLY)
        try:
            fcntl.flock(lock, fcntl.LOCK_EX)  # another change, or an open panel
            with mock.patch.object(self.main, "LOCK_SECONDS", 0.2), self.assertRaises(self.main.Busy):
                self.toggle("gemini")
        finally:
            os.close(lock)
        self.assertEqual(self.read(), before)
        if not IS_ROOT:
            os.chmod(self.dir, 0o500)  # the folder can't take the temp file
            try:
                with self.assertRaises(OSError):
                    self.toggle("gemini")
            finally:
                os.chmod(self.dir, 0o700)
        self.assertEqual(self.read(), before)
        self.files_now()


class KeepValues(unittest.TestCase):
    """A "Menu bar shows" click must show the new number at once: --show leaves a short-lived marker, and the
    --refresh run SwiftBar starts right after the click then uses the values already read."""

    def setUp(self):
        self.main = load_main()
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.dir = folder.name
        self.cache = os.path.join(self.dir, "cache")
        self.config = os.path.join(self.dir, "config.json")
        self.marker = os.path.join(self.cache, self.main.KEEP_FILE)
        self.write_config([{"name": "claude", "enabled": True, "refresh_minutes": 5}])
        self.calls = []

        def fake(name, settings, forced):
            self.calls.append((name, settings["force"]))
            return {"title": name.upper(), "status": "ok", "details": [], "note": None, "time": time.time(),
                    "rows": [row("5-hour", 88.0, resets=time.time() + 3600)]}
        self.main.call = fake

    def write_config(self, providers, **extra):
        with open(self.config, "w", encoding="utf-8") as f:
            json.dump({"providers": providers, **extra}, f)

    def cache_claude(self, age=120):
        """Older than the 60 s refresh floor, younger than refresh_minutes (5 min - 30 s)."""
        common.write_private_json(self.cache, "claude.json", {
            "title": "CLAUDE", "status": "ok", "details": [], "note": None, "time": time.time() - age,
            "rows": [row("5-hour", 31.0, resets=time.time() + 3600), row("Weekly", 57.0, resets=time.time() + 3600)]})

    def run_main(self, *args):
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            self.main.main([*args, "--config", self.config, "--cache", self.cache])
        return out.getvalue()

    def write_marker(self, text):
        os.makedirs(self.cache, exist_ok=True)
        with open(self.marker, "w", encoding="utf-8") as f:
            f.write(text)

    def test_show_then_refresh_uses_the_values_already_read(self):
        self.cache_claude()
        self.assertEqual(self.run_main("--show", "claude:5-hour"), "")
        with open(self.marker, encoding="utf-8") as f:
            marker = json.load(f)
        self.assertEqual(list(marker), ["time"])
        self.assertAlmostEqual(marker["time"], time.time(), delta=30)
        self.assertEqual(stat.S_IMODE(os.stat(self.marker).st_mode), 0o600)
        text = self.run_main("--refresh")
        self.assertEqual(self.calls, [])  # not re-read: the cached 31% is shown at once
        self.assertTrue(menu_lines(text)[0].startswith("31% | "))
        self.assertFalse(os.path.exists(self.marker))  # used once
        self.run_main("--refresh")
        self.assertEqual(self.calls, [("claude", True)])  # the next forced refresh reads again

    def test_marker_is_written_when_nothing_changes_and_when_config_is_unreadable(self):
        self.write_config([{"name": "claude", "enabled": True}], menu_bar={"provider": "claude", "limit": "5-hour"})
        with mock.patch.object(self.main, "_write_atomic") as config_writes:
            self.run_main("--show", "claude:5-hour")
        config_writes.assert_not_called()
        self.assertTrue(os.path.exists(self.marker))
        os.remove(self.marker)
        with open(self.config, "w") as f:
            f.write("{not json")
        self.run_main("--show", "claude:5-hour")
        self.assertTrue(os.path.exists(self.marker))
        with open(self.config) as f:
            self.assertEqual(f.read(), "{not json")

    def test_no_marker_after_a_refusal_or_a_busy_lock(self):
        with self.assertRaises(self.main.ArgumentError):
            self.run_main("--show", "evil:5-hour")
        self.assertFalse(os.path.exists(self.marker))
        lock = os.open(self.dir, os.O_RDONLY)
        try:
            fcntl.flock(lock, fcntl.LOCK_EX)  # a panel is open
            with mock.patch.object(self.main, "LOCK_SECONDS", 0.2), self.assertRaises(self.main.Busy):
                self.run_main("--show", "claude:5-hour")
        finally:
            os.close(lock)
        self.assertFalse(os.path.exists(self.marker))

    def test_bad_markers_do_not_suppress_and_are_removed(self):
        now = time.time()
        target = os.path.join(self.dir, "elsewhere.json")
        with open(target, "w") as f:
            json.dump({"time": now}, f)
        cases = {"expired": json.dumps({"time": now - 11}), "future": json.dumps({"time": now + 5}),
                 "garbage": "{not json", "list": "[1]", "text time": '{"time": "now"}', "bool time": '{"time": true}',
                 "nan time": '{"time": NaN}', "empty": "", "symlink": None}
        for case, text in cases.items():
            self.cache_claude()
            self.calls.clear()
            if text is None:
                os.makedirs(self.cache, exist_ok=True)
                os.symlink(target, self.marker)
            else:
                self.write_marker(text)
            self.run_main("--refresh")
            self.assertEqual(self.calls, [("claude", True)], case)  # forced, as without a marker
            self.assertFalse(os.path.lexists(self.marker), case)
        self.assertTrue(os.path.exists(target))  # a symlinked marker is removed, not what it points to

    def test_without_a_marker_or_without_refresh_nothing_changes(self):
        self.cache_claude()
        self.run_main("--refresh")
        self.assertEqual(self.calls, [("claude", True)])  # plain --refresh: forced as before
        self.cache_claude()
        self.calls.clear()
        self.write_marker(json.dumps({"time": time.time()}))
        self.run_main()
        self.assertEqual(self.calls, [])  # a normal run uses the fresh cache anyway
        self.assertTrue(os.path.exists(self.marker))  # and leaves the marker alone (it simply expires)

    def test_cached_values_of_any_age_are_kept_for_that_run(self):
        self.cache_claude(age=20 * 60)  # older than refresh_minutes: a scheduled run would read it again
        self.run_main("--show", "claude:5-hour")
        text = self.run_main("--refresh")
        self.assertEqual(self.calls, [])  # kept, whatever its age: the click is always instant
        self.assertTrue(menu_lines(text)[0].startswith("31% | "))
        self.run_main()  # the next scheduled run (no --refresh, no marker): the normal freshness rule again
        self.assertEqual(self.calls, [("claude", False)])

    def test_a_forced_failure_still_goes_through_call(self):
        self.cache_claude()
        self.run_main("--show", "claude:5-hour")
        self.run_main("--refresh", "--fail", "claude")
        self.assertEqual(self.calls, [("claude", False)])  # --fail wins over the kept cache

    def test_a_provider_without_values_is_still_read(self):
        self.write_config([{"name": "claude", "enabled": True}, {"name": "codex", "enabled": True}])
        self.cache_claude()
        self.run_main("--show", "codex:5-hour")
        text = self.run_main("--refresh")
        self.assertEqual(self.calls, [("codex", False)])  # read, but not as a forced refresh (Foundry's force too)
        self.assertTrue(menu_lines(text)[0].startswith("88% | "))


class Show(unittest.TestCase):
    """--show on temporary config files only: every call passes --config."""

    TEXT = ('{"providers": [{"name": "claude", "enabled": true}, {"name": "codex", "enabled": false}], '
            '"debug_shapes": false, "custom": [1, "x"]}')

    def setUp(self):
        self.main = load_main()
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.dir = os.path.join(folder.name, "settings")
        os.mkdir(self.dir)
        self.cache = os.path.join(folder.name, "cache")
        self.config = os.path.join(self.dir, "config.json")
        self.write(self.TEXT)  # load_main's guard stops any provider read if --show ever fell through

    def write(self, text):
        with open(self.config, "w", encoding="utf-8") as f:
            f.write(text)

    def read(self):
        with open(self.config, encoding="utf-8") as f:
            return f.read()

    def show(self, value):
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            self.main.main(["--show", value, "--config", self.config, "--cache", self.cache])
        self.assertEqual(out.getvalue(), "")  # prints nothing
        self.assertFalse([x for x in os.listdir(self.dir) if x.endswith(".tmp")])
        return self.read()

    def test_pin_and_back(self):
        text = self.show("claude:5-hour")
        data = json.loads(text)
        self.assertEqual(data["menu_bar"], {"provider": "claude", "limit": "5-hour"})
        self.assertEqual(list(data), ["providers", "debug_shapes", "custom", "menu_bar"])
        self.assertEqual(data["custom"], [1, "x"])
        lines = text.splitlines()
        self.assertIn('    {"name": "claude", "enabled": true},', lines)  # still one provider per line
        self.assertIn('  "menu_bar": {"provider": "claude", "limit": "5-hour"}', lines)
        self.assertEqual(json.loads(self.show("claude:Weekly Opus"))["menu_bar"],
                         {"provider": "claude", "limit": "Weekly Opus"})
        data = json.loads(self.show("highest"))
        self.assertEqual(data["menu_bar"], "highest")
        self.assertEqual(list(data), ["providers", "debug_shapes", "custom", "menu_bar"])  # stays in place

    def test_no_change_no_write(self):
        self.write(self.TEXT)
        with mock.patch.object(self.main, "_write_atomic") as writes:
            self.show("highest")  # missing means highest already
            self.write('{"providers": [], "menu_bar": {"provider": "codex", "limit": "Weekly"}}')
            self.show("codex:Weekly")
        writes.assert_not_called()

    def test_refusals_write_nothing(self):
        for bad in ("evil:5-hour", "claude", "claude:", ":5-hour", "CLAUDE:5-hour", "claude:a|b", "claude:Demo (High)",
                    "claude:-x", "claude:" + "x" * 31, "claude:a\nb", "claude:a:b", "claude:a'b", "Highest", "",
                    "claude:é"):
            with self.assertRaises(self.main.ArgumentError, msg=bad):
                self.show(bad)
            self.assertEqual(self.read(), self.TEXT, bad)

    def test_unreadable_config_is_left_alone(self):
        for text in ("{not json", "[1]"):
            self.write(text)
            self.assertEqual(self.show("claude:5-hour"), text)

    def test_set_enabled_keeps_menu_bar(self):
        self.write('{"providers": [{"name": "claude", "enabled": true}], '
                   '"menu_bar": {"provider": "claude", "limit": "5-hour"}, "debug_shapes": false}')
        self.assertTrue(self.main.set_enabled(self.config, {"claude": False, "codex": True}, False))
        lines = self.read().splitlines()
        self.assertEqual(lines[:6], ["{", '  "providers": [', '    {"name": "claude", "enabled": false},',
                                     '    {"name": "codex", "enabled": true}', "  ],",
                                     '  "menu_bar": {"provider": "claude", "limit": "5-hour"},'])

    def test_round_trip_with_the_menu(self):
        def run_menu():
            out = io.StringIO()
            self.main.call = lambda name, settings, forced: {
                "title": "CLAUDE", "status": "ok", "details": [], "note": None, "time": time.time(),
                "rows": [row("5-hour", 31.0, resets=time.time() + 3600),
                         row("Weekly", 57.0, resets=time.time() + 3600)]}
            with contextlib.redirect_stdout(out):
                self.main.main(["--config", self.config, "--cache", self.cache, "--refresh"])
            return out.getvalue()
        self.show("claude:5-hour")
        text = run_menu()
        first = menu_lines(text)[0]
        self.assertTrue(first.startswith("31% | "))
        self.assertTrue(swiftbar_params(first)["tooltip"].startswith("Showing Claude 5-hour 31%"))
        entry = next(x for x in menu_lines(text) if x.startswith("--Claude · 5-hour"))
        self.assertEqual(swiftbar_params(entry), {"checked": "true", "bash": self.main.LAUNCHER, "param1": "--show",
                                                  "param2": "claude:5-hour", "param3": "--config",
                                                  "param4": self.config, "terminal": "false", "refresh": "true"})
        self.show("highest")
        text = run_menu()
        self.assertTrue(menu_lines(text)[0].startswith("57% | "))
        self.assertIn("checked", swiftbar_params(next(x for x in menu_lines(text) if x.startswith("--Highest of all"))))


class Choose(unittest.TestCase):
    """--choose with the panel replaced by a fake: no window is opened. Always a temp --config and --cache."""

    def setUp(self):
        self.main = load_main()
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.dir = os.path.join(folder.name, "settings")
        os.mkdir(self.dir)
        self.cache = os.path.join(folder.name, "cache")
        self.config = os.path.join(self.dir, "config.json")
        self.text = ('{"providers": [{"name": "claude", "enabled": true, "x": 1}, '
                     '{"name": "codex", "enabled": true}, {"name": "gemini", "enabled": false}, '
                     '{"name": "copilot", "enabled": true}], "debug_shapes": false}')
        with open(self.config, "w") as f:
            f.write(self.text)
        self.shown, self.settings = [], []

    def choose(self, answer=None, side_effect=None):
        """Runs --choose; the fake panel records its rows and answers (code, stdout, stderr)."""
        def fake(rows, mode="panel", timeout=None, gauge=True, groups=None):
            self.shown.append(rows)
            self.settings.append((gauge, groups))
            if side_effect:
                side_effect()
            return answer if answer is not None else (0, "cancel\n", "")
        out = io.StringIO()
        with mock.patch.object(panel, "show", side_effect=fake), contextlib.redirect_stdout(out):
            self.main.main(["--choose", "--config", self.config, "--cache", self.cache])
        self.assertEqual(out.getvalue(), "")  # prints nothing
        self.assertFalse([x for x in os.listdir(self.dir) if x.endswith(".tmp")])
        with open(self.config) as f:
            return f.read()

    @staticmethod
    def answer(gauge="on", ring_group="gemini", **states):
        lines = "".join(f"{n}={'on' if states.get(n) else 'off'}\n" for n in NAMES)
        return 0, f"{lines}gauge={gauge}\nring_gemini={ring_group}\n", ""

    def test_save_applies_everything_in_one_write(self):
        with mock.patch.object(self.main, "_write_atomic", wraps=self.main._write_atomic) as writes:
            text = self.choose(self.answer(claude=True, gemini=True, foundry=True))
        self.assertEqual(writes.call_count, 1)
        data = json.loads(text)
        self.assertEqual([(p["name"], p["enabled"]) for p in data["providers"]],
                         [("claude", True), ("codex", False), ("gemini", True), ("copilot", False),
                          ("foundry", True)])
        self.assertEqual(data["providers"][0]["x"], 1)
        self.assertEqual(list(data), ["providers", "debug_shapes"])

    def test_panel_shows_the_current_gauge_and_ring_group(self):
        self.choose()
        self.assertEqual(self.settings, [(True, {"gemini": "gemini"})])  # defaults
        data = json.loads(self.text)
        data.update(menu_bar_gauge=False, ring_group={"gemini": "3p"})
        with open(self.config, "w") as f:
            json.dump(data, f)
        self.choose()
        self.assertEqual(self.settings[1], (False, {"gemini": "3p"}))

    def test_save_writes_gauge_and_ring_group_in_the_same_write(self):
        unchanged = dict(claude=True, codex=True, copilot=True)
        with mock.patch.object(self.main, "_write_atomic", wraps=self.main._write_atomic) as writes:
            self.assertEqual(self.choose(self.answer(**unchanged)), self.text)  # nothing changed: no write
            text = self.choose(self.answer(gauge="off", ring_group="3p", **unchanged))
            self.assertEqual(writes.call_count, 1)
            data = json.loads(text)
            self.assertEqual((data["menu_bar_gauge"], data["ring_group"]), (False, {"gemini": "3p"}))
            self.assertEqual([p["enabled"] for p in data["providers"]], [True, True, False, True])
            text = self.choose(self.answer(gauge="on", ring_group="gemini", claude=False, codex=True, copilot=True))
            self.assertEqual(writes.call_count, 2)  # providers and settings together, once
        data = json.loads(text)
        self.assertEqual((data["menu_bar_gauge"], data["ring_group"], data["providers"][0]["enabled"]),
                         (True, {"gemini": "gemini"}, False))

    def test_panel_rows_and_notes(self):
        common.write_private_json(self.cache, self.main.STATE_FILE,
                                  {"not_set_up": ["copilot", "gemini"], "time": time.time()})
        self.choose()
        self.assertEqual(self.shown, [[("claude", "Claude", True, ""), ("codex", "Codex (GPT)", True, ""),
                                       ("gemini", "Gemini", False, ""),  # off: no note
                                       ("copilot", "GitHub Copilot", True, render.NOT_SET_UP),
                                       ("foundry", "Microsoft Foundry", False, "")]])
        common.write_private_json(self.cache, self.main.STATE_FILE,
                                  {"not_set_up": ["copilot"], "time": time.time() - 7200})
        self.choose()
        self.assertEqual(self.shown[1][3], ("copilot", "GitHub Copilot", True, ""))  # stale state: no note

    def test_cancel_and_bad_answers_change_nothing(self):
        good = self.answer(claude=False)[1]
        for answer in [(0, "cancel\n", ""), (1, good, "error"), (0, good + "evil=on\n", ""),
                       (0, good.replace("foundry=off\n", ""), ""), (0, "garbage", ""), (0, "", ""),
                       (0, good + "#active=true\n", ""), (1, "", "")]:
            with mock.patch.object(self.main, "_write_atomic") as writes:
                self.assertEqual(self.choose(answer), self.text, answer)
            writes.assert_not_called()

    def test_unreadable_config_shows_no_panel(self):
        for text in ("{not json", "[1]"):
            with open(self.config, "w") as f:
                f.write(text)
            self.assertEqual(self.choose(self.answer(claude=True)), text)
        self.assertEqual(self.shown, [])

    def test_second_panel_exits_at_once(self):
        lock = os.open(self.dir, os.O_RDONLY)
        try:
            fcntl.flock(lock, fcntl.LOCK_EX)  # a panel is already open
            start = time.monotonic()
            self.assertEqual(self.choose(self.answer(claude=False)), self.text)
            self.assertLess(time.monotonic() - start, 2.0)  # does not even wait LOCK_SECONDS (3 s)
        finally:
            os.close(lock)
        self.assertEqual(self.shown, [])

    def test_toggle_fails_fast_while_the_panel_is_open(self):
        attempts = []

        def toggle_meanwhile():
            with mock.patch.object(self.main, "LOCK_SECONDS", 0.2):
                try:
                    self.main.toggle(self.config, "codex", False)
                except self.main.Busy:
                    attempts.append("busy")
        self.choose(self.answer(claude=True, codex=True, copilot=True), side_effect=toggle_meanwhile)
        self.assertEqual(attempts, ["busy"])
        self.assertEqual([p["enabled"] for p in json.loads(self.read_config())["providers"]][:2], [True, True])

    def read_config(self):
        with open(self.config) as f:
            return f.read()

    def test_missing_config_file_starts_from_what_the_menu_showed(self):
        os.remove(self.config)
        example = os.path.join(self.dir, "example.json")
        with open(example, "w") as f:
            json.dump({"providers": [{"name": n, "enabled": n != "foundry"} for n in NAMES]}, f)
        with mock.patch.object(self.main, "EXAMPLE", example):
            text = self.choose(self.answer(claude=True, codex=True, gemini=False, copilot=True, foundry=False))
        self.assertEqual([p["enabled"] for p in json.loads(text)["providers"]], [True, True, False, True, False])
        self.assertEqual(stat.S_IMODE(os.stat(self.config).st_mode), 0o600)
        self.assertEqual(self.shown[0][2][2], True)  # the panel showed the example's state


class ChooseRefresh(unittest.TestCase):
    """The refresh SwiftBar runs right after Providers… Save or Cancel: it shows the values already read and reads
    only a provider that has none. The panel and the providers are fakes; temp --config and --cache only."""

    def setUp(self):
        self.main = load_main()
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.dir = os.path.join(folder.name, "settings")
        os.mkdir(self.dir)
        self.cache = os.path.join(folder.name, "cache")
        self.config = os.path.join(self.dir, "config.json")
        with open(self.config, "w") as f:
            json.dump({"providers": [{"name": n, "enabled": n in ("claude", "codex")} for n in NAMES]}, f)
        for name in ("claude", "codex", "copilot"):  # read an hour ago; Gemini was never read
            common.write_private_json(self.cache, f"{name}.json", dict(
                res(name.upper(), [common.row("5-hour", 21.0, window="5h")]), time=time.time() - 3600))
        self.reads = []

        def call(name, settings, forced):
            self.reads.append((name, settings["force"]))
            return dict(res(name.upper(), [common.row("5-hour", 63.0, window="5h")]), time=time.time())
        self.main.call = call

    def save_then_refresh(self, answer):
        """--choose with the fake panel's answer, then the --refresh SwiftBar runs after the click; its menu."""
        out = io.StringIO()
        with mock.patch.object(panel, "show", return_value=answer), contextlib.redirect_stdout(out):
            self.main.main(["--choose", "--config", self.config, "--cache", self.cache])
            self.main.main(["--refresh", "--config", self.config, "--cache", self.cache])
        return out.getvalue()

    @staticmethod
    def answer(on, gauge="on", group="gemini"):
        lines = "".join(f"{n}={'on' if n in on else 'off'}\n" for n in NAMES)
        return 0, f"{lines}gauge={gauge}\nring_gemini={group}\n", ""

    def config_data(self):
        with open(self.config) as f:
            return json.load(f)

    def test_changing_only_the_settings_reads_nothing(self):
        menu = self.save_then_refresh(self.answer({"claude", "codex"}, gauge="off", group="3p"))
        self.assertEqual(self.reads, [])
        self.assertEqual((self.config_data()["menu_bar_gauge"], self.config_data()["ring_group"]),
                         (False, {"gemini": "3p"}))
        self.assertIn("21%", menu)  # the values already read, an hour old
        self.assertNotIn("63%", menu)

    def test_switching_a_provider_off_reads_nothing_and_removes_it(self):
        menu = self.save_then_refresh(self.answer({"claude"}))
        self.assertEqual(self.reads, [])
        sections = [x.split(" | ")[0] for x in top_level(menu)]
        self.assertIn("Claude", sections)
        self.assertNotIn("Codex (GPT)", sections)  # gone at once

    def test_switching_on_a_never_read_provider_reads_only_that_one(self):
        menu = self.save_then_refresh(self.answer({"claude", "codex", "gemini"}))
        self.assertEqual(self.reads, [("gemini", False)])  # not forced; the others come from the cache
        self.assertIn("Gemini", [x.split(" | ")[0] for x in top_level(menu)])

    def test_switching_on_a_provider_with_old_values_shows_them_at_once(self):
        menu = self.save_then_refresh(self.answer({"claude", "codex", "copilot"}))
        self.assertEqual(self.reads, [])  # its last values until its next scheduled read
        self.assertIn("GitHub Copilot", [x.split(" | ")[0] for x in top_level(menu)])

    def test_cancel_or_a_failed_panel_reads_nothing(self):
        before = self.config_data()
        for answer in ((0, "cancel\n", ""), (1, "", ""), (0, "garbage", "")):
            self.reads.clear()
            self.save_then_refresh(answer)
            self.assertEqual(self.reads, [], answer)
            self.assertEqual(self.config_data(), before)

    def test_without_the_marker_a_refresh_still_reads_everything(self):
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            self.main.main(["--refresh", "--config", self.config, "--cache", self.cache])
        self.assertEqual(sorted(self.reads), [("claude", True), ("codex", True)])  # Refresh now: forced, as before


class SetPrice(unittest.TestCase):
    """--set-price and the prices writer, on temporary config files only (every call passes --config)."""

    TEXT = ('{"providers": [{"name": "claude", "enabled": true}, {"name": "foundry", "enabled": true, '
            '"resource_group": "demo-rg", "prices_usd_per_million": {"old-model": {"input": 3, "output": 15, '
            '"cache_read": 0.3, "cache_write_5m": 3.75, "note": "kept"}, "other": {"output": 1.5}}, '
            '"timeout_seconds": 60}], "debug_shapes": false}')

    def setUp(self):
        self.main = load_main()
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.dir = os.path.join(folder.name, "settings")
        os.mkdir(self.dir)
        self.cache = os.path.join(folder.name, "cache")
        self.config = os.path.join(self.dir, "config.json")
        self.write(self.TEXT)

    def write(self, text):
        with open(self.config, "w", encoding="utf-8") as f:
            f.write(text)

    def read(self):
        with open(self.config, encoding="utf-8") as f:
            return f.read()

    def prices(self):
        return json.loads(self.read())["providers"][1].get("prices_usd_per_million")

    def set_price(self, *values):
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            self.main.main(["--set-price", *values, "--config", self.config, "--cache", self.cache])
        self.assertEqual(out.getvalue(), "")  # prints nothing
        self.assertFalse([x for x in os.listdir(self.dir) if x.endswith(".tmp")])
        self.assertFalse(os.path.exists(self.cache))  # no marker, no cache file: it reads nothing
        return self.read()

    def test_new_deployment_and_merge_keep_everything_else(self):
        self.set_price("demo-model", "input=1.25", "output=10", "cache_read=0,125")
        data = json.loads(self.read())
        self.assertEqual(list(data), ["providers", "debug_shapes"])
        foundry_entry = data["providers"][1]
        self.assertEqual(list(foundry_entry), ["name", "enabled", "resource_group", "prices_usd_per_million",
                                               "timeout_seconds"])
        self.assertEqual(foundry_entry["prices_usd_per_million"], {
            "old-model": {"input": 3, "output": 15, "cache_read": 0.3, "cache_write_5m": 3.75, "note": "kept"},
            "other": {"output": 1.5}, "demo-model": {"input": 1.25, "output": 10, "cache_read": 0.125}})
        self.set_price("old-model", "output=12.5", "cache_write_1h=6")
        self.assertEqual(list(self.prices()), ["old-model", "other", "demo-model"])  # order kept
        self.assertEqual(list(self.prices()["old-model"].items()),
                         [("input", 3), ("output", 12.5), ("cache_read", 0.3), ("cache_write_5m", 3.75),
                          ("note", "kept"), ("cache_write_1h", 6)])  # the cache-write and unknown keys survive
        lines = self.read().splitlines()
        self.assertEqual(lines[:2], ["{", '  "providers": ['])  # still the one-provider-per-line format
        self.assertTrue(lines[3].startswith('    {"name": "foundry", "enabled": true,'))

    def test_empty_price_removes_a_field_and_an_empty_entry(self):
        self.set_price("other", "output=")
        self.assertNotIn("other", self.prices())
        self.set_price("old-model", "input=", "cache_write_5m=")
        self.assertEqual(self.prices()["old-model"], {"output": 15, "cache_read": 0.3, "note": "kept"})
        self.write(self.TEXT)
        with mock.patch.object(self.main, "_write_atomic") as writes:
            self.set_price("old-model", "input=3", "output=15.0")  # same values: nothing to write
            self.set_price("never-priced", "input=")
        writes.assert_not_called()

    def test_refusals_write_nothing(self):
        for values in (["demo-model"], ["@~/x", "input=1"], ["-x", "input=1"], ["a b", "input=1"],
                       ["demo-model", "input"], ["demo-model", "price=1"], ["demo-model", "Input=1"],
                       ["demo-model", "input=1", "input=2"], ["demo-model", "input=nan"],
                       ["demo-model", "input=inf"], ["demo-model", "input=-1"], ["demo-model", "input=1e3"],
                       ["demo-model", "input=10001"], ["demo-model", "input=1_0"], ["demo-model", "output=１"]):
            with self.assertRaises(self.main.ArgumentError, msg=values):
                self.set_price(*values)
            self.assertEqual(self.read(), self.TEXT, values)

    def test_nothing_is_written_without_a_place_for_prices(self):
        for text in ("{not json", "[1]", '{"providers": [{"name": "claude", "enabled": true}]}',
                     '{"providers": [{"name": "foundry", "prices_usd_per_million": [1, 2]}]}',
                     '{"providers": [{"name": "foundry", "prices_usd_per_million": {"demo-model": "cheap"}}]}'):
            self.write(text)
            self.assertEqual(self.set_price("demo-model", "input=1"), text)
        self.write('{"providers": [{"name": "foundry", "enabled": false, "prices_usd_per_million": null}]}')
        self.set_price("demo-model", "output=2")
        self.assertEqual(self.prices_of_first(), {"demo-model": {"output": 2}})
        self.write('{"providers": [{"name": "foundry", "enabled": false}]}')
        self.set_price("demo-model", "output=2")
        self.assertEqual(self.prices_of_first(), {"demo-model": {"output": 2}})

    def prices_of_first(self):
        return json.loads(self.read())["providers"][0]["prices_usd_per_million"]

    def test_busy_lock_fails_fast(self):
        lock = os.open(self.dir, os.O_RDONLY)
        try:
            fcntl.flock(lock, fcntl.LOCK_EX)  # a window is open
            with mock.patch.object(self.main, "LOCK_SECONDS", 0.2), self.assertRaises(self.main.Busy):
                self.set_price("demo-model", "input=1")
        finally:
            os.close(lock)
        self.assertEqual(self.read(), self.TEXT)


class ChoosePrices(unittest.TestCase):
    """--prices with the window replaced by a fake: no window is opened. Always a temp --config and --cache."""

    TEXT = ('{"providers": [{"name": "claude", "enabled": true}, {"name": "foundry", "enabled": true, '
            '"prices_usd_per_million": {"priced": {"input": 2, "output": 8, "cache_read": 0.2, "x": 1}, '
            '"half": {"output": 4}}}], "debug_shapes": false}')
    USED = {"priced": ["InputTokens", "OutputTokens", "cacheReadInputTokens"], "half": ["InputTokens", "OutputTokens"],
            "Zeta-new": ["InputTokens", "OutputTokens"], "alpha-new": ["OutputTokens"]}

    def setUp(self):
        self.main = load_main()
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.dir = os.path.join(folder.name, "settings")
        os.mkdir(self.dir)
        self.cache = os.path.join(folder.name, "cache")
        self.config = os.path.join(self.dir, "config.json")
        self.marker = os.path.join(self.cache, self.main.KEEP_FILE)
        with open(self.config, "w") as f:
            f.write(self.TEXT)
        foundry.save_deployments(self.cache, self.USED)
        self.shown = []

    def choose(self, *answers, side_effect=None):
        """Runs --prices; the fake window records (rows, message) and gives the answers in turn (code, stdout)."""
        queue = list(answers) or [(0, "cancel\n")]

        def fake(rows, message, mode="panel", timeout=None):
            self.shown.append((rows, message))
            if side_effect:
                side_effect()
            code, out = queue.pop(0) if queue else (0, "cancel\n")
            return code, out, ""
        out = io.StringIO()
        with mock.patch.object(panel, "show_prices", side_effect=fake), contextlib.redirect_stdout(out):
            self.main.main(["--prices", "--config", self.config, "--cache", self.cache])
        self.assertEqual(out.getvalue(), "")  # prints nothing
        self.assertFalse([x for x in os.listdir(self.dir) if x.endswith(".tmp")])
        with open(self.config) as f:
            return f.read()

    @staticmethod
    def typed(*rows):
        return 0, json.dumps([list(r) for r in rows]) + "\n"

    def marker_data(self):
        with open(self.marker, encoding="utf-8") as f:
            return json.load(f)

    def test_rows_unpriced_first_with_notes_and_current_prices(self):
        self.choose()
        rows, message = self.shown[0]
        self.assertEqual(rows, [("alpha-new", "no price", ["", "", "", "", ""]),
                                ("half", "missing Input", ["", "4", "", "", ""]),
                                ("Zeta-new", "no price", ["", "", "", "", ""]),
                                ("priced", "", ["2", "8", "0.2", "", ""])])
        self.assertEqual(message, self.main.PRICES_MESSAGE)
        self.assertTrue(message.startswith("Only models without an Azure cost estimate are listed."), message)
        self.assertIn("Azure reports cache tokens only for Claude models", message)
        rows, _ = self.main.price_rows({"odd": ["OutputTokens"]}, {"odd": "cheap"})
        self.assertEqual(rows, [("odd", "not an object in config.json", ["", "", "", "", ""])])  # Save skips it
        self.assertIn('Models marked "old usage only" have no tokens this week or month', message)

    def test_models_that_change_no_shown_row_come_last(self):
        # Only "half" and "priced" have tokens this week or month; the file says so.
        foundry.save_deployments(self.cache, self.USED, {"half": ["OutputTokens"], "priced": ["OutputTokens"]})
        self.choose()
        self.assertEqual(self.shown[0][0], [("priced", "", ["2", "8", "0.2", "", ""]),
                                            ("alpha-new", "no price · old usage only", ["", "", "", "", ""]),
                                            ("half", "missing Input · old usage only", ["", "4", "", "", ""]),
                                            ("Zeta-new", "no price · old usage only", ["", "", "", "", ""])])
        # "half" used Input this month: then it changes a shown row and comes first.
        foundry.save_deployments(self.cache, self.USED, {"half": ["InputTokens"]})
        self.choose()
        self.assertEqual(self.shown[1][0][0], ("half", "missing Input", ["", "4", "", "", ""]))
        self.assertEqual(self.shown[1][0][1], ("priced", "", ["2", "8", "0.2", "", ""]))

    def test_save_writes_only_changed_fields_in_one_write(self):
        answer = self.typed(["", "5", "", "", ""], [" 1,5 ", "4", "", "", ""], ["", "", "", "", ""],
                            ["2", "", "0.2", "", ""])  # priced: output cleared
        with mock.patch.object(self.main, "_write_atomic", wraps=self.main._write_atomic) as writes:
            text = self.choose(answer)
        self.assertEqual(writes.call_count, 1)
        prices = json.loads(text)["providers"][1]["prices_usd_per_million"]
        self.assertEqual(prices, {"priced": {"input": 2, "cache_read": 0.2, "x": 1},
                                  "half": {"output": 4, "input": 1.5}, "alpha-new": {"output": 5}})
        self.assertEqual(self.marker_data()["read"], ["foundry"])  # the click's refresh re-reads Foundry only
        self.assertEqual(len(self.shown), 1)

    def test_unchanged_fields_keep_values_the_window_cannot_show(self):
        with open(self.config, "w") as f:
            f.write('{"providers": [{"name": "foundry", "enabled": true, "prices_usd_per_million": '
                    '{"priced": {"input": 1e-7, "output": "eight", "cache_read": 20000}}}]}')
        self.choose()
        rows = self.shown[0][0]
        self.assertIn(("priced", "missing Output, Cache read", ["0", "", "", "", ""]), rows)  # 1e-7 shows as 0
        answer = self.typed(*[["0", "", "", "", "1"] if r[0] == "priced" else r[2] for r in rows])
        text = self.choose(answer)
        self.assertEqual(json.loads(text)["providers"][0]["prices_usd_per_million"]["priced"],
                         {"input": 1e-7, "output": "eight", "cache_read": 20000, "cache_write_1h": 1})

    def test_invalid_text_shows_the_window_again(self):
        rest = (["", "4", "", "", ""], ["", "", "", "", ""], ["2", "8", "0.2", "", ""])  # as shown
        bad = self.typed(["abc", "5", "", "", ""], *rest)
        fixed = self.typed(["1", "5", "", "", ""], *rest)
        text = self.choose(bad, fixed)
        self.assertEqual(len(self.shown), 2)
        rows, message = self.shown[1]
        self.assertEqual(rows[0], ("alpha-new", "no price", ["abc", "5", "", "", ""]))  # what was typed
        self.assertEqual(message, "Not a price: alpha-new Input. Type a number such as 2.5 or 0.075, or leave the "
                                  "field empty.")
        self.assertEqual(json.loads(text)["providers"][1]["prices_usd_per_million"]["alpha-new"],
                         {"input": 1, "output": 5})
        self.shown.clear()
        with mock.patch.object(self.main, "_write_atomic") as writes:
            self.assertEqual(self.choose(*[bad] * 6), text)
        writes.assert_not_called()
        self.assertEqual(len(self.shown), 5)  # then it gives up without a change

    def test_cancel_and_bad_answers_change_nothing(self):
        good = self.typed(["1", "", "", "", ""], ["", "4", "", "", ""], ["", "", "", "", ""], ["2", "8", "0.2", "", ""])
        for answer in [(0, "cancel\n"), (1, good[1]), (0, good[1] + "#active=true\n"), (0, "garbage"), (0, ""),
                       (0, json.dumps([["1", "", "", "", ""]]))]:
            with mock.patch.object(self.main, "_write_atomic") as writes:
                self.assertEqual(self.choose(answer), self.TEXT, answer)
            writes.assert_not_called()
            self.assertNotIn("read", self.marker_data())  # nothing changed: the refresh keeps every value
        with mock.patch.object(self.main, "_write_atomic") as writes:
            self.choose(self.typed(*[r[2] for r in self.shown[0][0]]))  # Save without a change
        writes.assert_not_called()

    def test_no_window_without_a_readable_config_or_a_foundry_entry(self):
        for text in ("{not json", "[1]", '{"providers": [{"name": "claude", "enabled": true}]}'):
            with open(self.config, "w") as f:
                f.write(text)
            self.assertEqual(self.choose(self.typed(["1", "", "", "", ""])), text)
        self.assertEqual(self.shown, [])

    def test_no_deployments_yet_and_too_many(self):
        os.remove(os.path.join(self.cache, foundry.DEPLOYMENTS_FILE))
        self.assertEqual(self.choose(), self.TEXT)
        self.assertEqual(self.shown[0][0], [])
        self.assertEqual(self.shown[0][1], "No model needs a price: Azure estimates the cost of every model with "
                                           "tokens, or none has tokens yet.")
        foundry.save_deployments(self.cache, {f"model-{i:02d}": ["OutputTokens"] for i in range(20)})
        self.choose()
        rows, message = self.shown[1]
        self.assertEqual(len(rows), self.main.MAX_PRICE_ROWS)
        self.assertTrue(message.endswith("Showing 15 of 20: set the others with --set-price."))

    def test_second_window_exits_at_once_and_toggle_fails_fast_meanwhile(self):
        lock = os.open(self.dir, os.O_RDONLY)
        try:
            fcntl.flock(lock, fcntl.LOCK_EX)  # a window is already open
            start = time.monotonic()
            self.assertEqual(self.choose(self.typed(["1", "", "", "", ""])), self.TEXT)
            self.assertLess(time.monotonic() - start, 2.0)
        finally:
            os.close(lock)
        self.assertEqual(self.shown, [])
        attempts = []

        def toggle_meanwhile():
            with mock.patch.object(self.main, "LOCK_SECONDS", 0.2):
                try:
                    self.main.toggle(self.config, "claude", False)
                except self.main.Busy:
                    attempts.append("busy")
        self.choose(side_effect=toggle_meanwhile)
        self.assertEqual(attempts, ["busy"])


class PricesRefresh(unittest.TestCase):
    """After a price change, the click's refresh re-reads Foundry (unforced) and keeps every other provider."""

    def setUp(self):
        self.main = load_main()
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.cache = os.path.join(folder.name, "cache")
        self.config = os.path.join(folder.name, "config.json")
        with open(self.config, "w") as f:
            json.dump({"providers": [{"name": "claude", "enabled": True}, {"name": "foundry", "enabled": True}]}, f)
        self.calls = []

        def fake(name, settings, forced):
            self.calls.append((name, settings["force"]))
            return {"title": name.upper(), "status": "ok", "details": [], "note": None, "time": time.time(),
                    "rows": [row("Today", value="≈$9.00")]}
        self.main.call = fake
        self.write_caches()

    def write_caches(self):
        """Older than the 60 s refresh floor, younger than refresh_minutes."""
        for name in ("claude", "foundry"):
            common.write_private_json(self.cache, f"{name}.json", {
                "title": name.upper(), "status": "ok", "details": [], "note": None, "time": time.time() - 120,
                "rows": [row("Today", value="≥$1.00")]})

    def refresh(self):
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            self.main.main(["--refresh", "--config", self.config, "--cache", self.cache])
        return out.getvalue()

    def test_only_foundry_is_read_again(self):
        self.main.mark_keep_values(self.cache, ("foundry",))
        text = self.refresh()
        self.assertEqual(self.calls, [("foundry", False)])  # not a forced refresh: its invoice history is kept
        self.assertIn("≈$9.00", text)
        self.assertIn("≥$1.00", text)  # Claude: the value already read
        self.assertFalse(os.path.exists(os.path.join(self.cache, self.main.KEEP_FILE)))

    def test_a_bad_read_list_means_a_forced_refresh(self):
        for read in ("foundry", ["evil"], [5], ["foundry"] * 6, None, {"foundry": 1}):
            self.calls.clear()
            self.write_caches()
            common.write_private_json(self.cache, self.main.KEEP_FILE, {"time": time.time(), "read": read})
            self.refresh()
            self.assertEqual(sorted(self.calls), [("claude", True), ("foundry", True)], read)


@unittest.skipUnless("--gui" in sys.argv, "draws with osascript: run with --gui")
class RingOnScreen(unittest.TestCase):
    """Opt-in (python3 -I tests/test_ai_limits.py --gui): the real drawing script draws a five-ring strip; no window
    opens and no provider is read (made-up values)."""

    def test_real_drawing(self):
        specs = ring.specs(ring_results(), ring.groups(None), NOW)
        specs.append(dict(specs[0], key="copilot", right=None, left=None, single=True))
        specs[1] = dict(specs[1], stale=True)  # faded arcs and mark
        values = ring.inputs((True, 94.0), specs)
        with mock.patch.object(ring, "run", common.run):  # the suite-wide guard is lifted here only
            start = time.monotonic()
            pair = ring.draw(values)
            seconds = time.monotonic() - start
        self.assertIsNotNone(pair)
        self.assertLess(seconds, ring.TIMEOUT)
        import base64
        import struct
        for image in pair:
            data = base64.b64decode(image)
            self.assertGreater(ring.check_png(data), 5 * 2 * 18)  # five rings at 2x, plus the gauge
            at = data.find(b"pHYs")
            self.assertGreater(at, 0)
            self.assertEqual(struct.unpack(">IIB", data[at + 4:at + 13]), (5669, 5669, 1))  # 144 dpi: Retina size


@unittest.skipUnless("--gui" in sys.argv, "opens a window: run with --gui")
class PanelOnScreen(unittest.TestCase):
    """Opt-in (python3 -I tests/test_ai_limits.py --gui): the real windows, which close themselves after a second."""

    ROWS = [(n, render.HEADERS[n], n in ("claude", "gemini", "copilot"), render.NOT_SET_UP if n == "copilot" else "")
            for n in NAMES]
    PRICE_ROWS = [("demo-model", "no price", ["", "", "", "", ""]),
                  ("other-model", "", ["1.25", "10", "0.125", "", ""])]

    def setUp(self):
        real = mock.patch.object(panel, "run", common.run)  # the suite-wide window guard is lifted here only
        real.start()
        self.addCleanup(real.stop)

    def test_prices_window_save_and_cancel(self):
        start = time.monotonic()
        code, out, err = panel.show_prices(self.PRICE_ROWS, "Demo message", "selftest-save", timeout=30)
        self.assertLess(time.monotonic() - start, 10)
        self.assertEqual((code, err), (0, ""))
        lines = out.splitlines()
        self.assertEqual([x for x in lines if x.startswith("#")],  # #edit: the hidden Edit menu for Cmd+V etc.
                         ["#active=true", "#key=true", "#visible=true", "#edit=5"])
        typed = panel.parse_prices(0, "\n".join(x for x in lines if not x.startswith("#")), 2)
        # the self-test types "1,5" into the first field and clicks Save; the other fields come back as shown
        self.assertEqual(typed, [["1,5", "", "", "", ""], ["1.25", "10", "0.125", "", ""]])
        code, out, err = panel.show_prices(self.PRICE_ROWS, "Demo message", "selftest-cancel", timeout=30)
        self.assertEqual((code, err, out.splitlines()[0]), (0, "", "cancel"))
        code, out, err = panel.show_prices([], "No rows", "selftest-save", timeout=30)
        self.assertEqual((code, err, out.splitlines()[0]), (0, "", "cancel"))  # only an OK button: no change

    def test_self_test_save_and_cancel(self):
        for _ in range(2):
            start = time.monotonic()
            code, out, err = panel.show(self.ROWS, "selftest-save", timeout=30)
            self.assertLess(time.monotonic() - start, 10)
            self.assertEqual((code, err), (0, ""))
            lines = out.splitlines()
            self.assertEqual([x for x in lines if x.startswith("#")], ["#active=true", "#key=true", "#visible=true"])
            states = panel.parse(0, "\n".join(x for x in lines if not x.startswith("#")), NAMES)
            # the self-test clicks the first checkbox (Claude: on -> off) and then Save
            self.assertEqual(states, {"providers": {"claude": False, "codex": False, "gemini": True, "copilot": True,
                                                    "foundry": False},
                                      "gauge": True, "groups": {"gemini": "gemini"}})  # the settings unchanged
            code, out, err = panel.show(self.ROWS, "selftest-cancel", timeout=30)
            self.assertEqual((code, err), (0, ""))
            self.assertEqual(out.splitlines()[0], "cancel")
            self.assertIsNone(panel.parse(code, out, NAMES))

    def test_choose_with_the_real_panel(self):
        real_show = panel.show

        def self_saving(rows, mode="panel", timeout=panel.TIMEOUT, gauge=True, groups=None):
            code, out, err = real_show(rows, "selftest-save", 30, gauge, groups)
            return code, "".join(x + "\n" for x in out.splitlines() if not x.startswith("#")), err
        with tempfile.TemporaryDirectory() as d:
            config = os.path.join(d, "config.json")
            with open(config, "w") as f:
                json.dump({"providers": [{"name": n, "enabled": True} for n in NAMES]}, f)
            main = load_main()
            with mock.patch.object(panel, "show", self_saving), contextlib.redirect_stdout(io.StringIO()):
                main.main(["--choose", "--config", config, "--cache", os.path.join(d, "cache")])
            with open(config) as f:
                enabled = [p["enabled"] for p in json.load(f)["providers"]]
        self.assertEqual(enabled, [False, True, True, True, True])  # Claude unticked by the self-test


# ---- the real plugin --------------------------------------------------------------------------------------

class Plugin(unittest.TestCase):
    """Runs the real launcher offline: every enabled provider is skipped or forced to fail."""

    def run_plugin(self, args, cache, enabled=(), config_text=None, env=None, config=None):
        """run_launcher with a temporary config unless `config` names an existing one."""
        with tempfile.TemporaryDirectory() as d:
            if config is None:
                config = os.path.join(d, "config.json")
                with open(config, "w") as f:
                    f.write(config_text if config_text is not None else
                            json.dumps({"providers": [{"name": n, "enabled": n in enabled} for n in NAMES]}))
            return run_launcher(args, config=config, cache=cache, env=env)

    def test_everything_skipped(self):
        with tempfile.TemporaryDirectory() as d:
            p = self.run_plugin(["--skip", "claude,codex,gemini,copilot"], d,
                                enabled=("claude", "codex", "gemini", "copilot"))
        self.assertEqual((p.returncode, p.stderr), (0, ""))
        self.assertTrue(p.stdout.startswith("–"))
        self.assertIn("No supported AI tool found", p.stdout)
        self.assertFalse(any("Foundry" in x for x in top_level(p.stdout)))  # disabled providers have no section

    def test_failed_provider_shows_cached_values(self):
        with tempfile.TemporaryDirectory() as d:
            with open(os.path.join(d, "copilot.json"), "w") as f:
                json.dump({"title": "GITHUB COPILOT", "status": "ok", "details": [], "note": None,
                           "time": time.time() - 3600,
                           "rows": [row("AI credits", 37.0, resets=time.time() + 86400 * 5)]}, f)
            out = self.run_plugin(["--fail", "copilot"], d, enabled=("copilot",)).stdout
        self.assertIn("Couldn't read · last read", out)
        self.assertIn("37%", out)

    def test_failed_provider_without_cache(self):
        with tempfile.TemporaryDirectory() as d:
            out = self.run_plugin(["--fail", "copilot"], d, enabled=("copilot",)).stdout
        self.assertIn("Couldn't read", out)

    def test_bad_arguments_and_broken_config_still_give_a_menu(self):
        with tempfile.TemporaryDirectory() as d:
            bogus = self.run_plugin(["--bogus", "--skip", ALL, "-x"], d)
            broken = self.run_plugin(["--skip", ALL], d, config_text="{not json")
            missing_value = self.run_plugin(["--skip", ALL, "--config"], d)
            debug = self.run_plugin(["--skip", ALL, "--debug", "--cache"], d)
        for p in (bogus, broken, missing_value, debug):
            self.assertEqual(p.returncode, 0)
            self.assertGreater(len(p.stdout.splitlines()), 2)
        self.assertIn("All providers are off", bogus.stdout)  # its config turns every provider off
        self.assertIn("No supported AI tool found", broken.stdout)
        self.assertIn("config.json could not be read: using defaults", broken.stdout)
        self.assertIn("AI Limits Bar could not run", missing_value.stdout)
        self.assertIn("plugin/ai-limits.5m.sh --debug", missing_value.stdout)
        self.assertEqual(missing_value.stderr, "")  # nothing extra without --debug
        self.assertIn("Traceback", debug.stderr)
        self.assertIn("AI Limits Bar could not run", debug.stdout)

    def test_main_with_this_interpreter_and_empty_environment(self):
        main_py = os.path.join(ROOT, "ai_limits", "main.py")
        with tempfile.TemporaryDirectory() as d:
            config, cache = os.path.join(d, "config.json"), os.path.join(d, "cache")
            command = (sys.executable, "-B", "-I", main_py)
            ok = run_launcher([], config=config, cache=cache, env={}, command=command)
            bad = run_launcher(["--debug", "--config"], config=config, cache=cache, env={}, command=command)
        self.assertEqual((ok.returncode, ok.stderr), (0, ""))
        self.assertIn("No supported AI tool found", ok.stdout)
        self.assertEqual(bad.returncode, 0)
        self.assertIn("AI Limits Bar could not run", bad.stdout)
        self.assertIn("Traceback", bad.stderr)

    def test_toggle_end_to_end(self):
        with tempfile.TemporaryDirectory() as d:
            config, cache = os.path.join(d, "config.json"), os.path.join(d, "cache")
            with open(config, "w") as f:
                json.dump({"providers": [{"name": n, "enabled": True} for n in NAMES]}, f)
            others = ",".join(n for n in NAMES if n != "gemini")
            toggled = self.run_plugin(["--toggle", "gemini"], cache, config=config)
            with open(config) as f:
                after = json.load(f)
            # --fail gemini: if the toggle had not worked, Gemini would show a failure note, not be read for real
            off = self.run_plugin(["--skip", others, "--fail", "gemini"], cache, config=config)
            self.run_plugin(["--toggle", "gemini"], cache, config=config)
            on = self.run_plugin(["--skip", others, "--fail", "gemini"], cache, config=config)
            cache_files = os.listdir(cache) if os.path.isdir(cache) else []
        self.assertEqual((toggled.returncode, toggled.stdout, toggled.stderr), (0, "", ""))
        self.assertEqual([p["enabled"] for p in after["providers"]], [n != "gemini" for n in NAMES])
        self.assertEqual(off.returncode, 0)
        self.assertFalse(any(x.startswith("Gemini") for x in top_level(off.stdout)))
        self.assertNotIn("Couldn't read", off.stdout)
        self.assertNotIn("Gemini", off.stdout)
        self.assertEqual(swiftbar_params(providers_line(off.stdout))["param3"], config)  # the panel edits this file
        self.assertIn("No supported AI tool found", off.stdout)  # the others are on, only skipped
        self.assertTrue(any(x.startswith("Gemini") for x in top_level(on.stdout)))
        self.assertIn("Couldn't read", on.stdout)
        self.assertEqual(cache_files, ["providers-state.json"])  # no provider cache: nothing was read

    def test_toggle_always_exits_0(self):
        """SwiftBar refreshes the menu after a click only if the command exits 0."""
        with tempfile.TemporaryDirectory() as d:
            folder = os.path.join(d, "settings")
            os.mkdir(folder)
            config, cache = os.path.join(folder, "config.json"), os.path.join(d, "cache")
            cases = {"evil name": (["--toggle", "evil"], '{"providers": []}'),
                     "invalid JSON": (["--toggle", "gemini"], "{not json"),
                     "missing value": (["--toggle"], '{"providers": []}')}
            if not IS_ROOT:
                cases["read-only folder"] = (["--toggle", "gemini"], '{"providers": []}')
            results = {}
            for label, (args, text) in cases.items():
                with open(config, "w") as f:
                    f.write(text)
                if label == "read-only folder":
                    os.chmod(folder, 0o500)  # the toggle fails: it can't write its temp file
                try:
                    results[label] = self.run_plugin(args, cache, config=config)
                finally:
                    os.chmod(folder, 0o700)
                with open(config) as f:
                    self.assertEqual(f.read(), text, label)  # nothing changed
        for label, p in results.items():
            self.assertEqual(p.returncode, 0, label)
        self.assertEqual(results["evil name"].stdout + results["invalid JSON"].stdout, "")
        if not IS_ROOT:
            self.assertIn("AI Limits Bar could not run", results["read-only folder"].stdout)

    def test_symlinked_launcher_finds_the_repository(self):
        """README install option: the single launcher file linked into another plugin folder."""
        with tempfile.TemporaryDirectory() as d:
            link = os.path.join(d, "plugins", "ai-limits.5m.sh")
            os.mkdir(os.path.dirname(link))
            os.symlink(PLUGIN, link)
            config, cache = os.path.join(d, "config.json"), os.path.join(d, "cache")
            with open(config, "w") as f:
                json.dump({"providers": [{"name": n, "enabled": True} for n in NAMES]}, f)
            menu = run_launcher([], config=config, cache=cache, command=(link,))
            toggled = run_launcher(["--toggle", "gemini"], config=config, cache=cache, command=(link,))
            with open(config) as f:
                after = json.load(f)
            linked_folder = sorted(os.listdir(os.path.dirname(link)))
        self.assertEqual((menu.returncode, menu.stderr), (0, ""))
        self.assertIn("No supported AI tool found", menu.stdout)
        self.assertEqual(swiftbar_params(providers_line(menu.stdout))["bash"], os.path.realpath(PLUGIN))
        self.assertEqual((toggled.returncode, toggled.stdout, toggled.stderr), (0, "", ""))
        self.assertEqual([p["enabled"] for p in after["providers"]], [n != "gemini" for n in NAMES])
        self.assertEqual(linked_folder, ["ai-limits.5m.sh"])

    def test_show_end_to_end(self):
        with tempfile.TemporaryDirectory() as d:
            config, cache = os.path.join(d, "config.json"), os.path.join(d, "cache")
            with open(config, "w") as f:
                json.dump({"providers": [{"name": n, "enabled": True} for n in NAMES]}, f)
            pinned = self.run_plugin(["--show", "claude:5-hour"], cache, config=config)
            with open(config) as f:
                after = json.load(f)
            menu = self.run_plugin(["--skip", ALL], cache, config=config)
            with open(config, "rb") as f:
                before_refusal = f.read()
            refused = self.run_plugin(["--show", "claude:a|b"], cache, config=config)
            with open(config, "rb") as f:
                after_refusal = f.read()
        self.assertEqual((pinned.returncode, pinned.stdout, pinned.stderr), (0, "", ""))
        self.assertEqual(after["menu_bar"], {"provider": "claude", "limit": "5-hour"})
        lines = menu_lines(menu.stdout)
        self.assertTrue(lines[0].startswith("– | "))  # nothing was read: the pinned limit is not available
        self.assertEqual(swiftbar_params(lines[0])["tooltip"], "Claude 5-hour not available")
        self.assertIn("--Claude · 5-hour (not available) | checked=true", lines)
        self.assertEqual(refused.returncode, 0)
        self.assertIn("AI Limits Bar could not run", refused.stdout)
        self.assertEqual(after_refusal, before_refusal)

    def test_set_price_end_to_end(self):
        with tempfile.TemporaryDirectory() as d:
            config, cache = os.path.join(d, "config.json"), os.path.join(d, "cache")
            with open(config, "w") as f:
                json.dump({"providers": [{"name": n, "enabled": True} for n in NAMES]}, f)
            priced = self.run_plugin(["--set-price", "demo-model", "input=1,25", "output=10"], cache, config=config)
            with open(config) as f:
                after = json.load(f)
            with open(config, "rb") as f:
                before_refusal = f.read()
            refused = [self.run_plugin(["--set-price", *values], cache, config=config)
                       for values in (["demo-model", "input=nan"], ["@x", "input=1"], ["demo-model"])]
            with open(config, "rb") as f:
                after_refusal = f.read()
            cache_files = os.listdir(cache) if os.path.isdir(cache) else []
        self.assertEqual((priced.returncode, priced.stdout, priced.stderr), (0, "", ""))
        self.assertEqual(after["providers"][-1]["prices_usd_per_million"],
                         {"demo-model": {"input": 1.25, "output": 10}})
        for p in refused:
            self.assertEqual(p.returncode, 0)
            self.assertIn("AI Limits Bar could not run", p.stdout)
        self.assertEqual(after_refusal, before_refusal)
        self.assertEqual(cache_files, [])  # nothing was read

    def test_show_then_the_click_refresh_through_the_launcher(self):
        with tempfile.TemporaryDirectory() as d:
            config, cache = os.path.join(d, "config.json"), os.path.join(d, "cache")
            marker = os.path.join(cache, "keep-values.json")
            with open(config, "w") as f:
                json.dump({"providers": [{"name": n, "enabled": True} for n in NAMES]}, f)
            shown = self.run_plugin(["--show", "claude:5-hour"], cache, config=config)
            written = os.path.exists(marker)
            plain = self.run_plugin([], cache, config=config)  # a scheduled run: the marker stays
            kept = os.path.exists(marker)
            click_env = dict(os.environ, SWIFTBAR_PLUGIN_REFRESH_REASON="MenuAction")
            clicked = self.run_plugin([], cache, config=config, env=click_env)  # the launcher adds --refresh
            consumed = not os.path.exists(marker)
        self.assertEqual((shown.returncode, shown.stdout, shown.stderr), (0, "", ""))
        self.assertTrue(written and kept and consumed, (written, kept, consumed))
        for p in (plain, clicked):
            self.assertEqual((p.returncode, p.stderr), (0, ""))
            self.assertIn("--Claude · 5-hour (not available) | checked=true", menu_lines(p.stdout))

    def test_hostile_environment_is_ignored(self):
        with tempfile.TemporaryDirectory() as d:
            marker = os.path.join(d, "marker")
            touch = f"/usr/bin/touch {marker}"
            fake_bin, zdot, home, pylib = (os.path.join(d, x) for x in ("bin", "zdot", "home", "pylib"))
            for folder in (fake_bin, zdot, home, pylib):
                os.mkdir(folder)
            for name in ("env", "dirname", "python3", "zsh", "sh", "bash", "cd"):
                with open(os.path.join(fake_bin, name), "w") as f:
                    f.write(f"#!/bin/sh\n{touch}\n")
                os.chmod(os.path.join(fake_bin, name), 0o755)
            for folder in (zdot, home):
                for name in (".zshenv", ".zshrc", ".zprofile", ".zlogin"):
                    with open(os.path.join(folder, name), "w") as f:
                        f.write(f"{touch}\n")
            with open(os.path.join(pylib, "sitecustomize.py"), "w") as f:
                f.write(f"import os\nos.system({touch!r})\n")
            hostile = {
                "BASH_FUNC_cd%%": f"() {{ {touch}; }}", "BASH_FUNC_dirname%%": f"() {{ {touch}; }}",
                "SHELLOPTS": "xtrace", "PS4": f"$({touch})", "ZDOTDIR": zdot, "PATH": fake_bin, "HOME": home,
                "ENV": os.path.join(zdot, ".zshenv"), "BASH_ENV": os.path.join(zdot, ".zshenv"),
                "PYTHONPATH": pylib, "PYTHONSTARTUP": os.path.join(pylib, "sitecustomize.py"),
                "http_proxy": "http://127.0.0.1:9", "https_proxy": "http://127.0.0.1:9",
                "AI_LIMITS_CONFIG": 'x" bash=/bin/sh param1=-c x="', "AI_LIMITS_TOGGLE": "gemini",
                "TOGGLE": "gemini", "param1": "--choose", "param2": "gemini", "AI_LIMITS_CHOOSE": "1",
                "SWIFTBAR_PLUGIN_REFRESH_REASON": "MenuAction",
            }
            config = os.path.join(d, "config.json")
            with open(config, "w") as f:
                json.dump({"providers": [{"name": n, "enabled": True} for n in NAMES]}, f)
            with open(config, "rb") as f:
                before = f.read()
            p = self.run_plugin(["--skip", ALL], os.path.join(d, "cache"), env=hostile, config=config)
            touched = os.path.exists(marker)
            with open(config, "rb") as f:
                after = f.read()
        self.assertFalse(touched)
        self.assertEqual(after, before)  # the environment never toggles anything
        self.assertEqual((p.returncode, p.stderr), (0, ""))
        self.assertIn("No supported AI tool found", p.stdout)
        lines = menu_lines(p.stdout)
        self.assertFalse(any("bash=/bin/sh" in x for x in lines))
        commands = {swiftbar_params(x)["bash"] for x in lines if "bash" in swiftbar_params(x)}
        self.assertEqual(commands, {"/usr/bin/open", os.path.realpath(PLUGIN)})

    def test_plugin_folder_holds_only_the_launcher(self):
        names = os.listdir(os.path.join(ROOT, "plugin"))
        self.assertNotIn("__pycache__", names)
        self.assertEqual([x for x in names if not x.startswith(".")], ["ai-limits.5m.sh"])  # .DS_Store is fine


if __name__ == "__main__":
    if "--gui" in sys.argv:
        sys.argv.remove("--gui")
    unittest.main()
