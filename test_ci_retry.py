from datetime import datetime, timedelta, timezone
import json
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, call, patch

from ci_retry import RETRY_WINDOW_SECONDS, retry_once, retry_window
from stack_retry import StackStop


class BoundedRetryTests(unittest.TestCase):
    def setUp(self):
        self.failed = SimpleNamespace(
            id="previous-apply", operation="APPLY", lifecycle_state="FAILED",
            time_finished=datetime.now(timezone.utc) - timedelta(hours=1),
        )
        self.plan = SimpleNamespace(id="new-plan", operation="PLAN", lifecycle_state="SUCCEEDED")
        self.stack = Mock()
        self.stack.named_instances.return_value = []

    def test_reuses_only_a_verified_plan(self):
        self.stack.latest_jobs.side_effect = [(self.plan, self.failed)] * 2
        self.assertEqual(retry_once(self.stack), "submitted")
        self.stack.verify_plan_job.assert_called_once_with(self.plan)
        self.stack.create_job.assert_called_once_with(self.plan)

    def test_no_apply_when_the_reviewed_plan_is_superseded(self):
        changed = SimpleNamespace(id="another-job")
        self.stack.latest_jobs.side_effect = [(self.plan, self.failed), (changed, self.failed)]
        self.assertEqual(retry_once(self.stack), "waiting")
        self.stack.create_job.assert_not_called()

    def test_capacity_failure_must_be_confirmed(self):
        self.stack.latest_jobs.return_value = (self.failed, self.failed)
        self.stack.retry_context.side_effect = StackStop("Unrelated error")
        with self.assertRaises(StackStop):
            retry_once(self.stack)
        self.stack.create_job.assert_not_called()

    def test_active_apply_is_left_to_finish(self):
        active = SimpleNamespace(id="active-apply", operation="APPLY", lifecycle_state="IN_PROGRESS")
        self.stack.latest_jobs.return_value = (active, active)
        self.assertEqual(retry_once(self.stack), "waiting")
        self.stack.create_job.assert_not_called()

    def test_recent_host_capacity_failure_waits_at_least_one_minute(self):
        self.failed.time_finished = datetime.now(timezone.utc) - timedelta(seconds=30)
        self.stack.latest_jobs.return_value = (self.failed, self.failed)
        self.assertEqual(retry_once(self.stack), "waiting")
        self.stack.create_job.assert_not_called()

    def test_apply_success_requires_a_running_vm(self):
        finished = SimpleNamespace(lifecycle_state="SUCCEEDED")
        self.stack.latest_jobs.return_value = (finished, finished)
        self.stack.verified_instance.side_effect = [
            SimpleNamespace(lifecycle_state="STARTING"),
            SimpleNamespace(lifecycle_state="RUNNING", id="verified-instance"),
        ]
        self.stack.public_ip.return_value = "192.0.2.2"
        with TemporaryDirectory() as directory:
            ready = Path(directory) / "wacrm-ready.json"
            self.assertEqual(retry_once(self.stack, ready), "waiting")
            self.assertFalse(ready.exists())
            self.assertEqual(retry_once(self.stack, ready), "ready")
            self.assertEqual(json.loads(ready.read_text(encoding="utf-8")), {
                "instance_id": "verified-instance", "public_ip": "192.0.2.2",
            })
        self.stack.create_job.assert_not_called()


class RetryWindowTests(unittest.TestCase):
    class ServiceError(Exception):
        code = "TooManyRequests"
        status = 429
        operation_name = "create_job"
        request_id = "example-request"

    def setUp(self):
        self.oci = SimpleNamespace(exceptions=SimpleNamespace(
            ServiceError=self.ServiceError, RequestException=OSError, ConnectTimeout=TimeoutError,
        ))

    @patch("ci_retry.StackRetry")
    @patch("ci_retry.retry_once")
    @patch("ci_retry.time.sleep")
    @patch("ci_retry.time.monotonic", side_effect=[0, 1, 61, 62, 242])
    def test_normal_and_throttle_delays_and_stops_when_ready(self, monotonic, sleep, attempt, stack):
        attempt.side_effect = ["waiting", self.ServiceError(), "ready"]

        self.assertEqual(retry_window(self.oci, "config", None, RETRY_WINDOW_SECONDS), "ready")
        self.assertEqual(sleep.call_args_list, [call(60), call(180)])
        self.assertEqual(attempt.call_count, 3)
        stack.assert_called_once()

    @patch("ci_retry.StackRetry")
    @patch("ci_retry.retry_once", side_effect=ServiceError)
    @patch("ci_retry.time.sleep")
    @patch("ci_retry.time.monotonic", side_effect=[0, 1400])
    def test_window_stops_when_throttle_wait_would_cross_deadline(self, monotonic, sleep, attempt, stack):
        self.assertEqual(retry_window(self.oci, "config", None, RETRY_WINDOW_SECONDS), "waiting")
        attempt.assert_called_once()
        sleep.assert_not_called()
