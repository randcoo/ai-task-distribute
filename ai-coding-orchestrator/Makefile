# AI Coding Orchestrator - developer Makefile
#
# Prerequisites: docker, kubectl, a registry, and a running K8s cluster.
#
# Quick start:
#   make build       # build both images locally
#   make deploy      # apply manifests (you must have filled in real values)
#   make test        # run orchestrator unit tests (no cluster needed)

REGISTRY ?= ghe.local
ORCH_IMAGE ?= $(REGISTRY)/ai-coding-orchestrator:latest
WORKER_IMAGE ?= $(REGISTRY)/ai-coding-worker:latest

.PHONY: build push test deploy logs clean help

help:
	@echo "Targets:"
	@echo "  build    - build orchestrator + worker images locally"
	@echo "  push     - build and push both images to REGISTRY"
	@echo "  test     - run orchestrator unit tests (python)"
	@echo "  deploy   - apply deploy/k8s-manifests.yaml to the cluster"
	@echo "  logs     - tail orchestrator logs"
	@echo "  clean    - remove local build artifacts"

build:
	docker build -t $(ORCH_IMAGE) orchestrator/
	docker build -t $(WORKER_IMAGE) worker/

push: build
	docker push $(ORCH_IMAGE)
	docker push $(WORKER_IMAGE)

test:
	cd orchestrator && python -m tests.test_orchestrator
	cd orchestrator && python -m tests.test_job_spec

deploy:
	kubectl apply -f deploy/k8s-manifests.yaml

logs:
	kubectl -n ai-orchestrator logs -l app.kubernetes.io/name=ai-orchestrator -f

clean:
	rm -rf orchestrator/__pycache__
