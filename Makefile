.PHONY: monitoring-up monitoring-down monitoring-port-fwd validate-live scenario-snapshot scenario-inject scenario-revert scenario-status scenario-reset-all app-port-fwd

monitoring-up:
	./scripts/monitoring_up.sh

monitoring-down:
	./scripts/monitoring_down.sh

monitoring-port-fwd:
	./scripts/monitoring_port_forward.sh

validate-live:
	./scripts/validate_live.sh all

scenario-snapshot:
	./incident-investigation-lab/scenarios/run.sh snapshot

scenario-inject:
	@if [ -n "$(S)" ]; then \
		./incident-investigation-lab/scenarios/run.sh "$(S)" inject; \
	else \
		./incident-investigation-lab/scenarios/run.sh; \
	fi

scenario-revert:
	@if [ -n "$(S)" ]; then \
		./incident-investigation-lab/scenarios/run.sh "$(S)" revert; \
	else \
		./incident-investigation-lab/scenarios/run.sh; \
	fi

scenario-status:
	./incident-investigation-lab/scenarios/run.sh status

scenario-reset-all:
	./incident-investigation-lab/scenarios/run.sh all-revert

app-port-fwd:
	kubectl port-forward svc/frontend 8081:80