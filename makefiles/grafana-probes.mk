GRAFANA_PROBE_FILE ?= $(HOME)/.monitoring-wsl/prometheus-targets/grafana-probes/grafana.prom
.PHONY: install-grafana-probes grafana-probes
install-grafana-probes:
	systemctl --user link "$(CURDIR)/systemd/grafana-probes.service"
	systemctl --user enable --now "$(CURDIR)/systemd/grafana-probes.timer"

grafana-probes:
	python3 scripts/grafana-probes.py
