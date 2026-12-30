"""The settings file in the state folder and the general SWITCH_* names (agent/envfile.py)."""

import io
import json
import os
import subprocess
import sys
import tempfile
import unittest
from unittest import mock

import tests.util
import envfile
import healthcheck
import settings

AGENT = os.path.join(tests.util.ROOT, "agent")
EXAMPLES = os.path.join(tests.util.ROOT, "examples")
SECRET = "s3cret-value"
MAC = {"DEVICE_MAC": "74:83:c2:00:00:31"}


class Case(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.dir, self.path = tmp.name, os.path.join(tmp.name, envfile.NAME)

    def write(self, text, mode=0o600):
        with open(self.path, "wb") as fh:
            fh.write(text if isinstance(text, bytes) else text.encode())
        os.chmod(self.path, mode)

    def start(self, **env):
        """check_or_exit() with this environment: (exit code or None, output, the environment it leaves)."""
        env, out, code = dict(env, STATE_DIR=self.dir), io.StringIO(), None
        try:
            settings.check_or_exit(env, out=out)
        except SystemExit as exc:
            code = exc.code
        self.assertNotIn(SECRET, out.getvalue())
        return code, out.getvalue(), env


class Parse(unittest.TestCase):
    def test_like_docker(self):
        text = "\ufeff# a comment\r\n\r\nA=1\r\n  B=two words # kept\nC=\nD=x=y\nE= led \n"
        self.assertEqual(envfile.parse(text), ({"A": "1", "B": "two words # kept", "C": "", "D": "x=y", "E": " led "}, [], []))

    def test_a_bad_line_is_named_by_number_only(self):
        for line in (SECRET, f"A B={SECRET}", f"A ={SECRET}", f"={SECRET}", f"export A={SECRET}", f"A={SECRET}\0"):
            values, errors, _ = envfile.parse(f"\n{line}\n")
            self.assertEqual((values, len(errors)), ({}, 1), line)
            self.assertTrue(errors[0].startswith("line 2: "))
            self.assertNotIn(SECRET, errors[0])

    def test_quotes_are_kept_with_a_warning_and_the_last_of_two_counts(self):
        values, errors, warnings = envfile.parse(f"A=\"{SECRET}\"\nA='x'\nB=\"\nC=it's\n")
        self.assertEqual((values, errors), ({"A": "'x'", "B": '"', "C": "it's"}, []))
        self.assertEqual([w.split(":")[0] for w in warnings], ["line 1", "line 2", "line 2"])
        self.assertNotIn(SECRET, "".join(warnings))


class File(Case):
    def test_every_example_gives_the_same_settings_as_env_file(self):
        for name in sorted(n for n in os.listdir(EXAMPLES) if n.endswith(".env")):
            with self.subTest(name), open(os.path.join(EXAMPLES, name)) as fh:
                text = fh.read()
                self.write(text)
                env = {"STATE_DIR": self.dir}
                errors, warnings, note = settings.load(env)
                want = dict(l.split("=", 1) for l in text.splitlines() if l and not l.startswith("#"))
                self.assertEqual((env, errors, warnings), (dict(want, STATE_DIR=self.dir), [], []))
                self.assertIn(f"{len(want)} setting(s)", note)

    def test_starts_from_the_file_alone(self):
        self.write("DEVICE_MAC=74:83:c2:00:00:31\nDEVICE_HOSTNAME=from-file\n")
        code, out, env = self.start()
        self.assertEqual((code, env["DEVICE_HOSTNAME"]), (None, "from-file"))
        self.assertIn("2 setting(s) from", out)
        self.assertNotIn("warning", out)

    def test_the_container_wins_unless_blank(self):
        self.write("DEVICE_MAC=74:83:c2:00:00:31\nDEVICE_HOSTNAME=from-file\nDEVICE_MODEL=US24PRO2\n")
        _, out, env = self.start(DEVICE_HOSTNAME="from-container", DEVICE_MODEL="", **MAC)
        self.assertEqual((env["DEVICE_HOSTNAME"], env["DEVICE_MODEL"]), ("from-container", "US24PRO2"))
        self.assertIn("DEVICE_HOSTNAME: also set on the container", out)
        self.assertNotIn("DEVICE_MAC: also", out)   # the same value

    def test_errors_stop_the_start(self):
        for text, word in (("STATE_DIR=/elsewhere\n", "STATE_DIR"), (SECRET, "line 1"), (b"A=\xff\n", "UTF-8")):
            self.write(text)
            code, out, _ = self.start(**MAC)
            self.assertEqual(code, 78)
            self.assertIn(word, out)

    def test_a_typo_gets_its_hint_and_a_foreign_name_is_ignored(self):
        self.write("DEVICE_HOSTNAM=x\nTZ=Europe/Paris\n")
        code, out, env = self.start(**MAC)
        self.assertEqual(code, 78)
        self.assertIn("did you mean DEVICE_HOSTNAME?", out)
        self.assertIn("TZ: not a setting", out)
        self.assertNotIn("TZ", env)

    def test_a_file_others_can_read_is_warned_about(self):
        self.write("DEVICE_MAC=74:83:c2:00:00:31\n", 0o644)
        code, out, _ = self.start()
        self.assertIsNone(code)
        self.assertIn("other users of this host can read it", out)

    @unittest.skipIf(os.getuid() == 0, "root reads anything")
    def test_an_unreadable_file_is_an_error(self):
        self.write("DEVICE_MAC=74:83:c2:00:00:31\n", 0)
        code, out, _ = self.start(SWITCH_TYPE="file", **MAC)
        self.assertEqual(code, 78)
        self.assertIn("settings: 1 error(s)", out)   # not also that the switch is missing: it may be in the file
        self.assertIn(f"cannot be read by uid {os.getuid()}", out)

    @unittest.skipIf(os.getuid() == 0, "root opens anything")
    def test_a_folder_it_cannot_open_is_not_blamed_on_the_file(self):
        os.chmod(self.dir, 0)
        try:
            code, out, _ = self.start(**MAC)
        finally:
            os.chmod(self.dir, 0o700)
        self.assertEqual(code, 78)
        self.assertIn("not writable by uid", out)
        self.assertNotIn(envfile.NAME, out)

    def test_a_folder_or_a_pipe_is_an_error_and_does_not_hang(self):
        for make in (os.mkdir, os.mkfifo):
            make(self.path)
            self.assertEqual(self.start(**MAC)[0], 78)
            (os.rmdir if make is os.mkdir else os.remove)(self.path)

    def test_the_agent_reads_it_before_its_modules_do(self):
        self.write("DEVICE_UPGRADE_SILENCE=soon\nDEVICE_MAC=74:83:c2:00:00:31\n")
        run = subprocess.run([sys.executable, os.path.join(AGENT, "dragoman.py")], capture_output=True, text=True, timeout=60,
                             env={"PATH": os.environ.get("PATH", ""), "STATE_DIR": self.dir})
        self.assertEqual(run.returncode, 78, run.stderr)
        self.assertIn("DEVICE_UPGRADE_SILENCE='soon'", run.stderr)

    def test_the_health_check_reads_its_setting_there(self):
        self.write("HEARTBEAT_MAX_AGE=60\n")
        beat = os.path.join(self.dir, "heartbeat")
        with open(beat, "w") as fh:
            json.dump({}, fh)
        old = os.stat(beat).st_mtime - 100
        os.utime(beat, (old, old))
        for env, want in (({}, 1), ({"HEARTBEAT_MAX_AGE": "300"}, 0)):
            with mock.patch.dict(os.environ, dict(env, STATE_DIR=self.dir), clear=True), mock.patch("builtins.print"):
                self.assertEqual(healthcheck.main(), want)


class General(Case):
    FORM = {"SWITCH_HOST": "192.0.2.10", "SWITCH_USER": "admin", "SWITCH_PASSWORD": SECRET, "SWITCH_UPLINK": "8"}

    def test_each_backend_gets_its_own_names(self):
        for kind in envfile.PREFIX:
            with self.subTest(kind):
                form = {k: v for k, v in self.FORM.items()
                        if envfile.own_name(kind, {"SWITCH_PASSWORD": "PW"}.get(k, k[7:])) in settings.BY_NAME}
                env = dict(form, SWITCH_TYPE=kind, **MAC)
                self.assertEqual(envfile.general(env, settings.BY_NAME.__contains__), [])
                self.assertFalse([n for n in env if n.startswith("SWITCH_")])
                self.assertEqual(sorted(env.values()), sorted([*form.values(), kind, *MAC.values()]))
                # Only port lists are left for the file (docs/deploy.md).
                errors = settings.validate(env)[0]
                self.assertEqual([e.split(":")[0] for e in errors],
                                 [f"{envfile.PREFIX[kind]}_PORTS"] if kind in ("cisco", "routeros", "junos") else [])

    def test_the_form_and_the_file_together(self):
        self.write("DEVICE_MAC=74:83:c2:00:00:31\nROUTEROS_PORTS=ether1-8\n")
        code, _, env = self.start(SWITCH_TYPE="routeros", **self.FORM)
        self.assertEqual((code, env["ROUTEROS_PW"], env["ROUTEROS_UPLINK"]), (None, SECRET, "8"))

    def test_a_blank_form_changes_nothing(self):
        for kind, own in (("", MAC), ("file", dict(MAC, DEVICE_BACKEND="sim"))):
            code, out, env = self.start(**dict.fromkeys(self.FORM, ""), SWITCH_TYPE=kind, **own)
            self.assertEqual((code, out), (None, ""))
            self.assertEqual(env, dict(own, STATE_DIR=self.dir))

    def test_errors(self):
        for env, word in ((self.FORM, "SWITCH_TYPE: required"), (dict(self.FORM, SWITCH_TYPE="file"), "SWITCH_TYPE: choose"),
                          (dict(SWITCH_TYPE="file"), "SWITCH_TYPE: choose"),
                          (dict(self.FORM, SWITCH_TYPE="engenius"), "must be one of"),
                          (dict(self.FORM, SWITCH_TYPE="routeros", DEVICE_BACKEND="swos"), "SWITCH_TYPE and DEVICE_BACKEND"),
                          (dict(self.FORM, SWITCH_TYPE="routeros", ROUTEROS_PW="another"), "SWITCH_PASSWORD and ROUTEROS_PW"),
                          (dict(self.FORM, SWITCH_TYPE="zyxel"), "SWITCH_USER: zyxel has no such setting"),
                          (dict(SWITCH_TYPE="tplink", SWITCH_HOST="192.0.2.10"), "TPLINK_PW: required with DEVICE_BACKEND=tplink (SWITCH_PASSWORD sets it too)"),
                          (dict(SWITCH_TYPE="sim", DEVICE_MAC=""), "must be one of"),
                          (dict(DEVICE_MAC=""), "DEVICE_MAC: required with DEVICE_BACKEND=sim, and it is empty"),
                          (dict(SWITCH_TYP="tplink"), "did you mean SWITCH_TYPE?")):
            with self.subTest(word):
                code, out, _ = self.start(**(MAC | env))
                self.assertEqual(code, 78)
                self.assertIn(word, out)


if __name__ == "__main__":
    unittest.main()
