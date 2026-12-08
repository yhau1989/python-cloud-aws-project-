variable "project" {
  description = "Short project slug used in every resource name."
  type        = string
  default     = "orderflow"
}

variable "environment" {
  description = "Deployment environment."
  type        = string
  validation {
    condition     = contains(["dev", "staging", "prod"], var.environment)
    error_message = "environment must be dev, staging or prod."
  }
}

variable "region" {
  type    = string
  default = "us-east-1"
}

variable "owner" {
  description = "Team or person accountable for the stack (shows up in cost reports)."
  type        = string
}

variable "cost_center" {
  type    = string
  default = "platform"
}

variable "vpc_cidr" {
  type    = string
  default = "10.42.0.0/16"
}

variable "api_image" {
  description = "ECR image URI for the API, including the immutable tag."
  type        = string
}

variable "api_desired_count" {
  type    = number
  default = 2
}

variable "api_cpu" {
  type    = number
  default = 512
}

variable "api_memory" {
  type    = number
  default = 1024
}

variable "batch_cpu" {
  type    = number
  default = 2048
}

variable "batch_memory" {
  type    = number
  default = 4096
}

variable "aurora_min_acu" {
  type    = number
  default = 0.5
}

variable "aurora_max_acu" {
  type    = number
  default = 4
}

variable "redis_node_type" {
  type    = string
  default = "cache.t4g.medium"
}

variable "log_retention_days" {
  type    = number
  default = 30
}

variable "allowed_ingress_cidrs" {
  description = "CIDRs allowed to reach the ALB. Keep tight; the ALB is internet-facing."
  type        = list(string)
  default     = ["0.0.0.0/0"]
}

variable "api_domain" {
  description = "Public hostname for the API (must be inside hosted_zone_id)."
  type        = string
}

variable "hosted_zone_id" {
  description = "Route 53 zone that owns api_domain."
  type        = string
}
