.PHONY: run stop clean demo trigger test logs

# ─────────────────────────────────────────────
# Start all services
# ─────────────────────────────────────────────
run:
	@echo "Starting Ship Happens..."
	docker compose up --build -d
	@echo ""
	@echo "  Demo app  → http://localhost:3000"
	@echo "  Backend   → http://localhost:8000"
	@echo "  API docs  → http://localhost:8000/docs"
	@echo ""
	@echo "Open the demo app, skip the address step, and click Place Order."
	@echo "Or run 'make trigger' to inject a pre-built failure envelope."

# ─────────────────────────────────────────────
# Stop services
# ─────────────────────────────────────────────
stop:
	docker compose down

# ─────────────────────────────────────────────
# Stop and delete all data
# ─────────────────────────────────────────────
clean:
	docker compose down -v --remove-orphans

# ─────────────────────────────────────────────
# Inject the seeded failure and watch the loop
# ─────────────────────────────────────────────
trigger:
	@echo "Injecting seeded failure envelope..."
	docker compose exec backend python -m app.demo

# ─────────────────────────────────────────────
# Run the backend unit + integration tests
# ─────────────────────────────────────────────
test:
	docker compose exec backend python -m pytest tests/ -v

# ─────────────────────────────────────────────
# Tail logs from all services
# ─────────────────────────────────────────────
logs:
	docker compose logs -f

# ─────────────────────────────────────────────
# Tail backend logs only
# ─────────────────────────────────────────────
logs-backend:
	docker compose logs -f backend

# ─────────────────────────────────────────────
# Reset demo app source to original state
# (reverts any repair patches applied during a demo run)
# ─────────────────────────────────────────────
reset:
	git checkout -- demo-app/src/
	@echo "Demo app source reset to original state."
