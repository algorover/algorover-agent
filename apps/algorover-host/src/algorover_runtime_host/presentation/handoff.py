"""Strict public Dashboard navigation targets."""

from __future__ import annotations

import re
from urllib.parse import quote

from algorover_core.contracts.errors import ContractError, require_exact_keys, require_string
_SLUG = re.compile(r"^[a-z0-9]+(?:-[a-z0-9]+)*$")
_VERSION = re.compile(
    r"^(0|[1-9]\d*)\.(0|[1-9]\d*)\.(0|[1-9]\d*)"
    r"(?:-((?:0|[1-9]\d*|\d*[A-Za-z-][0-9A-Za-z-]*)(?:\."
    r"(?:0|[1-9]\d*|\d*[A-Za-z-][0-9A-Za-z-]*))*))?"
    r"(?:\+([0-9A-Za-z-]+(?:\.[0-9A-Za-z-]+)*))?$"
)
_CONTENT_SHA256 = re.compile(r"^[0-9a-f]{64}$")
_REDEEM_CODE = re.compile(r"^[0-9A-Za-z-]{16,32}$")
_CUSTOM_ID = re.compile(r"^[a-z0-9]{6}$")
_VENUE = re.compile(r"^[A-Z][A-Z0-9_]{1,31}$")
_INSTANCE_ID = re.compile(r"^si_[0-9a-z]{1,61}$")
_MODES = frozenset({"demo", "live"})
# Live Dashboard pages an in-chat card hands over to; the same list as the contract's.
DASHBOARD_PAGES = frozenset({"strategies", "live"})


def parse_dashboard_handoff_target(value: object) -> dict[str, object]:
    """Decode the closed public target at the presentation boundary: one strategy, one redeem
    code, one custom strategy (optionally at one revision), one Dashboard page or
    one trading account on the Live page (optionally at one instance)."""

    kind = value.get("kind") if isinstance(value, dict) else None
    if kind == "page":
        target = require_exact_keys(value, required={"kind", "page"}, context="Dashboard handoff target")
        page = require_string(target["page"], "handoff page")
        if page not in DASHBOARD_PAGES:
            raise ContractError("invalid_input", "Dashboard handoff target is invalid")
        return {"kind": "page", "page": page}
    if kind == "trading_account":
        target = require_exact_keys(value, required={"kind", "venue", "mode"}, optional={"instance_id"},
                                    context="Dashboard handoff target")
        venue = require_string(target["venue"], "handoff venue")
        mode = require_string(target["mode"], "handoff mode")
        instance_id = require_string(target["instance_id"], "handoff instance") if "instance_id" in target else None
        if not _VENUE.fullmatch(venue) or mode not in _MODES or (instance_id is not None and not _INSTANCE_ID.fullmatch(instance_id)):
            raise ContractError("invalid_input", "Dashboard handoff target is invalid")
        return {"kind": "trading_account", "venue": venue, "mode": mode, **({"instance_id": instance_id} if instance_id else {})}
    if kind == "custom_strategy":
        target = require_exact_keys(value, required={"kind", "custom_id"}, optional={"revision"},
                                    context="Dashboard handoff target")
        custom_id = require_string(target["custom_id"], "handoff custom strategy")
        revision = target.get("revision")
        if not _CUSTOM_ID.fullmatch(custom_id) or (revision is not None and (
                type(revision) is not int or not 1 <= revision <= 999_999)):
            raise ContractError("invalid_input", "Dashboard handoff target is invalid")
        return {"kind": "custom_strategy", "custom_id": custom_id, **({"revision": revision} if revision else {})}
    if kind == "redeem":
        target = require_exact_keys(value, required={"kind", "code"}, context="Dashboard handoff target")
        code = require_string(target["code"], "handoff redeem code")
        if not _REDEEM_CODE.fullmatch(code):
            raise ContractError("invalid_input", "Dashboard handoff target is invalid")
        return {"kind": "redeem", "code": code}
    target = require_exact_keys(
        value,
        required={"kind", "slug", "version", "content_sha256"},
        context="Dashboard handoff target",
    )
    kind = require_string(target["kind"], "handoff target kind")
    slug = require_string(target["slug"], "handoff strategy slug")
    version = require_string(target["version"], "handoff strategy version")
    content_sha256 = require_string(target["content_sha256"], "handoff strategy content identity")
    if kind != "strategy" or not _SLUG.fullmatch(slug) or not _VERSION.fullmatch(version) or not _CONTENT_SHA256.fullmatch(content_sha256):
        raise ContractError("invalid_input", "Dashboard handoff target is invalid")
    return {
        "kind": kind,
        "slug": slug,
        "version": version,
        "content_sha256": content_sha256,
    }


def dashboard_target_fragment(value: object) -> str:
    """A public catalog identity goes straight into the fragment, so no temporary registry is kept for non-sensitive data.

    A redeem code also goes straight into the fragment: it has already appeared in the conversation,
    the link is valid only on the local loopback, and the Dashboard rewrites the hash right after
    handling the target.
    """

    target = parse_dashboard_handoff_target(value)
    if target["kind"] == "page":
        return f"#/{target['page']}"
    if target["kind"] == "trading_account":
        instance = f"/{target['instance_id']}" if target.get("instance_id") else ""
        return f"#/_target/v1/trading-account/{target['venue']}/{target['mode']}{instance}"
    if target["kind"] == "redeem":
        return f"#/_target/v1/redeem/{target['code']}"
    if target["kind"] == "custom_strategy":
        revision = f"/r{target['revision']}" if target.get("revision") else ""
        return f"#/_target/v1/custom/{target['custom_id']}{revision}"
    return (
        "#/_target/v1/strategy/"
        f"{quote(target['slug'], safe='')}/"
        f"{quote(target['version'], safe='')}/"
        f"{target['content_sha256']}"
    )
