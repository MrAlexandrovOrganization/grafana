.PHONY: install-vpn-watchdog vpn-watchdog recover-vpn
install-vpn-watchdog:
	systemctl --user link "$(CURDIR)/systemd/grafana-vpn-watchdog.service"
	systemctl --user enable --now "$(CURDIR)/systemd/grafana-vpn-watchdog.timer"

vpn-watchdog:
	flock -n -E 0 "$(GRAFANA_LIFECYCLE_LOCK)" python3 scripts/vpn-watchdog.py

# The watchdog holds the lifecycle lock for this target.
recover-vpn:
	$(DOCKER_COMPOSE) up -d --no-build --pull never --force-recreate --wait --wait-timeout 90 grafana-tailnet grafana
