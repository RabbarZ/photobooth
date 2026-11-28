"""The booth loop: press the GPIO button or Enter to take a photo.

Run through main.py at the repo root, which also brings up the guest Wi-Fi.
Settings come from the `booth`, `screen` and `gallery` sections of
config.yaml; there is no command line here.

The keyboard stays live alongside the button so a shot can still be fired
over SSH. Ctrl-C quits.
"""

from __future__ import annotations

import math
import os
import pwd
import subprocess
import sys
import threading
import time
from dataclasses import dataclass
from pathlib import Path

from camera import Camera, CameraError, MockCamera
from trigger import Event, Trigger

# How long a failure message stays up before the screen goes back to the
# last photo.
NOT_READY_MESSAGE_S = 5.0

# How long a shot may take before the screen stops promising a photo.
#
# Measured on this camera: with autofocus done during the countdown (see
# Camera.start_focus) a capture costs about 1s, locked focus or not. Without
# it, a capture cost 3.7-4.7s, 6.8s for the first shot after a connect, and
# a 39s hang when focus could not lock. 12s clears the slow cases with room
# for a RAW+JPEG pair, and is still far inside the 20-40s libgphoto2 needs to
# report a blocked shutter -- which, now that low light no longer causes one,
# almost always means a dialog on the camera. Set it too low and every first
# shot flashes a warning it then has to take back.
CAPTURE_SLOW_S = 12.0

# After this many failures in a row, say plainly in the log that the camera
# itself needs looking at. The booth keeps running either way.
MAX_CONSECUTIVE_FAILURES = 3

# While idle, how often to look whether the camera is still on USB (or has
# come back). A device-node check or a USB scan: no camera I/O, so it is
# cheap enough to run often, and a camera switched off shows up on screen
# within this long rather than at the next press.
PRESENCE_POLL_S = 2.0


@dataclass(frozen=True)
class Messages:
    """What the screen says around a shot (config.yaml `screen`).

    German, because the guests and the person running the booth read the
    screen, not the log.
    """

    # From the moment the shutter fires until the photo lands. Empty leaves
    # the countdown's last frame up instead.
    capture: str
    # The camera answers but will not fire: a dialog is waiting on its screen.
    not_ready: str
    # No camera at all: switched off, no power, or out of PC Remote mode.
    no_camera: str
    # On USB but not answering. Only a power cycle has been seen to fix it.
    unresponsive: str
    # While a press waits for the camera to connect. Empty for none.
    connecting: str

    @classmethod
    def from_config(cls, screen: dict) -> "Messages":
        return cls(capture=screen.get("capture_message") or "",
                   not_ready=screen["not_ready_message"],
                   no_camera=screen["no_camera_message"],
                   unresponsive=screen.get("unresponsive_message")
                   or screen["no_camera_message"],
                   connecting=screen.get("connecting_message") or "")


def print_tick(remaining: int) -> None:
    """Default countdown display: '3... 2... 1... ' on one line."""
    print(f"{remaining}... ", end="", flush=True)


def countdown(seconds: float, tick=print_tick) -> None:
    """Pause before the shutter, ticking once per remaining whole second.

    Each sleep targets a fixed deadline rather than sleeping a flat second,
    so the total stays accurate instead of drifting by the tick cost. A
    fractional countdown spends the remainder on the first tick, keeping the
    final '1...' a full second long.

    Swap `tick` to drive an LED, a screen, or a buzzer instead of stdout.
    """
    if seconds <= 0:
        return
    deadline = time.monotonic() + seconds
    for remaining in range(math.ceil(seconds), 0, -1):
        tick(remaining)
        time.sleep(max(0.0, (deadline - (remaining - 1)) - time.monotonic()))


def shoot(camera: Camera, countdown_s: float, notify, messages: Messages) -> bool:
    """Count down, then take one photo. False if the camera needs reconnecting.

    `notify` mirrors the console countdown onto the screen, if a viewer is
    attached. On failure the not-ready warning may be left up: the caller
    decides what the screen shows next.
    """
    def tick(remaining: int) -> None:
        print_tick(remaining)
        notify(f"COUNTDOWN {remaining}")

    # Focus while the guests count down rather than after: the shutter then
    # fires about a second after the last digit, even in light too dim for
    # the lens to lock (see Camera.start_focus). With no countdown there is
    # no time to win, so keep the plain path.
    prefocus = countdown_s > 0
    if prefocus:
        camera.start_focus()
    try:
        countdown(countdown_s, tick=tick)
    except BaseException:
        if prefocus:
            camera.end_focus()
        raise
    print("Capturing...")
    if messages.capture:
        notify(f"MESSAGE {messages.capture}")

    saved: list = []
    failure: list[CameraError] = []

    def work() -> None:
        try:
            saved.extend(camera.capture())
        except CameraError as err:
            failure.append(err)

    # The capture runs on a worker so this thread is free to update the
    # screen while it is stuck. The camera is touched from the worker alone,
    # and the worker is always joined below -- never abandoned. Tearing the
    # session down under an in-flight capture wedges the camera so thoroughly
    # that only a power cycle brings it back.
    worker = threading.Thread(target=work, name="capture", daemon=True)
    worker.start()
    worker.join(CAPTURE_SLOW_S)

    warned = worker.is_alive()
    if warned:
        # A shot that has not landed by now is not going to. libgphoto2 still
        # needs the best part of a minute to admit it, and leaving the capture
        # message up for all of that tells the guest to keep smiling at a dead
        # camera.
        print("Camera is not responding to the shutter.", file=sys.stderr)
        notify(f"WARNING {messages.not_ready}")
        worker.join()

    # Only once the worker is done: the camera is never used from two threads.
    if prefocus:
        camera.end_focus()

    if failure:
        print(f"  !! {failure[0]}", file=sys.stderr)
        if not camera.attached():
            # Switched off (or lost power) during the countdown. The
            # caller puts up the no-camera message, which stays until the
            # camera is back -- "confirm the dialog" would send the operator
            # looking for a dialog that does not exist.
            print("  !! The camera is no longer on USB.", file=sys.stderr)
            return False
        if not warned:
            notify(f"WARNING {messages.not_ready}")
            time.sleep(NOT_READY_MESSAGE_S)
        return False

    for path in saved:
        print(f"  -> {path}")
    if warned:
        # It came good in the end: drop the warning rather than leaving it to
        # sit next to the photo that just proved it wrong.
        notify("CLEAR")
    return True


def start_viewer(photo_dir: Path, show_qr: bool) -> subprocess.Popen | None:
    """Launch display.py alongside the booth, watching the photo directory.

    A separate process by design: pygame needs its own event loop, and a
    display crash must not take the camera down with it. display.py reads its
    texts and sizes from config.yaml itself.
    """
    script = Path(__file__).resolve().parent / "display.py"
    command = [sys.executable, str(script), "--dir", str(photo_dir)]
    if not show_qr:
        command.append("--no-qr")

    # main.py runs as root (the access point needs it), but the viewer is a
    # GUI client of the desktop user's compositor and has no business being
    # root. Drop back to the invoking user, restoring the session environment
    # sudo stripped so SDL can still find Wayland.
    env = None
    sudo_uid = os.environ.get("SUDO_UID")
    if os.getuid() == 0 and sudo_uid:
        command = ["setpriv", "--reuid", sudo_uid,
                   "--regid", os.environ.get("SUDO_GID", sudo_uid),
                   "--init-groups", *command]
        env = {**os.environ,
               "HOME": pwd.getpwuid(int(sudo_uid)).pw_dir,
               "XDG_RUNTIME_DIR": f"/run/user/{sudo_uid}"}

    try:
        # stdin is the command channel: countdown digits go down this pipe.
        # Pinned to UTF-8 rather than the locale's encoding -- under systemd
        # or sudo that can still be ASCII, which would choke on the umlauts in
        # the German messages exactly when one needs to be shown.
        return subprocess.Popen(command, stdin=subprocess.PIPE, text=True,
                                encoding="utf-8", env=env)
    except OSError as err:
        print(f"Could not start the viewer: {err}", file=sys.stderr)
        return None


def viewer_notifier(viewer: subprocess.Popen | None):
    """A function that sends one command to the viewer, ignoring failures.

    The booth must keep shooting even if the screen has died, so every write
    error is swallowed rather than propagated.
    """
    if viewer is None or viewer.stdin is None:
        return lambda _command: None

    def send(command: str) -> None:
        try:
            viewer.stdin.write(command + "\n")
            viewer.stdin.flush()
        except (BrokenPipeError, ValueError, OSError):
            pass

    return send


def stop_viewer(viewer: subprocess.Popen, notify) -> None:
    """Shut the viewer down, escalating only if it ignores us.

    Asking over the command pipe first is deterministic. SIGTERM is not:
    pygame installs SDL's signal handlers, which on this build swallow it
    without surfacing a quit event, so terminate() alone could stall until
    the timeout expired and we resorted to SIGKILL.
    """
    notify("QUIT")
    if viewer.stdin is not None:
        try:
            viewer.stdin.close()
        except OSError:
            pass
    for stage in (viewer.terminate, viewer.kill):
        try:
            viewer.wait(timeout=3)
            return
        except subprocess.TimeoutExpired:
            stage()
    try:
        viewer.wait(timeout=3)
    except subprocess.TimeoutExpired:
        print("Viewer would not exit.", file=sys.stderr)


class CameraLink:
    """Keeps a session to the camera, and the screen honest about it.

    Three ways a camera goes missing, each with its own message:
      - off (switched off, no power): gone from USB. Seen at once by
        Camera.attached() and Camera.detect(), with no camera I/O.
      - stuck: on USB, but every connect times out. Measured: 24 s per
        attempt (three 8 s PTP timeouts), and a USB reset did not help; only
        a power cycle did. So a stuck camera is retried only when it reappears
        under a new USB address (it was power-cycled), on a press, or once
        per keep-alive interval -- never every poll.
      - a dialog on the camera: connected, but the shutter will not fire.
        Only a capture can tell, so that one is shoot()'s.

    While the camera is off or stuck, its warning stays on screen until it
    is back, so whoever runs the booth sees it without having to press.
    """

    def __init__(self, camera: Camera, notify, messages: Messages,
                 keepalive_s: float) -> None:
        self.camera = camera
        self.notify = notify
        self.messages = messages
        self.keepalive_s = keepalive_s
        self.connected = False
        self.status: str | None = None   # the standing warning, if any
        self._failed_port: str | None = None
        self._retry_at = 0.0
        self._ping_at = 0.0

    # -- screen ------------------------------------------------------------

    def _set_status(self, text: str | None, *, force: bool = False) -> None:
        if text == self.status and not force:
            return
        self.status = text
        self.notify(f"WARNING {text}" if text else "CLEAR")

    def restore_screen(self) -> None:
        """After a shot: the standing warning, or back to the last photo."""
        self._set_status(self.status, force=True)

    # -- session -----------------------------------------------------------

    def _connect(self, port: str) -> bool:
        self.camera.disconnect()
        try:
            self.camera.connect()
        except CameraError as err:
            print(err, file=sys.stderr)
            self._failed_port = port
            self._retry_at = time.monotonic() + self.keepalive_s
            return False
        self.connected = True
        self._failed_port = None
        self._ping_at = time.monotonic() + self.keepalive_s
        return True

    def _lost(self, why: str) -> None:
        print(why, file=sys.stderr)
        self.camera.disconnect()
        self.connected = False

    def ensure(self, *, pressed: bool = False) -> bool:
        """Get a session if at all possible. True if there is one.

        Updates the standing warning to match. `pressed`: a guest is waiting,
        so a stuck camera is retried now rather than on its schedule.
        """
        if self.connected and not self.camera.attached():
            self._lost("The camera has left USB (switched off or no power).")
        if self.connected:
            return True

        port = self.camera.detect()
        if port is None:
            self._failed_port = None
            # Re-sent on a press, so the press visibly does something.
            self._set_status(self.messages.no_camera, force=pressed)
            return False

        due = (pressed or port != self._failed_port
               or time.monotonic() >= self._retry_at)
        if not due:
            return False
        if pressed and self.messages.connecting:
            self.notify(f"MESSAGE {self.messages.connecting}")
        print(f"Connecting to the camera on {port}...", file=sys.stderr)
        if self._connect(port):
            # On a press the countdown is about to replace the screen anyway.
            if pressed:
                self.status = None
            else:
                self._set_status(None)
            return True
        self._set_status(self.messages.unresponsive, force=pressed)
        return False

    def idle(self) -> None:
        """Between presses: notice a camera going or coming, keep it awake."""
        if not self.ensure():
            return
        if time.monotonic() < self._ping_at:
            return
        self._ping_at = time.monotonic() + self.keepalive_s
        if not self.camera.ping():
            self.after_failure()

    def after_failure(self) -> None:
        """A shot or keep-alive failed: rebuild the session for the next press.

        Usually the session died (camera slept, cable knocked, a dialog left
        the shutter unresponsive), or the camera is gone altogether.
        """
        self._lost("Reconnecting...")
        self.ensure()


def run(config: dict, *, mock_camera: bool = False,
        display: bool = True, show_qr: bool = True) -> int:
    """The booth loop. Returns the process exit code.

    `config` is the whole of config.yaml (pbcommon.load_config()); the rest
    are main.py's run-mode flags.
    """
    settings = config["booth"]
    messages = Messages.from_config(config["screen"])
    photo_dir = Path(config["gallery"]["photo_dir"])
    countdown_s = max(0.0, float(settings["countdown_seconds"]))
    keepalive_s = float(settings["keepalive_seconds"])
    gpio_pin = settings.get("gpio_pin")  # null in config.yaml: keyboard only

    delete_after_download = bool(settings.get("delete_after_download", False))
    if mock_camera:
        camera = MockCamera(output_dir=photo_dir,
                            delete_after_download=delete_after_download)
    else:
        camera = Camera(output_dir=photo_dir,
                        delete_after_download=delete_after_download,
                        image_quality=settings.get("image_quality"))

    viewer = start_viewer(photo_dir, show_qr) if display else None
    notify = viewer_notifier(viewer)

    # A missing camera is not fatal. One that is asleep, switched off, or in
    # the wrong USB mode is fixed at the camera, and the booth exiting would
    # take the screen and the guest Wi-Fi down with it -- so it starts anyway,
    # says so on screen, and picks the camera up as soon as it appears.
    link = CameraLink(camera, notify, messages, keepalive_s)
    link.ensure()

    try:
        with Trigger(pin=gpio_pin,
                     bounce_time=float(settings["bounce_seconds"])) as trigger:
            how = ("Press the button or Enter" if trigger.has_button
                   else "Press Enter")
            ready_msg = f"Ready. {how} to shoot, Ctrl-C to quit."
            if countdown_s:
                ready_msg += f" ({countdown_s:g}s countdown)"
            print(ready_msg)

            failures = 0
            while True:
                event = trigger.wait(PRESENCE_POLL_S)
                if event is Event.QUIT:
                    return 0
                if event is not Event.TRIGGER:
                    link.idle()
                    continue

                # Checked before the countdown: counting down for a camera
                # that is off only to then fail helps nobody.
                if link.ensure(pressed=True):
                    if shoot(camera, countdown_s, notify, messages):
                        failures = 0
                    else:
                        # Never give up and exit, however long it stays
                        # broken: the booth is unattended and the cure is at
                        # the camera. Once that is dealt with, the next press
                        # just works.
                        failures += 1
                        if failures >= MAX_CONSECUTIVE_FAILURES:
                            print(f"Camera has failed {failures} times in a "
                                  f"row. Still listening -- check the camera "
                                  f"is on, set to PC Remote, and has no "
                                  f"dialog waiting on its screen.",
                                  file=sys.stderr)
                        link.after_failure()
                        link.restore_screen()
                else:
                    print("  !! No camera to shoot with.", file=sys.stderr)
                trigger.drain()  # drop triggers mashed during the countdown
    except KeyboardInterrupt:
        print()
        return 0
    finally:
        camera.disconnect()
        if viewer is not None:
            stop_viewer(viewer, notify)
