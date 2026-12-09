#!/bin/sh
# The hash-named single-file downloads in the built WebUI against
# `serve.py --unmatched --ui`: Needs you shows each `unmatched_files` card
# with the promised files beside what PikPak shows (sizes, a long name that
# wraps, what to do, checks stopped); one ledger pass (`recover`) completes
# and places E20, and E21 stays. English and Chinese, desktop (1440×900) and
# mobile (390×844), with `agent-browser` (features/legacy-fill.md).
#   BROWSER=... ENDPOINT=http://127.0.0.1:31660 OUT=... probe_unmatched_ui.sh
set -eu
b() { $BROWSER "$@"; }
shot() { b screenshot "$OUT/$1.png" > /dev/null; b snapshot > "$OUT/$1.txt"; }
text() { printf '%s' "document.querySelector('$1')?.innerText ?? ''" | b eval --stdin; }
count() { printf '%s' "document.querySelectorAll('$1').length" | b eval --stdin; }
must() { printf '%s' "$1" | grep -q -- "$2" || { echo "FAIL: $3 (got: $1)"; exit 1; }; echo "PASS $3"; }
lang() { printf '%s' "localStorage.setItem('lang', '$1')" | b eval --stdin > /dev/null; b reload > /dev/null; b wait '[data-testid=tab-new]' > /dev/null; }
tab() { b scrollintoview "[data-testid=tab-$1]" > /dev/null; b click "[data-testid=tab-$1]" > /dev/null; sleep 1; }
size() { b set viewport "$1" "$2" > /dev/null; }
field() { curl -fsS --noproxy '*' "$ENDPOINT/__verify/state" | python3 -c "import json, sys; print(json.load(sys.stdin)['episodes']['$1']['$2'])"; }
card() { printf '[data-testid="attempt-%s"]' "$(field "$1" attempt)"; }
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
E20=$(card 20)
E21=$(card 21)
HASH21=$(field 21 hash)

for code in en zh-CN; do
    lang "$code"
    for view in desktop mobile; do
        if [ "$view" = desktop ]; then size 1440 900; else size 390 844; fi
        tab attention
        b scrollintoview "$E21" > /dev/null
        shot "$view-$code-01-needs-you-unmatched"
    done
done

lang en
size 1440 900
tab attention
must "$(text "$E21 [data-testid=unmatched-files]")" "The torrent's file list promises" 'E21 lists what the torrent promises'
must "$(text "$E21 [data-testid=unmatched-files]")" '618,329,368 bytes' 'with the promised size in bytes'
must "$(text "$E21 [data-testid=unmatched-files]")" '618,329,367 bytes' 'beside the size PikPak shows, one byte short'
must "$(text "$E21 [data-testid=unmatched-files]")" "$HASH21" 'beside the hash-named file PikPak shows'
must "$(text "$E21 [data-testid=unmatched-hint]")" 'Check again' 'and says what to do'
must "$(text "$E21 [data-testid=checks-stopped]")" 'stopped checking' 'E21 says its automatic checks stopped'
must "$(count "$E21 [data-testid=attempt-recheck]")" '^1$' 'E21 offers Check again'
must "$(text "$E20 [data-testid=unmatched-files]")" "Show - 20" 'E20 waits as prod left 1014'
wide=$(printf '%s' "[...document.querySelectorAll('[data-testid=unmatched-files] .lg-file__name')].filter((e) => e.scrollWidth > e.clientWidth + 1).length" | b eval --stdin)
must "$wide" '^0$' 'no file name overflows its column'

curl -fsS --noproxy '*' -X POST "$ENDPOINT/__verify/recover/0" > /dev/null
b reload > /dev/null
b wait '[data-testid=tab-new]' > /dev/null
tab attention
must "$(count "$E20")" '^0$' 'one ledger pass completes E20 and it leaves Needs you'
must "$(count "$E21")" '^1$' 'E21 stays for the owner'
placed=$(curl -fsS --noproxy '*' "$ENDPOINT/__verify/state" | python3 -c "import json, sys; s = json.load(sys.stdin); print(s['paths'][s['episodes']['20']['root']])")
must "$placed" '^/Bangumi-dev/Show/Season 1/Show S01E20.mp4$' 'E20 is the official video under its episode name'
b scrollintoview "$E21" > /dev/null
shot desktop-en-02-after-recover
size 390 844
b scrollintoview "$E21" > /dev/null
shot mobile-en-02-after-recover
echo "ALL UNMATCHED UI CHECKS PASSED"
