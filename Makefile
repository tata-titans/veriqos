# VeriQoS - short commands. Everything here runs inside the Ubuntu VM (or the router laptop).
# `make help` lists them. Tests need sudo because they build network namespaces.
PY := python3
RUN := sudo $(PY) run_experiment.py

help:
	@echo "make setup        install tools + self-test (once)"
	@echo "make test         offline unit tests (no sudo, 2 s)"
	@echo "make demo         5-minute demo: normal router vs VeriQoS on a speed drop + one self-check rollback"
	@echo "make quick        1 run of EVERY test (about 35 min) - checks the whole kit works"
	@echo "make evidence     the full numbers for the deck: 10 runs of the main tests (about 4.5 h, run overnight)"
	@echo "make call_dl | household | drop | rollback | intent | detect | detect_late | crash | drop6 | h2h | realmode"
	@echo "make evaluate     the Evaluator page: the brief's 3 tests from a browser (LAB), see docs/EVALUATOR.md"
	@echo "make reset        remove the lab network if a test was interrupted"

setup:
	sudo ./setup.sh

test:
	$(PY) -m unittest discover -s tests -v

demo:
	$(RUN) drop --quick --modes fifo veriqos
	$(RUN) rollback --repeats 1

quick:
	for s in household rollback detect detect_late crash drop6 realmode; do $(RUN) $$s --quick || exit 1; done
	@[ -f third_party/cake-autorate/cake-autorate.sh ] && $(RUN) h2h --quick || echo "h2h skipped: run ./tools/get_cake_autorate.sh"

evidence:
	$(RUN) household
	$(RUN) detect
	$(RUN) detect_late
	$(RUN) crash --repeats 5
	$(RUN) rollback
	$(RUN) drop6 --repeats 5
	@[ -f third_party/cake-autorate/cake-autorate.sh ] && $(RUN) h2h || echo "h2h skipped: run ./tools/get_cake_autorate.sh"

household call_dl drop rollback intent detect detect_late crash drop6 h2h realmode guard greedy greedy_up classify idle:
	$(RUN) $@ $(ARGS)

evaluate:
	sudo ./evaluate.sh

reset:
	sudo ./lab.sh down

.PHONY: help setup test demo quick evidence evaluate reset household call_dl drop rollback intent detect detect_late crash drop6 h2h realmode guard greedy greedy_up classify idle
