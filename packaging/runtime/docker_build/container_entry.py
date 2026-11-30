from datetime import datetime, timezone
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import time


def main() -> None:
    product, target_id, version, core_name, core_sha256, core_identity = sys.argv[1:]
    workspace = Path("/workspace")
    shutil.copytree("/source", workspace, dirs_exist_ok=True)
    for directory in ("/cache/home", "/cache/tmp", "/cache/runtime"):
        Path(directory).mkdir(parents=True, exist_ok=True)
    cache_link = workspace / ".local/cache/algorover-runtime"
    cache_link.parent.mkdir(parents=True)
    cache_link.symlink_to("/cache/runtime", target_is_directory=True)
    subprocess.run([
        sys.executable, "packaging/build_delivery.py", "platform", product, target_id, version,
        "--backtest-core-wheel", str(workspace / ".build-inputs" / core_name),
        "--backtest-core-sha256", core_sha256, "--backtest-core-source-identity", core_identity,
    ], cwd=workspace, check=True)
    sys.path.insert(0, str(workspace / "packaging/runtime"))
    from accept_candidate import accept, delivery

    artifact = workspace / "dist/runtime-artifacts" / product / target_id
    delivery.validate_artifact(artifact, product, version)
    manifest = delivery.load_json(artifact / "RUNTIME.json")
    report = {"schema": "algorover-docker-runtime-acceptance-v1", "started_at": datetime.now(timezone.utc).isoformat(), "status": "failed"}
    started = time.monotonic()
    try:
        with tempfile.TemporaryDirectory(prefix="accept-artifact-", dir=artifact.parent) as temporary:
            candidate = Path(temporary)
            archive = candidate / "runtime.zip"
            shutil.copyfile(artifact / "runtime.zip", archive)
            delivery.atomic_json(candidate / "manifest-request.json", {"payload": manifest["payload"], "archive_path": str(archive)})
            accept(candidate, report)
        report["status"] = "passed"
    finally:
        report.update(finished_at=datetime.now(timezone.utc).isoformat(), seconds=time.monotonic() - started)
        delivery.atomic_json(Path("/reports") / f"{target_id}.json", report)
    for filename in ("RUNTIME.json", "runtime.zip", "build-receipt.json"):
        delivery.atomic_copy(artifact / filename, Path("/artifacts") / filename)


if __name__ == "__main__":
    main()
