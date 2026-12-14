"""Opt-in deployment to existing V2Ray 5 systemd services using OpenSSH."""

import ipaddress
import json
import re
import shlex
import subprocess
import uuid
from pathlib import Path

DEFAULT_PATH = "/usr/local/etc/v2ray/config.json"

# The script and its arguments are quoted separately from the JSON on stdin.
# A backup stays beside the config for manual recovery after a lost SSH session.
REMOTE = """set -eu
config=$1
backup=$2
action=$3
unit=v2ray.service
test -f "$config" && test ! -L "$config" || { echo "Expected a regular $config" >&2; exit 1; }
case "$(systemctl show -p ExecStart --value "$unit")" in
  *"$config"*) ;;
  *) echo "$unit does not specify $config" >&2; exit 1 ;;
esac
if [ "$action" = restore ]; then
    mv -f "$backup" "$config"
    systemctl restart "$unit"
    systemctl is-active --quiet "$unit"
    exit
fi
umask 077
stage=$(mktemp "$config.XXXXXXXX.json")
trap 'rm -f "$stage"' EXIT
cat > "$stage"
v2ray test -c "$stage"
if [ "$action" = test ]; then exit 0; fi
user=$(systemctl show -p User --value "$unit")
chown "${user:-root}" "$stage"
chmod 400 "$stage"
test ! -e "$backup"
cp -p "$config" "$backup"
mv -f "$stage" "$config"
if systemctl restart "$unit" && sleep 1 && systemctl is-active --quiet "$unit"; then
    echo "Backup retained at $backup"
else
    echo "Restart failed. Restoring $config" >&2
    mv -f "$backup" "$config"
    systemctl restart "$unit"
    exit 1
fi
"""


def connection(node):
    from mproxy import port

    host = node["host"]
    try:
        local = ipaddress.ip_address(host).is_loopback
    except ValueError:
        local = host.lower() == "localhost"
    if local:
        raise ValueError("deploy requires remote hosts. Use run for the local example.")
    user = node.get("user", "root")
    if not isinstance(user, str) or not re.fullmatch(r"[a-zA-Z_][a-zA-Z0-9_.-]*", user):
        raise ValueError(f"Invalid SSH user for {host}")
    number = port(node.get("ssh_port", 22), "ssh_port")
    argv = ["ssh", "-T", "-o", "StrictHostKeyChecking=yes", "-o", "ConnectTimeout=10",
            "-p", str(number), "-l", user]
    key = node.get("key_file")
    if node.get("is_using_key_file", bool(key)):
        if not isinstance(key, str) or not key:
            raise ValueError(f"Missing key_file for {host}")
        argv.extend(["-i", str(Path(key).expanduser().resolve())])
    if node.get("password"):
        print(f"{host}: ignoring stored password. Use an SSH agent or OpenSSH prompt.")
    return [*argv, host]


def invoke(argv, path, suffix, action, data):
    command = shlex.join(["sh", "-c", REMOTE, "mproxy", path, path + suffix, action])
    try:
        subprocess.run([*argv, command], input=json.dumps(data).encode(), timeout=90, check=True)
    except (OSError, subprocess.SubprocessError) as exc:
        raise RuntimeError(f"SSH {action} failed on {argv[-1]}. Check the service and {path + suffix}.") from exc


def deploy(config, order, files, apply):
    path = config.get("config_path", DEFAULT_PATH)
    if path not in (DEFAULT_PATH, "/etc/v2ray/config.json"):
        raise ValueError("config_path must be /usr/local/etc/v2ray/config.json or /etc/v2ray/config.json")
    jobs = []
    hosts = set()
    for index in reversed(order):
        argv = connection(config["servers"][index])
        if argv[-1].lower() in hosts:
            raise ValueError("deploy supports one V2Ray service per host")
        hosts.add(argv[-1].lower())
        name = f"node-{index+1}.json"
        print(f"{name} -> {argv[-1]}:{path}", flush=True)
        jobs.append((argv, files[name]))
    if not apply:
        print("Preview only. Add --apply to test, replace configs and restart v2ray.service.")
        return

    suffix = f".bak-{uuid.uuid4().hex}"
    for argv, data in jobs:
        invoke(argv, path, suffix, "test", data)
    changed = []
    try:
        for argv, data in jobs:
            invoke(argv, path, suffix, "install", data)
            changed.append(argv)
    except (RuntimeError, KeyboardInterrupt):
        for argv in reversed(changed):
            try:
                invoke(argv, path, suffix, "restore", None)
            except RuntimeError as exc:
                print(f"Manual recovery required: {exc}")
        raise
    print("All services active. Start V2Ray with the matching client.json.")
