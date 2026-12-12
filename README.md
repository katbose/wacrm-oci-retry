# WACRM Oracle Cloud retry

This repository schedules retries for `rgss-wacrm-stack` in Oracle Resource Manager. It verifies that a Terraform plan creates exactly one `rgss-wacrm` instance with `VM.Standard.A1.Flex`, 2 OCPUs, 12 GB of RAM, and a 150 GB boot volume in Mumbai AD-1. It submits the Apply against that specific plan. Terraform owns the state throughout.

The WACRM A1 retry workflow uses the tutorial’s native `*/15 * * * *` schedule at minutes 00, 15, 30 and 45 of each hour. Each run has a 25-minute retry window, with 60 seconds between checks and a 180-second pause after an Oracle HTTP 429. Runs queue behind one another. The workflow checks Oracle's job history before submitting a job and waits for active jobs to finish. If a Plan or Apply outlasts the window, the next run resumes from Oracle's job history. A blocking error fails the current run. The next scheduled run checks the stack again. When Oracle verifies the VM is `RUNNING`, Gmail sends its OCID and any public IP assigned to its primary VNIC. The workflow disables itself after Gmail accepts the message. If Gmail fails, the next scheduled run retries the alert. GitHub can delay scheduled runs and disables schedules in public repositories after 60 days without repository activity. [GitHub scheduling rules](https://docs.github.com/en/actions/reference/workflows-and-actions/events-that-trigger-workflows#schedule)

## Run and monitor

Open **Actions → WACRM A1 retry → Run workflow** to start a provisioning window immediately. GitHub also starts this workflow on its quarter-hour schedule. Use **Disable workflow** or **Enable workflow** on that same page to pause or resume the timer. [Scheduled run history](https://github.com/katbose/wacrm-oci-retry/actions/workflows/oci-sniper.yml?query=event%3Aschedule)

For diagnostics, open **Actions → Retry WACRM on Oracle Cloud → Run workflow**. Choose `check` for a read-only stack check or `email-check` to verify Gmail authentication.

## Backup schedule

The [AWS backup template](backup-scheduler/template.yml) checks the existing GitHub workflow at minutes 00, 15, 30 and 45 in India Standard Time. It requests a run only when the workflow is active and no run is active or already recorded for that slot. GitHub’s concurrency group serializes provisioning if a native run arrives late. Backup launches appear as `workflow_dispatch` in Actions. AWS logs record the run URL when GitHub returns it.

The backup requires a fine-grained GitHub token scoped to this repository, with **Actions → Read and write**. Store it in Mumbai Parameter Store as the Standard SecureString `/wacrm/backup/github-actions-token`. AWS uses this token to call GitHub. The WACRM workflow uses its existing Oracle and Gmail secrets in GitHub. Renew the token before expiration to keep the backup working.

Set the Actions repository variable `WACRM_STACK_COMPARTMENT` to the OCID of the compartment that holds the Resource Manager stack. Leave it empty for a stack in the tenancy's root compartment. The workflow creates and verifies the WACRM VM in the root compartment in either case.

The workflow reads `WACRM_OCI_KEY`, `WACRM_OCI_USER`, `WACRM_OCI_TENANCY`, and `WACRM_OCI_FINGERPRINT` from encrypted Actions secrets. The signing identity is separate from the local retry runner. Keep the signing key and OCI profile out of commits, logs, and artifacts.

## Gmail alert

Create a Google app password on an eligible account with 2-Step Verification. Add the Gmail address as `WACRM_SMTP_USER` and the app password as `WACRM_SMTP_PASSWORD` in this repository's Actions secrets. The alert goes to that same Gmail address. Run the workflow in `email-check` mode to verify Gmail authentication without sending email or contacting Oracle. [Google app passwords](https://support.google.com/accounts/answer/185833) · [Repository Actions secrets](https://github.com/katbose/wacrm-oci-retry/settings/secrets/actions)

The workflow uses a standard `ubuntu-latest` runner with a 35-minute job timeout and caches Python package downloads between provisioning runs. Standard GitHub-hosted runners are free for public repositories. [GitHub Actions billing](https://docs.github.com/en/actions/concepts/billing-and-usage)

The approach was informed by Ghost Dev’s retry tutorial. Oracle Resource Manager applies the plan already associated with this stack. [Tutorial and source](https://www.ghostdevexplains.com/blog/oracle-cloud-out-of-host-capacity-fix) · [Oracle plan-based Apply](https://docs.oracle.com/en-us/iaas/Content/ResourceManager/Tasks/create-job-apply.htm)
