terraform {
  required_providers {
    proxmox = {
      source = "bpg/proxmox"
    }
  }
}

variable "api_token" {
  type      = string
  sensitive = true
}

variable "vm_password" {
  type      = string
  sensitive = true
}

variable "endpoint" {
  type    = string
  default = "https://192.168.150.133:8006/"
}

variable "node_name" {
  type    = string
  default = "pve1"
}

variable "template_id" {
  type    = number
  default = 9000
}

variable "gateway" {
  type    = string
  default = "192.168.150.2"
}

variable "ssh_public_key_path" {
  type    = string
  default = "~/.ssh/paas_key.pub"
}

# Rempli automatiquement par l'interface web (fichier vms.auto.tfvars.json)
variable "vms" {
  type = map(object({
    vm_id  = number
    ip     = string
    cores  = number
    memory = number
    disk   = number
  }))
  default = {}
}

provider "proxmox" {
  endpoint  = var.endpoint
  api_token = var.api_token
  insecure  = true
}

resource "proxmox_virtual_environment_vm" "vm" {
  for_each = var.vms

  name      = each.key
  node_name = var.node_name
  vm_id     = each.value.vm_id
  started   = true

  # Clone lie (leger) du template Ubuntu cloud-init : economise l'espace disque
  clone {
    vm_id = var.template_id
    full  = false
  }

  agent {
    enabled = false
  }

  cpu {
    cores = each.value.cores
  }

  memory {
    dedicated = each.value.memory
  }

  disk {
    datastore_id = "local-lvm"
    interface    = "scsi0"
    size         = each.value.disk
  }

  network_device {
    bridge = "vmbr0"
  }

  vga {
    type = "std"
  }

  initialization {
    ip_config {
      ipv4 {
        address = "${each.value.ip}/24"
        gateway = var.gateway
      }
    }

    dns {
      servers = [var.gateway, "8.8.8.8"]
    }

    user_account {
      username = "ubuntu"
      password = var.vm_password
      keys     = [trimspace(file(pathexpand(var.ssh_public_key_path)))]
    }
  }
}
