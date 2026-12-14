import contextlib
import io
import json
import os
import shutil
import subprocess
import tempfile
import unittest
import uuid
from pathlib import Path
from unittest.mock import patch

import deploy
import local_chain
import mproxy


def example():
    return mproxy.read_json(mproxy.DEFAULT_CONFIG)


def remote():
    return {"servers": [{"host": "one.example.org", "port": "443", "ssh_port": "2222"},
                        {"host": "two.example.org", "port": 8443, "user": "operator"}]}


def build(config):
    socks, nodes = mproxy.inventory(config)
    order = mproxy.make_route(len(nodes), 1)
    return order, mproxy.render(socks, nodes, order, [str(uuid.uuid4()) for _ in nodes])


class RouteTests(unittest.TestCase):
    def test_chain_visits_every_node_once_and_matches_peers(self):
        for count in (1, 2, 3, 10):
            servers = [{"host": f"n{i}.example.org", "port": "4444"} for i in range(count)]
            order, files = build({"servers": servers})
            self.assertEqual(order[0], 0)
            self.assertEqual(sorted(order), list(range(count)))
            self.assertEqual(order, mproxy.make_route(count, 1))
            previous = files["client.json"]
            self.assertEqual(previous["inbounds"][0]["listen"], "127.0.0.1")
            ids = set()
            for i in order:
                outbound = previous["outbounds"][0]
                peer = outbound["settings"]["vnext"][0]
                previous = files[f"node-{i+1}.json"]
                inbound = previous["inbounds"][0]
                self.assertEqual(peer["address"], servers[i]["host"])
                self.assertEqual(peer["port"], inbound["port"])
                self.assertEqual(inbound["listen"], "0.0.0.0")
                self.assertEqual(outbound["streamSettings"], inbound["streamSettings"])
                client = inbound["settings"]["clients"][0]
                self.assertEqual(client["alterId"], 0)
                self.assertEqual(peer["users"][0]["id"], client["id"])
                ids.add(client["id"])
            self.assertEqual(len(ids), count)
            self.assertEqual(previous["outbounds"][0]["protocol"], "freedom")
            self.assertEqual(previous["routing"]["rules"][0]["ip"], ["geoip:private"])

    def test_invalid_inventory(self):
        for bad in (None, [], [None], [{}], [{"host": "-oProxyCommand", "port": 123}],
                    [{"host": "127.0.0.1", "port": 11080}], remote()["servers"] * 2):
            with self.subTest(bad=bad), self.assertRaises(ValueError):
                mproxy.inventory({"servers": bad})
        for value in (True, 65536, 0, "3.5", "22; false", None):
            with self.subTest(port=value), self.assertRaises(ValueError):
                mproxy.port(value, "port")

    def test_save_load_and_reject_mismatches(self):
        config = remote()
        config["servers"][0].update(password="sensitive", key_file="private_key")
        order, files = build(config)
        self.assertNotIn("sensitive", json.dumps(files))
        self.assertNotIn("private_key", json.dumps(files))
        with tempfile.TemporaryDirectory() as temp:
            output = Path(temp) / "bundle"
            mproxy.save(output, files)
            with self.assertRaises(ValueError):
                mproxy.save(output, files)
            self.assertEqual(mproxy.load_bundle(output, *mproxy.inventory(config)), (order, files))
            with self.assertRaises(ValueError):
                mproxy.load_bundle(output, *mproxy.inventory(example()))
            (output / "client.json").write_text("{}", encoding="utf-8")
            with self.assertRaises(ValueError):
                mproxy.load_bundle(output, *mproxy.inventory(config))

    def test_generate_is_offline_and_seed_does_not_reuse_keys(self):
        with tempfile.TemporaryDirectory() as temp, patch("subprocess.run") as command, \
                patch("subprocess.Popen") as start, contextlib.redirect_stdout(io.StringIO()) as log:
            a, b = (Path(temp) / name for name in ("a", "b"))
            for output in (a, b):
                mproxy.main(["--seed", "42", "-o", str(output)])
            self.assertEqual((a / "route.json").read_bytes(), (b / "route.json").read_bytes())
            self.assertNotEqual((a / "client.json").read_bytes(), (b / "client.json").read_bytes())
            self.assertNotIn(mproxy.read_json(a / "node-1.json")["inbounds"][0]
                             ["settings"]["clients"][0]["id"], log.getvalue())
            command.assert_not_called()
            start.assert_not_called()

    def test_local_runner_refuses_remote_endpoints(self):
        with self.assertRaisesRegex(ValueError, "127.0.0.1"):
            local_chain.run(build(remote())[1], None, True)

    @unittest.skipUnless(os.getenv("V2RAY_BIN"), "set V2RAY_BIN to run the V2Ray integration test")
    def test_real_chain(self):
        local_chain.run(build(example())[1], None, True)


class DeployTests(unittest.TestCase):
    def setUp(self):
        log = contextlib.redirect_stdout(io.StringIO())
        log.__enter__()
        self.addCleanup(log.__exit__, None, None, None)

    @patch("deploy.subprocess.run")
    def test_preview_and_ssh_arguments(self, ssh):
        config = remote()
        order, files = build(config)
        deploy.deploy(config, order, files, False)
        ssh.assert_not_called()
        deploy.deploy(config, order, files, True)
        self.assertEqual(ssh.call_count, 4)
        args, kwargs = ssh.call_args
        self.assertIn("StrictHostKeyChecking=yes", args[0])
        self.assertIn("2222", args[0])
        self.assertEqual(args[0][-2], "one.example.org")
        self.assertEqual(json.loads(kwargs["input"]), files["node-1.json"])
        self.assertTrue(kwargs["check"])

    @patch("deploy.invoke")
    def test_failed_preflight_changes_nothing(self, invoke):
        invoke.side_effect = [None, RuntimeError("test failed")]
        with self.assertRaises(RuntimeError):
            deploy.deploy(remote(), *build(remote()), True)
        self.assertEqual([call.args[3] for call in invoke.call_args_list], ["test", "test"])

    @patch("deploy.invoke")
    def test_failed_install_restores_other_hosts(self, invoke):
        invoke.side_effect = [None, None, None, RuntimeError("restart failed"), None]
        with self.assertRaises(RuntimeError):
            deploy.deploy(remote(), *build(remote()), True)
        actions = [(call.args[0][-1], call.args[3]) for call in invoke.call_args_list]
        self.assertEqual(actions[-3:], [("two.example.org", "install"),
                                        ("one.example.org", "install"),
                                        ("two.example.org", "restore")])

    @patch("deploy.invoke")
    def test_local_example_never_deploys(self, invoke):
        with self.assertRaises(ValueError):
            deploy.deploy(example(), *build(example()), True)
        invoke.assert_not_called()


@unittest.skipUnless(shutil.which("sh"), "requires a POSIX shell")
class RemoteScriptTests(unittest.TestCase):
    # Only temporary files and shell stubs are used, including for the restart failure.
    STUBS = """
systemctl() {
    case "$1" in
        show) echo "v2ray run -c config.json" ;;
        restart) ! grep -q broken config.json ;;
        is-active) return 0 ;;
    esac
}
v2ray() { ! grep -q invalid "$3"; }
chown() { :; }
chmod() { :; }
"""

    def test_stage_install_and_restore(self):
        with tempfile.TemporaryDirectory() as temp:
            path = Path(temp) / "config.json"
            path.write_bytes(b"original")
            for action, data, success, expected in [
                ("test", b"invalid", False, b"original"),
                ("test", b"valid", True, b"original"),
                ("install", b"broken", False, b"original"),
                ("install", b"valid", True, b"valid"),
                ("restore", b"", True, b"original"),
            ]:
                with self.subTest(action=action, data=data):
                    result = subprocess.run(
                        ["sh", "-c", self.STUBS + deploy.REMOTE, "test", "config.json", "backup", action],
                        input=data, cwd=temp, capture_output=True, timeout=15,
                    )
                    self.assertEqual(result.returncode == 0, success, result.stderr)
                    self.assertEqual(path.read_bytes(), expected)
                    self.assertFalse(list(Path(temp).glob("config.*.json")))


if __name__ == "__main__":
    unittest.main()
