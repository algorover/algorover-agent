"""An installed strategy is named as the Marketplace names it now (``packages.listing``)."""

from __future__ import annotations

import json
from pathlib import Path
import tempfile
from types import SimpleNamespace
import unittest

from algorover.custom_strategies.display_names import strategy_display_name, strategy_display_names
from algorover.packages import listing
from algorover.services.catalog import CatalogService
from algorover.services.install import strategy_content


def _install(strategies: Path, version: str = "1.0.0") -> Path:
    package = strategies / "grid_one"
    (package / "configs").mkdir(parents=True)
    (package / "marketplace.json").write_text(json.dumps({
        "name": "Old Grid", "summary": "Old summary", "description": "Old description",
        "translations": {"zh-CN": {"name": "旧网格", "summary": "旧摘要"}},
    }), encoding="utf-8")
    (package / ".marketplace.json").write_text(json.dumps(
        {"source": "algorover-marketplace", "slug": "grid-one", "version": version}), encoding="utf-8")
    return package


def _answer(locale: str, name: str, **extra: str) -> dict[str, str]:
    return {"slug": "grid-one", "version": "1.0.0", "name": name, "content_locale": locale, **extra}


class StrategyListingTest(unittest.TestCase):
    def setUp(self) -> None:
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.strategies = Path(temporary.name) / "strategies"
        self.package = _install(self.strategies)

    def test_package_text_is_shown_until_the_marketplace_is_read(self) -> None:
        self.assertEqual(strategy_display_names(self.strategies, "grid_one"), {"en": "Old Grid", "zh-CN": "旧网格"})

    def test_marketplace_name_replaces_the_package_name_everywhere(self) -> None:
        listing.record(self.strategies, _answer("en", "New Grid", summary="New summary", description="New text"), "en")
        listing.record(self.strategies, _answer("zh-CN", "新网格"), "zh-CN")
        self.assertEqual(strategy_display_names(self.strategies, "grid_one"), {"en": "New Grid", "zh-CN": "新网格"})
        manifest = json.loads((self.package / "marketplace.json").read_text(encoding="utf-8"))
        self.assertEqual(strategy_display_name(self.strategies.parent, "grid-one", "1.0.0", manifest), "New Grid 1.0.0")
        chinese = strategy_content(self.package, "grid_one", "zh-CN")
        # A field the Marketplace answer did not carry keeps the package's translation.
        self.assertEqual((chinese["display_name"], chinese["summary"]), ("新网格", "旧摘要"))
        english = strategy_content(self.package, "grid_one", "en")
        self.assertEqual((english["display_name"], english["summary"], english["description"]),
                         ("New Grid", "New summary", "New text"))
        # The package itself is untouched: its identity does not change with the Marketplace text.
        self.assertEqual(manifest["name"], "Old Grid")

    def test_text_that_fell_back_to_english_is_recorded_as_english(self) -> None:
        listing.record(self.strategies, _answer("en", "New Grid"), "ko")
        self.assertEqual(strategy_display_names(self.strategies, "grid_one"), {"en": "New Grid", "zh-CN": "旧网格"})

    def test_another_version_or_an_uninstalled_strategy_is_not_recorded(self) -> None:
        listing.record(self.strategies, {**_answer("en", "Next Grid"), "version": "2.0.0"}, "en")
        listing.record(self.strategies, {**_answer("en", "Other"), "slug": "other-one"}, "en")
        self.assertFalse((self.strategies.parent / "strategy-listings").exists())

    def test_a_record_of_a_replaced_version_is_ignored(self) -> None:
        listing.record(self.strategies, _answer("en", "New Grid"), "en")
        (self.package / ".marketplace.json").write_text(json.dumps(
            {"source": "algorover-marketplace", "slug": "grid-one", "version": "2.0.0"}), encoding="utf-8")
        self.assertEqual(strategy_display_names(self.strategies, "grid_one")["en"], "Old Grid")

    def test_forget_drops_the_record(self) -> None:
        listing.record(self.strategies, _answer("en", "New Grid"), "en")
        listing.forget(self.strategies, "grid_one")
        self.assertEqual(strategy_display_names(self.strategies, "grid_one")["en"], "Old Grid")

    def test_catalog_page_and_detail_record_installed_strategies(self) -> None:
        import algorover.marketplace_client.catalog as client

        page = {"strategies": [_answer("zh-CN", "新网格", summary="新摘要", description="截断的简介…")], "total": 1}
        original = client.guest_search
        client.guest_search = lambda **_: page
        self.addCleanup(setattr, client, "guest_search", original)
        service = CatalogService(SimpleNamespace(authenticated=lambda: False),
                                 inspect_owner=lambda _: {"strategy": _answer("zh-CN", "新网格", description="完整简介")},
                                 strategies_root=lambda: self.strategies)
        service.browse({"locale": "zh-CN"})
        chinese = strategy_content(self.package, "grid_one", "zh-CN")
        # A page's description is a shortened preview and is not recorded.
        self.assertEqual((chinese["display_name"], chinese["summary"], chinese["description"]), ("新网格", "新摘要", "Old description"))
        service.detail({"slug": "grid-one", "version": "1.0.0", "locale": "zh-CN"})
        self.assertEqual(strategy_content(self.package, "grid_one", "zh-CN")["description"], "完整简介")


if __name__ == "__main__":
    unittest.main()
