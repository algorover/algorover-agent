"""Offline regression for the cancel-visibility smoke; connects to no account and creates or sends no orders."""

import asyncio
from types import SimpleNamespace
import unittest
from unittest.mock import AsyncMock, patch

import venue_smoke
from nautilus_trader.model.identifiers import ClientId, ClientOrderId, InstrumentId


class VisibilityLookupTests(unittest.IsolatedAsyncioTestCase):
    async def lookup(self, reports, *, window=30.0, phase="canceled", hanging=False):
        now = [0.0]
        sleeps = []
        timeouts = []
        known_calls = []
        unknown_calls = []
        cancelled = []
        known = ClientOrderId("known-probe")
        responses = list(reports)

        async def query(command):
            if command.client_order_id != known:
                unknown_calls.append(command)
                return None
            known_calls.append(command)
            if hanging:
                try:
                    await asyncio.Event().wait()
                finally:
                    cancelled.append(True)
            return responses.pop(0) if responses else None

        async def sleep(seconds):
            sleeps.append(seconds)
            now[0] += seconds

        async def bounded(request, timeout):
            timeouts.append(timeout)
            return await asyncio.wait_for(request, timeout)

        client = SimpleNamespace(generate_order_status_report=AsyncMock(side_effect=query),
                                 generate_order_status_reports=AsyncMock(return_value=[]))
        probe = SimpleNamespace(
            instrument_id=InstrumentId.from_str("BTC-PERP.LIGHTER"),
            order=SimpleNamespace(client_order_id=known), results={"steps": {}},
            clock=SimpleNamespace(timestamp_ns=lambda: 1),
            node=SimpleNamespace(kernel=SimpleNamespace(exec_engine=SimpleNamespace(_clients={ClientId("LIGHTER"): client}))),
        )
        # Replace only the script's clock, not asyncio's monotonic clock, or native coroutine timeouts would be hidden.
        with patch.object(venue_smoke, "time", SimpleNamespace(monotonic=lambda: now[0])), \
                patch.object(venue_smoke, "asyncio", SimpleNamespace(sleep=sleep, wait_for=bounded)), \
                patch("algorover.venues.capabilities.capabilities", return_value=SimpleNamespace(visibility_delay_seconds=window)), \
                patch("builtins.print"):
            await venue_smoke.Probe._lookup(probe, phase)
        self.assertEqual(len(unknown_calls), 1)
        client.generate_order_status_reports.assert_awaited_once()
        evidence = probe.results["evidence"][f"lookup_{phase}"]
        self.assertEqual(evidence["known_attempts"], len(known_calls))
        return probe.results, evidence, sleeps, timeouts, cancelled

    async def test_immediately_visible_order_is_queried_once(self):
        result, evidence, sleeps, timeouts, _ = await self.lookup([object()])
        self.assertTrue(result["steps"]["lookup_after_cancel"]["passed"])
        self.assertEqual(evidence["known_attempts"], 1)
        self.assertEqual(evidence["known_visible_after_seconds"], 0.0)
        self.assertEqual(sleeps, [])
        self.assertEqual(timeouts, [30.0])

    async def test_delayed_history_retries_only_known_id_with_remaining_budget(self):
        result, evidence, sleeps, timeouts, _ = await self.lookup([None, None, object()])
        self.assertTrue(result["steps"]["lookup_after_cancel"]["passed"])
        self.assertEqual(evidence["known_attempts"], 3)
        self.assertEqual(evidence["known_visible_after_seconds"], 4.0)
        self.assertEqual(sleeps, [2.0, 2.0])
        self.assertEqual(timeouts, [30.0, 28.0, 26.0])

    async def test_expired_visibility_window_remains_a_failure(self):
        result, evidence, sleeps, timeouts, _ = await self.lookup([None], window=5.0)
        self.assertFalse(result["steps"]["lookup_after_cancel"]["passed"])
        self.assertEqual(evidence["known_attempts"], 3)
        self.assertEqual(evidence["known_elapsed_seconds"], 5.0)
        self.assertIsNone(evidence["known_visible_after_seconds"])
        self.assertEqual(sleeps, [2.0, 2.0, 1.0])
        self.assertEqual(timeouts, [5.0, 3.0, 1.0])

    async def test_native_query_is_cancelled_when_remaining_budget_expires(self):
        result, evidence, _, timeouts, cancelled = await self.lookup([], window=0.02, hanging=True)
        self.assertFalse(result["steps"]["lookup_after_cancel"]["passed"])
        self.assertEqual(evidence["known"], "error:TimeoutError")
        self.assertEqual(timeouts, [0.02])
        self.assertEqual(cancelled, [True])

    async def test_open_order_lookup_does_not_use_history_retry_window(self):
        result, evidence, sleeps, timeouts, _ = await self.lookup([None, object()], phase="open")
        self.assertFalse(result["steps"]["lookup"]["passed"])
        self.assertEqual(evidence["known_attempts"], 1)
        self.assertEqual(sleeps, [])
        self.assertEqual(timeouts, [])


if __name__ == "__main__":
    unittest.main()
