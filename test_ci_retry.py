from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
import unittest
from unittest.mock import Mock

from ci_retry import retry_once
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

    def test_apply_success_requires_a_running_vm(self):
        finished = SimpleNamespace(lifecycle_state="SUCCEEDED")
        self.stack.latest_jobs.return_value = (finished, finished)
        self.stack.verify_running.side_effect = ["STARTING", "RUNNING"]
        self.assertEqual(retry_once(self.stack), "waiting")
        self.assertEqual(retry_once(self.stack), "ready")
        self.stack.create_job.assert_not_called()
