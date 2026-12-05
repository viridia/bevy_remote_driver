"""The `Driver`: one method per plan step, each a handful of BRP calls."""

import functools
import http.client
import json
import re
import struct
import time
import urllib.request
import zlib

DEFAULT_TIMEOUT = {"frames": 300, "seconds": 10}
# How often a wait asks again. A round trip is about a millisecond, and a frame at least eight.
POLL = 0.005

WINDOW = "bevy_window::window::Window"
PRIMARY_WINDOW = "bevy_window::window::PrimaryWindow"
GAMEPAD_CONNECTION = "bevy_input::gamepad::GamepadConnectionEvent"
RAW_GAMEPAD = "bevy_input::gamepad::RawGamepadEvent"
SCREENSHOT = "bevy_render::view::window::screenshot::Screenshot"
SCREENSHOT_CAPTURED = "bevy_render::view::window::screenshot::ScreenshotCaptured"
APP_EXIT = "bevy_app::app::AppExit"
NAME = "bevy_ecs::name::Name"
CHILD_OF = "bevy_ecs::hierarchy::ChildOf"

# `GamepadAxis`'s variants. Every other control name is taken for a `GamepadButton`, and one that is
# neither fails to deserialize, which names the offending word in the step's error.
AXES = frozenset({"LeftStickX", "LeftStickY", "LeftZ", "RightStickX", "RightStickY", "RightZ"})
# What the pad reports itself as. No vendor or product id, so a game that themes its prompts by
# brand sees a pad it does not recognize and falls back — the same answer on every machine, rather
# than one that depends on what is plugged into it.
VIRTUAL_PAD = {"name": "Virtual Gamepad", "vendor_id": None, "product_id": None}


class StepFailed(Exception):
    def __init__(self, expected, found):
        super().__init__(f"expected {expected}, found {found}")
        self.expected = expected
        self.found = found


class BrpError(Exception):
    def __init__(self, method, error):
        super().__init__(f"{method}: {error.get('message')}")
        self.data = error.get("data")


def step(method):
    """Records each call, so a report can name the step that failed."""

    @functools.wraps(method)
    def recorded(self, *args, **kwargs):
        shown = [repr(a) for a in args] + [f"{k}={v!r}" for k, v in kwargs.items()]
        self.steps.append(f"{method.__name__}({', '.join(shown)})")
        return method(self, *args, **kwargs)

    recorded.is_step = True
    return recorded


def path_of(selector):
    return selector.split("/") if isinstance(selector, str) else list(selector)


def field_path(at):
    """A path into a value as a list of keys and indices: `"limbs[0].angle"` is
    `["limbs", 0, "angle"]`. A list is taken as it is, for a key that contains `.` or `[`."""
    if not isinstance(at, str):
        return list(at)
    return [int(index) if index else key for index, key in re.findall(r"\[(\d+)\]|([^.\[\]]+)", at)]


def reflect_path(at):
    """`at` as a Bevy reflection path for BRP's mutate methods: `"limbs[0].angle"` or
    `["limbs", 0, "angle"]` is `".limbs[0].angle"`."""
    return "".join(f"[{step}]" if isinstance(step, int) else f".{step}" for step in field_path(at))


def walk(value, path):
    """The part of `value` at `path`, or `None` and the step where the path stopped matching."""
    for depth, step in enumerate(path):
        index = isinstance(step, int) and isinstance(value, list) and step < len(value)
        key = isinstance(step, str) and isinstance(value, dict) and step in value
        if index or key:
            value = value[step]
        else:
            return None, path[: depth + 1]
    return value, None


def subset(expected, found):
    """Whether `found` has every key `expected` names, with the same value, at every depth. A
    matcher such as `Between` in `expected` matches by its own test."""
    if isinstance(expected, dict):
        return isinstance(found, dict) and all(
            key in found and subset(value, found[key]) for key, value in expected.items()
        )
    return expected == found


class Between:
    """In an `expect` value, matches a number from `low` to `high`, both included:
    `{"triangles": Between(100, 1000)}`."""

    def __init__(self, low, high):
        self.low, self.high = low, high

    def __eq__(self, found):
        number = isinstance(found, (int, float)) and not isinstance(found, bool)
        return number and self.low <= found <= self.high

    def __repr__(self):
        return f"Between({self.low}, {self.high})"


def described(value):
    """`value` as JSON for a message, with any matcher shown as itself."""
    return json.dumps(value, default=repr)


class Driver:
    """A running app, driven step by step. Each method decorated with `@step` is a plan step.

    Selectors. A step that takes a `selector` finds entities by a path of `Name`s, given as a
    string split on `/` (`"Settings/Audio/Volume"`) or as a list (`["Settings", "Audio",
    "Volume"]`, for a name that contains `/`). The last name must match an entity's `Name` exactly;
    each earlier one must match one of its ancestors, in order from the root down, at any depth, so
    unnamed entities in between are skipped. In the list form, a number is a child index:
    `["Settings", 0]` is the first child of `Settings`. A step that needs one entity waits until
    exactly one matches, so a plan need not wait for a screen before acting on it; at the timeout
    it fails, and reports the full paths of what it found.

    Timeouts. Every step waits for what it needs rather than looking once: `present`, `absent` and
    `expect` for their condition, the others for their entity. A `timeout` is a dict with
    `frames`, `seconds` or both, and ends at whichever comes first; a limit left out does not
    apply. The default is 300 frames and 10 seconds. `{"frames": 0}` looks once.

    Components and messages are named by full type path, as BRP names them, such as
    `bevy_ui::widget::text::Text`. `expect` compares only the keys its value gives, at any depth.

    Each input lands on its own frame: a step that sends input first waits for the frame after the
    previous input.

    JSON plans. A step is an object with one key naming the method, whose value is the first
    argument; the other keys are the remaining arguments by name:
    `{"click": "Menu/Play", "hold": 3}` is `driver.click("Menu/Play", hold=3)`.

    Project steps. A project adds steps of its own by subclassing `Driver` in a module beside its
    plans, named with a leading underscore so that a directory run does not take it for a plan
    (`plans/_game_driver.py`). A Python plan imports it and sets `DRIVER` to the subclass; JSON
    plans use `Driver`. A method decorated with `@step` (`from bevy_remote_driver import step`) is
    recorded and reported like the built-in steps. Build steps on the built-in ones and on `call`,
    `select` and `wait`, which stay stable; the underscored methods may change.
    """

    def __init__(self, port, out_dir, app=None):
        self.host = "127.0.0.1"
        self.port = port
        self.out_dir = out_dir
        self.steps = []
        self.screenshots = []
        # Set by `caption`, and kept across a `restart`.
        self.current_caption = None
        # The launcher's handle on the app's process, which `restart` needs.
        self._app = app
        self._attach()

    def _attach(self):
        """Starts on a newly launched app: everything known about the last launch is forgotten.
        Called on each launch, `restart` included; a subclass with state of its own per launch
        overrides it, calling `super()._attach()` first."""
        # Set by `exits`, so closing does not ask an app that has gone to exit again.
        self.exited = False
        # The frame count read after the last input was sent. The next input waits until the count
        # has passed it, so two inputs never land on the same frame (DR3.5).
        self._sent_at = None
        # The virtual pad's entity, spawned by the first `pad` step.
        self._gamepad = None
        windows = self.call(
            "world.query", {"data": {"components": []}, "filter": {"with": [PRIMARY_WINDOW]}}
        )
        self.window = windows[0]["entity"]
        self._title()

    # The steps.

    @step
    def present(self, selector, timeout=None):
        """Waits until `selector` matches. A scene's entities appear together, in the frame it
        spawns, so a match whose name the scene gives has its descendants too."""

        def check():
            matches = self.select(selector)
            return bool(matches), lambda: self._shown(matches)

        self.wait(check, f"{selector} to match", timeout)

    @step
    def absent(self, selector, timeout=None):
        """Waits until `selector` matches nothing."""

        def check():
            matches = self.select(selector)
            return not matches, lambda: self._shown(matches)

        self.wait(check, f"{selector} to match nothing", timeout)

    @step
    def expect(self, selector, component, value, timeout=None, at=None):
        """Waits until `component` on the one entity `selector` matches has `value`, compared as a
        subset: keys `value` leaves out are not compared.

        With `at`, compares the part of the component at that path instead: field names joined by
        `.`, and list indices in brackets, as Bevy's reflection paths write them
        (`"limbs[0].angle.shape"`), or the same as a list (`["limbs", 0, "angle", "shape"]`). The
        path walks the component as BRP returns it, so a newtype such as `Seed(7)` is its inner
        value, `seed` rather than `seed.0`.
        """
        path = field_path(at) if at is not None else []

        def check():
            matches = self.select(selector)
            if len(matches) != 1:
                return False, lambda: self._shown(matches)
            try:
                result = self.call(
                    "world.get_components",
                    {"entity": matches[0], "components": [component], "strict": False},
                )
            except BrpError as error:
                # The entity despawned between the query and the read, as one does when a screen
                # rebuilds it, so look again.
                return False, str(error)
            if component not in result["components"]:
                return False, result["errors"].get(component, "no such component")
            found = result["components"][component]
            part, stopped = walk(found, path)
            if stopped is not None:
                return False, f"no {stopped} in {json.dumps(found)}"
            return subset(value, part), json.dumps(part)

        where = f"{component} at {at}" if at is not None else component
        self.wait(check, f"{where} on {selector} to be {described(value)}", timeout)

    @step
    def click(self, selector, hold=1):
        """Clicks the centre of a UI node, with the left button, first scrolling it into view if a
        scrolled ancestor hides it. The button is released `hold` frames after the press, so a
        larger `hold` is a press and hold, for a control that acts while held."""
        entity = self._one(selector)
        self._input(
            "input.click",
            {"entity": entity, "hold": hold},
            f"{selector} to be a UI node in a window",
        )

    @step
    def key(self, code, hold=1, logical_key=None, text=None):
        """Presses a key, and releases it `hold` frames later.

        `code` is a `KeyCode` variant name, such as `"Escape"` or `"KeyA"`. `logical_key` and
        `text` default to what a US keyboard sends for it; give them for another layout, or for a
        key without a US meaning.
        """
        self._key(code, {"hold": hold}, logical_key, text)

    @step
    def press(self, code, logical_key=None, text=None):
        """Presses a key and leaves it held. Takes the same arguments as `key`."""
        self._key(code, {"state": "Pressed"}, logical_key, text)

    @step
    def release(self, code, logical_key=None, text=None):
        """Releases a held key. Takes the same arguments as `key`."""
        self._key(code, {"state": "Released"}, logical_key, text)

    @step
    def message(self, type_path, value):
        """Writes one of the app's own reflected messages, by type path, on its own frame."""
        self._send(type_path, value)

    @step
    def get(self, selector, component, at=None):
        """Returns `component` on the one entity `selector` matches, as BRP gives it, or the part
        of it at `at`, a path as `expect` takes one. For Python plans: a JSON plan has nowhere to
        keep the value.

        With `set`, a snapshot: `saved = driver.get(…)`, edits, then `driver.set(…, saved)` puts
        the whole component back as it was.
        """
        entity = self._one(selector)
        result = self.call(
            "world.get_components",
            {"entity": entity, "components": [component], "strict": False},
        )
        if component not in result["components"]:
            raise StepFailed(
                f"{component} on {selector}", result["errors"].get(component, "no such component")
            )
        return self._part(result["components"][component], at)

    @step
    def get_resource(self, type_path, at=None):
        """Returns a resource, or the part of it at `at`, as `get` does a component."""
        return self._part(self.call("world.get_resources", {"resource": type_path})["value"], at)

    @step
    def set(self, selector, component, value, at=None):
        """Writes `component` on the one entity `selector` matches, on a frame of its own as an
        input is, but without going through the app's UI. A plan that tests a widget clicks and
        types instead.

        Without `at`, replaces the whole component with `value`, as BRP's insert does. With `at`,
        writes `value` to one field, given as a reflection path, which differs from `expect`'s in
        one way: a newtype is a level of its own, so its inner value is `.0` (`"seed.0"`), and
        `"seed"` writes the newtype whole.
        """
        entity = self._one(selector)
        if at is None:
            self._write(
                "world.insert_components", {"entity": entity, "components": {component: value}}
            )
        else:
            self._write(
                "world.mutate_components",
                {
                    "entity": entity,
                    "component": component,
                    "path": reflect_path(at),
                    "value": value,
                },
            )

    @step
    def set_resource(self, type_path, value, at=None):
        """Writes a resource, or one field of it at `at`, as `set` does a component."""
        if at is None:
            self._write("world.insert_resources", {"resource": type_path, "value": value})
        else:
            self._write(
                "world.mutate_resources",
                {"resource": type_path, "path": reflect_path(at), "value": value},
            )

    @step
    def exits(self, code, seconds=10):
        """Presses a key that should quit the app, and waits up to `seconds` for the app to stop
        answering. The key is not released, since the app has gone."""
        try:
            self._key(code, {"state": "Pressed"})
        except OSError:
            # Gone before the press was answered: a key acted on the frame it landed.
            self.exited = True
            return
        deadline = time.monotonic() + seconds
        while time.monotonic() < deadline:
            try:
                self.frame()
            except OSError:
                self.exited = True
                return
            time.sleep(POLL)
        raise StepFailed(f"the app to exit within {seconds} s", "it still answering")

    @step
    def restart(self, seconds=10):
        """Closes the app and launches it again, so a plan can check that what the app saved comes
        back.

        The step sends `AppExit`, as the app's own quit would, and fails if the app has not closed
        within `seconds`; after `exits`, it only launches. The new launch keeps the settings
        directory and environment, and a virtual pad connects again on the next `pad` step.
        """
        if self._app is None:
            raise StepFailed("an app launched by bevy-remote-driver", "a driver without one")
        if not self.exited:
            self.exit()
        self._app.restart(self._attach, seconds)

    @step
    def type(self, text):
        """Types a string as a US keyboard would, holding Shift where a character needs it."""
        self._input(
            "input.type", {"text": text, "window": self.window}, f"{text!r} typed on a US keyboard"
        )

    @step
    def pad(self, control, value=None):
        """Presses a gamepad button, or holds a control at a value.

        With no `value`, presses `control` and releases it on the next frame, as `key` does. With
        one, writes it and leaves it there: a stick pushed over, a trigger part-way down, a button
        held while later steps run. A second call with `0.0` centres it.

        The first call connects the pad, and it stays connected for the rest of the plan.
        """
        if value is not None:
            self._pad(control, value)
            return
        if control in AXES:
            raise StepFailed(f"a value for the axis {control}", "a press")
        self._pad(control, 1.0)
        self._pad(control, 0.0)

    @step
    def frames(self, n):
        """Lets `n` frames pass."""
        self._until(self.frame() + n)

    @step
    def seconds(self, n):
        """Lets `n` seconds pass."""
        time.sleep(n)

    @step
    def screenshot(self, name):
        """Saves a PNG of the primary window as `<name>.png`."""
        # A covered window captures an empty image, so bring it forward and give it a moment.
        self.call(
            "world.mutate_components",
            {"entity": self.window, "component": WINDOW, "path": ".focused", "value": True},
        )
        time.sleep(0.1)
        image = self._capture()
        size = image["texture_descriptor"]["size"]
        width, height = size["width"], size["height"]
        data = bytes(image["data"])
        if not any(data):
            raise StepFailed("a screenshot", "an empty image, as a covered window gives")
        if image["texture_descriptor"]["format"].startswith("bgra"):
            swapped = bytearray(data)
            swapped[0::4], swapped[2::4] = data[2::4], data[0::4]
            data = bytes(swapped)
        path = self.out_dir / f"{name}.png"
        write_png(path, width, height, data)
        self.screenshots.append(path)

    @step
    def caption(self, message=None):
        """Titles the window `<plan>: <message>`, so someone watching can tell which part of the
        plan is running; a failure's report names the caption too. With no `message`, the title
        is the plan's name, as at launch."""
        self.current_caption = message
        self._title()

    # Reading the app.

    def frame(self):
        """How many frames the app has run, as `FrameTimeDiagnosticsPlugin` counts them."""
        found = self.call("diagnostics.get", {"paths": ["frame_count"]})["diagnostics"]
        if not found or found[0]["value"] is None:
            raise StepFailed("a frame_count diagnostic, from FrameTimeDiagnosticsPlugin", "none")
        return int(found[0]["value"])

    def exit(self):
        self.call("world.write_message", {"message": APP_EXIT, "value": "Success"})

    def select(self, selector):
        """The entities `selector` matches, as BRP entity ids, looking once. An empty list is no
        match; a step that needs one entity waits with `wait` rather than looking once."""
        path = path_of(selector)
        if not path:
            raise StepFailed("a selector with at least one name", repr(selector))
        rows = self.call("world.query", {"data": {}, "filter": {"name_path": path}})
        return [row["entity"] for row in rows]

    def _shown(self, entities):
        """Each of `entities` by its full path of names, for a report, or "nothing". Asked only
        when a step fails, since it reads every entity."""
        if not entities:
            return "nothing"
        rows = self.call("world.query", {"data": {"option": [NAME, CHILD_OF]}})
        names = {row["entity"]: row["components"].get(NAME) for row in rows}
        parents = {row["entity"]: row["components"].get(CHILD_OF) for row in rows}

        def path(entity):
            above = []
            while entity is not None:
                if names.get(entity) is not None:
                    above.append(names[entity])
                entity = parents.get(entity)
            return "/".join(reversed(above))

        return [path(entity) for entity in entities]

    def _one(self, selector):
        """The entity `selector` matches, waiting until it matches exactly one."""
        found = []

        def check():
            found[:] = self.select(selector)
            return len(found) == 1, lambda: self._shown(found)

        self.wait(check, f"{selector} to match one entity", None)
        return found[0]

    @staticmethod
    def _part(value, at):
        if at is None:
            return value
        part, stopped = walk(value, field_path(at))
        if stopped is not None:
            raise StepFailed(f"{at} in the value", f"no {stopped} in {json.dumps(value)}")
        return part

    def wait(self, check, expected, timeout=None):
        """Calls `check()` until it passes, failing the step at `timeout` (as for any step; `None`
        is the default). `check` returns `(passed, found)`; on failure the report gives `expected`,
        and `found`, or what `found()` returns when it is a function, for a report that costs a
        query."""
        limit = DEFAULT_TIMEOUT if timeout is None else timeout
        start_frame, start = self.frame(), time.monotonic()
        while True:
            passed, found = check()
            if passed:
                return
            if ("frames" in limit and self.frame() - start_frame >= limit["frames"]) or (
                "seconds" in limit and time.monotonic() - start >= limit["seconds"]
            ):
                # A report that costs a query is given as a function, called only here.
                raise StepFailed(expected, found() if callable(found) else found)
            time.sleep(POLL)

    def _until(self, frame):
        while self.frame() < frame:
            time.sleep(POLL)

    # Writing to the app.

    def _title(self):
        """Titles the window with the plan's name, and the caption if there is one."""
        title = self.out_dir.name
        if self.current_caption is not None:
            title += f": {self.current_caption}"
        self.call(
            "world.mutate_components",
            {"entity": self.window, "component": WINDOW, "path": ".title", "value": title},
        )

    def _key(self, code, how, logical_key=None, text=None):
        """`input.key` for `code`, with `how` its `hold` or its `state`."""
        params = {"key_code": code, "window": self.window, **how}
        if logical_key is not None:
            params["logical_key"] = logical_key
        if text is not None:
            params["text"] = text
        self._input("input.key", params, f"{code} as a key")

    def _input(self, method, params, expected):
        """One of BRP's `input.*` methods, which land each event on a frame of its own. Bevy since
        bevy#26462 answers once the last event is sent, with nothing; before it, at once, with the
        frame that reads the last event."""
        if self._sent_at is not None:
            self._until(self._sent_at + 1)
        try:
            reply = self.call(method, params)
        except BrpError as err:
            raise StepFailed(expected, str(err)) from None
        if isinstance(reply, dict) and "frame" in reply:
            # As if the last event were written the frame before it is read, so the next write
            # follows.
            self._sent_at = reply["frame"] - 1
        else:
            self._sent_at = self.frame()

    def _pad(self, control, value):
        """One raw gamepad message, connecting the pad first if this is the plan's first."""
        if self._gamepad is None:
            # An entity of its own, as `bevy_input` gives a real pad. The connection is what puts
            # `Gamepad` on it, and `_send` leaves a frame for that before the first control arrives.
            self._gamepad = self.call("world.spawn_entity", {"components": {}})["entity"]
            self._send(
                GAMEPAD_CONNECTION,
                {"gamepad": self._gamepad, "connection": {"Connected": VIRTUAL_PAD}},
            )
        kind, part = ("Axis", "axis") if control in AXES else ("Button", "button")
        self._send(RAW_GAMEPAD, {kind: {"gamepad": self._gamepad, part: control, "value": value}})

    def _send(self, message, value):
        self._write("world.write_message", {"message": message, "value": value})

    def _write(self, method, params):
        """A call that changes the app, on a frame after the last one, as inputs land."""
        if self._sent_at is not None:
            self._until(self._sent_at + 1)
        try:
            self.call(method, params)
        except BrpError as err:
            raise StepFailed(f"{method} to accept {described(params)}", str(err)) from None
        self._sent_at = self.frame()

    def _capture(self):
        # Watch before spawning, so the capture cannot finish before anyone is listening.
        stream = http.client.HTTPConnection(self.host, self.port, timeout=30)
        try:
            stream.request(
                "POST",
                "/",
                json.dumps(
                    {
                        "jsonrpc": "2.0",
                        "id": 0,
                        "method": "world.observe+watch",
                        "params": {"event": SCREENSHOT_CAPTURED},
                    }
                ),
            )
            response = stream.getresponse()
            spawned = self.call(
                "world.spawn_entity", {"components": {SCREENSHOT: {"Window": "Primary"}}}
            )["entity"]
            for line in response:
                if not line.startswith(b"data: "):
                    continue
                reply = json.loads(line[len(b"data: ") :])
                if "error" in reply:
                    raise BrpError("world.observe+watch", reply["error"])
                for event in reply.get("result") or []:
                    if event.get("entity") == spawned:
                        return event["image"]
            raise StepFailed("a screenshot", "the stream closing before one arrived")
        finally:
            stream.close()

    def call(self, method, params=None):
        """BRP's `method` with `params`, returning its result, or raising `BrpError`. It does not
        wait for the frame after the last input, as steps that write do."""
        body = {"jsonrpc": "2.0", "id": 0, "method": method}
        if params is not None:
            body["params"] = params
        request = urllib.request.Request(
            f"http://{self.host}:{self.port}/",
            data=json.dumps(body).encode(),
            headers={"Content-Type": "application/json"},
        )
        with urllib.request.urlopen(request, timeout=30) as response:
            reply = json.load(response)
        if "error" in reply:
            raise BrpError(method, reply["error"])
        return reply.get("result")


def write_png(path, width, height, rgba):
    def chunk(tag, data):
        return struct.pack(">I", len(data)) + tag + data + struct.pack(">I", zlib.crc32(tag + data))

    stride = width * 4
    # Each row is prefixed by its filter type, none.
    rows = b"".join(b"\x00" + rgba[y * stride : (y + 1) * stride] for y in range(height))
    header = struct.pack(">IIBBBBB", width, height, 8, 6, 0, 0, 0)
    path.write_bytes(
        b"\x89PNG\r\n\x1a\n"
        + chunk(b"IHDR", header)
        + chunk(b"IDAT", zlib.compress(rows, 6))
        + chunk(b"IEND", b"")
    )
