"""A2A wire projection tests (no external services)."""
import unittest

from atlas.routes.a2a_protocol import project_task


def record(**overrides):
    return {
        "run_id": "run-1",
        "conversation_id": "context-1",
        "status": "running",
        "updated_at": 0,
        "result_status": "pending",
        **overrides,
    }


class TestTaskProjection(unittest.TestCase):
    def test_lifecycle(self):
        for local, wire in (
            ("queued", "SUBMITTED"),
            ("running", "WORKING"),
            ("waiting_for_input", "INPUT_REQUIRED"),
            ("completed", "COMPLETED"),
            ("failed", "FAILED"),
            ("cancelled", "CANCELED"),
        ):
            with self.subTest(local=local):
                task = project_task(record(status=local))
                self.assertEqual(task["status"]["state"], f"TASK_STATE_{wire}")
                self.assertEqual(task["id"], "run-1")
                self.assertEqual(task["contextId"], "context-1")
                self.assertEqual(task["status"]["timestamp"], "1970-01-01T00:00:00Z")

    def test_completed_artifact_is_stable(self):
        run = record(status="completed", result_status="available", result="Hello")
        first = project_task(run)
        self.assertEqual(first, project_task(run))
        self.assertEqual(first["artifacts"][0]["parts"], [{"text": "Hello"}])

    def test_partial_or_nonfinal_results_are_not_artifacts(self):
        for status, result_status in (
            ("running", "available"),
            ("failed", "available"),
            ("completed", "unavailable"),
        ):
            with self.subTest(status=status, result_status=result_status):
                self.assertNotIn("artifacts", project_task(record(
                    status=status, result_status=result_status, result="partial"
                )))

    def test_truncated_result_is_an_artifact_marked_truncated(self):
        task = project_task(record(
            status="completed", result_status="available_truncated", result="partial"))
        self.assertEqual(task["artifacts"][0]["parts"], [{"text": "partial"}])
        self.assertEqual(task["artifacts"][0]["metadata"], {"truncated": True})

    def test_status_only_projection(self):
        run = record(status="completed", result_status="available", result="Hello")
        self.assertNotIn("artifacts", project_task(run, include_result=False))
        self.assertEqual(project_task(run, context_id="alias")["contextId"], "alias")

    def test_unfinished_and_failed_tasks_carry_a_generic_status_message(self):
        for local in ("running", "failed", "waiting_for_input"):
            with self.subTest(local=local):
                message = project_task(record(status=local, error="secret detail"))["status"]["message"]
                self.assertEqual(message["role"], "ROLE_AGENT")
                self.assertNotIn("secret", message["parts"][0]["text"])
        self.assertNotIn("message", project_task(record(status="running"), include_result=False)["status"])
        done = record(status="completed", result_status="available", result="x")
        self.assertNotIn("message", project_task(done)["status"])

    def test_internal_metadata_not_exposed(self):
        task = project_task(record(
            user="private@example.invalid", error="internal detail",
            tools=["internal"], data_sources=["private"], compliance_level="private",
        ))
        self.assertEqual(set(task), {"id", "contextId", "status"})

    def test_unknown_state_fails_closed(self):
        with self.assertRaises(ValueError):
            project_task(record(status="expired"))

    def test_missing_identity_fails_closed(self):
        with self.assertRaises(ValueError):
            project_task(record(run_id=""))
        with self.assertRaises(ValueError):
            project_task(record(conversation_id=""))


class TestMessageParsing(unittest.TestCase):
    def test_plain_text(self):
        from atlas.routes.a2a_protocol import parse_new_message

        self.assertEqual(parse_new_message({"message": {
            "role": "ROLE_USER", "messageId": "m1",
            "parts": [{"text": "Hello"}, {"text": "World"}],
        }}), ("m1", "Hello\nWorld"))

    def test_non_text_and_continuation_refused(self):
        from atlas.routes.a2a_protocol import parse_new_message

        base = {"role": "ROLE_USER", "messageId": "m1", "parts": [{"text": "Hello"}]}
        for extra in (
            {"parts": [{"url": "https://example.invalid/file"}]},
            {"taskId": "old"},
            {"contextId": "old"},
            {"role": "ROLE_AGENT"},
            {"messageId": ""},
            {"parts": [{"text": "x" * 16001}]},
        ):
            with self.subTest(extra=list(extra)):
                with self.assertRaises(ValueError):
                    parse_new_message({"message": {**base, **extra}})

    def test_configuration_not_accepted(self):
        from atlas.routes.a2a_protocol import parse_new_message

        with self.assertRaises(ValueError):
            parse_new_message({"configuration": {"taskPushNotificationConfig": {}}})
