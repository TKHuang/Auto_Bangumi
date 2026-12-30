# Evidence: each finding and what proves its repair

`P1`-`P18` are the findings of `audit-path-downloader.md`, `C1`-`C15` those of `audit-cloud-and-mikan.md`, in their order there. Tests are under `backend/src/tests/` unless they say `webui/`. Section: of `spec.md`.

## qBittorrent (P)

| Finding | Section | Test |
|---|---|---|
| P1 files never renamed | A | `test_services/test_qbittorrent_contract.py`, on real 4.6.7, 5.1.4 and 5.3.2 with `scripts/qbittorrent/check.sh` |
| P2 a successful add of 5.2 read as a refusal | A | the same file |
| P3 delete or disable with files: files first | B | `test_services/test_downloader_removal.py::TestADeleteNobodyFinished` |
| P4 disabled with files, then enabled: never back | B | `::TestDisabledThenEnabled` |
| P5 a re-download deletes, then fails to add | B | `::TestDownloadAgain` |
| P6 an edit moves, then writes | A | `test_services/test_show_settle.py`: `test_an_edit_answers_before_any_file_moves…`, `test_a_move_whose_answer_is_lost…`, `test_an_edit_in_the_middle_of_a_move…`, `test_two_ticks_settle_a_show_whatever_call_was_lost` |
| P7 a move is accepted, not done | A | `test_a_torrent_that_does_not_move_is_an_error…`, `test_a_name_a_moving_file_brings_is_never_taken…` |
| P8 an edit pins the folder and ends version management | A | `test_a_new_version_is_followed_after_an_edit_of_the_title`, `test_an_own_folder_lasts_until_the_next_edit…`, `test_migrations/test_0027_owed_outside.py::test_0027_turns_the_pins_an_edit_left…` |
| P9 an offset edit deletes a pinned file or jams the season | A | `test_an_offset_edit_keeps_the_pinned_version`, `test_an_offset_shift_by_one…` |
| P10 pack numbers drift | A | `test_a_pack_keeps_its_numbers…`, `test_a_pack_shifts_and_moves_as_one` |
| P11 an edit leaves the show's other cards behind | A | `test_the_other_cards_files_move_with_the_show` |
| P12 a subscribe says success although nothing was added | F | `test_services/test_submit_rows_first.py`: `test_an_answer_never_counts_a_card_whose_torrents_wait`, `test_an_answer_never_counts_a_card_that_got_nothing` |
| P13 a re-create stops after the old tasks went | B | `test_downloader_removal.py::TestRecreate` |
| P14 "Ok." comes before the `.torrent` is fetched | F | `test_submit_rows_first.py::…::test_a_url_that_is_never_fetched_is_sent_again_after_the_grace` |
| P15 a hash two cards own is pulled out | A | `test_one_hash_of_two_shows_is_settled_by_one_of_them`, `test_version_swap.py` |
| P16 a download is sent before its rows exist | F | `test_submit_rows_first.py`: `test_every_wanted_torrent_ends_held`, `::TestAPickSurvives` |
| P17 `keep_current` with a lost answer never ends | B | `test_downloader_removal.py::TestKeepCurrent`, model `version-swap/model-keep` |
| P18 a failed status write deletes what was saved | F | `test_submit_rows_first.py::test_a_status_write_that_fails_undoes_nothing` |

## PikPak ledger (C)

| Finding | Section | Test |
|---|---|---|
| C1 a delete trashes another card's kept copy | B | `test_ledger/test_removal.py::TestAHashNamesNoFile` |
| C2 a PURGE goes on after "files were kept" | B | `::TestTheAnswerIsTheDecision`, `::TestWhatTheOpMayTouchIsFrozen` |
| C3 a running download is ignored by a delete | B | `::TestADownloadStillRunning` |
| C4 a card goes while a PLACE runs | B | `::TestAnOpInFlight` |
| C5 a relocation that can never commit | E | `test_ledger/test_moves_and_places.py::TestTheNewIdentityIsTaken` |
| C6 the tidy places by an old rule | E | `::TestTheTidyPlacesByTheRuleAsItIs`, `::TestAPlaceIntoAFolderTheOwnerMoved` |
| C7 Mikan did it before anything was written here | G | `test_services/test_mikan_commands.py::test_a_crash_after_any_step_ends_with_mikan_and_the_cards_agreeing`, `test_ledger/test_mikan_unsubscribe.py`, model `mikan-intent` |
| C8 the page drops "Mikan may already have done it" | G | `webui/src/api/mikan.test.ts`, `webui/src/components/mikan/mikan-expand.test.ts` |
| C9 a drop cut short leaves the ledger and the cloud apart | D | `test_ledger/test_pack_decision.py::test_a_drop_cut_short_after_any_call_ends_in_two_ticks`, model `file-ledger/model-pack` (`OldOrder.cfg`) |
| C10 an older task speaks for a new attempt | C | `test_ledger/test_download_identity.py::TestARowIsItsNewestAttempt`, `::TestOnlyARowFromBeforeTheLedgerIsMatchedByItsHash` |
| C11 an older PLACE writes a newer download's marker | C | `::TestAnOlderDownloadNeverWritesOnARowQueuedAgain` |
| C12 the cleanup takes a take-back's folder | E | `test_ledger/test_take_back.py::TestTheCleanupKeepsWhatCanComeBack` |
| C13 files a drop kept are on no page | D | `test_pack_decision.py`: `test_a_file_a_drop_kept_is_listed_through_everything_and_can_be_trashed`, `test_a_file_of_the_owners_is_shown_as_theirs_and_never_trashed`, `webui/src/components/ledger/ledger-packs.test.ts`, model `model-pack` (`NoList.cfg`) |
| C14 a take-back told as an old restore | E | `::TestEveryOpSaysWhatItIsFor`, `webui/src/components/ledger/ledger-take-back.test.ts` |
| found while joining F and D: a filter saved after "download the pack again" drops it without a word | F | `test_ledger/test_pack_actions.py::test_a_filter_does_not_drop_a_pack_the_owner_downloads_again` |
| C15 a cleanup recorded before it was seen | E | `test_moves_and_places.py::TestAnOldFolderIsTrashedOnceItReadsSo` |

## The real app on a real qBittorrent 5.1.4

`main.py` as it is, its scheduler on, behind a proxy that forwards a call and drops or holds its answer. A PASS: within 90 s the card, the disk and qBittorrent agree, without a second click.

| What the owner did | Before (`e80e798c`) | After |
|---|---|---|
| season edit, the answer to the move is lost | 500; files in `Season 2`, card says 1, for good | 200; both 2 |
| season edit, the move takes 9 s to answer | 500 after 18 s; the same split | 200 at once; both 2 |
| season edit while qBittorrent is off | 500 | 200; moved once it is back |
| killed right after the files moved | card says 1, for good | both 2 after the restart |
| offset edit, the answers to the renames are lost | names never written | named |
| delete with files, the answer is lost | 500; files gone, card stays | 200; both gone |
| delete with files while qBittorrent is off | 500 | 200; gone once it is back |
| one episode downloaded again while qBittorrent is off | 502, nothing changed, "try again"; not named (P1) | 502 that says the next refresh does it; back and named by itself |
| one episode downloaded again, the answer to the add is lost | 500 although it was added; not named (P1) | 200; back and named |
| disabled with its files, then enabled | nothing comes back | all three back and named |

## The real Mikan page on an in-memory Mikan

`main.py` and the built WebUI in a browser, no traffic outside this machine.

| What the owner did | What the page said | How it ended, with no further click |
|---|---|---|
| unsubscribe, Mikan does it, its answer is lost | "Mikan did not confirm the change … AutoBangumi keeps checking"; the change is listed as not finished | 24 s later the card is disabled and the list is empty |
| unsubscribe, Mikan never gets it | the same | within 7 min the list is empty; both sides still subscribed |
