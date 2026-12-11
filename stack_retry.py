"""Retry OCI Resource Manager Apply jobs for the existing WACRM stack."""

import argparse
from contextlib import contextmanager, redirect_stderr, redirect_stdout
from datetime import datetime, timezone
import hashlib
import json
import os
from pathlib import Path
import re
import time
from uuid import uuid4


REGION = "ap-mumbai-1"
STACK_NAME = "rgss-wacrm-stack"
STACK_ID = "ocid1.ormstack.oc1.ap-mumbai-1.amaaaaaale4qr4aaudgqz6efoz4v6s2e53wis3epnzeafgvrf2lbabh7o6bq"
ADDRESS = "oci_core_instance.generated_oci_core_instance"
IMAGE_ID = "ocid1.image.oc1.ap-mumbai-1.aaaaaaaa4wv53p47vrsow7vrhafathhcqlb6lczy2glefrf3b75jdirvpvrq"
INSTANCE_NAME = "rgss-wacrm"
DOMAIN = "MdhV:AP-MUMBAI-1-AD-1"
SHAPE = "VM.Standard.A1.Flex"
OCPUS, MEMORY_GB, BOOT_GB = 2, 12, 150
ACTIVE_JOBS = {"ACCEPTED", "IN_PROGRESS", "CANCELING"}
RETRY_SECONDS = 10 * 60
POLL_SECONDS = 15


class StackStop(Exception):
    """The next action requires human review."""


def validate_plan(plan, *, compartment_id=None):
    """Approve only the exact one-instance create from a Terraform JSON plan."""
    if (not isinstance(plan, dict) or plan.get("errored")
            or plan.get("complete") is False or plan.get("applyable") is False
            or plan.get("deferred_changes")):
        raise StackStop("The Terraform plan is incomplete or cannot be applied.")
    try:
        creates = []
        for resource in plan["resource_changes"]:
            actions = resource["change"]["actions"]
            if actions == ["no-op"] or (resource["mode"] == "data" and actions == ["read"]):
                continue
            if (resource["address"] != ADDRESS or resource["mode"] != "managed"
                    or resource["type"] != "oci_core_instance" or actions != ["create"]):
                raise StackStop("The plan would make changes outside the requested VM create.")
            creates.append(resource["change"])
        if len(creates) != 1:
            raise StackStop("The plan must create exactly one WACRM VM.")
        change = creates[0]
        instance = change["after"]
        shape, = instance["shape_config"]
        source, = instance["source_details"]
        expected = (INSTANCE_NAME, DOMAIN, SHAPE, OCPUS, MEMORY_GB, str(BOOT_GB), IMAGE_ID)
        proposed = (
            instance["display_name"], instance["availability_domain"], instance["shape"],
            shape["ocpus"], shape["memory_in_gbs"], str(source["boot_volume_size_in_gbs"]),
            source["source_id"],
        )
    except (KeyError, TypeError, ValueError) as error:
        raise StackStop("The Terraform plan is missing the expected instance settings.") from error
    if proposed != expected or source.get("source_type", "image") != "image":
        raise StackStop("The planned name, domain, shape, image, CPU, RAM or disk differs from the WACRM VM.")
    if compartment_id is not None and instance.get("compartment_id") != compartment_id:
        raise StackStop("The plan must create the WACRM VM in the tenancy's root compartment.")
    if (unknown_fields(change.get("after_unknown", {}), (
            ("display_name",), ("availability_domain",), ("shape",), ("compartment_id",),
            ("shape_config", 0, "ocpus"), ("shape_config", 0, "memory_in_gbs"),
            ("source_details", 0, "boot_volume_size_in_gbs"), ("source_details", 0, "source_id"),
            ("source_details", 0, "source_type"),
    ))):
        raise StackStop("The plan leaves a required WACRM setting unknown until Apply.")


def unknown_fields(tree, paths):
    for path in paths:
        node = tree
        for key in path:
            if node is True:
                return True
            try:
                node = node[key]
            except (KeyError, IndexError, TypeError):
                break
        else:
            if node is True:
                return True
    return False


def is_capacity_failure(messages):
    logs = re.sub(r"\x1b\[[0-?]*[ -/]*[@-~]", "", "\n".join(messages))
    errors = re.findall(r"\bError:[ \t]*([^\r\n]+)", logs, re.IGNORECASE)
    operations = set(re.findall(r"operation name:[ \t]*(\w+)", logs.lower()))
    return (bool(errors)
            and all(re.fullmatch(r"500-InternalError,\s*Out of host capacity\.?", error.strip(" │\t"),
                                 re.IGNORECASE) for error in errors)
            and operations == {"launchinstance"})


def say(message):
    if os.environ.get("GITHUB_ACTIONS") == "true":
        message = re.sub(r"\bocid1\.[\w.-]+", "[OCI resource ID]", message)
    print(f"{time.strftime('%Y-%m-%d %H:%M:%S')}  {message}", flush=True)


@contextmanager
def runner_lock():
    """Only one local runner can submit jobs, including on Windows."""
    path = Path.home() / ".oci" / f"{STACK_NAME}.lock"
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("a+b") as handle:
        handle.seek(0)
        try:
            if os.name == "nt":
                import msvcrt

                msvcrt.locking(handle.fileno(), msvcrt.LK_NBLCK, 1)
            else:
                import fcntl

                fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError as error:
            raise StackStop("A local WACRM runner already holds the lock.") from error
        yield


class StackRetry:
    def __init__(self, oci, profile, config_file=None, *, bounded=False):
        self.oci = oci
        config_options = {"file_location": config_file} if config_file else {}
        config = oci.config.from_file(profile_name=profile, **config_options)
        self.tenancy = config["tenancy"]
        config["region"] = REGION
        client_options = {"timeout": (5, 15), "retry_strategy": oci.retry.NoneRetryStrategy()} if bounded else {}
        self.bounded = bounded
        token_path = config.get("security_token_file")
        if token_path:
            token = Path(token_path).expanduser().read_text(encoding="utf-8").strip()
            key = oci.signer.load_private_key_from_file(config["key_file"], config.get("pass_phrase"))
            client_options["signer"] = oci.auth.signers.SecurityTokenSigner(token, key)
        self.manager = oci.resource_manager.ResourceManagerClient(config, **client_options)
        self.compute = oci.core.ComputeClient(config, **client_options)
        self.network = oci.core.VirtualNetworkClient(config, **client_options)
        stack = self.manager.get_stack(STACK_ID).data
        stack_compartment = os.environ.get("WACRM_STACK_COMPARTMENT") or self.tenancy
        if (stack.display_name, stack.compartment_id, stack.lifecycle_state) != (
                STACK_NAME, stack_compartment, "ACTIVE"):
            raise StackStop("Oracle did not return the active WACRM stack in its configured compartment.")
        identity = oci.identity.IdentityClient(config, **client_options)
        subscriptions = identity.list_region_subscriptions(self.tenancy).data
        if not any(region.region_name == REGION and region.is_home_region for region in subscriptions):
            raise StackStop("Mumbai must be the tenancy's home region for the Always Free VM.")

    def records(self, operation, *args, **kwargs):
        if self.bounded:
            kwargs["retry_strategy"] = self.oci.retry.NoneRetryStrategy()
        return self.oci.pagination.list_call_get_all_results_generator(operation, "record", *args, **kwargs)

    def latest_jobs(self):
        jobs = self.records(self.manager.list_jobs, stack_id=STACK_ID, sort_by="TIMECREATED", sort_order="DESC")
        newest = next(jobs, None)
        if not newest:
            raise StackStop("No existing Resource Manager jobs were found.")
        latest_apply = newest if newest.operation == "APPLY" else next(
            (job for job in jobs if job.operation == "APPLY"), None)
        return newest, latest_apply

    def capacity_only(self, job):
        if not job or job.lifecycle_state != "FAILED":
            raise StackStop("There is no failed Apply eligible for an automatic retry.")
        entries = self.read_job_artifact(lambda: list(self.records(
            self.manager.get_job_logs, job.id, allow_control_chars=True)))
        messages = (entry.message for entry in entries if entry.message)
        if any(entry.level == "FATAL" for entry in entries) or not is_capacity_failure(messages):
            raise StackStop(f"Apply {job.id} did not fail solely because LaunchInstance was out of host capacity. Check its Oracle log.")

    def read_job_artifact(self, fetch):
        # Resource Manager may briefly return 409 after a job finishes.
        for attempt in range(3):
            try:
                return fetch()
            except self.oci.exceptions.ServiceError as error:
                if error.status != 409 or attempt == 2:
                    raise
                time.sleep(2)

    def verify_plan_job(self, job):
        response = self.read_job_artifact(lambda: self.manager.get_job_tf_plan(job.id, tf_plan_format="JSON"))
        try:
            content = response.data
            plan = content if isinstance(content, dict) else json.loads(getattr(content, "content", content))
        except (ValueError, TypeError) as error:
            raise StackStop(f"The JSON plan for {job.id} could not be read.") from error
        validate_plan(plan, compartment_id=self.tenancy)

    def create_job(self, plan=None, *, failed_apply_id=None):
        models = self.oci.resource_manager.models
        if plan is None:
            details = models.CreatePlanJobOperationDetails()
            retry_token = (hashlib.sha256(f"plan:{failed_apply_id}".encode()).hexdigest()
                           if failed_apply_id else uuid4().hex)
        else:
            details = models.CreateApplyJobOperationDetails(
                execution_plan_strategy="FROM_PLAN_JOB_ID", execution_plan_job_id=plan.id)
            retry_token = hashlib.sha256(plan.id.encode()).hexdigest()
        name = f"wacrm-python-{details.operation.lower()}"
        job = self.manager.create_job(models.CreateJobDetails(
            stack_id=STACK_ID, display_name=name, job_operation_details=details), opc_retry_token=retry_token).data
        say(f"Submitted {details.operation} {job.id}.")
        return job

    def wait_for_job(self, job):
        while job.lifecycle_state in ACTIVE_JOBS:
            time.sleep(POLL_SECONDS)
            job = self.manager.get_job(job.id).data
        say(f"Job {job.id} is {job.lifecycle_state}.")
        return job

    def named_instances(self):
        return [instance for instance in self.records(
            self.compute.list_instances, self.tenancy, display_name=INSTANCE_NAME)
            if instance.lifecycle_state not in {"TERMINATED", "TERMINATING"}]

    def verify_running(self, wait):
        return self.verified_instance(wait).lifecycle_state

    def verified_instance(self, wait):
        resources = self.records(self.manager.list_stack_associated_resources, STACK_ID)
        ids = {resource.resource_id for resource in resources if resource.resource_address == ADDRESS}
        if len(ids) != 1:
            raise StackStop("Apply succeeded but the stack does not list one WACRM VM. Check Stack resources.")
        instance_id = ids.pop()
        while True:
            instance = self.compute.get_instance(instance_id).data
            if instance.compartment_id != self.tenancy:
                raise StackStop("The VM associated with the stack is outside the tenancy's root compartment.")
            shape = instance.shape_config
            if not shape or (instance.display_name, instance.availability_domain, instance.shape,
                             shape.ocpus, shape.memory_in_gbs) != (INSTANCE_NAME, DOMAIN, SHAPE, OCPUS, MEMORY_GB):
                raise StackStop("The instance associated with the stack differs from the requested WACRM VM.")
            state = instance.lifecycle_state
            if state == "RUNNING" or (not wait and state in {"PROVISIONING", "STARTING"}):
                say(f"{INSTANCE_NAME} is {state}. Instance OCID: {instance_id}")
                return instance
            if state not in {"PROVISIONING", "STARTING"}:
                raise StackStop(f"The stack's WACRM VM is {state}. Review it in Oracle Compute.")
            time.sleep(POLL_SECONDS)

    def public_ip(self, instance):
        attachments = self.records(self.compute.list_vnic_attachments, instance.compartment_id,
                                   instance_id=instance.id)
        for attachment in attachments:
            if attachment.lifecycle_state == "ATTACHED":
                vnic = self.network.get_vnic(attachment.vnic_id).data
                if vnic.is_primary and vnic.lifecycle_state == "AVAILABLE":
                    return vnic.public_ip
        return None

    def retry_context(self, newest, latest_apply):
        if newest.operation not in {"APPLY", "PLAN"}:
            raise StackStop(f"The newest stack job is {newest.operation}. Review the stack before retrying.")
        if newest.operation == "PLAN" and newest.lifecycle_state != "SUCCEEDED":
            raise StackStop(f"Plan {newest.id} is {newest.lifecycle_state}. Review its Oracle log.")
        self.capacity_only(latest_apply)
        if self.named_instances():
            raise StackStop(f"An instance named {INSTANCE_NAME} already exists. Check Oracle Compute before retrying.")

    def check(self):
        newest, latest_apply = self.latest_jobs()
        say(f"Connected to {STACK_NAME} in {REGION}. Newest job: {newest.operation} {newest.lifecycle_state}.")
        if newest.lifecycle_state not in ACTIVE_JOBS:
            if latest_apply and latest_apply.lifecycle_state == "SUCCEEDED":
                self.verify_running(wait=False)
            else:
                self.retry_context(newest, latest_apply)
                if newest.operation == "PLAN":
                    self.verify_plan_job(newest)
                say("The last Apply was blocked by Oracle host capacity. Ready to retry the stack.")
        say("Read-only check complete. No job submitted.")

    def run(self):
        say(f"Watching {STACK_NAME} in {REGION}. Retrying every 10 minutes after a host-capacity failure.")
        while True:
            newest, latest_apply = self.latest_jobs()
            if newest.lifecycle_state in ACTIVE_JOBS:
                self.wait_for_job(newest)
                continue
            if latest_apply and latest_apply.lifecycle_state == "SUCCEEDED":
                self.verify_running(wait=True)
                return
            self.retry_context(newest, latest_apply)
            if latest_apply.time_finished is None:
                raise StackStop("Oracle did not report when the last failed Apply finished.")
            elapsed = (datetime.now(timezone.utc) - latest_apply.time_finished).total_seconds()
            if elapsed < RETRY_SECONDS:
                wait = min(RETRY_SECONDS, RETRY_SECONDS - elapsed)
                say(f"Out of host capacity. Waiting {wait:.0f} seconds before checking the stack again.")
                time.sleep(wait)
                continue

            plan = newest if newest.operation == "PLAN" else self.wait_for_job(self.create_job())
            if plan.lifecycle_state != "SUCCEEDED":
                raise StackStop(f"Plan {plan.id} is {plan.lifecycle_state}. Review its Oracle log.")
            self.verify_plan_job(plan)

            current, _ = self.latest_jobs()
            if current.id != plan.id:
                say("Job history changed during planning. Checking the stack again before applying.")
                time.sleep(POLL_SECONDS)
                continue
            if self.named_instances():
                raise StackStop(f"An instance named {INSTANCE_NAME} appeared after planning. Check Oracle Compute.")
            apply = self.wait_for_job(self.create_job(plan))
            if apply.lifecycle_state == "SUCCEEDED":
                self.verify_running(wait=True)
                return
            self.capacity_only(apply)
            say("Oracle still reports out of host capacity. The next retry is in 10 minutes.")
            time.sleep(RETRY_SECONDS)


def run_with_backoff(oci, profile, config_file):
    with runner_lock():
        while True:
            try:
                StackRetry(oci, profile, config_file).run()
                return
            except oci.exceptions.ServiceError as error:
                if error.status not in {429, 500, 502, 503, 504}:
                    raise
                operation = error.operation_name or "an API request"
                reason = "throttled" if error.status == 429 else "could not complete"
                say(f"Oracle {reason} {operation} (HTTP {error.status}). Rechecking stack jobs in 10 minutes.")
            except (oci.exceptions.RequestException, oci.exceptions.ConnectTimeout) as error:
                say(f"OCI connection interrupted ({type(error).__name__}). Rechecking stack jobs in 10 minutes.")
            time.sleep(RETRY_SECONDS)


def main(command, args):
    parser = argparse.ArgumentParser(prog=f"get_server.py {command}",
                                     description=f"Work with the existing {STACK_NAME} stack in Mumbai.")
    parser.add_argument("--profile", default="DEFAULT", help="Profile in ~/.oci/config (default: DEFAULT)")
    parser.add_argument("--config-file", help="OCI config path (default: ~/.oci/config)")
    parser.add_argument("--log-file", type=Path, help="Append output to a log file")
    options = parser.parse_args(args)
    if options.log_file is not None:
        with options.log_file.open("a", encoding="utf-8", buffering=1) as log:
            with redirect_stdout(log), redirect_stderr(log):
                return run_command(command, options)
    return run_command(command, options)


def run_command(command, options):
    try:
        import oci
    except ImportError:
        say("Install the Oracle Python SDK first: py -m pip install oci")
        return 2
    try:
        if command == "stack-check":
            StackRetry(oci, options.profile, options.config_file).check()
        else:
            run_with_backoff(oci, options.profile, options.config_file)
        return 0
    except (oci.exceptions.ConfigFileNotFound, oci.exceptions.ProfileNotFound,
            oci.exceptions.InvalidConfig, FileNotFoundError, KeyError):
        location = options.config_file or "~/.oci/config"
        say(f"OCI profile {options.profile!r} is unavailable or incomplete in {location}. Set up OCI authentication first.")
    except oci.exceptions.ServiceError as error:
        say(f"Oracle API error {error.status} {error.code}. Request ID: {error.request_id}. Stopping.")
        if error.status == 401:
            say(f"Reauthenticate OCI profile {options.profile!r} before starting the script again.")
    except (oci.exceptions.RequestException, oci.exceptions.ConnectTimeout, OSError) as error:
        say(f"OCI connection or local file error ({type(error).__name__}). Check any submitted job in Oracle before restarting.")
    except StackStop as error:
        say(str(error))
    except KeyboardInterrupt:
        say("Stopped. Any job already submitted will continue in Oracle Resource Manager.")
        return 130
    return 2
