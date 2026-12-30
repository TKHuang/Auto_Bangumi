#!/bin/sh
# A rejected version PikPak does not trash, in the built WebUI against a fresh
# `serve.py --removals --ui`: the owner rejects the 2160p of E03, PikPak refuses
# the trash, so the reject stops under Needs you; the owner gives it up and
# reads where the file stays. The episode asks nothing more, and the file is
# under Left in the inbox as the owner's. English and Chinese, desktop
# (1440×900) and mobile (390×844), with `agent-browser` (features/legacy-fill.md).
#   BROWSER=... ENDPOINT=http://127.0.0.1:31711 OUT=... probe_reject_ui.sh
set -eu
b() { $BROWSER "$@"; }
shot() { b screenshot "$OUT/$1.png" > /dev/null; b snapshot > "$OUT/$1.txt"; }
text() { printf '%s' "document.querySelector('$1')?.innerText ?? ''" | b eval --stdin; }
count() { printf '%s' "document.querySelectorAll('$1').length" | b eval --stdin; }
must() { printf '%s' "$1" | grep -q -- "$2" || { echo "FAIL: $3 (got: $1)"; exit 1; }; echo "PASS $3"; }
lang() { printf '%s' "localStorage.setItem('lang', '$1')" | b eval --stdin > /dev/null; b reload > /dev/null; b wait '[data-testid=tab-new]' > /dev/null; }
tab() { b scrollintoview "[data-testid=tab-$1]" > /dev/null; b click "[data-testid=tab-$1]" > /dev/null; sleep 1; }
size() { b set viewport "$1" "$2" > /dev/null; }
state() { curl -fsS --noproxy '*' "$ENDPOINT/__verify/state" | python3 -c "import json, sys; s = json.load(sys.stdin); print($1)"; }
send() {
    b click '[data-testid=ledger-batch-apply]' > /dev/null
    b wait '[data-testid=ledger-confirm-send]' > /dev/null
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
lang en
tab new
b click '[data-testid^=awaiting-] [data-testid=pick-reject]' > /dev/null
curl -fsS --noproxy '*' -X POST "$ENDPOINT/__verify/refuse-trash/0" > /dev/null
send
b click '[data-testid=ledger-confirm-send]' > /dev/null
b wait '[data-testid=ledger-results]' > /dev/null
must "$(state "[(o['kind'], o['state']) for o in s['ops']][-1]")" "'reject', 'needs_owner'" 'PikPak refused, so the reject waits for the owner'
OP=$(state "s['ops'][-1]['id']")
CARD="[data-testid=op-$OP]"
for code in en zh-CN; do
    lang "$code"
    tab attention
    for view in desktop mobile; do
        if [ "$view" = desktop ]; then size 1440 900; else size 390 844; fi
        b scrollintoview "$CARD" > /dev/null
        shot "$view-$code-01-stopped-reject"
    done
done
size 1440 900
lang en
tab attention
must "$(text "$CARD")" 'cannot be changed' 'the card says what the stopped reject blocks'
must "$(text "$CARD [data-testid=op-discard]")" 'Stop deleting, keep what is left' 'and offers to end it'
must "$(text "$CARD [data-testid=op-playable]")" 'does not touch the official video' 'and says what plays is not touched'
b click "$CARD [data-testid=op-discard]" > /dev/null
send
must "$(text '[data-testid=ledger-confirm]')" 'stays rejected' 'the confirmation says the version stays rejected'
shot desktop-en-02-give-up-confirm
b click '[data-testid=ledger-confirm-send]' > /dev/null
b wait '[data-testid=ledger-results]' > /dev/null
must "$(text '[data-testid=ledger-results]')" '2160p\].mkv: in .*/a/' 'the answer says where the file is'
shot desktop-en-03-given-up
must "$(state "[(o['kind'], o['state']) for o in s['ops']][-1]")" "'reject', 'committed'" 'the op ended'
must "$(state "sum(1 for p in s['paths'].values() if p.endswith('2160p].mkv'))")" '^1$' 'the file is still in PikPak'
tab new
must "$(count '[data-testid^=awaiting-]')" '^0$' 'the version is not asked about again'
tab shelf
must "$(text '[data-testid^=leftover-]')" 'You stopped its deletion' 'the file is listed as the owner'"'"'s'
must "$(count '[data-testid=leftover-trash]')" '^0$' 'and AutoBangumi does not offer to trash it'
b scrollintoview '[data-testid^=leftover-]' > /dev/null
shot desktop-en-04-left-in-the-inbox
echo 'ALL REJECT UI CHECKS PASSED'
