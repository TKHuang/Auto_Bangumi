import { describe, expect, it } from 'vitest';
import {
  makeEpisode,
  makeFile,
  makeLedgerMember,
  makeRejected,
  makeShow,
  makeStep,
  makeStoppedRestore,
  makeStoppedTakeBack,
  makeUnconfirmedOp,
} from '@/components/ledger/ledger.fixtures';
import type { LedgerFile } from '#/ledger';
import {
  blockReason,
  canPutBack,
  choiceLines,
  indexEpisodes,
  observedPlace,
  officialNote,
  playableState,
  pruneSelection,
  resultTone,
  takeBackPlace,
  toggleKeep,
  toggleMember,
} from '@/utils/ledger';

const twoReleases = () =>
  makeEpisode(1, {
    awaiting: [makeLedgerMember(201), makeLedgerMember(202)],
  });

describe('picking decisions', () => {
  it('takes one new official video per episode', () => {
    const episode = twoReleases();
    let picks = toggleMember({}, episode, 201, 'replace');
    picks = toggleMember(picks, episode, 202, 'replace');

    expect(picks[1].members).toEqual({ 202: 'replace' });
  });

  it('lets one release be taken while another is rejected', () => {
    const episode = twoReleases();
    let picks = toggleMember({}, episode, 201, 'replace');
    picks = toggleMember(picks, episode, 202, 'reject');

    expect(picks[1].members).toEqual({ 201: 'replace', 202: 'reject' });
  });

  it('never keeps the current video and replaces it at once', () => {
    const episode = twoReleases();
    let picks = toggleMember({}, episode, 201, 'replace');
    picks = toggleKeep(picks, episode);
    expect(picks[1]).toMatchObject({ keep: true, members: {} });

    picks = toggleMember(picks, episode, 201, 'replace');
    expect(picks[1].keep).toBe(false);
  });

  it('forgets an episode once its last pick is undone', () => {
    const episode = twoReleases();
    const picks = toggleMember({}, episode, 201, 'reject');

    expect(toggleMember(picks, episode, 201, 'reject')).toEqual({});
  });

  it('drops the picks of an episode that changed since', () => {
    const episode = makeEpisode(1);
    const other = makeEpisode(2);
    let picks = toggleMember({}, episode, 201, 'replace');
    picks = toggleMember(picks, other, 202, 'replace');

    const next = pruneSelection(
      picks,
      new Map([
        [1, { ...episode, slot_version: 3 }],
        [2, other],
      ])
    );

    expect(Object.keys(next.selection)).toEqual(['2']);
    expect(next.dropped).toBe(1);
  });

  it('sends the version the owner saw with every line', () => {
    const episode = makeEpisode(1, { rejected: [makeRejected(301)] });
    let picks = toggleKeep({}, episode);
    picks = toggleMember(picks, episode, 301, 'take_back');

    const lines = choiceLines(picks, indexEpisodes([makeShow([episode])]));

    expect(lines.map((line) => line.item)).toEqual([
      { slot_id: 1, member_id: 201, action: 'keep', shown_slot_version: 2 },
      {
        slot_id: 1,
        member_id: 301,
        action: 'take_back',
        shown_slot_version: 2,
      },
    ]);
  });
});

describe('what may be picked', () => {
  it('tells an old video without a file ID from one out of place', () => {
    const legacy = makeEpisode(1, {
      legacy_without_file_id: true,
      active: makeLedgerMember(101, { file: null }),
    });
    const moved = makeEpisode(2, { legacy_without_file_id: true });

    expect(officialNote(legacy)).toBe('legacy');
    expect(officialNote(moved)).toBe('not_in_place');
    expect(blockReason(legacy, legacy.awaiting[0], 'replace')).toBe(
      'legacy_official'
    );
    expect(blockReason(legacy, legacy.awaiting[0], 'reject')).toBeNull();
  });

  it('blocks every action while an operation is open', () => {
    const episode = makeEpisode(1, { busy: true });

    expect(blockReason(episode, episode.awaiting[0], 'reject')).toBe('busy');
    expect(officialNote(episode)).toBeNull();
  });
});

describe('reading a stopped operation', () => {
  it('offers only a re-read for an unconfirmed write', () => {
    const op = makeUnconfirmedOp(4);

    expect(canPutBack({ ...op, actions: ['retry', 'rollback'] })).toBe(false);
    expect(playableState(op)).toBe('old_unconfirmed');
  });

  it('reports the trash for a restore whose file still reads live', () => {
    const op = makeStoppedRestore(27, 2);

    expect(observedPlace(op, op.steps[0], new Set(['SEASON']))).toEqual({
      where: 'trash',
    });
    expect(playableState(op)).toBe('restore_unconfirmed');
  });

  it('places a file by the folder its open write was sent from', () => {
    const op = makeUnconfirmedOp(4);

    expect(observedPlace(op, op.steps[1])).toEqual({
      where: 'source',
      placement: 'official',
    });
  });

  describe('a refused move of the old video onto the shelf', () => {
    const refusedShelf = (seenIn: string) => {
      const op = makeUnconfirmedOp(4);
      const old = makeFile({
        file_ref: 39,
        placement: 'recovery',
        seen_parent_id: seenIn,
      });
      op.error_code = 'write_refused';
      op.prepared_folder_id = 'D000029';
      op.recovery_folder_id = 'D000030';
      op.steps = [
        makeStep(2, { state: 'verified', to_placement: 'recovery', file: old }),
        makeStep(4, {
          state: 'failed',
          to_placement: 'shelf',
          file: old,
        }),
      ];
      return op;
    };

    it("reads the old video in the op's prepared folder, not where it last settled", () => {
      const op = refusedShelf('D000029');
      expect(observedPlace(op, op.steps[1])).toEqual({
        where: 'op_folder',
        placement: 'prepared',
      });
      expect(op.steps[1].file.placement).toBe('recovery');
    });

    it("reads it in the op's recovery folder while its step is unsettled", () => {
      const op = refusedShelf('D000030');
      expect(observedPlace(op, op.steps[1])).toEqual({
        where: 'op_folder',
        placement: 'recovery',
      });
    });

    it('still cannot tell a folder the op does not own', () => {
      const op = refusedShelf('D999999');
      expect(observedPlace(op, op.steps[1])).toEqual({ where: 'elsewhere' });
    });

    it('still cannot tell a folder when the op named none', () => {
      const op = refusedShelf('D000029');
      op.prepared_folder_id = null;
      op.recovery_folder_id = null;
      expect(observedPlace(op, op.steps[1])).toEqual({ where: 'elsewhere' });
    });

    it('keeps a settled file read in its own recorded folder as recorded', () => {
      const op = refusedShelf('D000030');
      op.steps = [op.steps[0]];
      expect(observedPlace(op, op.steps[0])).toEqual({
        where: 'recorded',
        placement: 'recovery',
      });
    });
  });

  it('calls the season vacant only once the old video verifiably left', () => {
    const op = makeUnconfirmedOp(4);
    op.steps[1].state = 'verified';
    op.steps[1].file = makeFile({ file_ref: 39, placement: 'recovery' });

    expect(playableState(op)).toBe('vacant');
  });

  it('never counts an accepted request as finished', () => {
    expect(resultTone('waiting')).toBe('pending');
    expect(resultTone('needs_owner')).toBe('warn');
    expect(resultTone('rolled_back')).toBe('warn');
    expect(resultTone('done')).toBe('ok');
  });
});

describe('where a stopped take-back left its release', () => {
  const inTrash = makeFile({
    placement: 'trash',
    seen: 'trashed',
    kind: 'subtitle',
  });
  const inInbox = makeFile({ placement: 'inbox', kind: 'subtitle' });
  const stopped = (...files: LedgerFile[]) =>
    makeStoppedTakeBack({
      steps: files.map((file, i) =>
        makeStep(i + 1, { state: 'verified', file: { ...file, file_ref: i } })
      ),
    });

  it('goes by every file when none is a video', () => {
    expect(takeBackPlace(stopped(inTrash))).toBe('trash');
    expect(takeBackPlace(stopped(inInbox, inInbox))).toBe('inbox');
    expect(takeBackPlace(stopped(inInbox, inTrash))).toBe('unsure');
  });

  it('goes by the videos when there is one', () => {
    const video = makeFile({ placement: 'inbox', kind: 'video' });
    expect(takeBackPlace(stopped(video, inTrash))).toBe('inbox');
  });

  it('is unsure with nothing to go by', () => {
    expect(takeBackPlace(stopped())).toBe('unsure');
  });
});

describe('keeping the current video', () => {
  const lines = (episode: ReturnType<typeof twoReleases>, pick: object) =>
    choiceLines(pick as never, indexEpisodes([makeShow([episode])]));

  it('keeps only the releases the page showed when it was picked', () => {
    const shown = twoReleases();
    const picked = toggleKeep({}, shown);
    expect(picked[1].keepOver).toEqual([201, 202]);
    const later = makeEpisode(1, {
      awaiting: [...shown.awaiting, makeLedgerMember(203)],
    });
    expect(lines(later, picked).map((l) => l.item)).toEqual([
      { slot_id: 1, member_id: 201, action: 'keep', shown_slot_version: 2 },
      { slot_id: 1, member_id: 202, action: 'keep', shown_slot_version: 2 },
    ]);
  });

  it('never keeps a release also picked to trash', () => {
    const episode = twoReleases();
    const picked = toggleMember(
      toggleKeep({}, episode),
      episode,
      202,
      'reject'
    );
    expect(
      lines(episode, picked).map((l) => [l.item.member_id, l.item.action])
    ).toEqual([
      [201, 'keep'],
      [202, 'reject'],
    ]);
  });

  it('drops a keep once a release it saw is no longer waiting', () => {
    const episode = twoReleases();
    const picked = toggleKeep({}, episode);
    const moved = makeEpisode(1, {
      awaiting: [makeLedgerMember(202)],
      set_aside: [makeLedgerMember(201)],
    });
    const pruned = pruneSelection(picked, new Map([[1, moved]]));
    expect(pruned).toEqual({ selection: {}, dropped: 1 });
  });

  it('lets a set-aside release be used or trashed, not switched', () => {
    const aside = makeLedgerMember(203);
    const episode = makeEpisode(1, { awaiting: [], set_aside: [aside] });
    const picked = toggleMember({}, episode, 203, 'replace');
    expect(pruneSelection(picked, new Map([[1, episode]])).dropped).toBe(0);
    const wrong = toggleMember({}, episode, 203, 'switch');
    expect(pruneSelection(wrong, new Map([[1, episode]])).dropped).toBe(1);
  });
});
