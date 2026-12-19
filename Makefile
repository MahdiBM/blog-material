.DEFAULT_GOAL := help

ifeq ($(shell mise lock --check --silent && printf ok),)
$(error Could not verify mise.lock)
endif

SHELL := mise x -- bash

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

aws = aws $(1) --profile $(aws_profile)
uv := uv --directory $(ansible_directory)

export ANSIBLE_EXECUTABLE := $(shell command -v bash)
# Waiting on https://github.com/ansible/ansible/pull/88033:
export PYTHONWARNINGS ?= ignore:DSA is deprecated:UserWarning:ansible._internal._ssh._ssh_agent:17
export TF_PLUGIN_CACHE_DIR := $(terraform_cache_directory)/plugin-cache
unexport AWS_REGION AWS_DEFAULT_REGION TF_WORKSPACE

.PHONY: help install aws prepare-for-bootstrap check-quota list-machines bootstrap unbootstrap up extend sync ssh status down check check-terraform check-ansible
.PHONY: ansible-dependencies session-init plugin-cache list-machine-prices

shell_quote = '$(subst ','"'"',$(1))'

help:
	@./infra/scripts/help.sh $(call shell_quote,$(aws_profile))

plugin-cache:
	@mkdir -p "$(TF_PLUGIN_CACHE_DIR)"

ansible-dependencies: $(collections_stamp)

$(collections_stamp): $(addprefix $(ansible_directory)/,uv.lock pyproject.toml .python-version requirements.yml) .mise.toml mise.lock
	$(uv) sync --locked
	$(uv) run --locked ansible-galaxy collection install -r requirements.yml $(if $(filter ansible-dependencies,$(MAKECMDGOALS)),$(ARGS))
	@touch $@

session-init: $(session_stamp)

$(session_stamp): $(terraform_directory)/.terraform.lock.hcl $(wildcard $(terraform_directory)/*.tf $(terraform_directory)/modules/constants/*.tf) .mise.toml mise.lock | plugin-cache
	terraform -chdir=$(terraform_directory) init -input=false -lockfile=readonly $(if $(filter session-init,$(MAKECMDGOALS)),$(ARGS))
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
	terraform -chdir=$(terraform_directory) fmt -check -recursive
	tflint --init --config=$(tflint_config)
	TF_DATA_DIR=$(session_check_data_directory) terraform -chdir=$(terraform_directory) init -backend=false -input=false -lockfile=readonly
	TF_DATA_DIR=$(session_check_data_directory) terraform -chdir=$(terraform_directory) validate -no-color
	TF_WORKSPACE=default TF_DATA_DIR=$(session_check_data_directory) terraform -chdir=$(terraform_directory) test -no-color
	TF_WORKSPACE=arm.1-west TF_DATA_DIR=$(session_check_data_directory) terraform -chdir=$(terraform_directory) test -no-color
	TF_DATA_DIR=$(session_check_data_directory) tflint --no-color --chdir=$(terraform_directory) --config=$(tflint_config) $(ARGS)
	TF_DATA_DIR=$(bootstrap_check_data_directory) terraform -chdir=$(bootstrap_directory) init -backend=false -input=false -lockfile=readonly
	TF_DATA_DIR=$(bootstrap_check_data_directory) terraform -chdir=$(bootstrap_directory) validate -no-color
	TF_DATA_DIR=$(bootstrap_check_data_directory) terraform -chdir=$(bootstrap_directory) test -no-color
	@./infra/scripts/check-bootstrap-graph.sh $(call shell_quote,$(bootstrap_directory)) \
		$(call shell_quote,$(bootstrap_check_data_directory))
	TF_DATA_DIR=$(bootstrap_check_data_directory) tflint --no-color --chdir=$(bootstrap_directory) --config=$(tflint_config) $(ARGS)

check-ansible: ansible-dependencies
	ANSIBLE_CONFIG="$(CURDIR)/ansible.cfg" $(uv) run --locked ansible-lint inventory roles tasks $(ARGS)
	ANSIBLE_INVENTORY=inventory/benchmark.yml $(uv) run --locked ansible-lint $(ARGS)
	uv run --project $(ansible_directory) --locked python -B -m unittest discover -s infra/tests
