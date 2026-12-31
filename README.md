# EKS GitOps AI Platform (`eks-gitops-platform`)

A production-style Amazon EKS platform demonstrating **Infrastructure as Code (Terraform)**, **GitOps continuous delivery (Argo CD)**, **least-privilege AI inference via IRSA + Amazon Bedrock**, **Horizontal Pod Autoscaling**, **Prometheus/Grafana observability**, and **verified load & failure-injection resilience**.

> **Single Source of Truth:** This `README.md` is the authoritative guide for both humans and AI agents working on this repository. All metrics below come from live runs against AWS (`us-east-1`) with raw evidence committed in [`docs/evidence/`](docs/evidence/).

---

## 1. Problem & Platform-Team Framing

Platform engineering teams adopting AI workloads face four recurring failure modes:
1. **Credential sprawl** — teams embed static AWS keys into Kubernetes secrets to call LLM APIs.
2. **Configuration drift** — engineers run ad-hoc `kubectl apply` commands instead of reconciling from Git.
3. **Unverified autoscaling & resilience** — HPAs and PodDisruptionBudgets are written on paper but never tested under real load or pod kills (often hiding real conflicts like Argo CD `selfHeal` fighting HPA replica counts).
4. **Runaway observability & NAT costs** — default CloudWatch Container Insights and multi-AZ NAT Gateways silently burn budget in non-prod/portfolio environments.

This platform solves all four with a lean, realistic architecture:
- **Terraform** provisions a 2-AZ VPC (single NAT Gateway), EKS 1.34 cluster, managed `t3.large` node group, private ECR repository, and least-privilege **IRSA** roles.
- **Argo CD** continuously reconciles Kubernetes manifests from Git (`gitops/apps/incident-triage/`) with automated sync, pruning, self-healing, and explicit `ignoreDifferences` for HPA-managed `/spec/replicas`.
- **`incident-triage` (FastAPI)** exposes:
  - `POST /api/v1/triage` — calls **Amazon Bedrock (`amazon.nova-micro-v1:0`)** via IRSA (zero static AWS credentials) to produce structured SRE incident triage JSON (severity, category, root cause, runbook actions, escalation team).
  - `POST /api/v1/classify` — deterministic alert classifier & log fingerprinter for high-RPS load testing and HPA validation.
  - `GET /healthz`, `GET /readyz`, `GET /metrics` — Kubernetes probes and native Prometheus metrics.
- **`kube-prometheus-stack` + `metrics-server`** provide cluster/pod metrics, HPA scaling, automatic `ServiceMonitor` scraping, and Grafana dashboards.

---

## 2. Architecture

```mermaid
flowchart TB
    subgraph CI["CI / GitOps"]
        GHA["GitHub Actions (OIDC)"] -->|"Build & Push"| ECR["Amazon ECR"]
        GHA -->|"Bump image tag"| GIT["Git Repo (gitops/apps/incident-triage)"]
    end

    subgraph AWS["AWS Account (us-east-1) - VPC 10.42.0.0/16"]
        NAT["Single NAT Gateway (Public Subnet)"]
        subgraph EKS["Amazon EKS 1.34 (Private Subnets across us-east-1a & us-east-1b)"]
            ARGO["Argo CD (argocd ns)"] -->|"Reconciles Kustomize"| APP["incident-triage Pods (2-6 replicas, HPA + PDB)"]
            MS["metrics-server"] -->|"CPU Utilization"| HPA["HPA (target 50% CPU)"]
            HPA -->|"Scales /spec/replicas"| APP
            PROM["Prometheus + Grafana (monitoring ns)"] -->|"Scrapes /metrics via ServiceMonitor"| APP
            APP -->|"IRSA OIDC WebIdentity"| BEDROCK["Amazon Bedrock (amazon.nova-micro-v1:0)"]
        end
        EKS --> NAT
    end

    GIT -->|"Poll / Webhook"| ARGO
    ECR -->|"Image Pull"| APP
```

---

## 3. Design Decisions & Trade-Offs

| Decision | Choice Made | Alternative | Rationale & Trade-Off |
|---|---|---|---|
| **NAT Gateway** | 1 NAT Gateway (`single_nat_gateway = true`) | 1 NAT per AZ (2 total) | Saves ~$32/mo (~$0.045/hr). Trade-off: AZ-level egress SPOF; acceptable for dev/demo, flip `one_nat_gateway_per_az = true` for production HA. |
| **Worker Node Size** | 2x `t3.large` (2 vCPU, 8 GiB, 35 pods/node) across `us-east-1a` & `us-east-1b` | `t3.medium` (17 pods/node) | AWS VPC CNI caps `t3.medium` at 17 pods/node, which gets saturated by `kube-system` + Argo CD + Prometheus/Grafana + scaled app pods. `t3.large` gives 70 pod slots across 2 AZs for $0.166/hr total. |
| **Observability** | `kube-prometheus-stack` (Prometheus + Grafana, `emptyDir`, Alertmanager disabled) | CloudWatch Container Insights | Zero CloudWatch custom-metric ingestion bills, portable PromQL, native `ServiceMonitor` auto-discovery. Trade-off: `emptyDir` loses metrics on pod restart; enable gp3 PVCs in production. |
| **AI Auth** | EKS **IRSA** scoped to `bedrock:InvokeModel` on `amazon.nova-*` | Static IAM keys in K8s Secret | Zero long-lived credentials, automatic STS token rotation via projected service account tokens. |
| **GitOps vs HPA Conflict** | Removed static `replicas` from `deployment.yaml` + added `ignoreDifferences: [/spec/replicas]` in Argo CD | Hardcoded `replicas: 2` with `selfHeal: true` | **Observed live during testing:** With `replicas: 2` and `selfHeal: true`, Argo CD reverted HPA scale-outs (6 -> 2 pods) every 15s. Adding `ignoreDifferences` eliminated flapping completely. |
| **Container Build** | GitHub Actions OIDC (`AWS_ROLE_ARN`) for CI; in-cluster **Kaniko** with scoped IRSA for local Docker-less bootstrap | Local Docker daemon | Keeps CI keyless via OIDC and allows building/pushing to ECR from hosts without a Docker daemon. |

---

## 4. Quickstart

### Prerequisites
- AWS CLI v2 configured for `us-east-1`, Terraform >= 1.6, `kubectl`, `helm`, `k6`, Python 3.12+.
- Set your AWS account ID in your shell (never commit it):
  ```bash
  export ACCOUNT_ID=$(aws sts get-caller-identity --query Account --output text)
  export AWS_REGION=us-east-1
  ```

### 1) Provision infrastructure & platform add-ons
```bash
./scripts/bootstrap.sh
```
This runs `terraform apply` (VPC, EKS 1.34, 2x `t3.large` nodes, ECR repo, IRSA roles) and installs `metrics-server`, `argocd`, and `kube-prometheus-stack` via Helm.

### 2) Build & push image to ECR
Either push to `main` on GitHub (triggers `.github/workflows/ci-gitops.yml` via OIDC role `secrets.AWS_ROLE_ARN`), or build locally:
```bash
ECR_URL=$(cd terraform && terraform output -raw ecr_repository_url)
aws ecr get-login-password --region us-east-1 | docker login --username AWS --password-stdin "${ACCOUNT_ID}.dkr.ecr.us-east-1.amazonaws.com"
docker build -t "${ECR_URL}:1.0.0" -t "${ECR_URL}:latest" ./app
docker push "${ECR_URL}:1.0.0"
docker push "${ECR_URL}:latest"
```

### 3) Deploy via Argo CD
Replace `<ACCOUNT_ID>` in `gitops/apps/incident-triage/serviceaccount.yaml` and `kustomization.yaml` in your target Git branch, then apply:
```bash
kubectl apply -f gitops/argocd/application.yaml
kubectl get application incident-triage -n argocd
```
*(Note: For pre-publish local validation before the GitHub repo was populated, we ran an ephemeral in-cluster `git daemon` pod and synced via `gitops/argocd/application-local-git.yaml`.)*

### 4) Verify Bedrock IRSA & run load tests
```bash
kubectl port-forward -n incident-triage svc/incident-triage 8000:8000 &
curl -s http://127.0.0.1:8000/readyz
curl -s -X POST http://127.0.0.1:8000/api/v1/triage \
  -H "Content-Type: application/json" \
  -d '{"service":"sip-gateway","alert_name":"HighCallDropRate","logs":["SIP 503 on trunk-carrier-01"],"use_bedrock":true}'
```
To run the in-cluster `k6` load test:
```bash
kubectl create configmap k6-script -n incident-triage --from-file=loadtest.js=loadtest/loadtest.js
kubectl run k6 --rm -i --restart=Never -n incident-triage --image=grafana/k6:0.55.0 \
  --overrides='{"spec":{"volumes":[{"name":"s","configMap":{"name":"k6-script"}}],"containers":[{"name":"k6","image":"grafana/k6:0.55.0","args":["run","/scripts/loadtest.js"],"volumeMounts":[{"name":"s","mountPath":"/scripts"}]}]}}'
```

### 5) Teardown (always run in this order)
```bash
./scripts/teardown.sh
```
Deletes Argo CD applications, LoadBalancer services, PVCs, and Helm releases first so no ELBs/EBS volumes leak, then runs `terraform destroy`, removes the ECR repo, and verifies zero resources remain with tag `Project=eks-gitops-platform`.

---

## 5. Repository Layout

```text
eks-gitops-platform/
├── AGENTS.md                           # Pointer to README.md + hard rules for AI agents
├── README.md                           # Single source of truth
├── .github/workflows/ci-gitops.yml     # Unit tests -> OIDC ECR push -> GitOps tag bump
├── terraform/                          # VPC, EKS 1.34, managed node group, ECR, IRSA
│   ├── versions.tf
│   ├── variables.tf
│   ├── main.tf
│   └── outputs.tf
├── app/                                # FastAPI AI Incident Triage service
│   ├── Dockerfile
│   ├── requirements.txt
│   ├── src/main.py
│   └── tests/test_app.py
├── helm/                               # Lean Helm values for Argo CD & kube-prometheus-stack
│   ├── argocd-values.yaml
│   └── kube-prometheus-stack-values.yaml
├── gitops/
│   ├── argocd/
│   │   ├── application.yaml            # GitHub-ready Argo CD Application
│   │   └── application-local-git.yaml  # In-cluster git-daemon Application used for live test
│   └── apps/incident-triage/           # Kustomize base (Deployment, Service, HPA, PDB, ServiceMonitor)
├── loadtest/loadtest.js                # k6 load test script
├── scripts/
│   ├── bootstrap.sh                    # End-to-end cluster + platform bootstrap
│   └── teardown.sh                     # Safe ordered teardown + AWS tagging verification
└── docs/evidence/                      # Sanitized raw outputs from live AWS runs
```

---

## 6. Live Evaluation Results (Measured on AWS `us-east-1`)

All numbers below were measured on **2026-12-30** against the live EKS 1.34 cluster (2x `t3.large` nodes across `us-east-1a` and `us-east-1b`).

### A. Multi-Run Load Test & Variance (`k6` in-cluster against `/api/v1/classify`)

| Run | Profile | Requests | Throughput (req/s) | Error Rate | p50 Latency | p95 Latency | p99 Latency | Evidence |
|---|---|---:|---:|---:|---:|---:|---:|---|
| **Run 1** | 165s ramp 0→40 VUs (HPA 2→6 pods) | 33,700 | 204.20 | **0.00%** (0/33,700) | 54.22 ms | 223.14 ms | 258.78 ms | [`k6-run1-scaleout.txt`](docs/evidence/k6-run1-scaleout.txt) |
| **Run 2** | 60s steady 40 VUs (6 pods) | 18,328 | 305.06 | **0.00%** (0/18,328) | 65.30 ms | 170.44 ms | 234.26 ms | [`k6-run2-steady.txt`](docs/evidence/k6-run2-steady.txt) |
| **Run 3** | 60s steady 40 VUs (6 pods) | 20,086 | 334.27 | **0.00%** (0/20,086) | 60.39 ms | 134.46 ms | 159.19 ms | [`k6-run3-steady.txt`](docs/evidence/k6-run3-steady.txt) |
| **Steady Mean ± SD** | Runs 2–3 (6 pods, 40 VUs) | 38,414 | **319.67 ± 14.61** | **0.00%** | **62.85 ± 2.46 ms** | **152.45 ± 17.99 ms** | **196.73 ± 37.54 ms** | — |

### B. HPA Scale-Out Timeline (Run 1, after `ignoreDifferences` fix)
- **t = 1.4s**: 2/2 pods ready, 2% CPU
- **t = 29.7s**: 68% CPU → HPA triggers scale `2 → 3`
- **t = 39.0s**: 3/3 pods ready
- **t = 48.2s**: 248% CPU → HPA triggers scale `3 → 6`
- **t = 57.7s**: **6/6 pods ready** (full 2→6 scale-out in **57.7s**, zero flapping for the rest of the test)
- Raw CSV: [`hpa-scaleout-timeline.csv`](docs/evidence/hpa-scaleout-timeline.csv) & [`hpa-describe.txt`](docs/evidence/hpa-describe.txt)

### C. Failure-Injection / Chaos Resilience Test (Double Pod Kill Under Live Load)
While `k6` drove **25 VUs (247.61 req/s)** for 60s against 6 pods, **2 active pods were deleted simultaneously** (`kubectl delete pod`) at `2026-12-30T21:52:12Z`:
- **ReplicaSet self-healing recovery time**: **12.02 seconds** (back to `6/6 Ready` at `21:52:24Z`)
- **HTTP failure rate during double pod kill**: **0.03%** (only **5 dropped requests out of 14,881**)
- **Latency during failure**: p50 = **41.83 ms**, p95 = **133.36 ms**, p99 = **156.71 ms**
- Raw evidence: [`failure-injection-events.txt`](docs/evidence/failure-injection-events.txt) & [`k6-failure-injection.txt`](docs/evidence/k6-failure-injection.txt)

### D. Amazon Bedrock (`amazon.nova-micro-v1:0`) Live IRSA Inference
Tested 3 realistic incidents via `POST /api/v1/triage` with `use_bedrock: true` (authenticated purely via IRSA):
- **SIP/Voice (`HighCallDropRate`)**: classified `P1` / `telecom-voice`, **884.96 ms**, 151 in / 133 out tokens
- **Database (`PostgresPoolExhausted`)**: classified `P1` / `database`, **555.97 ms**, 143 in / 113 out tokens
- **Network (`Upstream504Timeouts`)**: classified `P2` / `network`, **594.80 ms**, 137 in / 106 out tokens
- **Mean Bedrock latency**: **678.58 ms**, 0 errors. Raw JSON: [`bedrock-irsa-responses.txt`](docs/evidence/bedrock-irsa-responses.txt)

### E. Argo CD GitOps Sync Benchmark
Committed an `APP_VERSION` bump (`1.0.0 → 1.0.1`, commit `091976fc`) and pushed to the Git source (15s reconciliation polling, no manual refresh):
- **Push to Argo CD detecting new revision**: **46.03 s**
- **Push to `Synced` + `Healthy` (zero-downtime rolling update)**: **59.31 s**
- **Total commit-to-running (`/readyz` verified `1.0.1`)**: **61.21 s**
- Raw evidence: [`argocd-sync-benchmark.txt`](docs/evidence/argocd-sync-benchmark.txt)

### F. Observability & CI Verification
- **Prometheus `ServiceMonitor`**: All **6/6** `incident-triage` pods discovered automatically (`health: "up"`, 3.7–49.5 ms scrape duration), 66,543+ requests scraped across P1/P2/P4 severities ([`prometheus-scrape-snapshot.txt`](docs/evidence/prometheus-scrape-snapshot.txt)).
- **Unit Tests**: 3/3 passed (`python -m unittest discover -s app/tests -v`).
- **GitHub Actions CI**: `.github/workflows/ci-gitops.yml` validated locally with `actionlint` (0 errors); configured for GitHub OIDC (`secrets.AWS_ROLE_ARN`), and since executed live on GitHub Actions (see **CI/CD (verified on GitHub)**).

---

## CI/CD (verified on GitHub)

Verified on GitHub-hosted runners on 2026-12-31 (Cairo time, UTC+2) against the live `eks-gitops-platform` cluster. CI assumes the shared IAM role `gaser-portfolio-github-actions` through GitHub OIDC (`secrets.AWS_ROLE_ARN`); that role's EKS policy only allows ECR login and push/pull on `eks-gitops-platform/incident-triage`. The account ID is masked in the logs.

Argo CD was switched from the temporary in-cluster git daemon to `https://github.com/Gaser98/eks-gitops-platform.git`. The committed manifests keep `<ACCOUNT_ID>` placeholders, so the live Argo CD Application injects the account-specific ECR registry and IRSA role ARN through `spec.source.kustomize` (images + a ServiceAccount patch) that exists only in the cluster.

| Run | Conclusion | Duration | What it proved |
|---|---|---|---|
| [CI run for `ab94c0c`](https://github.com/Gaser98/eks-gitops-platform/actions/runs/52870524024) | success | 1m 02s | Unit tests, OIDC login, image pushed to ECR, GitOps tag bumped by `github-actions[bot]`. |
| [CI run for `4dc1ea5`](https://github.com/Gaser98/eks-gitops-platform/actions/runs/52871202452) | success | 53s | Same flow after the tag fix below; Argo CD synced `dca7de2` from GitHub and rolled pods to image tag `4dc1ea5...`. |
| [CI run for `3d60626`](https://github.com/Gaser98/eks-gitops-platform/actions/runs/52872004553) | success | 1m 16s | End-to-end timing run (below). |

**End-to-end through GitHub** (push of `3d60626` to `main`):

- Push at 02:38:01 Cairo; CI finished and pushed the bump commit `7e18335` at about 02:39:19 (+81 s).
- Argo CD synced `7e18335` from GitHub and both pods ran `incident-triage:3d60626...` and were Ready at 02:40:03.
- **Push to running: about 125 s**, with no manual sync. Most of that is the CI build plus Argo CD's default polling interval.

**Fix found during verification:** Argo CD applies the Application's `kustomize.images` override with `kustomize edit set image`, which drops the `newTag` from `kustomization.yaml`, so the rendered image fell back to `incident-triage:1.0.0`. CI now writes the promoted tag into the base image in `deployment.yaml` as well as `newTag`, so the injected registry keeps the promoted tag.

## 7. Cost Breakdown (AWS `us-east-1` On-Demand)

| Resource | Unit Rate | Hourly Cost | 1h Evaluation Run | 16h Window (for live CI test) |
|---|---:|---:|---:|---:|
| Amazon EKS Control Plane | $0.10 / hr | $0.100 | $0.10 | $1.60 |
| 2x `t3.large` EC2 Worker Nodes | $0.0832 / hr each | $0.166 | $0.17 | $2.66 |
| 1x NAT Gateway | $0.045 / hr + data | $0.045 | $0.05 | $0.72 |
| 2x 30 GB `gp3` EBS Root Volumes | $0.08 / GB-mo | $0.007 | $0.01 | $0.11 |
| Amazon ECR Storage (~250 MB) | $0.10 / GB-mo | <$0.001 | <$0.01 | <$0.01 |
| Amazon Bedrock (`nova-micro-v1:0`) | $0.035/1M in, $0.14/1M out | <$0.001 | <$0.001 | <$0.001 |
| **Total** | — | **~$0.318 / hr** | **~$0.33** | **~$5.10** |

*Provisioning time measured: **13m 46s** (`2026-12-30T21:09:26Z` → `21:23:12Z`, 66 Terraform resources).*

---

## 8. Limitations & Next Steps

1. **GitHub Actions live run**: done; see **CI/CD (verified on GitHub)**.
2. **GitOps source**: Argo CD now syncs from `https://github.com/Gaser98/eks-gitops-platform.git`. A GitHub webhook to Argo CD would drop detection latency further.
3. **Eliminating the 5 dropped requests during pod kill**: Adding a `lifecycle.preStop: sleep 5` hook to `deployment.yaml` lets kube-proxy remove endpoints before Uvicorn closes connections, driving pod-kill drops from 0.03% to 0.00%.
4. **Prometheus label collision**: `ServiceMonitor` overwrote the app's `endpoint` metric label with the port name `http`. Setting `honorLabels: true` in `servicemonitor.yaml` preserves the application's route label.
5. **Production hardening**: Enable 1 NAT Gateway per AZ, gp3 PVC persistence for Prometheus/Grafana, AWS Load Balancer Controller + ACM TLS Ingress, and Karpenter/Cluster Autoscaler for node-level autoscaling.

---

## 9. Agent Notes

- **Tags**: Every AWS resource MUST carry `Project=eks-gitops-platform` and `Owner=gaser-portfolio`.
- **No secrets or account IDs**: Never commit 12-digit AWS account IDs, ARNs with account numbers, kubeconfigs, Terraform state, or credentials. Keep `<ACCOUNT_ID>` placeholders in committed files.
- **Safe teardown order**: Always run `./scripts/teardown.sh` (deletes Argo CD apps, LoadBalancers, PVCs, and Helm releases BEFORE `terraform destroy`), then verify zero resources remain via `aws resourcegroupstaggingapi get-resources --tag-filters Key=Project,Values=eks-gitops-platform`.
- **GitOps + HPA invariant**: Never re-add static `spec.replicas` to `gitops/apps/incident-triage/deployment.yaml` without keeping `ignoreDifferences` for `/spec/replicas` in the Argo CD `Application`.
