"""Platform-independent releases end to end: release, mirror, plugin update, real Bootstrap.

Each step runs the real ``release_delivery`` against the previously "uploaded" mirror, then
the released plugin's own resolver and rendered Bootstrap install and start a fixture Host on
this machine. No real Runtime, product state, service manager or external network is used.
"""

from __future__ import annotations

from contextlib import redirect_stdout
from functools import partial
from http.server import SimpleHTTPRequestHandler, ThreadingHTTPServer
import io
import json
import os
from pathlib import Path
import shutil
import signal
import subprocess
import sys
import tempfile
from threading import Thread
import unittest
from unittest.mock import patch
from urllib.request import ProxyHandler, Request, build_opener
import zipfile

from packaging import build_delivery, release_carry_over
from packaging.build_delivery import canonical, digest_bytes, release_delivery, verify_delivery
from packaging.runtime.installation_layout import RESOLVER_MODULE, RESOLVER_SOURCE
from packaging.versioning import stage_runtime_plugin


PYTHON = "runtime/python/bin/python3"
# The same protocol fixture as apps/algorover-bootstrap/strict-startup.test.mjs: a Host that
# serves status/stop/MCP initialize and writes its loopback connection, plus idle tradingd
# and maintenance entries.
HOST_FIXTURE = """#!{node}
const fs=require('node:fs'),path=require('node:path'),http=require('node:http');
const args=process.argv.slice(2), get=k=>args[args.indexOf(k)+1];
if(args.includes('-c')) process.exit(0);
if(args.includes('-m') && get('-m')==='algorover.tradingd') {{
 const control=['--status','--drain','--resume-after-upgrade'].find(flag=>args.includes(flag));
 if(!control) process.exit(0);
 process.stdout.write(JSON.stringify(control==='--status'?{{schema:'algorover-tradingd-status-v1',running:false,state:null,work_open:false,upgrade_pending:false,engines:[]}}:{{schema:'algorover-tradingd-control-v1',result:control==='--drain'?'not_running':'resumed'}})+'\\n');
 process.exit(0);
}}
if(args.includes('-m') && get('-m')==='algorover.runtime_maintenance') {{
 process.stdout.write(JSON.stringify({{schema:'algorover-live-maintenance-v1',jobs:[],pinned_runtime_ids:[]}}));
 process.exit(0);
}}
const state=get('--runtime-state-root'), plugins=get('--plugin-state-root');
const id=args.includes('--runtime-id')?get('--runtime-id'):JSON.parse(fs.readFileSync(path.join(state,'current.json'))).current_runtime_id;
fs.mkdirSync(path.join(plugins,'connections'),{{recursive:true}});
const server=http.createServer((request,response)=>{{
 response.setHeader('Content-Type','application/json');
 if(request.url==='/host/stop') {{response.writeHead(202);response.end(JSON.stringify({{stopping:true,runtime_id:id}}));setTimeout(()=>server.close(()=>process.exit(0)),10);return;}}
 if(request.url==='/host/status') {{response.end(JSON.stringify({{runtime_id:id,pid:process.pid}}));return;}}
 if(request.url==='/host/quiesce') {{response.end(JSON.stringify({{maintenance:true,blockers:[]}}));return;}}
 if(request.url==='/host/resume') {{response.end(JSON.stringify({{maintenance:false,blockers:[]}}));return;}}
 if(request.url==='/mcp/{product}') {{response.end(JSON.stringify({{result:{{serverInfo:{{runtimeId:id}}}}}}));return;}}
 response.writeHead(404);response.end('{{}}');
}});
server.listen(0,'127.0.0.1',()=>{{
 fs.writeFileSync(path.join(state,'host.lock'),JSON.stringify({{pid:process.pid}}));
 fs.writeFileSync(path.join(plugins,'connection-authority.json'),JSON.stringify({{'{product}_app':'a'.repeat(64)}}),{{mode:0o600}});
 fs.writeFileSync(path.join(plugins,'connections','{product}.json'),JSON.stringify({{schema:'algorover-loopback-connection-v1',profile:'{product}',endpoint:'http://127.0.0.1:'+server.address().port+'/mcp/{product}',bearer_token:'t'.repeat(64),runtime_id:id}}),{{mode:0o600}});
}});
"""


class MirrorHandler(SimpleHTTPRequestHandler):
    """Static R2 stand-in that records every request path."""

    requests: list[str]

    def log_message(self, *_args: object) -> None:
        self.requests.append(f"{self.command} {self.path}")


@unittest.skipIf(os.name == "nt" or shutil.which("node") is None, "POSIX fixture Host needs Node.js")
class PlatformIndependentReleaseTests(unittest.TestCase):
    def setUp(self) -> None:
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        self.mirror = self.root / "r2"
        self.mirror.mkdir()
        self.requests: list[str] = []
        handler = type("Handler", (MirrorHandler,), {"requests": self.requests})
        server = ThreadingHTTPServer(("127.0.0.1", 0), partial(handler, directory=str(self.mirror)))
        Thread(target=server.serve_forever, daemon=True).start()
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)
        production = build_delivery.delivery_environment("production")
        self.public = str(production["base_url"]).rstrip("/")
        self.local = f"http://127.0.0.1:{server.server_port}/algorover"
        self.native = build_delivery.current_target_id()
        self.native_platform = build_delivery.target_platform(self.native)
        self.other = next(target for target in ("macos-arm64-cp312", "linux-amd64-glibc235-cp312") if build_delivery.target_platform(target) != self.native_platform)
        self.environment = {**production, "supported_runtime_targets": sorted([self.native, self.other])}
        # Releases read the public channel; serve it (over real HTTP) from the mirror.
        read, size = release_carry_over.read_published, release_carry_over.published_archive_size
        for name, real in (("read_published", read), ("published_archive_size", size)):
            mirrored = (lambda real: lambda url, *rest: real(url.replace(self.public, self.local, 1), *rest))(real)
            patcher = patch.object(release_carry_over, name, side_effect=mirrored)
            patcher.start()
            self.addCleanup(patcher.stop)

    def artifact(self, product: str, version: str, target_id: str, *, skill: bytes | None = None) -> Path:
        """A native three-file artifact whose Runtime embeds the current plugin."""
        os_name, arch = build_delivery.target_platform(target_id).split("-")
        with tempfile.TemporaryDirectory() as temporary:
            plugin = stage_runtime_plugin(Path(temporary) / "plugin", product, version)
            embedded = {f"plugins/algorover-{product}/{path.relative_to(plugin).as_posix()}": path.read_bytes() for path in plugin.rglob("*") if path.is_file()}
        if skill is not None:
            embedded[f"plugins/algorover-{product}/skills/algorover/SKILL.md"] = skill
        node = shutil.which("node")
        entries = {
            PYTHON: HOST_FIXTURE.format(node=node, product=product).encode(),
            "runtime/python/lib/python3.12/site-packages/" + RESOLVER_MODULE: RESOLVER_SOURCE.read_bytes(),
            **embedded,
        }
        directory = self.root / "artifacts" / product / version / target_id
        directory.mkdir(parents=True, exist_ok=True)
        archive = directory / "runtime.zip"
        with zipfile.ZipFile(archive, "w", compression=zipfile.ZIP_STORED) as bundle:
            for name, data in sorted(entries.items()):
                info = zipfile.ZipInfo(name, date_time=(2026, 1, 1, 0, 0, 0))
                info.external_attr = (0o100755 if name == PYTHON else 0o100644) << 16
                bundle.writestr(info, data)
        archive_bytes = archive.read_bytes()
        payload = {
            "schema": "algorover-runtime-manifest-v1", "contract_version": {"major": 1, "minor": 0}, "release_version": version,
            "symlink_policy": "dereference_and_forbid", "archive_size": len(archive_bytes), "archive_sha256": digest_bytes(archive_bytes),
            "target": {"os": os_name, "arch": arch, "minimum_os_version": None, "libc_family": "glibc" if os_name == "linux" else None,
                       "minimum_libc_version": "2.35" if os_name == "linux" else None, "archive_format": "zip"},
            "python": {"implementation": "cpython", "version": "3.12.14", "abi": "cp312", "executable": PYTHON, "isolated": True, "user_site_enabled": False},
            "profiles": [product], "operation_registry_digest": "sha256:" + "1" * 64,
            "components": [{"name": "fixture", "version": version, "tree_digest": digest_bytes(entries[PYTHON])}], "capabilities": {},
            "files": [{"path": name, "kind": "file", "size": len(data), "sha256": digest_bytes(data), "executable": name == PYTHON} for name, data in sorted(entries.items())],
            "sbom": {"format": "spdx_json", "path": PYTHON, "sha256": digest_bytes(entries[PYTHON])},
        }
        manifest = {"runtime_id": digest_bytes(canonical(payload)), "payload": payload}
        (directory / "RUNTIME.json").write_bytes(canonical(manifest) + b"\n")
        receipt = {"schema": "algorover-platform-artifact-v1", "product": product, "version": version, "target_id": target_id,
                   "platform": f"{os_name}-{arch}", "runtime_id": manifest["runtime_id"], "files": {
                       name: {"size": (directory / name).stat().st_size, "sha256": digest_bytes((directory / name).read_bytes())}
                       for name in ("RUNTIME.json", "runtime.zip")}}
        (directory / "build-receipt.json").write_bytes(canonical(receipt) + b"\n")
        return directory

    def release(self, product: str, version: str, targets: list[str], *, skill: bytes | None = None, files_only: bool = False, **options: object) -> Path:
        """Run the real release for ``version`` with new artifacts for ``targets`` only, then upload it.

        ``files_only`` stands for ``r2-upload --files-only``: the production channel stays as it was.
        """
        output = self.root / "deliveries" / product / version
        args = type("Args", (), {"product": product, "version": version, "environment": "production", "output": output,
                                 "artifacts": [self.artifact(product, version, target, skill=skill) for target in targets], **options})()
        with patch.object(build_delivery, "product_version", return_value=version), \
                patch.object(build_delivery, "delivery_environment", return_value=self.environment), redirect_stdout(io.StringIO()):
            self.assertEqual(release_delivery(args), 0)
            self.assertEqual(verify_delivery(type("Args", (), {"root": output})()), 0)
            build_delivery.require_published_channel(output, uploaded=False)
            # r2-upload stand-in: immutable objects first, the channel last.
            repository = output / "repository"
            for path in sorted(repository.rglob("*"), key=lambda item: "/channels/" in item.as_posix()):
                if path.is_file() and not (files_only and "/channels/" in path.as_posix()):
                    destination = self.mirror / "algorover" / path.relative_to(repository)
                    if destination.exists() and "/channels/" not in destination.as_posix():
                        self.assertEqual(destination.read_bytes(), path.read_bytes(), "published bytes are immutable")
                    destination.parent.mkdir(parents=True, exist_ok=True)
                    shutil.copyfile(path, destination)
            build_delivery.require_plugin_publication(output, "dev" if files_only else "main")
        return output

    def promote(self, delivery: Path, product: str) -> None:
        """The full r2-upload of an already uploaded trial: only the channel is new."""
        relative = Path(product) / "channels" / "production.json"
        with patch.object(build_delivery, "delivery_environment", return_value=self.environment):
            build_delivery.require_published_channel(delivery, uploaded=False)
            shutil.copyfile(delivery / "repository" / relative, self.mirror / "algorover" / relative)
            build_delivery.require_plugin_publication(delivery, "main")

    def plugin(self, product: str, delivery: Path) -> Path:
        """Install the reviewed plugin ZIP the way a marketplace update would."""
        report = json.loads((delivery / "build-report.json").read_text())
        installed = self.root / "installed" / product / report["release_version"]
        with zipfile.ZipFile(delivery / "plugin-artifacts" / f"algorover-{product}-{report['release_version']}.zip") as package:
            package.extractall(installed)
        return installed

    def call(self, plugin: Path, product: str, home: Path, names: list[str]) -> list[dict]:
        requests = "".join(json.dumps({"jsonrpc": "2.0", "id": index, "method": "tools/call", "params": {"name": name, "arguments": {}}}) + "\n"
                           for index, name in enumerate(names, 1))
        env = {"PATH": os.environ.get("PATH", ""), "HOME": str(home), "LANG": "en_US.UTF-8", "ALGOROVER_SERVICE_MODE": "detached",
               "ALGOROVER_PLUGIN_STATE_ROOT": str(home / "plugins"),
               "ALGOROVER_LIVE_STATE_ROOT": str(home / "live-state"),
               "ALGOROVER_CHANNEL_URL": f"{self.local}/{product}/channels/production.json"}
        completed = subprocess.run(["node", str(plugin / "resolver.mjs"), product], input=requests, text=True,
                                   capture_output=True, env=env, timeout=180, check=False)
        self.assertEqual(completed.returncode, 0, completed.stderr)
        return [json.loads(line)["result"]["structuredContent"] for line in completed.stdout.splitlines() if '"id":' in line]

    def stop_host(self, home: Path, product: str) -> None:
        connection = home / "plugins" / "connections" / f"{product}.json"
        try:
            endpoint = json.loads(connection.read_text())["endpoint"].rsplit("/mcp/", 1)[0]
            build_opener(ProxyHandler({})).open(Request(f"{endpoint}/host/stop", data=b"{}", method="POST"), timeout=5).close()
        except (OSError, ValueError, KeyError):
            pass
        try:
            os.kill(int(json.loads((home / "runtime" / "host.lock").read_text())["pid"]), signal.SIGTERM)
        except (OSError, ValueError, KeyError):
            pass

    def downloads(self, product: str) -> list[str]:
        return [item for item in self.requests if item.startswith("GET ") and f"/{product}/releases/" in item and item.endswith("/runtime.zip")]

    def test_one_platform_at_a_time_keeps_the_other_platforms_runtime(self) -> None:
        product = "live"
        home = self.root / "users" / product
        self.addCleanup(self.stop_host, home, product)
        native_path = f"/{product}/releases/{{}}/{self.native_platform}/runtime.zip"

        # 1. First publication: only this machine's platform is built.
        first = self.release(product, "1.4.0", [self.native])
        first_plugin = self.plugin(product, first)
        started = self.call(first_plugin, product, home, ["algorover_runtime_start", "algorover_runtime_status"])
        self.assertEqual((started[1]["state"], started[1]["runtime_version"], started[1]["version"]), ("ready", "1.4.0", "1.4.0"))
        native_id = started[1]["runtime_id"]
        self.assertEqual(self.downloads(product), [f"GET /algorover{native_path.format('1.4.0')}"])

        # 2. Later only the other platform is built; this platform's Runtime is carried.
        second = self.release(product, "1.4.1", [self.other])
        report = json.loads((second / "build-report.json").read_text())
        self.assertEqual(report["carried_targets"], [self.native_platform])
        second_plugin = self.plugin(product, second)
        bindings = json.loads((second_plugin / "delivery.json").read_text())["runtime_bindings"]
        self.assertIn({"os": self.native_platform.split("-")[0], "arch": self.native_platform.split("-")[1], "release_version": "1.4.0", "runtime_id": native_id}, bindings)
        status = self.call(second_plugin, product, home, ["algorover_runtime_status", "algorover_runtime_start", "algorover_runtime_status"])
        # The updated plugin sees the same Runtime as ready and starts it without a download or switch.
        self.assertEqual((status[0]["state"], status[0]["version"], status[0]["runtime_version"]), ("ready", "1.4.1", "1.4.0"))
        self.assertEqual((status[2]["state"], status[2]["runtime_id"]), ("ready", native_id))
        self.assertEqual(len(self.downloads(product)), 1)
        # The plugin that was never updated keeps working although the channel moved on.
        self.assertEqual(self.call(first_plugin, product, home, ["algorover_runtime_status"])[0]["state"], "ready")

        # 3. This platform is rebuilt next; the other platform's Runtime is carried in turn.
        third = self.release(product, "1.4.2", [self.native])
        self.assertEqual(json.loads((third / "build-report.json").read_text())["carried_targets"], [build_delivery.target_platform(self.other)])
        third_plugin = self.plugin(product, third)
        updated = self.call(third_plugin, product, home, ["algorover_runtime_status", "algorover_runtime_start", "algorover_runtime_status"])
        self.assertEqual(updated[0]["state"], "update_required")
        self.assertEqual((updated[2]["state"], updated[2]["runtime_version"]), ("ready", "1.4.2"))
        self.assertNotEqual(updated[2]["runtime_id"], native_id)
        self.assertEqual(self.downloads(product)[-1], f"GET /algorover{native_path.format('1.4.2')}")
        channel = json.loads((self.mirror / "algorover" / product / "channels" / "production.json").read_text())
        self.assertEqual(sorted((f"{item['os']}-{item['arch']}", item["release_version"]) for item in channel["targets"]),
                         sorted([(self.native_platform, "1.4.2"), (build_delivery.target_platform(self.other), "1.4.1")]))
        self.stop_host(home, product)

    def test_trial_release_installs_from_its_binding_while_the_channel_stays(self) -> None:
        product = "live"
        public_home, trial_home = self.root / "trial-public" / product, self.root / "trial-internal" / product
        self.addCleanup(self.stop_host, public_home, product)
        self.addCleanup(self.stop_host, trial_home, product)
        channel_file = self.mirror / "algorover" / product / "channels" / "production.json"
        native_path = f"GET /algorover/{product}/releases/{{}}/{self.native_platform}/runtime.zip"

        public = self.release(product, "1.7.0", [self.native])
        public_plugin = self.plugin(product, public)
        published = channel_file.read_bytes()

        # Internal trial: files are uploaded, the plugin goes to a trial branch only.
        trial = self.release(product, "1.7.1", [self.native], files_only=True)
        self.assertEqual(channel_file.read_bytes(), published)
        with patch.object(build_delivery, "delivery_environment", return_value=self.environment), \
                self.assertRaisesRegex(SystemExit, "does not serve this delivery"):
            build_delivery.require_plugin_publication(trial, "main")
        trial_plugin = self.plugin(product, trial)

        # A tester installs the trial version although the channel names the public one.
        tested = self.call(trial_plugin, product, trial_home, ["algorover_runtime_start", "algorover_runtime_status"])
        self.assertEqual((tested[1]["state"], tested[1]["version"], tested[1]["runtime_version"]), ("ready", "1.7.1", "1.7.1"))
        self.assertEqual(self.downloads(product)[-1], native_path.format("1.7.1"))
        # A new public user is not affected by the trial.
        started = self.call(public_plugin, product, public_home, ["algorover_runtime_start", "algorover_runtime_status"])
        self.assertEqual((started[1]["state"], started[1]["version"], started[1]["runtime_version"]), ("ready", "1.7.0", "1.7.0"))
        self.assertEqual(self.downloads(product)[-1], native_path.format("1.7.0"))

        # Promotion replaces only the channel; the tested Runtime is the public one, no new download.
        self.promote(trial, product)
        channel = json.loads(channel_file.read_text())
        self.assertEqual([(item["release_version"], item["runtime_id"]) for item in channel["targets"]], [("1.7.1", tested[1]["runtime_id"])])
        downloads = len(self.downloads(product))
        promoted = self.call(trial_plugin, product, trial_home, ["algorover_runtime_status", "algorover_runtime_start", "algorover_runtime_status"])
        self.assertEqual((promoted[0]["state"], promoted[2]["state"], promoted[2]["runtime_id"]), ("ready", "ready", tested[1]["runtime_id"]))
        self.assertEqual(len(self.downloads(product)), downloads)
        # A public user who updates the plugin moves to the promoted Runtime.
        updated = self.call(trial_plugin, product, public_home, ["algorover_runtime_status", "algorover_runtime_start", "algorover_runtime_status"])
        self.assertEqual(updated[0]["state"], "update_required")
        self.assertEqual((updated[2]["state"], updated[2]["runtime_version"]), ("ready", "1.7.1"))
        self.stop_host(public_home, product)
        self.stop_host(trial_home, product)

    def test_withdrawn_platform_is_refused_by_the_new_plugin_until_it_is_released_again(self) -> None:
        product = "live"
        home = self.root / "withdrawn" / product
        self.addCleanup(self.stop_host, home, product)
        first_plugin = self.plugin(product, self.release(product, "1.5.0", [self.native]))
        started = self.call(first_plugin, product, home, ["algorover_runtime_start", "algorover_runtime_status"])
        self.assertEqual(started[1]["state"], "ready")
        native_id = started[1]["runtime_id"]
        downloads = len(self.downloads(product))

        # The other platform ships alone and this platform is deliberately withdrawn.
        second = self.release(product, "1.5.1", [self.other], drop_platform=[self.native_platform])
        report = json.loads((second / "build-report.json").read_text())
        self.assertEqual((report["dropped_targets"], report["carried_targets"]), ([self.native_platform], []))
        second_plugin = self.plugin(product, second)
        refused = self.call(second_plugin, product, home, ["algorover_runtime_start", "algorover_runtime_status"])
        for status in refused:
            self.assertEqual((status["state"], status["message"], status["required_action"]), ("stale_session", "runtime_platform_unsupported", "update_plugin_and_reload"))
        self.assertEqual(len(self.downloads(product)), downloads)

        # A user who did not update keeps the running Runtime; its objects stay published.
        kept = self.call(first_plugin, product, home, ["algorover_runtime_status"])[0]
        self.assertEqual((kept["state"], kept["runtime_id"]), ("ready", native_id))

        # Releasing this platform again restores it for everyone who updates.
        third_plugin = self.plugin(product, self.release(product, "1.5.2", [self.native]))
        updated = self.call(third_plugin, product, home, ["algorover_runtime_status", "algorover_runtime_start", "algorover_runtime_status"])
        self.assertEqual(updated[0]["state"], "update_required")
        self.assertEqual((updated[2]["state"], updated[2]["runtime_version"]), ("ready", "1.5.2"))
        self.stop_host(home, product)

    def test_runtime_built_with_other_skill_text_is_carried_only_when_accepted(self) -> None:
        product = "live"
        home = self.root / "skills" / product
        self.addCleanup(self.stop_host, home, product)
        first_plugin = self.plugin(product, self.release(product, "1.6.0", [self.native], skill=b"older skill text\n"))
        started = self.call(first_plugin, product, home, ["algorover_runtime_start", "algorover_runtime_status"])
        self.assertEqual(started[1]["state"], "ready")
        downloads = len(self.downloads(product))
        with self.assertRaisesRegex(SystemExit, "--accept-skill-changes"):
            self.release(product, "1.6.1", [self.other])
        second = self.release(product, "1.6.1", [self.other], accept_skill_changes=True)
        report = json.loads((second / "build-report.json").read_text())
        self.assertEqual(report["carried_targets"], [self.native_platform])
        self.assertEqual(list(report["accepted_skill_changes"]), [self.native_platform])
        status = self.call(self.plugin(product, second), product, home, ["algorover_runtime_status", "algorover_runtime_start", "algorover_runtime_status"])
        self.assertEqual((status[0]["state"], status[0]["version"], status[0]["runtime_version"]), ("ready", "1.6.1", "1.6.0"))
        self.assertEqual((status[2]["state"], status[2]["runtime_id"]), ("ready", started[1]["runtime_id"]))
        self.assertEqual(len(self.downloads(product)), downloads)
        self.stop_host(home, product)


if __name__ == "__main__":
    unittest.main()
