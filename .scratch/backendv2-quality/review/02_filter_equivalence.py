"""Old (HEAD 39d72c54, copied verbatim) vs new filter helpers on random inputs.

Run from backend/: uv run python -W ignore ../.scratch/backendv2-quality/review/02_filter_equivalence.py
"""
import random
import re
import string

from module.conf.const import MIKAN_SEASON_RSS_PATTERN, is_mikan_season_rss
from module.domain.filters import (
    bangumi_filter_pattern,
    compile_global_filter,
    excludes_by_filter,
    global_filter_pattern,
    matching_global_filters,
)

# ---- old code ----
def old_torrent_excluded_by_filter(torrent_name, bangumi_filter):
    if not bangumi_filter:
        return False
    pattern = bangumi_filter.replace(",", "|")
    return bool(re.search(pattern, torrent_name, re.IGNORECASE))

def old_api_bangumi_keeps(name, f):  # api/v1/bangumi.py redownload match
    if f == "":
        return True
    _filter = f.replace(",", "|")
    return not re.search(_filter, name, re.IGNORECASE)

def old_inline_excluded(name, f):  # rss_refresh._trigger_downloads / rss_pipeline
    if f:
        return bool(re.search(f.replace(",", "|"), name, re.IGNORECASE))
    return False

def old_is_regex(p):
    return bool(re.search(r"[\\^$.*+?{}|\[\]()]", p))

def old_build_global(filters):
    if not filters:
        return None
    return "|".join(re.escape(f) if not old_is_regex(f) else f for f in filters)

def old_is_globally_filtered(name, gp):
    if not gp:
        return False
    return bool(re.search(gp, name, re.IGNORECASE))

def old_matching(name, filters):
    out = []
    for p in filters:
        rx = p if old_is_regex(p) else re.escape(p)
        if re.search(rx, name, re.IGNORECASE):
            out.append(p)
    return tuple(out)

def old_get_filter(_filter, settings_filter):
    if _filter is None:
        return "|".join(settings_filter)
    elif _filter == "":
        return None
    else:
        return _filter.replace(",", "|")

def old_is_mikan(rss_link):
    if not rss_link:
        return False
    return bool(MIKAN_SEASON_RSS_PATTERN.search(rss_link.split(",")[0]))

def new_get_filter(_filter, settings_filter):
    if _filter is None:
        return global_filter_pattern(settings_filter)
    elif _filter == "":
        return None
    else:
        return bangumi_filter_pattern(_filter)

# ---- inputs ----
TOKENS = ["720", "1080", r"\d+-\d", r"\d+-\d+", "合集", "简", "繁", "★", "[Bb]atch", "(a|b)",
          ".", "#", "&", "~", "-", " ", "（", "）", "Batch", "x", "A", "", "^\\[", "mkv$", "(", "[", "\\"]
PRINTABLE = [c for c in string.printable + "合集简★（）" if c not in ",\n\r\x0b\x0c"]
NAME_CHARS = string.printable + "合集简繁★（）"

def rand_rule(rng):
    if rng.random() < 0.6:
        return "".join(rng.choice(TOKENS) for _ in range(rng.randint(1, 3)))
    return "".join(rng.choice(PRINTABLE) for _ in range(rng.randint(0, 4)))

def rand_name(rng):
    base = "".join(rng.choice(NAME_CHARS) for _ in range(rng.randint(0, 20)))
    return base + "".join(rng.choice(TOKENS) for _ in range(rng.randint(0, 3)))

def outcome(fn, *args):
    try:
        return ("ok", fn(*args))
    except re.error:
        return ("re.error",)

def new_globally_filtered(name, rules):
    gf = compile_global_filter(rules)
    return bool(gf and gf.search(name))

def old_globally_filtered(name, rules):
    return old_is_globally_filtered(name, old_build_global(rules))

rng = random.Random(20261125)
N = 60000
diffs = {k: 0 for k in ["excludes", "api_bangumi", "inline", "global", "matching", "get_filter", "mikan"]}
errs = 0
global_diff_valid_rules = {True: 0, False: 0}
valid_rule_sets = 0
for _ in range(N):
    name = rand_name(rng)
    bf = ",".join(rand_rule(rng) for _ in range(rng.randint(0, 3)))
    rules = [rand_rule(rng) for _ in range(rng.randint(0, 4))]
    pairs = {
        "excludes": (outcome(old_torrent_excluded_by_filter, name, bf), outcome(excludes_by_filter, name, bf)),
        "api_bangumi": (outcome(old_api_bangumi_keeps, name, bf), outcome(lambda n, f: not excludes_by_filter(n, f), name, bf)),
        "inline": (outcome(old_inline_excluded, name, bf), outcome(excludes_by_filter, name, bf)),
        "global": (outcome(old_globally_filtered, name, rules), outcome(new_globally_filtered, name, rules)),
        "matching": (outcome(old_matching, name, rules), outcome(matching_global_filters, name, rules)),
    }
    gf_arg = rng.choice([None, "", bf])
    pairs["get_filter"] = (old_get_filter(gf_arg, rules), new_get_filter(gf_arg, rules))
    link = rng.choice([
        "", "https://mikanani.me/RSS/Bangumi?bangumiId=1&subgroupid=2",
        "https://mikanani.me/RSS/Bangumi?bangumiId=1", "https://example.com/rss",
    ])
    link2 = ",".join([link, rng.choice(["https://mikanani.me/RSS/Bangumi?bangumiId=9&subgroupid=9", "x"])]) if rng.random() < 0.5 else link
    pairs["mikan"] = (old_is_mikan(link2), is_mikan_season_rss(link2))
    def _valid(r):
        try:
            re.compile(r); return True
        except re.error:
            return False
    all_valid = all(_valid(r) for r in rules)
    valid_rule_sets += all_valid
    for k, (a, b) in pairs.items():
        if a != b:
            diffs[k] += 1
            if k == "global":
                global_diff_valid_rules[all_valid] += 1
            if diffs[k] <= 3:
                print("DIFF", k, repr(name), repr(bf), rules, a, b)
        if isinstance(a, tuple) and a[0] == "re.error":
            errs += 1
print("samples per rule:", N)
print("diffs:", diffs)
print("rule sets where every rule is a valid regex:", valid_rule_sets)
print("global diffs by every-rule-valid:", global_diff_valid_rules)
print("comparisons where old raised re.error (new must also raise):", errs)
