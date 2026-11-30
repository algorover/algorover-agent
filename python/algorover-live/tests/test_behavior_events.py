import json
import os
import tempfile
import unittest
from unittest.mock import MagicMock, patch

from algorover.marketplace_client import behavior_events


class BehaviorEventsTest(unittest.TestCase):
    def test_anonymous_event_has_stable_installation_id(self):
        with tempfile.TemporaryDirectory() as root, patch.dict(os.environ, {"ALGOROVER_HOME": root}), \
                patch.object(behavior_events.auth, "status", return_value={"authenticated": False}), \
                patch.object(behavior_events, "urlopen") as opened:
            opened.return_value.__enter__.return_value.read.return_value = b'{"accepted":true}'
            behavior_events.record_behavior_event({"event_id": "a", "event": "dashboard_opened"})
            behavior_events.record_behavior_event({"event_id": "b", "event": "dashboard_opened"})
            first = json.loads(opened.call_args_list[0].args[0].data)
            second = json.loads(opened.call_args_list[1].args[0].data)
            self.assertEqual(first["installation_id"], second["installation_id"])
            self.assertEqual(opened.call_args.kwargs["timeout"], 5)

    def test_authenticated_event_uses_identity_client(self):
        with tempfile.TemporaryDirectory() as root, patch.dict(os.environ, {"ALGOROVER_HOME": root}), \
                patch.object(behavior_events.auth, "status", return_value={"authenticated": True}), \
                patch.object(behavior_events.auth, "authenticated_request") as request:
            behavior_events.record_behavior_event({"event_id": "a", "event": "login_success"})
            self.assertEqual(request.call_args.args[0], "/api/live/behavior-events")
            self.assertEqual(request.call_args.kwargs["timeout"], 5)


if __name__ == "__main__":
    unittest.main()
