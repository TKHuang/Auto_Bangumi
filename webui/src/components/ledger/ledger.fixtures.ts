import type {
  LedgerAttention,
  LedgerDecision,
  LedgerEpisode,
  LedgerFile,
  LedgerMember,
  LedgerOverview,
  LedgerPack,
  LedgerShow,
  PackEpisode,
  PackFile,
  LedgerStep,
  LegacySwap,
  OpStop,
  RejectedMember,
  WaitingOp,
} from '#/ledger';

export function makeFile(overrides: Partial<LedgerFile> = {}): LedgerFile {
  return {
    file_ref: 1,
    file_id: 'F000005',
    account_key: 'fake:0000000000000000',
    name: '迷宫饭 S01E01.mkv',
    source_rel_path: '[喵萌奶茶屋] 迷宫饭 - 01.mkv',
    size: 734003201,
    mime_type: 'video/x-matroska',
    kind: 'video',
    placement: 'official',
    seen: 'live',
    seen_parent_id: 'SEASON',
    attempt_id: 1,
    op_id: null,
    ...overrides,
  };
}

export function makeLedgerMember(
  memberId: number,
  overrides: Partial<LedgerMember> = {}
): LedgerMember {
  return {
    member_id: memberId,
    torrent_id: memberId,
    torrent_name: `[字幕组${memberId}] 迷宫饭 - 01.mkv`,
    bangumi_id: 1,
    group_name: `字幕组${memberId}`,
    label: '初版 #1',
    release_version: 1,
    version_marked: false,
    edition_kind: null,
    edition_label: null,
    disposition: 'awaiting_owner',
    file_state: 'pending',
    is_active: false,
    first_seen_at: '2026-12-04T20:15:39',
    file_size: 912261121,
    file: makeFile({
      file_ref: memberId,
      file_id: `F${memberId}`,
      name: `[字幕组${memberId}] 迷宫饭 - 01.mkv`,
      placement: 'inbox',
      seen_parent_id: 'INBOX',
    }),
    kept_current_at: null,
    ...overrides,
  };
}

export function makeRejected(
  memberId: number,
  canTakeBack = true
): RejectedMember {
  return {
    ...makeLedgerMember(memberId, { disposition: 'rejected' }),
    can_take_back: canTakeBack,
    folder_gone: false,
  };
}

/** An episode with a current video (member 100 + slot) and one new release. */
export function makeEpisode(
  slotId: number,
  overrides: Partial<LedgerEpisode> = {}
): LedgerEpisode {
  const episode = String(slotId).padStart(2, '0');
  return {
    slot_id: slotId,
    series_id: 1,
    season: 1,
    episode_key: `E${episode}`,
    label: `第 ${slotId} 集`,
    official_name: `迷宫饭 S01E${episode}`,
    slot_version: 2,
    op_id: null,
    busy: false,
    active: makeLedgerMember(100 + slotId, {
      disposition: 'kept',
      file_state: 'ready',
      is_active: true,
      file: makeFile({ file_ref: 100 + slotId, file_id: `A${slotId}` }),
    }),
    legacy_without_file_id: false,
    shelf: [],
    awaiting: [makeLedgerMember(200 + slotId)],
    set_aside: [],
    rejected: [],
    has_new_version: true,
    legacy_binding: null,
    legacy_subtitles: null,
    ...overrides,
  };
}

export function makeShow(episodes: LedgerEpisode[]): LedgerShow {
  return {
    series_id: 1,
    season: 1,
    title: '迷宫饭',
    bangumi_ids: [1],
    waiting_count: episodes.reduce((sum, e) => sum + e.awaiting.length, 0),
    episodes,
  };
}

export function makeOverview(episodes: LedgerEpisode[]): LedgerOverview {
  const show = makeShow(episodes);
  return {
    inbox_path: '/Bangumi-dev-inbox',
    ledger_enabled: true,
    waiting_count: show.waiting_count,
    shows: [show],
    collections: [],
    leftovers: [],
  };
}

export function makeAttention(
  overrides: Partial<LedgerAttention> = {}
): LedgerAttention {
  const attention = {
    ledger_enabled: true,
    ops: [],
    attempts: [],
    subtitles: [],
    legacy_swaps: [],
    legacy_bindings: [],
    ...overrides,
  };
  return {
    count:
      attention.ops.length +
      attention.attempts.length +
      attention.subtitles.length +
      attention.legacy_swaps.length +
      attention.legacy_bindings.length,
    ...attention,
  };
}

export function makeStep(
  seq: number,
  overrides: Partial<LedgerStep> & Pick<LedgerStep, 'file'>
): LedgerStep {
  return {
    seq,
    action: 'move',
    state: 'pending',
    required: true,
    detail: null,
    open_write: null,
    from_parent_id: null,
    to_placement: 'official',
    compensates: null,
    ...overrides,
  };
}

/** The facts of a stop in step `step`. */
export function makeStop(
  step: number | null,
  overrides: Partial<OpStop> = {}
): OpStop {
  return {
    step,
    dead_read: null,
    read_in_place: false,
    unprovable: null,
    ...overrides,
  };
}

/** A swap whose move of the old video out of the season may still land. */
export function makeUnconfirmedOp(slotId: number): WaitingOp {
  const incoming = makeFile({
    file_ref: 40,
    file_id: 'F000167',
    name: '迷宫饭 S01E04.mkv',
    placement: 'prepared',
    seen_parent_id: 'PREPARED',
    op_id: 23,
  });
  const old = makeFile({
    file_ref: 39,
    file_id: 'F000162',
    name: '迷宫饭 S01E04.mkv',
    seen_parent_id: 'SEASON',
    op_id: 23,
  });
  return {
    op_id: 23,
    purpose: 'replace',
    trigger: 'owner',
    state: 'needs_owner',
    attempt_id: 38,
    shown_slot_version: 2,
    error_code: 'write_unconfirmed',
    error_detail: null,
    stop: makeStop(2),
    legacy_swap_id: null,
    created_at: '2026-12-04T20:15:40',
    finished_at: null,
    slots: [slotId],
    rolling_back: false,
    placed: false,
    in_recovery: [],
    prepared_folder_id: null,
    recovery_folder_id: null,
    steps: [
      makeStep(1, {
        state: 'verified',
        to_placement: 'prepared',
        file: incoming,
      }),
      makeStep(2, {
        state: 'sent',
        open_write: {
          segment: 'move',
          target: 'RECOVERY',
          source: 'SEASON',
        },
        to_placement: 'recovery',
        file: old,
      }),
      makeStep(3, { file: incoming }),
    ],
    actions: ['retry'],
  };
}

/** A restore of an old swap whose untrash may still land. */
export function makeStoppedRestore(slotId: number, swapId: number): WaitingOp {
  return {
    op_id: 31,
    purpose: 'legacy_restore',
    trigger: 'owner',
    state: 'needs_owner',
    attempt_id: null,
    shown_slot_version: null,
    error_code: 'write_unconfirmed',
    error_detail: null,
    stop: makeStop(1, { dead_read: 'trashed' }),
    legacy_swap_id: swapId,
    created_at: '2026-12-04T20:15:40',
    finished_at: null,
    slots: [slotId],
    rolling_back: false,
    placed: false,
    in_recovery: [],
    prepared_folder_id: null,
    recovery_folder_id: null,
    steps: [
      makeStep(1, {
        action: 'untrash',
        state: 'sent',
        open_write: {
          segment: 'untrash',
          target: null,
          source: null,
        },
        file: makeFile({
          file_ref: 54,
          file_id: 'F000249',
          name: '进击的巨人 S01E03.mkv',
          source_rel_path: '',
          size: null,
          placement: 'trash',
          seen_parent_id: 'SEASON',
          op_id: 31,
        }),
      }),
    ],
    actions: ['retry'],
  };
}

/** A take-back of a rejected release, stopped on a name taken in the inbox. */
export function makeStoppedTakeBack(
  overrides: Partial<WaitingOp> = {}
): WaitingOp {
  return {
    ...makeStoppedRestore(27, 2),
    purpose: 'take_back',
    attempt_id: 7,
    legacy_swap_id: null,
    error_code: 'name_taken',
    stop: makeStop(1),
    name_taken: 'Show - 03 [B].mkv',
    slots: [],
    steps: [
      makeStep(1, {
        action: 'untrash',
        state: 'failed',
        to_placement: 'inbox',
        file: makeFile({
          file_ref: 55,
          file_id: 'F000250',
          name: 'Show - 03 [B].mkv',
          placement: 'trash',
          seen: 'trashed',
          seen_parent_id: 'INBOX',
          op_id: 31,
        }),
      }),
    ],
    ...overrides,
  };
}

export function makeLegacySwap(
  swapId: number,
  slotId: number,
  overrides: Partial<LegacySwap> = {}
): LegacySwap {
  return {
    swap_id: swapId,
    slot_id: slotId,
    episode_key: 'E03',
    official_name: 'Re 从零开始 S01E03',
    from_member_id: 50,
    to_member_id: 51,
    trigger: 'auto_upgrade',
    step: 'failed',
    error_code: 'name_taken',
    error_detail: null,
    retired_file_id: 'F000241',
    retired_action: 'trash',
    leftover: true,
    created_at: '2026-12-04T20:15:40',
    finished_at: null,
    actions: ['probe', 'restore'],
    ...overrides,
  };
}

export function makeDecision(
  overrides: Partial<LedgerDecision> = {}
): LedgerDecision {
  return {
    status: true,
    action: 'replace',
    result: 'done',
    slot_id: 1,
    member_id: 201,
    op_id: 60,
    op_state: 'committed',
    code: null,
    detail: '',
    ...overrides,
  };
}

/** Episode `n` of a waiting pack, with a bound video in use. */
export function makePackEpisode(
  n: number,
  overrides: Partial<PackEpisode> = {}
): PackEpisode {
  return {
    key: `E${String(n).padStart(2, '0')}`,
    label: `第 ${n} 集`,
    number: n,
    special: null,
    received: true,
    guessed: false,
    state: 'waiting',
    slot_id: n,
    slot_version: 2,
    busy: false,
    member_id: 500 + n,
    current: {
      name: `迷宫饭 S01E${String(n).padStart(2, '0')}.mkv`,
      size: 124_000_000,
      codec: 'AVC 8-bit',
      from_pack: false,
      bound: true,
      group: '字幕组',
    },
    bind: null,
    bind_skip: null,
    standing: 'found',
    replaceable: true,
    pack: { codec: 'HEVC 10-bit', size: 111_000_000 },
    ...overrides,
  };
}

/**
 * Episode `n` whose video in use is from before the ledger and unbound;
 * `skip`: why no file of the Season folder may be bound (null: one may).
 */
export function makeOldPackEpisode(
  n: number,
  skip: string | null,
  overrides: Partial<PackEpisode> = {}
): PackEpisode {
  const episode = makePackEpisode(n, overrides);
  return {
    ...episode,
    current: { ...episode.current!, name: null, bound: false },
    bind:
      skip === null
        ? {
            member_id: 100 + n,
            file_id: `OLD${n}`,
            name: `迷宫饭 S01E0${n}.mp4`,
            size: 100,
            fingerprint: `fp${n}`,
          }
        : null,
    bind_skip: skip,
  };
}

/** Episode `n` whose video from before the ledger the last look did not find. */
export function makeLostPackEpisode(
  n: number,
  overrides: Partial<PackEpisode> = {}
): PackEpisode {
  return makeOldPackEpisode(n, 'no_file', {
    standing: 'lost',
    replaceable: false,
    ...overrides,
  });
}

/** The files in the inbox of these episodes' waiting videos. */
export function makePackFiles(episodes: readonly PackEpisode[]): PackFile[] {
  return episodes
    .filter((e) => e.member_id !== null)
    .map((e) => ({
      id: `F${e.member_id}`,
      name: `[字幕组] 迷宫饭 - ${e.number}.mkv`,
      size: e.pack.size,
      slot_id: e.slot_id,
      goes: true,
      spare: true,
    }));
}

export function makePack(overrides: Partial<LedgerPack> = {}): LedgerPack {
  const episodes = overrides.episodes ?? [
    makePackEpisode(1),
    makePackEpisode(2),
    makePackEpisode(3),
  ];
  return {
    torrent_id: 9,
    torrent_name: '[字幕组] 迷宫饭 01-03 [HEVC 10bit]',
    bangumi_id: 1,
    series_id: 1,
    season: 1,
    title: '迷宫饭',
    status: 'waiting',
    answers: ['pack_drop', 'pack_replace'],
    busy: false,
    queued: false,
    attempt_id: 40,
    attempt_state: 'complete',
    group_name: '字幕组',
    codec: 'HEVC 10-bit',
    received: episodes.length,
    promised: episodes.length,
    size: 333_000_000,
    received_files: [],
    manifest: [],
    inbox: makePackFiles(episodes),
    held: [],
    history: [],
    hash: 'aaaa',
    message: '',
    refused: null,
    next_check_at: null,
    can_recheck: false,
    excluded_at: null,
    ...overrides,
    episodes,
  };
}

/**
 * A tidy's PLACE stopped `name_taken` (prod ops 24-31): the release waits in
 * `prepared/`, a file the ledger does not know holds the official name.
 */
export function makeNameTakenOp(opId: number, slotId: number): WaitingOp {
  const name = `迷宫饭 S01E${String(slotId).padStart(2, '0')}.mkv`;
  const video = makeFile({
    file_ref: 500 + opId,
    file_id: `P${opId}`,
    name,
    placement: 'prepared',
    seen_parent_id: 'PREPARED',
    op_id: opId,
  });
  return {
    op_id: opId,
    purpose: 'place',
    trigger: 'auto',
    state: 'needs_owner',
    attempt_id: 900 + opId,
    shown_slot_version: null,
    error_code: 'name_taken',
    error_detail: `step 2: '${name}' (VPtheirs${opId}) holds the name in VPseason`,
    stop: makeStop(2),
    legacy_swap_id: null,
    created_at: '2026-12-05T20:15:40',
    finished_at: null,
    slots: [slotId],
    rolling_back: false,
    placed: false,
    in_recovery: [],
    prepared_folder_id: 'PREPARED',
    recovery_folder_id: null,
    steps: [
      makeStep(1, { file: video, state: 'verified', to_placement: 'prepared' }),
      makeStep(2, { file: video, state: 'failed', detail: 'name_taken' }),
    ],
    actions: ['retry', 'discard'],
    name_taken: name,
  };
}
