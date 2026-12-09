#!/bin/sh
# Item 31 in the built WebUI against `serve.py --item31 --ui`: the series 105
# card reads 1/10 as prod left it, one ledger pass (`/__verify/recover/0`)
# takes the kept files, the card reads 10/10, and the card's episode versions
# show each kept file as the official video, named by its file and tagged as
# the existing file (never `undefined` or an empty tag). English and Chinese,
# desktop (1440×900) and mobile (390×844), with `agent-browser`
# (features/legacy-fill.md).
#   BROWSER=... ENDPOINT=http://127.0.0.1:31680 OUT=... probe_item31_ui.sh
set -eu
b() { $BROWSER "$@"; }
shot() { b screenshot "$OUT/$1.png" > /dev/null; b snapshot > "$OUT/$1.txt"; }
text() { printf '%s' "document.querySelector('$1')?.innerText ?? ''" | b eval --stdin; }
count() { printf '%s' "document.querySelectorAll('$1').length" | b eval --stdin; }
must() { printf '%s' "$1" | grep -q -- "$2" || { echo "FAIL: $3 (got: $1)"; exit 1; }; echo "PASS $3"; }
mustnot() { if printf '%s' "$1" | grep -q -- "$2"; then echo "FAIL: $3 (got: $1)"; exit 1; fi; echo "PASS $3"; }
size() { b set viewport "$1" "$2" > /dev/null; }
slot() { curl -fsS --noproxy '*' "$ENDPOINT/__verify/state" | python3 -c "import json, sys; print(json.load(sys.stdin)['episodes']['$1']['slot'])"; }
tags() { printf '%s' "[...document.querySelectorAll('div,span')].filter((e) => e.children.length === 0 && /^[0-9]+\\/10\$/.test(e.textContent.trim())).map((e) => e.textContent.trim()).join(' ')" | b eval --stdin; }
home() {
    printf '%s' "localStorage.setItem('lang', '$1')" | b eval --stdin > /dev/null
    b open "$ENDPOINT/#/bangumi" > /dev/null
    b reload > /dev/null
    sleep 3
}
versions() {
    printf '%s' "[...document.querySelectorAll('div,span')].find((e) => e.children.length === 0 && e.textContent.trim() === '$1').click()" | b eval --stdin > /dev/null
    b wait '[data-testid=open-episode-versions]' > /dev/null
    b click '[data-testid=open-episode-versions]' > /dev/null
    b wait '[data-testid=ledger-card-panel]' > /dev/null
    sleep 2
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

for code in en zh-CN; do
    home "$code"
    must "$(tags)" '1/10' "$code: the series 105 card reads 1/10 as prod left it"
    mustnot "$(tags)" '10/10' "$code: and not 10/10 yet"
    shot "desktop-$code-01-card-1-of-10"
done

curl -fsS --noproxy '*' -X POST "$ENDPOINT/__verify/recover/0" > /dev/null
E31="[data-testid=\"episode-$(slot 31)\"]"

for code in en zh-CN; do
    for view in desktop mobile; do
        if [ "$view" = desktop ]; then size 1440 900; else size 390 844; fi
        home "$code"
        must "$(tags)" '10/10' "$code $view: after one ledger pass the card reads 10/10"
        mustnot " $(tags) " ' 1/10 ' "$code $view: no card reads 1/10 any more"
        shot "$view-$code-02-card-10-of-10"
        versions '10/10'
        must "$(count '[data-testid=ledger-card-panel] [data-testid=kept-file]')" '^9$' \
            "$code $view: E23-E31 each play the existing file"
        mustnot "$(text '[data-testid=ledger-card-panel]')" 'undefined\|#null\|NaN' "$code $view: no undefined or null"
        b scrollintoview "$E31" > /dev/null
        must "$(text "$E31")" 'Show S01E31.mkv' "$code $view: E31 names its kept file"
        if [ "$code" = en ]; then label='Existing file'; else label='原有文件'; fi
        must "$(text "$E31")" "$label" "$code $view: and tags it as the existing file"
        shot "$view-$code-03-versions-kept-file"
    done
done
echo 'ALL ITEM 31 UI CHECKS PASSED'
