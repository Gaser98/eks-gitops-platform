output "cluster_name" {
  description = "EKS cluster name"
  value       = module.eks.cluster_name
}

output "cluster_endpoint" {
  description = "EKS cluster API endpoint"
  value       = module.eks.cluster_endpoint
}

output "cluster_version" {
  description = "EKS Kubernetes version"
  value       = module.eks.cluster_version
}

output "vpc_id" {
  description = "VPC ID"
  value       = module.vpc.vpc_id
}

output "ecr_repository_url" {
  description = "ECR repository URL for incident-triage"
  value       = aws_ecr_repository.incident_triage.repository_url
}

output "incident_triage_role_arn" {
  description = "IRSA IAM Role ARN for the incident-triage ServiceAccount"
  value       = aws_iam_role.incident_triage.arn
}

output "kaniko_builder_role_arn" {
  description = "IRSA IAM Role ARN for the in-cluster Kaniko image builder"
  value       = aws_iam_role.kaniko_builder.arn
}

output "configure_kubectl" {
  description = "Command to configure kubectl for this EKS cluster"
  value       = "aws eks update-kubeconfig --region ${var.aws_region} --name ${module.eks.cluster_name}"
}
