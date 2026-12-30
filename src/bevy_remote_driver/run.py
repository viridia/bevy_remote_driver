"""Runs plans: for each, builds the target, launches it, runs the steps, closes it and reports.

    bevy-remote-driver [-t TAG]... [-x TAG]... <plan.json | plan.py | directory>...

A directory stands for every `.py` and `.json` file in it, except `.py` files whose name starts
with `_`, which are modules the plans import. Plans run one after another; a failed plan does not
stop the rest, and a summary follows the last report.

Tags choose among the plans a directory holds: `-t TAG` runs only plans with one of the tags
given, `-x TAG` skips plans with any of them, and a plan tagged `manual` runs only when chosen
with `-t manual`. A plan named by its path always runs, so `plans -x editor plans/scenery.py`
runs the directory's other plans and that one editor plan. The summary lists the plans skipped.

A plan of stages (`Stages`) runs those whose tags are chosen, a stage's name being one of them, so
`plans -t smoke -t combat` runs every stage tagged with either, and `plans -t guard_talks` that one
stage. Named by its path, it runs them all.

The workspace built is the one that holds the plan, from any working directory; a plan outside
any Cargo workspace builds the working directory's. A JSON plan names its `bin` or its `example`,
optionally its `package`, `tags` and `steps`. A Python plan sets `BIN` or `EXAMPLE`, optionally
`PACKAGE`, `TAGS` and `DRIVER` (a subclass of `Driver`), and defines `run(driver)`.
"""

import argparse
import contextlib
import importlib.util
import json
import os
import shutil
import socket
import subprocess
import sys
import time
import traceback
import urllib.error
from pathlib import Path

from .driver import BrpError, Driver, StepFailed
from .stages import Stages

STARTUP_SECONDS = 60
EXIT_SECONDS = 3
# The tag of plans a directory run leaves out, such as measurements and diagnostics.
MANUAL = "manual"
# The variable the dynamic linker searches, by `sys.platform`.
LIBRARY_PATH_VARIABLES = {"darwin": "DYLD_FALLBACK_LIBRARY_PATH", "linux": "LD_LIBRARY_PATH"}


class PlanError(Exception):
    pass


def cargo_dir(plan_path):
    """Where cargo runs: the plan's directory, if a `Cargo.toml` is at or above it, otherwise the
    working directory."""
    start = plan_path.resolve().parent
    if any((folder / "Cargo.toml").is_file() for folder in (start, *start.parents)):
        return start
    return Path.cwd()


def target_dir(cwd):
    """Cargo's target directory for the workspace at `cwd`, so `CARGO_TARGET_DIR` is respected."""
    result = subprocess.run(
        ["cargo", "metadata", "--format-version=1", "--no-deps"],
        check=False,
        stdout=subprocess.PIPE,
        text=True,
        cwd=cwd,
    )
    if result.returncode != 0:
        raise PlanError(f"`cargo metadata` failed in {cwd}")
    return Path(json.loads(result.stdout)["target_directory"])


def target_of(bin_name, example):
    """The plan's target as (kind, name): a binary or an example, exactly one."""
    if (bin_name is None) == (example is None):
        raise PlanError("a plan names exactly one of `bin` and `example`")
    return ("bin", bin_name) if bin_name is not None else ("example", example)


def tags_from(value):
    """A plan's tags, a list of strings."""
    if not (isinstance(value, (list, tuple)) and all(isinstance(tag, str) for tag in value)):
        raise PlanError(f"tags are a list of strings: {value!r}")
    return list(value)


def load(plan_path):
    """The plan's target, package, features, a function running its steps on a driver, the
    driver's class, the plan's tags, and its `Stages`, or `None`."""
    if not plan_path.is_file():
        raise PlanError(f"no plan at {plan_path}")
    if plan_path.suffix == ".py":
        spec = importlib.util.spec_from_file_location(plan_path.stem, plan_path)
        module = importlib.util.module_from_spec(spec)
        # So the plan imports the modules beside it, such as a project's driver.
        folder = str(plan_path.resolve().parent)
        sys.path.insert(0, folder)
        try:
            spec.loader.exec_module(module)
        except Exception as error:
            # Reported as the plan's alone, so the plans after it still run.
            raise PlanError(f"the plan did not load: {error!r}") from error
        finally:
            sys.path.remove(folder)
        driver = getattr(module, "DRIVER", Driver)
        if not (isinstance(driver, type) and issubclass(driver, Driver)):
            raise PlanError(f"`DRIVER` is not a subclass of `Driver`: {driver!r}")
        if not callable(getattr(module, "run", None)):
            raise PlanError("the plan defines no `run(driver)`")
        stages = getattr(module, "stage", None)
        return (
            target_of(getattr(module, "BIN", None), getattr(module, "EXAMPLE", None)),
            getattr(module, "PACKAGE", None),
            getattr(module, "FEATURES", None),
            module.run,
            driver,
            tags_from(getattr(module, "TAGS", [])),
            stages if isinstance(stages, Stages) else None,
        )
    try:
        plan = json.loads(plan_path.read_text())
    except ValueError as error:
        raise PlanError(f"the plan is not valid JSON: {error}") from error
    if not (isinstance(plan, dict) and isinstance(plan.get("steps"), list)):
        raise PlanError("a JSON plan is an object with a list of `steps`")
    steps = plan["steps"]

    def run(driver):
        for index, entry in enumerate(steps):
            names = [key for key in entry if getattr(getattr(Driver, key, None), "is_step", False)]
            if len(names) != 1:
                raise PlanError(f"step {index + 1} names {len(names)} steps: {json.dumps(entry)}")
            name = names[0]
            options = {key: value for key, value in entry.items() if key != name}
            getattr(driver, name)(entry[name], **options)

    target = target_of(plan.get("bin"), plan.get("example"))
    tags = tags_from(plan.get("tags", []))
    return target, plan.get("package"), plan.get("features"), run, Driver, tags, None


def build(target, package, features, cwd):
    """Builds the target in the workspace at `cwd`, and returns its binary and its package's
    directory."""
    kind, name = target
    command = ["cargo", "build", f"--{kind}", name, "--message-format=json-render-diagnostics"]
    if package:
        command += ["-p", package]
    # An example declaring `required-features` is skipped rather than refused without them, so
    # leaving these out ends at "the build produced no example named …" below.
    if features:
        command += ["--features", ",".join(features)]
    result = subprocess.run(command, check=False, stdout=subprocess.PIPE, text=True, cwd=cwd)
    if result.returncode != 0:
        raise PlanError(f"`{' '.join(command)}` failed in {cwd}")
    for line in result.stdout.splitlines():
        message = json.loads(line)
        built = message.get("target", {})
        if (
            message.get("reason") == "compiler-artifact"
            and built.get("name") == name
            and kind in built.get("kind", [])
        ):
            return Path(message["executable"]), Path(message["manifest_path"]).parent
    raise PlanError(f"the build produced no {kind} named {name}")


def free_port():
    with socket.socket() as probe:
        probe.bind(("127.0.0.1", 0))
        return probe.getsockname()[1]


def environment(binary, package_dir, port, settings_dir):
    env = dict(os.environ)
    env["BEVY_REMOTE_DRIVER_PORT"] = str(port)
    # Where Bevy looks for `assets/`, as under `cargo run`.
    env["CARGO_MANIFEST_DIR"] = str(package_dir)
    # Bevy's `preferences_dir` honours it only when absolute, which a path under Cargo's target
    # directory is (DR6.5).
    env["BEVY_SETTINGS_DIR"] = str(settings_dir)
    variable = LIBRARY_PATH_VARIABLES.get(sys.platform)
    if variable:
        # `dynamic_linking` leaves the binary without an rpath to the toolchain's libstd, or to the
        # Bevy dylib. Cargo uplifts the dylib beside a bin and one level above an example; older
        # Cargo also left it, unhashed, in `deps/` beside those, which newer Cargo does not.
        libdir = subprocess.run(
            ["rustc", "--print", "target-libdir"], stdout=subprocess.PIPE, text=True, check=True
        ).stdout.strip()
        paths = [
            libdir,
            str(binary.parent),
            str(binary.parent.parent),
            str(binary.parent / "deps"),
            str(binary.parent.parent / "deps"),
            env.get(variable),
        ]
        env[variable] = ":".join(p for p in paths if p)
    return env


class App:
    """The plan's app: launched, launched again by the `restart` step, and closed. Every launch has
    the same port, environment and settings directory, and writes to the same log."""

    def __init__(self, binary, package_dir, env, log, log_path, port):
        self.binary = binary
        self.package_dir = package_dir
        self.env = env
        self.log = log
        self.log_path = log_path
        self.port = port
        self.process = None

    def launch(self):
        self.process = subprocess.Popen(
            [self.binary],
            cwd=self.package_dir,
            env=self.env,
            stdout=self.log,
            stderr=subprocess.STDOUT,
        )

    def connect(self, attach):
        """Calls `attach` until the app answers, and returns what it returns."""
        deadline = time.monotonic() + STARTUP_SECONDS
        while time.monotonic() < deadline:
            if self.process.poll() is not None:
                raise PlanError(
                    f"the app exited during startup with code {self.process.returncode}; "
                    f"see {self.log_path}"
                )
            try:
                return attach()
            except (urllib.error.URLError, ConnectionError):
                time.sleep(0.1)
        raise PlanError(
            f"the app did not answer on port {self.port} in {STARTUP_SECONDS} s; "
            f"see {self.log_path}"
        )

    def restart(self, attach, seconds):
        """For the `restart` step, once the app has been asked to exit: waits up to `seconds` for
        it to close, launches it again, and calls `attach` once it answers."""
        try:
            self.process.wait(seconds)
        except subprocess.TimeoutExpired:
            raise StepFailed(f"the app to exit within {seconds} s", "it still running") from None
        self.log.write(f"\n--- restarted (exit code {self.process.returncode}) ---\n\n".encode())
        self.log.flush()
        self.launch()
        try:
            self.connect(attach)
        except PlanError as error:
            raise StepFailed("the app to start again", str(error)) from None

    def close(self, driver):
        if self.process.poll() is None and driver is not None and not driver.exited:
            # Whatever goes wrong, the app is killed below.
            with contextlib.suppress(Exception):
                driver.exit()
                self.process.wait(EXIT_SECONDS)
        if self.process.poll() is None:
            self.process.kill()
            self.process.wait()


def failed_step(driver, plan_path, error):
    """Which step failed: its number and text, for a Python plan the line that called it, and the
    caption in force. An error raised between steps, as by a plan's `assert`, comes `after` the
    last one, which passed."""
    frames = traceback.extract_tb(error.__traceback__) if error is not None else []
    if driver.steps:
        # `recorded` is the wrapper `step` puts around every step.
        between = error is not None and all(frame.name != "recorded" for frame in frames)
        place = "after step" if between else "step"
        lines = [f"{place} {len(driver.steps)}: {driver.steps[-1]}"]
    else:
        lines = ["before any step"]
    if plan_path.suffix == ".py":
        for frame in reversed(frames):
            if Path(frame.filename).resolve() == plan_path.resolve():
                lines.append(f"at {plan_path}:{frame.lineno}")
                break
    if driver.current_caption is not None:
        lines.append(f"caption: {driver.current_caption}")
    return lines


def described_error(plan_path, error):
    """What went wrong: what a step expected and found, or the error's message. One the driver does
    not raise itself is named by its type, since its message may be empty (a bare `assert`) or
    bare (a `KeyError`'s key), with the line that raised it where that is outside the plan."""
    if isinstance(error, StepFailed):
        return [f"expected: {error.expected}", f"found: {error.found}"]
    if isinstance(error, (BrpError, OSError)):
        return [f"error: {error}"]
    message = str(error)
    lines = [f"error: {type(error).__name__}" + (f": {message}" if message else "")]
    raised = traceback.extract_tb(error.__traceback__)[-1]
    if Path(raised.filename).resolve() != plan_path.resolve():
        lines.append(f"raised at {raised.filename}:{raised.lineno}")
    return lines


def plans_in(paths):
    """The plans named by `paths`, a directory standing for its own `.py` and `.json` files, in name
    order, less the `.py` modules named with a leading `_`. A plan given twice, as one named beside
    its directory, is listed once, where it first comes."""
    plans, seen = [], set()
    for path in map(Path, paths):
        if path.is_dir():
            found = sorted(
                p
                for p in path.iterdir()
                if p.suffix == ".json" or (p.suffix == ".py" and not p.name.startswith("_"))
            )
        else:
            found = [path]
        for plan in found:
            if plan.resolve() not in seen:
                seen.add(plan.resolve())
                plans.append(plan)
    return plans


def chosen(tags, named, only, exclude, stage=None):
    """Whether a plan with `tags`, or its stage named `stage`, runs, given the tags chosen with
    `-t` (`only`) and `-x` (`exclude`); `named` says whether the plan's path was given, rather than
    found in a directory. A named plan always runs: tags choose among the plans a directory
    holds."""
    if named:
        return True
    if only and not set(tags) & set(only):
        return False
    if set(tags) & set(exclude):
        return False
    return MANUAL not in tags or MANUAL in only or stage in only


def arguments(argv):
    """The command's arguments: its paths, and the tags chosen and excluded. Paths may come
    before or after the tags, as in `plans -x editor plans/properties.py`."""
    parser = argparse.ArgumentParser(
        prog="bevy-remote-driver",
        description=__doc__,
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    parser.add_argument("paths", nargs="*")
    parser.add_argument("-t", "--tag", action="append", default=[])
    parser.add_argument("-x", "--exclude", action="append", default=[])
    return parser.parse_intermixed_args(argv)


def choose(plans, named, only, exclude):
    """Splits `plans` into those to run, each with the names of its stages to run, `None` for all,
    and those skipped. `named` holds the resolved paths of the plans given by path. A plan that does
    not load always runs, so that its error is reported. A tag in `only` that nothing has is a
    `PlanError`, unless a plan did not load, whose tag it may be."""
    running, skipped = [], []
    known, broken = set(), False
    for plan_path in plans:
        by_path = plan_path.resolve() in named
        try:
            *_, tags, stages = load(plan_path)
        except PlanError:
            broken = True
            running.append((plan_path, None))
            continue
        known.update(tags)
        if stages is None:
            runs, picked = chosen(tags, by_path, only, exclude), None
        else:
            known.update(*stages.tags.values())
            picked = [
                name
                for name, own in stages.tags.items()
                # A stage's name chooses it even in a plan tagged `manual`.
                if chosen([*tags, *own], by_path, only, exclude, name)
            ]
            runs = bool(picked)
        if runs:
            running.append((plan_path, picked))
        else:
            skipped.append(plan_path)
    unknown = sorted(set(only) - known)
    if unknown and not broken:
        raise PlanError(f"no plan or stage has the tag {', '.join(unknown)}")
    return running, skipped


def main(argv=None):
    """The `bevy-remote-driver` command: runs the plans `argv` names, and returns the exit
    status."""
    args = arguments(sys.argv[1:] if argv is None else argv)
    if not args.paths:
        print(__doc__.strip(), file=sys.stderr)
        return 2
    named = {Path(path).resolve() for path in args.paths if not Path(path).is_dir()}
    try:
        plans, skipped = choose(plans_in(args.paths), named, args.tag, args.exclude)
    except PlanError as error:
        print(error, file=sys.stderr)
        return 2
    if not plans:
        print("no plan has the tags chosen", file=sys.stderr)
        for plan_path in skipped:
            print(f"skipped: {plan_path}", file=sys.stderr)
        return 2
    start = time.monotonic()
    results = []
    with display_awake():
        for number, (plan_path, picked) in enumerate(plans, 1):
            place = f" ({number} of {len(plans)})" if len(plans) > 1 else ""
            status, seconds = run_plan(plan_path, place, picked)
            results.append((status, seconds, plan_path))
            if status == 130:
                break
    passed = sum(status == 0 for status, _, _ in results)
    if len(plans) > 1 or skipped:
        words = {0: "passed", 1: "FAILED", 2: "could not run", 130: "interrupted"}
        total = duration(time.monotonic() - start)
        print(f"\n{passed} of {len(plans)} plans passed in {total}")
        for status, seconds, plan_path in results:
            took = f" ({duration(seconds)})" if seconds is not None else ""
            print(f"{words[status]}{took}: {plan_path}")
        for plan_path in skipped:
            print(f"skipped: {plan_path}")
    announce(passed, len(plans))
    return max(status for status, _, _ in results)


@contextlib.contextmanager
def display_awake():
    """Keeps the display from sleeping or blanking while the run lasts, since a covered or blanked
    window takes empty screenshots and slows frames, and a run can outlast the idle timeout with no
    one at the keyboard: on macOS `caffeinate -d`, which also ends with this process; on Linux
    GNOME's `gnome-session-inhibit`; on Windows `SetThreadExecutionState`. Where none applies, says
    so once and runs anyway."""
    helper = None
    if sys.platform == "darwin" and shutil.which("caffeinate"):
        helper = ["caffeinate", "-d", "-w", str(os.getpid())]
    elif sys.platform.startswith("linux") and shutil.which("gnome-session-inhibit"):
        helper = ["gnome-session-inhibit", "--inhibit", "idle", "--inhibit-only"]
    if helper:
        process = subprocess.Popen(helper, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        try:
            yield
        finally:
            process.terminate()
        return
    if sys.platform == "win32":
        import ctypes

        continuous, display_required = 0x80000000, 0x00000002
        kernel = ctypes.windll.kernel32
        kernel.SetThreadExecutionState(continuous | display_required)
        try:
            yield
        finally:
            kernel.SetThreadExecutionState(continuous)
        return
    print("the display may sleep during the run: no way to keep it awake here", file=sys.stderr)
    yield


def duration(seconds):
    """`seconds` as a person reads it: `14.3 s`, or `3 min 41 s` from a minute up."""
    if seconds < 60:
        return f"{seconds:.1f} s"
    minutes, seconds = divmod(round(seconds), 60)
    return f"{minutes} min {seconds} s"


def announce(passed, total):
    """Says the run is over, once, after the last app has closed, so a developer working
    elsewhere knows that no more windows will come forward: on macOS a sound, Glass for a pass and
    Basso otherwise, and a notification; elsewhere the terminal bell."""
    if sys.platform != "darwin":
        print("\a", end="", flush=True)
        return
    sound = "Glass" if passed == total else "Basso"
    subprocess.Popen(["afplay", f"/System/Library/Sounds/{sound}.aiff"])
    message = f"{passed} of {total} plans passed"
    subprocess.Popen(
        ["osascript", "-e", f'display notification "{message}" with title "Remote driver run over"']
    )


def run_plan(plan_path, place="", picked=None):
    """Runs one plan, or only its stages named in `picked`, prints its report and returns its exit
    status and the seconds from the app's launch to its close, or `None` if it never launched. A
    line naming the plan, and `place`, its place in the run, comes first, so the plan whose window
    is up can be told."""
    # Flushed, so it comes out before the build's output, which goes to stderr.
    print(f"running: {plan_path}{place}", flush=True)
    cwd = cargo_dir(plan_path)
    try:
        target, package, features, run, driver_class, _, stages = load(plan_path)
        if stages is not None:
            stages.chosen = picked
        out_dir = target_dir(cwd) / "remote-driver" / target[1] / plan_path.stem
    except PlanError as error:
        print(f"could not run: {error}", file=sys.stderr)
        return 2, None
    shutil.rmtree(out_dir, ignore_errors=True)
    out_dir.mkdir(parents=True)
    log_path = out_dir / "app.log"
    settings_dir = out_dir / "settings"

    report = [f"plan: {plan_path}"]
    status = 0
    driver = None
    seconds = None
    try:
        binary, package_dir = build(target, package, features, cwd)
        port = free_port()
        with open(log_path, "wb") as log:
            env = environment(binary, package_dir, port, settings_dir)
            app = App(binary, package_dir, env, log, log_path, port)
            start = time.monotonic()
            app.launch()
            try:
                driver = app.connect(lambda: driver_class(port, out_dir, app))
                run(driver)
                report.append(f"passed: {len(driver.steps)} steps")
            except PlanError:
                # The plan could not run, which is reported below.
                raise
            except Exception as error:  # noqa: BLE001
                # Any error is the plan's alone, so the plans after it still run.
                status = 1
                report.append("FAILED")
                report += failed_step(driver, plan_path, error) if driver else []
                report += described_error(plan_path, error)
                if app.process.poll() is not None:
                    report.append(f"the app had exited, with code {app.process.returncode}")
            except KeyboardInterrupt:
                status = 130
                report.append("interrupted")
                report += failed_step(driver, plan_path, None)[:1] if driver else []
            finally:
                app.close(driver)
                seconds = time.monotonic() - start
    except PlanError as error:
        status = 2
        report.append(f"could not run: {error}")

    if seconds is not None:
        report.append(f"time: {duration(seconds)}")
    if stages is not None and stages.times:
        report.append(f"stages: {len(stages.times)} of {len(stages.checks)}")
        report += [f"  {name}: {duration(took)}" for name, took in stages.times]
    report.append(f"log: {log_path}")
    for path in driver.screenshots if driver else []:
        report.append(f"screenshot: {path}")
    text = "\n".join(report) + "\n"
    (out_dir / "report.txt").write_text(text)
    # Flushed, so each report comes out after its own build's output, which goes to stderr.
    print(text, end="", flush=True)
    return status, seconds


if __name__ == "__main__":
    sys.exit(main())
