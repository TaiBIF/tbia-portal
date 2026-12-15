#SHELL := bash
#.ONESHELL:
#.SHELLFLAGS := -eu -o pipefail -c
#.DELETE_ON_ERROR:
#MAKEFLAGS += --warn-undefined-variables
#MAKEFLAGS += --no-builtin-rules

dev-up:
	docker compose up -d

dev-down:
	docker compose down

dev-build:
	docker compose build

stag-build:
	docker compose -f staging.yml build

stag-up:
	docker compose -f staging.yml up -d

stag-down:
	docker compose -f staging.yml down

prod-build:
	docker compose -f production.yml build

prod-up:
	docker compose -f production.yml up -d

prod-down:
	docker compose -f production.yml down

stag-restart:
	docker compose -f staging.yml restart web worker

prod-restart:
	docker compose -f production.yml restart web worker

stag-restart-nginx:
	docker compose -f staging.yml restart nginx-portal

prod-restart-nginx:
	docker compose -f production.yml restart nginx-portal

stag-logs:
	docker compose -f staging.yml logs -f --tail=100 web worker

prod-logs:
	docker compose -f production.yml logs -f --tail=100 web worker