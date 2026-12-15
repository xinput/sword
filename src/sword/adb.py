import os
import subprocess
from dataclasses import dataclass
from pathlib import Path


@dataclass(frozen=True)
class Result:
    ok: bool
    stdout: str
    stderr: str
    exit_code: int


def serial(host: str, port: int) -> str:
    return f"{host}:{port}"


# pm/am/settings report many refusals on stdout with exit code 0 when adb has no shell_v2 (older devices)
FAILURE_PREFIXES = (
    "Failure",
    "Error:",
    "Security exception:",  # pm grant/revoke of a permission the app does not request
    "Operation not allowed:",  # pm grant of a non-runtime permission
)


def _looks_failed(text: str) -> bool:
    for line in text.splitlines():
        s = line.strip()
        if s.startswith(FAILURE_PREFIXES) or "Exception occurred" in s:
            return True
    return False


def install_timeout(apk: Path) -> float:
    """Seconds for `adb install`: the push at about 1 MB/s plus time to verify and optimize, 5 to 60 minutes.

    Killing adb mid-install fails the step while the device may still finish it, and in a rollback that already
    uninstalled the app it leaves the app missing, so this errs long.
    """
    try:
        size = apk.stat().st_size
    except OSError:
        size = 0
    return min(3600, max(300, size / 1_000_000 + 120))


def _state_from_error(text: str) -> str:
    """The transport state an `adb get-state` error names; "" for `device 'X' not found` or anything else."""
    for line in text.splitlines():
        s = line.strip().lower()
        if s.startswith("error: device offline"):
            return "offline"
        if s.startswith("error: device unauthorized"):
            return "unauthorized"
    return ""


class Adb:
    def __init__(self, key_file: Path, binary: str = "adb", timeout: float = 60):
        self.key_file = key_file
        self.binary = binary
        self.timeout = timeout

    def _run(self, args: list[str], timeout: float | None = None) -> Result:
        env = {**os.environ, "ADB_VENDOR_KEYS": str(self.key_file)}
        try:
            p = subprocess.run(
                [self.binary, *args],
                check=False,
                capture_output=True,
                text=True,
                # a non-UTF-8 file name or app label must not fail the whole call
                errors="replace",
                timeout=timeout or self.timeout,
                env=env,
                stdin=subprocess.DEVNULL,
            )
        except subprocess.TimeoutExpired:
            return Result(False, "", f"timeout after {timeout or self.timeout}s", -1)
        except OSError as e:
            return Result(False, "", str(e), -1)
        except ValueError as e:  # an argument with a NUL byte: fail this command, never the whole run
            return Result(False, "", f"invalid argument: {e}", -1)
        out = p.stdout.replace("\r", "")
        err = p.stderr.replace("\r", "")
        ok = p.returncode == 0 and not _looks_failed(out) and not _looks_failed(err)
        return Result(ok, out, err, p.returncode)

    def connect(self, serial: str, timeout: float | None = None) -> Result:
        return self._run(["connect", serial], timeout)

    def disconnect(self, serial: str, timeout: float | None = None) -> Result:
        return self._run(["disconnect", serial], timeout)

    def get_state(self, serial: str, timeout: float | None = None) -> str:
        """`device`, `offline`, `unauthorized` (and other adb states), or "" when adb knows no such device.

        adb reports an offline or unauthorised transport as an error (`error: device offline`, exit code 1), not
        on stdout, so those messages are mapped back to the state.
        """
        r = self._run(["-s", serial, "get-state"], timeout)
        if r.ok:
            return r.stdout.strip()
        return _state_from_error(r.stderr + "\n" + r.stdout)

    def shell(self, serial: str, *args: str, timeout: float | None = None) -> Result:
        return self._run(["-s", serial, "shell", *args], timeout)

    def install(self, serial: str, apk: Path, downgrade: bool = False) -> Result:
        # -d lets Android accept an older versionCode (only rollback runs ask for it)
        args = ["-s", serial, "install", "-r", *(["-d"] if downgrade else []), str(apk)]
        return self._run(args, install_timeout(apk))

    def pull(self, serial: str, remote: str, local: Path, timeout: float | None = None) -> Result:
        return self._run(["-s", serial, "pull", remote, str(local)], timeout)

    def push(self, serial: str, local: Path, remote: str, timeout: float | None = None) -> Result:
        return self._run(["-s", serial, "push", str(local), remote], timeout)


def ensure_pubkey(key_file: Path, cache_dir: Path, binary: str = "adb") -> Path:
    """Return path of the public key; derive it into cache_dir if the key mount has none."""
    pub = key_file.with_name(key_file.name + ".pub")
    if pub.exists():
        return pub
    out = cache_dir / "adbkey.pub"
    r = subprocess.run(
        [binary, "pubkey", str(key_file)], check=False, capture_output=True, text=True, stdin=subprocess.DEVNULL
    )
    if r.returncode != 0:
        raise RuntimeError(f"adb pubkey failed: {r.stderr.strip()}")
    cache_dir.mkdir(parents=True, exist_ok=True)
    out.write_text(r.stdout)
    return out


class FakeAdb:
    """Test double with the same interface as Adb."""

    def __init__(self) -> None:
        self.replies: dict[str, Result | str | list] = {}
        self.calls: list[tuple] = []
        self.states: list[str] = ["device"]
        self.fail_on: set[str] = set()
        # (action, timeout) per pull and push, kept apart from `calls` so their tuples stay as they are
        self.transfer_timeouts: list[tuple[str, float | None]] = []

    @staticmethod
    def _ok(stdout: str = "") -> Result:
        return Result(True, stdout, "", 0)

    @staticmethod
    def _failed() -> Result:
        return Result(False, "", "failed", 1)

    def _simple(self, key: str) -> Result:
        return self._failed() if key in self.fail_on else self._ok()

    def connect(self, serial: str, timeout: float | None = None) -> Result:
        self.calls.append(("connect", serial))
        return self._simple(f"connect {serial}")

    def disconnect(self, serial: str, timeout: float | None = None) -> Result:
        self.calls.append(("disconnect", serial))
        return self._simple(f"disconnect {serial}")

    def get_state(self, serial: str, timeout: float | None = None) -> str:
        self.calls.append(("get_state", serial))
        if not self.states:
            return ""
        return self.states.pop(0) if len(self.states) > 1 else self.states[0]

    def _reply(self, cmd: str, exact: bool = False) -> Result | str | None:
        """The reply for `cmd`: the longest matching prefix, or (`exact`) the key equal to `cmd`.

        A list replies in turn; its last item repeats.
        """
        matches = [k for k in self.replies if k == cmd] if exact else [k for k in self.replies if cmd.startswith(k)]
        if not matches:
            return None
        reply = self.replies[max(matches, key=len)]
        if isinstance(reply, list):
            reply = reply.pop(0) if len(reply) > 1 else reply[0]
        return reply

    def shell(self, serial: str, *args: str, timeout: float | None = None) -> Result:
        cmd = " ".join(args)
        self.calls.append(("shell", serial, cmd))
        if cmd in self.fail_on:
            return self._failed()
        reply = self._reply(cmd)
        if reply is None:
            return self._ok()
        if isinstance(reply, Result):
            return reply
        return self._ok(reply)

    def install(self, serial: str, apk: Path, downgrade: bool = False) -> Result:
        flag = ("-d",) if downgrade else ()
        self.calls.append(("install", serial, str(apk), *flag))
        if not Path(apk).is_file():  # a real adb stats the APK first and gets no further
            return Result(False, "", f"adb: failed to stat {apk}: No such file or directory", 1)
        key = " ".join(("install", serial, str(apk), *flag))
        if key in self.fail_on:
            return self._failed()
        # exact: a reply for the plain install never answers the -d one (or the other way round)
        reply = self._reply(key, exact=True)
        if reply is None:
            return self._ok()
        if isinstance(reply, Result):
            return reply
        # like a real install: a "Failure [...]" line in the output fails it
        return Result(not _looks_failed(reply), reply, "", 0)

    def pull(self, serial: str, remote: str, local: Path, timeout: float | None = None) -> Result:
        self.calls.append(("pull", serial, remote, str(local)))
        self.transfer_timeouts.append(("pull", timeout))
        return self._simple(f"pull {serial} {remote} {local}")

    def push(self, serial: str, local: Path, remote: str, timeout: float | None = None) -> Result:
        self.calls.append(("push", serial, local, remote))
        self.transfer_timeouts.append(("push", timeout))
        return self._simple(f"push {serial} {local} {remote}")
