# The homepage card's X/Y, offline

The rules are in `docs/agents/card-status.md`. Proving them needs PikPak errors on demand and a scan that hangs or fails, so this runs on the legacy-fill harness with `FakeDrive`. Do not run it against the dev stack.

Isolate and copy the checkout as in [legacy-fill.md](legacy-fill.md). Use a fresh server and working directory per run. `serve.py`'s docstring lists the `/__verify/cloud/...` controls; the probes in [`../offline/legacy-fill/`](../offline/legacy-fill/) hold the cases.

```bash
PYTHONPATH=<copy>/backend/src python serve.py 31700 --card-status
python probe_card_status.py 31700 card.jsonl                     # ALL CARD STATUS API CHECKS PASSED
PYTHONPATH=<copy>/backend/src python serve.py 31710 --card-status --ui <copy>/webui/dist
BROWSER=<confined agent-browser> ENDPOINT=http://127.0.0.1:31710 OUT=<dir> LANG_CODE=en VIEW=desktop FULL=1 sh probe_card_status_ui.sh
```

Run the UI probe again for desktop `zh-CN`, mobile `en` (`FULL=1`) and mobile `zh-CN`. `FULL=1` adds the page left open for several polls.
