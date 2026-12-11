"""Retry the existing WACRM Resource Manager stack within a bounded window."""

import argparse
from datetime import datetime, timezone
import json
from pathlib import Path
import time

from stack_retry import ACTIVE_JOBS, INSTANCE_NAME, StackRetry, StackStop, say


PLAN_WAIT_SECONDS = 55
RETRY_WINDOW_SECONDS = 25 * 60
RETRY_INTERVAL_SECONDS = 60
THROTTLE_WAIT_SECONDS = 3 * RETRY_INTERVAL_SECONDS
TEMPORARY_HTTP = {408, 429, 500, 502, 503, 504}


def retry_once(stack, notification_file=None):
    newest, latest_apply = stack.latest_jobs()
    if newest.lifecycle_state in ACTIVE_JOBS:
        say(f"Oracle is still processing {newest.operation} {newest.id}.")
        return "waiting"
    if latest_apply and latest_apply.lifecycle_state == "SUCCEEDED":
        instance = stack.verified_instance(wait=False)
        if instance.lifecycle_state != "RUNNING":
            return "waiting"
        if notification_file is not None:
            notification_file.write_text(json.dumps({
                "instance_id": instance.id,
                "public_ip": stack.public_ip(instance),
            }), encoding="utf-8")
        return "ready"

    stack.retry_context(newest, latest_apply)
    if latest_apply.time_finished is None:
        raise StackStop("Oracle did not report when the last failed Apply finished.")
    elapsed = (datetime.now(timezone.utc) - latest_apply.time_finished).total_seconds()
    if elapsed < RETRY_INTERVAL_SECONDS:
        say("The last host-capacity failure was less than 60 seconds ago.")
        return "waiting"

    plan = newest
    if plan.operation != "PLAN":
        plan = stack.create_job(failed_apply_id=latest_apply.id)
        deadline = time.monotonic() + PLAN_WAIT_SECONDS
        while plan.lifecycle_state in ACTIVE_JOBS and time.monotonic() < deadline:
            time.sleep(5)
            plan = stack.manager.get_job(plan.id).data
        if plan.lifecycle_state in ACTIVE_JOBS:
            say(f"Oracle is still processing Plan {plan.id}.")
            return "waiting"
    if plan.lifecycle_state != "SUCCEEDED":
        raise StackStop(f"Plan {plan.id} is {plan.lifecycle_state}. Review its Oracle log.")
    stack.verify_plan_job(plan)

    current, _ = stack.latest_jobs()
    if current.id != plan.id:
        say("Stack job history changed during planning. The next check will use the updated history.")
        return "waiting"
    if stack.named_instances():
        raise StackStop(f"An instance named {INSTANCE_NAME} appeared after planning. Review Oracle Compute.")
    stack.create_job(plan)
    return "submitted"


def retry_window(oci, config_file, notification_file, window_seconds):
    deadline = time.monotonic() + window_seconds
    stack = None
    if window_seconds:
        say("Checking Oracle for up to 25 minutes. Retry interval: 60 seconds. HTTP 429 backoff: 180 seconds.")
    while True:
        wait = RETRY_INTERVAL_SECONDS
        try:
            if stack is None:
                stack = StackRetry(oci, "DEFAULT", config_file, bounded=True)
            state = retry_once(stack, notification_file)
        except oci.exceptions.ServiceError as error:
            if error.status not in TEMPORARY_HTTP:
                raise
            say(f"Oracle HTTP {error.status} {error.code} during {error.operation_name}. Request ID {error.request_id}.")
            state = "waiting"
            if error.status == 429:
                wait = THROTTLE_WAIT_SECONDS
        except (oci.exceptions.RequestException, oci.exceptions.ConnectTimeout) as error:
            say(f"The OCI connection was interrupted ({type(error).__name__}).")
            state = "waiting"
        if state == "ready" or time.monotonic() + wait >= deadline:
            return state
        say(f"Checking Oracle again in {wait} seconds.")
        time.sleep(wait)
        if time.monotonic() >= deadline:
            return state


def main():
    import oci

    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("mode", choices=("check", "once", "retry"))
    parser.add_argument("--config-file", required=True)
    parser.add_argument("--github-output", type=Path)
    parser.add_argument("--notification-file", type=Path)
    args = parser.parse_args()
    status = 0
    state = "checked"
    try:
        if args.mode == "check":
            StackRetry(oci, "DEFAULT", args.config_file, bounded=True).check()
        else:
            window_seconds = RETRY_WINDOW_SECONDS if args.mode == "retry" else 0
            state = retry_window(oci, args.config_file, args.notification_file, window_seconds)
    except oci.exceptions.ServiceError as error:
        status, state = 1, "blocked"
        say(f"Oracle HTTP {error.status} {error.code} during {error.operation_name}. Request ID {error.request_id}.")
    except (oci.exceptions.RequestException, oci.exceptions.ConnectTimeout) as error:
        status, state = 1, "blocked"
        say(f"The OCI connection was interrupted ({type(error).__name__}).")
    except StackStop as error:
        status, state = 1, "blocked"
        say(str(error))
    except (oci.exceptions.ConfigFileNotFound, oci.exceptions.InvalidConfig, FileNotFoundError, KeyError):
        status, state = 1, "blocked"
        say("The OCI signing profile or required configuration is unavailable.")
    if args.github_output:
        with args.github_output.open("a", encoding="utf-8") as output:
            output.write(f"state={state}\n")
    return status


if __name__ == "__main__":
    raise SystemExit(main())
