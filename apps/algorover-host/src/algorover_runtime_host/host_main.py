"""Bundled-Python Runtime Host process entry point."""

from __future__ import annotations

import argparse
import json
from pathlib import Path
import signal
from threading import Event
from urllib.parse import urlsplit

from algorover_runtime_host.composition import RuntimeHostComposition, RuntimeHostPaths
from algorover_core import defaults
from algorover_core.contracts.errors import ContractError
from algorover_runtime_host.logs import configure_host_logging
from algorover_runtime_host.release import RuntimeArtifactVerifier, RuntimePlatform




def validate_environment_isolation(args: argparse.Namespace, parser: argparse.ArgumentParser) -> None:
    expected = defaults.environment(args.environment)
    expected_port = expected.live_dashboard_port
    if args.live_dashboard_port != expected_port:
        parser.error(f"{args.environment} requires Dashboard port {expected_port}")
    if args.marketplace_origin is not None:
        if args.marketplace_origin.rstrip("/") != expected.marketplace_origin:
            parser.error(
                f"{args.environment} Runtime requires its fixed Marketplace origin",
            )
    if args.environment == "local":
        home = Path.home().resolve()
        forbidden = {
            home / ".algorover-runtime-live",
            home / ".algorover-runtime-live-production",
            home / ".algorover",
        }
        roots = {
            args.runtime_state_root.resolve().parent,
            args.live_state_root.resolve(),
        }
        if any(
            root == production_root or root.is_relative_to(production_root)
            for root in roots
            for production_root in forbidden
        ):
            parser.error("local Runtime requires isolated Runtime and product state roots")


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--runtime-state-root", required=True, type=Path)
    parser.add_argument("--runtime-id")
    parser.add_argument("--plugin-state-root", required=True, type=Path)
    parser.add_argument("--live-state-root", required=True, type=Path)
    parser.add_argument("--live-plugin-template", required=True, type=Path)
    parser.add_argument("--host-port", type=int, default=0)
    parser.add_argument("--environment", choices=("local", "production"), required=True)
    parser.add_argument("--marketplace-origin")
    parser.add_argument("--live-dashboard-port", type=int, default=defaults.PRODUCTION.live_dashboard_port)
    args = parser.parse_args(argv)
    validate_environment_isolation(args, parser)
    configure_host_logging()
    from algorover_core.process_limits import raise_open_file_limit

    raise_open_file_limit()
    if args.marketplace_origin is not None:
        origin = urlsplit(args.marketplace_origin)
        loopback = origin.hostname in {"127.0.0.1", "localhost", "::1"}
        if origin.username or origin.password or origin.query or origin.fragment or origin.path not in {"", "/"}:
            parser.error("--marketplace-origin must be an absolute credential-free origin")
        if args.environment == "local" and not (origin.scheme == "http" and loopback):
            parser.error("local Marketplace origin must be HTTP loopback")
        if args.environment == "production" and origin.scheme != "https":
            parser.error("production Marketplace origin must use HTTPS")
    paths = RuntimeHostPaths(
        args.runtime_state_root,
        args.plugin_state_root,
        args.live_state_root,
        args.live_plugin_template,
        args.host_port,
        (args.marketplace_origin or defaults.UNSET_MARKETPLACE_ORIGIN).rstrip("/"),
        args.live_dashboard_port,
        args.environment,
    )
    stop = Event()
    for name in ("SIGINT", "SIGTERM"):
        if hasattr(signal, name):
            signal.signal(getattr(signal, name), lambda *_: stop.set())
    composition = RuntimeHostComposition(
        paths,
        RuntimeArtifactVerifier(RuntimePlatform.current()),
        stop_callback=stop.set,
        runtime_id=args.runtime_id,
    )
    try:
        started = composition.start()
    except ContractError as error:
        if error.code != "host_already_running":
            raise
        # A service manager started a second instance: "already running" is success
        # (docs/architecture/design/11 section 1.2), so the manager does not restart it.
        print(json.dumps({"schema": "algorover-runtime-host-already-running-v1"}), flush=True)
        return 0
    with started as running:
        print(
            json.dumps(
                {
                    "schema": "algorover-runtime-host-ready-v1",
                    "runtime_id": running.manifest.runtime_id,
                    "stages": {
                        profile.value: str(stage.stage_root)
                        for profile, stage in running.stages.items()
                    },
                },
                sort_keys=True,
                separators=(",", ":"),
            ),
            flush=True,
        )
        stop.wait()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
