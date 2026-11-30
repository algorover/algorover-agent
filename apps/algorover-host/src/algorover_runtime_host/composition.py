"""Python Runtime Host composition root; adapters remain peers over one application."""

from __future__ import annotations

from dataclasses import dataclass
import json
import os
from pathlib import Path
import socket
from typing import Callable, Mapping

from algorover_runtime_host.application import RuntimeApplication, RuntimeApplicationPeer
from algorover_runtime_host.application.service import BindingResult
from algorover_runtime_host.application.presentation_store import FilePresentationStore
from algorover_runtime_host.application.peer_http import RuntimePeerHttpAdapter
from algorover_runtime_host.contracts.operation import EffectCertainty, first_operation_registry
from algorover_core import defaults
from algorover_core.contracts.runtime_manifest import RuntimeManifestEnvelope, RuntimeProfile
from algorover_runtime_host.mcp import McpAdapter, RuntimeMcpServer
from algorover_runtime_host.plugin_staging import PluginStageResult, PluginStager
from algorover_runtime_host.release import RuntimeArtifactVerifier, RuntimeResolver
from algorover_runtime_host.products import ProductLimits, ProductOperationBinding, configure_process, load_products
from algorover_runtime_host.lifecycle import HostConnectionAuthority, RuntimeHostLock
from algorover_runtime_host.admission import AdmittedBinding, MaintenanceAdmission
from algorover_runtime_host.bindings.trading import (
    EntitlementChangeBinding, EntitlementRefresher, TradingServiceClient, product_context, trading_operation_bindings,
)
from algorover_runtime_host.bindings.service_control import service_control_bindings
from algorover_runtime_host.contracts.operation import EffectClass
from algorover_runtime_host.state_schema import admit_state
from algorover_runtime_host.presentation import dashboard_target_fragment, parse_dashboard_handoff_target
from algorover_runtime_host.gateway import BrowserGateway
from algorover_runtime_host.gateway.events import TradingEvents

PLACEMENT_VARIABLE = "ALGOROVER_RUNTIME_PLACEMENT"
_SERVICES_SCHEMA = "algorover-services-v1"
_SERVICES_MAX_BYTES = 64 * 1024


class RuntimePlacement:
    """Where this Host runs: ``remote`` on the user's VPS (the page arrives through an SSH
    tunnel), otherwise ``local``.

    Bootstrap records it in ``runtime/services.json`` on every start
    (apps/algorover-bootstrap/services.mjs ``resolvedPlacement``). The record is read again
    whenever the file changes, so a Host that keeps running across such a start follows it. A
    record without the field (written by a bootstrap from before it) leaves what the launcher
    pinned in this process's environment.

    The same record says how the services were started: ``autostart`` is false when no service
    manager runs them (``mode`` is ``detached``, design/11 section 2), so nothing starts them
    again after the machine restarts or the user logs out."""

    def __init__(self, services: Path, environ: Mapping[str, str] = os.environ) -> None:
        self._services = services
        self._pinned = "remote" if environ.get(PLACEMENT_VARIABLE) == "remote" else "local"
        self._read: tuple[object, str, bool] | None = None

    def __call__(self) -> str:
        return self._current()[1]

    def autostart(self) -> bool:
        return self._current()[2]

    def _current(self) -> tuple[object, str, bool]:
        try:
            stat = self._services.stat()
            version: object = (stat.st_mtime_ns, stat.st_size, stat.st_ino)
        except OSError:
            version = None
        read = self._read
        if read is None or read[0] != version:
            record = self._recorded()
            placement = record.get("placement")
            read = self._read = (version, placement if placement in ("local", "remote") else self._pinned,
                                 record.get("mode") != "detached")
        return read

    def _recorded(self) -> dict[str, object]:
        try:
            with self._services.open("rb") as handle:
                data = handle.read(_SERVICES_MAX_BYTES + 1)
            value = json.loads(data) if len(data) <= _SERVICES_MAX_BYTES else None
        except (OSError, ValueError):
            return {}
        return value if isinstance(value, dict) and value.get("schema") == _SERVICES_SCHEMA else {}


def placement_fields(placement: str, autostart: bool = True) -> dict[str, object]:
    """The placement a page shows; on a VPS also its short host name, so the user sees which one.
    ``autostart`` is given only when it is false: the page then says how to bring the services back."""
    fields: dict[str, object] = {"placement": placement}
    if placement == "remote":
        fields["placement_host"] = socket.gethostname().split(".", 1)[0][:63]
    if not autostart:
        fields["autostart"] = False
    return fields


class FrontEnds:
    """Each product's browser front end is served by the Host's own browser gateway (D22)."""

    def __init__(self, gateways: dict[str, BrowserGateway], runtime_id: str,
                 placement: Callable[[], str] = lambda: "local", autostart: Callable[[], bool] = lambda: True) -> None:
        self.gateways = gateways
        self.runtime_id = runtime_id
        self.placement = placement
        self.autostart = autostart

    def status(self, profile: str) -> dict[str, object]:
        gateway = self.gateways[profile]
        return {"profile": profile, "running": True, "ready": True, "pid": os.getpid(), "url": gateway.url,
                "runtime_id": self.runtime_id, **placement_fields(self.placement(), self.autostart())}

    def open(self, profile: str, target: dict[str, str] | None) -> dict[str, object]:
        gateway = self.gateways[profile]
        return {"url": gateway.open_url(dashboard_target_fragment(target) if target is not None else ""),
                "reused": True}

    def close(self) -> None:
        for gateway in self.gateways.values():
            gateway.stop()


class DashboardOpenBinding:
    """``dashboard.open``: a URL of the product's front end, optionally at one strategy."""

    def __init__(self, front_ends: FrontEnds, profile: RuntimeProfile) -> None:
        self.front_ends = front_ends
        self.profile = profile

    def invoke(self, arguments: object) -> object:
        if not isinstance(arguments, dict) or set(arguments) - {"target"}:
            raise ValueError("dashboard.open arguments are invalid")
        target = parse_dashboard_handoff_target(arguments["target"]) if "target" in arguments else None
        value = self.front_ends.open(self.profile.value, target)
        return BindingResult.completed(
            {"profile": self.profile.value, "running": True, "url": value["url"], "reused": value["reused"]},
            EffectCertainty.KNOWN_NO_EFFECT,
            retry_safe=True,
        )


class FrontEndConfigBinding:
    """``app.config.get`` with the Host's placement added: the product owns the rest of the
    front end configuration, the Host owns where it runs and whether it starts by itself."""

    def __init__(self, owner: object, placement: Callable[[], str], autostart: Callable[[], bool] = lambda: True) -> None:
        self.owner = owner
        self.placement = placement
        self.autostart = autostart

    def invoke(self, arguments: object) -> BindingResult:
        result = self.owner.invoke(arguments)
        if result.status != "completed" or not isinstance(result.output, dict):
            return result
        return BindingResult.completed({**result.output, **placement_fields(self.placement(), self.autostart())}, result.effect,
                                       retry_safe=result.retry_safe)


@dataclass(frozen=True)
class RuntimeHostPaths:
    runtime_state_root: Path
    plugin_state_root: Path
    live_state_root: Path
    live_plugin_template: Path
    host_port: int = 0
    marketplace_origin: str = defaults.UNSET_MARKETPLACE_ORIGIN
    live_dashboard_port: int = defaults.PRODUCTION.live_dashboard_port
    environment: str = "production"
    live_static_root: Path | None = None


@dataclass
class RunningRuntimeHost:
    runtime_root: Path
    manifest: RuntimeManifestEnvelope
    server: RuntimeMcpServer
    products: dict[RuntimeProfile, object]
    stages: dict[RuntimeProfile, PluginStageResult]
    instance_lock: RuntimeHostLock
    application: RuntimeApplication
    front_ends: FrontEnds
    entitlements: EntitlementRefresher | None = None

    def close(self) -> None:
        try:
            if self.entitlements is not None:
                self.entitlements.close()
            self.front_ends.close()
            self.server.stop()
        finally:
            self.instance_lock.close()

    def __enter__(self) -> "RunningRuntimeHost":
        return self

    def __exit__(self, *_: object) -> None:
        self.close()


class RuntimeHostComposition:
    def __init__(
        self,
        paths: RuntimeHostPaths,
        verifier: RuntimeArtifactVerifier,
        stop_callback: Callable[[], None] | None = None,
        runtime_id: str | None = None,
    ) -> None:
        self.paths = paths
        self.verifier = verifier
        self.stop_callback = stop_callback
        self.runtime_id = runtime_id

    def start(self) -> RunningRuntimeHost:
        instance_lock = RuntimeHostLock(self.paths.runtime_state_root).acquire()
        server: RuntimeMcpServer | None = None
        gateways: dict[str, BrowserGateway] = {}
        entitlements: EntitlementRefresher | None = None
        try:
            runtime_root, manifest = RuntimeResolver(self.paths.runtime_state_root).resolve_active(self.runtime_id)
            # Metadata only: the bootstrap hashed every file at installation and hashes again
            # when this Host fails to start (bootstrap.mjs::startHost).
            self.verifier.verify_tree(runtime_root, manifest, allow_installed_manifest=True, content=False)
            state_roots = {RuntimeProfile.LIVE: self.paths.live_state_root}
            for profile in manifest.payload.profiles:
                admit_state(state_roots[profile], profile.value)
            # Product services run in this process (ADR 0012); settings they read come
            # from the environment, configured once before any request thread starts.
            configure_process(state_roots={profile: state_roots[profile] for profile in manifest.payload.profiles},
                              environment=self.paths.environment, marketplace_origin=self.paths.marketplace_origin,
                              auto_system_proxy=True)
            products = load_products(
                manifest.payload.profiles, state_roots=state_roots, runtime_root=runtime_root,
                runtime_id=manifest.runtime_id,
                capabilities={name: availability.available for name, availability in manifest.payload.capabilities.items()})
            registry = first_operation_registry()
            admission = MaintenanceAdmission(operations.jobs.active for operations in products.values())
            limits = ProductLimits()
            bindings = {}
            for operation in registry.payload.operations:
                if operation.binding.startswith("trading.") or operation.binding == "dashboard.open":
                    continue  # the trading service and the front ends answer these, not a product
                for profile, operations in products.items():
                    if profile in operation.profiles:
                        owner = ProductOperationBinding(operations, operation, limits)
                        bindings[(profile, operation.binding)] = AdmittedBinding(owner, admission,
                            allowed=operation.effect in {EffectClass.READ_LOCAL, EffectClass.READ_REMOTE}
                            or operation.id == "job.cancel")
            placement = RuntimePlacement(self.paths.runtime_state_root / "services.json")
            for profile in products:
                if (profile, "app.config.get") in bindings:
                    bindings[(profile, "app.config.get")] = FrontEndConfigBinding(bindings[(profile, "app.config.get")], placement, placement.autostart)
            front_ends = FrontEnds(gateways, manifest.runtime_id, placement, placement.autostart)
            for profile in products:
                bindings[(profile, "dashboard.open")] = DashboardOpenBinding(front_ends, profile)
            live_context = product_context(bindings[(RuntimeProfile.LIVE, "identity.status")],
                                           bindings[(RuntimeProfile.LIVE, "strategy.configuration.resolve")],
                                           bindings[(RuntimeProfile.LIVE, "strategy.entitlement.check")],
                                           bindings.get((RuntimeProfile.LIVE, "network.proxy.get")))
            trading_client = TradingServiceClient(state_roots[RuntimeProfile.LIVE], self.paths.environment,
                                                  manifest.runtime_id)
            # Pushes strategy entitlements to the user's engines while the Host runs, read or not.
            entitlements = EntitlementRefresher(trading_client, live_context)
            bindings.update(trading_operation_bindings(trading_client, live_context, entitlements))
            claim = (RuntimeProfile.LIVE, "redeem.code.claim")
            if claim in bindings:  # a redeemed code reaches running strategies at once
                bindings[claim] = EntitlementChangeBinding(bindings[claim], entitlements)
            bindings.update(service_control_bindings(self.paths.runtime_state_root))
            application = RuntimeApplication(
                registry=registry,
                profile_bindings=bindings,
                available_capabilities={
                    name
                    for name, availability in manifest.payload.capabilities.items()
                    if availability.available
                },
                # What in-chat cards show survives reloads and Host restarts (ADR 0020).
                presentation_stores={
                    profile: FilePresentationStore(state_roots[profile] / "presentation")
                    for profile in manifest.payload.profiles
                },
            )
            for profile in products:
                gateway = BrowserGateway(
                    profile, application, port=self.paths.live_dashboard_port,
                    static_root=self.paths.live_static_root or _package_directory("algorover", "ui_assets"),
                    account_ref=live_context.account_ref,
                    events=TradingEvents(state_roots[profile], self.paths.environment, manifest.runtime_id),
                    tunnelled=lambda: placement() == "remote")
                _start_gateway(gateway)
                gateways[profile.value] = gateway
            tokens = HostConnectionAuthority(
                self.paths.plugin_state_root,
                port=self.paths.host_port,
            ).load_or_create(renew=True)
            cli_peers = {profile: RuntimeApplicationPeer(application, profile) for profile in manifest.payload.profiles}
            from algorover_runtime_host.presentation import (
                ACTIVITIES_RESOURCE,
                AppResource,
                CONFIRMATION_RESOURCE,
                ONBOARDING_RESOURCE,
                SEARCH_RESULTS_RESOURCE,
                VIEW_RESOURCE,
                content_addressed_uri,
                dashboard_redirect_domains,
            )
            app_root = runtime_root / "apps" / "mcp-app"
            resource_files = (
                (CONFIRMATION_RESOURCE, "AlgoRover attended confirmation", app_root / "confirmation.html"),
                (ONBOARDING_RESOURCE, "AlgoRover strategy onboarding", app_root / "onboarding.html"),
                (SEARCH_RESULTS_RESOURCE, "AlgoRover strategy search results", app_root / "search-results.html"),
                (VIEW_RESOURCE, "AlgoRover in-chat view", app_root / "view.html"),
                (ACTIVITIES_RESOURCE, "AlgoRover activities", app_root / "activities.html"),
            )
            dashboard_origins = tuple(gateways[profile.value].url for profile in manifest.payload.profiles)
            app_resources = tuple(
                AppResource(
                    content_addressed_uri(resource, manifest.runtime_id),
                    name,
                    path.read_text(encoding="utf-8"),
                    redirect_domains=dashboard_redirect_domains(resource, dashboard_origins),
                )
                for resource, name, path in resource_files
                if path.is_file() and not path.is_symlink()
            )
            server = RuntimeMcpServer(
                McpAdapter(
                    application,
                    tokens,
                    app_resources,
                    runtime_id=manifest.runtime_id,
                    runtime_version=manifest.payload.release_version,
                    runtime_readiness=lambda profile: front_ends.status(profile.value)["ready"] is True,
                ),
                peer_adapter=RuntimePeerHttpAdapter(
                    cli_peers,
                    {profile: tokens.live_app for profile in manifest.payload.profiles},
                ),
                port=self.paths.host_port,
                on_stop=self.stop_callback,
                maintenance=admission.control,
                require_runtime_identity=True,
                diagnostics=lambda: {
                    profile.value: {"loaded": True, "dashboard": front_ends.status(profile.value)}
                    for profile in products
                },
            )
            server.start()
            templates = {RuntimeProfile.LIVE: self.paths.live_plugin_template}
            token_by_profile = {RuntimeProfile.LIVE: tokens.live}
            peer_token_by_profile = {RuntimeProfile.LIVE: tokens.live_app}
            stager = PluginStager(self.paths.plugin_state_root)
            stages = {
                profile: stager.stage(
                    templates[profile],
                    profile,
                    endpoint=f"{server.url}/mcp/{profile.value}",
                    bearer_token=token_by_profile[profile],
                    peer_token=peer_token_by_profile[profile],
                    runtime_id=manifest.runtime_id,
                    runtime_platform=(manifest.payload.target.os.value, manifest.payload.target.arch.value),
                )
                for profile in manifest.payload.profiles
            }
            if entitlements is not None:
                entitlements.start()
            return RunningRuntimeHost(
                runtime_root,
                manifest,
                server,
                products,
                stages,
                instance_lock,
                application,
                front_ends,
                entitlements,
            )
        except BaseException:
            if entitlements is not None:
                entitlements.close()
            for gateway in gateways.values():
                gateway.stop()
            if server is not None:
                server.stop()
            instance_lock.close()
            raise


def _package_directory(package: str, *parts: str) -> Path | None:
    """A data directory inside an installed package, located without importing the package."""
    import importlib.util

    spec = importlib.util.find_spec(package)
    locations = list(spec.submodule_search_locations or []) if spec is not None else []
    return Path(locations[0]).joinpath(*parts) if locations else None


def _start_gateway(gateway: BrowserGateway) -> None:
    """Listen on the product's fixed port; if it is taken, use a free one (never kill the occupant)."""
    try:
        gateway.start()
    except OSError:
        requested = gateway.port
        gateway.port = 0
        gateway.start()
        import sys

        print(f"AlgoRover {gateway.profile.value} front end port {requested} is in use; serving {gateway.url}",
              file=sys.stderr)
