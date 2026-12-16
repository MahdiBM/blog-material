.DEFAULT_GOAL := help
SHELL := /usr/bin/env bash

ARGS ?=

ansible_directory := infra/ansible
terraform_directory := infra/terraform
bootstrap_directory := $(terraform_directory)/bootstrap
bootstrap_variables_file := $(bootstrap_directory)/terraform.tfvars.json
terraform_cache_directory := $(CURDIR)/infra/.terraform
session_check_data_directory := $(terraform_cache_directory)/check/session
bootstrap_check_data_directory := $(terraform_cache_directory)/check/bootstrap
tflint_config := $(CURDIR)/$(terraform_directory)/.tflint.hcl
session_directory := $(CURDIR)/infra/.session
ssh_config := $(session_directory)/ssh_config
collections_stamp := $(ansible_directory)/.ansible/collections/.installed
session_stamp := $(terraform_directory)/.terraform/.initialized
aws_profile := mahdibm-materials

aws = mise x -- aws $(1) --profile $(aws_profile)
terraform := mise x -- terraform
tflint := mise x -- tflint
uv := mise x -- uv --directory $(ansible_directory)
ansible_playbook := $(uv) run --locked ansible-playbook

export ANSIBLE_EXECUTABLE := $(shell command -v bash)
export TF_PLUGIN_CACHE_DIR := $(terraform_cache_directory)/plugin-cache
export MISE_ACTIVATE_AGGRESSIVE := 1
unexport AWS_REGION AWS_DEFAULT_REGION

.PHONY: help install aws prepare-for-bootstrap check-quota list-machines bootstrap unbootstrap up extend sync ssh status down check check-terraform check-ansible
.PHONY: ansible-dependencies session-init plugin-cache list-machine-prices

supports_color = [[ -t $(1) && -z $${NO_COLOR:-} && $${TERM:-dumb} != dumb && $$(tput colors 2>/dev/null) -ge 8 ]]
error_colors = red='' cyan='' reset=''; \
	if $(call supports_color,2); then red=$$'\033[1;31m'; cyan=$$'\033[1;36m'; reset=$$'\033[0m'; fi
print_error = $(error_colors); printf '%s\n' >&2

help:
	@command_color='' reset=''; \
	if $(call supports_color,1); then command_color=$$'\033[1;36m'; reset=$$'\033[0m'; fi; \
	printf "$${command_color}%-44s$${reset}%s\n" \
		'make install' 'install the pinned tools with mise' \
		'make aws ARGS="..."' 'run the AWS CLI through mise with the $(aws_profile) profile' \
		"make aws ARGS='login'" 'sign in to AWS with the $(aws_profile) profile' \
		'make prepare-for-bootstrap' 'print AWS commands for quotas, access to Spot Instances and the cost tag' \
		'make check-quota' 'show vCPU quotas, request history and access to Spot Instances' \
		'make list-machines' 'compare EC2 instance types and prices (see `make list-machines ARGS=--help`)' \
		'make bootstrap' 'alerts and budget, once per account (infra/README.md)' \
		'make unbootstrap' 'remove the once-per-account setup after `make down`' \
		"make up ARGS='--type <type>'" 'create, set up and sync a benchmark instance (a Spot Instance by default)' \
		'    --hours <1-12> --market <name>' 'choose the session length and market (spot or on-demand)' \
		'    --zone <zone> --ssh-ip <ranges>' 'choose a zone and allow SSH from self-ip or comma-separated CIDRs' \
		'    --harden | --no-harden' 'apply OS and SSH hardening or skip it (default)' \
		'make up' 'resume setup of the existing instance, optionally with a new --ssh-ip' \
		"make extend ARGS='--additional-hours <n>'" 'show costs and move the deadline n hours later, at most 12 h left' \
		'make sync' 'copy the checkout again, uncommitted changes included' \
		'make ssh' 'a shell in ~/mahdibm-materials on the instance' \
		'make status' 'type, state, estimated and maximum session cost and time left' \
		'make down' 'destroy the instance, then check by tag that nothing is left' \
		'make check' 'lint and test Terraform and Ansible' \
		'make <target> ARGS="..."' 'pass extra arguments to the command (ssh uses -- before a remote command)'

plugin-cache:
	@mkdir -p "$(TF_PLUGIN_CACHE_DIR)"

ansible-dependencies: $(collections_stamp)

$(collections_stamp): $(addprefix $(ansible_directory)/,uv.lock pyproject.toml .python-version requirements.yml) .mise.toml mise.lock
	$(uv) sync --locked
	$(uv) run --locked ansible-galaxy collection install -r requirements.yml $(if $(filter ansible-dependencies,$(MAKECMDGOALS)),$(ARGS))
	@touch $@

session-init: $(session_stamp)

$(session_stamp): $(terraform_directory)/.terraform.lock.hcl $(wildcard $(terraform_directory)/*.tf $(terraform_directory)/modules/constants/*.tf) .mise.toml mise.lock | plugin-cache
	$(terraform) -chdir=$(terraform_directory) init -input=false -lockfile=readonly $(if $(filter session-init,$(MAKECMDGOALS)),$(ARGS))
	@touch $@

install:
	mise install --locked $(ARGS)

aws:
	@$(call aws,$(ARGS))

up extend sync status down: export BENCH_MAKE_TARGET = $@
up extend sync status down: export BENCH_MAKE_OVERRIDES := $(MAKEOVERRIDES)

prepare-for-bootstrap check-quota: ansible-dependencies
	@$(ansible_playbook) -i inventory/benchmark.yml playbooks/$@.yml $(ARGS)

list-machines:
	@./infra/list-machines.sh $(ARGS)

list-machine-prices: ansible-dependencies
	@$(ansible_playbook) -i inventory/benchmark.yml playbooks/machines.yml $(ARGS)

bootstrap unbootstrap: plugin-cache ansible-dependencies
	@if test "$@" = unbootstrap && test -e "$(session_directory)"; then $(print_error) "$${red}A session exists.$$reset Run $$cyan\`make down\`$$reset first."; exit 1; fi
	@test -f "$(bootstrap_variables_file)" || { $(print_error) "Copy $(bootstrap_directory)/terraform.tfvars.example.json to $${cyan}$(bootstrap_variables_file)$$reset and fill it in first."; exit 1; }
	@$(ansible_playbook) -i inventory/benchmark.yml playbooks/check-bootstrap.yml -e bootstrap_action=$@
	$(terraform) -chdir=$(bootstrap_directory) init -input=false -lockfile=readonly
	$(terraform) -chdir=$(bootstrap_directory) $(if $(filter unbootstrap,$@),destroy,apply) $(ARGS)

legacy_session_options := TYPE HOURS MARKET ZONE SSH_IP HARDEN ADDITIONAL_HOURS
ifneq ($(filter command,$(foreach option,$(legacy_session_options),$(origin $(option)))),)
up extend:
	$(error Pass session options in ARGS. `make $@ ARGS=--help` shows the available options)
else
up extend: $(if $(filter -h --help,$(firstword $(ARGS))),,ansible-dependencies session-init)
	@$(uv) run --locked python session.py $@ $(ARGS)
endif

sync: ansible-dependencies session-init
	@$(ansible_playbook) playbooks/sync.yml $(ARGS)

status: ansible-dependencies session-init
	@$(ansible_playbook) playbooks/status.yml $(ARGS)

down: ansible-dependencies session-init
	@$(ansible_playbook) playbooks/down.yml $(ARGS)

ssh:
	@test -f "$(ssh_config)" || { $(print_error) "$${red}Missing SSH configuration in this checkout.$$reset Run $$cyan\`make status\`$$reset to check for a session."; exit 1; }
	@set -- $(ARGS); \
	options=(); \
	while (( $$# )); do \
		if [[ $$1 == -- ]]; then shift; break; fi; \
		options+=("$$1"); \
		shift; \
	done; \
	ssh -F "$(ssh_config)" "$${options[@]}" bench "$$@" || { \
		status=$$?; \
		if [[ $$status == 255 ]]; then $(print_error) "Check $$cyan\`make status\`$$reset. If the local IP changed, run $$cyan\`make up ARGS='--ssh-ip self-ip'\`$$reset."; fi; \
		exit "$$status"; \
	}

check: check-terraform check-ansible

check-terraform: plugin-cache
	$(terraform) -chdir=$(terraform_directory) fmt -check -recursive
	$(tflint) --init --config=$(tflint_config)
	TF_DATA_DIR=$(session_check_data_directory) $(terraform) -chdir=$(terraform_directory) init -backend=false -input=false -lockfile=readonly
	TF_DATA_DIR=$(session_check_data_directory) $(terraform) -chdir=$(terraform_directory) validate -no-color
	TF_DATA_DIR=$(session_check_data_directory) $(terraform) -chdir=$(terraform_directory) test -no-color
	TF_DATA_DIR=$(session_check_data_directory) $(tflint) --no-color --chdir=$(terraform_directory) --config=$(tflint_config) $(ARGS)
	TF_DATA_DIR=$(bootstrap_check_data_directory) $(terraform) -chdir=$(bootstrap_directory) init -backend=false -input=false -lockfile=readonly
	TF_DATA_DIR=$(bootstrap_check_data_directory) $(terraform) -chdir=$(bootstrap_directory) validate -no-color
	TF_DATA_DIR=$(bootstrap_check_data_directory) $(terraform) -chdir=$(bootstrap_directory) test -no-color
	@set -e; \
	graph=$$(TF_WORKSPACE=check-bootstrap-graph TF_DATA_DIR=$(bootstrap_check_data_directory) $(terraform) -chdir=$(bootstrap_directory) graph); \
	last=$$(awk -F '"' ' \
		/^[[:space:]]*"/ { nodes[$$2] = 1 } \
		$$3 ~ /->/ { dependencies[$$4] = 1 } \
		END { for (node in nodes) if (!(node in dependencies)) print node }' <<< "$$graph"); \
	if [[ "$$last" != aws_sns_topic_policy.alerts ]]; then \
		$(error_colors); \
		printf 'Expected %saws_sns_topic_policy.alerts%s to be the only final bootstrap resource. Found:\n%s%s%s\n' \
			"$$cyan" "$$reset" "$$red" "$$last" "$$reset" >&2; \
		exit 1; \
	fi
	TF_DATA_DIR=$(bootstrap_check_data_directory) $(tflint) --no-color --chdir=$(bootstrap_directory) --config=$(tflint_config) $(ARGS)

check-ansible: ansible-dependencies
	ANSIBLE_CONFIG="$(CURDIR)/ansible.cfg" $(uv) run --locked ansible-lint inventory roles tasks $(ARGS)
	ANSIBLE_INVENTORY=inventory/benchmark.yml $(uv) run --locked ansible-lint $(ARGS)
	mise x -- uv run --project $(ansible_directory) --locked python -B -m unittest discover -s infra/tests
