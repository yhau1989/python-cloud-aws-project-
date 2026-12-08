variable "api_domain" {
  description = "Public hostname for the API (must live in hosted_zone_id)."
  type        = string
}

variable "hosted_zone_id" {
  type = string
}

output "alb_dns_name" {
  value = aws_lb.api.dns_name
}

output "api_url" {
  value = "https://${var.api_domain}"
}

output "ecr_repository_url" {
  value = aws_ecr_repository.api.repository_url
}

output "orders_table" {
  value = aws_dynamodb_table.orders.name
}

output "ingest_bucket" {
  value = aws_s3_bucket.ingest.id
}

output "aurora_endpoint" {
  value     = aws_rds_cluster.aurora.endpoint
  sensitive = true
}

output "redis_endpoint" {
  value     = aws_elasticache_replication_group.redis.primary_endpoint_address
  sensitive = true
}

output "jwt_secret_arn" {
  value = aws_secretsmanager_secret.jwt.arn
}
