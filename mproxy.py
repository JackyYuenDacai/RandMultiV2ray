"""Build a VMess route with a fixed entry and a randomly ordered tail."""

import argparse
import ipaddress
import json
import random
import re
import uuid
from pathlib import Path

LOOPBACK = "127.0.0.1"
DEFAULT_CONFIG = Path(__file__).with_name("config.json")


def read_json(path):
    try:
        return json.loads(path.read_text(encoding="utf-8-sig"))
    except json.JSONDecodeError as exc:
        raise ValueError(f"{path}: {exc}") from exc


def port(value, label):
    if isinstance(value, str) and re.fullmatch(r"[0-9]{1,5}", value):
        value = int(value)
    if type(value) is not int or not 1 <= value <= 65535:
        raise ValueError(f"{label} must be an integer from 1 to 65535")
    return value


def valid_host(host):
    if not isinstance(host, str) or not host or len(host) > 253 or "%" in host:
        return False
    try:
        return not ipaddress.ip_address(host).is_unspecified
    except ValueError:
        return not re.fullmatch(r"[0-9.]+", host) and all(
            re.fullmatch(r"[a-zA-Z0-9](?:[a-zA-Z0-9-]{0,61}[a-zA-Z0-9])?", part)
            for part in host.split(".")
        )


def inventory(config):
    servers = config.get("servers") if isinstance(config, dict) else None
    if not isinstance(servers, list) or not servers:
        raise ValueError("config must contain a nonempty servers array")
    socks = port(config.get("socks_port", 11080), "socks_port")
    nodes = []
    endpoints = set()
    for i, item in enumerate(servers):
        label = f"servers[{i}]"
        if not isinstance(item, dict):
            raise ValueError(f"{label} must be an object")
        host = item.get("host")
        if not valid_host(host):
            raise ValueError(f"{label}.host must be an IP address or a DNS name")
        number = port(item.get("port"), f"{label}.port")
        alias = item.get("alias", f"node-{i+1}")
        if not isinstance(alias, str) or not alias.strip() or not alias.isprintable():
            raise ValueError(f"{label}.alias must be a printable name")
        try:
            ip = ipaddress.ip_address(host)
        except ValueError:
            ip = None
        local = ip.is_loopback if ip else host.lower() == "localhost"
        if local:
            default_listen = str(ip) if ip else LOOPBACK
        else:
            default_listen = "::" if ip and ip.version == 6 else "0.0.0.0"
        listen = item.get("listen", default_listen)
        if not isinstance(listen, str) or "%" in listen:
            raise ValueError(f"{label}.listen must be an IP address")
        address = ipaddress.ip_address(listen)
        if not local and address.is_loopback:
            raise ValueError(f"{label}.listen must be reachable from the preceding hop")
        if local and (str(address) != default_listen or number == socks):
            raise ValueError(f"{label} requires a loopback listener distinct from SOCKS")
        canonical_host = str(ip) if ip else host.lower()
        endpoint = ("local" if local else canonical_host, number)
        if endpoint in endpoints:
            raise ValueError(f"{label} duplicates another server endpoint")
        endpoints.add(endpoint)
        # Keep SSH credentials and other inventory fields out of the artifacts.
        nodes.append(dict(alias=alias, host=host, port=number, listen=listen))
    return socks, nodes


def make_route(count, seed=None):
    tail = list(range(1, count))
    random.Random(seed).shuffle(tail)
    return [0, *tail]


def stream():
    return {"network": "ws", "security": "none", "wsSettings": {"path": "/serva"}}


def forward(node, identity):
    peer = {"address": node["host"], "port": node["port"],
            "users": [{"id": identity, "alterId": 0, "security": "auto"}]}
    return {"protocol": "vmess", "settings": {"vnext": [peer]}, "streamSettings": stream()}


def render(socks, nodes, order, identities):
    """File numbers always refer to the input inventory, independent of route order."""
    files = {
        "route.json": {"servers": nodes, "socks_port": socks, "order": [i + 1 for i in order]},
        "client.json": {
            "inbounds": [{"listen": LOOPBACK, "port": socks, "protocol": "socks",
                          "settings": {"auth": "noauth", "udp": False}}],
            "outbounds": [forward(nodes[0], identities[0])],
        },
    }
    for position, index in enumerate(order):
        node = nodes[index]
        inbound = {
            "listen": node["listen"], "port": node["port"], "protocol": "vmess",
            "settings": {"clients": [{"id": identities[index], "alterId": 0}]},
            "streamSettings": stream(),
        }
        config = {"inbounds": [inbound]}
        if position + 1 < len(order):
            nxt = order[position + 1]
            config["outbounds"] = [forward(nodes[nxt], identities[nxt])]
        else:
            config["outbounds"] = [
                {"protocol": "freedom", "tag": "direct", "settings": {}},
                {"protocol": "blackhole", "tag": "blocked", "settings": {}},
            ]
            config["routing"] = {
                "domainStrategy": "IPIfNonMatch",
                "rules": [{"type": "field", "ip": ["geoip:private"], "outboundTag": "blocked"}],
            }
        files[f"node-{index+1}.json"] = config
    return files


def save(directory, files):
    try:
        directory.mkdir(mode=0o700, parents=True)
    except FileExistsError:
        raise ValueError(f"{directory} already exists. Choose a fresh --output to keep existing keys.")
    for name, data in files.items():
        with (directory / name).open("x", encoding="utf-8") as handle:
            json.dump(data, handle, indent=2)
            handle.write("\n")


def load_bundle(directory, socks, nodes):
    """Verify the exact route, endpoints and credentials before applying a saved build."""
    manifest = read_json(directory / "route.json")
    try:
        if not isinstance(manifest["order"], list) or any(type(n) is not int for n in manifest["order"]):
            raise ValueError
        order = [n - 1 for n in manifest["order"]]
        if not order or order[0] != 0 or sorted(order) != list(range(len(nodes))):
            raise ValueError
        ids = []
        for i in range(len(nodes)):
            data = read_json(directory / f"node-{i+1}.json")
            key = data["inbounds"][0]["settings"]["clients"][0]["id"]
            ids.append(str(uuid.UUID(key)))
        if len(set(ids)) != len(nodes):
            raise ValueError
    except (KeyError, IndexError, TypeError, AttributeError, ValueError) as exc:
        raise ValueError(f"Invalid route or node credentials in {directory}") from exc
    expected = render(socks, nodes, order, ids)
    for name, data in expected.items():
        if read_json(directory / name) != data:
            raise ValueError(f"{name} doesn't match the inventory or route. Generate a fresh bundle.")
    return order, expected


def show_route(nodes, order):
    print("SOCKS -> " + " -> ".join(f"{i+1} ({nodes[i]['alias']})" for i in order)
          + " -> direct", flush=True)


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("command", choices=["generate", "run", "deploy"], nargs="?",
                        default="generate", help="default: generate files locally")
    parser.add_argument("-c", "--config", type=Path, default=DEFAULT_CONFIG, help="server inventory")
    parser.add_argument("-o", "--output", type=Path,
                        help="bundle to generate, run or deploy (run defaults to a temporary chain)")
    parser.add_argument("--seed", type=int, help="repeat the order, never the UUIDs")
    parser.add_argument("--v2ray", help="V2Ray 5 executable for run")
    parser.add_argument("--check", action="store_true", help="run a local round trip, then exit")
    parser.add_argument("--apply", action="store_true", help="allow deploy to change remote hosts")
    args = parser.parse_args(argv)
    if args.command != "run" and (args.check or args.v2ray):
        parser.error("--check and --v2ray require run")
    if args.command != "deploy" and args.apply:
        parser.error("--apply requires deploy")
    use_saved = args.command == "deploy" or (args.command == "run" and args.output)
    if use_saved and args.seed is not None:
        parser.error("a saved route already has an order, omit --seed")
    output = args.output or Path("generated")
    try:
        config = read_json(args.config)
        socks, nodes = inventory(config)
        if use_saved:
            order, files = load_bundle(output, socks, nodes)
        else:
            order = make_route(len(nodes), args.seed)
            files = render(socks, nodes, order, [str(uuid.uuid4()) for _ in nodes])
        show_route(nodes, order)
        if args.command == "deploy":
            from deploy import deploy
            deploy(config, order, files, args.apply)
        elif args.command == "run":
            from local_chain import run
            run(files, args.v2ray, args.check)
        else:
            save(output, files)
            print(f"Saved client.json, route.json and {len(nodes)} node configs in {output.resolve()}")
    except (OSError, ValueError, RuntimeError) as exc:
        parser.exit(1, f"Error: {exc}\n")
    except KeyboardInterrupt:
        parser.exit(130, "Stopped.\n")


if __name__ == "__main__":
    main()
