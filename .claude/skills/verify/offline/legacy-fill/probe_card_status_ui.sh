#!/bin/sh
# The homepage card's X/Y in the built WebUI against `serve.py --card-status
# --ui` (features/home-card-status.md). The card exists to show PikPak errors
# at a glance, the moment the page opens: the first frame shows 3/3 and no
# spinner; the tag is green at 3/3, yellow at 2/3 and grey at 0/3; Download in
# the Torrents window takes E03, whose video is in the library, off no card.
# With FULL=1 it also leaves the page open: E03's video breaks, its new
# download completes in the background and the card counts it within a poll
# (60 s) with every card in place, and a poll changes nothing while the rule
# window is open. One language and one size per server (VIEW=desktop is
# 1440×900, VIEW=mobile 390×844), with `agent-browser`.
#   BROWSER=... ENDPOINT=http://127.0.0.1:31710 OUT=... LANG_CODE=en VIEW=desktop FULL=1 probe_card_status_ui.sh
set -eu
b() { $BROWSER "$@"; }
run() { printf '%s' "$1" | b eval --stdin | tr -d '"'; }
shot() { b screenshot "$OUT/$VIEW-$LANG_CODE-$1.png" > /dev/null; b snapshot > "$OUT/$VIEW-$LANG_CODE-$1.txt"; }
must() { printf '%s' "$1" | grep -q -- "$2" || { echo "FAIL: $3 (got: $1)"; exit 1; }; echo "PASS $VIEW $LANG_CODE: $3"; }
cloud() { curl -fsS --noproxy '*' -X POST "$ENDPOINT/__verify/cloud/$1" > /dev/null; }
fixture() { curl -fsS --noproxy '*' -X POST "$ENDPOINT/__verify/$1" > /dev/null; }
# "<text> <type>" of the card's X/Y tag: its frame's class is the colour.
TAG="(() => { const t = [...document.querySelectorAll('div')].find((e) => e.children.length === 0 && /^[0-9-]+\\/3\$/.test(e.textContent.trim())); return t ? t.textContent.trim() + ' ' + ['active', 'notify', 'inactive'].find((c) => t.parentElement.classList.contains(c)) : 'none'; })()"
tag() { run "$TAG"; }
spinners() { run "document.querySelectorAll('[aria-label=loading], .animate-spin, .n-spin').length"; }
RECTS="JSON.stringify([...document.querySelectorAll('[poster-shandow]')].map((e) => { const r = e.getBoundingClientRect(); return [Math.round(r.x), Math.round(r.y), Math.round(r.width), Math.round(r.height)]; }))"
wait_tag() {
    i=0
    while [ "$i" -lt "$2" ]; do
        case "$(tag)" in "$1"*) return 0 ;; esac
        sleep 1; i=$((i + 1))
    done
    echo "FAIL: the card never read $1 within $2 s (got: $(tag))"; exit 1
}
home() {
    run "localStorage.setItem('lang', '$LANG_CODE')" > /dev/null
    b open "$ENDPOINT/#/bangumi" > /dev/null
    b reload > /dev/null
    b wait '[poster-shandow]' > /dev/null
}
open_rule() {
    run "[...document.querySelectorAll('div')].find((e) => e.children.length === 0 && /^[0-9-]+\\/3\$/.test(e.textContent.trim())).click()" > /dev/null
    b wait '.action-btn--torrents' > /dev/null
    sleep 1
}
close_windows() {
    i=0
    while [ "$(run "document.querySelectorAll('.close-button').length")" != 0 ] && [ "$i" -lt 4 ]; do
        run "[...document.querySelectorAll('.close-button')].at(-1).click()" > /dev/null
        sleep 1; i=$((i + 1))
    done
    must "$(run "document.querySelectorAll('.close-button').length")" '^0$' "every window closed"
}

mkdir -p "$OUT"
b close > /dev/null 2>&1 || true
sleep 2
if [ "$VIEW" = desktop ]; then b set viewport 1440 900 > /dev/null; else b set viewport 390 844 > /dev/null; fi
b open "$ENDPOINT/#/bangumi" > /dev/null
if b get url | grep -q /login; then
    b fill 'input[placeholder="username"]' admin > /dev/null
    b fill 'input[placeholder="password"]' adminadmin > /dev/null
    b find role button click --name Login > /dev/null
    b wait --url '**/bangumi' > /dev/null
fi

home
first="$(tag) spinners=$(spinners)"
shot 01-entry
must "$first" '^3/3 active spinners=0$' "the first frame shows 3/3, green, and no spinner"

fixture cloud/state/2/error
cloud scan
home
must "$(tag)" '^2/3 notify$' "a scan that saw E02 in error: 2/3, yellow"
shot 02-cloud-error

open_rule
b click '.action-btn--torrents' > /dev/null
b wait 'tbody tr' > /dev/null
sleep 1
shot 03-torrents-before
run "[...document.querySelectorAll('tbody tr')].find((tr) => tr.innerText.includes('Show - 03')).querySelector('button').click()" > /dev/null
sleep 1
open_rows=$(run "document.querySelectorAll('tbody tr').length")
must "$(tag) rows=$open_rows" '^2/3 notify rows=3$' "Download on E03 leaves the card behind the open window as it was: 2/3"
shot 04-after-download
close_windows

if [ "${FULL:-0}" = 1 ]; then
    before=$(run "$RECTS")
    fixture cloud/state/3/error
    cloud scan
    wait_tag '1/3 notify' 70
    fixture cloud/finish/3
    fixture recover/0
    wait_tag '2/3 notify' 70
    after=$(run "$RECTS")
    must "$after" "^$(printf '%s' "$before" | sed 's/[][]/\\&/g')\$" "E03 completes in the background: the open page reads 2/3 within a poll, every card in place"
    shot 05-background-complete

    open_rule
    fixture cloud/state/1/error
    cloud scan
    sleep 65
    must "$(tag)" '^2/3 notify$' "a poll while the rule window is open leaves the list as it was"
    shot 06-poll-under-window
    close_windows
    wait_tag '1/3 notify' 70
    echo "PASS $VIEW $LANG_CODE: the next poll after the window closes catches up: 1/3"
else
    fixture cloud/state/1/error
fi
fixture cloud/state/3/error
cloud scan
home
must "$(tag)" '^0/3 inactive$' "every episode broken: 0/3, grey"
shot 07-none

echo "ALL CARD STATUS UI CHECKS PASSED ($VIEW $LANG_CODE)"
