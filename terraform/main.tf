data "aws_availability_zones" "available" {
  filter {
    name   = "opt-in-status"
    values = ["opt-in-not-required"]
  }
}

data "aws_caller_identity" "current" {}

locals {
  azs = slice(data.aws_availability_zones.available.names, 0, 2)
  common_tags = {
    Project   = var.project_name
    Owner     = var.owner_tag
    ManagedBy = "terraform"
  }
}

# ------------------------------------------------------------------------------
# VPC: 2 AZs, public + private subnets, single NAT Gateway (cost-optimized)
# ------------------------------------------------------------------------------
module "vpc" {
  source  = "terraform-aws-modules/vpc/aws"
  version = "~> 5.16"

  name = "${var.project_name}-vpc"
  cidr = var.vpc_cidr

  azs             = local.azs
  private_subnets = [cidrsubnet(var.vpc_cidr, 4, 0), cidrsubnet(var.vpc_cidr, 4, 1)]
  public_subnets  = [cidrsubnet(var.vpc_cidr, 4, 2), cidrsubnet(var.vpc_cidr, 4, 3)]

  enable_nat_gateway     = true
  single_nat_gateway     = true
  one_nat_gateway_per_az = false
  enable_dns_hostnames   = true
  enable_dns_support     = true

  public_subnet_tags = {
    "kubernetes.io/role/elb"                    = 1
    "kubernetes.io/cluster/${var.project_name}" = "shared"
  }

  private_subnet_tags = {
    "kubernetes.io/role/internal-elb"           = 1
    "kubernetes.io/cluster/${var.project_name}" = "shared"
  }

  tags = local.common_tags
}

# ------------------------------------------------------------------------------
# EKS Cluster with IRSA and Managed Node Group
# ------------------------------------------------------------------------------
module "eks" {
  source  = "terraform-aws-modules/eks/aws"
  version = "~> 20.31"

  cluster_name    = var.project_name
  cluster_version = var.cluster_version

  vpc_id                         = module.vpc.vpc_id
  subnet_ids                     = module.vpc.private_subnets
  cluster_endpoint_public_access = true

  enable_irsa                              = true
  enable_cluster_creator_admin_permissions = true

  # Keep control plane logging minimal for cost control; Terraform owns and destroys the log group
  create_cloudwatch_log_group            = true
  cloudwatch_log_group_retention_in_days = 7
  cluster_enabled_log_types              = ["api"]

  cluster_addons = {
    coredns = {
      most_recent = true
    }
    kube-proxy = {
      most_recent = true
    }
    vpc-cni = {
      most_recent = true
    }
  }

  eks_managed_node_groups = {
    general = {
      name                     = "general"
      iam_role_name            = "${var.project_name}-node-role"
      iam_role_use_name_prefix = false
      instance_types = var.node_instance_types
      capacity_type  = "ON_DEMAND"

      min_size     = var.node_min_size
      max_size     = var.node_max_size
      desired_size = var.node_desired_size

      disk_size = 30

      labels = {
        workload = "general"
      }

      tags = local.common_tags
    }
  }

  tags = local.common_tags
}

# ------------------------------------------------------------------------------
# ECR Repository for the AI Incident Triage Service
# ------------------------------------------------------------------------------
resource "aws_ecr_repository" "incident_triage" {
  name                 = "${var.project_name}/incident-triage"
  image_tag_mutability = "MUTABLE"
  force_delete         = true

  image_scanning_configuration {
    scan_on_push = true
  }

  tags = local.common_tags
}

resource "aws_ecr_lifecycle_policy" "incident_triage" {
  repository = aws_ecr_repository.incident_triage.name

  policy = jsonencode({
    rules = [
      {
        rulePriority = 1
        description  = "Keep last 10 images"
        selection = {
          tagStatus   = "any"
          countType   = "imageCountMoreThan"
          countNumber = 10
        }
        action = {
          type = "expire"
        }
      }
    ]
  })
}

# ------------------------------------------------------------------------------
# IRSA Role: Incident Triage Service -> Amazon Bedrock (least privilege)
# ------------------------------------------------------------------------------
data "aws_iam_policy_document" "incident_triage_assume" {
  statement {
    effect  = "Allow"
    actions = ["sts:AssumeRoleWithWebIdentity"]

    principals {
      type        = "Federated"
      identifiers = [module.eks.oidc_provider_arn]
    }

    condition {
      test     = "StringEquals"
      variable = "${module.eks.oidc_provider}:sub"
      values   = ["system:serviceaccount:incident-triage:incident-triage"]
    }

    condition {
      test     = "StringEquals"
      variable = "${module.eks.oidc_provider}:aud"
      values   = ["sts.amazonaws.com"]
    }
  }
}

resource "aws_iam_role" "incident_triage" {
  name               = "${var.project_name}-incident-triage-irsa"
  assume_role_policy = data.aws_iam_policy_document.incident_triage_assume.json
  tags               = local.common_tags
}

data "aws_iam_policy_document" "incident_triage_bedrock" {
  statement {
    sid    = "AllowBedrockInvoke"
    effect = "Allow"
    actions = [
      "bedrock:InvokeModel",
      "bedrock:InvokeModelWithResponseStream"
    ]
    resources = [
      "arn:aws:bedrock:${var.aws_region}::foundation-model/${var.bedrock_model_id}",
      "arn:aws:bedrock:${var.aws_region}::foundation-model/amazon.nova-*"
    ]
  }
}

resource "aws_iam_role_policy" "incident_triage_bedrock" {
  name   = "bedrock-invoke-least-privilege"
  role   = aws_iam_role.incident_triage.id
  policy = data.aws_iam_policy_document.incident_triage_bedrock.json
}

# ------------------------------------------------------------------------------
# IRSA Role: In-cluster Kaniko Builder -> ECR Push (scoped to this repo only)
# ------------------------------------------------------------------------------
data "aws_iam_policy_document" "kaniko_assume" {
  statement {
    effect  = "Allow"
    actions = ["sts:AssumeRoleWithWebIdentity"]

    principals {
      type        = "Federated"
      identifiers = [module.eks.oidc_provider_arn]
    }

    condition {
      test     = "StringEquals"
      variable = "${module.eks.oidc_provider}:sub"
      values   = ["system:serviceaccount:build:kaniko-builder"]
    }

    condition {
      test     = "StringEquals"
      variable = "${module.eks.oidc_provider}:aud"
      values   = ["sts.amazonaws.com"]
    }
  }
}

resource "aws_iam_role" "kaniko_builder" {
  name               = "${var.project_name}-kaniko-ecr-irsa"
  assume_role_policy = data.aws_iam_policy_document.kaniko_assume.json
  tags               = local.common_tags
}

data "aws_iam_policy_document" "kaniko_ecr_push" {
  statement {
    sid       = "ECRAuth"
    effect    = "Allow"
    actions   = ["ecr:GetAuthorizationToken"]
    resources = ["*"]
  }

  statement {
    sid    = "ECRPushSingleRepo"
    effect = "Allow"
    actions = [
      "ecr:BatchCheckLayerAvailability",
      "ecr:CompleteLayerUpload",
      "ecr:InitiateLayerUpload",
      "ecr:PutImage",
      "ecr:UploadLayerPart",
      "ecr:BatchGetImage",
      "ecr:GetDownloadUrlForLayer"
    ]
    resources = [aws_ecr_repository.incident_triage.arn]
  }
}

resource "aws_iam_role_policy" "kaniko_ecr_push" {
  name   = "ecr-push-single-repo"
  role   = aws_iam_role.kaniko_builder.id
  policy = data.aws_iam_policy_document.kaniko_ecr_push.json
}
