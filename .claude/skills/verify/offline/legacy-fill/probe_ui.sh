#!/bin/sh
# The legacy-fill cases in the built WebUI against `serve.py --ui`, desktop
# and mobile (features/legacy-fill.md). BROWSER is an agent-browser command
# confined to the sandbox; ENDPOINT the fixture server; OUT the evidence dir.
#   BROWSER=... ENDPOINT=http://127.0.0.1:31521 OUT=... probe_ui.sh
set -eu
b() { $BROWSER "$@"; }
control() { curl -fsS --noproxy '*' -X POST "$ENDPOINT/__verify/$1/$2" > /dev/null; }
shot() { b screenshot "$OUT/$1.png" > /dev/null; b snapshot > "$OUT/$1.txt"; }
attr() { printf '%s' "document.querySelector('$1')?.getAttribute('$2') ?? 'none'" | b eval --stdin; }
text() { printf '%s' "document.querySelector('$1')?.innerText ?? ''" | b eval --stdin; }
must() { printf '%s' "$1" | grep -q -- "$2" || { echo "FAIL: $3 (got: $1)"; exit 1; }; echo "PASS $3"; }
episode() { printf '[data-testid="episode-%s"]' "$1"; }
results() { text '[data-testid=ledger-results]'; }
# Every answer is a pick: Apply asks once (ledger-confirm), then sends the batch.
apply() {
    b click '[data-testid=ledger-batch-apply]' > /dev/null
    b wait '[data-testid=ledger-confirm-send]' > /dev/null
}
send() {
    b click '[data-testid=ledger-confirm-send]' > /dev/null
    b wait '[data-testid=ledger-results]' > /dev/null
}
fill() {
    b find nth "$2" "$(episode "$1") [data-testid=pick-fill]" click > /dev/null
    apply
}
confirm() { send; }
# The results show an answer before the page has read its card again.
reason() { b wait --fn "document.querySelector('[data-testid=op-reason]')?.innerText.includes('$1')" > /dev/null; }
retry() {
    b find nth 0 '[data-testid=op-retry]' click > /dev/null
    apply
    send
}
mkdir -p "$OUT"
b close > /dev/null 2>&1 || true
sleep 2

b open "$ENDPOINT/#/version-center" > /dev/null
b set viewport 1440 950 > /dev/null
if b get url | grep -q /login; then
    b fill 'input[placeholder="username"]' admin > /dev/null
    b fill 'input[placeholder="password"]' adminadmin > /dev/null
    b find role button click --name Login > /dev/null
    b wait --url '**/bangumi' > /dev/null
    b open "$ENDPOINT/#/version-center" > /dev/null
fi
b wait "$(episode 1) [data-testid=pick-fill]" > /dev/null

fill 1 0
shot desktop-01-confirm-e01-tv
must "$(text '[data-testid=ledger-confirm]')" 'under the official name' 'E01 asks once before it puts only the picked video in place'
confirm
b wait --text 'Filled. The other cuts of the same download went to .versions/.' > /dev/null
shot desktop-02-filled-e01
echo 'PASS E01 filled'

b scrollintoview "$(episode 3)" > /dev/null
must "$(text "$(episode 3) [data-testid=fill-subtitle-block]")" 'Show S01E03.eng.srt' 'E03 names the old subtitle'
must "$(text "$(episode 3) [data-testid=fill-subtitle-block]")" 'never moves or deletes' 'E03 says the subtitle is left alone'
must "$(attr "$(episode 3) [data-testid=pick-fill]" disabled)" '^""$' 'E03 fill is disabled'
shot desktop-03-old-subtitle-blocks-e03

b scrollintoview "$(episode 4)" > /dev/null
control refuse-move 4
fill 4 0
confirm
b wait --fn "document.querySelector('[data-testid=ledger-results]')?.innerText.includes('Stopped')" > /dev/null
must "$(results)" 'Stopped' 'E04 stops for the owner after the refused move'
control swap-seasons 4
b reload > /dev/null
b wait '[data-testid=tab-attention]' > /dev/null
b click '[data-testid=tab-attention]' > /dev/null
b wait '[data-testid=op-retry]' > /dev/null
b scrollintoview '[data-testid=op-retry]' > /dev/null
retry
reason 'Filling the empty official place is paused'
must "$(text '[data-testid=op-reason]')" 'renamed, moved, or the rule changed' 'E04 retry after the rename says why it paused'
shot desktop-04-retry-paused-season-changed

b set viewport 390 844 > /dev/null
b reload > /dev/null
b wait --text 'Show S01E03' > /dev/null
b scrollintoview "$(episode 3) [data-testid=fill-subtitle-block]" > /dev/null
shot mobile-01-old-subtitle-blocks-e03
b click '[data-testid=tab-attention]' > /dev/null
b wait '[data-testid=op-reason]' > /dev/null
b scrollintoview '[data-testid=op-reason]' > /dev/null
shot mobile-02-retry-paused-season-changed
must "$(text '[data-testid=op-reason]')" 'Filling the empty official place is paused' 'mobile shows the paused fill'

control swap-seasons 4
b set viewport 1440 950 > /dev/null
b reload > /dev/null
b wait '[data-testid=tab-attention]' > /dev/null
b click '[data-testid=tab-attention]' > /dev/null
b wait '[data-testid=op-retry]' > /dev/null
retry
b wait --fn "!document.querySelector('[data-testid=op-retry]')" > /dev/null
shot desktop-05-same-season-retry-done
echo 'PASS E04 same-season retry after the folder was put back'

needs_owner_op() {
    curl -fsS --noproxy '*' "$ENDPOINT/__verify/state" |
        python3 -c 'import json, sys; print([o["id"] for o in json.load(sys.stdin)["ops"] if o["state"] == "needs_owner"][-1])'
}

control refuse-folder 10
b reload > /dev/null
b wait '[data-testid=tab-new]' > /dev/null
b click '[data-testid=tab-new]' > /dev/null
b wait "$(episode 10) [data-testid=pick-fill]" > /dev/null
b scrollintoview "$(episode 10)" > /dev/null
fill 10 0
confirm
sleep 2
control swap-seasons 0
control recover 0
b reload > /dev/null
b wait '[data-testid=tab-attention]' > /dev/null
b click '[data-testid=tab-attention]' > /dev/null
b wait '[data-testid=op-reason]' > /dev/null
b scrollintoview '[data-testid=op-reason]' > /dev/null
must "$(text '[data-testid=op-reason]')" 'Filling the empty official place is paused' 'E10 a planned fill paused before it made any folder'
shot desktop-06-planned-fill-paused-before-folder
control swap-seasons 0
retry
b wait --fn "!document.querySelector('[data-testid=op-retry]')" > /dev/null
echo 'PASS E10 retried in the same season once the folder was put back'

control refuse-move 11
b reload > /dev/null
b wait '[data-testid=tab-new]' > /dev/null
b click '[data-testid=tab-new]' > /dev/null
b wait "$(episode 11) [data-testid=pick-fill]" > /dev/null
b scrollintoview "$(episode 11)" > /dev/null
fill 11 0
confirm
b wait --fn "document.querySelector('[data-testid=ledger-results]')?.innerText.includes('Stopped')" > /dev/null
control drop-scope "$(needs_owner_op)"
control swap-seasons 0
b reload > /dev/null
b wait '[data-testid=tab-attention]' > /dev/null
b click '[data-testid=tab-attention]' > /dev/null
b wait '[data-testid=op-retry]' > /dev/null
retry
reason 'stopped for good'
b scrollintoview '[data-testid=op-reason]' > /dev/null
must "$(text '[data-testid=op-reason]')" 'did not keep the Season folder' 'E11 a fill with no approved scope says it stopped for good'
shot desktop-07-fill-scope-missing
b set viewport 390 844 > /dev/null
b reload > /dev/null
b wait '[data-testid=tab-attention]' > /dev/null
b click '[data-testid=tab-attention]' > /dev/null
b wait '[data-testid=op-reason]' > /dev/null
b scrollintoview '[data-testid=op-reason]' > /dev/null
must "$(text '[data-testid=op-reason]')" 'stopped for good' 'mobile shows the fill with no approved scope'
shot mobile-03-fill-scope-missing
control swap-seasons 0
echo 'ALL UI CHECKS PASSED'
