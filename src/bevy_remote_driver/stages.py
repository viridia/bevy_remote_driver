"""A plan's stages: parts of it that run in order, or only those whose tags are chosen."""

import time


class Stages:
    """A plan's stages, which the plan names `stage`:

        stage = Stages()

        @stage("menus", "smoke")
        def check_settings(driver): ...

        def run(driver):
            driver.present("Menu")
            stage.run(driver)

    `@stage` takes the stage's tags, at least one. Its name is its function's, less a leading
    `check_`, and is a tag of its own, as are the plan's `TAGS`. A stage must not rely on those before
    it, which may not have run: override `before(driver)` to put the app into a known state ahead of
    each."""

    def __init__(self):
        self.checks = {}
        self.tags = {}
        # The names of the stages to run, set by the command from its tags; `None` runs them all.
        self.chosen = None
        # The name and seconds of each stage run, a failed one included.
        self.times = []

    def __call__(self, *tags):
        if not tags or not all(isinstance(tag, str) for tag in tags):
            raise TypeError('a stage names its tags, as in `@stage("menus")`')

        def add(check):
            name = check.__name__.removeprefix("check_")
            if name in self.checks:
                raise ValueError(f"two stages are named {name!r}")
            self.checks[name] = check
            self.tags[name] = [name, *tags]
            return check

        return add

    def before(self, driver):
        """Runs ahead of each stage, and counts toward its time."""

    def run(self, driver):
        """Runs the stages chosen, in the order they are defined, each captioned with its name."""
        for name, check in self.checks.items():
            if self.chosen is not None and name not in self.chosen:
                continue
            driver.caption(name)
            start = time.monotonic()
            try:
                self.before(driver)
                check(driver)
            finally:
                self.times.append((name, time.monotonic() - start))
