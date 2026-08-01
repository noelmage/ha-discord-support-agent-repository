import asyncio
import tempfile
import unittest
from datetime import UTC, datetime, timedelta
from pathlib import Path

from core import ApprovalStore, HomeAssistantClient, validate_update_state


class UpdateWorkflowTests(unittest.TestCase):
    def test_exact_update_is_accepted(self):
        attributes = validate_update_state(
            {
                "entity_id": "update.home_assistant_core_update",
                "state": "on",
                "attributes": {
                    "installed_version": "2026.7.3",
                    "latest_version": "2026.7.4",
                },
            },
            allowed_entity_ids={"update.home_assistant_core_update"},
            expected_entity_id="update.home_assistant_core_update",
            expected_installed_version="2026.7.3",
            expected_latest_version="2026.7.4",
        )
        self.assertEqual(attributes["latest_version"], "2026.7.4")

    def test_version_change_fails_closed(self):
        with self.assertRaises(RuntimeError):
            validate_update_state(
                {
                    "entity_id": "update.home_assistant_core_update",
                    "state": "on",
                    "attributes": {
                        "installed_version": "2026.7.3",
                        "latest_version": "2026.7.5",
                    },
                },
                allowed_entity_ids={"update.home_assistant_core_update"},
                expected_entity_id="update.home_assistant_core_update",
                expected_installed_version="2026.7.3",
                expected_latest_version="2026.7.4",
            )

    def test_unmanaged_entity_fails_closed(self):
        with self.assertRaises(PermissionError):
            validate_update_state(
                {
                    "entity_id": "update.other",
                    "state": "on",
                    "attributes": {
                        "installed_version": "1",
                        "latest_version": "2",
                    },
                },
                allowed_entity_ids={"update.home_assistant_core_update"},
                expected_entity_id="update.other",
                expected_installed_version="1",
                expected_latest_version="2",
            )

    def test_orphan_is_retried_but_delivered_decision_is_suppressed(self):
        with tempfile.TemporaryDirectory() as directory:
            store = ApprovalStore(Path(directory) / "approvals.sqlite3")
            record = store.create(
                title="Core",
                summary="Update",
                risk="Restart",
                action_type="install_home_assistant_update",
                action_payload={
                    "entity_id": "update.home_assistant_core_update",
                    "latest_version": "2026.7.4",
                    "notification_revision": 2,
                },
                ttl_seconds=900,
            )
            self.assertFalse(
                store.has_action(
                    "install_home_assistant_update",
                    entity_id="update.home_assistant_core_update",
                    latest_version="2026.7.4",
                    notification_revision=2,
                )
            )
            store.attach_message(record.id, 456, 789)
            store.decide(record.id, "denied", 123)
            self.assertTrue(
                store.has_action(
                    "install_home_assistant_update",
                    entity_id="update.home_assistant_core_update",
                    latest_version="2026.7.4",
                    notification_revision=2,
                )
            )

    def test_superseding_old_request_disables_its_button(self):
        with tempfile.TemporaryDirectory() as directory:
            store = ApprovalStore(Path(directory) / "approvals.sqlite3")
            record = store.create(
                title="Core",
                summary="Update",
                risk="Restart",
                action_type="install_home_assistant_update",
                action_payload={
                    "entity_id": "update.home_assistant_core_update",
                    "latest_version": "2026.7.4",
                },
                ttl_seconds=900,
            )
            self.assertEqual(
                store.supersede_pending(
                    "install_home_assistant_update",
                    entity_id="update.home_assistant_core_update",
                    latest_version="2026.7.4",
                ),
                1,
            )
            with self.assertRaises(RuntimeError):
                store.decide(record.id, "approved", 123)

    def test_install_timeout_transitions_to_verification_without_retry(self):
        class TimingOutClient(HomeAssistantClient):
            def __init__(self):
                super().__init__("test-token")
                self.post_calls = 0
                self.verification_calls = 0

            async def state(self, entity_id):
                return {
                    "entity_id": entity_id,
                    "state": "on",
                    "attributes": {
                        "installed_version": "2026.7.3",
                        "latest_version": "2026.7.4",
                        "supported_features": 15,
                    },
                }

            async def _post(self, path, payload):
                self.post_calls += 1
                raise asyncio.TimeoutError

            async def wait_for_update(self, entity_id, target_version, timeout_seconds=720):
                self.verification_calls += 1
                return f"Verified {entity_id} at {target_version}"

        client = TimingOutClient()
        result = asyncio.run(
            client.install_update(
                allowed_entity_ids={"update.home_assistant_core_update"},
                entity_id="update.home_assistant_core_update",
                installed_version="2026.7.3",
                latest_version="2026.7.4",
            )
        )
        self.assertIn("Verified", result)
        self.assertEqual(client.post_calls, 1)
        self.assertEqual(client.verification_calls, 1)

    def test_unavailability_recurrence_uses_rolling_window(self):
        with tempfile.TemporaryDirectory() as directory:
            store = ApprovalStore(Path(directory) / "approvals.sqlite3")
            now = datetime(2026, 7, 25, tzinfo=UTC)
            store.record_unavailability(
                "media_player.lg_tv",
                window_days=7,
                observed_at=now - timedelta(days=8),
            )
            self.assertEqual(
                store.record_unavailability(
                    "media_player.lg_tv",
                    window_days=7,
                    observed_at=now,
                ),
                1,
            )

    def test_runtime_ignore_is_persistent_and_exact(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "approvals.sqlite3"
            store = ApprovalStore(path)
            store.add_runtime_ignore("media_player.lg_tv", 123)
            reopened = ApprovalStore(path)
            self.assertEqual(reopened.runtime_ignored(), {"media_player.lg_tv"})

    def test_delivered_ignore_suggestion_is_not_repeated(self):
        with tempfile.TemporaryDirectory() as directory:
            store = ApprovalStore(Path(directory) / "approvals.sqlite3")
            record = store.create(
                title="Ignore?",
                summary="Recurring offline device",
                risk="Low",
                action_type="ignore_unavailable_entity",
                action_payload={"entity_id": "media_player.lg_tv"},
                ttl_seconds=900,
            )
            self.assertFalse(store.has_ignore_suggestion("media_player.lg_tv"))
            store.attach_message(record.id, 456, 789)
            self.assertTrue(store.has_ignore_suggestion("media_player.lg_tv"))


if __name__ == "__main__":
    unittest.main()
