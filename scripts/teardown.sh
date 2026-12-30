#!/usr/bin/env bash
set -euo pipefail

REGION="${AWS_REGION:-us-east-1}"
PROJECT="eks-gitops-platform"
CLUSTER_NAME="eks-gitops-platform"

echo "==> Step 1: Deleting Argo CD apps, LoadBalancer services, and PVCs (if cluster reachable)"
if kubectl cluster-info >/dev/null 2>&1; then
  kubectl delete application --all -n argocd --ignore-not-found --timeout=60s || true
  kubectl delete svc --all-namespaces --field-selector spec.type=LoadBalancer --ignore-not-found || true
  kubectl delete pvc --all-namespaces --all --ignore-not-found || true
  helm uninstall kube-prometheus-stack -n monitoring || true
  helm uninstall argocd -n argocd || true
  helm uninstall metrics-server -n kube-system || true
  kubectl delete ns incident-triage git-server build monitoring argocd --ignore-not-found --timeout=120s || true
fi

echo "==> Step 2: Destroying Terraform-managed infrastructure"
(cd terraform && terraform destroy -auto-approve -input=false)

echo "==> Step 3: Deleting ECR repository if still present"
aws ecr delete-repository --region "$REGION" --repository-name "${PROJECT}/incident-triage" --force 2>/dev/null || true

echo "==> Step 4: Verifying zero leftover resources for Project=${PROJECT}"
aws resourcegroupstaggingapi get-resources --region "$REGION" \
  --tag-filters "Key=Project,Values=${PROJECT}" \
  --query 'ResourceTagMappingList[].ResourceARN' --output table
