# RandMultiV2ray

Build and run a chain of V2Ray nodes. The first server is always the entry.
Each remaining server appears once in random order. The last server connects
directly to the destination. A single server acts as both entry and exit.

## Try it locally

Use Python 3.10+ and [V2Ray Core 5](https://github.com/v2fly/v2ray-core/releases)
with its `geoip.dat`. No pip packages are required. The bundled `config.json`
uses three local processes for the servers and one for the SOCKS client.

```sh
python mproxy.py run --check
python mproxy.py run
```

The check sends random bytes through SOCKS5 and every hop, verifies the reply,
then stops all four processes. It allows one temporary loopback destination
in the exit config for the test only. No server account or Internet connection
is required. Run without `--check` to keep the proxy running.

Set your application's SOCKS5 proxy to **127.0.0.1 port 11080**. Use proxy-side
DNS when available. The example supports TCP and exits through your own machine.
Press Ctrl+C to stop. This leaves the system proxy settings alone.

If the core isn't on PATH, set `V2RAY_BIN` or pass its full path. On Windows the
runner also checks the usual v2rayN-Core directory.

```powershell
python mproxy.py run --check --v2ray "C:\Program Files\v2rayN-Core\v2ray.exe"
```

## Save a route

```sh
python mproxy.py generate --seed 42 -o generated
python mproxy.py run -o generated --check
```

Running `python mproxy.py` alone generates a new bundle in `generated/`.
Generation works offline with Python alone. Choose a new directory for each
build. An existing directory is never overwritten. A seed repeats the shuffle
for the same inventory and Python version. UUIDs are always fresh.

| File | Use |
| --- | --- |
| `route.json` | Read the 1-based order and endpoints. Keep this file out of V2Ray's config directory. |
| `node-N.json` | Install on server N in the **original** inventory, regardless of route order. |
| `client.json` | Start the local SOCKS client once all servers are up. |

Keep generated files private. They contain working credentials. Use the matching
client and nodes from one build. To validate a single file with V2Ray, run
`v2ray test -c generated/node-1.json`.

## Use your own servers

Save an inventory as `servers.local.json` and replace the example addresses with
hosts you administer. Files ending in `.local.json` and directories starting
with `generated` are ignored by Git.

```json
{
  "socks_port": 11080,
  "servers": [
    {"alias": "entry", "host": "10.0.0.10", "listen": "10.0.0.10", "port": 11081},
    {"alias": "exit", "host": "10.0.0.11", "listen": "10.0.0.11", "port": 11082}
  ]
}
```

- `host` is the IP or DNS name reachable from the previous hop. `port` is
  the VMess TCP port. Legacy numeric strings are accepted.
- `listen` is a local bind IP on that server. It defaults to loopback for local
  hosts and all interfaces for remote hosts. Prefer a dedicated private interface
  and allow each port only from its predecessor. Review access after any shuffle.
- All hops use [VMess AEAD](https://www.v2fly.org/config/protocols/vmess.html)
  with `alterId: 0` over [WebSocket](https://www.v2fly.org/config/transport/websocket.html)
  at `/serva` without TLS. Use this setup on a trusted private network. Keep
  clocks synchronized. The exit uses a [routing rule](https://www.v2fly.org/en_US/config/routing.html)
  to block `geoip:private`. Enforce network access restrictions at the firewall too.

```sh
python mproxy.py generate -c servers.local.json -o generated-01
```

You can install each node file manually, or use the optional SSH workflow below.
Once the services are running, start the client on your workstation.

```sh
v2ray run -c generated-01/client.json
```

### Optional SSH deployment

Use one Linux host per node, with an existing V2Ray 5 installation, `v2ray`
on the remote PATH and a systemd `v2ray.service` that names a single regular
config file in its start command. The default is the
[V2Fly FHS path](https://github.com/v2fly/fhs-install-v2ray)
`/usr/local/etc/v2ray/config.json`. For legacy installations set the top-level
`config_path` to `/etc/v2ray/config.json`. Deployment replaces that entire file
and restarts the service. Schedule downtime for an existing chain.

Install OpenSSH locally and verify each host key in `known_hosts` first. Each
server accepts optional `user` (default `root`), `ssh_port` (default 22) and
`key_file` (local path). Use an account with sufficient rights to change file
ownership and manage the service. OpenSSH handles authentication. Remove old
plaintext `password` fields, which are ignored.

```sh
python mproxy.py deploy -c servers.local.json -o generated-01
python mproxy.py deploy -c servers.local.json -o generated-01 --apply
```

The first command only previews the mapping. The second verifies the saved
bundle, stages and tests every node remotely, then installs from exit to entry.
It leaves a `config.json.bak-...` backup on each successful host. A failed
restart triggers local restoration and an attempt to roll back previously
changed hosts. If SSH drops, check the affected service and backup manually
before retrying. Service status alone cannot verify end-to-end connectivity.
No installer is downloaded and no firewall or boot settings are changed.

## Troubleshooting and tests

- If a port is busy, copy `config.json` to `demo.local.json`, choose distinct free
  ports and pass `-c demo.local.json` to `run`. Local runs require every server
  to use `127.0.0.1`.
- If the exit fails to start, check that the installed core can find
  `geoip.dat`. Test the saved exit file with `v2ray test -c` for details.
- Run `python -m unittest -v` for regression tests. Set `V2RAY_BIN` to include
  the real local round trip. The scripted rollback test requires a POSIX
  `sh` on PATH and uses temporary files and simulated services.
