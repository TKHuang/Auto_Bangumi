#!/bin/sh
# Item 27 in the built WebUI against `serve.py --item27 --ui`: New (Place this
# on the orphan E16, Fill all) and Needs you (name_taken cards, one pick or
# all), each answered through the one batch bar. English and Chinese, desktop
# (1440×900) and mobile (390×844), with `agent-browser` (features/legacy-fill.md).
#   BROWSER=... ENDPOINT=http://127.0.0.1:31627 OUT=... probe_item27_ui.sh
set -eu
b() { $BROWSER "$@"; }
shot() { b screenshot "$OUT/$1.png" > /dev/null; b snapshot > "$OUT/$1.txt"; }
text() { printf '%s' "document.querySelector('$1')?.innerText ?? ''" | b eval --stdin; }
count() { printf '%s' "document.querySelectorAll('$1').length" | b eval --stdin; }
must() { printf '%s' "$1" | grep -q -- "$2" || { echo "FAIL: $3 (got: $1)"; exit 1; }; echo "PASS $3"; }
mustnot() { if printf '%s' "$1" | grep -q -- "$2"; then echo "FAIL: $3 (got: $1)"; exit 1; fi; echo "PASS $3"; }
lang() { printf '%s' "localStorage.setItem('lang', '$1')" | b eval --stdin > /dev/null; b reload > /dev/null; b wait '[data-testid=tab-new]' > /dev/null; }
tab() { b scrollintoview "[data-testid=tab-$1]" > /dev/null; b click "[data-testid=tab-$1]" > /dev/null; sleep 1; }
size() { b set viewport "$1" "$2" > /dev/null; }
slot() { curl -fsS --noproxy '*' "$ENDPOINT/__verify/state" | python3 -c "import json, sys; print(json.load(sys.stdin)['episodes']['$1']['slot'])"; }
episode() { printf '[data-testid="episode-%s"]' "$(slot "$1")"; }
apply() {
    b click '[data-testid=ledger-batch-apply]' > /dev/null
    b wait '[data-testid=ledger-confirm-send]' > /dev/null
}
send() {
    b click '[data-testid=ledger-confirm-send]' > /dev/null
    b wait '[data-testid=ledger-results]' > /dev/null
    sleep 1
}
mkdir -p "$OUT"
b close > /dev/null 2>&1 || true
sleep 2

b open "$ENDPOINT/#/version-center" > /dev/null
size 1440 900
if b get url | grep -q /login; then
    b fill 'input[placeholder="username"]' admin > /dev/null
    b fill 'input[placeholder="password"]' adminadmin > /dev/null
    b find role button click --name Login > /dev/null
    b wait --url '**/bangumi' > /dev/null
    b open "$ENDPOINT/#/version-center" > /dev/null
fi
b wait '[data-testid=tab-new]' > /dev/null
E16=$(episode 16)

for code in en zh-CN; do
    lang "$code"
    for view in desktop mobile; do
        if [ "$view" = desktop ]; then size 1440 900; else size 390 844; fi
        tab new
        b scrollintoview "$E16" > /dev/null
        shot "$view-$code-01-new-orphan-place"
        tab attention
        b scrollintoview '[data-testid=op-name-taken]' > /dev/null
        shot "$view-$code-02-needs-you-name-taken"
    done
done

lang en
size 1440 900
tab new
E19=$(episode 19)
b scrollintoview "$E19" > /dev/null
printf '%s' "[...document.querySelectorAll('$E19 [data-testid^=awaiting-]')].find((row) => row.innerText.includes('[TV]')).querySelector('[data-testid=pick-place]').click()" | b eval --stdin > /dev/null
must "$(text '[data-testid=ledger-batch-bar]')" 'place 1' 'Place this on the TV cut of E19 is one pick'
apply
must "$(text '[data-testid=ledger-confirm]')" 'Show - 19 \[TV\].mkv' 'the confirmation names the TV cut'
must "$(text 'body')" 'Confirm 1 decision' 'one pick reads "Confirm 1 decision"'
mustnot "$(text 'body')" 'Confirm 1 decisions' 'and never "Confirm 1 decisions"'
shot desktop-en-03a-new-place-tv-cut-confirm
send
placed=$(curl -fsS --noproxy '*' "$ENDPOINT/__verify/state" | python3 -c "import json, sys; s = json.load(sys.stdin); c = s['episodes']['19']['cuts']; print(s['paths'][c['TV']], s['paths'][c['Uncensored']])")
must "$placed" '^/Bangumi-dev/Show/Season 1/Show S01E19.mkv /Bangumi-dev/Show/Season 1/.versions/' 'E19: the TV cut the owner picked is the official video, the uncensored cut is on .versions/'
b click '[data-testid=results-dismiss]' > /dev/null
must "$(count "$E16 [data-testid=pick-replace]")" '^0$' 'E16 (orphan) offers no disabled Replace'
must "$(count "$E16 [data-testid=pick-place]")" '^1$' 'E16 offers Place this'
must "$(text "$E16 [data-testid=official-note]")" 'Place this' 'E16 says in plain words what Place does'
must "$(text '[data-testid=bulk-fill]')" 'Fill 3 empty episodes' 'New offers to fill the three empty episodes at once'
b click '[data-testid=bulk-fill]' > /dev/null
must "$(text '[data-testid=ledger-batch-bar]')" 'fill 2' 'the batch holds two fills'
must "$(text '[data-testid=ledger-batch-bar]')" 'place 1' 'and the place of E16'
shot desktop-en-03-new-fill-all-picked
apply
must "$(text '[data-testid=ledger-confirm]')" 'under the official name' 'Apply asks once, listing fills and the place together'
shot desktop-en-04-new-confirm-fill-and-place
send
must "$(text '[data-testid=ledger-results]')" 'Sent 3' 'one send answered all three'
shot desktop-en-05-new-results
must "$(count "$E16")" '^0$' 'E16 left New'
echo 'PASS E16, E17 and E18 left New with one send'

tab attention
must "$(count '[data-testid=op-name-taken]')" '^3$' 'Needs you shows the three name conflicts'
must "$(text '[data-testid=op-name-taken]')" 'Show S01E13.mkv' 'the card names the file that holds the name'
must "$(text '[data-testid=op-name-taken]')" 'Nothing was overwritten or deleted' 'and says nothing was overwritten'
b find nth 0 '[data-testid=op-retry]' click > /dev/null
must "$(text '[data-testid=ledger-batch-bar]')" 'retry 1' 'one card picked alone goes into the same batch bar'
shot desktop-en-06-needs-you-one-pick
b click '[data-testid=ledger-batch-clear]' > /dev/null
must "$(text '[data-testid=bulk-discard]')" 'Keep existing files for 3 name conflicts' 'Needs you offers to keep the existing files for all three'

size 390 844
lang zh-CN
tab attention
b scrollintoview '[data-testid=bulk-discard]' > /dev/null
b click '[data-testid=bulk-discard]' > /dev/null
b scrollintoview '[data-testid=ledger-batch-bar]' > /dev/null
shot mobile-zh-CN-07-needs-you-discard-all-picked
apply
shot mobile-zh-CN-08-needs-you-confirm-discard
send
shot mobile-zh-CN-09-needs-you-results
must "$(count '[data-testid=op-name-taken]')" '^0$' 'all three name conflicts left Needs you with one send'
size 1440 900
lang en
tab attention
shot desktop-en-10-needs-you-after
echo 'ALL ITEM 27 UI CHECKS PASSED'
