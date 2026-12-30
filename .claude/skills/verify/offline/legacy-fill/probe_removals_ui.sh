#!/bin/sh
# Downloads taken away with their files, in the built WebUI against
# `serve.py --removals --ui`: the unsubscribe dialog counts what goes; PikPak
# refuses the first trash, so the deletion stops under Needs you; the owner
# gives it up and reads where each file stays, the one in the inbox under Left
# in the inbox too. Then a removed download whose files nothing proves its own:
# the owner reads them and trashes them. English and Chinese, desktop
# (1440×900) and mobile (390×844), with `agent-browser` (features/legacy-fill.md).
#   BROWSER=... ENDPOINT=http://127.0.0.1:31710 OUT=... probe_removals_ui.sh
set -eu
b() { $BROWSER "$@"; }
shot() { b screenshot "$OUT/$1.png" > /dev/null; b snapshot > "$OUT/$1.txt"; }
text() { printf '%s' "document.querySelector('$1')?.innerText ?? ''" | b eval --stdin; }
count() { printf '%s' "document.querySelectorAll('$1').length" | b eval --stdin; }
must() { printf '%s' "$1" | grep -q -- "$2" || { echo "FAIL: $3 (got: $1)"; exit 1; }; echo "PASS $3"; }
lang() { printf '%s' "localStorage.setItem('lang', '$1')" | b eval --stdin > /dev/null; b reload > /dev/null; b wait '[data-testid=tab-new]' > /dev/null; }
tab() { b scrollintoview "[data-testid=tab-$1]" > /dev/null; b click "[data-testid=tab-$1]" > /dev/null; sleep 1; }
size() { b set viewport "$1" "$2" > /dev/null; }
fixture() { curl -fsS --noproxy '*' -X POST "$ENDPOINT/__verify/$1/0" > /dev/null; }
state() { curl -fsS --noproxy '*' "$ENDPOINT/__verify/state" | python3 -c "import json, sys; s = json.load(sys.stdin); print($1)"; }
views() {
    for code in en zh-CN; do
        lang "$code"
        tab attention
        for view in desktop mobile; do
            if [ "$view" = desktop ]; then size 1440 900; else size 390 844; fi
            b scrollintoview "$2" > /dev/null
            shot "$view-$code-$1"
        done
    done
    size 1440 900
    lang en
    tab attention
}
mkdir -p "$OUT"
b close > /dev/null 2>&1 || true
sleep 2

b open "$ENDPOINT/#/bangumi" > /dev/null
size 1440 900
if b get url | grep -q /login; then
    b fill 'input[placeholder="username"]' admin > /dev/null
    b fill 'input[placeholder="password"]' adminadmin > /dev/null
    b find role button click --name Login > /dev/null
    b wait --url '**/bangumi' > /dev/null
fi
printf '%s' "localStorage.setItem('lang', 'en')" | b eval --stdin > /dev/null
b reload > /dev/null
b wait '[poster-shandow]' > /dev/null
b click '[poster-shandow]' > /dev/null
b wait '[data-testid=open-unsubscribe]' > /dev/null
b click '[data-testid=open-unsubscribe]' > /dev/null
b wait '[data-testid=unsubscribe-dialog]' > /dev/null
b click '[data-testid=keep-switch]' > /dev/null
must "$(text '[data-testid=unsubscribe-dialog]')" 'the files of 3 torrents are deleted' 'the dialog counts the three downloads that go'
shot desktop-en-01-unsubscribe-count
fixture clear
fixture refuse-trash
b click '[data-testid=unsubscribe-submit]' > /dev/null
b wait --fn "!document.querySelector('[data-testid=unsubscribe-dialog]')" > /dev/null
must "$(state "[(o['kind'], o['state']) for o in s['ops']][-1]")" "'purge', 'needs_owner'" 'PikPak refused, so the deletion waits for the owner'
OP=$(state "s['ops'][-1]['id']")
DOWNLOAD=$(state "next(p.split('/')[3] for p in s['paths'].values() if p.endswith('2160p].mkv'))")

b open "$ENDPOINT/#/version-center" > /dev/null
b wait '[data-testid=tab-new]' > /dev/null
views 02-stopped-deletion "[data-testid=op-$OP]"
must "$(text "[data-testid=op-$OP]")" 'cannot be changed' 'the card says what the stopped deletion blocks'
must "$(text "[data-testid=op-$OP] [data-testid=op-discard]")" 'Stop deleting, keep what is left' 'and offers to end it'
must "$(count "[data-testid=op-$OP] [data-testid=op-put-back]")" '^0$' 'with no way back it does not have'
must "$(text "[data-testid=op-$OP] [data-testid=op-files]")" 'still in the folder it was sent from' 'it says the refused file has not moved'
must "$(count "[data-testid=op-$OP] [data-testid=op-playable]")" '^0$' 'and nothing about playing what is deleted'
b click "[data-testid=op-$OP] [data-testid=op-discard]" > /dev/null
b click '[data-testid=ledger-batch-apply]' > /dev/null
b wait '[data-testid=ledger-confirm-send]' > /dev/null
must "$(text '[data-testid=ledger-confirm]')" 'stay where they are and are yours' 'the confirmation says whose the files are then'
shot desktop-en-03-give-up-confirm
b click '[data-testid=ledger-confirm-send]' > /dev/null
b wait '[data-testid=ledger-results]' > /dev/null
said=$(text '[data-testid=ledger-results]')
must "$said" 'Files that stay and are yours now: 3' 'the answer counts the files that stay'
must "$said" 'Show S01E03.mkv: in .*/Show/Season 1' 'and says where each is, in the library'
must "$said" "2160p\].mkv: in .*/a/$DOWNLOAD" 'and in the inbox'
shot desktop-en-04-given-up
size 390 844
b scrollintoview '[data-testid=ledger-results]' > /dev/null
shot mobile-en-04-given-up
size 1440 900
must "$(state "[(o['kind'], o['state']) for o in s['ops']][-1]")" "'purge', 'committed'" 'the op ended'
must "$(state "sum(1 for p in s['paths'].values() if p.startswith('/Bangumi-dev/Show/Season 1/Show S01E0'))")" '^2$' 'both episodes are still in the library'
tab shelf
must "$(text "[data-testid=leftover-$DOWNLOAD]")" 'You stopped its deletion' 'the inbox file is listed as the owner'"'"'s'
must "$(count "[data-testid=leftover-$DOWNLOAD] [data-testid=leftover-trash]")" '^0$' 'and AutoBangumi does not offer to trash it'
b scrollintoview "[data-testid=leftover-$DOWNLOAD]" > /dev/null
shot desktop-en-05-left-in-the-inbox

ATTEMPT=$(state "s['episodes']['5']['attempt']")
CARD="[data-testid=attempt-$ATTEMPT]"
tab attention
views 06-not-proven "$CARD"
must "$(text "$CARD")" 'has ended, but nothing proves that the files below are its own' 'the removed download says why its files stayed'
must "$(text "$CARD [data-testid=attempt-candidates]")" 'home video.mkv' 'and lists the file the owner put in'
b click "$CARD [data-testid=attempt-confirm_files]" > /dev/null
must "$(text "$CARD [data-testid=asking]")" 'go to PikPak' 'it asks once more and says they go to the trash'
shot desktop-en-07-not-proven-asking
b click "$CARD [data-testid=attempt-confirm_files]" > /dev/null
b wait --fn "!document.querySelector('$CARD')" > /dev/null
must "$(state "sum(1 for name, args in s['writes'] if name == 'trash' and args[0] in (s['episodes']['5']['own'], s['episodes']['5']['mine']))")" '^2$' 'both files went to the trash'
shot desktop-en-08-after
echo 'ALL REMOVAL UI CHECKS PASSED'
