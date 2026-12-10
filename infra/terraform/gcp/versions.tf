terraform {
  required_version = ">= 1.5.0"

  required_providers {
    google = {
      source  = "hashicorp/google"
      version = "~> 7.0"
    }
  }
}

provider "google" {
  project = "content-exploration"
  region  = "us-west1"
  zone    = "us-west1-a"

  add_terraform_attribution_label = false
}
