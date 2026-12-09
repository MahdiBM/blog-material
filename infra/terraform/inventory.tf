resource "ansible_host" "bench" {
  name   = module.constants.inventory_host_name
  groups = [module.constants.inventory_group_name]

  variables = {
    ansible_host = aws_instance.bench.public_ip
    ansible_user = module.constants.ssh_user
  }
}
