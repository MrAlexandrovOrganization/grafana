DOCKER_COMPOSE_BASE = docker compose --project-directory "$(CURDIR)"
include makefiles/compose.mk
DOCKER_COMPOSE = docker compose --project-directory "$(CURDIR)" $(COMPOSE_FLAGS)
DOCKER ?= docker
GRAFANA_LIFECYCLE_LOCK = .grafana-lifecycle.lock
ifeq ($(shell uname -s),Linux)
GRAFANA_LIFECYCLE = flock "$(GRAFANA_LIFECYCLE_LOCK)"
endif
NETS = prometheus-net loki-net jaeger-net grafana-datasources-net caddy-grafana-net

TEMPLATE_VARS = $${TELEGRAM_BOT_TOKEN} $${TELEGRAM_CHAT_ID}

-include .env
export
include makefiles/versions.mk

render:
	@find templates -name '*.tpl.yml' | while read tpl; do \
		out="provisioning/$${tpl#templates/}"; \
		out="$${out%.tpl.yml}.yml"; \
		mkdir -p "$$(dirname "$$out")"; \
		envsubst '$(TEMPLATE_VARS)' < "$$tpl" > "$$out"; \
		echo "rendered $$out"; \
		done

up: render init
	$(GRAFANA_LIFECYCLE) $(DOCKER_COMPOSE) up -d

init: network directories config-permissions

config-permissions:
	chmod a+r provisioning/alerting/rules.yml

network:
	@for n in $(NETS); do \
		if $(DOCKER) network inspect $$n >/dev/null 2>&1; then \
			echo "network $$n already exists"; \
		else \
			$(DOCKER) network create $$n --opt com.docker.network.driver.mtu=1376; \
		fi; \
	done

directories:
	@install -d -m 0755 "$(MONITORING_DATA_DIR)/grafana-dashboards"
	@mkdir -p $(MONITORING_DATA_DIR)/grafana-datasources
	@cp ./provisioning/datasources/*.yaml $(MONITORING_DATA_DIR)/grafana-datasources/
	@install -m 0644 ./dashboards/*.json "$(MONITORING_DATA_DIR)/grafana-dashboards/"

down:
	$(GRAFANA_LIFECYCLE) $(DOCKER_COMPOSE) down

logs:
	$(DOCKER_COMPOSE) logs -f

.PHONY: render up down logs init network directories config-permissions

.PHONY: versions config-check
versions:
	@$(foreach v,$(VERSION_VARS),printf '%s=%s\n' '$(v)' '$($(v))';)
config-check:
	$(DOCKER_COMPOSE) --env-file /dev/null config --quiet --no-env-resolution

include makefiles/ci-deploy.mk

.PHONY: check
check: config-check test

# Read-only validation of every tracked Compose combination, without runtime secrets.
.PHONY: compose-layout-check
compose-layout-check:
	$(DOCKER_COMPOSE_BASE) --env-file /dev/null -f compose/docker-compose.yml --profile '*' config --no-interpolate --no-env-resolution --quiet

check: compose-layout-check

include makefiles/observability.mk

include makefiles/vpn-watchdog.mk

include makefiles/grafana-probes.mk
