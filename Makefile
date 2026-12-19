.DEFAULT_GOAL := help
SHELL := /usr/bin/env bash

ARGS ?=

ansible_directory := infra/ansible
terraform_directory := infra/terraform
bootstrap_directory := $(terraform_directory)/bootstrap
terraform_cache_directory := $(CURDIR)/infra/.terraform
session_check_data_directory := $(terraform_cache_directory)/check/session
bootstrap_check_data_directory := $(terraform_cache_directory)/check/bootstrap
tflint_config := $(CURDIR)/$(terraform_directory)/.tflint.hcl
collections_stamp := $(ansible_directory)/.ansible/collections/.installed
session_stamp := $(terraform_directory)/.terraform/.initialized
aws_profile := mahdibm-materials

aws = mise x -- aws $(1) --profile $(aws_profile)
terraform := mise x -- terraform
tflint := mise x -- tflint
uv := mise x -- uv --directory $(ansible_directory)

export ANSIBLE_EXECUTABLE := $(shell command -v bash)
export TF_PLUGIN_CACHE_DIR := $(terraform_cache_directory)/plugin-cache
export MISE_ACTIVATE_AGGRESSIVE := 1
unexport AWS_REGION AWS_DEFAULT_REGION TF_WORKSPACE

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
		'make install' 'install the pinned tools and create infra/config.local.json if missing' \
		'make aws ARGS="..."' 'run the AWS CLI through mise with the $(aws_profile) profile' \
		"make aws ARGS='login'" 'sign in to AWS with the $(aws_profile) profile' \
		'make prepare-for-bootstrap' 'print AWS commands for Standard quotas, access to Spot Instances and cost tags' \
		'make check-quota' 'show Standard vCPU quotas, request history and access to Spot Instances' \
		'make list-machines' 'compare EC2 instance types and prices (see `make list-machines ARGS=--help`)' \
		'make bootstrap' 'set up alerts, the budget and prepared AMIs (see infra/README.md)' \
		'    -s, --ssh-ip <ranges>' 'allow SSH to AMI builders from self-ip or comma-separated CIDRs' \
		'make unbootstrap' 'remove AMIs, snapshots and shared resources after session cleanup' \
		"make up ARGS='-n <name> -t <type>'" 'create, set up and sync a new instance (Spot by default)' \
		"make up ARGS='-n <name>'" 'resume setup of an existing session' \
		'    -n, --name <name>' 'choose a session name, also used as the instance hostname' \
		'    -t, --type <type>' 'launch a new instance, omit to resume' \
		'    -H, --hours <1-30>' 'set the session length in hours (default 1)' \
		'    -m, --market <name>' 'choose spot (default) or on-demand' \
		'    -z, --zone <zone>' 'choose an availability zone' \
		'    -s, --ssh-ip <ranges>' 'allow SSH from self-ip or comma-separated CIDRs' \
		"make extend ARGS='-n <name> -H <hours>'" 'show costs and extend an existing session' \
		'    -H, --additional-hours <hours>' 'add whole hours, up to 30 h remaining' \
		"make sync ARGS='-n <name>'" 'copy the checkout again, uncommitted changes included' \
		"make ssh ARGS='-n <name>'" 'open a shell in ~/mahdibm-materials on the instance' \
		'make status' 'show costs and check AWS for untracked instances and disks' \
		"make status ARGS='-n <name>'" 'show one session, its hourly and scheduled costs and time left' \
		'make down' 'review and remove all benchmark sessions' \
		"make down ARGS='-n <name>'" 'remove one session or abandoned AMI builder and verify cleanup' \
		'make down ARGS=--all-sessions' 'remove all benchmark sessions without prompting' \
		'make check' 'lint and test Terraform and Ansible' \
		'make <target> ARGS="..."' 'put Ansible or Terraform options after -- (ssh uses -- before a remote command)'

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
	@$(uv) run --locked python -B config.py --init

aws:
	@$(call aws,$(ARGS))

list-machines:
	@./infra/list-machines.sh $(ARGS)

session_commands := up extend sync ssh status down
playbook_commands := prepare-for-bootstrap check-quota list-machine-prices

legacy_session_options := TYPE HOURS MARKET ZONE SSH_IP HARDEN ADDITIONAL_HOURS
ifneq ($(filter up extend,$(MAKECMDGOALS)),)
ifneq ($(filter command,$(foreach option,$(legacy_session_options),$(origin $(option)))),)
$(error Pass session options in ARGS. `make help` shows the available options)
endif
endif

$(session_commands): export BENCH_MAKE_TARGET = $@
$(session_commands): export BENCH_MAKE_OVERRIDES := $(MAKEOVERRIDES)
$(session_commands) $(playbook_commands) bootstrap unbootstrap: export BENCH_MAKE := $(MAKE)
$(session_commands) $(playbook_commands) bootstrap unbootstrap:
	@$(uv) run --locked python -B session.py $@ $(ARGS)

check: check-terraform check-ansible

check-terraform: plugin-cache
	$(terraform) -chdir=$(terraform_directory) fmt -check -recursive
	$(tflint) --init --config=$(tflint_config)
	TF_DATA_DIR=$(session_check_data_directory) $(terraform) -chdir=$(terraform_directory) init -backend=false -input=false -lockfile=readonly
	TF_DATA_DIR=$(session_check_data_directory) $(terraform) -chdir=$(terraform_directory) validate -no-color
	TF_WORKSPACE=default TF_DATA_DIR=$(session_check_data_directory) $(terraform) -chdir=$(terraform_directory) test -no-color
	TF_WORKSPACE=arm.1-west TF_DATA_DIR=$(session_check_data_directory) $(terraform) -chdir=$(terraform_directory) test -no-color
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
