"""Supervise a loopback-only V2Ray 5 chain for local use and testing."""

import copy
import json
import os
import secrets
import shutil
import socket
import subprocess
import tempfile
import time
from contextlib import ExitStack
from pathlib import Path

LOCAL = "127.0.0.1"


def find_core(explicit=None):
    program = explicit or os.getenv("V2RAY_BIN") or "v2ray"
    binary = shutil.which(program)
    if not binary and os.name == "nt" and not explicit and not os.getenv("V2RAY_BIN"):
        candidate = Path(os.environ["ProgramFiles"]) / "v2rayN-Core" / "v2ray.exe"
        if candidate.is_file():
            binary = str(candidate)
    if not binary:
        raise ValueError(f"Cannot find {program}. Supply --v2ray with the path to V2Ray 5.")
    return str(Path(binary).resolve())


def round_trip(socks, target):
    """Request a TCP stream through SOCKS5 and verify both directions."""
    with socket.create_connection((LOCAL, socks), timeout=8) as client, client.makefile("rb") as reply:
        client.sendall(b"\x05\x01\x00")
        if reply.read(2) != b"\x05\x00":
            raise RuntimeError("SOCKS5 handshake failed")
        client.sendall(b"\x05\x01\x00\x01" + socket.inet_aton(LOCAL)
                       + target.getsockname()[1].to_bytes(2, "big"))
        header = reply.read(4)
        if len(header) != 4 or header[:2] != b"\x05\x00":
            raise RuntimeError("SOCKS5 connection failed")
        size = {1: 4, 4: 16}.get(header[3])
        if size is None:
            raise RuntimeError("Unexpected SOCKS5 reply address")
        reply.read(size + 2)
        challenge = secrets.token_bytes(32)
        client.sendall(challenge)
        conn, _ = target.accept()
        with conn, conn.makefile("rb") as incoming:
            conn.settimeout(8)
            if incoming.read(32) != challenge:
                raise RuntimeError("Request data mismatch")
            conn.sendall(challenge[::-1])
            if reply.read(32) != challenge[::-1]:
                raise RuntimeError("Response data mismatch")


def stop(process):
    if process.poll() is None:
        process.terminate()
        try:
            process.wait(timeout=3)
        except subprocess.TimeoutExpired:
            process.kill()
            process.wait()


def ensure_running(processes):
    for name, process in processes.items():
        if process.poll() is not None:
            raise RuntimeError(f"V2Ray exited for {name} (status {process.returncode})")


def run(files, executable, check):
    route = files["route.json"]
    if any(n["host"] != LOCAL or n["listen"] != LOCAL for n in route["servers"]):
        raise ValueError(f"run requires every host and listen to be {LOCAL}")
    core = find_core(executable)
    names = [f"node-{i}.json" for i in reversed(route["order"])] + ["client.json"]
    socks = route["socks_port"]
    ports = {name: files[name]["inbounds"][0]["port"] for name in names}
    # Fail early instead of accidentally using another process's existing listener.
    for number in ports.values():
        with socket.socket() as probe:
            try:
                probe.bind((LOCAL, number))
            except OSError as exc:
                raise RuntimeError(f"Cannot bind {LOCAL}:{number}: {exc}") from exc

    with tempfile.TemporaryDirectory() as tmp, ExitStack() as stack:
        if check:
            target = stack.enter_context(socket.socket())
            target.bind((LOCAL, 0))
            target.listen(1)
            target.settimeout(8)
            # Permit only the test receiver ahead of the private-network block.
            files = files.copy()
            files[names[0]] = copy.deepcopy(files[names[0]])
            files[names[0]]["routing"]["rules"].insert(0, {
                "type": "field", "ip": [LOCAL], "port": str(target.getsockname()[1]),
                "outboundTag": "direct",
            })

        processes = {}
        for name, number in ports.items():
            path = Path(tmp) / name
            path.write_text(json.dumps(files[name]), encoding="utf-8")
            process = subprocess.Popen([core, "run", "-c", str(path)], stdout=subprocess.DEVNULL)
            stack.callback(stop, process)
            processes[name] = process
            deadline = time.monotonic() + 8
            while True:
                ensure_running(processes)
                try:
                    with socket.create_connection((LOCAL, number), timeout=0.2):
                        break
                except OSError:
                    if time.monotonic() >= deadline:
                        raise RuntimeError(f"{name} did not start on port {number}")
                    time.sleep(0.05)

        if check:
            round_trip(socks, target)
            print("Passed: bidirectional SOCKS5 round trip through all local nodes.")
        else:
            print(f"SOCKS5 ready at {LOCAL}:{socks}. Press Ctrl+C to stop.", flush=True)
            while True:
                time.sleep(0.5)
                ensure_running(processes)
