# Writing and running test plans

How to write, run and debug end-to-end tests for a Bevy app with this driver.

The steps' reference is `class Driver` in
[`src/bevy_remote_driver/driver.py`](../src/bevy_remote_driver/driver.py). The class
docstring covers selectors, timeouts, type paths and the JSON form; each step's docstring covers
that step.

Installing the client and setting up the app are in the [README](../README.md).

## Writing a plan

1. **Find what to select.** Read the app's scenes for `#Name`s. If what the test needs has none,
   add one where the entity is declared, rather than selecting by component or position. Name
   what plans refer to, not every entity. A screen built from data in a loop gets computed names
   (`Name::new`); compute them from an identity the screen holds (a key, an index), not from the
   text it draws, which may be translated.
2. **Write a Python plan** in the project's `plans/`. Set `BIN` or `EXAMPLE` for the target to
   launch, and `PACKAGE` if it is not the root package's. Set `FEATURES` if the target declares
   `required-features`; without them, cargo skips the target and the run fails with "the build
   produced no example named …". Define `run(driver)`, calling the steps as methods. A step that
   names an entity waits for it, so act on what the step needs, not its screen's root. Before a
   screenshot, `present` on what it should show. Give a step whose point is not obvious a
   comment, and a sequence you repeat a named function. In a plan of several parts, start each
   with `caption`, which adds the part's name to the window's title, so someone watching can tell which part
   is running; a failure's report names it too. A sequence several plans repeat becomes
   a step of the project's own, on a subclass of `Driver` (Project steps, in its docstring);
   `testbed/plans/_testbed_driver.py` is an example.
3. **Write JSON only for a flat list of steps that reads as one.** It names `bin` or `example`
   and lists `steps`. `testbed/plans/smoke.json` is an example, and `panel.py` and `typing.py`
   beside it are Python ones.
4. **Put the app into the state the test assumes, rather than assuming it.** Settings the app
   saves with `bevy_settings` start empty on every run, and your own saved settings are left
   alone. Anything else the app saves, such as files it writes, makes it a different app on its
   second run. Reach a known state through the app's own controls at the start, and end there
   too. A plan that fails halfway leaves its changes behind, so the start is the one that counts.
   To test what the app saves, change it, `restart`, and check it came back, all in one plan:
   each plan starts with empty settings, so a second plan cannot read what the first saved.
5. **Wait for a condition; failing that, frames; seconds last.** A covered window runs at about
   half speed, so a margin in seconds for the app's own logic passes in front and fails behind
   another window.
   Use `seconds` only for assets still loading after a scene appears, such as images and icons.
   Choose the wait by how long what it awaits takes. Slow work whose time varies, such as an
   asset load or a background task, gets a condition: a margin long enough for its slowest run
   wastes the rest. Fast work that takes a known few frames, such as an entity's spawn to its
   first draw, gets a margin of frames, a few times what it takes: a condition per entity costs
   more to write and is no more reliable.
6. **Assert with checks, not screenshots.** `expect`, `absent` and `present` are what make a test
   fail. A screenshot shows that something is drawn, for the person reading the run.
7. **Match a range where an exact value would only restate the app's arithmetic.** In an `expect`
   value, `Between(low, high)` (`from bevy_remote_driver import Between`) matches any number in
   that range, both ends included, so a plan checks a count's order of magnitude without breaking
   on every change to how it is computed.
8. **Drive each kind of widget through the UI once, and set the rest.** A plan about what a
   setting does, not how it is edited, writes it with `set` or `set_resource`: one step, no
   typing to be lost, and no widget to scroll to. Take a snapshot with `get` or `get_resource`
   before a sequence of changes and write it back after, rather than undoing each field.
9. **Tag a plan that is not a check.** `TAGS = ["manual"]` (in JSON, `"tags": ["manual"]`) keeps
   a measurement or a diagnostic out of a directory run; it runs when named by its path. Other
   tags group plans, such as by feature, to run or skip together.
10. **Split a long plan into stages**, so a run can take only some of them. `Stages`
    ([`stages.py`](../src/bevy_remote_driver/stages.py)) has an example. Tag each stage with the
    feature it checks, and tag the few that every run should include, as `smoke` say. A tag for
    those left out of quick runs would be forgotten on new stages, and the quick runs would grow.

## Running a plan

```sh
bevy-remote-driver plans/<plan>.py
```

It builds the target, launches it with the driver's port set, runs the steps, closes the app and
prints a report. Always run it as this one command; do not start the app in one command and drive
it in another. Anything that brings another window forward in between, such as an approval
prompt, covers the app and changes its timing.

The workspace built is the one that holds the plan, so the command works from any directory, given
the plan's path from there. A plan outside any Cargo workspace builds the one you are in.

To run several plans, name them all, or a directory for every plan in it:

```sh
bevy-remote-driver plans
```

They run one after another, each with its own report; a failure does not stop the rest. Each
starts with a line naming the plan and its place in the run (`running: plans/smoke.py (3 of
12)`), and the app's window is titled with the plan's name, so you can tell which plan's window
is up. A summary follows, one line per plan. Each
report gives the plan's time, from the app's launch to its close; cargo's `Finished … in` line is
the build's. The summary gives each plan's time and the whole run's.

Tags choose among the plans in a directory. `-t physics` runs only the plans tagged `physics`,
`-x slow` skips those tagged `slow`, and either can be given more than once. A plan tagged `manual`
is left out unless chosen with `-t manual`. A plan named by its path always runs, whatever its tags,
so `plans -x slow plans/fall.py` runs the quick plans and that one slow one. The summary lists the
plans skipped. A tag given to `-t` that nothing has is an error.

In a plan of stages, tags choose among the stages, each of which also has the plan's tags and its
own name as one. `plans -t smoke -t physics` runs the stages tagged with either, launching only the
plans that have one, and `plans -t settings` runs the stage `check_settings` alone. A plan named by
its path runs all its stages. The report gives each stage's time.

When the run is over, on macOS a sound plays (Glass if every plan passed, Basso if not) and a
notification says how many passed; elsewhere the terminal bell rings. Until then, another plan's
window may come forward at any moment.

While the run lasts, the display does not sleep or blank, so you need not move the mouse to keep
it awake: on macOS through `caffeinate`, on Linux with GNOME through `gnome-session-inhibit`, and
on Windows by itself. Elsewhere the run says it cannot, and goes on.

Screenshot steps bring the app's window to the front, taking focus from whatever had it.

Output goes to `remote-driver/<target>/<plan>/` under Cargo's target directory (usually
`target/`), emptied at the start of each run: `report.txt`, `app.log`, the screenshots, and
`settings/`, where the app's `bevy_settings` files go for the run (Bevy main reads
`BEVY_SETTINGS_DIR`; 0.20 does not).

## Reading a failure

The exit status is 0 on a pass, 1 when a step or the plan's own Python failed, 2 when the plan or
the build could not run. For several plans it is the worst of theirs.

1. **The report first.** It names the failing step by number, and for a Python plan the line that
   called it, with what the step expected and what it found, and whether the app had exited. When
   the plan's own Python fails between steps, as an `assert` does, the report says `after step 5`,
   with the line and the error; step 5 itself passed.
2. **Then the log**, for what the app did: panics, errors, its own logging.
3. **Then the screenshots.**

A key or button released when the plan did not release it is usually focus: something took focus
from the app's window during a hold, and Bevy releases held input when its window loses focus.
Rerun before looking for a bug.
