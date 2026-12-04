import curses
import contextlib
import io
import os
from pathlib import Path
import queue
import signal
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from unittest.mock import Mock, patch

from update_tui import App, Runner, main


class AuthorizationJustificationTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.brew = Path(self.tmp.name) / "brew"
        self.runner = Runner(queue.Queue())
        self.addCleanup(self.close_output)
        self.previous_handler = signal.signal(signal.SIGALRM, self.timeout)
        signal.alarm(10)
        self.addCleanup(self.restore_alarm)

    def timeout(self, signum, frame):
        self.runner.stop()
        raise TimeoutError("Cask prompt was not answered")

    def restore_alarm(self):
        signal.alarm(0)
        signal.signal(signal.SIGALRM, self.previous_handler)

    def close_output(self):
        if self.runner.proc and self.runner.proc.stdout:
            self.runner.proc.stdout.close()

    def command(self, body):
        self.brew.write_text("#!/bin/sh\n" + body)
        self.brew.chmod(0o700)
        return [str(self.brew), "upgrade", "--cask", "test-app"]

    def logs(self):
        result = []
        while not self.runner.log.empty():
            result.append(self.runner.log.get_nowait())
        return "\n".join(result)

    def test_answers_split_prompt_without_newline_on_controlling_terminal(self):
        cmd = self.command(
            "exec 3<>/dev/tty || exit 20\n"
            "printf 'Justifi' >&3\n"
            "sleep 0.1\n"
            "printf 'cation: ' >&3\n"
            "IFS= read -r answer <&3\n"
            '[ "$answer" = "need for work" ] || exit 21\n'
            "printf '\\nupdated\\n'\n"
            "exit 7\n"
        )
        for action in ("upgrade", "install"):
            with self.subTest(action=action):
                cmd[1] = action
                self.assertEqual(self.runner._stream(cmd), 7)
        self.assertIn("updated", self.logs())

    def test_stop_terminates_waiting_cask(self):
        pid_file = Path(self.tmp.name) / "child.pid"
        cmd = self.command(
            f"echo $$ > '{pid_file}'\n"
            "printf 'waiting\\n'\n"
            "exec /bin/sleep 30\n"
        )

        def stop_when_ready():
            while True:
                if self.runner.log.get() == "waiting":
                    self.runner.stop()
                    return

        stopper = threading.Thread(target=stop_when_ready, daemon=True)
        stopper.start()
        try:
            self.assertNotEqual(self.runner._stream(cmd), 0)
            stopper.join(timeout=1)
            self.assertFalse(stopper.is_alive())
            pid = int(pid_file.read_text())
            deadline = time.monotonic() + 2
            while time.monotonic() < deadline:
                try:
                    os.kill(pid, 0)
                except ProcessLookupError:
                    break
                time.sleep(0.01)
            else:
                self.fail("Stopped cask process is still alive")
        finally:
            if pid_file.exists():
                try:
                    os.kill(int(pid_file.read_text()), signal.SIGTERM)
                except ProcessLookupError:
                    pass

    def test_answers_coloured_mas_prompt(self):
        cmd = self.command(
            "exec 3<>/dev/tty || exit 20\n"
            "printf '\\033[1mJustification:\\033[0m ' >&3\n"
            "IFS= read -r answer <&3\n"
            '[ "$answer" = "need for work" ] || exit 21\n'
            "printf '\\nmas updated\\n'\n"
        )
        mas = self.brew.with_name("mas")
        self.brew.rename(mas)
        self.assertEqual(self.runner._stream([str(mas), "upgrade"]), 0)
        self.assertIn("mas updated", self.logs())

    def test_sends_configured_justification(self):
        self.runner.justification = "Required for development"
        cmd = self.command(
            "printf 'Justification: '\n"
            "IFS= read -r answer\n"
            '[ "$answer" = "Required for development" ] || exit 21\n'
        )
        self.assertEqual(self.runner._stream(cmd), 0)
        self.assertIn("Automatically sent justification: Required for development", self.logs())

    def test_empty_justification_disables_automatic_reply(self):
        self.runner.justification = ""
        cmd = self.command(
            "stty -icanon min 0 time 2\n"
            "printf 'Justification: '\n"
            "answer=$(dd bs=128 count=1 2>/dev/null)\n"
            '[ -z "$answer" ] || exit 22\n'
        )
        self.assertEqual(self.runner._stream(cmd), 0)
        self.assertNotIn("Automatically sent", self.logs())

    def test_does_not_answer_password_or_quoted_prompt(self):
        cmd = self.command(
            "exec 3<>/dev/tty || exit 20\n"
            # Raw input makes even a partial, unsolicited response detectable.
            "stty -icanon min 0 time 2 <&3\n"
            "printf 'Error output: Justification:\\nPassword: ' >&3\n"
            "answer=$(dd bs=128 count=1 <&3 2>/dev/null)\n"
            '[ -z "$answer" ] || exit 22\n'
            "printf '\\nno automatic password\\n'\n"
        )
        self.assertEqual(self.runner._stream(cmd), 0)
        self.assertIn("no automatic password", self.logs())

    def test_non_cask_commands_keep_noninteractive_input(self):
        cmd = self.command(
            "printf 'Justification: '\n"
            "if IFS= read -r answer; then exit 23; fi\n"
            "exit 6\n"
        )
        self.assertEqual(self.runner._stream([cmd[0], "update"]), 6)
        self.assertIn("Justification:", self.logs())

    def test_progress_redraws_replace_previous_value(self):
        for reset in ("\\r", "\\033[1G\\033[2K", "\\033[0G"):
            with self.subTest(reset=reset):
                cmd = self.command(
                    f"printf -- '---- 0%% downloaded{reset}###--- 6%% downloaded"
                    f"{reset}###### 13%% downloaded\\n'\n"
                    "printf '==> Updating GarageBand\\n'\n"
                )
                self.assertEqual(self.runner._stream(cmd), 0)
                app = App.__new__(App)
                app.log_q = self.runner.log
                app.lines = []
                app.live_log = False
                app.drain()
                self.assertEqual([text for text, _ in app.lines],
                                 ["###### 13% downloaded", "==> Updating GarageBand"])


class LogColourTests(unittest.TestCase):
    def test_renders_colours_and_bold_without_literal_escape_sequences(self):
        app = App.__new__(App)
        app.scr = Mock()
        app.scr.getmaxyx.return_value = (20, 80)
        app.col = lambda colour, attr=0: (colour, attr)
        app.put_log(1, "\x1b[34m==>\x1b[0m \x1b[1mBacking up\x1b[0m", (0, 0))
        calls = app.scr.derwin.return_value.addstr.call_args_list
        self.assertEqual([call.args[0] for call in calls], ["==>", " ", "Backing up"])
        self.assertNotEqual(calls[0].args[1][0], 0)
        self.assertEqual(calls[1].args[1], (0, 0))
        self.assertEqual(calls[2].args[1], (0, curses.A_BOLD))

    def test_long_coloured_and_wide_logs_stay_inside_frame(self):
        code = """
import curses
from update_tui import App

def check(scr):
    curses.resizeterm(12, 40)
    app = App(scr, [])
    for text in ("x" * 100, "\\x1b[34m" + "界" * 50 + "\\x1b[0m end"):
        scr.erase()
        scr.addstr(3, 38, "|")
        scr.addstr(4, 0, "next row")
        app.put_log(3, text, (0, 0))
        assert scr.inch(3, 38) & curses.A_CHARTEXT == ord("|"), "Log overwrote frame"
        assert scr.instr(4, 0, 8) == b"next row", "Log wrapped into next row"

curses.wrapper(check)
"""
        result = subprocess.run(
            ["/usr/bin/script", "-q", "/dev/null", sys.executable, "-c", code],
            input="", capture_output=True, text=True, timeout=10,
            env=dict(os.environ, TERM="xterm-256color"),
        )
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)


class JustificationEditorTests(unittest.TestCase):
    def setUp(self):
        self.app = App.__new__(App)
        self.app.runner = Runner(queue.Queue())
        self.app.editing_justification = True
        self.app.justification_input = ""

    def test_edits_and_saves_unicode_text(self):
        for key in "Potrzebne do pracy!":
            self.app.handle_justification_key(key)
        self.app.handle_justification_key(curses.KEY_BACKSPACE)
        self.app.handle_justification_key("ą")
        self.app.handle_justification_key("\n")
        self.assertEqual(self.app.runner.justification, "Potrzebne do pracyą")
        self.assertFalse(self.app.editing_justification)

    def test_escape_preserves_existing_value(self):
        self.app.runner.justification = "existing reason"
        self.app.justification_input = "discard this"
        self.app.handle_justification_key("\x1b")
        self.assertEqual(self.app.runner.justification, "existing reason")
        self.assertFalse(self.app.editing_justification)

    def test_whitespace_only_disables_automatic_reply(self):
        self.app.justification_input = "   "
        self.app.handle_justification_key("\n")
        self.assertEqual(self.app.runner.justification, "")


class JustificationKeyTests(unittest.TestCase):
    def test_command_line_key_is_passed_to_app(self):
        screen = Mock()
        with patch.object(sys, "argv", ["update_tui.py", "--demo", "--justification-key", "z"]), \
                patch("update_tui.App") as app, \
                patch("update_tui.demo_groups", return_value=[]) as groups, \
                patch("update_tui.curses.wrapper", side_effect=lambda callback: callback(screen)):
            main()
        groups.assert_called_once_with()
        app.assert_called_once_with(screen, [], justification_key="z")
        app.return_value.loop.assert_called_once_with()

    def test_invalid_or_reserved_keys_fail_before_starting_ui(self):
        for key in ("", "jj", "q", "j", "k", "a", "n", "r", "c", "x", " ", "\n"):
            with self.subTest(key=repr(key)):
                with patch.object(sys, "argv", ["update_tui.py", "--justification-key", key]), \
                        patch("update_tui.curses.wrapper") as wrapper, \
                        contextlib.redirect_stderr(io.StringIO()), \
                        self.assertRaises(SystemExit) as error:
                    main()
                self.assertEqual(error.exception.code, 2)
                wrapper.assert_not_called()

    def test_custom_key_opens_editor_and_updates_visible_hint(self):
        code = """
import curses
from update_tui import App, demo_groups

def check(scr):
    curses.resizeterm(30, 100)
    app = App(scr, demo_groups(), justification_key="z")
    keys = "z" + "\\x7f" * len("need for work") + "custom reason\\nq"
    for key in reversed(keys):
        curses.unget_wch(key)
    app.loop()
    assert app.runner.justification == "custom reason", "Custom key did not open editor"
    assert b"Justification [z]" in scr.instr(1, 0), "Hint shows wrong key"

curses.wrapper(check)
"""
        result = subprocess.run(
            ["/usr/bin/script", "-q", "/dev/null", sys.executable, "-c", code],
            input="", capture_output=True, text=True, timeout=10,
            env=dict(os.environ, TERM="xterm-256color"),
        )
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)


if __name__ == "__main__":
    unittest.main()
