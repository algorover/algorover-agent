# Runtime SBOM

`packaging/runtime/generate_sbom.py` writes `SBOM.spdx.json` (SPDX 2.3) from the staged Runtime
Python: one package per installed Python distribution, each with a SHA-256 over that
distribution's installed files. Files outside any distribution (the CPython interpreter, the MCP
App, the licence bundle) are not SBOM packages; the Runtime manifest's file inventory covers them.
The manifest binds the SBOM path and SHA-256; the archive builder fails with `sbom_missing` when
the declared SBOM is absent (`algorover_runtime_host.release.builder.RuntimeArchiveBuilder`).

The third-party licence bundle copied into every Runtime as `licenses/` is kept in
[`packaging/licenses/`](../licenses/); `ci_stage_runtime.py` copies it into the stage.
