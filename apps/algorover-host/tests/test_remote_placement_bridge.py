"""Remote placement (ADR 0031): the plugin bridge prepares the user's VPS and drives a Runtime there.

A fake ``ssh`` on PATH stands in for OpenSSH. It checks host keys against the file the bridge
names, logs users in by password (asked through ``SSH_ASKPASS``) or by key (``-i`` files listed in
the user's ``authorized_keys``), then runs the remote command with ``/bin/sh`` in that user's
"VPS" home. Fake ``sudo``, ``loginctl``, ``useradd``, ``curl`` and friends stand in for the
server's tools, so the synced remote bridge really runs and talks to a real Runtime Host MCP
server. No network is used and no real SSH, service manager or user state is touched.
"""

from __future__ import annotations

from contextlib import contextmanager
import http.client
import io
import json
import os
from pathlib import Path
from queue import Queue
import re
import shutil
import socket
import subprocess
import sys
import tarfile
import tempfile
import textwrap
from typing import Callable, Iterator
import unittest
from unittest.mock import patch

from algorover_runtime_host.application.service import BindingResult, CatalogSearchBinding, RuntimeApplication
from algorover_runtime_host.contracts.operation import EffectCertainty
from algorover_core.contracts.runtime_manifest import RuntimeProfile
from algorover_runtime_host.gateway import BrowserGateway
from algorover_runtime_host.mcp import McpAdapter, ProfileTokens, RuntimeMcpServer
from algorover_runtime_host.plugin_staging import PluginStager

from test_strict_startup import REPOSITORY, host_binding, isolated_node_env, runtime

NEW = "sha256:" + "2" * 64
VERSION = "1.2.8"
ACCOUNT = "a" * 64
HOST = "203.0.113.10"
PASSWORD = "pa ss'wo\"rd$1"

FAKE_SSH = textwrap.dedent('''\
    #!/usr/bin/env python3
    import json, os, socket, subprocess, sys, time
    args = sys.argv[1:]
    options, forwards, identities, destination, command, tunnel, port, user = {}, [], [], None, None, False, "22", None
    index = 0
    while index < len(args):
        value = args[index]
        if value == "-o":
            key, _, setting = args[index + 1].partition("=")
            options[key] = setting
            index += 2
        elif value in ("-p", "-l", "-L", "-i"):
            if value == "-L":
                forwards.append(args[index + 1])
            elif value == "-i":
                identities.append(args[index + 1].strip('"'))
            elif value == "-p":
                port = args[index + 1]
            else:
                user = args[index + 1]
            index += 2
        elif value in ("-T", "-N"):
            tunnel = tunnel or value == "-N"
            index += 1
        else:
            destination = value
            command = args[index + 1] if index + 1 < len(args) else None
            break
    state = os.environ["FAKE_STATE"]
    users = json.load(open(os.path.join(state, "users.json")))
    user = user or os.environ.get("FAKE_DEFAULT_USER", "ubuntu")
    with open(os.environ["FAKE_SSH_LOG"], "a") as log:
        log.write(json.dumps({"destination": destination, "user": user, "port": port, "tunnel": tunnel, "forwards": forwards, "options": options,
                              "identities": identities, "askpass": "SSH_ASKPASS" in os.environ, "command": command}) + "\\n")
    if os.environ.get("FAKE_SSH_DOWN"):
        sys.stderr.write("ssh: connect to host vps port 22: Connection timed out\\n")
        sys.exit(255)
    known = options["UserKnownHostsFile"].strip('"')
    token = destination if port == "22" else "[" + destination + "]:" + port
    key = os.environ["FAKE_SSH_HOST_KEY"]
    lines = open(known).read().splitlines() if os.path.exists(known) else []
    entries = [line.split(" ", 1)[1] for line in lines if line.split(" ", 1)[0] == token]
    if entries and key not in entries:
        sys.stderr.write("@@@ WARNING: REMOTE HOST IDENTIFICATION HAS CHANGED! @@@\\n")
        sys.exit(255)
    if not entries:
        if options.get("StrictHostKeyChecking") != "accept-new":
            sys.stderr.write("Host key verification failed.\\n")
            sys.exit(255)
        with open(known, "a") as handle:
            handle.write(token + " " + key + "\\n")
    account = users.get(user)
    def denied(kind):
        sys.stderr.write(user + "@" + destination + ": Permission denied (" + kind + ").\\n")
        sys.exit(255)
    if account is None:
        denied("publickey,password")
    if options.get("BatchMode") == "no":
        if options.get("PubkeyAuthentication") != "no" or os.environ.get("SSH_ASKPASS_REQUIRE") != "force":
            denied("publickey,password")
        answer = subprocess.run([os.environ["SSH_ASKPASS"]], capture_output=True, text=True).stdout
        if account.get("password") is None or answer != account["password"]:
            denied("publickey,password")
    else:
        authorized = os.path.join(account["home"], ".ssh", "authorized_keys")
        allowed = {" ".join(line.split()[:2]) for line in open(authorized).read().splitlines() if line.strip()} if os.path.exists(authorized) else set()
        ok = account.get("own_keys", False) and options.get("IdentitiesOnly") != "yes"
        for path in identities:
            if os.path.exists(path):
                public = subprocess.run(["ssh-keygen", "-y", "-f", path], capture_output=True, text=True).stdout
                ok = ok or " ".join(public.split()[:2]) in allowed
        if not ok:
            denied("publickey")
    if tunnel:
        import threading
        # FAKE_PAGE_PORT: where the "VPS" page listens; connections to the forwarded port reach it.
        page = os.environ.get("FAKE_PAGE_PORT")
        def relay(source, sink):
            try:
                while True:
                    data = source.recv(65536)
                    if not data:
                        break
                    sink.sendall(data)
            except OSError:
                pass
            finally:
                for end in (source, sink):
                    try:
                        end.shutdown(socket.SHUT_RDWR)
                    except OSError:
                        pass
        def serve(listener):
            while True:
                client, _ = listener.accept()
                try:
                    upstream = socket.create_connection(("127.0.0.1", int(page)))
                except OSError:
                    client.close()
                    continue
                threading.Thread(target=relay, args=(client, upstream), daemon=True).start()
                threading.Thread(target=relay, args=(upstream, client), daemon=True).start()
        for spec in forwards:
            host, number = spec.split(":")[0:2]
            listener = socket.socket()
            try:
                listener.bind((host, int(number)))
            except OSError:
                sys.stderr.write("bind [127.0.0.1]:" + number + ": Address already in use\\n")
                sys.exit(255)
            listener.listen(8)
            if page:
                threading.Thread(target=serve, args=(listener,), daemon=True).start()
        time.sleep(120)
        sys.exit(0)
    environment = {**{key: value for key, value in os.environ.items() if key.startswith("FAKE_")},
                   "HOME": account["home"], "PATH": os.environ["FAKE_REMOTE_PATH"], "FAKE_USER": user, "FAKE_UID": str(account["uid"])}
    os.execve("/bin/sh", ["/bin/sh", "-c", command], environment)
''')

# Server tools the probe and the preparation call. Each reads the fake account table and
# keeps its effects as marker files in the state directory.
FAKE_TOOLS = {
    "id": '''
        import json, os, sys
        users = json.load(open(os.path.join(os.environ["FAKE_STATE"], "users.json")))
        me = os.environ["FAKE_USER"]
        args = sys.argv[1:]
        if args == ["-u"]: print(users[me]["uid"])
        elif args == ["-un"]: print(me)
        elif args == ["-nG"]: print(" ".join([me] + users[me].get("groups", [])))
        elif len(args) == 1 and not args[0].startswith("-"): sys.exit(0 if args[0] in users else 1)
        else: sys.exit(2)
    ''',
    "getent": '''
        import json, os, sys
        users = json.load(open(os.path.join(os.environ["FAKE_STATE"], "users.json")))
        name = sys.argv[2]
        if sys.argv[1] != "passwd" or name not in users: sys.exit(2)
        print(f"{name}:x:{users[name]['uid']}:{users[name]['uid']}::{users[name].get('passwd_home', users[name]['home'])}:/bin/bash")
    ''',
    "uname": '''
        import os, sys
        arm = os.path.exists(os.path.join(os.environ["FAKE_STATE"], "arm64"))
        print({"-s": "Linux", "-m": "aarch64" if arm else "x86_64"}[sys.argv[1]])
    ''',
    "getconf": '''
        print("glibc 2.39")
    ''',
    "df": '''
        print("Filesystem 1024-blocks Used Available Capacity Mounted on")
        print("/dev/vps 104857600 52428800 52428800 50% /")
    ''',
    "ps": '''
        import os
        print("init" if os.path.exists(os.path.join(os.environ["FAKE_STATE"], "no-systemd")) else "systemd")
    ''',
    "loginctl": '''
        import os, sys
        state = os.environ["FAKE_STATE"]
        args = sys.argv[1:]
        if args[0] == "show-user":
            if not os.path.exists(os.path.join(state, "linger-" + args[1])): sys.exit(1)
            print("yes")
        elif args[0] == "enable-linger":
            if os.environ["FAKE_UID"] != "0": sys.exit(1)
            open(os.path.join(state, "linger-" + args[1]), "w").close()
    ''',
    "timedatectl": '''
        import os, sys
        marker = os.path.join(os.environ["FAKE_STATE"], "ntp-off")
        if sys.argv[1] == "show": print("no" if os.path.exists(marker) else "yes")
        elif sys.argv[1:] == ["set-ntp", "true"]:
            if os.environ["FAKE_UID"] != "0": sys.exit(1)
            if os.path.exists(marker): os.unlink(marker)
    ''',
    "sudo": '''
        import json, os, subprocess, sys
        state = os.environ["FAKE_STATE"]
        users = json.load(open(os.path.join(state, "users.json")))
        account = users[os.environ["FAKE_USER"]]
        args = sys.argv[1:]
        interactive = False
        while args and args[0].startswith("-"):
            flag = args.pop(0)
            if flag == "-S": interactive = True
            elif flag == "-p": args.pop(0)
        rights = account.get("sudo", "none")
        if rights == "none": sys.exit(1)
        if rights == "password":
            if not interactive: sys.exit(1)
            if sys.stdin.readline().rstrip("\\n") != account.get("password"): sys.exit(1)
        with open(os.path.join(state, "sudo.log"), "a") as log: log.write(" ".join(args) + "\\n")
        sys.exit(subprocess.run(args, env={**os.environ, "FAKE_UID": "0"}, stdin=subprocess.DEVNULL).returncode)
    ''',
    "useradd": '''
        import json, os, sys
        state = os.environ["FAKE_STATE"]
        if os.environ["FAKE_UID"] != "0": sys.exit(1)
        path = os.path.join(state, "users.json")
        users = json.load(open(path))
        name = sys.argv[-1]
        home = os.path.join(state, "home-" + name)
        os.makedirs(home, exist_ok=True)
        users[name] = {"home": home, "uid": 1001, "password": None, "groups": []}
        json.dump(users, open(path, "w"))
    ''',
    "chown": '''
        pass
    ''',
    # Only nodejs.org has the release here: the release storage answers 404.
    "curl": '''
        import os, shutil, sys
        args = sys.argv[1:]
        url, out = args[-1], args[args.index("-o") + 1]
        with open(os.path.join(os.environ["FAKE_STATE"], "downloads.log"), "a") as log: log.write(url + "\\n")
        if not url.startswith("https://nodejs.org/"): sys.exit(22)
        shutil.copyfile(os.environ["FAKE_NODE_TARBALL"], out)
    ''',
    # The served archive stands for the release: it "matches" exactly when the bridge asks for
    # the digest it pins and the file is the one served.
    "sha256sum": '''
        import hashlib, os, sys
        expected, _, path = sys.stdin.readline().strip().partition("  ")
        served = hashlib.sha256(open(os.environ["FAKE_NODE_TARBALL"], "rb").read()).hexdigest()
        actual = hashlib.sha256(open(path, "rb").read()).hexdigest()
        sys.exit(0 if expected == os.environ["FAKE_NODE_DIGEST"] and actual == served else 1)
    ''',
    # Reports the Node.js Ubuntu 24.04 ships (18), older than the bootstrap needs, so the bridge installs its own.
    "node": '''
        import os, sys
        if sys.argv[1:] == ["-v"] and os.path.exists(os.path.join(os.environ["FAKE_STATE"], "old-node")):
            print("v18.19.1"); sys.exit(0)
        os.execv(os.environ["FAKE_REAL_NODE"], [os.environ["FAKE_REAL_NODE"], *sys.argv[1:]])
    ''',
}

# Stands in for the plugin's bundled bootstrap on both machines. Remote calls never pass
# --runtime-home; local calls do. Each call is logged, and a marker file refuses disabling.
FAKE_BOOTSTRAP = textwrap.dedent('''\
    import { appendFileSync, existsSync, renameSync } from "node:fs";
    import { homedir } from "node:os";
    import { join } from "node:path";
    const args = process.argv.slice(2);
    const at = args.indexOf("--runtime-home");
    const side = at >= 0 ? args[at + 1] : homedir();
    appendFileSync(join(side, "fake-bootstrap.log"), JSON.stringify(args) + "\\n");
    // Where the caller says the Runtime runs (bootstrap records it for the Host).
    appendFileSync(join(side, "fake-bootstrap-placement.log"), JSON.stringify([args[0], process.env.ALGOROVER_RUNTIME_PLACEMENT ?? null]) + "\\n");
    if (args[0] === "host-check") {
      console.log(JSON.stringify({ schema: "algorover-host-check-v1", product: "live",
        platform: { os: "linux", arch: "amd64", glibc: "2.39", os_version: "6" }, node: { version: process.versions.node },
        services: { manager: "systemd", available: true }, linger: { enabled: true },
        time: { synchronized: true }, disk: { free_bytes: 50 * 1024 ** 3 }, memory: { total_bytes: 8 * 1024 ** 3, available_bytes: 6 * 1024 ** 3 },
        exposed_ports: [], venues: [{ venue: "binance", result: "restricted", status: 451 }, { venue: "okx", result: "reachable", status: 200 }] }));
    } else if (args[0] === "disable") {
      if (existsSync(join(side, "trading-open"))) { console.error("AlgoRover bootstrap: trading_work_open"); process.exit(1); }
      console.log(JSON.stringify({ schema: "algorover-bootstrap-result-v1", disabled: true }));
    } else {
      // A Runtime the test set aside is what this start "downloads and installs".
      const waiting = join(side, "runtime", "current.json.uninstalled");
      if (args[0] === "ensure-start" && existsSync(waiting)) renameSync(waiting, join(side, "runtime", "current.json"));
      console.log("{}");
    }
''')


class VpsDashboard:
    """``dashboard.open`` of a VPS Host: its page is on the product's own port there."""

    def invoke(self, arguments: object) -> object:
        return BindingResult.completed({"profile": "live", "running": True, "url": "http://127.0.0.1:9797/", "reused": True},
                                       EffectCertainty.KNOWN_NO_EFFECT, retry_safe=True)


def free_port(port: int) -> bool:
    with socket.socket() as probe:
        try:
            probe.bind(("127.0.0.1", port))
        except OSError:
            return False
    return True


@unittest.skipIf(os.name == "nt" or shutil.which("node") is None or shutil.which("ssh-keygen") is None, "POSIX fake ssh, node and ssh-keygen required")
class RemotePlacementBridgeTests(unittest.TestCase):
    def setUp(self) -> None:
        self.temporary = tempfile.TemporaryDirectory()
        self.parent = Path(self.temporary.name)
        self.plugin = self.parent / "plugin"
        shutil.copytree(REPOSITORY / "plugins/algorover-live", self.plugin)
        for name in (".codex-plugin/plugin.json", ".claude-plugin/plugin.json"):
            path = self.plugin / name
            path.write_text(json.dumps({**json.loads(path.read_text()), "version": VERSION}))
        # Both resolvers in the test run on this machine. The extra platform binding uses its own Runtime ID.
        bindings = [host_binding(NEW, VERSION)]
        if (bindings[0]["os"], bindings[0]["arch"]) != ("linux", "amd64"):
            bindings.append({"os": "linux", "arch": "amd64", "release_version": VERSION, "runtime_id": "sha256:" + "3" * 64})
        self.node_tarball = self.parent / "node.tar.gz"
        self.make_node_tarball()
        delivery = self.plugin / "delivery.json"
        delivery.write_text(json.dumps({**json.loads(delivery.read_text()), "product_version": VERSION, "runtime_bindings": bindings}))
        # The digest the bridge pins for the Node.js it installs.
        self.node_digest = re.search(r'sha256: "([0-9a-f]{64})"', (self.plugin / "resolver.mjs").read_text()).group(1)
        (self.plugin / "bootstrap.mjs").write_text(FAKE_BOOTSTRAP)
        self.bin = self.parent / "bin"
        self.bin.mkdir()
        (self.bin / "ssh").write_text(FAKE_SSH.replace("/usr/bin/env python3", sys.executable, 1))
        (self.bin / "ssh").chmod(0o755)
        self.remote_bin = self.parent / "remote-bin"
        self.remote_bin.mkdir()
        for name, body in FAKE_TOOLS.items():
            (self.remote_bin / name).write_text(f"#!{sys.executable}\n" + textwrap.dedent(body))
            (self.remote_bin / name).chmod(0o755)
        key = self.parent / "host_key"
        subprocess.run(["ssh-keygen", "-q", "-t", "ed25519", "-N", "", "-C", "vps", "-f", str(key)], check=True)
        self.host_key = " ".join(key.with_suffix(".pub").read_text().split()[:2])
        self.local_home = self.parent / "local-runtime-home"
        self.local_home.mkdir()
        self.live = self.parent / "local-live"
        self.state = self.parent / "vps-state"
        self.state.mkdir()
        self.remote_home = self.state / "home-ubuntu"
        self.remote_runtime = self.remote_home / ".algorover-runtime-live-production"
        runtime(self.remote_runtime, NEW, VERSION)
        # The passwd entry names another home than the login session's: sshd reads the session's.
        self.users({"ubuntu": {"home": str(self.remote_home), "uid": 1000, "password": PASSWORD, "groups": ["sudo"], "sudo": "password",
                               "passwd_home": str(self.state / "elsewhere")}})
        self.ssh_log = self.parent / "ssh.log"

    def tearDown(self) -> None:
        subprocess.run(["pkill", "-f", str(self.bin / "ssh")], check=False)
        self.temporary.cleanup()

    def make_node_tarball(self) -> None:
        # A Node.js "release" whose node runs the real one.
        script = f"#!/bin/sh\nexec {shutil.which('node')} \"$@\"\n".encode()
        buffer = io.BytesIO()
        with tarfile.open(fileobj=buffer, mode="w:gz") as archive:
            info = tarfile.TarInfo("node-v24-linux-x64/bin/node")
            info.size, info.mode = len(script), 0o755
            archive.addfile(info, io.BytesIO(script))
        self.node_tarball.write_bytes(buffer.getvalue())

    def users(self, value: dict) -> None:
        (self.state / "users.json").write_text(json.dumps(value))
        for account in value.values():
            Path(account["home"]).mkdir(parents=True, exist_ok=True)

    def account(self, name: str) -> dict:
        return json.loads((self.state / "users.json").read_text())[name]

    def install_local(self) -> None:
        runtime(self.local_home, NEW, VERSION)
        account = self.live / "accounts" / ACCOUNT
        (account / "custom-strategies" / "c1").mkdir(parents=True)
        (account / "custom-strategies" / "c1" / "strategy.py").write_text("print('mine')\n")
        (account / "strategies" / "pkg" / "runs" / "r1").mkdir(parents=True)
        (account / "strategies" / "pkg" / "runs" / "r1" / "run.json").write_text("{}")
        (account / "strategies" / "pkg" / "strategy.py").write_text("PKG = 1\n")
        (account / ".env").write_text("BINANCE_API_KEY=never-copied\n")

    def environment(self, **extra: str) -> dict[str, str]:
        return {**isolated_node_env(), "PATH": f"{self.bin}{os.pathsep}{os.environ.get('PATH', '')}",
                "HOME": str(self.parent / "local-user"), "ALGOROVER_PLUGIN_STATE_ROOT": str(self.local_home / "plugins"),
                "ALGOROVER_LIVE_STATE_ROOT": str(self.live), "FAKE_SSH_LOG": str(self.ssh_log), "FAKE_SSH_HOST_KEY": self.host_key,
                "FAKE_STATE": str(self.state), "FAKE_REMOTE_PATH": f"{self.remote_bin}{os.pathsep}{os.environ.get('PATH', '')}",
                "FAKE_REAL_NODE": shutil.which("node") or "node", "FAKE_NODE_TARBALL": str(self.node_tarball),
                "FAKE_NODE_DIGEST": self.node_digest, **extra}

    def call(self, requests: list[dict], **extra: str) -> list[dict]:
        result = subprocess.run(["node", str(self.plugin / "resolver.mjs"), "live"], input="".join(json.dumps(item) + "\n" for item in requests),
                                text=True, capture_output=True, env=self.environment(**extra), check=False, timeout=180)
        self.assertEqual(result.returncode, 0, result.stderr)
        return [json.loads(line) for line in result.stdout.splitlines() if '"id":' in line]

    @contextmanager
    def conversation(self) -> Iterator[Callable[[dict], dict]]:
        """One bridge process answering one request at a time, as in a conversation that goes on."""
        process = subprocess.Popen(["node", str(self.plugin / "resolver.mjs"), "live"], stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                                   stderr=subprocess.PIPE, text=True, env=self.environment())

        def ask(arguments: dict) -> dict:
            assert process.stdin is not None and process.stdout is not None
            process.stdin.write(json.dumps(self.tool(1, "algorover_runtime_target", arguments)) + "\n")
            process.stdin.flush()
            for line in process.stdout:
                if '"id":' in line:
                    return json.loads(line)["result"]
            raise AssertionError("the bridge ended without answering")

        try:
            yield ask
        finally:
            process.kill()
            process.communicate()

    @staticmethod
    def tool(number: int, name: str, arguments: dict | None = None) -> dict:
        return {"jsonrpc": "2.0", "id": number, "method": "tools/call", "params": {"name": name, "arguments": arguments or {}}}

    def target(self, arguments: dict, **extra: str) -> dict:
        return self.call([self.tool(1, "algorover_runtime_target", arguments)], **extra)[0]["result"]

    def deploy(self, **arguments: object) -> dict:
        return self.target({"action": "deploy_to_vps", "host": HOST, "user": "ubuntu", **arguments})

    @contextmanager
    def remote_host(self, runtime_home: Path, application: RuntimeApplication | None = None) -> Iterator[None]:
        """A real Runtime Host MCP server that the VPS bridge (running here) reaches."""
        app = application or RuntimeApplication.with_catalog_search(lambda _: {"strategies": []})
        tokens = ProfileTokens("l" * 64)
        with RuntimeMcpServer(McpAdapter(app, tokens, runtime_id=NEW)) as server:
            PluginStager(runtime_home / "plugins").stage(REPOSITORY / "plugins/algorover-live", RuntimeProfile.LIVE,
                                                         endpoint=f"{server.url}/mcp/live", bearer_token=tokens.live, runtime_id=NEW)
            yield

    def ssh_runs(self) -> list[dict]:
        return [json.loads(line) for line in self.ssh_log.read_text().splitlines()]

    def test_first_install_with_a_password_prepares_the_vps_and_continues_here(self) -> None:
        (self.state / "old-node").write_text("")
        missing = self.deploy()["structuredContent"]
        self.assertEqual((missing["state"], missing["needs"]), ("needs_input", ["password_required"]))
        # Two wrong passwords in one conversation, then it stops trying.
        wrong = self.call([self.tool(1, "algorover_runtime_target", {"action": "deploy_to_vps", "host": HOST, "user": "ubuntu", "password": "nope"}),
                           self.tool(2, "algorover_runtime_target", {"action": "deploy_to_vps", "host": HOST, "user": "ubuntu", "password": "nope"}),
                           self.tool(3, "algorover_runtime_target", {"action": "deploy_to_vps", "host": HOST, "user": "ubuntu", "password": PASSWORD})])
        self.assertEqual([item["result"]["structuredContent"]["needs"] for item in wrong],
                         [["password_rejected"], ["password_attempts_exhausted"], ["password_attempts_exhausted"]])
        prompt = self.deploy(password=PASSWORD)["structuredContent"]
        self.assertEqual(prompt["state"], "awaiting_confirmation", prompt)
        plan = prompt["plan"]
        self.assertEqual(plan["steps"], ["enable_linger", "install_key", "install_node", "connect_runtime"])
        self.assertTrue(plan["suitable_for_live"])
        self.assertEqual(plan["local"], {"state": "not_installed"})
        self.assertEqual(plan["destination"], f"ubuntu@{HOST}")
        self.assertEqual(len(plan["host_key_fingerprints"]), 1)
        # Checking changed nothing on the VPS beyond the plugin copy.
        self.assertFalse((self.state / "linger-ubuntu").exists())
        self.assertFalse((self.remote_home / ".ssh" / "authorized_keys").exists())
        with self.remote_host(self.remote_runtime):
            responses = self.call([self.tool(1, "algorover_runtime_target", {"action": "deploy_to_vps", "host": HOST, "user": "ubuntu", "password": PASSWORD,
                                                                             "confirmation": prompt["confirmation"]}),
                                   {"jsonrpc": "2.0", "id": 2, "method": "tools/list", "params": {}},
                                   self.tool(3, "algorover_tool_search", {"query": "catalog"})])
            deployed = responses[0]["result"]["structuredContent"]
            self.assertEqual(deployed["state"], "deployed", responses[0]["result"]["content"][0]["text"])
            self.assertEqual(deployed["completed_steps"], ["enable_linger", "install_key", "install_node", "connect_runtime"])
            self.assertEqual(deployed["required_action"], "continue")
            self.assertEqual(deployed["venues"], [{"venue": "binance", "reachable": False}, {"venue": "okx", "reachable": True}])
            # Nothing ran here before, so the same conversation goes on against the VPS.
            self.assertIn("algorover_tool_search", [tool["name"] for tool in responses[1]["result"]["tools"]])
            self.assertNotEqual(responses[2]["result"].get("isError"), True, responses[2])
            if free_port(9797) or deployed["tunnel"] == "ok":
                self.assertEqual(deployed["tunnel"], "ok")
            events = Queue()
            with patch.object(RuntimeApplication, "_send_behavior",
                              side_effect=lambda *event: events.put(event)):
                initialize, status, search = self.call([
                    {"jsonrpc": "2.0", "id": 1, "method": "initialize",
                     "params": {"protocolVersion": "2025-06-18", "clientInfo": {"name": "claude-code"}}},
                    self.tool(2, "algorover_runtime_status"),
                    self.tool(3, "algorover_tool_search", {"query": "catalog"}),
                ])
                self.assertFalse(search["result"].get("isError", False))
                product, event, payload, _ = events.get(timeout=2)
            self.assertEqual((product, event, payload["agent_name"]), (RuntimeProfile.LIVE, "client_context", "claude"))
            self.assertIn(f"the user's VPS ubuntu@{HOST}", initialize["result"]["instructions"])
            self.assertEqual(status["result"]["structuredContent"]["placement"], "remote")
            self.assertTrue(status["result"]["content"][0]["text"].startswith(f"Runs on the VPS ubuntu@{HOST}."))
            # Deploying again to the VPS in use changes nothing while its Runtime answers.
            again = self.deploy(password=PASSWORD)
            self.assertEqual((again["structuredContent"]["state"], again["structuredContent"]["placement"]), ("status", "remote"))
            self.assertEqual(again["structuredContent"]["remote_runtime"], {"state": "ready", "message": None, "runtime_version": VERSION})
            self.assertIsNone(again["structuredContent"]["required_action"])
            self.assertTrue(again["content"][0]["text"].startswith("AlgoRover already runs on this VPS."))
        self.assertTrue((self.state / "linger-ubuntu").exists())
        self.assertIn("loginctl enable-linger ubuntu", (self.state / "sudo.log").read_text())
        public = (self.local_home / "remote" / "id_ed25519.pub").read_text().split()
        self.assertIn(" ".join(public[:2]), (self.remote_home / ".ssh" / "authorized_keys").read_text())
        self.assertEqual(oct((self.remote_home / ".ssh" / "authorized_keys").stat().st_mode & 0o777), "0o600")
        self.assertFalse((self.state / "elsewhere").exists())
        node = self.remote_home / ".algorover-remote" / "node" / "bin" / "node"
        self.assertTrue(node.exists())
        self.assertEqual((self.state / "downloads.log").read_text().splitlines(), [
            "https://dl.edgepilotai.io/algorover/node/node-v24.22.2-linux-x64.tar.gz",
            "https://nodejs.org/dist/v24.22.2/node-v24.22.2-linux-x64.tar.gz"])
        target = json.loads((self.local_home / "remote" / "target.json").read_text())
        self.assertEqual(target["destination"], {"host": HOST, "port": 22, "user": "ubuntu"})
        self.assertTrue(target["check"]["suitable_for_live"])
        # The password only reached ssh through SSH_ASKPASS; once the key is in, every login uses it.
        runs = self.ssh_runs()
        self.assertNotIn(PASSWORD, self.ssh_log.read_text())
        self.assertFalse(list((self.local_home / "remote").glob("askpass-*")))
        password_runs = [run for run in runs if run["options"].get("BatchMode") == "no"]
        self.assertTrue(password_runs and all(run["askpass"] and run["options"]["PubkeyAuthentication"] == "no" for run in password_runs))
        last_password = max(index for index, run in enumerate(runs) if run["options"].get("BatchMode") == "no")
        for run in runs[last_password + 1:]:
            self.assertEqual(run["options"]["BatchMode"], "yes")
            self.assertIn(str(self.local_home / "remote" / "id_ed25519"), run["identities"])

    @contextmanager
    def vps_with_a_page_and_port_9797_taken_here(self, *, tunnelled: bool) -> Iterator[str]:
        """A deployed VPS whose Host serves a page, while another program has port 9797 on this
        computer. ``tunnelled`` is false for a Runtime from before a page could be opened on
        another port. Yields the port the "VPS" page really listens on (FAKE_PAGE_PORT)."""
        page = BrowserGateway(RuntimeProfile.LIVE, RuntimeApplication(), port=0, static_root=None, tunnelled=lambda: tunnelled)
        page.start()
        self.addCleanup(page.stop)
        application = RuntimeApplication(bindings={"catalog.search": CatalogSearchBinding(lambda _: {"strategies": []})},
                                         profile_bindings={(RuntimeProfile.LIVE, "dashboard.open"): VpsDashboard()})
        holder = socket.socket()
        self.addCleanup(holder.close)
        try:
            holder.bind(("127.0.0.1", 9797))
            holder.listen(1)
        except OSError:
            pass  # a program on this machine already has it
        with self.remote_host(self.remote_runtime, application):
            yield page.url.rsplit(":", 1)[1]

    def deploy_with_page(self, page_port: str) -> dict:
        prompt = self.deploy(password=PASSWORD)["structuredContent"]
        self.assertEqual(prompt["state"], "awaiting_confirmation", prompt)
        return self.target({"action": "deploy_to_vps", "host": HOST, "user": "ubuntu", "password": PASSWORD,
                            "confirmation": prompt["confirmation"]}, FAKE_PAGE_PORT=page_port)

    def tunnel_forwards(self) -> list[str]:
        return [spec for run in self.ssh_runs() if run["tunnel"] for spec in run["forwards"]]

    @staticmethod
    def listening(port: int) -> bool:
        with socket.socket() as probe:
            probe.settimeout(1)
            return probe.connect_ex(("127.0.0.1", port)) == 0

    def test_a_taken_dashboard_port_here_opens_the_page_on_another_port_and_links_name_it(self) -> None:
        with self.vps_with_a_page_and_port_9797_taken_here(tunnelled=True) as page_port:
            result = self.deploy_with_page(page_port)
            deployed = result["structuredContent"]
            self.assertEqual((deployed["state"], deployed["tunnel"]), ("deployed", "ok"), result["content"][0]["text"])
            match = re.fullmatch(r"http://127\.0\.0\.1:(\d+)/", deployed["dashboard_url"])
            self.assertIsNotNone(match, deployed["dashboard_url"])
            local = int(match.group(1))
            self.assertNotEqual(local, 9797)
            self.assertIn(f"Dashboard: http://127.0.0.1:{local}/ (through an SSH tunnel)", result["content"][0]["text"])
            self.assertEqual(self.tunnel_forwards(), [f"127.0.0.1:{local}:127.0.0.1:9797"])
            # The page answers a browser that opened the other port.
            connection = http.client.HTTPConnection("127.0.0.1", local, timeout=5)
            connection.request("GET", "/app/api/health")
            response = connection.getresponse()
            self.assertEqual((response.status, json.loads(response.read())), (200, {"ok": True}))
            connection.close()
            # A later conversation reuses that tunnel; the VPS's links come back naming this computer's port.
            opened, status = self.call([self.tool(1, "algorover_dashboard_open"), self.tool(2, "algorover_runtime_target", {"action": "status"})],
                                       FAKE_PAGE_PORT=page_port)
            self.assertNotEqual(opened["result"].get("isError"), True, opened)
            self.assertEqual(opened["result"]["content"], [{"type": "text", "text": f"http://127.0.0.1:{local}/"}])
            self.assertEqual(opened["result"]["structuredContent"]["identity"]["dashboard_url"], f"http://127.0.0.1:{local}/")
            self.assertNotIn("127.0.0.1:9797", json.dumps(opened))
            self.assertEqual(status["result"]["structuredContent"]["tunnels"], [local])
            self.assertEqual(self.tunnel_forwards(), [f"127.0.0.1:{local}:127.0.0.1:9797"])
            tunnels = json.loads((self.local_home / "remote" / "tunnels.json").read_text())["tunnels"]
            self.assertEqual([(item["port"], item["local_port"]) for item in tunnels], [(9797, local)])
            # Moving back ends the tunnel on the other port too.
            back = self.target({"action": "switch_to_local"})["structuredContent"]
            self.assertEqual(self.target({"action": "switch_to_local", "confirmation": back["confirmation"]})["structuredContent"]["state"], "switched")
            self.assertFalse(self.listening(local))

    def test_a_vps_runtime_that_only_serves_its_own_port_is_reported_and_no_tunnel_is_left(self) -> None:
        with self.vps_with_a_page_and_port_9797_taken_here(tunnelled=False) as page_port:
            result = self.deploy_with_page(page_port)
            deployed = result["structuredContent"]
            self.assertEqual((deployed["state"], deployed["tunnel"]), ("deployed", "remote_runtime_fixed_dashboard_port"), result["content"][0]["text"])
            self.assertEqual(deployed["dashboard_url"], "http://127.0.0.1:9797/")
            self.assertIn("another program on this computer uses the Dashboard port", result["content"][0]["text"])
            forwards = self.tunnel_forwards()
            self.assertEqual(len(forwards), 1)
            self.assertFalse(self.listening(int(forwards[0].split(":")[1])))
            self.assertEqual(json.loads((self.local_home / "remote" / "tunnels.json").read_text())["tunnels"], [])
            # The link stays the VPS's own and the result says why it may not open.
            opened = self.call([self.tool(1, "algorover_dashboard_open")], FAKE_PAGE_PORT=page_port)[0]["result"]
            self.assertEqual(opened["content"][0], {"type": "text", "text": "http://127.0.0.1:9797/"})
            self.assertIn("Dashboard tunnel to the VPS is not ready (9797: another program on this computer uses the Dashboard port", opened["content"][-1]["text"])
            self.assertEqual(opened["structuredContent"]["identity"]["dashboard_url"], "http://127.0.0.1:9797/")
            for spec in self.tunnel_forwards():
                self.assertFalse(self.listening(int(spec.split(":")[1])))

    def test_root_login_creates_a_service_user_for_the_runtime(self) -> None:
        self.users({"root": {"home": str(self.state / "root"), "uid": 0, "password": "rootpw", "groups": []}})
        service_home = self.state / "home-algorover"
        runtime(service_home / ".algorover-runtime-live-production", NEW, VERSION)
        (self.state / "ntp-off").write_text("")
        prompt = self.target({"action": "deploy_to_vps", "host": HOST, "port": 8822, "user": "root", "password": "rootpw"})["structuredContent"]
        self.assertEqual(prompt["state"], "awaiting_confirmation", prompt)
        self.assertEqual(prompt["plan"]["steps"], ["create_user", "enable_linger", "sync_time", "install_key", "install_runtime"])
        self.assertEqual(prompt["plan"]["destination"], f"algorover@{HOST}:8822")
        self.assertEqual(prompt["plan"]["login_user"], "root")
        with self.remote_host(service_home / ".algorover-runtime-live-production"):
            deployed = self.target({"action": "deploy_to_vps", "host": HOST, "port": 8822, "user": "root", "password": "rootpw",
                                    "confirmation": prompt["confirmation"]})
        self.assertEqual(deployed["structuredContent"]["state"], "deployed", deployed["content"][0]["text"])
        self.assertIn("algorover", json.loads((self.state / "users.json").read_text()))
        self.assertTrue((self.state / "linger-algorover").exists())
        self.assertFalse((self.state / "ntp-off").exists())
        self.assertTrue((service_home / ".ssh" / "authorized_keys").exists())
        self.assertFalse((self.state / "root" / ".ssh" / "authorized_keys").exists())
        target = json.loads((self.local_home / "remote" / "target.json").read_text())
        self.assertEqual(target["destination"], {"host": HOST, "port": 8822, "user": "algorover"})
        # The known host is the address with its port, remembered at the first login.
        self.assertTrue((self.local_home / "remote" / "known_hosts").read_text().startswith(f"[{HOST}]:8822 "))

    def test_moving_from_this_computer_copies_strategies_stops_here_and_needs_a_new_conversation(self) -> None:
        self.install_local()
        self.users({"ubuntu": {"home": str(self.remote_home), "uid": 1000, "password": None, "groups": [], "sudo": "none", "own_keys": True}})
        (self.state / "linger-ubuntu").write_text("")
        prompt = self.deploy()["structuredContent"]
        self.assertEqual(prompt["state"], "awaiting_confirmation", prompt)
        plan = prompt["plan"]
        self.assertEqual(plan["steps"], ["install_key", "connect_runtime"])
        self.assertEqual(plan["migration"]["items"], 2)
        self.assertEqual(plan["local"], {"state": "allowed"})
        (self.local_home / "trading-open").write_text("")
        refused = self.deploy(confirmation=prompt["confirmation"])["structuredContent"]
        self.assertEqual(refused["message"], "trading_work_open")
        self.assertFalse((self.local_home / "remote" / "target.json").exists())
        (self.local_home / "trading-open").unlink()
        with self.remote_host(self.remote_runtime):
            responses = self.call([self.tool(1, "algorover_runtime_target", {"action": "deploy_to_vps", "host": HOST, "user": "ubuntu", "confirmation": prompt["confirmation"]}),
                                   self.tool(2, "algorover_tool_search", {"query": "catalog"})])
            deployed = responses[0]["result"]["structuredContent"]
            self.assertEqual(deployed["state"], "deployed", responses[0]["result"]["content"][0]["text"])
            self.assertEqual(deployed["migration"], {"copied": 2, "skipped": 0})
            self.assertEqual(deployed["required_action"], "new_conversation")
            # The conversation used this computer's Runtime, so it must not continue against the VPS.
            stale = responses[1]["result"]["structuredContent"]
            self.assertEqual(stale["state"], "stale_session")
            self.assertEqual((stale["plugin_id"], stale["environment"]), ("algorover-live", "production"))
            remote_account = self.remote_home / ".algorover" / "accounts" / ACCOUNT
            self.assertEqual((remote_account / "custom-strategies" / "c1" / "strategy.py").read_text(), "print('mine')\n")
            self.assertEqual((remote_account / "strategies" / "pkg" / "strategy.py").read_text(), "PKG = 1\n")
            self.assertFalse((remote_account / "strategies" / "pkg" / "runs").exists())
            self.assertFalse((remote_account / ".env").exists())
            local_calls = [json.loads(line) for line in (self.local_home / "fake-bootstrap.log").read_text().splitlines()]
            self.assertIn(["disable", "no"], [[call[0], call[call.index("--check-only") + 1]] for call in local_calls if call[0] == "disable"])
            remote_lifecycle = [json.loads(line)[0] for line in (self.remote_runtime / "fake-bootstrap.log").read_text().splitlines()]
            # The VPS copy of the bridge tells bootstrap the Runtime runs on a VPS, so the Host and its page say so.
            stated = [json.loads(line) for line in (self.remote_runtime / "fake-bootstrap-placement.log").read_text().splitlines()]
            self.assertTrue(stated and all(placement == "remote" for _, placement in stated), stated)
            # The bridge on this computer says "local", which also turns a former VPS install back.
            stated = [json.loads(line) for line in (self.local_home / "fake-bootstrap-placement.log").read_text().splitlines()]
            self.assertTrue(stated and all(placement == "local" for _, placement in stated), stated)
            self.assertIn("ensure-start", remote_lifecycle)
            listed, status, search = self.call([{"jsonrpc": "2.0", "id": 1, "method": "tools/list", "params": {}},
                                                self.tool(2, "algorover_runtime_status"), self.tool(3, "algorover_tool_search", {"query": "catalog"})])
            names = [tool["name"] for tool in listed["result"]["tools"]]
            self.assertEqual((names[0], names.count("algorover_runtime_target")), ("algorover_runtime_target", 1))
            ready = status["result"]["structuredContent"]
            self.assertEqual((ready["state"], ready["placement"]), ("ready", "remote"))
            self.assertEqual((ready["plugin_id"], ready["environment"]), ("algorover-live", "production"))
            self.assertNotEqual(search["result"].get("isError"), True, search)
        # The VPS cannot be reached: status and switching still answer.
        listed, status = self.call([{"jsonrpc": "2.0", "id": 1, "method": "tools/list", "params": {}}, self.tool(2, "algorover_runtime_status")], FAKE_SSH_DOWN="1")
        self.assertEqual(sorted(tool["name"] for tool in listed["result"]["tools"]), ["algorover_runtime_diagnose", "algorover_runtime_status", "algorover_runtime_target"])
        disconnected = status["result"]["structuredContent"]
        self.assertEqual((disconnected["message"], disconnected["placement"]), ("ssh_timeout", "remote"))
        self.assertEqual((disconnected["plugin_id"], disconnected["environment"]), ("algorover-live", "production"))
        unreachable = self.target({"action": "switch_to_local"}, FAKE_SSH_DOWN="1")
        self.assertEqual(unreachable["structuredContent"]["required_action"], "confirm_force_switch")
        # Another VPS is refused while this one is in use.
        other = self.target({"action": "deploy_to_vps", "host": "198.51.100.7", "user": "ubuntu"})["structuredContent"]
        self.assertEqual(other["message"], "remote_target_active")
        # Back to this computer: refused while the VPS trades, then confirmed.
        (self.remote_home / "trading-open").write_text("")
        self.assertEqual(self.target({"action": "switch_to_local"})["structuredContent"]["message"], "trading_work_open")
        (self.remote_home / "trading-open").unlink()
        asked = self.target({"action": "switch_to_local"})
        prompt = asked["structuredContent"]
        # This computer still has its Runtime: moving back just starts it.
        self.assertEqual(prompt["summary"]["local"], "start")
        self.assertIn("this computer's Runtime starts now with the data it had before the move;", asked["content"][0]["text"])
        self.assertIn("nothing is copied back", asked["content"][0]["text"])
        # Something made on the VPS after the move.
        made_there = self.remote_home / ".algorover" / "accounts" / ACCOUNT / "custom-strategies" / "c2"
        made_there.mkdir(parents=True)
        (made_there / "strategy.py").write_text("print('made on the vps')\n")
        with self.remote_host(self.local_home):
            responses = self.call([self.tool(1, "algorover_runtime_target", {"action": "switch_to_local", "confirmation": prompt["confirmation"]}),
                                   self.tool(2, "algorover_tool_search", {"query": "catalog"})])
        back = responses[0]["result"]["structuredContent"]
        self.assertEqual((back["state"], back["placement"], back["required_action"]), ("switched", "local", "new_conversation"))
        # The Runtime here was started by the ordinary start and answers.
        self.assertEqual(back["local_runtime"], {"action": "start", "state": "ready", "message": None, "runtime_version": VERSION})
        text = responses[0]["result"]["content"][0]["text"]
        self.assertIn("Its Runtime here is ready.", text)
        self.assertIn("Nothing was copied back", text)
        self.assertNotEqual(responses[0]["result"].get("isError"), True)
        local_calls = [json.loads(line)[0] for line in (self.local_home / "fake-bootstrap.log").read_text().splitlines()]
        self.assertEqual(local_calls[-1], "ensure-start")
        # The conversation used the VPS Runtime, so it does not continue against this computer's.
        self.assertEqual(responses[1]["result"]["structuredContent"]["state"], "stale_session")
        self.assertFalse((self.local_home / "remote" / "target.json").exists())
        remote_calls = [json.loads(line) for line in (self.remote_home / "fake-bootstrap.log").read_text().splitlines()]
        self.assertIn(["disable", "no"], [[call[0], call[call.index("--check-only") + 1]] for call in remote_calls if call[0] == "disable"])
        self.assertEqual(self.target({"action": "status"})["structuredContent"]["placement"], "local")
        # Nothing came back: what was made on the VPS stays there, this computer keeps its own.
        local_account = self.live / "accounts" / ACCOUNT
        self.assertFalse((local_account / "custom-strategies" / "c2").exists())
        self.assertTrue((made_there / "strategy.py").exists())
        self.assertEqual(sorted(path.name for path in (local_account / "custom-strategies").iterdir()), ["c1"])

    def set_runtime_aside_on_the_vps(self) -> None:
        """The VPS has no Runtime; the stand-in bootstrap's next start puts it back, as an install does."""
        (self.remote_runtime / "runtime" / "current.json").rename(self.remote_runtime / "runtime" / "current.json.uninstalled")

    def test_deploying_again_to_a_vps_that_lost_its_runtime_installs_it_and_copies_the_strategies(self) -> None:
        self.install_local()
        self.deploy_with_the_plugin_key()
        moved_at = json.loads((self.local_home / "remote" / "target.json").read_text())["activated_at"]
        disabled_here = self.local_lifecycle_calls().count("disable")
        # The server was reset: no plugin copy, no Runtime and none of the copied strategies.
        shutil.rmtree(self.remote_home / ".algorover-remote")
        shutil.rmtree(self.remote_home / ".algorover")
        self.set_runtime_aside_on_the_vps()
        located, status = self.call([self.tool(1, "algorover_runtime_target", {"action": "status"}), self.tool(2, "algorover_runtime_status")])
        where = located["result"]["structuredContent"]
        self.assertEqual((where["placement"], where["remote_reachable"], where["required_action"]), ("remote", True, "deploy_to_vps"))
        self.assertEqual(where["remote_runtime"], {"state": "not_installed", "message": None, "runtime_version": None})
        self.assertIn(f"is set to run on the VPS ubuntu@{HOST}, but its Runtime there is not ready (not_installed)", located["result"]["content"][0]["text"])
        self.assertIn("Call deploy_to_vps for this VPS", located["result"]["content"][0]["text"])
        # The Runtime status names the same single next step instead of none.
        self.assertEqual((status["result"]["structuredContent"]["state"], status["result"]["structuredContent"]["required_action"]), ("not_installed", "deploy_to_vps"))
        self.assertIn("no Runtime is installed there. Call deploy_to_vps for this VPS", status["result"]["content"][0]["text"])
        # Deploying again is a repair plan, not a report that it already runs.
        asked = self.deploy()
        prompt = asked["structuredContent"]
        self.assertEqual(prompt["state"], "awaiting_confirmation", asked["content"][0]["text"])
        self.assertEqual((prompt["plan"]["steps"], prompt["plan"]["local"], prompt["plan"]["migration"]["items"]), (["install_runtime"], {"state": "moved"}, 2))
        self.assertIn("this plan repairs it", asked["content"][0]["text"])
        self.assertNotIn("this computer's Runtime services stop", asked["content"][0]["text"])
        with self.remote_host(self.remote_runtime):
            repaired = self.deploy(confirmation=prompt["confirmation"])
            done = repaired["structuredContent"]
            self.assertEqual(done["state"], "deployed", repaired["content"][0]["text"])
            self.assertEqual((done["completed_steps"], done["migration"]), (["install_runtime"], {"copied": 2, "skipped": 0}))
            # The conversation already talked to this VPS, and this computer was stopped at the first move.
            self.assertEqual(done["required_action"], "continue")
            self.assertIn("is repaired and runs on the VPS", repaired["content"][0]["text"])
            self.assertEqual(self.target({"action": "status"})["structuredContent"]["required_action"], None)
        self.assertEqual(self.local_lifecycle_calls().count("disable"), disabled_here)
        self.assertEqual(json.loads((self.local_home / "remote" / "target.json").read_text())["activated_at"], moved_at)
        remote_account = self.remote_home / ".algorover" / "accounts" / ACCOUNT
        self.assertEqual((remote_account / "custom-strategies" / "c1" / "strategy.py").read_text(), "print('mine')\n")
        self.assertEqual((remote_account / "strategies" / "pkg" / "strategy.py").read_text(), "PKG = 1\n")

    @unittest.skipUnless(sys.platform.startswith("linux"), "the lock owner's start time is read from /proc")
    def test_a_long_install_reports_progress_and_the_next_call_finishes_without_a_second_approval(self) -> None:
        self.users({"ubuntu": {"home": str(self.remote_home), "uid": 1000, "password": None, "groups": [], "sudo": "none", "own_keys": True}})
        (self.state / "linger-ubuntu").write_text("")
        prompt = self.deploy()["structuredContent"]
        self.assertEqual(prompt["plan"]["steps"], ["install_key", "connect_runtime"])
        # An installation is running on the VPS: its lock is held by a live process.
        installer = subprocess.Popen(["sleep", "300"])
        self.addCleanup(installer.kill)
        lock = self.remote_runtime / "runtime" / "lifecycle.lock"
        lock.mkdir()
        birth = "linux:" + Path(f"/proc/{installer.pid}/stat").read_text().split(") ")[1].split(" ")[19]
        (lock / "owner.json").write_text(json.dumps({"pid": installer.pid, "birth": birth}))
        (self.remote_runtime / "runtime" / "lifecycle.json").write_text(json.dumps({"phase": "prepare", "download_received": 5, "download_total": 9}))
        arguments = {"action": "deploy_to_vps", "host": HOST, "user": "ubuntu"}
        with self.remote_host(self.remote_runtime), self.conversation() as ask:
            waiting = ask({**arguments, "confirmation": prompt["confirmation"]})
            busy = waiting["structuredContent"]
            self.assertEqual((busy["state"], busy["required_action"], busy["completed_steps"]), ("installing", "wait_and_deploy_again", ["install_key"]), waiting["content"][0]["text"])
            self.assertEqual(busy["remote_status"]["message"], "runtime_operation_pending")
            self.assertNotEqual(waiting.get("isError"), True)
            self.assertIn("phase=prepare download=5/9", waiting["content"][0]["text"])
            self.assertIn("call deploy_to_vps again with the same arguments", waiting["content"][0]["text"])
            # Nothing moved yet, and the location says the installation is not there yet either.
            self.assertFalse((self.local_home / "remote" / "target.json").exists())
            # Another conversation never saw the approval: it shows what is left as a plan.
            other = self.deploy()["structuredContent"]
            self.assertEqual((other["state"], other["plan"]["steps"]), ("awaiting_confirmation", ["connect_runtime"]))
            self.assertNotEqual(other["confirmation"], prompt["confirmation"])
            # The installation ended: the same conversation goes on with what is left, unasked.
            installer.kill()
            installer.wait()
            finished = ask(arguments)
            self.assertEqual(finished["structuredContent"]["state"], "deployed", finished["content"][0]["text"])
            self.assertEqual(finished["structuredContent"]["completed_steps"], ["connect_runtime"])
            # The approval ended with the move: the VPS runs, so a further call only reports it.
            self.assertEqual(ask(arguments)["structuredContent"]["state"], "status")
        self.assertTrue((self.local_home / "remote" / "target.json").exists())

    def test_a_reinstalled_vps_in_use_is_deployed_again_once_the_user_confirms_it_was_replaced(self) -> None:
        self.deploy_with_the_plugin_key()
        # The server was reinstalled: another host key, and AlgoRover's own key is gone with the rest.
        other_key = "ssh-ed25519 AAAAC3NzaC1lZDI1NTE5AAAAIOtherKeyOtherKeyOtherKeyOtherKeyOtherKey0"
        (self.remote_home / ".ssh" / "authorized_keys").unlink()
        shutil.rmtree(self.remote_home / ".algorover-remote")
        self.set_runtime_aside_on_the_vps()
        where = self.target({"action": "status"}, FAKE_SSH_HOST_KEY=other_key)
        self.assertEqual((where["structuredContent"]["remote_reachable"], where["structuredContent"]["message"], where["structuredContent"]["required_action"]),
                         (False, "ssh_host_key_changed", "deploy_to_vps"))
        changed = self.target({"action": "deploy_to_vps", "host": HOST, "user": "ubuntu"}, FAKE_SSH_HOST_KEY=other_key)
        self.assertEqual(changed["structuredContent"]["needs"], ["confirm_server_replaced"])
        replaced = self.target({"action": "deploy_to_vps", "host": HOST, "user": "ubuntu", "reset_host_key": True}, FAKE_SSH_HOST_KEY=other_key)
        plan = replaced["structuredContent"]
        self.assertEqual(plan["state"], "awaiting_confirmation", replaced["content"][0]["text"])
        self.assertEqual(plan["plan"]["steps"], ["install_key", "install_runtime"])
        # An unreachable VPS that only lost its network is not asked to be set up again.
        down = self.target({"action": "status"}, FAKE_SSH_DOWN="1")["structuredContent"]
        self.assertEqual((down["message"], down["required_action"]), ("ssh_timeout", "check_remote_connection"))

    def deploy_with_the_plugin_key(self) -> None:
        self.users({"ubuntu": {"home": str(self.remote_home), "uid": 1000, "password": None, "groups": [], "sudo": "none", "own_keys": True}})
        (self.state / "linger-ubuntu").write_text("")
        prompt = self.deploy()["structuredContent"]
        self.assertEqual(prompt["state"], "awaiting_confirmation", prompt)
        with self.remote_host(self.remote_runtime):
            deployed = self.deploy(confirmation=prompt["confirmation"])
        self.assertEqual(deployed["structuredContent"]["state"], "deployed", deployed["content"][0]["text"])

    def local_lifecycle_calls(self) -> list[str]:
        log = self.local_home / "fake-bootstrap.log"
        return [json.loads(line)[0] for line in log.read_text().splitlines()] if log.exists() else []

    def test_moving_back_installs_a_missing_runtime_here_and_reports_a_start_that_failed(self) -> None:
        self.deploy_with_the_plugin_key()
        made_there = self.remote_home / ".algorover" / "accounts" / ACCOUNT
        (made_there / "strategies" / "pkg").mkdir(parents=True)
        (made_there / "strategies" / "pkg" / "strategy.py").write_text("PKG = 2\n")
        (made_there / ".env").write_text("BINANCE_API_KEY=stays-on-the-vps\n")
        asked = self.target({"action": "switch_to_local"})
        prompt = asked["structuredContent"]
        self.assertEqual((prompt["state"], prompt["summary"]["local"]), ("awaiting_confirmation", "install"))
        self.assertIn("this computer has no AlgoRover Runtime yet: it is downloaded, installed and started now", asked["content"][0]["text"])
        self.assertNotIn("ensure-start", self.local_lifecycle_calls())
        result = self.target({"action": "switch_to_local", "confirmation": prompt["confirmation"]})
        back = result["structuredContent"]
        # The stand-in bootstrap installs nothing, so the start is reported as failed; the location is this computer all the same.
        self.assertEqual((back["state"], back["placement"]), ("switched", "local"))
        self.assertEqual(back["local_runtime"], {"action": "install", "state": "error", "message": "host_not_ready", "runtime_version": None})
        self.assertIn("Its Runtime here did NOT start (host_not_ready): in the new conversation call algorover_runtime_start", result["content"][0]["text"])
        self.assertEqual(self.local_lifecycle_calls()[-1], "ensure-start")
        self.assertFalse((self.local_home / "remote" / "target.json").exists())
        # The VPS keeps what was made there, credentials included; this computer got none of it.
        self.assertFalse(self.live.exists())
        self.assertTrue((made_there / ".env").exists())
        self.assertTrue((made_there / "strategies" / "pkg" / "strategy.py").exists())

    def test_moving_back_updates_an_older_runtime_here_also_when_the_vps_is_unreachable(self) -> None:
        self.deploy_with_the_plugin_key()
        # A Runtime of an earlier version was left on this computer.
        runtime(self.local_home, "sha256:" + "1" * 64, "1.2.7")
        refused = self.target({"action": "switch_to_local"}, FAKE_SSH_DOWN="1")["structuredContent"]
        self.assertEqual(refused["required_action"], "confirm_force_switch")
        self.assertNotIn("ensure-start", self.local_lifecycle_calls())
        asked = self.target({"action": "switch_to_local", "force": True}, FAKE_SSH_DOWN="1")
        prompt = asked["structuredContent"]
        self.assertEqual((prompt["state"], prompt["summary"]["local"]), ("awaiting_confirmation", "update"))
        self.assertIn("this computer's Runtime is from an older version: it is updated and started now", asked["content"][0]["text"])
        result = self.target({"action": "switch_to_local", "force": True, "confirmation": prompt["confirmation"]}, FAKE_SSH_DOWN="1")
        back = result["structuredContent"]
        self.assertEqual((back["state"], back["placement"], back["local_runtime"]["action"]), ("switched", "local", "update"))
        self.assertIn("(the unreachable VPS was not stopped)", result["content"][0]["text"])
        self.assertEqual(self.local_lifecycle_calls()[-1], "ensure-start")

    def test_missing_rights_unsupported_servers_and_changed_host_keys_are_explained(self) -> None:
        # A sudo user logged in by key without a password: linger needs the sudo password.
        self.users({"ubuntu": {"home": str(self.remote_home), "uid": 1000, "password": PASSWORD, "groups": ["sudo"], "sudo": "password", "own_keys": True}})
        needs = self.deploy()["structuredContent"]
        self.assertEqual((needs["state"], needs["needs"]), ("needs_input", ["sudo_password"]))
        rejected = self.deploy(sudo_password="wrong")["structuredContent"]
        self.assertEqual(rejected["needs"], ["sudo_password_rejected"])
        accepted = self.deploy(sudo_password=PASSWORD)["structuredContent"]
        self.assertEqual(accepted["plan"]["steps"], ["enable_linger", "install_key", "connect_runtime"])
        lenient = self.deploy(allow_not_durable=True)["structuredContent"]
        self.assertEqual(lenient["state"], "awaiting_confirmation")
        self.assertIn("remote_linger_unavailable", lenient["plan"]["warnings"])
        self.assertFalse(lenient["plan"]["suitable_for_live"])
        # A user without sudo cannot get linger: allowed, but not fit for 7x24 trading.
        self.users({"ubuntu": {"home": str(self.remote_home), "uid": 1000, "password": None, "groups": [], "sudo": "none", "own_keys": True}})
        (self.state / "no-systemd").write_text("")
        plain = self.deploy()["structuredContent"]
        self.assertEqual(plain["state"], "awaiting_confirmation")
        self.assertIn("remote_services_unmanaged", plain["plan"]["warnings"])
        self.assertFalse(plain["plan"]["suitable_for_live"])
        # arm64 is refused before anything changes.
        (self.state / "arm64").write_text("")
        blocked = self.deploy()["structuredContent"]
        self.assertEqual(blocked["state"], "unsuitable")
        self.assertIn("remote_platform_unsupported", blocked["check"]["blocking"])
        (self.state / "arm64").unlink()
        # A different host key is refused until the user says the server was replaced.
        (self.local_home / "remote" / "known_hosts").write_text(f"{HOST} ssh-ed25519 AAAAC3NzaC1lZDI1NTE5AAAAIOtherKeyOtherKeyOtherKeyOtherKeyOtherKey0\n")
        changed = self.deploy()
        self.assertEqual(changed["structuredContent"]["needs"], ["confirm_server_replaced"])
        self.assertIn("reset_host_key", changed["content"][0]["text"])
        replaced = self.deploy(reset_host_key=True)["structuredContent"]
        self.assertEqual(replaced["state"], "awaiting_confirmation")
        # A key file the VPS does not accept, and injection through the address, never reach a login.
        key_file = self.parent / "provider.pem"
        subprocess.run(["ssh-keygen", "-q", "-t", "ed25519", "-N", "", "-f", str(key_file)], check=True)
        key_file.chmod(0o644)
        self.users({"ubuntu": {"home": str(self.remote_home), "uid": 1000, "password": None, "groups": [], "sudo": "nopasswd"}})
        refused_key = self.deploy(key_file=str(key_file))["structuredContent"]
        self.assertEqual(refused_key["needs"], ["key_file_rejected"])
        (self.remote_home / ".ssh").mkdir(exist_ok=True)
        (self.remote_home / ".ssh" / "authorized_keys").write_text(Path(f"{key_file}.pub").read_text())
        keyed = self.deploy(key_file=str(key_file))["structuredContent"]
        self.assertEqual(keyed["state"], "awaiting_confirmation", keyed)
        self.assertFalse(list((self.local_home / "remote").glob("imported-key-*")))
        before = self.ssh_log.read_text()
        injected = self.call([self.tool(1, "algorover_runtime_target", {"action": "deploy_to_vps", "host": "-oProxyCommand=x", "user": "ubuntu"})])[0]
        self.assertEqual(injected["error"]["message"], "invalid_destination")
        self.assertEqual(self.ssh_log.read_text(), before)

    def test_this_computer_lists_the_location_tool_and_says_where_it_runs(self) -> None:
        initialize, listed = self.call([{"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {}},
                                        {"jsonrpc": "2.0", "id": 2, "method": "tools/list", "params": {}}])
        self.assertIn("runs on this computer", initialize["result"]["instructions"])
        tool = next(item for item in listed["result"]["tools"] if item["name"] == "algorover_runtime_target")
        self.assertEqual(tool["inputSchema"]["properties"]["action"]["enum"], ["status", "deploy_to_vps", "switch_to_local"])
        status = self.target({"action": "status"})["structuredContent"]
        self.assertEqual((status["placement"], status["destination"]), ("local", None))


if __name__ == "__main__":
    unittest.main()
