"""Searching the Marketplace by exchange (QA 2026-11-14: BYBIT can be chosen for a downloaded strategy,
yet searching BYBIT finds none).

The Server catalog indexes the exchanges a package declares. Presets are derived onto the other crypto
exchanges on the user's machine, so a filter on one of those must not be sent as if the index could
answer it, and the caller is told.
"""

from __future__ import annotations

from types import SimpleNamespace as NS
import unittest
from unittest.mock import patch

from algorover.services import catalog as catalog_module
from algorover.services.catalog import CatalogService, selectable_venue


def _discover_result(**changes):
    return {"contract_version": "2.1", "strategies": [], "unsupported_constraints": [],
            "needs_clarification": [], "relaxed_filters": [], **changes}


class SelectableVenueTests(unittest.TestCase):
    def test_names_the_crypto_exchanges_presets_are_derived_onto(self) -> None:
        self.assertEqual(selectable_venue("BYBIT"), "BYBIT")
        self.assertEqual(selectable_venue(" bybit "), "BYBIT")
        self.assertEqual(selectable_venue("Gate.io"), "GATEIO")
        self.assertEqual(selectable_venue("gate"), "GATEIO")
        self.assertEqual(selectable_venue("coinbase"), "COINBASE_INTL")
        self.assertEqual(selectable_venue("COINBASE_INTL"), "COINBASE_INTL")
        self.assertEqual(selectable_venue("binance"), "BINANCE")

    def test_leaves_brokers_hidden_exchanges_and_other_text_alone(self) -> None:
        for value in ("ALPACA", "LONGBRIDGE", "KRAKEN", "NOWHERE", "bybit trend", "master", "", None, 7):
            self.assertIsNone(selectable_venue(value), value)


class DiscoverVenueFilterTests(unittest.TestCase):
    def _service(self, result=None):
        sent: list[dict] = []

        def owner(arguments):
            sent.append(arguments)
            return result if result is not None else _discover_result()

        return CatalogService(None, discover_owner=owner), sent

    def test_a_selectable_exchange_is_not_sent_as_a_filter_and_is_reported(self) -> None:
        service, sent = self._service()
        arguments = {"locale": "en", "limit": 3, "diversity": "none",
                     "filters": {"venue": ["bybit"], "asset": ["BTC"]}}
        result = service.discover(arguments)
        self.assertEqual(sent, [{"locale": "en", "limit": 3, "diversity": "none", "filters": {"asset": ["BTC"]}}])
        self.assertEqual(result["relaxed_filters"], [
            "Not filtered by BYBIT: after install, choose any exchange that lists the strategy's market."])
        self.assertEqual(arguments["filters"], {"venue": ["bybit"], "asset": ["BTC"]})  # the request is not modified

    def test_the_filters_object_is_dropped_when_the_exchange_was_all_it_held(self) -> None:
        service, sent = self._service()
        service.discover({"locale": "zh-CN", "limit": 10, "diversity": "none", "filters": {"venue": ["BITGET", "OKX"]}})
        self.assertEqual(sent, [{"locale": "zh-CN", "limit": 10, "diversity": "none"}])

    def test_the_note_follows_the_request_language_and_keeps_the_owner_notes(self) -> None:
        service, _ = self._service(_discover_result(relaxed_filters=["risk_profile"]))
        notes = service.discover({"locale": "zh-CN", "limit": 10, "diversity": "none",
                                  "filters": {"venue": ["BYBIT", "BITGET", "BYBIT"]}})["relaxed_filters"]
        self.assertEqual(notes, ["risk_profile", "未按 BYBIT, BITGET 筛选：安装后可在策略配置页选择已上线该品种的交易所。"])

    def test_the_note_fits_the_contract_for_every_language_and_any_number_of_exchanges(self) -> None:
        every = [name for name in catalog_module.CATALOG if selectable_venue(name)]
        self.assertGreater(len(every), 10)
        for locale in ("en", "zh-CN", "zh-TW", "ko", "fr"):
            service, _ = self._service()
            notes = service.discover({"locale": locale, "limit": 10, "diversity": "none",
                                      "filters": {"venue": every}})["relaxed_filters"]
            self.assertEqual(len(notes), 1, locale)
            self.assertLessEqual(len(notes[0]), 128, locale)
            self.assertIn("BINANCE", notes[0])

    def test_a_filter_the_declared_index_can_answer_is_sent_unchanged(self) -> None:
        for venues in (["ALPACA"], ["KRAKEN"], ["UNKNOWN_VENUE"]):
            service, sent = self._service()
            arguments = {"locale": "en", "limit": 10, "diversity": "none", "filters": {"venue": venues}}
            result = service.discover(arguments)
            self.assertIs(sent[0], arguments)
            self.assertEqual(result["relaxed_filters"], [])

    def test_no_filter_and_a_full_note_list_change_nothing(self) -> None:
        service, sent = self._service()
        arguments = {"locale": "en", "limit": 10, "diversity": "none", "query": "bybit trend"}
        self.assertEqual(service.discover(arguments), _discover_result())
        self.assertIs(sent[0], arguments)
        full = _discover_result(relaxed_filters=[f"note {index}" for index in range(16)])
        service, _ = self._service(full)
        self.assertEqual(service.discover({"locale": "en", "limit": 10, "diversity": "none",
                                           "filters": {"venue": ["BYBIT"]}}), full)


class _Client:
    CATALOG_BROWSE_TIMEOUT_SECONDS = 4
    CATALOG_BROWSE_ATTEMPTS = 2

    def __init__(self) -> None:
        self.calls: list[dict] = []

    def guest_search(self, **arguments):
        self.calls.append(arguments)
        return {"strategies": [{"slug": "a", "deployable_venues": ["BINANCE", "KRAKEN"]}], "total": 1}

    search = guest_search


class BrowseAndSearchVenueTests(unittest.TestCase):
    def setUp(self) -> None:
        self.client = _Client()
        patcher = patch.object(catalog_module, "marketplace_client_catalog", self.client)
        patcher.start()
        self.addCleanup(patcher.stop)
        self.service = CatalogService(NS(authenticated=lambda: False))

    def test_browse_names_the_exchange_the_search_words_are(self) -> None:
        page = self.service.browse({"query": " Bybit ", "page": 1, "page_size": 15})
        self.assertEqual(page["query_venue"], "BYBIT")
        self.assertEqual(self.client.calls[0]["query"], " Bybit ")  # the words are still searched as typed
        self.assertEqual(page["strategies"], [{"slug": "a", "deployable_venues": ["BINANCE"]}])

    def test_browse_adds_nothing_for_other_searches(self) -> None:
        for query in ("", "trend", "bybit trend", "alpaca", "kraken"):
            self.assertNotIn("query_venue", self.service.browse({"query": query}), query)

    def test_browse_and_search_do_not_send_a_selectable_exchange_as_a_filter(self) -> None:
        self.service.browse({"venue": "BYBIT"})
        self.service.browse({"venue": "ALPACA"})
        self.service.search({"venue": "bitget", "locale": "en", "recommendable_only": False, "limit": 5})
        self.service.search({"venue": "KRAKEN", "locale": "en", "recommendable_only": False, "limit": 5})
        self.assertEqual([call["venue"] for call in self.client.calls], ["", "ALPACA", "", "KRAKEN"])


if __name__ == "__main__":
    unittest.main()
