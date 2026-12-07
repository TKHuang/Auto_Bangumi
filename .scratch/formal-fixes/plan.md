# Fix the formal-model findings

Status: resolved (all seven landed in the working tree on 2026-11-27; not committed)

Every finding that the six models in `.claude/skills/` report against the
code at `a7a0c3767aa137121c224aaa9f07241fb0c3dde4`. Each PR fixes one finding
(06 fixes two that share one cause), lands on its own, and flips its model
line from `fail` to `pass`.

## Landing order

| PR | Ticket | Finding (rule) | Model | Owner review |
|---|---|---|---|---|
| 01 | `issues/01-undo-takes-locks.md` | `NoTaskAfterDeleteWithFiles` | torrent-download-locks (`_undo` cfg) | no |
| 02 | `issues/02-undo-restores-flags.md` | `EnabledCardDownloads` | bangumi-lifecycle | **yes**: what undo restores |
| 03 | `issues/03-offset-clears-rename.md` | `DoneNamedForEpisode` | torrent-rename | no |
| 04 | `issues/04-resolved-leaves-queue.md` | `ResolvedLeavesQueue` | mikan-resolution | no |
| 05 | `issues/05-pending-disable-rejected.md` | `NoInvisibleRule` | bangumi-lifecycle | **yes**: API now refuses |
| 06 | `issues/06-feed-recreate-lock.md` | `FeedNotStuck`, `RefreshWaitsForRecreate` | rss-feed-recreate | **yes**: design + migration |
| 07 | `issues/07-undo-task-location.md` | `TaskRecordedWhereItIs` | torrent-download-locks (`_undo` cfg) | **yes**: design first |

## Dependencies

```
01 ──> 02 ──> 07      (all edit BangumiMergeService.undo)
03 ──> 05             (both edit services/bangumi_rules.py)
04                    (independent)
06                    (independent)
```

01, 03, 04 and 06 can start in parallel. 07 starts with a design note, not code.

## Files each PR may touch

| PR | Files |
|---|---|
| 01 | `services/bangumi_merge.py`, `api/v1/merge.py`, a new test under `tests/test_services/`, torrent-download-locks model + `SKILL.md`, `CLAUDE.md` (lock list) |
| 02 | `services/bangumi_merge.py`, `api/v1/merge.py` (docstring), `repositories/bangumi.py` (drop the unused `deactivate_siblings_in_series`), tests, bangumi-lifecycle model + `SKILL.md` |
| 03 | `services/bangumi_rules.py`, tests, torrent-rename model + `SKILL.md` |
| 04 | `services/pipeline/rss_pipeline.py`, tests, mikan-resolution model + `SKILL.md` |
| 05 | `services/bangumi_rules.py`, tests, bangumi-lifecycle model + `SKILL.md` |
| 06 | new `concurrency/feed_lock.py`, `services/collector.py`, `scheduler/jobs/rss_refresh.py`, a new Alembic data migration, tests, rss-feed-recreate model + `SKILL.md`, `CLAUDE.md`, ISSUE 12 of the February dataflow audit (now under Known findings in `.claude/skills/rss-feed-recreate/SKILL.md`) |
| 07 | decided in its design note; expected `services/bangumi_merge.py` and/or `services/download_submit.py`, `repositories/torrent.py` |

Paths are under `backend/src/module/` unless they start with `.claude/`, `docs/`, `scripts/` or `CLAUDE.md`.

## Steps every PR follows

1. Write the regression test first, run it, and keep the failure output (the
   assertion diff, not the assertion line). The race PRs (01, 07) reuse the
   `GateDownloader` pattern: a fake downloader that pauses inside
   `add_torrents`, plus a second session.
2. Make the one change.
3. Run the test (green), then `uv run python -m pytest src/tests/ -q` (full suite).
4. Change the model to describe the new code (constant or action, with a
   comment that points at the code), set the rule to `pass` in the
   `.expected` file, and run `scripts/formal/check.sh` (all skills, exit 0).
   Never weaken a rule to make it pass.
5. In the skill's `SKILL.md`: remove the finding from "Known findings" and set
   the sync commit to the PR's commit.
6. User-visible change: drive it with the `verify` skill (WebUI on :5173).
   PikPak rule: one login per run at most, never retry a failed login
   (dev and production share the account).
7. Perf: none of these sit on a hot path; 06 adds one in-process lock check per
   feed per refresh. No benchmark planned; the PR notes say why.

## Not proven yet (at planning time; see each ticket's Answer)

- 06/`RefreshWaitsForRecreate`: inferred from the code, never replayed. 06 writes the replay test first; if it does not fail, the model is wrong and gets fixed, not the code.
- 07: no fix is chosen. The design note must show, on the model with a failed record write, which option makes the rule hold.
