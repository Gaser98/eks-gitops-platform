# Agent Instructions

`README.md` is the single source of truth for this repository (architecture, design trade-offs, quickstart, live evaluation evidence, cost breakdown, and teardown).

Read `README.md` — especially the **Agent notes** section — before making changes or running commands against AWS.

## Hard rules
- Never commit AWS account IDs, ARNs containing account numbers, ECR URIs with account IDs, kubeconfigs, Terraform state, `.env` files, or credentials. Keep `<ACCOUNT_ID>` placeholders in committed manifests and inject real values at runtime.
- Always tag AWS resources with `Project=eks-gitops-platform` and `Owner=gaser-portfolio`.
- When tearing down, always delete Argo CD Applications, LoadBalancer Services, and PVCs before running `terraform destroy`.
