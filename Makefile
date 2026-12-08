PY := backend/.venv/bin/python
PIP := backend/.venv/bin/pip

.PHONY: install share bootstrap bulk metadata daily derive derive-all cover quotes export agent-data dev api web build test clean status regress audit audit-filings

install:                       ## set up both workspaces
	python3 -m venv backend/.venv
	$(PIP) install -q -r backend/requirements.txt
	cd web && npm install

bootstrap:                     ## derive snapshots from raw facts already cached (no network)
	cd backend && .venv/bin/python -m screener.engine.sync bootstrap

bulk:                          ## first full load: one 1.4GB download instead of 4,000 requests
	cd backend && .venv/bin/python -m screener.engine.sync bulk

metadata:                      ## sector + exchange from SEC's submissions archive
	cd backend && .venv/bin/python -m screener.engine.sync metadata

daily:                         ## catch up: refetch only companies that filed since last sync
	cd backend && .venv/bin/python -m screener.engine.sync daily

derive:                        ## recompute dashboard-eligible snapshots (no refetch)
	cd backend && .venv/bin/python -m screener.engine.sync derive

derive-all:                    ## recompute every cached snapshot, including deferred filers
	cd backend && .venv/bin/python -m screener.engine.sync derive --all-snapshots

cover:                         ## read each filing's cover: which security the ticker prices
	cd backend && .venv/bin/python -m screener.engine.sync cover

quotes:                        ## refresh every universe quote using stored histories
	cd backend && .venv/bin/python -m screener.engine.sync quotes

export:                        ## write dashboard.json (adds live prices)
	cd backend && .venv/bin/python -m screener.engine.sync export

agent-data:                    ## Parquet tables and data guide of the active release, for the agent
	cd backend && .venv/bin/python -m screener.agent_data.export $(ARGS)

audit:                         ## check every displayed number against the filing it came from
	cd backend && .venv/bin/python -m screener.checks.audit $(ARGS)

audit-filings:                 ## ...and against the statements the company published (network)
	cd backend && .venv/bin/python -m screener.checks.audit --filings $(ARGS)

regress:                       ## diff every number against the shipped payload after an engine change
	cd backend && .venv/bin/python -m screener.checks.regress $(ARGS)

verify-coverage:               ## prove the sampled companies hide no unread material facts
	cd backend && .venv/bin/python -m screener.checks.coverage

status:
	cd backend && .venv/bin/python -m screener.engine.sync status

api:                           ## API only, port 8000
	cd backend && .venv/bin/uvicorn screener.api.app:app --reload

web:                           ## Vite dev server, proxies to the API
	cd web && npm run dev

build:                         ## build the SPA into the API package
	cd web && npm run build

share:                         ## expose the dashboard through an ngrok tunnel
	./share.sh

dev:                           ## everything: API + Vite together
	$(MAKE) -j2 api web

test:                          ## python + web tests
	cd backend && .venv/bin/pytest -q
	cd web && npm test --silent

clean:
	rm -rf backend/screener/static/ui web/node_modules web/dist
