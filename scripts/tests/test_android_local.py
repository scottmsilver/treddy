import os
import select
import contextlib
import subprocess
import sys
import tempfile
import unittest
import zipfile
from pathlib import Path
from unittest import mock

SCRIPTS = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(SCRIPTS))

import android_local as runner


class AndroidLocalTests(unittest.TestCase):
    def test_configuration_uses_environment_then_home_fallback(self):
        with mock.patch.dict(os.environ, {"ANDROID_SDK_ROOT": "/sdk", "TREDDY_VIRTUALGL_ROOT": "/vgl"}, clear=True):
            config = runner.config_from_env(5582)
        self.assertEqual(Path("/sdk"), config.sdk_root)
        self.assertEqual(Path("/vgl"), config.vgl_root)
        with self.assertRaisesRegex(ValueError, "even.*5554.*5682"):
            runner.config_from_env(5555)

    def test_verified_emulator_argv_is_exact_and_has_selected_profile(self):
        config = runner.Config(Path("/sdk"), Path("/vgl"), 5582, "fast")
        env, argv = runner.emulator_command(config)
        self.assertEqual(env["ANDROID_EGL_ON_EGL"], "1")
        self.assertEqual(env["ANDROID_EMU_HEADLESS"], "1")
        self.assertEqual(env["ANDROID_EMULATOR_LAUNCHER_DIR"], "/sdk/emulator")
        self.assertEqual(argv[:7], [
            "/vgl/opt/VirtualGL/bin/vglrun", "-ld", "/vgl/usr/lib:/sdk/emulator/lib64",
            "-d", "egl0", "/sdk/emulator/qemu/linux-x86_64/qemu-system-x86_64-headless",
            "-avd",
        ])
        self.assertEqual(argv[7:], ["treddy_local_test", "-no-window", "-no-audio", "-no-snapshot",
                                   "-gpu", "host", "-port", "5582", "-cores", "4", "-memory", "4096",
                                   "-accel", "on", "-skin", "1280x800"])

    def test_full_profile_command_uses_full_display(self):
        _, argv = runner.emulator_command(runner.Config(Path("/sdk"), Path("/vgl"), 5582, "full"))
        self.assertEqual(argv[-2:], ["-skin", "2560x1600"])

    def test_cross_process_lock_excludes_second_holder(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "lock"
            code = ("import sys,time;sys.path.insert(0, sys.argv[1]);import android_local as r\n"
                    "with r.file_lock(r.Path(sys.argv[2]), 2):\n print('ready', flush=True); time.sleep(.8)\n")
            child = subprocess.Popen([sys.executable, "-c", code, str(SCRIPTS), str(path)],
                                     stdout=subprocess.PIPE, text=True)
            ready, _, _ = select.select([child.stdout], [], [], 2)
            self.assertTrue(ready, "child did not acquire lock before deadline")
            self.assertEqual(child.stdout.readline().strip(), "ready")
            with self.assertRaisesRegex(TimeoutError, "lock"):
                with runner.file_lock(path, .1):
                    pass
            child.wait(timeout=3)
            child.stdout.close()
            with runner.file_lock(path, .1):
                pass

    def test_owned_child_is_terminated_and_reaped(self):
        child = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(30)"])
        runner.stop_owned(child, timeout=1)
        self.assertIsNotNone(child.returncode)

    def test_runner_has_no_mock_server_or_server_url(self):
        for gone in ("MockServer", "mock_server", "wait_for_health"):
            self.assertFalse(hasattr(runner, gone), gone)
        self.assertNotIn(b"server_url", runner.preferences_bytes())

    def test_manifest_dump_of_the_uitest_app_and_its_test_apk(self):
        app = runner.parse_manifest_dump(APP_DUMP)
        self.assertEqual(app, runner.Manifest("com.precor.treadmill.uitest", ()))
        test = runner.parse_manifest_dump(TEST_DUMP)
        self.assertEqual(test, runner.Manifest("com.precor.treadmill.uitest.test", ("com.precor.treadmill.uitest",)))
        self.assertEqual(runner.parse_manifest_dump(dump("com.precor.treadmill")).package, "com.precor.treadmill")

    def test_codex_example_with_a_namespaced_package_and_two_instrumentations_is_refused(self):
        """Reproduces the review's case: a namespaced package attribute plus the real one, and two
        instrumentation declarations, one of them not a quoted string. The old parser returned
        Manifest('example.metadata', ('example.app',))."""
        text = MANIFEST_HEAD + (
            '    A: http://example.com/meta:package="example.metadata" (Raw: "example.metadata")\n'
            '    A: package="example.actual" (Raw: "example.actual")\n'
            '      E: instrumentation (line=9)\n'
            f'        A: {ANDROID}:targetPackage(0x01010021)="example.app" (Raw: "example.app")\n'
            '      E: instrumentation (line=12)\n'
            f'        A: {ANDROID}:targetPackage(0x01010021)=@0x7f010000\n')
        with self.assertRaisesRegex(RuntimeError, "package"):
            runner.parse_manifest_dump(text)
        # Each half on its own is refused too.
        without_namespaced = text.replace(
            '    A: http://example.com/meta:package="example.metadata" (Raw: "example.metadata")\n', "")
        with self.assertRaisesRegex(RuntimeError, "instrumentation"):
            runner.parse_manifest_dump(without_namespaced)

    def test_exactly_one_package_attribute_of_any_form_is_allowed(self):
        plain = MANIFEST_HEAD + '    A: package="example.actual" (Raw: "example.actual")\n'
        self.assertEqual(runner.parse_manifest_dump(plain).package, "example.actual")
        extras = {
            "namespaced beside plain": '    A: http://example.com/meta:package="example.metadata"\n',
            "resource id beside plain": '    A: package(0x7f010000)="example.other"\n',
            "android namespace beside plain": f'    A: {ANDROID}:package(0x01010000)="example.other"\n',
        }
        for label, extra in extras.items():
            for text in (plain + extra, MANIFEST_HEAD + extra + plain[len(MANIFEST_HEAD):]):
                with self.subTest(label), self.assertRaisesRegex(RuntimeError, "package"):
                    runner.parse_manifest_dump(text)
        for label, only in {"namespaced only": '    A: http://example.com/meta:package="example.metadata"\n',
                            "resource id only": '    A: package(0x7f010000)="example.other"\n',
                            "nested": '      E: application (line=3)\n        A: package="example.nested"\n'}.items():
            with self.subTest(label), self.assertRaisesRegex(RuntimeError, "package"):
                runner.parse_manifest_dump(MANIFEST_HEAD + only)

    def test_codex_round4_namespace_uris_with_equals_and_colons_are_counted(self):
        """Review case: a namespace URI containing '=' (and ':') hid an extra declaration."""
        uris = ("https://example.org/ns?v=1", "urn:x:y=z:a=b", "https://e.org/p?a=1&b=c:d")
        plain_pkg = '    A: package="example.actual" (Raw: "example.actual")\n'
        target = f'        A: {ANDROID}:targetPackage(0x01010021)="a.app" (Raw: "a.app")\n'
        for uri in uris:
            for rid in ("", "(0x7f010000)"):
                extra_pkg = f'    A: {uri}:package{rid}="example.other"\n'
                for text in (MANIFEST_HEAD + plain_pkg + extra_pkg, MANIFEST_HEAD + extra_pkg + plain_pkg):
                    with self.subTest(uri=uri, rid=rid, attr="package"), \
                            self.assertRaisesRegex(RuntimeError, "package"):
                        runner.parse_manifest_dump(text)
                extra_target = f'        A: {uri}:targetPackage{rid}="example.other"\n'
                for body in (target + extra_target, extra_target + target):
                    text = MANIFEST_HEAD + '    A: package="a.test"\n      E: instrumentation (line=9)\n' + body
                    with self.subTest(uri=uri, rid=rid, attr="targetPackage"), \
                            self.assertRaisesRegex(RuntimeError, "instrumentation"):
                        runner.parse_manifest_dump(text)

    def test_attribute_line_without_a_value_is_refused(self):
        for text in (MANIFEST_HEAD + '    A: package="a.test"\n    A: garbled\n',
                     MANIFEST_HEAD + '    A: package="a.test"\n      E: instrumentation (line=9)\n'
                     f'        A: {ANDROID}:targetPackage(0x01010021)="a.app"\n        A: garbled\n'):
            with self.subTest(text=text), self.assertRaisesRegex(RuntimeError, "attribute"):
                runner.parse_manifest_dump(text)

    def test_codex_round3_extra_resource_id_package_is_refused(self):
        """Review case: an extra unqualified package(0x7f010000)="example.other" beside a valid one."""
        text = (MANIFEST_HEAD + '    A: package="example.actual" (Raw: "example.actual")\n'
                '    A: package(0x7f010000)="example.other" (Raw: "example.other")\n')
        with self.assertRaisesRegex(RuntimeError, "package"):
            runner.parse_manifest_dump(text)

    def test_codex_round3_conflicting_raw_target_is_refused(self):
        """Review case: decoded targetPackage and its raw value differ."""
        text = (MANIFEST_HEAD + '    A: package="a.test"\n      E: instrumentation (line=9)\n'
                f'        A: {ANDROID}:targetPackage(0x01010021)="a.app" (Raw: "b.app")\n')
        with self.assertRaisesRegex(RuntimeError, "raw"):
            runner.parse_manifest_dump(text)

    def test_conflicting_raw_package_is_refused(self):
        with self.assertRaisesRegex(RuntimeError, "raw"):
            runner.parse_manifest_dump(MANIFEST_HEAD + '    A: package="a.one" (Raw: "a.two")\n')

    def test_duplicate_or_unparsed_package_is_refused(self):
        for attrs in ('    A: package="a.one"\n    A: package="a.two"\n',
                      '    A: package="a.one"\n    A: package="a.one"\n',
                      '    A: package=@0x7f010000\n'):
            with self.subTest(attrs=attrs), self.assertRaisesRegex(RuntimeError, "package"):
                runner.parse_manifest_dump(MANIFEST_HEAD + attrs)

    def test_a_second_manifest_element_is_refused(self):
        text = MANIFEST_HEAD + '    A: package="a.one"\n  E: manifest (line=40)\n    A: package="a.two"\n'
        with self.assertRaisesRegex(RuntimeError, "manifest"):
            runner.parse_manifest_dump(text)

    def test_instrumentation_target_is_only_androids_target_package(self):
        cases = {
            "no target": '      E: instrumentation (line=9)\n',
            "foreign namespace only": '      E: instrumentation (line=9)\n'
                                      '        A: http://example.com/meta:targetPackage="a.app"\n',
            "unqualified only": '      E: instrumentation (line=9)\n        A: targetPackage="a.app"\n',
            "unquoted": f'      E: instrumentation (line=9)\n        A: {ANDROID}:targetPackage(0x01010021)=@0x7f010000\n',
            "two targets": f'      E: instrumentation (line=9)\n        A: {ANDROID}:targetPackage(0x01010021)="a.app"\n'
                           f'        A: {ANDROID}:targetPackage(0x01010021)="b.app"\n',
            "differing instrumentations": f'      E: instrumentation (line=9)\n        A: {ANDROID}:targetPackage(0x01010021)="a.app"\n'
                                          f'      E: instrumentation (line=12)\n        A: {ANDROID}:targetPackage(0x01010021)="b.app"\n',
            "nested instrumentation": '      E: application (line=3)\n        E: instrumentation (line=4)\n'
                                      f'          A: {ANDROID}:targetPackage(0x01010021)="a.app"\n',
        }
        for label, body in cases.items():
            with self.subTest(label), self.assertRaisesRegex(RuntimeError, "instrumentation"):
                runner.parse_manifest_dump(MANIFEST_HEAD + '    A: package="a.test"\n' + body)

    def test_matching_instrumentations_are_accepted(self):
        body = (f'      E: instrumentation (line=9)\n        A: {ANDROID}:targetPackage(0x01010021)="a.app" (Raw: "a.app")\n'
                f'      E: instrumentation (line=12)\n        A: {ANDROID}:targetPackage(0x01010021)="a.app"\n')
        self.assertEqual(runner.parse_manifest_dump(MANIFEST_HEAD + '    A: package="a.test"\n' + body),
                         runner.Manifest("a.test", ("a.app",)))

    def test_any_extra_target_package_attribute_is_refused(self):
        for extra in ('        A: http://example.com/meta:targetPackage="a.app"\n',
                      '        A: targetPackage="a.app"\n'):
            body = (f'      E: instrumentation (line=9)\n        A: {ANDROID}:targetPackage(0x01010021)="a.app"\n'
                    + extra)
            with self.subTest(extra=extra), self.assertRaisesRegex(RuntimeError, "instrumentation"):
                runner.parse_manifest_dump(MANIFEST_HEAD + '    A: package="a.test"\n' + body)

    def test_badging_gives_exactly_one_package(self):
        self.assertEqual(runner.parse_badging_package(BADGING), "com.precor.treadmill.uitest")
        for bad in ("", "package: name='a.one' versionCode='1'\npackage: name='a.two'\n", "package: versionCode='1'\n"):
            with self.subTest(bad=bad), self.assertRaisesRegex(RuntimeError, "package"):
                runner.parse_badging_package(bad)

    def test_badging_and_manifest_must_agree(self):
        def fake_run(argv, **_kwargs):
            out = BADGING if "badging" in argv else APP_DUMP.replace("com.precor.treadmill.uitest", "com.precor.treadmill")
            return mock.Mock(stdout=out.encode())
        with mock.patch.object(runner, "aapt2_path", return_value=Path("/sdk/aapt2")), \
                mock.patch.object(runner, "run", side_effect=fake_run):
            with self.assertRaisesRegex(RuntimeError, "disagree"):
                runner.read_manifest(Path("app.apk"), "adb")

    def test_read_manifest_uses_both_dumps(self):
        def fake_run(argv, **_kwargs):
            return mock.Mock(stdout=(BADGING if "badging" in argv else APP_DUMP).encode())
        with mock.patch.object(runner, "aapt2_path", return_value=Path("/sdk/aapt2")), \
                mock.patch.object(runner, "run", side_effect=fake_run) as run:
            self.assertEqual(runner.read_manifest(Path("app.apk"), "adb"), runner.Manifest(runner.PACKAGE, ()))
        self.assertEqual(sorted(call.args[0][1] for call in run.call_args_list), ["dump", "dump"])
        self.assertEqual(sorted(call.args[0][2] for call in run.call_args_list), ["badging", "xmltree"])

    def test_identities_are_the_uitest_build(self):
        self.assertEqual(runner.PACKAGE, "com.precor.treadmill.uitest")
        self.assertEqual(runner.TEST_PACKAGE, "com.precor.treadmill.uitest.test")
        self.assertTrue(runner.TEST_RUNNER.startswith("com.precor.treadmill.uitest.test/"))

    def test_debug_app_in_the_test_slot_is_refused_with_no_install(self):
        """A valid uiTest app plus a real-capable app as the "test" APK must install nothing."""
        self.assert_refused(app=("com.precor.treadmill.uitest", (), True),
                            test=("com.precor.treadmill", (), False), why="test APK")

    def test_the_uitest_app_in_the_test_slot_is_refused(self):
        self.assert_refused(app=("com.precor.treadmill.uitest", (), True),
                            test=("com.precor.treadmill.uitest", (), True), why="test APK")

    def test_test_apk_targeting_another_package_is_refused(self):
        self.assert_refused(app=("com.precor.treadmill.uitest", (), True),
                            test=("com.precor.treadmill.uitest.test", ("com.precor.treadmill",), False), why="test APK")

    def test_wrongly_identified_app_carrying_the_marker_is_refused(self):
        self.assert_refused(app=("com.precor.treadmill", (), True), test=None, why="not the uiTest app")

    def test_uitest_identity_without_the_marker_is_refused(self):
        self.assert_refused(app=("com.precor.treadmill.uitest", (), False), test=None, why="fake board")

    def test_app_with_instrumentation_is_refused(self):
        self.assert_refused(app=("com.precor.treadmill.uitest", ("com.precor.treadmill.uitest",), True), test=None,
                            why="not the uiTest app")

    def test_a_file_that_is_not_an_apk_is_refused(self):
        with tempfile.TemporaryDirectory() as directory:
            junk = Path(directory) / "app.apk"
            junk.write_bytes(b"not a zip")
            with mock.patch.object(runner, "read_manifest", return_value=runner.Manifest(runner.PACKAGE, ())), \
                    mock.patch.object(runner, "adb") as adb:
                with self.assertRaisesRegex(RuntimeError, "fake board"):
                    runner.install_and_prepare("adb", 5582, junk, None, 1)
            adb.assert_not_called()

    def test_validated_private_copies_are_what_gets_installed(self):
        with tempfile.TemporaryDirectory() as directory:
            base = Path(directory)
            app = make_apk(base / "app.apk", marker=True)
            test = make_apk(base / "test.apk", marker=False)
            manifests = {app.read_bytes(): runner.Manifest(runner.PACKAGE, ()),
                         test.read_bytes(): runner.Manifest(runner.TEST_PACKAGE, (runner.PACKAGE,))}
            read, installed = [], []
            def reader(path, _adb):
                read.append(Path(path))
                return manifests[Path(path).read_bytes()]
            def fake_adb(_adb, _port, *args, **_kwargs):
                if args[0] == "install":
                    staged = Path(args[2])
                    installed.append((staged, staged.read_bytes(), oct(staged.parent.stat().st_mode & 0o777)))
                    app.write_bytes(b"swapped after validation")  # a later swap of the original is ignored
                return mock.Mock(stdout=b"")
            with mock.patch.object(runner, "read_manifest", side_effect=reader), \
                    mock.patch.object(runner, "adb", side_effect=fake_adb), \
                    mock.patch.object(runner, "remove_real_capable_packages"), \
                    mock.patch.object(runner, "set_preferences") as prefs:
                runner.install_and_prepare("adb", 5582, app, test, 1)
        self.assertEqual([p for p, _, _ in installed], read)
        self.assertTrue(all(p not in (app, test) for p, _, _ in installed))
        self.assertEqual([b for _, b, _ in installed], [manifests_key for manifests_key in manifests])
        self.assertTrue(all(mode == "0o700" for _, _, mode in installed))
        self.assertEqual(prefs.call_args.args[2], runner.preferences_bytes())
        self.assertFalse(any(p.exists() for p, _, _ in installed), "staging directory left behind")

    def test_old_real_capable_packages_are_removed_on_the_test_avd(self):
        calls = []
        def fake_adb(_adb, port, *args, **_kwargs):
            calls.append((runner.serial(port), args))
            if args[:3] == ("emu", "avd", "name"):
                return mock.Mock(stdout=b"treddy_local_test\nOK\n")
            if args[:3] == ("shell", "pm", "list"):
                return mock.Mock(stdout=b"package:com.precor.treadmill\npackage:com.precor.treadmill.uitest\n"
                                        b"package:com.precor.treadmill.test\n")
            return mock.Mock(stdout=b"Success\n")
        with mock.patch.object(runner, "adb", side_effect=fake_adb):
            removed = runner.remove_real_capable_packages("adb", 5582, 1)
        self.assertEqual(removed, ["com.precor.treadmill", "com.precor.treadmill.test"])
        uninstalls = [(dev, args) for dev, args in calls if args[0] == "uninstall"]
        self.assertEqual(uninstalls, [("emulator-5582", ("uninstall", "com.precor.treadmill")),
                                      ("emulator-5582", ("uninstall", "com.precor.treadmill.test"))])
        self.assertTrue(all(dev == "emulator-5582" for dev, _ in calls))

    def test_nothing_to_remove_issues_no_uninstall(self):
        def fake_adb(_adb, _port, *args, **_kwargs):
            if args[:3] == ("emu", "avd", "name"):
                return mock.Mock(stdout=b"treddy_local_test\nOK\n")
            return mock.Mock(stdout=b"package:com.precor.treadmill.uitest\npackage:com.precor.treadmill.uitest.test\n")
        with mock.patch.object(runner, "adb", side_effect=fake_adb) as adb:
            self.assertEqual(runner.remove_real_capable_packages("adb", 5582, 1), [])
        self.assertFalse(any(call.args[2] == "uninstall" for call in adb.call_args_list))

    def test_removal_is_refused_on_any_other_device(self):
        def fake_adb(_adb, _port, *args, **_kwargs):
            if args[:3] == ("emu", "avd", "name"):
                return mock.Mock(stdout=b"someone_else\nOK\n")
            return mock.Mock(stdout=b"package:com.precor.treadmill\n")
        with mock.patch.object(runner, "adb", side_effect=fake_adb) as adb:
            with self.assertRaisesRegex(RuntimeError, "expected AVD"):
                runner.remove_real_capable_packages("adb", 5584, 1)
        self.assertEqual([call.args[2:5] for call in adb.call_args_list], [("emu", "avd", "name")])

    def test_removal_is_refused_when_the_device_does_not_answer_as_an_emulator(self):
        with mock.patch.object(runner, "adb", side_effect=subprocess.CalledProcessError(1, "adb")) as adb:
            with self.assertRaises((RuntimeError, subprocess.CalledProcessError)):
                runner.remove_real_capable_packages("adb", 5582, 1)
        self.assertEqual(adb.call_count, 1)

    def test_install_removes_old_packages_after_validation_and_before_installing(self):
        order = []
        with tempfile.TemporaryDirectory() as directory:
            app = make_apk(Path(directory) / "app.apk", marker=True)
            with mock.patch.object(runner, "read_manifest", return_value=runner.Manifest(runner.PACKAGE, ())), \
                    mock.patch.object(runner, "remove_real_capable_packages", side_effect=lambda *a: order.append("remove")), \
                    mock.patch.object(runner, "adb", side_effect=lambda _a, _p, *args, **_k: order.append(args[0]) or mock.Mock(stdout=b"")), \
                    mock.patch.object(runner, "set_preferences"):
                runner.install_and_prepare("adb", 5582, app, None, 1)
        self.assertEqual(order[:2], ["remove", "install"])

    def assert_refused(self, app, test, why):
        """app/test: (manifest package, instrumentation targets, carries the marker), or None for no test APK."""
        with tempfile.TemporaryDirectory() as directory:
            base = Path(directory)
            specs = {}
            app_path = make_apk(base / "app.apk", marker=app[2], tag=b"app")
            specs[b"app"] = runner.Manifest(app[0], app[1])
            test_path = None
            if test is not None:
                test_path = make_apk(base / "test.apk", marker=test[2], tag=b"test")
                specs[b"test"] = runner.Manifest(test[0], test[1])
            def reader(path, _adb):
                with zipfile.ZipFile(path) as apk:
                    return specs[apk.read("tag")]
            with mock.patch.object(runner, "read_manifest", side_effect=reader), \
                    mock.patch.object(runner, "adb") as adb, mock.patch.object(runner, "set_preferences") as prefs:
                with self.assertRaisesRegex(RuntimeError, why):
                    runner.install_and_prepare("adb", 5582, app_path, test_path, 1)
            self.assertEqual(adb.call_count, 0, "an adb command ran before validation finished")
            prefs.assert_not_called()

    def test_preferences_are_independently_decodable(self):
        encoded = runner.preferences_bytes()
        self.assertEqual(decode_preferences(encoded), {
            "voice_input_enabled": False,
            "microphone_permission_requested": True,
        })

    def test_instrumentation_requires_ok_count_and_minus_one_code(self):
        good = "INSTRUMENTATION_STATUS: numtests=2\nOK (2 tests)\nINSTRUMENTATION_CODE: -1\n"
        self.assertEqual(runner.parse_instrumentation(good), 2)
        for bad in ("OK (2 tests)\nINSTRUMENTATION_CODE: 0", "FAILURES!!!\nINSTRUMENTATION_CODE: -1",
                    "INSTRUMENTATION_CODE: -1", "OK (0 tests)\nINSTRUMENTATION_CODE: -1"):
            with self.assertRaisesRegex(RuntimeError, "instrumentation"):
                runner.parse_instrumentation(bad)

    def test_instrumentation_allows_passing_test_names_with_failure_words(self):
        output = ("INSTRUMENTATION_STATUS: test=handlesConnectionFailure\n"
                  "INSTRUMENTATION_STATUS: test=recoversFromCrash\n"
                  "INSTRUMENTATION_STATUS: test=showsExceptionMessage\n"
                  "OK (3 tests)\nINSTRUMENTATION_CODE: -1\n")
        self.assertEqual(runner.parse_instrumentation(output), 3)

    def test_instrumentation_rejects_actual_protocol_failure_summary(self):
        output = ("INSTRUMENTATION_RESULT: shortMsg=java.lang.RuntimeException: app crashed\n"
                  "OK (1 test)\nINSTRUMENTATION_CODE: -1\n")
        with self.assertRaisesRegex(RuntimeError, "instrumentation"):
            runner.parse_instrumentation(output)

    def test_start_checks_console_and_adb_ports_before_launch(self):
        with mock.patch.object(runner, "check_port_free") as check:
            runner.check_emulator_ports_free(5582)
        self.assertEqual([call.args[0] for call in check.call_args_list], [5582, 5583])

    def test_start_holds_job_lock_before_boot_verification_and_profile_mutation(self):
        active = []
        @contextlib.contextmanager
        def lock(path, _timeout):
            if path == runner.lifecycle_lock(5582):
                self.assertIn(runner.job_lock(), active)
            active.append(path)
            try:
                yield
            finally:
                active.remove(path)
        child = mock.Mock()
        child.poll.return_value = 0
        config = runner.Config(Path("/sdk"), Path("/vgl"), 5582)
        def launch(*_args, **_kwargs):
            self.assertIn(runner.job_lock(), active)
            return child
        def verify(*_args, **_kwargs):
            self.assertIn(runner.job_lock(), active)
        with mock.patch.object(runner, "file_lock", side_effect=lock), \
                mock.patch.object(runner, "check_emulator_ports_free"), \
                mock.patch.object(runner, "emulator_command", return_value=({}, ["qemu"])), \
                mock.patch.object(runner.subprocess, "Popen", side_effect=launch), \
                mock.patch.object(runner, "verify_device", side_effect=verify), \
                mock.patch.object(runner, "apply_display_profile"), \
                mock.patch.object(runner, "stop_owned"):
            runner.execute_start(config, 1)

    def test_start_releases_job_lock_while_owned_emulator_stays_warm(self):
        active = []
        @contextlib.contextmanager
        def lock(path, _timeout):
            active.append(path)
            try:
                yield
            finally:
                active.remove(path)
        child = mock.Mock()
        child.poll.side_effect = [None, 0]
        config = runner.Config(Path("/sdk"), Path("/vgl"), 5582)
        def warm_sleep(_seconds):
            self.assertNotIn(runner.job_lock(), active)
        with mock.patch.object(runner, "file_lock", side_effect=lock), \
                mock.patch.object(runner, "check_emulator_ports_free"), \
                mock.patch.object(runner, "emulator_command", return_value=({}, ["qemu"])), \
                mock.patch.object(runner.subprocess, "Popen", return_value=child), \
                mock.patch.object(runner, "verify_device"), \
                mock.patch.object(runner, "apply_display_profile"), \
                mock.patch.object(runner, "stop_owned"), \
                mock.patch.object(runner.time, "sleep", side_effect=warm_sleep):
            runner.execute_start(config, 1)

    def test_successful_test_still_force_stops(self):
        result = mock.Mock(stdout=b"OK (2 tests)\nINSTRUMENTATION_CODE: -1\n")
        with tempfile.TemporaryDirectory() as directory:
            app, test = Path(directory) / "app.apk", Path(directory) / "test.apk"
            app.touch()
            test.touch()
            with mock.patch.object(runner, "file_lock", return_value=contextlib.nullcontext()), \
                    mock.patch.object(runner, "require_lifecycle_owner"), \
                    mock.patch.object(runner, "verify_device"), \
                    mock.patch.object(runner, "install_and_prepare") as install, \
                    mock.patch.object(runner, "adb", return_value=result) as adb:
                count = runner.execute_test(runner.Config(Path("/sdk"), Path("/vgl"), 5582), app, test, None, 1)
        self.assertEqual(count, 2)
        self.assertEqual(install.call_args.args[2:4], (app, test))
        self.assertEqual(adb.call_args_list[-1].args[2:5], ("shell", "am", "force-stop"))

    def test_test_timeout_still_force_stops(self):
        events = []
        def fake_adb(_adb, _port, *args, **_kwargs):
            if args[:3] == ("shell", "am", "force-stop"):
                events.append("force-stop")
                return mock.Mock(stdout=b"")
            raise TimeoutError("instrumentation timed out")
        with tempfile.TemporaryDirectory() as directory:
            app, test = Path(directory) / "app.apk", Path(directory) / "test.apk"
            app.touch(); test.touch()
            with mock.patch.object(runner, "file_lock", return_value=contextlib.nullcontext()), \
                    mock.patch.object(runner, "require_lifecycle_owner"), \
                    mock.patch.object(runner, "verify_device"), \
                    mock.patch.object(runner, "install_and_prepare"), \
                    mock.patch.object(runner, "adb", side_effect=fake_adb):
                with self.assertRaisesRegex(TimeoutError, "instrumentation"):
                    runner.execute_test(runner.Config(Path("/sdk"), Path("/vgl"), 5582), app, test, None, 1)
        self.assertEqual(events, ["force-stop"])

    def test_view_device_timeout_still_force_stops(self):
        events = []
        def fake_adb(_adb, _port, *args, **_kwargs):
            if args[:3] == ("shell", "am", "force-stop"):
                events.append("force-stop")
                return mock.Mock(stdout=b"")
            if args == ("get-state",):
                raise TimeoutError("device died")
            return mock.Mock(stdout=b"")
        with tempfile.TemporaryDirectory() as directory:
            app = Path(directory) / "app.apk"; app.touch()
            with mock.patch.object(runner, "file_lock", return_value=contextlib.nullcontext()), \
                    mock.patch.object(runner, "require_lifecycle_owner"), \
                    mock.patch.object(runner, "verify_device"), \
                    mock.patch.object(runner, "install_and_prepare") as install, \
                    mock.patch.object(runner, "adb", side_effect=fake_adb):
                with self.assertRaisesRegex(TimeoutError, "device died"):
                    runner.execute_view(runner.Config(Path("/sdk"), Path("/vgl"), 5582), app, 1)
        self.assertEqual(install.call_args.args[2:4], (app, None))
        self.assertEqual(events, ["force-stop"])

    def test_avd_protocol_trailer_is_not_part_of_the_avd_name(self):
        self.assertEqual(runner.avd_name_from_output(b"treddy_local_test\nOK\r\n"), "treddy_local_test")

    def test_global_avd_owner_lock_is_shared_across_ports(self):
        self.assertEqual(runner.avd_owner_lock(), runner.CACHE / "avd-owner.lock")
        self.assertNotEqual(runner.lifecycle_lock(5582), runner.lifecycle_lock(5584))

    def test_preferences_write_uses_one_quoted_remote_shell_command(self):
        payload = b"prefs"
        readback = mock.Mock(stdout=payload)
        with mock.patch.object(runner, "adb", return_value=readback) as adb:
            runner.set_preferences("adb", 5582, payload)
        write = adb.call_args_list[0].args
        self.assertEqual(write[2], "shell")
        self.assertEqual(len(write[3:]), 1)
        self.assertIn("run-as com.precor.treadmill.uitest sh -c", write[3])
        self.assertIn("cat > files/datastore/server_prefs.preferences_pb", write[3])

    def test_preferences_readback_mismatch_is_rejected(self):
        with mock.patch.object(runner, "adb", side_effect=[mock.Mock(stdout=b""), mock.Mock(stdout=b"wrong")]):
            with self.assertRaisesRegex(RuntimeError, "readback"):
                runner.set_preferences("adb", 5582, b"expected")

    def test_adb_always_uses_exact_emulator_serial_argv(self):
        completed = mock.Mock()
        with mock.patch.object(runner.subprocess, "run", return_value=completed) as run:
            self.assertIs(runner.adb("/sdk/adb", 5582, "shell", "getprop", "x"), completed)
        self.assertEqual(run.call_args.args[0], ["/sdk/adb", "-s", "emulator-5582", "shell", "getprop", "x"])

    def test_verify_device_rejects_wrong_avd_and_software_renderer(self):
        with mock.patch.object(runner, "adb", return_value=mock.Mock(stdout=b"someone_else\nOK\n")):
            with self.assertRaisesRegex(RuntimeError, "expected AVD"):
                runner.verify_device("adb", 5582, .1)
        responses = [mock.Mock(stdout=b"treddy_local_test\nOK\n"), mock.Mock(stdout=b"1"),
                     mock.Mock(stdout=b"GLES: llvmpipe")]
        with mock.patch.object(runner, "adb", side_effect=responses):
            with self.assertRaisesRegex(RuntimeError, "hardware rendering"):
                runner.verify_device("adb", 5582, .1)

    def test_main_converts_sigterm_interrupt_to_clean_exit_after_job_finally(self):
        with mock.patch.object(runner, "execute_test", side_effect=KeyboardInterrupt), \
                mock.patch.object(runner.signal, "signal", return_value=runner.signal.SIG_DFL) as signal:
            self.assertEqual(runner.main(["test", "--app-apk", "/tmp/app.apk", "--test-apk", "/tmp/test.apk"]), 130)
        self.assertEqual(signal.call_args_list[0].args[0], runner.signal.SIGTERM)
        self.assertEqual(signal.call_args_list[-1].args, (runner.signal.SIGTERM, runner.signal.SIG_DFL))

    def test_display_profile_resets_size_sets_density_and_verifies_readback(self):
        responses = [mock.Mock(stdout=b""), mock.Mock(stdout=b""),
                     mock.Mock(stdout=b"Physical size: 1280x800\n"),
                     mock.Mock(stdout=b"Physical density: 320\nOverride density: 160\n")]
        with mock.patch.object(runner, "adb", side_effect=responses) as adb:
            runner.apply_display_profile("adb", runner.Config(Path("/sdk"), Path("/vgl"), 5582, "fast"), 1)
        self.assertEqual([call.args[2:] for call in adb.call_args_list], [
            ("shell", "wm", "size", "reset"), ("shell", "wm", "density", "160"),
            ("shell", "wm", "size"), ("shell", "wm", "density"),
        ])

    def test_full_display_profile_accepts_matching_physical_density_without_override(self):
        responses = [mock.Mock(stdout=b""), mock.Mock(stdout=b""),
                     mock.Mock(stdout=b"Physical size: 2560x1600\n"),
                     mock.Mock(stdout=b"Physical density: 320\n")]
        with mock.patch.object(runner, "adb", side_effect=responses):
            runner.apply_display_profile("adb", runner.Config(Path("/sdk"), Path("/vgl"), 5582, "full"), 1)

    def test_display_profile_rejects_wrong_physical_size(self):
        responses = [mock.Mock(stdout=b""), mock.Mock(stdout=b""),
                     mock.Mock(stdout=b"Physical size: 1920x1080\n"),
                     mock.Mock(stdout=b"Physical density: 320\nOverride density: 160\n")]
        with mock.patch.object(runner, "adb", side_effect=responses):
            with self.assertRaisesRegex(RuntimeError, "display profile"):
                runner.apply_display_profile("adb", runner.Config(Path("/sdk"), Path("/vgl"), 5582, "fast"), 1)


def make_apk(path, marker, tag=b""):
    with zipfile.ZipFile(path, "w") as apk:
        apk.writestr("classes.dex", b"dex" + tag)
        apk.writestr("tag", tag)
        if marker:
            apk.writestr(runner.FAKE_BOARD_MARKER, b"fake board")
    return path


def dump(package, targets=()):
    lines = ["N: android=http://schemas.android.com/apk/res/android (line=2)", "  E: manifest (line=2)",
             f'    A: package="{package}" (Raw: "{package}")', "      E: application (line=9)"]
    for target in targets:
        lines += ["      E: instrumentation (line=9)",
                  "        A: http://schemas.android.com/apk/res/android:targetPackage(0x01010021)="
                  f'"{target}" (Raw: "{target}")']
    return "\n".join(lines) + "\n"


ANDROID = "http://schemas.android.com/apk/res/android"
MANIFEST_HEAD = "N: android=http://schemas.android.com/apk/res/android (line=2)\n  E: manifest (line=2)\n"
BADGING = ("package: name='com.precor.treadmill.uitest' versionCode='1' versionName='1.0' "
           "platformBuildVersionName='15' platformBuildVersionCode='35' compileSdkVersion='35'\n"
           "minSdkVersion:'28'\ntargetSdkVersion:'35'\n")

# Real `aapt2 dump xmltree --file AndroidManifest.xml` output (trimmed) for the two uiTest APKs.
APP_DUMP = """N: android=http://schemas.android.com/apk/res/android (line=2)
  E: manifest (line=2)
    A: http://schemas.android.com/apk/res/android:versionCode(0x0101021b)=1
    A: http://schemas.android.com/apk/res/android:versionName(0x0101021c)="1.0" (Raw: "1.0")
    A: package="com.precor.treadmill.uitest" (Raw: "com.precor.treadmill.uitest")
    A: platformBuildVersionCode=35
      E: uses-sdk (line=7)
        A: http://schemas.android.com/apk/res/android:minSdkVersion(0x0101020c)=28
      E: application (line=40)
        A: http://schemas.android.com/apk/res/android:name(0x01010003)="com.precor.treadmill.TreadmillApp" (Raw: "com.precor.treadmill.TreadmillApp")
"""
TEST_DUMP = """N: android=http://schemas.android.com/apk/res/android (line=2)
  E: manifest (line=2)
    A: package="com.precor.treadmill.uitest.test" (Raw: "com.precor.treadmill.uitest.test")
    A: platformBuildVersionCode=35
      E: uses-sdk (line=5)
        A: http://schemas.android.com/apk/res/android:minSdkVersion(0x0101020c)=28
      E: instrumentation (line=9)
        A: http://schemas.android.com/apk/res/android:label(0x01010001)="Tests for com.precor.treadmill.uitest" (Raw: "Tests for com.precor.treadmill.uitest")
        A: http://schemas.android.com/apk/res/android:name(0x01010003)="androidx.test.runner.AndroidJUnitRunner" (Raw: "androidx.test.runner.AndroidJUnitRunner")
        A: http://schemas.android.com/apk/res/android:targetPackage(0x01010021)="com.precor.treadmill.uitest" (Raw: "com.precor.treadmill.uitest")
      E: application (line=24)
          E: activity (line=27)
            A: http://schemas.android.com/apk/res/android:name(0x01010003)="androidx.test.core.app.InstrumentationActivityInvoker$BootstrapActivity" (Raw: "androidx.test.core.app.InstrumentationActivityInvoker$BootstrapActivity")
"""


def read_varint(data, index):
    value = shift = 0
    while True:
        byte = data[index]
        index += 1
        value |= (byte & 127) << shift
        if not byte & 128:
            return value, index
        shift += 7


def decode_preferences(data):
    result, index = {}, 0
    while index < len(data):
        self_field, index = read_varint(data, index)
        assert self_field == 10
        length, index = read_varint(data, index)
        entry, index = data[index:index + length], index + length
        key_len = entry[1]
        key = entry[2:2 + key_len].decode()
        value_index = 2 + key_len
        assert entry[value_index] == 18
        value_len = entry[value_index + 1]
        value = entry[value_index + 2:value_index + 2 + value_len]
        if value[0] == 42:
            result[key] = value[2:].decode()
        else:
            assert value[:2] in (b"\x08\x00", b"\x08\x01")
            result[key] = bool(value[1])
    return result


if __name__ == "__main__":
    unittest.main()
