#!/bin/sh
# Item 25 in the built WebUI against `serve.py --item25 --ui` after
# `item25_state.py`: New and Needs you in English and Chinese, desktop
# (1440×950) and mobile (390×844), with `agent-browser` (features/legacy-fill.md).
#   BROWSER=... ENDPOINT=http://127.0.0.1:31525 OUT=... probe_item25_ui.sh
set -eu
b() { $BROWSER "$@"; }
shot() { b screenshot "$OUT/$1.png" > /dev/null; b snapshot > "$OUT/$1.txt"; }
text() { printf '%s' "document.querySelector('$1')?.innerText ?? ''" | b eval --stdin; }
count() { printf '%s' "document.querySelectorAll('$1').length" | b eval --stdin; }
must() { printf '%s' "$1" | grep -q -- "$2" || { echo "FAIL: $3 (got: $1)"; exit 1; }; echo "PASS $3"; }
lang() { printf '%s' "localStorage.setItem('lang', '$1')" | b eval --stdin > /dev/null; b reload > /dev/null; b wait '[data-testid=tab-new]' > /dev/null; }
tab() { b scrollintoview "[data-testid=tab-$1]" > /dev/null; b click "[data-testid=tab-$1]" > /dev/null; sleep 1; }
size() { b set viewport "$1" "$2" > /dev/null; }
mkdir -p "$OUT"
b close > /dev/null 2>&1 || true
sleep 2

b open "$ENDPOINT/#/version-center" > /dev/null
size 1440 950
if b get url | grep -q /login; then
    b fill 'input[placeholder="username"]' admin > /dev/null
    b fill 'input[placeholder="password"]' adminadmin > /dev/null
    b find role button click --name Login > /dev/null
    b wait --url '**/bangumi' > /dev/null
    b open "$ENDPOINT/#/version-center" > /dev/null
fi
b wait '[data-testid=tab-new]' > /dev/null

for code in en zh-CN; do
    lang "$code"
    for view in desktop mobile; do
        if [ "$view" = desktop ]; then size 1440 950; else size 390 844; fi
        tab new
        b scrollintoview '[data-testid=extra-cut-note]' > /dev/null
        shot "$view-$code-01-new-extra-cut"
        tab attention
        b scrollintoview '[data-testid=what-now-fill]' > /dev/null
        shot "$view-$code-02-needs-you-missing-old-video"
        b scrollintoview '[data-testid=legacy-swap-3]' > /dev/null
        shot "$view-$code-03-needs-you-old-swap"
        tab history
        b scrollintoview '[data-testid=swap-superseded]' > /dev/null
        shot "$view-$code-04-history-superseded"
    done
done

lang en
size 1440 950
tab new
must "$(text '[data-testid=extra-cut-note]')" 'This is another cut from the same download' 'New says the waiting TV cut is another cut of a video that plays'
must "$(count '[data-testid=extra-cut-note]')" '^2$' 'E09 and E10 are both marked extra cuts'
must "$(text '[data-testid=bulk-shelve]')" 'Shelve 2 extra cuts' 'New offers to shelve both extra cuts at once'
b click '[data-testid=bulk-shelve]' > /dev/null
must "$(text '[data-testid=ledger-batch-bar]')" 'shelve 2' 'the batch holds two shelves'
b click '[data-testid=ledger-batch-apply]' > /dev/null
b wait '[data-testid=ledger-confirm-send]' > /dev/null
shot desktop-en-05-confirm-shelve
b click '[data-testid=ledger-confirm-send]' > /dev/null
b wait '[data-testid=ledger-results]' > /dev/null
b wait --fn "!document.querySelector('[data-testid=extra-cut-note]')" > /dev/null
shot desktop-en-06-new-after-shelve
echo 'PASS E09 and E10 left New with one send; their TV cuts are on .versions/'

tab attention
must "$(text '[data-testid=what-now-fill]')" 'Fill with this' 'Needs you explains what Fill does right on the card'
b find nth 1 '[data-testid=legacy-todo-12] [data-testid=pick-fill]' click > /dev/null
b click '[data-testid=ledger-batch-apply]' > /dev/null
b wait '[data-testid=ledger-confirm-send]' > /dev/null
shot desktop-en-07-needs-you-fill-asking
b click '[data-testid=ledger-confirm-send]' > /dev/null
b wait --text 'Filled. The other cuts of the same download went to .versions/.' > /dev/null
shot desktop-en-08-needs-you-filled
echo 'PASS E12 filled from Needs you; its TV cut shelved in the same click'

b scrollintoview '[data-testid=legacy-swap-3]' > /dev/null
b click '[data-testid=legacy-swap-3] [data-testid=swap-dismiss]' > /dev/null
must "$(text '[data-testid=swap-dismiss-asking]')" 'Nothing in PikPak is moved or deleted' 'leaving an old swap asks once and says nothing moves'
shot desktop-en-09-old-swap-dismiss-asking
b click '[data-testid=swap-dismiss-confirm]' > /dev/null
b wait --fn "!document.querySelector('[data-testid=legacy-swap-3]')" > /dev/null
shot desktop-en-10-needs-you-after
echo 'PASS swap #3 left Needs you'

size 390 844
lang zh-CN
tab attention
shot mobile-zh-CN-11-needs-you-after
tab history
shot mobile-zh-CN-12-history-after
echo 'ALL ITEM 25 UI CHECKS PASSED'
