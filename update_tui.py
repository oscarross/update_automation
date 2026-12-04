#!/usr/bin/env python3
"""Terminal UI for managing system updates (macOS, App Store, Homebrew, RubyGems).

Pure standard library (curses) - no dependencies.

Keys:
  ↑/↓ j/k   move          space  toggle group     a / n  select all / none
  Enter / r run selected  c      list outdated    x      stop running update
  PgUp/PgDn scroll log    q      quit
  J         edit justification (before running; configurable with --justification-key)
"""
import argparse
import curses
import os
import queue
import re
import shutil
import subprocess
import sys
import threading
import time
from dataclasses import dataclass, field

SUDO = [] if os.geteuid() == 0 else ["sudo"]
SPINNER = "⠋⠙⠹⠸⠼⠴⠦⠧⠇⠏"
# Harmless warnings printed by every gem command when two copies of a default gem
# (e.g. rdoc bundled with Homebrew Ruby and a newer one from `gem update`) are loaded.
GEM_NOISE = re.compile(r"/gems/.*: warning: (already initialized constant|previous definition of) ")
ANSI_ESCAPE = re.compile(r"\x1b\[[0-?]*[ -/]*[@-~]")


@dataclass
class Step:
    label: str
    cmd: list  # cmd[0] decides availability; run instead of cmd when `run` is set
    sudo: bool = False
    soft: bool = False  # failure is a warning: the group continues with the next step
    run: object = None  # callable(runner) -> exit code
    skip: object = None  # callable(runner) -> (reason, is_warning) to skip, or None

    @property
    def available(self):
        return shutil.which(self.cmd[0]) is not None


@dataclass
class Group:
    name: str
    desc: str
    steps: list
    outdated: list  # commands that list outdated items
    selected: bool = False
    status: str = "idle"  # idle | running | ok | warn | failed | skipped | missing
    seconds: float = 0.0
    current: int = -1  # index of running step
    done: int = 0  # steps finished in the current run

    @property
    def runnable(self):
        return [s for s in self.steps if s.available]

    @property
    def available(self):
        return bool(self.runnable)

    def __post_init__(self):
        if not self.available:
            self.status = "missing"


def _capture(cmd):
    """Output of a quick read-only command, or "" when it fails."""
    try:
        return subprocess.run(cmd, capture_output=True, text=True, stdin=subprocess.DEVNULL,
                              timeout=60).stdout
    except (OSError, subprocess.SubprocessError):
        return ""


def ruby_info(runner):
    """(gem dir, ruby kind) where kind is "system", "homebrew" or "other". Cached per run."""
    if "ruby" not in runner.cache:
        gem_dir = _capture(["gem", "env", "gemdir"]).strip()
        exe = ""
        for line in _capture(["gem", "env"]).splitlines():
            if "RUBY EXECUTABLE:" in line:
                exe = line.split("RUBY EXECUTABLE:", 1)[1].strip()
        prefix = _capture(["brew", "--prefix"]).strip() if shutil.which("brew") else ""
        if gem_dir.startswith(("/Library/Ruby/", "/System/Library/")):
            kind = "system"
        elif prefix and (exe.startswith(prefix + "/") or gem_dir.startswith(prefix + "/")):
            kind = "homebrew"
        else:
            kind = "other"
        runner.cache["ruby"] = (gem_dir, kind)
    return runner.cache["ruby"]


def skip_system_ruby(runner):
    if ruby_info(runner)[1] == "system":
        return "macOS system Ruby is not writable without sudo (install it with: brew install ruby)", True
    return None


def skip_gem_system(runner):
    if ruby_info(runner)[1] == "homebrew":
        return "Homebrew Ruby - RubyGems is updated by brew upgrade ruby", False
    return skip_system_ruby(runner)


def cask_upgrade(runner):
    """Upgrade outdated casks one by one, retrying failures with a forced install."""
    try:
        listing = subprocess.run(["brew", "outdated", "--cask", "--greedy", "--quiet"],
                                 capture_output=True, text=True, stdin=subprocess.DEVNULL)
    except OSError as e:
        runner.log.put(f"\x00err✖ {e}")
        return 1
    if listing.returncode != 0:
        runner.log.put("\x00err✖ brew outdated --cask failed")
        return 1
    casks = [c for c in listing.stdout.split() if c]
    if not casks:
        runner.log.put("No outdated casks")
    failed = []
    for cask in casks:
        if runner.stop_flag:
            return 1
        if runner._stream(["brew", "upgrade", "--cask", cask]) == 0:
            continue
        runner.log.put(f"\x00warn⚠ upgrade of {cask} failed, retrying with forced install")
        if runner.stop_flag or runner._stream(["brew", "install", "--cask", "--force", cask]) != 0:
            failed.append(cask)
    if failed:
        runner.log.put(f"\x00err✖ cask upgrade failed for: {' '.join(failed)}")
        return 1
    return 0


def gem_update(runner):
    """Drop stale plugin symlinks (broken or into the read-only Cellar), then gem update."""
    gem_dir = ruby_info(runner)[0]
    plugins = os.path.join(gem_dir, "plugins") if gem_dir else ""
    if plugins and os.path.isdir(plugins):
        for name in os.listdir(plugins):
            link = os.path.join(plugins, name)
            if os.path.islink(link) and not os.access(link, os.W_OK):
                try:
                    os.remove(link)
                    runner.log.put(f"removed stale plugin link {link}")
                except OSError as e:
                    runner.log.put(f"\x00warn⚠ could not remove {link}: {e}")
    return runner._stream(["gem", "update"])


def build_groups():
    return [
        Group("Mac", "App Store + macOS system updates", [
            Step("mas upgrade", ["mas", "upgrade"]),
            Step("softwareupdate", ["softwareupdate", "--install", "--all"], sudo=True),
        ], [["mas", "outdated"], ["softwareupdate", "--list"]]),
        Group("Brew", "Homebrew formulae and casks", [
            Step("update", ["brew", "update"]),
            Step("upgrade", ["brew", "upgrade", "--formula"], soft=True),
            Step("cask upgrade", ["brew"], soft=True, run=cask_upgrade),
            Step("cleanup", ["brew", "cleanup"]),
        ], [["brew", "outdated"], ["brew", "outdated", "--cask", "--greedy"]]),
        Group("Gem", "RubyGems system and gems", [
            Step("update --system", ["gem", "update", "--system"], skip=skip_gem_system),
            Step("update", ["gem"], run=gem_update, skip=skip_system_ruby),
            Step("cleanup", ["gem", "cleanup"], skip=skip_system_ruby),
        ], [["gem", "outdated"]]),
    ]


def demo_groups():
    """Fake groups for trying out the UI without touching the system."""
    def step(label, secs, fail=False):
        script = f"for i in 1 2 3; do echo '{label}: line '$i; sleep {secs}; done" + (
            "; echo boom >&2; exit 1" if fail else "")
        return Step(label, ["sh", "-c", script], soft=label == "soft")
    echo = [["echo", "demo-pkg 1.0 -> 2.0"]]
    return [
        Group("Mac", "Demo group (ok)", [step("one", 0.2), step("two", 0.2)], echo),
        Group("Brew", "Demo group (ok, 4 steps)",
              [step("update", 0.15), step("upgrade", 0.2), step("cask", 0.15), step("cleanup", 0.1)], echo),
        Group("Gem", "Demo group (warns, then fails)",
              [step("soft", 0.2, fail=True), step("update", 0.2), step("broken", 0.2, fail=True)], echo),
    ]


class Runner:
    """Runs commands in a background thread, streaming output lines to a queue."""

    def __init__(self, log):
        self.log = log
        self.proc = None
        self.thread = None
        self.stop_flag = False
        self.sudo_ok = True
        self.cache = {}
        self.justification = "need for work"

    @property
    def busy(self):
        return self.thread is not None and self.thread.is_alive()

    def _stream(self, cmd):
        tool = os.path.basename(cmd[0])
        if (tool == "brew" and "--cask" in cmd and cmd[1] in ("upgrade", "install")) or \
                (tool == "mas" and cmd[1:] == ["upgrade"]):
            return self._stream_interactive(cmd)
        self.proc = subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                                     stdin=subprocess.DEVNULL, text=True, errors="replace",
                                     start_new_session=True)
        noisy = os.path.basename(cmd[0]) == "gem"
        for line in self.proc.stdout:
            if noisy and GEM_NOISE.search(line):
                continue
            self.log.put(line.rstrip("\r\n").split("\r")[-1].expandtabs(4))
        return self.proc.wait()

    def _stream_interactive(self, cmd):
        # macOS script supplies a controlling terminal for nested sudo prompts.
        with subprocess.Popen(["/usr/bin/script", "-q", "/dev/null", *cmd],
                              stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                              stderr=subprocess.STDOUT, text=True, errors="replace",
                              start_new_session=True) as proc:
            self.proc = proc
            proc.stdout.reconfigure(newline="")
            pending = ""
            escape = ""
            carriage_return = False
            live = False

            def flush(progress=False, newline=False):
                nonlocal pending, live
                if pending or (newline and not live):
                    prefix = "\x00live" if progress or live else ""
                    self.log.put(prefix + pending.expandtabs(4))
                pending = ""
                if live and not progress:
                    self.log.put("\x00endlive")
                live = progress

            for char in iter(lambda: proc.stdout.read(1), ""):
                # CRLF ends a line; a bare CR starts a progress redraw.
                if carriage_return:
                    carriage_return = False
                    if char != "\n":
                        flush(progress=True)
                if escape:
                    escape += char
                    if ANSI_ESCAPE.fullmatch(escape):
                        if escape in ("\x1b[G", "\x1b[0G", "\x1b[1G", "\x1b[2K"):
                            flush(progress=True)
                        elif escape.endswith("m"):
                            pending += escape
                        escape = ""
                    elif len(escape) == 2 and char != "[":
                        escape = ""
                    continue
                if char == "\x1b":
                    escape = char
                    continue
                if char == "\r":
                    carriage_return = True
                    continue
                if char == "\n":
                    flush(newline=True)
                    continue
                if char == "\b":
                    pending = pending[:-1]
                    continue
                if not char.isprintable() and char != "\t":
                    continue
                pending += char
                if char == ":" and ANSI_ESCAPE.sub("", pending).strip() == "Justification:" \
                        and not self.stop_flag:
                    flush()
                    if not self.justification:
                        self.log.put("\x00warn⚠ automatic justification disabled; press x to stop")
                        continue
                    try:
                        proc.stdin.write(self.justification + "\n")
                        proc.stdin.flush()
                    except BrokenPipeError as e:
                        self.log.put(f"\x00err✖ could not send justification: {e}")
                    else:
                        self.log.put(f"• Automatically sent justification: {self.justification}")
            flush()
            return proc.wait()

    def run(self, groups):
        def work():
            self.cache.clear()
            for g in groups:
                g.status, g.seconds, g.done, g.current = "idle", 0.0, 0, -1
            for g in groups:
                if self.stop_flag:
                    g.status = "skipped"
                    continue
                g.status = "running"
                start = time.time()
                self.log.put(f"\x00head━━ {g.name} ━━")
                ok, warned = True, False
                for i, s in enumerate(g.steps):
                    if not s.available:
                        self.log.put(f"\x00warn⚠ {s.cmd[0]} not installed, skipping {s.label}")
                        g.done += 1
                        continue
                    if s.sudo and not self.sudo_ok:
                        self.log.put(f"\x00warn⚠ no sudo access, skipping {s.label}")
                        g.done += 1
                        continue
                    if self.stop_flag:
                        ok = False
                        break
                    skip = s.skip(self) if s.skip else None
                    if skip:
                        reason, is_warning = skip
                        if is_warning:
                            self.log.put(f"\x00warn⚠ skipping {s.label}: {reason}")
                            warned = True
                        else:
                            self.log.put(f"• skipping {s.label}: {reason}")
                        g.done += 1
                        continue
                    g.current = i
                    self.log.put(f"\x00step» {s.label}")
                    try:
                        rc = s.run(self) if s.run else self._stream((SUDO if s.sudo else []) + s.cmd)
                    except OSError as e:
                        self.log.put(f"\x00err✖ {e}")
                        rc = 1
                    g.done += 1
                    if rc != 0 and s.soft and not self.stop_flag:
                        self.log.put(f"\x00warn⚠ {s.label} reported errors (code {rc}), continuing")
                        warned = True
                    elif rc != 0:
                        self.log.put(f"\x00err✖ {s.label} exited with code {rc}")
                        ok = False
                        break
                g.current = -1
                g.seconds = time.time() - start
                if not ok:
                    g.status = "skipped" if self.stop_flag else "failed"
                else:
                    g.status = "warn" if warned else "ok"
            self.log.put("\x00head• Stopped" if self.stop_flag else "\x00ok✔ All done")
        self.stop_flag = False
        self.thread = threading.Thread(target=work, daemon=True)
        self.thread.start()

    def check(self, group):
        def work():
            self.log.put(f"\x00head━━ Outdated: {group.name} ━━")
            for cmd in group.outdated:
                if shutil.which(cmd[0]) is None:
                    continue
                self.log.put(f"\x00step$ {' '.join(cmd)}")
                try:
                    self._stream(cmd)
                except OSError as e:
                    self.log.put(f"\x00err✖ {e}")
            self.log.put("\x00ok✔ Check finished")
        self.stop_flag = False
        self.thread = threading.Thread(target=work, daemon=True)
        self.thread.start()

    def stop(self):
        self.stop_flag = True
        if self.proc and self.proc.poll() is None:
            try:
                os.killpg(self.proc.pid, 15)
            except OSError:  # already gone, or a root-owned process we may not signal
                pass


# colour pair ids
C_OK, C_ERR, C_WARN, C_ACCENT, C_TITLE, C_KEY = range(1, 7)
BADGE = {  # status -> (symbol, colour)
    "idle": ("○", 0), "running": ("●", C_WARN), "ok": ("✔", C_OK), "warn": ("⚠", C_WARN),
    "failed": ("✖", C_ERR), "skipped": ("–", 0), "missing": ("∅", C_ERR),
}
LOG_STYLES = {"head": (C_ACCENT, curses.A_BOLD), "step": (C_WARN, 0), "err": (C_ERR, curses.A_BOLD),
              "warn": (C_WARN, 0), "ok": (C_OK, curses.A_BOLD)}
ANSI_COLOURS = (curses.COLOR_BLACK, curses.COLOR_RED, curses.COLOR_GREEN, curses.COLOR_YELLOW,
                curses.COLOR_BLUE, curses.COLOR_MAGENTA, curses.COLOR_CYAN, curses.COLOR_WHITE)


def log_spans(text, default):
    """Translate basic ANSI foreground colours and emphasis into curses styles."""
    colour, attr = default
    start = 0
    for match in ANSI_ESCAPE.finditer(text):
        if match.start() > start:
            yield text[start:match.start()], (colour, attr)
        start = match.end()
        if not match.group().endswith("m"):
            continue
        params = match.group()[2:-1].split(";")
        if any(p and not p.isdecimal() for p in params):
            continue
        codes = [int(p or "0") for p in params]
        # Ignore unsupported SGR sequences as a unit (e.g. RGB colour parameters).
        if any(c not in (0, 1, 2, 22, 39) and not 30 <= c <= 37 and not 90 <= c <= 97
               for c in codes):
            continue
        for code in codes:
            if code == 0:
                colour, attr = default
            elif code == 1:
                attr |= curses.A_BOLD
            elif code == 2:
                attr |= curses.A_DIM
            elif code == 22:
                attr &= ~(curses.A_BOLD | curses.A_DIM)
            elif code == 39:
                colour = default[0]
            elif 30 <= code <= 37:
                colour = 7 + code - 30
            elif 90 <= code <= 97:
                colour = 7 + code - 90
                attr |= curses.A_BOLD
    if start < len(text):
        yield text[start:], (colour, attr)


class App:
    def __init__(self, scr, groups, justification_key="J"):
        self.scr = scr
        self.groups = groups
        self.cur = 0
        self.log_q = queue.Queue()
        self.lines = []  # (text, (colour, attr))
        self.live_log = False
        self.scroll = 0  # lines up from the bottom
        self.runner = Runner(self.log_q)
        self.justification_key = justification_key
        self.editing_justification = False
        self.justification_input = ""
        try:
            curses.curs_set(0)
        except curses.error:
            pass
        curses.start_color()
        try:
            curses.use_default_colors()
        except curses.error:
            pass
        for pair, fg, bg in ((C_OK, curses.COLOR_GREEN, -1), (C_ERR, curses.COLOR_RED, -1),
                             (C_WARN, curses.COLOR_YELLOW, -1), (C_ACCENT, curses.COLOR_CYAN, -1),
                             (C_TITLE, curses.COLOR_BLACK, curses.COLOR_CYAN),
                             (C_KEY, curses.COLOR_BLACK, curses.COLOR_WHITE)):
            curses.init_pair(pair, fg, bg)
        for pair, fg in enumerate(ANSI_COLOURS, 7):
            curses.init_pair(pair, fg, -1)
        scr.timeout(100)

    def col(self, c, extra=0):
        return (curses.color_pair(c) if c else 0) | extra

    def drain(self):
        while True:
            try:
                msg = self.log_q.get_nowait()
            except queue.Empty:
                return
            if msg == "\x00endlive":
                self.live_log = False
                continue
            progress = msg.startswith("\x00live")
            if progress:
                msg = msg[len("\x00live"):]
            style = (0, 0)
            if msg.startswith("\x00"):
                tag = next(t for t in LOG_STYLES if msg[1:].startswith(t))
                msg, style = msg[1 + len(tag):], LOG_STYLES[tag]
            if progress and self.live_log and self.lines:
                self.lines[-1] = (msg, style)
            else:
                self.lines.append((msg, style))
            self.live_log = progress
            del self.lines[:-5000]

    def put(self, y, x, text, attr=0):
        h, w = self.scr.getmaxyx()
        if 0 <= y < h and 0 <= x < w - 1:
            try:
                self.scr.addnstr(y, x, text, w - x - 1, attr)
            except curses.error:
                pass

    def put_log(self, y, text, style):
        width = self.scr.getmaxyx()[1] - 5
        if width <= 0:
            return
        line = self.scr.derwin(1, width, y, 3)
        for span, (colour, attr) in log_spans(text, style):
            try:
                line.addstr(span, self.col(colour, attr))
            except curses.error:
                # A one-row window clips at the frame, including wide glyphs.
                break

    def box(self, y, x, bh, bw, title="", attr=0):
        attr = attr or self.col(C_ACCENT, curses.A_DIM)
        self.put(y, x, "╭" + "─" * (bw - 2) + "╮", attr)
        for r in range(1, bh - 1):
            self.put(y + r, x, "│", attr)
            self.put(y + r, x + bw - 1, "│", attr)
        self.put(y + bh - 1, x, "╰" + "─" * (bw - 2) + "╯", attr)
        if title:
            self.put(y, x + 2, f" {title} ", self.col(C_ACCENT, curses.A_BOLD))

    def progress(self):
        sel = [g for g in self.groups if g.selected and g.available] or \
              [g for g in self.groups if g.status != "missing"]
        total = sum(len(g.runnable) for g in sel) or 1
        done = sum(min(g.done, len(g.runnable)) for g in sel)
        return done, total

    def draw(self):
        scr = self.scr
        scr.erase()
        h, w = scr.getmaxyx()
        if h < 14 or w < 50:
            self.put(0, 0, "Terminal too small (min 50x14)", self.col(C_ERR))
            scr.refresh()
            return
        tick = int(time.time() * 10)
        spin = SPINNER[tick % len(SPINNER)]

        # banner
        self.put(0, 0, " ⟳  Update Manager".ljust(w - 1), self.col(C_TITLE, curses.A_BOLD))
        right = "demo mode " if "--demo" in sys.argv else ""
        self.put(0, w - 1 - len(right), right, self.col(C_TITLE))
        if self.editing_justification:
            label = " Justification (Enter: save, Esc: cancel): "
            value = self.justification_input + "_"
        else:
            label = f" Justification [{self.justification_key}]: "
            value = self.runner.justification or "(automatic reply disabled)"
        self.put(1, 0, label + value[-max(1, w - len(label) - 2):], self.col(C_ACCENT))

        # groups panel
        ph = len(self.groups) * 3 + 2
        self.box(2, 1, ph, w - 2, "Updates")
        for i, g in enumerate(self.groups):
            y = 3 + i * 3
            focus = i == self.cur
            sym, colour = BADGE[g.status]
            if g.status == "running":
                sym = spin
            if focus:
                self.put(y, 2, "▌", self.col(C_ACCENT, curses.A_BOLD))
                self.put(y + 1, 2, "▌", self.col(C_ACCENT, curses.A_BOLD))
            box = "◼" if g.selected else "◻"
            dim = curses.A_DIM if not g.available else 0
            self.put(y, 4, box, self.col(C_OK if g.selected else 0, dim))
            self.put(y, 6, g.name, curses.A_BOLD | dim | (curses.A_UNDERLINE if focus else 0))
            self.put(y, 14, g.desc, curses.A_DIM)
            status = g.status if g.status != "running" else \
                f"step {g.done + 1}/{len(g.runnable)}"
            dur = f"  {g.seconds:.0f}s" if g.seconds else ""
            label = f"{sym} {status}{dur}"
            self.put(y, w - 3 - len(label), label, self.col(colour, curses.A_BOLD))
            # step chips
            x = 6
            for j, s in enumerate(g.steps):
                if not s.available:
                    chip, attr = f"∅ {s.label}", self.col(C_ERR, curses.A_DIM)
                elif g.status == "running" and j == g.current:
                    chip, attr = f"{spin} {s.label}", self.col(C_WARN, curses.A_BOLD)
                elif g.status in ("running", "ok", "warn", "failed") and j < g.done:
                    chip, attr = f"✔ {s.label}", self.col(C_OK)
                else:
                    chip, attr = f"· {s.label}", curses.A_DIM
                self.put(y + 1, x, chip, attr)
                x += len(chip) + 3

        # progress bar
        py = 3 + ph - 1
        done, total = self.progress()
        bw = max(10, w - 18)
        filled = int(bw * done / total)
        self.put(py, 2, "━" * filled, self.col(C_OK, curses.A_BOLD))
        self.put(py, 2 + filled, "━" * (bw - filled), curses.A_DIM)
        self.put(py, 4 + bw, f"{done}/{total} steps")

        # log panel
        ly = py + 1
        lh = h - ly - 2
        if lh >= 3:
            self.box(ly, 1, lh, w - 2, "Log" + (f"  ↑{self.scroll}" if self.scroll else ""))
            avail = lh - 2
            end = len(self.lines) - self.scroll
            for k, (text, (c, a)) in enumerate(self.lines[max(0, end - avail):end]):
                self.put_log(ly + 1 + k, text, (c, a))
            if not self.lines:
                self.put(ly + 1, 3, "Select groups with space, then press Enter.", curses.A_DIM)

        # footer
        x = 1
        state = ("RUNNING", C_WARN) if self.runner.busy else ("READY", C_OK)
        self.put(h - 1, x, f" {state[0]} ", self.col(state[1], curses.A_REVERSE | curses.A_BOLD))
        x += len(state[0]) + 4
        for key, text in (("space", "toggle"), ("a/n", "all/none"), ("⏎", "run"), ("c", "outdated"),
                          ("x", "stop"), ("q", "quit")):
            self.put(h - 1, x, f" {key} ", self.col(C_KEY, curses.A_BOLD))
            self.put(h - 1, x + len(key) + 2, f" {text}", curses.A_DIM)
            x += len(key) + len(text) + 5
        scr.refresh()

    def handle_justification_key(self, key):
        if key in ("\n", "\r", curses.KEY_ENTER):
            self.runner.justification = self.justification_input.strip()
            self.editing_justification = False
        elif key == "\x1b":
            self.editing_justification = False
        elif key in (curses.KEY_BACKSPACE, "\b", "\x7f"):
            self.justification_input = self.justification_input[:-1]
        elif isinstance(key, str) and key.isprintable():
            self.justification_input += key

    def run_selected(self):
        todo = [g for g in self.groups if g.selected and g.available]
        if self.runner.busy or not todo:
            return
        if SUDO and any(s.sudo and s.available for g in todo for s in g.steps):
            curses.def_prog_mode()
            curses.endwin()
            print("sudo is needed for the macOS system update (Ctrl+C or no access = skip it):")
            try:
                self.runner.sudo_ok = subprocess.call(["sudo", "-v"]) == 0
            except KeyboardInterrupt:
                self.runner.sudo_ok = False
            curses.reset_prog_mode()
            self.scr.refresh()
        self.lines.clear()
        self.scroll = 0
        self.runner.run(todo)

    def loop(self):
        while True:
            self.drain()
            self.draw()
            try:
                k = self.scr.get_wch()
            except curses.error:
                continue
            if self.editing_justification:
                self.handle_justification_key(k)
                continue
            if isinstance(k, str):
                k = ord(k)
            n = len(self.groups)
            if k in (ord("q"), 27):
                if self.runner.busy:
                    self.runner.stop()
                return
            elif k in (curses.KEY_DOWN, ord("j")):
                self.cur = (self.cur + 1) % n
            elif k in (curses.KEY_UP, ord("k")):
                self.cur = (self.cur - 1) % n
            elif k == ord(" "):
                g = self.groups[self.cur]
                if g.available:
                    g.selected = not g.selected
            elif k == ord("a"):
                for g in self.groups:
                    g.selected = g.available
            elif k == ord("n"):
                for g in self.groups:
                    g.selected = False
            elif k in (10, 13, ord("r"), curses.KEY_ENTER):
                self.run_selected()
            elif k == ord("c"):
                g = self.groups[self.cur]
                if not self.runner.busy and g.available:
                    self.lines.clear()
                    self.runner.check(g)
            elif k == ord("x"):
                self.runner.stop()
            elif k == ord(self.justification_key) and not self.runner.busy:
                self.justification_input = self.runner.justification
                self.editing_justification = True
            elif k == curses.KEY_PPAGE:
                self.scroll = min(self.scroll + 10, max(0, len(self.lines) - 1))
            elif k == curses.KEY_NPAGE:
                self.scroll = max(self.scroll - 10, 0)


def parse_justification_key(value):
    if len(value) != 1 or not value.isprintable() or value.isspace():
        raise argparse.ArgumentTypeError("must be a single printable, non-whitespace character")
    if value in "jkanrcxq":
        raise argparse.ArgumentTypeError(f"{value!r} is already assigned to another TUI action")
    return value


def main():
    parser = argparse.ArgumentParser(description=__doc__,
                                     formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--demo", action="store_true", help="use fake tasks without updating the system")
    parser.add_argument("--justification-key", type=parse_justification_key, default="J", metavar="KEY",
                        help="key for editing justification while idle (default: J)")
    args = parser.parse_args()
    groups = demo_groups() if args.demo else build_groups()
    curses.wrapper(lambda scr: App(scr, groups, justification_key=args.justification_key).loop())


if __name__ == "__main__":
    main()
