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
| P8 an edit pins the folder and ends version management | A | `test_a_new_version_is_followed_after_an_edit_of_the_title`, `test_an_own_folder_lasts_until_the_next_edit…`, `test_services/test_upgraded_shows.py` for shows an older program had pinned |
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

## Found by the independent review of `e80e798c..f40f9abf`

| Finding | Test |
|---|---|
| an offset edit deletes the pinned version of a special | `test_services/test_show_numbers.py`, model `torrent-rename` (`TorrentRename_specials.cfg`) |
| the slot cleanup keeps the wrong release and loses the pin | `test_show_numbers.py` |
| a switch whose new release is gone locks the show for good | `test_services/test_swap_ends.py`, model `version-swap` (`VersionSwap_lostforever.cfg`, `_refused.cfg`) |
| a switch waits for ever for a file qBittorrent no longer has | `test_swap_ends.py`, model `version-swap` (`_unsettled.cfg`) |
| an offset edit is applied to a season the owner never saw | `test_show_numbers.py`, model `stale-view` (`BeforeBothVersions.cfg`) |
| "keep the current one" deletes the only file of an episode | `test_swap_ends.py`, model `version-swap/model-keep` (`Blind.cfg`) |
| a removal deletes the torrent the owner added themselves | `test_services/test_removal_identity.py` (`TestWhoseTheTorrentIs`), model `torrent-download-locks` (`TakesTheOwners.cfg`) |
| deleting one card takes a file another torrent has | `test_removal_identity.py` (`TestAFileAnotherTorrentHas`), qBittorrent contract, model `model-keep` (`TakesSharedFile.cfg`) |
| a removal is forgotten while its file is still on the disk | `test_removal_identity.py` (`TestAFileThatStays`), model `model-keep` (`ForgetsTheFile.cfg`), the real page |
| a delete that timed out lands after the new download | `test_removal_identity.py` (`TestADeleteThatTakesLong`), model `torrent-download-locks` (`LateDelete.cfg`) |
| a disabled card's deleted release still counts as the one in use | `test_removal_identity.py` (`TestTheEpisode`), model `version-swap` (`VersionSwap_inuse.cfg`) |
| a card goes while a switch of its episode runs | `test_removal_identity.py` (`TestASwitchThatRuns`), models `version-swap` (`VersionSwap_cardgoes.cfg`) and `rss-feed-recreate` (`SwapRuns.cfg`) |
| "the downloads are removed" while something is still owed | `test_removal_identity.py` (`TestWhatTheAnswerSays`), model `model-keep` (`TellsTheLook.cfg`) |
| Windows and relative paths read as strangers | `test_removal_identity.py` (`TestWindowsAndRelativePaths`), qBittorrent contract |
| a file in a subfolder stays after a fresh rename (5.3) | qBittorrent contract |
| an older Mikan request that arrives late undoes the newer choice | `test_services/test_mikan_commands.py` (`test_a_late_older_request_never_undoes_the_newer_choice`), model `mikan-intent` (`BeforeLateKept.cfg`), the real page |
| the login changes inside the turn that relies on it | `test_mikan_commands.py` (`test_the_login_never_changes_inside_the_turn_that_relies_on_it`), model `mikan-intent` (`BeforeLoginOrder.cfg`) |
| a choice for a whole show never ends | `test_mikan_commands.py` (`test_a_choice_for_the_whole_show_ends_while_mikan_has_one_subgroup_of_it`), model `mikan-intent` (`BeforePartlyTold.cfg`) |
| a change asked under an earlier login stays listed for good | `test_mikan_commands.py` (`test_the_owner_takes_a_choice_of_an_earlier_login_off_the_list`), model `mikan-intent` (`BeforeStopFollowing.cfg`), the real page |

## Found by the second review of `e80e798c..db64cc47`

| Finding | Test |
|---|---|
| an upgrade turns version management on over episodes with the old name | `test_services/test_upgraded_shows.py` |
| a release that is not renamed is on no page, or stays there with no way out | `test_services/test_files_not_renamed.py`, `webui/src/components/ab-rename-conflicts.test.ts` |
| an edit of a show whose release sits in two episodes answers 500 | `test_services/test_show_numbers.py`, with foreign keys on in every test engine (`backend/src/tests/conftest.py`) |
| the pin goes without a word when two episodes turn out to be one | `test_show_numbers.py` (`test_the_owner_is_asked_which_file_of_the_special_to_use`, `test_the_owner_says_which_file…`), `webui/src/components/ab-version-conflict.test.ts`, the real page |
| a switch deletes the only video left, because the torrent of a lost file still says complete | `test_services/test_lost_on_disk.py` (`test_a_switch_never_deletes_the_only_video_left`, `test_no_loss_between_two_calls_deletes_the_last_copy`), qBittorrent contract, model `version-swap` (`VersionSwap_torrentsword.cfg`) |
| "keep the current one" deletes the last copy | `test_lost_on_disk.py` (`test_keeping_the_current_one_never_deletes_the_last_copy`), model `model-keep` (`TorrentsWord.cfg`) |
| a file is called in use, or renamed, that is not there any more | `test_lost_on_disk.py` (`test_a_switch_never_calls_a_file_in_use…`, `test_the_settle_says_that_a_file_is_gone…`) |
| a switch reads the first video of the torrent, not the one it renames | `test_lost_on_disk.py` (`test_a_switch_reads_the_file_it_renames_not_the_first_of_its_torrent`) |
| a switch to a version that is gone keeps its pin and blocks the next one | `test_lost_on_disk.py` (`test_a_requested_switch_to_a_version_that_is_gone_lets_the_next_one_through`) |
| a second file of an episode in a download's folder, the owner's, is offered for the trash and goes with the card | `test_ledger/test_one_ownership.py` (`TestASecondFileOfAnEpisode`), model `file-ledger` (`SecondFile.cfg`) |
| files in a download folder the owner renamed are trashed; the list and its trash go by different rules | `test_one_ownership.py` (`TestTheListAndItsTrash`), model `file-ledger` (`RenamedFolder.cfg`) |
| what a download given up left is on no page when no look read its folder | `test_one_ownership.py` (`TestADownloadGivenUpUnread`), model `file-ledger` (`NoLook.cfg`) |
| "done" although a counted file was not trashed | `test_one_ownership.py` (`TestACountedFileThatStays`), model `file-ledger` (`MovedUnsaid.cfg`) |
| a rejection PikPak does not carry out has no way out and blocks its card | `test_one_ownership.py` (`TestAStoppedReject`), `webui/src/components/ledger/ledger-removal-end.test.ts`, model `file-ledger` (`HoldsReject.cfg`), the real page |
| a download that waited through a disable with files is never named | `test_services/test_submit_ends.py` (`test_a_download_that_waited_through_a_disable_is_named_once_it_comes`) |
| an older add that may still arrive is forgotten when the new one is refused and nothing answers after | `test_submit_ends.py` (`test_a_first_add_is_removed_when_the_new_one_was_refused_and_nothing_answers_after`, `test_what_a_first_add_may_bring_is_known_until_the_new_one_arrived`), model `torrent-download-locks` (`ForgetsFirstAdd.cfg`) |
| one refused link makes a whole season "not sent" while the others arrive | `test_submit_ends.py` (`TestEachTorrentHasAnAnswerOfItsOwn`), qBittorrent contract |
| a merge forgets the download that is on its way | `test_submit_ends.py` (`TestAMergeCarriesThePick`) |
| a maintenance page reads as an empty feed and ends the first read | `test_submit_ends.py` (`test_whose_feed_gives_a_page_that_is_no_feed_is_not_called_empty`), model `rss-feed-recreate` (`PageAnswers.cfg`) |
| a feed of one show and subgroup loses the releases under another title | `test_submit_ends.py` (`test_gets_the_releases_its_feed_lists_under_another_title`) |
| a collected torrent has a second row that still says "downloaded" after its file went | `test_submit_ends.py` (`TestACardTakesOverWhatWasCollectedWithoutIt`) |
| a torrent stays for a card that lists it and never downloads it, on no page | `test_services/test_removal_identity.py` (`test_one_another_card_lists_and_never_downloads_goes`), `test_services/test_version_swap.py` (`test_a_torrent_another_card_has_too_is_never_removed`) |
| an automatic switch asked for earlier deletes a file an open question promises to keep | `test_services/test_slot_decisions.py` (`test_a_question_ends_the_automatic_switch_in_the_turn_it_opens`, `test_neither_file_goes_whatever_call_was_cut_off`), model `version-swap` (config `asked`) |
| the upgrade calls a release that is in use in another slot "standing by" | `test_migrations/test_0027_owed_outside.py` (`test_0027_lets_no_release_stand_by_that_an_episode_may_still_need`) |
| the start frees a pinned show whose episode sits under the wrong number, and the next release opens a second one | `test_slot_decisions.py` (`test_the_next_version_never_opens_a_second_slot_of_a_wrongly_numbered_episode`, `test_an_edit_puts_such_an_episode_where_its_offset_says`), `test_upgraded_shows.py` |
| a switch forgets the subtitle it could not name | `test_slot_decisions.py` (`test_a_switch_says_which_subtitle_could_not_have_its_name`, `test_the_subtitles_are_finished_whatever_call_was_cut_off`), model `version-swap` (config `unsaid`) |
| the settle moves and renames a torrent the owner added themselves, because it has the hash of a release | `test_services/test_whose_torrent.py` (`test_the_owners_own_torrent_stays_as_it_is…`, `test_a_torrent_the_owner_took_over_is_theirs`), qBittorrent contract, model `torrent-rename` (`TorrentRename_foldernotnamed.cfg`) |
| a merge while a move has no answer yet forgets where the torrent was sent, and calls it the owner's | `test_whose_torrent.py` (`test_a_merge_after_a_move_without_an_answer_keeps_whose_it_is`) |
| a folder that only ends like the show's folder is taken for it | `test_whose_torrent.py` (`test_a_folder_that_only_ends_like_the_shows…`, `test_a_download_in_such_a_folder…`) |
| two torrents name one file, and a rename, a move or a switch takes it from both | `test_whose_torrent.py` (`test_a_file_another_torrent_has_too…`, `test_two_releases_with_one_file_name…`), qBittorrent contract, model `version-swap` (config `sharedfile`) |
| a start renames a stranger's file that is called like an old version name | `test_whose_torrent.py` (`test_a_start_never_renames_a_strangers_file…`, `test_a_start_that_is_cut_off…`) |
| a disk that is not mounted reads as "every file was deleted" | `test_services/test_library_away.py`, qBittorrent contract, model `version-swap` (config `diskaway`) |
| a release in use is lost, another group's takes the episode, and the next version of the lost one, or that one put back, replaces and deletes it | `test_lost_on_disk.py` (`test_the_next_version_of_the_one_that_took_the_place_replaces_it`, `test_a_lost_version_put_back_never_replaces_the_one_that_took_its_place`) |
| "keep both" answers "Kept both", and the next tick deletes the one in use | `test_lost_on_disk.py` (`test_keep_both_never_replaces_the_one_in_use`) |
| the one left of a question is stuck as "name taken" when the show is edited after the other one went | `test_lost_on_disk.py` (`test_the_one_left_of_a_question_is_decided_again_when_the_show_is_edited_too`) |
| a collection the owner let go of goes on counting as complete | `test_lost_on_disk.py` (`test_a_collection_the_owner_lets_go_of_counts_only_what_is_there`) |
| a torrent of the owner's own is called a download in place, because a file of nobody has the name | `test_whose_torrent.py` (`test_the_owners_own_torrent_is_never_the_file_that_has_the_name`) |
| an undo of a merge leaves a torrent whose file is gone with the wrong card | `test_whose_torrent.py` (`test_an_undo_gives_a_torrent_whose_file_is_gone_back_to_the_card_that_named_it`) |
| a torrent the owner takes over right before a delete keeps its place and loses a file another deleted one names too | `test_downloader_removal.py` (`test_what_the_owner_takes_over_during_the_delete_keeps_a_file_it_shares`) |
| AutoBangumi is killed during "download again" and started at once, and the old delete takes the new download | `test_downloader_removal.py` (`test_a_delete_from_before_a_restart_never_takes_the_new_download`) |
| a collect with a link that works is folded into a card's row whose link gives nothing, or whose card is off, and never comes | `test_submit_ends.py` (`test_what_a_card_only_waits_for_is_collected_by_its_own_link`, `test_the_collect_goes_on_when_its_link_gives_nothing_at_first`, `test_a_card_that_never_had_it_leaves_it_to_the_collect`) |
| a deleted card takes a release along that it had put away and the owner collected by itself later | `test_submit_ends.py` (`test_a_release_the_card_put_away_is_collected`) |
| "was sent to qBittorrent" is said of a torrent that perhaps never was | `test_submit_ends.py` (`test_what_was_perhaps_never_sent_is_not_called_sent`) |
| the unsubscribe dialog counts files of releases that were put away | `test_unsubscribe_count.py` (`test_one_put_away_is_not_counted`) |
| a file put back is never looked for again by an edit or "rename again" | `test_lost_on_disk.py` (`test_one_put_back_is_found_when_the_owner_asks_about_the_show_again`), the real page (found there) |
| a merge makes a release that was replaced a lost one, an episode of its own, and a version again at the next start | `test_lost_on_disk.py` (`test_a_replaced_release_stays_gone_through_a_merge`) |
| after a merge the card takes a later collect of a release that was put away, and deletes it with the card | `test_submit_ends.py` (`test_nor_does_it_come_to_the_card_that_card_is_merged_into`) |
| a card that stands for a collect does not know the folder the collect was sent to | `test_submit_ends.py` (`test_the_card_knows_the_folder_the_collect_sent_it_to`) |
| "Retry rename" of a torrent that was never named and is gone waits for ever, on no page | `test_whose_torrent.py` (`test_one_that_was_never_named_is_told_gone_too`) |
| a card that has a torrent another card put away is told `shared` for ever, and its file stays in the folder of that other one | `test_downloader_removal.py` (`test_what_another_card_has_too_is_not_deleted`) |
| a name whose file was deleted right before the first look is taken at once (qBittorrent 4.x) | `test_lost_on_disk.py` (`test_a_name_whose_file_was_deleted_before_the_first_look_is_not_taken_at_once`) |
| after the upgrade a release an older program deleted counts as there, or one that was downloaded again since counts as gone or is never named | `test_migrations/test_0027_owed_outside.py` (`test_0027_has_the_settle_look_at_what_0026_cannot_tell`, `test_0027_names_what_was_downloaded_again_before_it`), `test_lost_on_disk.py` (`test_what_an_older_program_deleted_is_told_by_the_downloader`) |
| a release a card never had is listed as gone from qBittorrent after the card that had it was deleted | `test_lost_on_disk.py` (`test_a_torrent_a_card_never_had_is_not_told_gone`) |
| after an undo of a merge a release that was replaced since is downloaded again for a card that has the episode, or a card without the episode does not say so | `test_lost_on_disk.py` (`test_an_undo_shows_which_card_has_the_episode_no_more`, `test_an_undo_counts_the_episode_another_card_of_the_show_brought_since`, `test_an_undo_leaves_a_release_the_winner_had_replaced_before_as_it_was`) |
| a release whose file was lost before a merge counts as an episode of its own for ever once the next one is there | `test_lost_on_disk.py` (`test_a_lost_release_keeps_its_episode_through_a_merge_and_an_undo`, `test_a_lost_release_both_cards_had_keeps_its_episode_through_a_merge`, `test_a_lost_release_both_cards_had_keeps_its_episode_through_an_undo`, `test_a_lost_release_is_of_the_episode_it_was_known_by_after_a_merge`, `test_a_lost_release_an_older_program_left_in_two_episodes_is_in_one_after_a_merge`, `test_a_release_two_episodes_disagree_about_is_looked_at_after_a_merge`) |
| a card that is deleted with its files takes a file along that another card left there for the owner, because a release it had replaced long ago was the same torrent | `test_lost_on_disk.py` (`test_a_card_takes_no_file_along_that_another_one_left`) |
| a card that is off and only lists a torrent takes a file along that another card left there for the owner | `test_lost_on_disk.py` (`test_a_card_that_is_off_and_only_lists_a_torrent_takes_no_file_of_it_along`, `test_a_card_that_is_on_again_takes_the_torrent_that_was_left_there`) |
| what a switch left of the old torrent, whose video was lost, stays behind when the card, or the one that waited for it, is deleted with its files | `test_lost_on_disk.py` (`test_what_a_switch_left_of_the_old_torrent_goes_with_its_card`, `test_a_card_that_waited_for_a_torrent_has_what_a_switch_left_of_it`) |
| an episode a card lacks since an undo is not counted any more after another merge and undo | `test_lost_on_disk.py` (`test_an_episode_a_card_lacks_stays_missing_through_another_merge_and_undo`) |
| a merge asks again about a lost release whose place another one has, or stops looking for one that leaves that other behind | `test_lost_on_disk.py` (`test_a_lost_release_whose_place_is_taken_stays_so_through_a_merge`, `test_a_lost_release_stays_so_when_the_other_card_has_the_one_in_its_place`, `test_a_lost_release_that_leaves_the_one_in_its_place_is_looked_for_again`) |
| "Retry rename" of a lost release that was never named waits for ever after a merge | `test_lost_on_disk.py` (`test_a_retry_of_one_that_was_never_named_and_is_gone_is_answered`) |
| the old release put back while its switch fails is never named again | `test_lost_on_disk.py` (`test_the_old_release_put_back_while_its_switch_fails_is_named_again`) |
| one disk that is away stops the settle of a show on another disk, because a removal's rows name the same folder | `test_library_away.py` (`test_a_removal_that_waits_for_its_disk_holds_up_no_other_episode`) |
| a disk mounted below the library goes away, and every file on it reads as deleted | `test_library_away.py` (`test_a_disk_mounted_below_the_library_is_waited_for_too`), qBittorrent contract |
| a video deselected in qBittorrent is called in place and in use | `test_services/test_lost_on_disk.py` (`test_a_video_deselected_in_qbittorrent_is_not_there_until_it_is_selected_and_comes`, `test_a_pack_with_a_deselected_episode_is_settled_for_the_others`), qBittorrent contract |
| a text file keeps a lost version in use | `test_lost_on_disk.py` (`test_a_text_file_of_a_lost_version_does_not_keep_it_in_use`) |
| the name a lost file is given has no extension, or is the name of a file of the owner's | `test_lost_on_disk.py` (`test_a_version_put_back_under_the_name_it_was_given_can_be_switched_to`, `test_the_name_it_is_given_is_nobodys`), qBittorrent contract |
| the homepage counts a collection as complete after every video of it is gone | `test_lost_on_disk.py` (`test_a_collection_none_of_whose_videos_is_left_is_not_complete`), models `card-status` (`KeepsTheLost.cfg`), `torrent-rename` (`_stillwatchable.cfg`) |
| a question about two versions goes on after one of them is gone, and "keep both" answers "kept" | `test_lost_on_disk.py` (`test_a_question_between_two_versions_ends_when_one_is_gone`, `test_the_switches_the_question_stopped_go_on_after_it`) |
| a new release is held against a file in use that is gone | `test_lost_on_disk.py` (`test_a_file_in_use_that_is_gone_is_lost_once_another_release_is_decided_about`, `test_the_next_release_takes_the_episode_whatever_call_was_cut_off`) |
| a delete without an answer lands late and takes the new file that has the name by then | `test_lost_on_disk.py` (`test_a_delete_without_an_answer_never_takes_the_file_that_follows`), qBittorrent contract, model `version-swap` (`_latedelete.cfg`) |
| the new file goes between the last look at it and the delete of the old one | `test_lost_on_disk.py` (`test_the_look_at_the_new_file_is_the_last_thing_before_the_old_one_goes`), qBittorrent contract |
| a folder whose name differs by a space is taken for the show's own, and the owner's torrent in it is deleted | `test_whose_torrent.py` (`test_a_folder_whose_name_differs_by_a_space_is_another_one`, `test_two_shows_may_have_such_folders`), qBittorrent contract |
| a moved collection takes the owner's file in a folder below for its own | `test_whose_torrent.py` (`test_a_move_never_takes_a_file_in_a_folder_below`, `test_nor_the_file_of_a_torrent_that_is_saved_elsewhere`), qBittorrent contract |
| a torrent the owner took over between the look and the delete is deleted | `test_whose_torrent.py` (`test_a_torrent_that_changed_since_it_was_looked_at_is_not_deleted`), qBittorrent contract, model `torrent-download-locks` (`BelievesTheLook.cfg`) |
| a first add that lands after a second one brings a deleted download back, and nobody has it | `test_submit_ends.py` (`test_a_first_add_that_lands_after_the_second_one_goes_with_the_card`), model `torrent-download-locks` (`model-shared`, `OneArrivedEndsAll.cfg`) |
| a torrent kept for a card that only waits to send it belongs to nobody once that card goes too | `test_downloader_removal.py` (`TestWhatAnotherCardHas`), `model-shared` (`KeptForNobody.cfg`) |
| one disk that is away holds back a removal on another disk, because the rows name the same folder | `test_library_away.py` (`test_a_removal_goes_by_the_disk_the_torrent_is_on`) |
| a merge of two cards that both have a torrent forgets where it is | `test_whose_torrent.py` (`test_a_merge_of_two_cards_that_both_have_it_keeps_where_it_is`, `test_a_row_that_finds_its_torrent_held…`) |
| a collect without a card of a release a card has makes a second row of it | `test_submit_ends.py` (`test_what_a_card_has_stays_its_one_row`) |
| automatic upgrades are turned off while a switch runs, the page says "saved", and the switch still deletes the old file | `test_slot_decisions.py` (`test_a_setting_turned_off_while_the_switch_runs_keeps_the_file`, after each of the six calls before the delete), model `version-swap` (config `asked`) |
| with `pn` the page promises the episode's name for the release switched to, and the settle then renames it to the title of its own group | `test_slot_decisions.py` (`test_a_release_switched_to_takes_over_the_name_of_the_episode`), a switch from the page on qBittorrent 5.1.4 |
| `Title - 01v2` reads as a show called `Title - 01` | `test_domain/test_parser/test_bangumi_parser.py` (`test_version_suffix_v2`) |
| a dropped pack is offered for download again while a stopped rejection still holds its files, then is on no page | `test_ledger/test_pack_and_inbox_answers.py` (`TestAPackAnOpStillHolds`), model `file-ledger` (`LedgerPack`, `OldAgain.cfg`) |
| "files left" hides that counted files were not trashed | `test_pack_and_inbox_answers.py` (`TestADropSaysBothFacts`), `webui/src/components/ledger/ledger-packs.test.ts` |
| "the deletion ended" although its end was not saved | `test_pack_and_inbox_answers.py` (`TestADeletionThatDidNotEnd`), `ledger-removal-end.test.ts` |
| files in a download folder the owner renamed or moved are recorded, offered for the trash and refused, and the folder is asked about for ever | `test_pack_and_inbox_answers.py` (`TestAFolderTheOwnerTook`), model `file-ledger` (`OldTakenFolder.cfg`) |
| giving up a download whose root was not read yet makes its files the owner's for good | `test_pack_and_inbox_answers.py` (`TestADownloadGivenUpBeforeItsRootWasRead`), model `file-ledger` (`OldUnproven.cfg`) |
| an empty file of the torrent is called the owner's | `test_pack_and_inbox_answers.py` (`TestAnEmptyFileOfTheTorrent`) |
| "PikPak accepted the request" is said of a request whose answer was lost | `ledger-removal-end.test.ts` |
| the empty folder a moved show left stays for ever when PikPak did not answer its trash | `test_ledger/test_relocate.py` (`test_a_trash_not_taken_is_sent_again…`), `test_ledger/test_moves_and_places.py`, `test_migrations/test_0027_owed_outside.py`, model `file-ledger` (`CleanGivesUp.cfg`) |
| a release with subtitles can never be replaced | qBittorrent contract |
| every tick asks qBittorrent about a release that only stands by | `test_services/test_standby_settle.py`, model `torrent-rename` (`_unrecorded.cfg`, `_leftbehind.cfg`) |
| the owner's own subtitle locks a switch for good | `test_services/test_swap_ends.py`, model `version-swap` (`_sidecars.cfg`, `_ownersub.cfg`, `_unsupported.cfg`) |
| files of a removed download are trashed while its task still writes | `test_ledger/test_ledger_ends.py` (`TestARemovedDownloadStillWriting`), model `file-ledger/model` (`OldTaskUnasked.cfg`) |
| a stopped deletion has no way out but "retry" | `test_ledger_ends.py` (`TestAStoppedDeletion`), model `model-orphan` (`NoGiveUp.cfg`), the real page |
| an old show folder is trashed after one listing | `test_ledger_ends.py` (`TestTheOldSeasonFolder`), model `model-relocate` (`CleanOneLook.cfg`) |
| an edit clears the pinned folder of one card only | `test_ledger_ends.py` (`TestAPinnedFolder`) |
| the unsubscribe dialog counts something else than what goes | `test_services/test_unsubscribe_count.py`, the real page |
| files pass for a download's own because their sizes agree | `test_ledger_ends.py` (`TestFilesNothingProvesItsOwn`), model `file-ledger/model` (`OldConfirmsBySize.cfg`), the real page |
| a file the owner moved away stays in the ledger | `test_ledger_ends.py` (`TestAReleaseTheOwnerTookOut`) |
| a stopped deletion says its files are not where they are | `test_ledger/test_removal.py::…::test_a_refused_trash_is_said_and_waits_under_needs_you`, the real page (found there) |
| a re-created or activated card whose feed read is cut short never gets its episodes | `test_services/test_submit_ends.py` (`TestARecreateOfAnAggregateFeed`), `test_ledger/test_u4_wiring.py` (`TestAFirstReadCutShort`), models `rss-feed-recreate` (`ReadNotOwed.cfg`) and `bangumi-lifecycle` (`BangumiLifecycleBeforeOwedRead.cfg`) |
| "download again" deletes and downloads nothing | `test_submit_ends.py` (`TestDownloadAgainAsksBeforeItDeletes`), model `torrent-download-locks` (`RedownloadsUnasked.cfg`) |
| what was on its way to qBittorrent is lost after the switch to PikPak | `test_submit_ends.py`, model `model-inbox` (`OldSwitch.cfg`) |
| a merge drops the owner's pick | `test_submit_ends.py` (`TestAMergeCarriesThePick`) |
| a season collected with PikPak has no show to go to | `test_submit_ends.py` (`test_with_pikpak_a_show_not_saved…`) |
| a change that is saved answers "failed" | `test_submit_ends.py` (`test_an_activation_is_told_and_its_feed_read_later`, `test_a_new_feed_whose_first_read_fails…`) |
| "completed" before qBittorrent holds the torrents | `test_submit_ends.py` (`TestACollect`) |
| a link without a hash is sent and never found again | `test_submit_ends.py` (`test_a_link_with_no_hash_…`), model `torrent-download-locks` (`SendsNameless.cfg`) |
| a send goes by rows read before qBittorrent answered | `test_submit_ends.py` (`TestAnotherMindWhileItIsSent`), model `torrent-download-locks` (`MarksUnread.cfg`, `ForgetsOnItsWay.cfg`, `EndsOwedEarly.cfg`) |

## The owner's twelve items

| Item | Test |
|---|---|
| 1 files kept from a stopped collection are on no page | C13 |
| 2 moving a season back is told as a version switch | `webui/src/components/ledger/ledger-op-card.test.ts` ("says the file was not moved, and offers retry or moving the files back") |
| 3 a stopped take-back names the wrong place | C14 |
| 4 a retry of a torrent the owner left out answers success | `test_services/test_pending_outcomes.py::test_a_retry_says_what_became_of_the_torrent` |
| 5 an edit of the title ends version management | P8 |
| 6 "not saved" although the files moved | P6 |
| 7 a re-download shows the old `completed` | C10 |
| 8 a card made from the queue has the group `Unknown` | `test_pending_outcomes.py::test_a_card_made_from_the_queue_is_the_one_the_feed_makes` |
| 9 the switch dialog speaks of PikPak's recycle bin | `webui/src/components/ab-version-conflict.test.ts`, `webui/src/components/ab-episode-versions.test.ts` |
| 10 code nobody uses | deleted: `plan_restore`, `repositories/pending_enrichment.py`, `ab-rss-torrents.vue`, `to_cloud_path` |
| 11 loose ends | no `console.log` is left in `webui/src`; the tidy writes through `InventoryNote`; the reason of an unplaced subtitle in words: `webui/src/components/ledger/ledger-center.test.ts` |
| 12 a stale issue | checked item by item and closed (`8942369b`) |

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

A file the disk does not let go (locked), its card disabled with its files: the answer names it, the version center lists it with its path, and 12 s after the owner deleted it the list was empty.

## The real Mikan page on an in-memory Mikan

`main.py` and the built WebUI in a browser, no traffic outside this machine.

| What the owner did | What the page said | How it ended, with no further click |
|---|---|---|
| unsubscribe, Mikan does it, its answer is lost | "Mikan did not confirm the change … AutoBangumi keeps checking"; the change is listed as not finished | 24 s later the card is disabled and the list is empty |
| unsubscribe, Mikan never gets it | the same | within 7 min the list is empty; both sides still subscribed |
| unsubscribe without an answer, then subscribe; the old unsubscribe reaches Mikan 90 s later | subscribed here, and Mikan is checked once more in a few minutes | 7 min after the subscribe Mikan has the show again and the list is empty |
| unsubscribe without an answer, then out and in to Mikan again | AutoBangumi cannot finish it; choose again or take it off the list | off the list at one press; the card and Mikan are as they were |
