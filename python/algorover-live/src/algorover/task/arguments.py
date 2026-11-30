"""CLI-equivalent argument lists for the backtest and data tasks.

The tasks run the same code paths as ``algorover backtest`` and ``algorover data pull``
in-process; building the arguments through the CLI parser keeps one definition of
their meaning.
"""

from __future__ import annotations

from typing import Any, Mapping

from algorover.venues.preflight import pinned_market_cli_args


def backtest_argv(arguments: Mapping[str, Any]) -> list[str]:
    argv = ["backtest", str(arguments["strategy"]), "--preset", str(arguments["preset"]),
            "--start", str(arguments["start"]), "--end", str(arguments["end"])]
    if arguments.get("venue"):
        argv += ["--venue", str(arguments["venue"])]
    if arguments.get("workspace_plan") is not None:
        argv += workspace_argv(arguments["workspace_plan"])
    argv += pinned_market_cli_args({"resolved_market": arguments.get("resolved_market")})
    return argv


def workspace_argv(plan: Mapping[str, Any]) -> list[str]:
    settings = plan["settings"]
    leg_id = next(iter(settings["starting_balances"]))
    result = [
        "--workspace-configuration", str(plan["configuration"]),
        "--workspace-revision", str(plan["configuration_revision"]),
        "--workspace-digest", str(plan["configuration_sha256"]),
        "--starting-balance", str(settings["starting_balances"][leg_id]),
        "--leverage", str(settings["leverages"][leg_id]),
    ]
    if settings.get("order_fraction") is not None:
        result += ["--order-fraction", str(settings["order_fraction"])]
    if settings.get("max_total_exposure_fraction") is not None:
        result += ["--max-total-exposure-fraction", str(settings["max_total_exposure_fraction"])]
    if settings.get("max_equivalent_leverage") is not None:
        result += ["--max-equivalent-leverage", str(settings["max_equivalent_leverage"])]
    if settings["maker_fee_bps"][leg_id] is not None:
        result += ["--maker-fee-bps", str(settings["maker_fee_bps"][leg_id])]
    if settings["taker_fee_bps"][leg_id] is not None:
        result += ["--taker-fee-bps", str(settings["taker_fee_bps"][leg_id])]
    return result


def data_argv(request: Mapping[str, Any]) -> list[str]:
    """``data pull`` arguments for a request already checked by ``services.backtests.data_request``."""
    argv = ["data", "pull", "--venue", request["venue"], "--instrument", request["instrument"],
            "--data-type", request["data_type"]]
    if request.get("bar_type"):
        argv += ["--bar-type", request["bar_type"]]
    if request.get("start"):
        argv += ["--start", request["start"], "--end", request["end"]]
    else:
        argv += ["--days", str(request["days"])]
    for value in request.get("adapter_set", []):
        argv += ["--adapter-set", value]
    return argv
