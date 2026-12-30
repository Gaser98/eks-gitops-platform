#!/usr/bin/env bash
set -euo pipefail

REGION="${AWS_REGION:-us-east-1}"
CLUSTER_NAME="eks-gitops-platform"

echo "==> 1. Provisioning infrastructure with Terraform"
(cd terraform && terraform init -input=false && terraform apply -auto-approve -input=false)

echo "==> 2. Configuring kubeconfig"
aws eks update-kubeconfig --region "$REGION" --name "$CLUSTER_NAME"
kubectl get nodes -o wide

echo "==> 3. Adding Helm repositories"
helm repo add metrics-server https://kubernetes-sigs.github.io/metrics-server/
helm repo add argo https://argoproj.github.io/argo-helm
helm repo add prometheus-community https://prometheus-community.github.io/helm-charts
helm repo update

echo "==> 4. Installing metrics-server, Argo CD, and kube-prometheus-stack"
helm upgrade --install metrics-server metrics-server/metrics-server \
  --namespace kube-system --wait

helm upgrade --install argocd argo/argo-cd \
  --namespace argocd --create-namespace \
  -f helm/argocd-values.yaml --wait --timeout 5m

helm upgrade --install kube-prometheus-stack prometheus-community/kube-prometheus-stack \
  --namespace monitoring --create-namespace \
  -f helm/kube-prometheus-stack-values.yaml --wait --timeout 7m

echo "==> Bootstrap complete. Next: build/push app image to ECR and apply gitops/argocd/application.yaml"
