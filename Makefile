# GuardRails deployment helpers.  Run `make` for the available targets.
SHELL := /bin/bash

SUDO := $(shell if [ "$$(id -u)" -eq 0 ]; then :; else printf 'sudo '; fi)
INSTALL := $(SUDO)./install.sh
ARGS ?=
PROFILE ?= full
PYTHON ?= $(if $(wildcard .venv/bin/python),.venv/bin/python,python3)

.DEFAULT_GOAL := help
.PHONY: help install update configure doctor status logs restart backup restore \
	test wine mt5-template mobile uninstall

help:
	@printf '%s\n' \
		'GuardRails' \
		'' \
		'  make install       Full install (PROFILE=full|backend|ctrader, ARGS=...)' \
		'  make update        Pull code, install deps, rebuild PWA, restart' \
		'  make configure     Edit .env and restart the backend' \
		'  make doctor        Read-only health checks' \
		'  make status        Service and MT5 instance status' \
		'  make logs          Follow logs (UNIT=guardrails-mt5@123)' \
		'  make restart       Restart backend and cTrader connector' \
		'  make backup        Backup DB/.env (DEST=/path)' \
		'  make restore       Restore backup (FILE=/path/to.tar.gz)' \
		'  make test          Run the Python unit tests' \
		'  make wine          Build Wine Staging' \
		'  make mt5-template  Build/replace the pristine MT5 template' \
		'  make mobile        Build the PWA' \
		'  make uninstall     Remove units (ARGS="--purge" to delete data)' \
		'' \
		'Examples:' \
		'  make install PROFILE=backend' \
		'  make install ARGS="--no-mobile --non-interactive"' \
		'  make restore FILE=/var/backups/guardrails/guardrails-....tar.gz' \
		'  make uninstall ARGS="--purge"' \
		''

install:
	$(INSTALL) install --profile $(PROFILE) $(ARGS)

update:
	$(INSTALL) update $(ARGS)

configure:
	$(INSTALL) configure $(ARGS)

doctor:
	$(INSTALL) doctor $(ARGS)

status:
	$(INSTALL) status $(ARGS)

logs:
	$(INSTALL) logs $(if $(UNIT),$(UNIT)) $(ARGS)

restart:
	$(INSTALL) restart $(ARGS)

backup:
	$(INSTALL) backup $(if $(DEST),$(DEST)) $(ARGS)

restore:
	@test -n "$(FILE)" || { echo 'usage: make restore FILE=/path/to/backup.tar.gz' >&2; exit 2; }
	$(INSTALL) restore "$(FILE)" $(ARGS)

test:
	$(PYTHON) -m unittest discover -v

wine:
	$(INSTALL) wine $(ARGS)

mt5-template:
	$(INSTALL) mt5-template $(ARGS)

mobile:
	$(INSTALL) mobile $(ARGS)

uninstall:
	$(INSTALL) uninstall $(ARGS)
