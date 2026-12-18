#!/usr/bin/python3
"""
Thorough test harness for safe-shutdown / safe-reboot (grouped Compose tree UI).
Includes:
  1. VT100/ANSI screen emulator over real PTYs (multiple terminal sizes + mid-run resize)
  2. Multi-stack + standalone/dangling containers (Labels: null / {})
  3. --stack filtering & safety guards
  4. Sequential stack-by-stack + reverse-dependency ordering (including cycles)
  5. Grace-period color warning (>=75% yellow, >=90% red)
  6. SIGKILL (137), OOM, --rm, FAIL, unless-stopped, Ctrl+C, daemon-down, LANG=C, help
"""

from __future__ import annotations

import fcntl
import json
import os
import pty
import re
import select
import signal
import stat
import struct
import subprocess
import tempfile
import termios
import time
from pathlib import Path
from typing import List, Tuple

REPO_ROOT = Path(__file__).resolve().parent.parent
SAFE_SHUTDOWN = REPO_ROOT / "safe-shutdown"
_REBOOT_TMPDIR = tempfile.TemporaryDirectory(prefix="safe-reboot-test-")
SAFE_REBOOT = Path(_REBOOT_TMPDIR.name) / "safe-reboot"
SAFE_REBOOT.symlink_to(SAFE_SHUTDOWN)


class VT100Screen:
    """Minimal faithful VT100/ANSI screen + scrollback emulator for verifying TUI rendering."""

    def __init__(self, cols: int, rows: int) -> None:
        self.cols = cols
        self.rows = rows
        self.grid: List[List[str]] = [[" "] * cols for _ in range(rows)]
        self.scrollback: List[str] = []
        self.cx = 0
        self.cy = 0
        self.cursor_visible = True
        self.wrap_count = 0
        self.sync_depth = 0
        self._buf = ""

    def resize(self, cols: int, rows: int) -> None:
        new_grid: List[List[str]] = [[" "] * cols for _ in range(rows)]
        for r in range(min(self.rows, rows)):
            for c in range(min(self.cols, cols)):
                new_grid[r][c] = self.grid[r][c]
        self.grid = new_grid
        self.cols = cols
        self.rows = rows
        self.cx = min(self.cx, cols - 1)
        self.cy = min(self.cy, rows - 1)

    def _newline(self) -> None:
        if self.cy < self.rows - 1:
            self.cy += 1
        else:
            self.scrollback.append("".join(self.grid[0]).rstrip())
            self.grid.pop(0)
            self.grid.append([" "] * self.cols)

    def feed(self, data: str) -> None:
        s = self._buf + data
        self._buf = ""
        i = 0
        n = len(s)
        while i < n:
            ch = s[i]
            if ch == "\x1b":
                if i + 1 >= n:
                    self._buf = s[i:]
                    break
                if s[i + 1] == "[":
                    m = re.match(r"\x1b\[([0-9;?]*)([a-zA-Z])", s[i:])
                    if not m:
                        self._buf = s[i:]
                        break
                    params, cmd = m.group(1), m.group(2)
                    self._handle_csi(params, cmd)
                    i += len(m.group(0))
                    continue
                i += 2
                continue
            elif ch == "\r":
                self.cx = 0
            elif ch == "\n":
                self._newline()
            elif ch >= " " or ord(ch) > 127:
                if self.cx >= self.cols:
                    self.wrap_count += 1
                    self.cx = 0
                    self._newline()
                self.grid[self.cy][self.cx] = ch
                self.cx += 1
            i += 1

    def _handle_csi(self, params: str, cmd: str) -> None:
        if params.startswith("?"):
            code = params[1:]
            if code == "25":
                self.cursor_visible = (cmd == "h")
            elif code == "2026":
                self.sync_depth += 1 if cmd == "h" else -1
            return

        if cmd == "A":
            n = int(params) if params else 1
            self.cy = max(0, self.cy - n)
        elif cmd == "B":
            n = int(params) if params else 1
            self.cy = min(self.rows - 1, self.cy + n)
        elif cmd == "K":
            mode = int(params) if params else 0
            if mode == 2:
                self.grid[self.cy] = [" "] * self.cols
            elif mode == 0:
                for c in range(self.cx, self.cols):
                    self.grid[self.cy][c] = " "
        elif cmd == "J":
            mode = int(params) if params else 0
            if mode == 0:
                for c in range(self.cx, self.cols):
                    self.grid[self.cy][c] = " "
                for r in range(self.cy + 1, self.rows):
                    self.grid[r] = [" "] * self.cols
            elif mode == 2:
                self.grid = [[" "] * self.cols for _ in range(self.rows)]
        elif cmd == "m":
            pass

    def full_lines(self) -> List[str]:
        lines = list(self.scrollback) + ["".join(r).rstrip() for r in self.grid]
        while lines and lines[-1] == "":
            lines.pop()
        return lines


def run_in_pty(
    cmd: List[str],
    cols: int = 80,
    rows: int = 24,
    env: dict | None = None,
    resize_after: Tuple[float, int, int] | None = None,
    send_sigint_after: float | None = None,
) -> Tuple[int, VT100Screen, str]:
    master_fd, slave_fd = pty.openpty()
    fcntl.ioctl(slave_fd, termios.TIOCSWINSZ, struct.pack("HHHH", rows, cols, 0, 0))

    run_env = dict(os.environ if env is None else env)
    run_env["TERM"] = "xterm-256color"

    proc = subprocess.Popen(
        cmd,
        stdin=slave_fd,
        stdout=slave_fd,
        stderr=slave_fd,
        env=run_env,
        close_fds=True,
        preexec_fn=os.setsid,
    )
    os.close(slave_fd)

    screen = VT100Screen(cols, rows)
    raw_chunks: List[str] = []
    start = time.monotonic()
    resized = False
    sigint_sent = False

    try:
        while True:
            now = time.monotonic() - start
            if resize_after and not resized and now >= resize_after[0]:
                _, new_c, new_r = resize_after
                fcntl.ioctl(master_fd, termios.TIOCSWINSZ, struct.pack("HHHH", new_r, new_c, 0, 0))
                screen.resize(new_c, new_r)
                os.killpg(os.getpgid(proc.pid), signal.SIGWINCH)
                resized = True

            if send_sigint_after and not sigint_sent and now >= send_sigint_after:
                os.killpg(os.getpgid(proc.pid), signal.SIGINT)
                sigint_sent = True

            rlist, _, _ = select.select([master_fd], [], [], 0.03)
            if rlist:
                try:
                    chunk = os.read(master_fd, 65536)
                    if not chunk:
                        break
                    text = chunk.decode("utf-8", errors="replace")
                    raw_chunks.append(text)
                    screen.feed(text)
                except OSError:
                    break
            elif proc.poll() is not None:
                while True:
                    r2, _, _ = select.select([master_fd], [], [], 0.02)
                    if not r2:
                        break
                    try:
                        chunk = os.read(master_fd, 65536)
                        if not chunk:
                            break
                        text = chunk.decode("utf-8", errors="replace")
                        raw_chunks.append(text)
                        screen.feed(text)
                    except OSError:
                        break
                break
    finally:
        os.close(master_fd)

    rc = proc.wait(timeout=5)
    return rc, screen, "".join(raw_chunks)


def make_mock_docker(tmpdir: Path, scenario: dict) -> Path:
    scen_file = tmpdir / "scenario.json"
    scen_file.write_text(json.dumps(scenario))

    mock_path = tmpdir / "docker"
    mock_path.write_text(
        f"""#!/usr/bin/python3
import json, sys, time
from pathlib import Path

scen = json.loads(Path({str(scen_file)!r}).read_text())
args = sys.argv[1:]
if not args:
    sys.exit(1)

cmd = args[0]
if cmd == "ps":
    if scen.get("daemon_down"):
        sys.stderr.write("Cannot connect to the Docker daemon at unix:///var/run/docker.sock.\\n")
        sys.exit(1)
    for c in scen["containers"]:
        print(c["Id"])
    sys.exit(0)

if cmd == "inspect":
    if "--format" in args:
        name = args[-1]
        for c in scen["containers"]:
            if c["Name"].lstrip("/") == name or c["Id"] == name:
                beh = c.get("_behavior", {{}})
                if beh.get("auto_remove"):
                    sys.stderr.write(f"Error: No such object: {{name}}\\n")
                    sys.exit(1)
                ec = beh.get("exit_code", 0)
                running = "true" if beh.get("still_running") else "false"
                oom = "true" if beh.get("oom") else "false"
                print(f"{{ec}} {{running}} {{oom}}")
                sys.exit(0)
        sys.exit(1)
    else:
        ids = set(args[1:])
        out = [c for c in scen["containers"] if c["Id"] in ids]
        print(json.dumps(out))
        sys.exit(0)

if cmd == "stop":
    name = args[-1]
    for c in scen["containers"]:
        if c["Name"].lstrip("/") == name:
            beh = c.get("_behavior", {{}})
            time.sleep(beh.get("delay", 0.2))
            if beh.get("stop_rc", 0) != 0:
                sys.stderr.write(beh.get("stderr", "Error response from daemon: failed to stop\\n"))
                sys.exit(beh["stop_rc"])
            print(name)
            sys.exit(0)
    sys.exit(1)

sys.exit(1)
"""
    )
    mock_path.chmod(mock_path.stat().st_mode | stat.S_IXUSR)
    return mock_path


def make_container(
    idx: int,
    name: str,
    *,
    delay: float = 0.2,
    stop_timeout: int | None = None,
    restart: str = "always",
    project: str | None = "stack",
    service: str | None = None,
    depends_on: str = "",
    null_labels: bool = False,
    exit_code: int = 0,
    oom: bool = False,
    auto_remove: bool = False,
    stop_rc: int = 0,
    still_running: bool = False,
) -> dict:
    if null_labels:
        labels = None
    elif project is None:
        labels = {}
    else:
        labels = {
            "com.docker.compose.project": project,
            "com.docker.compose.service": service or name,
            "com.docker.compose.depends_on": depends_on,
        }
    return {
        "Id": f"cid{idx:04d}",
        "Name": f"/{name}",
        "Config": {
            "StopTimeout": stop_timeout,
            "Labels": labels,
        },
        "HostConfig": {
            "RestartPolicy": {"Name": restart},
        },
        "_behavior": {
            "delay": delay,
            "exit_code": exit_code,
            "oom": oom,
            "auto_remove": auto_remove,
            "stop_rc": stop_rc,
            "still_running": still_running,
        },
    }


def assert_true(cond: bool, msg: str) -> None:
    if not cond:
        raise AssertionError(msg)


def test_live_host_pty_dry_runs() -> None:
    print("[1/8] Live host PTY dry-run (grouped tree, sequential & quick, 80x24)...")
    for mode, prog in [(["--dry-run"], SAFE_SHUTDOWN), (["--dry-run", "quick"], SAFE_REBOOT)]:
        rc, scr, _ = run_in_pty([str(prog), *mode], cols=80, rows=24)
        lines = scr.full_lines()
        text = "\n".join(lines)
        assert_true(rc == 0, f"Expected rc=0, got {rc}")
        assert_true(scr.cursor_visible, "Cursor was left hidden!")
        assert_true(scr.wrap_count == 0, f"Unexpected wraps: {scr.wrap_count}")
        assert_true(scr.sync_depth == 0, f"Unbalanced sync markers: {scr.sync_depth}")
        assert_true("homeassistant  (7/7)" in text, f"Missing stack header:\n{text}")
        assert_true("├─" in text and "└─" in text, f"Missing tree connectors:\n{text}")
        bar_lines = [l for l in lines if "100%" in l]
        assert_true(len(bar_lines) == 1, f"Expected 1 final 100% bar, got {bar_lines}")
        ok_lines = [l for l in lines if "OK (" in l]
        assert_true(len(ok_lines) == 7, f"Expected 7 OK lines, got {len(ok_lines)}")
        print(f"  OK ({prog.name} {' '.join(mode)}): 0 wraps, 1 final bar")
        for l in lines:
            print("    |", l)


def test_multi_stack_and_dangling_containers() -> None:
    print("[2/8] Multi-stack (homeassistant + jellyfin_family + dangling/standalone) across 80x28, 80x11, 42x24...")
    containers = [
        # homeassistant stack (7)
        make_container(1, "zigbee2mqtt", project="homeassistant", delay=0.55, stop_timeout=40, depends_on="mqtt:service_started:false"),
        make_container(2, "esphome", project="homeassistant", delay=0.15, depends_on="homeassistant:service_started:false"),
        make_container(3, "matter-server", project="homeassistant", delay=0.25),
        make_container(4, "homeassistant", project="homeassistant", delay=0.75, stop_timeout=180),
        make_container(5, "mqdockerup", project="homeassistant", delay=0.12),
        make_container(6, "mosquitto", project="homeassistant", service="mqtt", delay=0.10),
        make_container(7, "otbr", project="homeassistant", delay=0.30),
        # jellyfin_family stack (6)
        make_container(8, "jellyfin", project="jellyfin_family", delay=0.22),
        make_container(9, "sonarr", project="jellyfin_family", delay=0.20),
        make_container(10, "radarr", project="jellyfin_family", delay=0.24),
        make_container(11, "prowlarr", project="jellyfin_family", delay=0.18),
        make_container(12, "qbittorrent", project="jellyfin_family", delay=0.35),
        make_container(13, "jellyseerr", project="jellyfin_family", delay=0.12),
        # dangling / non-compose containers (one empty labels {}, one null labels)
        make_container(14, "ad-hoc-nginx", project=None, delay=0.15),
        make_container(15, "legacy-backup", null_labels=True, delay=0.28),
    ]
    with tempfile.TemporaryDirectory() as td:
        tmp = Path(td)
        make_mock_docker(tmp, {"containers": containers})
        env = dict(os.environ)
        env["PATH"] = f"{tmp}:{env['PATH']}"

        for cols, rows, label in [
            (80, 28, "80x28 full tree"),
            (80, 11, "80x11 short viewport + auto-collapse"),
            (42, 24, "42x24 narrow"),
        ]:
            rc, scr, _ = run_in_pty([str(SAFE_SHUTDOWN), "quick", "--stop-only"], cols=cols, rows=rows, env=env)
            lines = scr.full_lines()
            text = "\n".join(lines)
            assert_true(rc == 0, f"{label}: rc={rc}")
            assert_true(scr.cursor_visible, f"{label}: cursor hidden")
            assert_true(scr.wrap_count == 0, f"{label}: wrapped {scr.wrap_count} times")
            bar_lines = [l for l in lines if "100%" in l]
            assert_true(len(bar_lines) == 1, f"{label}: expected 1 final bar, got {bar_lines}")
            ok_lines = [l for l in lines if "OK (" in l]
            assert_true(len(ok_lines) == 15, f"{label}: expected 15 OK lines, got {len(ok_lines)}")
            assert_true("homeassistant" in text and "jellyfin_family" in text and "standalone" in text, f"{label}: missing stack headers")
            # Ensure standalone is placed LAST
            assert_true(
                text.index("homeassistant  (7/7)") < text.index("jellyfin_family  (6/6)") < text.index("standalone  (2/2)"),
                f"{label}: wrong stack order!\n{text}",
            )
            print(f"  OK ({label}): 15/15 stopped, 3 groups (incl. standalone), 0 wraps, 1 final bar")
            if label == "80x28 full tree":
                for l in lines:
                    print("    |", l)


def test_sequential_stack_by_stack_and_dependencies() -> None:
    print("[3/8] Sequential stack-by-stack ordering + reverse depends_on + cycle safety...")
    containers = [
        make_container(1, "dangling-one", null_labels=True, delay=0.05),
        make_container(2, "mosquitto", project="homeassistant", service="mqtt", delay=0.05),
        make_container(3, "homeassistant", project="homeassistant", service="homeassistant", depends_on="mqtt:service_started:false", delay=0.05),
        make_container(4, "esphome", project="homeassistant", service="esphome", depends_on="homeassistant:service_started:false", delay=0.05),
        make_container(5, "cycle-a", project="media", service="cycle-a", depends_on="cycle-b", delay=0.05),
        make_container(6, "cycle-b", project="media", service="cycle-b", depends_on="cycle-a", delay=0.05),
    ]
    with tempfile.TemporaryDirectory() as td:
        tmp = Path(td)
        make_mock_docker(tmp, {"containers": containers})
        env = dict(os.environ)
        env["PATH"] = f"{tmp}:{env['PATH']}"

        proc = subprocess.run(
            [str(SAFE_SHUTDOWN), "--stop-only", "--plain"],
            capture_output=True,
            text=True,
            env=env,
        )
        assert_true(proc.returncode == 0, f"rc={proc.returncode} stderr={proc.stderr}")
        out = proc.stdout
        pos_ha_hdr = out.index("[homeassistant]")
        pos_esp = out.index("esphome:")
        pos_ha = out.index("homeassistant:")
        pos_mq = out.index("mosquitto:")
        pos_media_hdr = out.index("[media]")
        pos_standalone_hdr = out.index("[standalone]")
        pos_dangling = out.index("dangling-one:")
        assert_true(
            pos_ha_hdr < pos_esp < pos_ha < pos_mq < pos_media_hdr < pos_standalone_hdr < pos_dangling,
            f"Wrong stack/dependency order!\n{out}",
        )
        print("  OK: [homeassistant] (esphome -> homeassistant -> mosquitto) -> [media] -> [standalone]")


def test_stack_filter_and_safety_guard() -> None:
    print("[4/8] --stack filter (named stack, standalone, missing warning, power-action guard)...")
    containers = [
        make_container(1, "ha", project="homeassistant", delay=0.05),
        make_container(2, "jf", project="jellyfin_family", delay=0.05),
        make_container(3, "lone-wolf", project=None, delay=0.05),
    ]
    with tempfile.TemporaryDirectory() as td:
        tmp = Path(td)
        make_mock_docker(tmp, {"containers": containers})
        env = dict(os.environ)
        env["PATH"] = f"{tmp}:{env['PATH']}"

        # Guard: --stack without --dry-run / --stop-only must fail with exit 2
        p_guard = subprocess.run([str(SAFE_SHUTDOWN), "--stack", "homeassistant"], capture_output=True, text=True, env=env)
        assert_true(p_guard.returncode == 2, f"Expected exit 2, got {p_guard.returncode}")

        # --stack standalone
        p_stand = subprocess.run(
            [str(SAFE_SHUTDOWN), "--stop-only", "--stack", "standalone", "--plain"],
            capture_output=True,
            text=True,
            env=env,
        )
        assert_true(p_stand.returncode == 0, p_stand.stderr)
        assert_true("lone-wolf:" in p_stand.stdout and "ha:" not in p_stand.stdout and "jf:" not in p_stand.stdout, p_stand.stdout)

        # Missing stack warning lists running stacks
        p_miss = subprocess.run(
            [str(SAFE_SHUTDOWN), "--dry-run", "--stack", "nonexistent", "--plain"],
            capture_output=True,
            text=True,
            env=env,
        )
        assert_true("not found: nonexistent" in p_miss.stderr and "homeassistant" in p_miss.stderr, p_miss.stderr)
        print("  OK: --stack filtering, standalone targeting, and safety guard verified")


def test_grace_period_warning_colors() -> None:
    print("[5/8] Grace-period >=75% yellow & >=90% red timer escalation...")
    containers = [make_container(1, "slow-db", project="homeassistant", delay=1.1, stop_timeout=1)]
    with tempfile.TemporaryDirectory() as td:
        tmp = Path(td)
        make_mock_docker(tmp, {"containers": containers})
        env = dict(os.environ)
        env["PATH"] = f"{tmp}:{env['PATH']}"

        rc, scr, raw = run_in_pty([str(SAFE_SHUTDOWN), "--stop-only"], cols=80, rows=24, env=env)
        assert_true(rc == 0, f"rc={rc}")
        # Yellow (\x1b[1;33m) and Red (\x1b[1;31m) timer colors should appear before /1s
        assert_true("\x1b[1;33m0.8s" in raw or "\x1b[1;33m0.7s" in raw or "\x1b[1;33m0.9s" in raw, "Expected yellow timer >=75%")
        assert_true("\x1b[1;31m0.9s" in raw or "\x1b[1;31m1.0s" in raw, "Expected red timer >=90%")
        print("  OK: Timer shifted magenta -> yellow (>=75%) -> red (>=90%) cleanly")


def test_mid_run_resize_both_modes() -> None:
    print("[6/8] Mid-run terminal resize (80x28 -> 50x10) in quick and sequential modes...")
    containers = [
        make_container(i, f"svc-{i:02d}", project="stack_a" if i < 6 else "stack_b", delay=0.18 + (i % 4) * 0.14)
        for i in range(12)
    ]
    with tempfile.TemporaryDirectory() as td:
        tmp = Path(td)
        make_mock_docker(tmp, {"containers": containers})
        env = dict(os.environ)
        env["PATH"] = f"{tmp}:{env['PATH']}"

        for extra, label in [(["quick"], "quick"), ([], "sequential")]:
            rc, scr, _ = run_in_pty(
                [str(SAFE_SHUTDOWN), *extra, "--stop-only"],
                cols=80,
                rows=28,
                env=env,
                resize_after=(0.35, 50, 10),
            )
            lines = scr.full_lines()
            assert_true(rc == 0, f"{label} resize rc={rc}")
            assert_true(scr.cursor_visible, f"{label} cursor hidden")
            assert_true(scr.wrap_count == 0, f"{label} wrapped {scr.wrap_count} times")
            bar_lines = [l for l in lines if "100%" in l]
            assert_true(len(bar_lines) == 1, f"{label} expected 1 final bar, got {bar_lines}")
            print(f"  OK ({label} resize 80x28 -> 50x10): 0 wraps, 1 final bar, cursor restored")


def test_sigkill_oom_rm_fail_and_unless_stopped() -> None:
    print("[7/8] Edge cases: SIGKILL, OOM, --rm, FAIL, unless-stopped, and help subcommand...")
    containers = [
        make_container(1, "clean-svc", project="app", delay=0.12, exit_code=0),
        make_container(2, "slow-killed", project="app", delay=0.15, exit_code=137, oom=False, restart="unless-stopped"),
        make_container(3, "oom-killed", project="app", delay=0.12, exit_code=137, oom=True),
        make_container(4, "ephemeral-rm", project=None, delay=0.12, auto_remove=True),
        make_container(5, "broken-stop", project=None, delay=0.12, stop_rc=1, still_running=True),
    ]
    with tempfile.TemporaryDirectory() as td:
        tmp = Path(td)
        make_mock_docker(tmp, {"containers": containers})
        env = dict(os.environ)
        env["PATH"] = f"{tmp}:{env['PATH']}"

        rc, scr, _ = run_in_pty([str(SAFE_REBOOT), "--stop-only"], cols=100, rows=24, env=env)
        text = "\n".join(scr.full_lines())
        assert_true(rc == 0, f"rc={rc}")
        assert_true("KILLED (SIGKILL," in text, text)
        assert_true("KILLED (OOM," in text, text)
        assert_true("FAIL (" in text, text)
        assert_true("1 container hit SIGKILL (slow-killed)" in text, text)
        assert_true("1 container exited via OOM (oom-killed)" in text, text)
        assert_true("slow-killed uses 'restart: unless-stopped'" in text, text)

        p_help = subprocess.run([str(SAFE_SHUTDOWN), "help"], capture_output=True, text=True)
        assert_true(p_help.returncode == 0 and "usage: safe-shutdown" in p_help.stdout, p_help.stdout)
        print("  OK: All failure/warning classifications & 'help' subcommand passed")


def test_ctrl_c_daemon_down_and_locale() -> None:
    print("[8/8] Ctrl+C cleanup, Docker daemon down, non-TTY plain, and stripped LANG=C...")
    containers = [make_container(i, f"slow-{i}", project="app", delay=3.0) for i in range(4)]
    with tempfile.TemporaryDirectory() as td:
        tmp = Path(td)
        make_mock_docker(tmp, {"containers": containers})
        env = dict(os.environ)
        env["PATH"] = f"{tmp}:{env['PATH']}"

        rc, scr, _ = run_in_pty(
            [str(SAFE_SHUTDOWN), "quick", "--stop-only"],
            cols=80,
            rows=24,
            env=env,
            send_sigint_after=0.45,
        )
        assert_true(rc == 130, f"Expected 130, got {rc}")
        assert_true(scr.cursor_visible, "Cursor left hidden after Ctrl+C!")
        assert_true("Aborted by user" in "\n".join(scr.full_lines()), "Missing abort message")

        # Daemon down
        make_mock_docker(tmp, {"daemon_down": True, "containers": []})
        p_down = subprocess.run([str(SAFE_SHUTDOWN), "--dry-run"], capture_output=True, text=True, env=env)
        assert_true(p_down.returncode == 1 and "Cannot connect to the Docker daemon" in p_down.stderr, p_down.stderr)

        # Stripped LANG=C in PTY + piped non-TTY
        make_mock_docker(tmp, {"containers": [make_container(1, "alpha", project="app", delay=0.1)]})
        c_env = {"PATH": f"{tmp}:/usr/bin:/bin", "LANG": "C", "LC_ALL": "C"}
        p_pipe = subprocess.run([str(SAFE_SHUTDOWN), "quick", "--stop-only"], capture_output=True, text=True, env=c_env)
        assert_true(p_pipe.returncode == 0 and "\x1b[" not in p_pipe.stdout, p_pipe.stdout)

        rc2, scr2, _ = run_in_pty([str(SAFE_SHUTDOWN), "quick", "--stop-only"], cols=80, rows=24, env=c_env)
        t2 = "\n".join(scr2.full_lines())
        assert_true(rc2 == 0 and "█" in t2 and "└─" in t2 and "\ufffd" not in t2, t2)
        print("  OK: Ctrl+C, daemon-down, non-TTY, and UTF-8 tree/bar under LANG=C all passed")


if __name__ == "__main__":
    test_live_host_pty_dry_runs()
    test_multi_stack_and_dangling_containers()
    test_sequential_stack_by_stack_and_dependencies()
    test_stack_filter_and_safety_guard()
    test_grace_period_warning_colors()
    test_mid_run_resize_both_modes()
    test_sigkill_oom_rm_fail_and_unless_stopped()
    test_ctrl_c_daemon_down_and_locale()
    print("\nALL 8 TEST SUITES PASSED!")
