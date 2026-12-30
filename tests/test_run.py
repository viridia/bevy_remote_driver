import contextlib
import io
import json
import os
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

from bevy_remote_driver import Driver, Stages, step
from bevy_remote_driver.run import (
    PlanError,
    arguments,
    choose,
    chosen,
    display_awake,
    duration,
    environment,
    failed_step,
    load,
    main,
    plans_in,
)


class Recorder:
    """Stands in for a `Driver`, recording the steps a plan calls."""

    def __init__(self):
        self.calls = []

    def __getattr__(self, name):
        return lambda *args, **kwargs: self.calls.append((name, args, kwargs))


class Loading(unittest.TestCase):
    def setUp(self):
        self.folder = tempfile.TemporaryDirectory()
        self.dir = Path(self.folder.name)

    def tearDown(self):
        self.folder.cleanup()

    def write(self, name, text):
        path = self.dir / name
        path.write_text(text)
        return path

    def test_a_json_plan_runs_its_steps(self):
        steps = [{"click": "Menu/Start", "hold": 3}, {"absent": "Panel"}]
        plan = self.write("plan.json", json.dumps({"bin": "app", "steps": steps}))
        target, package, features, run, driver_class, tags, stages = load(plan)
        self.assertEqual((target, package, features), (("bin", "app"), None, None))
        self.assertIs(driver_class, Driver)
        self.assertEqual((tags, stages), ([], None))
        driver = Recorder()
        run(driver)
        self.assertEqual(
            driver.calls,
            [("click", ("Menu/Start",), {"hold": 3}), ("absent", ("Panel",), {})],
        )

    def test_a_json_step_names_exactly_one_step(self):
        steps = [{"click": "A", "absent": "B"}]
        plan = self.write("plan.json", json.dumps({"example": "app", "steps": steps}))
        _, _, _, run, *_ = load(plan)
        with self.assertRaisesRegex(PlanError, "names 2 steps"):
            run(Recorder())

    def test_a_python_plan_names_its_target(self):
        plan = self.write(
            "plan.py",
            'EXAMPLE = "app"\nPACKAGE = "pkg"\nFEATURES = ["f"]\nTAGS = ["slow"]\n'
            'def run(driver):\n    driver.present("Menu")\n',
        )
        target, package, features, run, driver_class, tags, stages = load(plan)
        self.assertEqual((target, package, features), (("example", "app"), "pkg", ["f"]))
        self.assertIs(driver_class, Driver)
        self.assertEqual((tags, stages), (["slow"], None))
        driver = Recorder()
        run(driver)
        self.assertEqual(driver.calls, [("present", ("Menu",), {})])

    def test_a_python_plan_names_a_driver_from_a_module_beside_it(self):
        self.write(
            "_game_driver.py",
            "from bevy_remote_driver import Driver\nclass GameDriver(Driver):\n    pass\n",
        )
        plan = self.write(
            "plan.py",
            'from _game_driver import GameDriver\nBIN = "app"\nDRIVER = GameDriver\n'
            "def run(driver):\n    pass\n",
        )
        *_, driver_class, _, _ = load(plan)
        self.assertEqual(driver_class.__name__, "GameDriver")
        self.assertTrue(issubclass(driver_class, Driver))

    def test_a_driver_that_is_not_a_subclass_is_refused(self):
        plan = self.write(
            "plan.py",
            'BIN = "app"\nclass Other:\n    pass\nDRIVER = Other\ndef run(driver):\n    pass\n',
        )
        with self.assertRaisesRegex(PlanError, "not a subclass"):
            load(plan)

    def test_a_plan_names_exactly_one_target(self):
        both = self.write("both.json", json.dumps({"bin": "a", "example": "b", "steps": []}))
        neither = self.write("neither.py", "def run(driver):\n    pass\n")
        for plan in (both, neither):
            with self.assertRaisesRegex(PlanError, "exactly one"):
                load(plan)

    def test_a_python_plan_that_does_not_load_is_refused(self):
        plan = self.write("broken.py", "import no_such_module\n")
        with self.assertRaisesRegex(PlanError, "did not load"):
            load(plan)

    def test_a_plan_without_its_steps_is_refused(self):
        for name, text, message in (
            ("broken.json", "{", "not valid JSON"),
            ("list.json", "[]", "list of `steps`"),
            ("none.json", '{"bin": "app"}', "list of `steps`"),
            ("none.py", 'BIN = "app"\n', "defines no `run"),
        ):
            with self.subTest(name), self.assertRaisesRegex(PlanError, message):
                load(self.write(name, text))

    def test_a_missing_plan_is_refused(self):
        with self.assertRaisesRegex(PlanError, "no plan"):
            load(self.dir / "missing.py")

    def test_a_directory_stands_for_its_plans_in_name_order(self):
        for name in ("b.py", "a.json", "notes.txt", "_game_driver.py"):
            self.write(name, "")
        self.assertEqual(plans_in([self.dir]), [self.dir / "a.json", self.dir / "b.py"])

    def test_a_plan_given_twice_is_listed_once(self):
        for name in ("a.json", "b.py"):
            self.write(name, "")
        # Named beside its directory, and again by another spelling of its path.
        again = self.dir / "." / "b.py"
        self.assertEqual(
            plans_in([self.dir, self.dir / "b.py", again]),
            [self.dir / "a.json", self.dir / "b.py"],
        )

    def test_tags_are_a_list_of_strings(self):
        plan = self.write("plan.json", json.dumps({"bin": "app", "tags": "slow", "steps": []}))
        with self.assertRaisesRegex(PlanError, "list of strings"):
            load(plan)


class Choosing(unittest.TestCase):
    def test_every_plan_runs_with_no_tags_chosen(self):
        self.assertTrue(chosen([], False, [], []))
        self.assertTrue(chosen(["slow"], False, [], []))

    def test_only_runs_plans_with_one_of_its_tags(self):
        self.assertTrue(chosen(["physics", "editor"], False, ["editor", "ui"], []))
        self.assertFalse(chosen(["physics"], False, ["editor"], []))

    def test_exclude_skips_plans_with_any_of_its_tags(self):
        self.assertFalse(chosen(["physics", "slow"], False, [], ["slow"]))

    def test_paths_may_follow_the_tags(self):
        args = arguments(["plans", "-x", "editor", "plans/properties.py", "-t", "slow"])
        self.assertEqual(args.paths, ["plans", "plans/properties.py"])
        self.assertEqual((args.tag, args.exclude), (["slow"], ["editor"]))

    def test_a_named_plan_runs_whatever_the_tags(self):
        # `plans -x editor plans/properties.py`: the directory's editor plans are skipped, and the
        # one named runs.
        self.assertTrue(chosen(["editor"], True, [], ["editor"]))
        self.assertTrue(chosen([], True, ["physics"], []))
        self.assertTrue(chosen(["manual"], True, ["perf"], ["manual"]))

    def test_manual_runs_only_when_named_or_chosen(self):
        self.assertFalse(chosen(["manual"], False, [], []))
        self.assertTrue(chosen(["manual"], True, [], []))
        self.assertTrue(chosen(["manual"], False, ["manual"], []))
        self.assertFalse(chosen(["manual", "perf"], False, ["perf"], []))


class ChoosingStages(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.dir = Path(folder.name)
        self.write(
            "actors",
            '@stage("goals", "smoke")\ndef check_wander(driver):\n    pass\n'
            '@stage("goals")\ndef check_park(driver):\n    pass\n'
            '@stage("doors")\ndef check_gate(driver):\n    pass\n',
        )
        self.write(
            "species",
            'TAGS = ["manual"]\n@stage("species")\ndef check_wolves(driver):\n    pass\n',
        )
        self.write("terrain", 'TAGS = ["editor"]\n')

    def write(self, name, body):
        head = 'from bevy_remote_driver import Stages\nBIN = "app"\ndef run(driver):\n    pass\n'
        stages = "stage = Stages()\n" if "@stage" in body else ""
        (self.dir / f"{name}.py").write_text(head + stages + body)

    def choose(self, only=(), exclude=(), named=()):
        """The stages chosen of each plan that runs."""
        paths = {(self.dir / f"{name}.py").resolve() for name in named}
        running, _ = choose(plans_in([self.dir]), paths, list(only), list(exclude))
        return {path.stem: picked for path, picked in running}

    def test_every_stage_runs_with_no_tags_chosen(self):
        self.assertEqual(self.choose(), {"actors": ["wander", "park", "gate"], "terrain": None})

    def test_a_stage_runs_with_any_tag_chosen(self):
        self.assertEqual(self.choose(["smoke"]), {"actors": ["wander"]})
        self.assertEqual(self.choose(["smoke", "goals"]), {"actors": ["wander", "park"]})
        self.assertEqual(self.choose(["smoke", "doors"]), {"actors": ["wander", "gate"]})

    def test_exclude_skips_stages(self):
        self.assertEqual(self.choose(exclude=["goals", "editor"]), {"actors": ["gate"]})

    def test_a_stage_is_chosen_by_its_name(self):
        self.assertEqual(self.choose(["park"]), {"actors": ["park"]})
        # Its plan is `manual`, which its area's tag does not override.
        self.assertEqual(self.choose(["wolves"]), {"species": ["wolves"]})
        self.assertEqual(self.choose(["species"]), {})

    def test_a_named_plan_runs_every_stage(self):
        chosen = self.choose(["smoke"], named=["actors", "terrain"])
        self.assertEqual(chosen, {"actors": ["wander", "park", "gate"], "terrain": None})

    def test_a_tag_that_nothing_has_is_refused(self):
        with self.assertRaisesRegex(PlanError, "the tag gaols"):
            self.choose(["smoke", "gaols"])

    def test_a_plan_that_does_not_load_runs_whatever_the_tags(self):
        self.write("broken", "import no_such_module\n")
        self.assertEqual(self.choose(["smoke"]), {"actors": ["wander"], "broken": None})


class RunningStages(unittest.TestCase):
    def test_only_the_stages_chosen_run_each_after_before(self):
        class Fresh(Stages):
            def before(self, driver):
                driver.reset()

        stage = Fresh()
        for name in ("a", "b", "c"):

            def check(driver, name=name):
                driver.click(name)

            check.__name__ = f"check_{name}"
            stage("area")(check)
        stage.chosen = ["a", "c"]
        driver = Recorder()
        stage.run(driver)
        self.assertEqual(
            [(name, *args) for name, args, _ in driver.calls],
            [
                ("caption", "a"),
                ("reset",),
                ("click", "a"),
                ("caption", "c"),
                ("reset",),
                ("click", "c"),
            ],
        )
        self.assertEqual([name for name, _ in stage.times], ["a", "c"])

    def test_a_stage_needs_a_tag_and_a_name_of_its_own(self):
        stage = Stages()

        def check_a(driver):
            pass

        with self.assertRaisesRegex(TypeError, "names its tags"):
            stage()
        with self.assertRaisesRegex(TypeError, "names its tags"):
            stage(check_a)
        stage("area")(check_a)
        with self.assertRaisesRegex(ValueError, "two stages"):
            stage("area")(check_a)


class Failures(unittest.TestCase):
    def test_a_failure_names_its_step_and_caption(self):
        driver = SimpleNamespace(steps=["present('A')", "click('B')"], current_caption=None)
        plan = Path("plan.json")
        self.assertEqual(failed_step(driver, plan, None), ["step 2: click('B')"])
        driver.current_caption = "the menu"
        self.assertEqual(
            failed_step(driver, plan, None), ["step 2: click('B')", "caption: the menu"]
        )


class StubDriver:
    """A driver with no app behind it, for running a plan through `main`."""

    def __init__(self):
        self.steps = []
        self.screenshots = []
        self.current_caption = None

    @step
    def click(self, target):
        pass

    @step
    def broken(self):
        raise TypeError("no reply")


class Running(unittest.TestCase):
    def run_plans(self, **plans):
        """Runs Python plans, given as the bodies of their `run`, by `main`. Returns its exit
        status, what it printed, and the folder that held the plans."""
        app = mock.MagicMock()
        app.connect.side_effect = lambda attach: StubDriver()
        app.process.poll.return_value = None
        printed = io.StringIO()
        with tempfile.TemporaryDirectory() as folder:
            for name, body in plans.items():
                text = f'BIN = "app"\ndef run(driver):\n    {body}\n'
                (Path(folder) / f"{name}.py").write_text(text)
            with (
                mock.patch.multiple(
                    "bevy_remote_driver.run",
                    target_dir=lambda cwd: Path(folder) / "target",
                    build=lambda *args: (Path("app"), Path(folder)),
                    environment=lambda *args: {},
                    App=lambda *args: app,
                    display_awake=contextlib.nullcontext,
                    announce=mock.DEFAULT,
                ),
                contextlib.redirect_stdout(printed),
            ):
                status = main([folder])
        self.assertEqual(app.close.call_count, printed.getvalue().count("running: "))
        return status, printed.getvalue(), folder

    def test_a_failed_assert_fails_its_plan_and_the_next_one_runs(self):
        status, printed, folder = self.run_plans(
            a='driver.click("A"); assert False, "none left"', b='driver.click("B")'
        )
        self.assertEqual(status, 1)
        self.assertIn(
            f"FAILED\nafter step 1: click('A')\nat {folder}/a.py:3\n"
            "error: AssertionError: none left\n",
            printed,
        )
        self.assertNotIn("raised at", printed)
        self.assertIn("passed: 1 steps", printed)
        self.assertIn("1 of 2 plans passed", printed)

    def test_an_error_without_a_message_is_named_by_its_type(self):
        _, printed, _ = self.run_plans(a="assert False")
        self.assertIn("before any step\n", printed)
        self.assertIn("error: AssertionError\n", printed)

    def test_an_error_inside_a_step_names_the_step_and_where_it_was_raised(self):
        status, printed, folder = self.run_plans(a="driver.broken()")
        self.assertEqual(status, 1)
        self.assertIn(f"FAILED\nstep 1: broken()\nat {folder}/a.py:3\n", printed)
        self.assertIn(f"error: TypeError: no reply\nraised at {__file__}:", printed)

    def test_an_interruption_ends_the_run(self):
        status, printed, _ = self.run_plans(a="raise KeyboardInterrupt", b="pass")
        self.assertEqual(status, 130)
        self.assertIn("interrupted\nbefore any step\n", printed)
        self.assertNotIn("(2 of 2)", printed)


class Durations(unittest.TestCase):
    def test_seconds_under_a_minute_minutes_above(self):
        self.assertEqual(duration(14.34), "14.3 s")
        self.assertEqual(duration(59.94), "59.9 s")
        self.assertEqual(duration(221.4), "3 min 41 s")


class Environments(unittest.TestCase):
    def environment(self, platform, binary, inherited=None):
        rustc = SimpleNamespace(stdout="/toolchain/lib\n")
        with (
            mock.patch("sys.platform", platform),
            mock.patch("subprocess.run", return_value=rustc),
            mock.patch.dict("os.environ", inherited or {}, clear=True),
        ):
            return environment(Path(binary), Path("/package"), 1234, Path("/settings"))

    def test_linux_finds_the_dylibs_beside_a_bin_or_above_an_example(self):
        for binary in ("/target/debug/app", "/target/debug/examples/app"):
            paths = self.environment("linux", binary)["LD_LIBRARY_PATH"].split(":")
            self.assertEqual(paths[0], "/toolchain/lib")
            self.assertIn(str(Path(binary).parent / "deps"), paths)
        self.assertIn("/target/debug/deps", paths)

    def test_macos_uses_its_fallback_variable(self):
        env = self.environment("darwin", "/target/debug/app")
        self.assertIn("/target/debug/deps", env["DYLD_FALLBACK_LIBRARY_PATH"].split(":"))
        self.assertNotIn("LD_LIBRARY_PATH", env)

    def test_an_inherited_path_is_kept_last(self):
        env = self.environment("linux", "/target/debug/app", {"LD_LIBRARY_PATH": "/mine"})
        self.assertEqual(env["LD_LIBRARY_PATH"].split(":")[-1], "/mine")

    def test_another_platform_sets_no_library_path(self):
        env = self.environment("win32", "/target/debug/app")
        self.assertNotIn("LD_LIBRARY_PATH", env)
        self.assertNotIn("DYLD_FALLBACK_LIBRARY_PATH", env)


class DisplayAwake(unittest.TestCase):
    def helper(self, platform, found):
        """The command `display_awake` starts on `platform` where `which` finds the programs
        `found`, and whether it ended the helper; `None` where it started none."""
        popen = mock.MagicMock()
        with (
            mock.patch("sys.platform", platform),
            mock.patch("shutil.which", lambda name: name if name in found else None),
            mock.patch("subprocess.Popen", popen),
            mock.patch("sys.stderr"),
            display_awake(),
        ):
            pass
        if not popen.called:
            return None
        return popen.call_args.args[0], popen.return_value.terminate.called

    def test_macos_holds_caffeinate_until_the_run_ends(self):
        command, ended = self.helper("darwin", {"caffeinate"})
        self.assertEqual(command[:2], ["caffeinate", "-d"])
        self.assertEqual(command[2:], ["-w", str(os.getpid())])
        self.assertTrue(ended)

    def test_linux_inhibits_idle_through_gnome(self):
        command, ended = self.helper("linux", {"gnome-session-inhibit"})
        self.assertEqual(command[0], "gnome-session-inhibit")
        self.assertIn("idle", command)
        self.assertTrue(ended)

    def test_without_a_helper_the_run_goes_on(self):
        self.assertIsNone(self.helper("linux", set()))
        self.assertIsNone(self.helper("freebsd", {"caffeinate"}))


if __name__ == "__main__":
    unittest.main()
