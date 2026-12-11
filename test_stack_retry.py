from contextlib import nullcontext
from datetime import datetime, timedelta, timezone
from functools import partial
import os
from pathlib import Path
import sys
from tempfile import TemporaryDirectory
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch


import stack_retry


CAPACITY_ERROR = 'Error: 500-InternalError, Out of host capacity.'
LAUNCH_OPERATION = 'Operation Name: LaunchInstance'


def instance_create():
    return {
        'address': 'oci_core_instance.generated_oci_core_instance',
        'mode': 'managed',
        'type': 'oci_core_instance',
        'change': {
            'actions': ['create'],
            'after': {
                'display_name': 'rgss-wacrm',
                'availability_domain': 'MdhV:AP-MUMBAI-1-AD-1',
                'compartment_id': 'tenancy',
                'shape': 'VM.Standard.A1.Flex',
                'shape_config': [{'ocpus': 2, 'memory_in_gbs': 12}],
                'source_details': [{
                    'boot_volume_size_in_gbs': '150',
                    'source_id': stack_retry.IMAGE_ID,
                }],
            },
            'after_unknown': {'id': True},
        },
    }


class ValidatePlanTests(unittest.TestCase):
    def test_allows_the_intended_instance_create(self):
        self.assertIsNone(stack_retry.validate_plan({'resource_changes': [instance_create()]}))

    def test_allows_read_only_auxiliary_changes(self):
        changes = [
            {
                'address': 'data.oci_identity_availability_domains.available',
                'mode': 'data',
                'type': 'oci_identity_availability_domains',
                'change': {'actions': ['read']},
            },
            {
                'address': 'oci_core_vcn.existing',
                'mode': 'managed',
                'type': 'oci_core_vcn',
                'change': {'actions': ['no-op']},
            },
            instance_create(),
        ]
        self.assertIsNone(stack_retry.validate_plan({'resource_changes': changes}))

    def test_rejects_unrelated_mutations(self):
        for actions in (['create'], ['update'], ['delete'], ['delete', 'create']):
            with self.subTest(actions=actions):
                changes = [instance_create(), {
                    'address': 'oci_core_instance.unrelated',
                    'mode': 'managed',
                    'type': 'oci_core_instance',
                    'change': {'actions': actions},
                }]
                with self.assertRaises(stack_retry.StackStop):
                    stack_retry.validate_plan({'resource_changes': changes})

    def test_rejects_ambiguous_or_no_op_target_changes(self):
        for actions in (['no-op'], ['update'], ['create', 'delete'], ['read'], []):
            with self.subTest(actions=actions):
                create = instance_create()
                create['change']['actions'] = actions
                with self.assertRaises(stack_retry.StackStop):
                    stack_retry.validate_plan({'resource_changes': [create]})
        with self.assertRaises(stack_retry.StackStop):
            stack_retry.validate_plan({'resource_changes': [instance_create()] * 2})

    def test_rejects_other_resource_identities(self):
        for field, value in (
            ('address', 'module.other.oci_core_instance.generated_oci_core_instance'),
            ('mode', 'data'),
            ('type', 'oci_core_volume'),
        ):
            with self.subTest(field=field):
                create = instance_create()
                create[field] = value
                with self.assertRaises(stack_retry.StackStop):
                    stack_retry.validate_plan({'resource_changes': [create]})

    def test_rejects_mismatches_in_the_instance_configuration(self):
        values = (
            ('display_name', 'other-instance'),
            ('availability_domain', 'MdhV:AP-MUMBAI-1-AD-2'),
            ('shape', 'VM.Standard.E2.1.Micro'),
            ('shape_config', [{'ocpus': 3, 'memory_in_gbs': 12}]),
            ('shape_config', [{'ocpus': 2, 'memory_in_gbs': 24}]),
            ('source_details', [{'boot_volume_size_in_gbs': '149', 'source_id': stack_retry.IMAGE_ID}]),
            ('source_details', [{'boot_volume_size_in_gbs': '150', 'source_id': 'wrong-image'}]),
        )
        for field, value in values:
            with self.subTest(field=field, value=value):
                create = instance_create()
                create['change']['after'][field] = value
                with self.assertRaises(stack_retry.StackStop):
                    stack_retry.validate_plan({'resource_changes': [create]})

    def test_rejects_unknown_critical_values(self):
        unknown_fields = (
            {'display_name': True},
            {'shape_config': [{'memory_in_gbs': True}]},
            {'source_details': [{'source_id': True}]},
        )
        for after_unknown in unknown_fields:
            with self.subTest(after_unknown=after_unknown):
                create = instance_create()
                create['change']['after_unknown'] = after_unknown
                with self.assertRaises(stack_retry.StackStop):
                    stack_retry.validate_plan({'resource_changes': [create]})

    def test_rejects_explicitly_incomplete_and_errored_plans(self):
        for flags in ({'complete': False}, {'errored': True}):
            with self.subTest(flags=flags):
                with self.assertRaises(stack_retry.StackStop):
                    stack_retry.validate_plan({'resource_changes': [instance_create()], **flags})

    def test_rejects_missing_or_malformed_resource_changes(self):
        plans = ({}, {'resource_changes': []}, {'resource_changes': None}, {'resource_changes': [None]})
        for plan in plans:
            with self.subTest(plan=plan):
                with self.assertRaises(stack_retry.StackStop):
                    stack_retry.validate_plan(plan)


class CapacityFailureTests(unittest.TestCase):
    def test_requires_the_oci_capacity_error_from_launch_instance(self):
        self.assertTrue(stack_retry.is_capacity_failure(iter([
            f'╷\n│ {CAPACITY_ERROR}\n│ {LAUNCH_OPERATION}\n╵',
        ])))

    def test_rejects_unrelated_or_mixed_errors(self):
        examples = (
            [CAPACITY_ERROR],
            [CAPACITY_ERROR, 'Operation Name: CreateVolume'],
            [CAPACITY_ERROR, LAUNCH_OPERATION, 'Operation Name: CreateVolume'],
            ['Error: 429-TooManyRequests, Request throttled.', LAUNCH_OPERATION],
            ['Error: 400-QuotaExceeded, Limit exceeded.', LAUNCH_OPERATION],
            ['Error: 500-InternalError, Out of host capacity elsewhere.', LAUNCH_OPERATION],
            [CAPACITY_ERROR, LAUNCH_OPERATION, 'Error: Permission denied.'],
            ['Error: Permission denied.', CAPACITY_ERROR, LAUNCH_OPERATION],
        )
        for messages in examples:
            with self.subTest(messages=messages):
                self.assertFalse(stack_retry.is_capacity_failure(messages))


class StackRetryRunTests(unittest.TestCase):
    def setUp(self):
        self.failed_apply = SimpleNamespace(
            id='failed-apply', operation='APPLY', lifecycle_state='FAILED',
            time_finished=datetime.now(timezone.utc) - timedelta(hours=1),
        )
        self.plan = SimpleNamespace(id='new-plan', operation='PLAN', lifecycle_state='SUCCEEDED')
        apply = SimpleNamespace(id='new-apply', operation='APPLY', lifecycle_state='SUCCEEDED')
        manager = Mock(spec=[
            'get_stack', 'list_jobs', 'get_job_logs', 'get_job_tf_plan',
            'create_job', 'list_stack_associated_resources',
        ])
        manager.get_stack.return_value = SimpleNamespace(data=SimpleNamespace(
            display_name='rgss-wacrm-stack', compartment_id='tenancy', lifecycle_state='ACTIVE',
        ))
        manager.list_jobs.side_effect = [[self.failed_apply], [self.plan, self.failed_apply]]
        manager.get_job_logs.return_value = [SimpleNamespace(
            level='ERROR', message=f'{CAPACITY_ERROR}\n{LAUNCH_OPERATION}',
        )]
        manager.create_job.side_effect = [SimpleNamespace(data=self.plan), SimpleNamespace(data=apply)]
        manager.get_job_tf_plan.return_value = SimpleNamespace(data={'resource_changes': [instance_create()]})
        manager.list_stack_associated_resources.return_value = [SimpleNamespace(
            resource_address='oci_core_instance.generated_oci_core_instance', resource_id='instance',
        )]
        compute = Mock(spec=['list_instances', 'get_instance', 'list_vnic_attachments'])
        compute.list_instances.return_value = []
        compute.get_instance.return_value = SimpleNamespace(data=SimpleNamespace(
            id='instance', compartment_id='tenancy',
            display_name='rgss-wacrm', availability_domain='MdhV:AP-MUMBAI-1-AD-1',
            shape='VM.Standard.A1.Flex', shape_config=SimpleNamespace(ocpus=2, memory_in_gbs=12),
            lifecycle_state='RUNNING',
        ))
        network = Mock(spec=['get_vnic'])
        identity = Mock(spec=['list_region_subscriptions'])
        identity.list_region_subscriptions.return_value = SimpleNamespace(data=[
            SimpleNamespace(region_name='ap-mumbai-1', is_home_region=True),
        ])
        models = SimpleNamespace(
            CreateJobDetails=SimpleNamespace,
            CreatePlanJobOperationDetails=partial(SimpleNamespace, operation='PLAN'),
            CreateApplyJobOperationDetails=partial(SimpleNamespace, operation='APPLY'),
        )
        oci = SimpleNamespace(
            config=SimpleNamespace(from_file=lambda *, profile_name: {'tenancy': 'tenancy'}),
            resource_manager=SimpleNamespace(ResourceManagerClient=lambda _: manager, models=models),
            core=SimpleNamespace(ComputeClient=lambda _: compute, VirtualNetworkClient=lambda _: network),
            identity=SimpleNamespace(IdentityClient=lambda _: identity),
            pagination=SimpleNamespace(list_call_get_all_results_generator=self.paginate),
        )
        self.manager = manager
        self.compute = compute
        self.network = network
        self.oci = oci
        env = patch.dict(os.environ, WACRM_STACK_COMPARTMENT='')
        env.start()
        self.addCleanup(env.stop)
        self.runner = stack_retry.StackRetry(oci, 'DEFAULT')
        for patcher in (patch.object(stack_retry, 'say'), patch.object(stack_retry, 'time')):
            patcher.start()
            self.addCleanup(patcher.stop)

    @staticmethod
    def paginate(operation, mode, *args, **kwargs):
        return iter(operation(*args, **kwargs))

    def submitted_operations(self):
        return [call.args[0].job_operation_details for call in self.manager.create_job.call_args_list]

    def test_stack_in_configured_child_compartment_provisions_only_in_root(self):
        self.manager.get_stack.return_value.data.compartment_id = 'stack-compartment'
        with patch.dict(os.environ, WACRM_STACK_COMPARTMENT='stack-compartment'):
            runner = stack_retry.StackRetry(self.oci, 'DEFAULT')
            runner.run()

        self.assertEqual([op.operation for op in self.submitted_operations()], ['PLAN', 'APPLY'])
        for call in self.compute.list_instances.call_args_list:
            self.assertEqual(call.args, ('tenancy',))
        self.compute.get_instance.assert_called_once_with('instance')

    def test_rejects_a_stack_outside_its_configured_compartment(self):
        with patch.dict(os.environ, WACRM_STACK_COMPARTMENT='stack-compartment'):
            with self.assertRaisesRegex(stack_retry.StackStop, 'configured compartment'):
                stack_retry.StackRetry(self.oci, 'DEFAULT')
        self.manager.create_job.assert_not_called()

    def test_rejects_an_associated_vm_outside_the_root_compartment(self):
        self.compute.get_instance.return_value.data.compartment_id = 'stack-compartment'
        with self.assertRaisesRegex(stack_retry.StackStop, 'root compartment'):
            self.runner.verified_instance(wait=False)

    def test_applies_the_validated_plan_and_verifies_the_running_vm(self):
        self.runner.run()

        self.manager.get_job_logs.assert_called_once()
        self.assertEqual(self.manager.get_job_logs.call_args.args, ('failed-apply',))
        self.manager.get_job_tf_plan.assert_called_once_with('new-plan', tf_plan_format='JSON')
        plan, apply = self.submitted_operations()
        self.assertEqual(plan.operation, 'PLAN')
        self.assertEqual(apply.operation, 'APPLY')
        self.assertEqual(apply.execution_plan_strategy, 'FROM_PLAN_JOB_ID')
        self.assertEqual(apply.execution_plan_job_id, 'new-plan')
        self.compute.get_instance.assert_called_once_with('instance')

    def test_does_not_apply_a_superseded_plan(self):
        superseding_job = SimpleNamespace(id='other-job', operation='DESTROY', lifecycle_state='SUCCEEDED')
        changed_history = [superseding_job, self.plan, self.failed_apply]
        self.manager.list_jobs.side_effect = [[self.failed_apply], changed_history, changed_history]

        with self.assertRaises(stack_retry.StackStop):
            self.runner.run()

        self.assertEqual([job.operation for job in self.submitted_operations()], ['PLAN'])

    def test_notification_uses_public_ip_of_verified_instances_primary_vnic(self):
        self.compute.list_vnic_attachments.return_value = [
            SimpleNamespace(lifecycle_state='DETACHED', vnic_id='detached'),
            SimpleNamespace(lifecycle_state='ATTACHED', vnic_id='secondary'),
            SimpleNamespace(lifecycle_state='ATTACHED', vnic_id='primary'),
        ]
        self.network.get_vnic.side_effect = [
            SimpleNamespace(data=SimpleNamespace(is_primary=False, lifecycle_state='AVAILABLE')),
            SimpleNamespace(data=SimpleNamespace(is_primary=True, lifecycle_state='AVAILABLE', public_ip='192.0.2.2')),
        ]
        instance = self.runner.verified_instance(wait=False)
        self.assertEqual(self.runner.public_ip(instance), '192.0.2.2')
        self.compute.list_vnic_attachments.assert_called_once_with('tenancy', instance_id='instance')

    def test_does_not_apply_a_plan_for_another_compartment(self):
        create = instance_create()
        create['change']['after']['compartment_id'] = 'other-compartment'
        self.manager.get_job_tf_plan.return_value = SimpleNamespace(data={'resource_changes': [create]})

        with self.assertRaises(stack_retry.StackStop):
            self.runner.run()

        self.assertEqual([job.operation for job in self.submitted_operations()], ['PLAN'])


class StackRunCommandTests(unittest.TestCase):
    def test_rate_limit_rechecks_the_stack_with_the_same_profile(self):
        class ServiceError(Exception):
            status = 429
            code = 'TooManyRequests'
            request_id = 'test-request'
            operation_name = 'create_job'

        exceptions = SimpleNamespace(
            ServiceError=ServiceError, ConfigFileNotFound=FileNotFoundError,
            ProfileNotFound=KeyError, InvalidConfig=ValueError, RequestException=OSError,
        )
        oci = SimpleNamespace(exceptions=exceptions)
        throttled_runner = Mock()
        throttled_runner.run.side_effect = ServiceError()
        recovered_runner = Mock()
        with (patch.dict(sys.modules, {'oci': oci}),
              patch.object(stack_retry, 'StackRetry', side_effect=[throttled_runner, recovered_runner]) as new_runner,
              patch.object(stack_retry, 'runner_lock', return_value=nullcontext()) as lock,
              patch.object(stack_retry, 'time') as clock,
              patch.object(stack_retry, 'say')):
            status = stack_retry.main('stack-run', ['--profile', 'WACRM'])

        self.assertEqual(status, 0)
        clock.sleep.assert_called_once_with(stack_retry.RETRY_SECONDS)
        lock.assert_called_once_with()
        self.assertEqual([call.args for call in new_runner.call_args_list], [(oci, 'WACRM', None)] * 2)
        recovered_runner.run.assert_called_once_with()

    def test_stack_run_appends_output_to_the_requested_log(self):
        class ServiceError(Exception):
            pass

        oci = SimpleNamespace(exceptions=SimpleNamespace(
            ServiceError=ServiceError, ConfigFileNotFound=FileNotFoundError,
            ProfileNotFound=KeyError, InvalidConfig=ValueError, RequestException=OSError,
        ))
        with TemporaryDirectory() as directory:
            log_path = Path(directory) / 'wacrm runner.log'
            log_path.write_text('Previous run\n', encoding='utf-8')
            with (patch.dict(sys.modules, {'oci': oci}),
                  patch.object(stack_retry, 'run_with_backoff') as run):
                run.side_effect = lambda *_: stack_retry.say('Connection recovered')
                status = stack_retry.main('stack-run', ['--profile', 'WACRM', '--log-file', str(log_path)])

            output = log_path.read_text(encoding='utf-8')

        self.assertEqual(status, 0)
        run.assert_called_once_with(oci, 'WACRM', None)
        self.assertTrue(output.startswith('Previous run\n'))
        self.assertIn('Connection recovered\n', output)


class StackBackoffTests(unittest.TestCase):
    class ServiceError(Exception):
        def __init__(self, status):
            super().__init__(status)
            self.status = status
            self.code = 'TestServiceError'
            self.request_id = 'test-request'
            self.operation_name = 'list_jobs'

    class RequestException(Exception):
        pass

    class ConnectTimeout(Exception):
        pass

    def setUp(self):
        self.oci = SimpleNamespace(exceptions=SimpleNamespace(
            ServiceError=self.ServiceError,
            RequestException=self.RequestException,
            ConnectTimeout=self.ConnectTimeout,
        ))

    def test_reconnects_after_transient_errors(self):
        errors = [self.RequestException('connection lost'), self.ConnectTimeout('connection timed out')]
        errors.extend(self.ServiceError(status) for status in (500, 502, 503, 504))
        for error in errors:
            with self.subTest(error=error):
                failed_runner = Mock()
                failed_runner.run.side_effect = error
                recovered_runner = Mock()
                with (patch.object(stack_retry, 'StackRetry', side_effect=[failed_runner, recovered_runner]) as new_runner,
                      patch.object(stack_retry, 'runner_lock', return_value=nullcontext()) as lock,
                      patch.object(stack_retry, 'time') as clock,
                      patch.object(stack_retry, 'say')):
                    stack_retry.run_with_backoff(self.oci, 'WACRM', 'test-config')

                lock.assert_called_once_with()
                clock.sleep.assert_called_once_with(stack_retry.RETRY_SECONDS)
                self.assertEqual([call.args for call in new_runner.call_args_list], [
                    (self.oci, 'WACRM', 'test-config'),
                    (self.oci, 'WACRM', 'test-config'),
                ])
                recovered_runner.run.assert_called_once_with()

    def test_propagates_authentication_failure_without_retrying(self):
        error = self.ServiceError(401)
        with (patch.object(stack_retry, 'StackRetry', side_effect=error) as new_runner,
              patch.object(stack_retry, 'runner_lock', return_value=nullcontext()),
              patch.object(stack_retry, 'time') as clock,
              patch.object(stack_retry, 'say')):
            with self.assertRaises(self.ServiceError) as caught:
                stack_retry.run_with_backoff(self.oci, 'WACRM', None)

        self.assertIs(caught.exception, error)
        new_runner.assert_called_once_with(self.oci, 'WACRM', None)
        clock.sleep.assert_not_called()


if __name__ == '__main__':
    unittest.main()
