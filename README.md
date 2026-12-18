# docker-safe-reboot

`safe-shutdown` and `safe-reboot` stop running Docker containers cleanly before syncing filesystems and powering off or rebooting a Linux host.

![Demo of sudo safe-reboot quick](assets/demo.gif)

## Why

During a regular `shutdown` or `reboot`, systemd can kill the Docker daemon before slower containers (Home Assistant, Zigbee2MQTT, databases) finish flushing writes to disk. Running `docker stop` first lets each container use its full `stop_grace_period` and avoids database corruption.

## Features

- Single Python 3 script (stdlib only, no third-party dependencies). `safe-reboot` is a symlink to `safe-shutdown`.
- Groups containers by Docker Compose project (`com.docker.compose.project`) in a tree view, with non-Compose containers grouped under `standalone`.
- Two stop modes:
  - Default (sequential): stops one Compose stack at a time, honoring reverse `depends_on` order inside each stack.
  - `quick` / `--quick`: stops all containers in parallel (useful when running on UPS battery).
- Live per-container timers (turning yellow at 75% and red at 90% of `stop_grace_period`) and post-stop exit-code checks that flag `KILLED (SIGKILL)` or `KILLED (OOM)` instead of reporting `OK`.
- Warns on reboot if any running container uses `restart: unless-stopped` instead of `restart: always`.
- Handles narrow/short terminals (collapsing finished stacks if the tree does not fit), restores the cursor on `Ctrl+C`, and switches to timestamped plain logs automatically when stdout is not a TTY (e.g. NUT/apcupsd hooks).
- Logs a one-line summary to syslog/journald on real runs (`journalctl -t safe-shutdown -t safe-reboot`), skipped on `--dry-run`.
- Supports `--dry-run`, `--stop-only`, `--stack <names>`, `--only <names>`, and `-t <sec>`.

## Requirements

- Linux with systemd (`shutdown` / `reboot`)
- Python 3.8+ (`/usr/bin/python3`)
- Docker CLI (`docker`)

## Installation

```bash
git clone https://github.com/Eithoo/docker-safe-reboot.git
cd docker-safe-reboot
sudo ./install.sh
```

Installs `/usr/local/bin/safe-shutdown` and creates `/usr/local/bin/safe-reboot -> safe-shutdown`.

Uninstall:

```bash
sudo ./install.sh --uninstall
```

## Usage

```bash
# Stop containers stack-by-stack (reverse depends_on), then power off / reboot
sudo safe-shutdown
sudo safe-reboot

# Stop all containers in parallel, then power off / reboot
sudo safe-shutdown quick
sudo safe-reboot quick

# Emergency UPS shutdown: parallel stop with a 15s grace-period cap
sudo safe-shutdown -q -t 15

# Preview stop order and UI without stopping anything (read-only, no sudo needed)
safe-shutdown --dry-run
safe-reboot --dry-run quick

# Stop containers (or a single stack) without rebooting
safe-shutdown --stop-only
safe-shutdown --stop-only --stack media
safe-shutdown --stop-only --stack standalone

# Show usage
safe-shutdown help
```

### Options

| Flag | Description |
| --- | --- |
| `quick`, `-q`, `--quick` | Stop all containers in parallel instead of sequentially |
| `-t SEC`, `--timeout SEC` | Override each container's `stop_grace_period` with `SEC` seconds |
| `-n`, `--dry-run` | Read-only simulation using live Docker metadata (no stops, no power action) |
| `--stop-only` | Stop containers and exit without rebooting or shutting down |
| `--stack STACKS` | Comma-separated stack name(s) to target (requires `--dry-run` or `--stop-only`) |
| `--only NAMES` | Comma-separated container name(s) to target (requires `--dry-run` or `--stop-only`) |
| `--force` | Proceed with power action even if Docker is unreachable or a container fails to stop |
| `--plain` | Force timestamped plain output (auto-enabled when stdout is not a TTY) |
| `--no-color` | Disable ANSI colors (also respects `NO_COLOR`) |
| `help`, `-h`, `--help` | Show help message |

## Checking Past Runs (journald)

Real runs write a summary line to syslog/journald:

```bash
journalctl -t safe-shutdown -t safe-reboot -n 20
```

Example:

```text
Dec 18 23:14:40 homelab safe-reboot[159189]: Stopped 10/10 containers in 35.84s (mode=quick, ok=10, sigkill=0, oom=0, fail=0); executing /usr/sbin/reboot.
```

## Configuring `docker-compose.yml` (`stop_grace_period` & `restart`)

Docker's default `docker stop` timeout is **10 seconds**. After that, Docker sends `SIGKILL` (exit code `137`) and kills the process immediately. Services with databases or hardware coordinators (like Home Assistant or Zigbee2MQTT) often need 15-40+ seconds to shut down cleanly.

Set `stop_grace_period` on slower containers, and use `restart: always` so containers start back up automatically after a reboot (`unless-stopped` stays stopped after an explicit `docker stop`):

```yaml
services:
  homeassistant:
    container_name: homeassistant
    image: ghcr.io/home-assistant/home-assistant:stable
    restart: always
    stop_grace_period: 180s  # Flush recorder DB and integrations cleanly

  zigbee2mqtt:
    container_name: zigbee2mqtt
    image: ghcr.io/koenkk/zigbee2mqtt:latest
    restart: always
    stop_grace_period: 40s   # Flush database.db and close coordinator connection

  mosquitto:
    container_name: mosquitto
    image: eclipse-mosquitto:2
    restart: always          # Stops in <1s, default 10s grace period is fine
```

If you see `KILLED (SIGKILL, 10.xxs)` in the output (or in `journalctl -t safe-reboot`), increase `stop_grace_period` for that service. You can measure a single container's stop time without rebooting via `safe-shutdown --stop-only --only homeassistant` (then `docker start homeassistant`).

## Testing

The test suite runs a VT100 terminal emulator over real PTYs with a mock Docker binary (it does not stop any real containers):

```bash
python3 tests/test_safe_power.py
```

## License

[MIT](LICENSE)
