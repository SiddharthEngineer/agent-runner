---
name: deploy-engineerfamily-preprod
description: Stage an explicit Engineer Family candidate on preprod at the owner’s request and verify the deployed batch and its expiry.
---

# Deploy Engineer Family preprod

Identify the requested site tag. For an exact browser QC candidate, record the child commits that should be deployed. In the corresponding checkouts, read “Browser QC for a release batch” in the runner’s `README.md` and the site’s `agents/DEPLOY.md`.

Check the runner’s preprod status and any existing QC batch. Let the runner enforce the preprod lease. If another candidate holds it, report the holder and expiry. If the exact candidate is already staged, return that receipt.

Use a runner-managed preprod staging command and verify the resulting tag, deployed site and child commits, health checks, and expiry. If the installed release only supports `qc stage <tag>`, it requires an open loop and uses floating child tags. Use it only when that matches the requested batch and the owner has requested staging in the loop. Leave ownership and cleanup with the runner. Production operations are outside this skill.
