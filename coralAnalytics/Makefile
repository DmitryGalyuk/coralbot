build:
	docker build -t coral-analytics-superset:latest -f superset/Dockerfile .
	docker build -t coral-analytics-importer:latest -f importer.Dockerfile .

deploy: build
	docker compose -f ~/.homeInfra/containers/coral/docker-compose.yml up -d