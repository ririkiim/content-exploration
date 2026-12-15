# __generated__ by Terraform
# Please review these resources and move them into your main configuration files.

# __generated__ by Terraform from "projects/content-exploration/zones/us-west1-a/disks/content-exploration"
resource "google_compute_disk" "boot" {

  lifecycle {
    prevent_destroy = true
  }

  architecture                          = null
  create_snapshot_before_destroy        = false
  create_snapshot_before_destroy_prefix = null
  deletion_policy                       = "DELETE"
  description                           = null
  enable_confidential_compute           = false
  image                                 = "https://www.googleapis.com/compute/v1/projects/ubuntu-os-cloud/global/images/ubuntu-2404-noble-amd64-v20261024"
  labels                                = {}
  licenses                              = ["https://www.googleapis.com/compute/v1/projects/ubuntu-os-cloud/global/licenses/ubuntu-2404-lts"]
  name                                  = "content-exploration"
  physical_block_size_bytes             = 4096
  project                               = "content-exploration"
  provisioned_iops                      = 0
  provisioned_throughput                = 0
  size                                  = 30
  snapshot                              = null
  source_disk                           = null
  source_instant_snapshot               = null
  source_storage_object                 = null
  storage_pool                          = null
  type                                  = "pd-standard"
  zone                                  = "us-west1-a"
  guest_os_features {
    type = "GVNIC"
  }
  guest_os_features {
    type = "IDPF"
  }
  guest_os_features {
    type = "SEV_CAPABLE"
  }
  guest_os_features {
    type = "SEV_LIVE_MIGRATABLE"
  }
  guest_os_features {
    type = "SEV_LIVE_MIGRATABLE_V2"
  }
  guest_os_features {
    type = "SEV_SNP_CAPABLE"
  }
  guest_os_features {
    type = "SNP_SVSM_CAPABLE"
  }
  guest_os_features {
    type = "TDX_CAPABLE"
  }
  guest_os_features {
    type = "UEFI_COMPATIBLE"
  }
  guest_os_features {
    type = "VIRTIO_SCSI_MULTIQUEUE"
  }
}

# __generated__ by Terraform
resource "google_compute_instance" "exploration" {

  lifecycle {
    prevent_destroy = true
    ignore_changes  = [metadata["ssh-keys"]]
  }

  allow_stopping_for_update  = null
  can_ip_forward             = false
  deletion_policy            = "DELETE"
  deletion_protection        = false
  description                = null
  desired_status             = null
  enable_display             = false
  hostname                   = null
  key_revocation_action_type = "NONE"
  labels                     = {}
  machine_type               = "e2-micro"
  metadata = {
    "enable-osconfig" = "TRUE"
  }
  metadata_startup_script = null
  name                    = "content-exploration"
  project                 = "content-exploration"
  resource_policies       = []
  tags                    = []
  zone                    = "us-west1-a"
  boot_disk {
    auto_delete                     = true
    device_name                     = "content-exploration"
    disk_encryption_key_raw         = null # sensitive
    disk_encryption_key_rsa         = null # sensitive
    disk_encryption_service_account = null
    force_attach                    = false
    guest_os_features               = ["VIRTIO_SCSI_MULTIQUEUE", "SEV_CAPABLE", "SEV_SNP_CAPABLE", "SEV_LIVE_MIGRATABLE", "SEV_LIVE_MIGRATABLE_V2", "SNP_SVSM_CAPABLE", "IDPF", "TDX_CAPABLE", "UEFI_COMPATIBLE", "GVNIC"]
    interface                       = null
    mode                            = "READ_WRITE"
    source                          = "https://www.googleapis.com/compute/v1/projects/content-exploration/zones/us-west1-a/disks/content-exploration"
    initialize_params {
      architecture                = "X86_64"
      enable_confidential_compute = false
      image                       = "https://www.googleapis.com/compute/v1/projects/ubuntu-os-cloud/global/images/ubuntu-2404-noble-amd64-v20261024"
      labels                      = {}
      provisioned_iops            = 0
      provisioned_throughput      = 0
      replica_zones               = []
      resource_manager_tags       = {}
      resource_policies           = []
      size                        = 30
      storage_pool                = null
      type                        = "pd-standard"
    }
  }
  confidential_instance_config {
    confidential_instance_type  = null
    enable_confidential_compute = false
  }
  network_interface {
    internal_ipv6_prefix_length = 0
    network                     = "https://www.googleapis.com/compute/v1/projects/content-exploration/global/networks/default"
    network_ip                  = "10.138.0.2"
    nic_type                    = null
    queue_count                 = 0
    stack_type                  = "IPV4_ONLY"
    subnetwork                  = "https://www.googleapis.com/compute/v1/projects/content-exploration/regions/us-west1/subnetworks/default"
    subnetwork_project          = "content-exploration"
    access_config {
      nat_ip                 = "34.82.64.21"
      network_tier           = "PREMIUM"
      public_ptr_domain_name = null
    }
  }
  reservation_affinity {
    type = "ANY_RESERVATION"
  }
  scheduling {
    automatic_restart           = true
    availability_domain         = 0
    host_error_timeout_seconds  = 0
    instance_termination_action = null
    min_node_cpus               = 0
    on_host_maintenance         = "MIGRATE"
    preemptible                 = false
    provisioning_model          = "STANDARD"
    termination_time            = null
  }
  service_account {
    email  = "904783797420-compute@developer.gserviceaccount.com"
    scopes = ["https://www.googleapis.com/auth/devstorage.read_only", "https://www.googleapis.com/auth/logging.write", "https://www.googleapis.com/auth/monitoring.write", "https://www.googleapis.com/auth/service.management.readonly", "https://www.googleapis.com/auth/servicecontrol", "https://www.googleapis.com/auth/trace.append"]
  }
  shielded_instance_config {
    enable_integrity_monitoring = true
    enable_secure_boot          = false
    enable_vtpm                 = true
  }
}
