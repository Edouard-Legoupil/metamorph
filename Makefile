include .env

up:
	podman compose up --build

down:
	podman compose down

logs:
	podman compose logs -f

migrate:
	podman compose exec backend python -m app.db.migrate upgrade

migrate-status:
	podman compose exec backend python -m app.db.migrate status

migrate-list:
	podman compose exec backend python -m app.db.migrate list

shell-backend:
	podman compose exec backend bash

shell-frontend:
	podman compose exec frontend bash

ps:
	podman compose ps

restart:
	podman compose restart
