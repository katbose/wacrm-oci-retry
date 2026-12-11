# WACRM Oracle Cloud retry

This private repository schedules retries for `rgss-wacrm-stack` in Oracle Resource Manager. It verifies that a Terraform plan creates exactly one `rgss-wacrm` instance with `VM.Standard.A1.Flex`, 2 OCPUs, 12 GB of RAM, and a 150 GB boot volume in Mumbai AD-1. It submits the Apply against that specific plan. Terraform owns the state throughout.

The hosted schedule runs at minutes 17 and 47 of each hour in UTC. Each run checks Oracle's job history and submits at most one Apply. If a Plan or Apply outlasts the GitHub run, the next run resumes from Oracle's job history. Host-capacity errors and temporary HTTP errors can retry. The workflow disables itself once the VM reaches `RUNNING` or a blocking error needs review. GitHub can delay scheduled runs.

## Run and monitor

Open **Actions → Retry WACRM on Oracle Cloud → Run workflow**. Choose `check` to verify access and read the stack without submitting a job, or `retry` to make an attempt. Set repository variable `WACRM_SCHEDULE_ENABLED` to `true` to allow scheduled retries.

The workflow reads `WACRM_OCI_KEY`, `WACRM_OCI_USER`, `WACRM_OCI_TENANCY`, and `WACRM_OCI_FINGERPRINT` from encrypted Actions secrets. The signing identity is separate from the local retry runner. Keep the signing key and OCI profile out of commits, logs, and artifacts.

The schedule uses a standard `ubuntu-slim` runner with a three-minute job timeout. At the published $0.002 per minute, the schedule's maximum compute usage is about $8.93 in a 31-day month before manual runs or usage from other repositories. Private repositories draw from the account's shared included compute allowance. [GitHub runner pricing](https://docs.github.com/en/billing/reference/actions-runner-pricing) · [Included compute](https://docs.github.com/en/billing/reference/product-usage-included)

The approach was informed by Ghost Dev’s retry tutorial. Oracle Resource Manager applies the plan already associated with this stack. [Tutorial and source](https://www.ghostdevexplains.com/blog/oracle-cloud-out-of-host-capacity-fix) · [Oracle plan-based Apply](https://docs.oracle.com/en-us/iaas/Content/ResourceManager/Tasks/create-job-apply.htm)
