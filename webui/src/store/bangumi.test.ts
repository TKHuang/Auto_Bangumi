import { createPinia, setActivePinia } from 'pinia';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { useBangumiStore } from '@/store/bangumi';
import { apiBangumi } from '@/api/bangumi';
import { useMessage } from '@/hooks/useMessage';
import { ruleTemplate } from '#/bangumi';
import { noteWrite } from '@/utils/fresh-read';
import { announceStaleView } from '@/utils/stale-view';

vi.mock('@/api/bangumi', () => ({
  apiBangumi: {
    updateRule: vi.fn(),
    retriggerRename: vi.fn(),
    disableRule: vi.fn().mockResolvedValue({ msg_en: '', msg_zh: '' }),
    deleteRule: vi.fn().mockResolvedValue({ msg_en: '', msg_zh: '' }),
    getAll: vi.fn().mockResolvedValue([]),
  },
}));
vi.mock('@/hooks/useMessage', () => {
  const message = { success: vi.fn(), error: vi.fn(), warning: vi.fn() };
  return { useMessage: () => message };
});
vi.mock('@/hooks/useMyI18n', () => ({
  useMyI18n: () => ({
    t: (key: string) => key,
    returnUserLangMsg: (res: { msg_en: string }) => res.msg_en,
    returnUserLangText: (texts: Record<string, string>) => texts.en,
  }),
}));

describe('bangumi store updateRule', () => {
  beforeEach(() => {
    setActivePinia(createPinia());
    vi.mocked(useMessage().error).mockClear();
  });

  it('shows the server message when the rule was changed elsewhere', async () => {
    vi.mocked(apiBangumi.updateRule).mockRejectedValue({
      status: 409,
      error_type: 'version_conflict',
      msg_en: 'Its files were moved to /downloads/New/Season 1',
      msg_zh: '',
    });
    const store = useBangumiStore();
    store.editRule.show = true;

    await store.updateRule(1, { ...ruleTemplate, id: 1, version: 3 });

    expect(useMessage().error).toHaveBeenCalledWith(
      'Its files were moved to /downloads/New/Season 1'
    );
    expect(store.editRule.show).toBe(true);
  });

  it('asks the user to reload when a conflict carries no message', async () => {
    vi.mocked(apiBangumi.updateRule).mockRejectedValue({
      status: 409,
      error_type: 'version_conflict',
      msg_en: '',
      msg_zh: '',
    });
    const store = useBangumiStore();

    await store.updateRule(1, { ...ruleTemplate, id: 1, version: 3 });

    expect(useMessage().error).toHaveBeenCalledWith('notify.version_conflict');
  });

  it('still reports a busy rename as a busy rename', async () => {
    vi.mocked(apiBangumi.updateRule).mockRejectedValue({
      status: 409,
      msg_en: 'Rename is already in progress.',
      msg_zh: '',
    });
    const store = useBangumiStore();

    await store.updateRule(1, { ...ruleTemplate, id: 1 });

    expect(useMessage().error).toHaveBeenCalledWith('notify.rename_busy');
  });

  it('says the show is being moved, and keeps the popup open', async () => {
    vi.mocked(apiBangumi.updateRule).mockRejectedValue({
      status: 409,
      error_type: 'relocating',
      msg_en: 'The files of card 1 are being moved to a new folder.',
      msg_zh: '',
    });
    const store = useBangumiStore();
    store.editRule.show = true;

    await store.updateRule(1, { ...ruleTemplate, id: 1, season: 2 });

    expect(useMessage().error).toHaveBeenCalledWith(
      'The files of card 1 are being moved to a new folder.'
    );
    expect(store.editRule.show).toBe(true);
    expect(store.editRule.refusal).toBeNull();
  });

  it('keeps a 422 refusal in the popup so it can say what to do first', async () => {
    // utils/axios.ts rejects a 422 with the answer's body as it is.
    vi.mocked(apiBangumi.updateRule).mockRejectedValue({
      error_type: 'legacy_unbound',
      msg_en: 'Confirm the old videos of Show under Episode versions first.',
      msg_zh: '',
    });
    const store = useBangumiStore();
    store.editRule.show = true;

    await store.updateRule(1, { ...ruleTemplate, id: 1, season: 2 });

    expect(store.editRule.show).toBe(true);
    expect(store.editRule.refusal).toEqual({
      code: 'legacy_unbound',
      message: 'Confirm the old videos of Show under Episode versions first.',
    });
    expect(useMessage().error).toHaveBeenCalledWith(
      'Confirm the old videos of Show under Episode versions first.'
    );

    vi.mocked(apiBangumi.updateRule).mockResolvedValue({
      msg_en: 'ok',
      msg_zh: '',
    });
    await store.updateRule(1, { ...ruleTemplate, id: 1, season: 2 });
    expect(store.editRule.refusal).toBeNull();
  });

  it('opening another card forgets the last refusal', () => {
    const store = useBangumiStore();
    store.editRule.refusal = { code: 'legacy_unbound', message: 'x' };

    store.openEditPopup({ ...ruleTemplate, id: 2 });

    expect(store.editRule.refusal).toBeNull();
  });

  it('shows a 202 move on the card at once and closes the popup', async () => {
    const moving = {
      op_id: 7,
      state: 'planned',
      error_code: null,
      done: 0,
      total: 4,
      from: {
        title: 'Show',
        season: 1,
        year: null,
        offset: 0,
        path: '/Bangumi/Show/Season 1',
      },
      to: {
        title: 'Show',
        season: 2,
        year: null,
        offset: 0,
        path: '/Bangumi/Show/Season 2',
      },
      cleanup: null,
    };
    vi.mocked(apiBangumi.getAll).mockReturnValueOnce(new Promise(() => {}));
    vi.mocked(apiBangumi.updateRule).mockResolvedValue({
      msg_en: 'Moving',
      msg_zh: '',
      data: { ...ruleTemplate, id: 1, relocating: moving },
    });
    const store = useBangumiStore();
    store.bangumi = [{ ...ruleTemplate, id: 1 }];
    store.openEditPopup({ ...ruleTemplate, id: 1 });

    await store.updateRule(1, { ...ruleTemplate, id: 1, season: 2 });

    expect(store.editRule.show).toBe(false);
    expect(store.bangumi?.[0].relocating).toEqual(moving);
  });

  it('says which show already has the folder, and keeps the popup open', async () => {
    vi.mocked(apiBangumi.updateRule).mockRejectedValue({
      status: 409,
      error_type: 'folder_taken',
      msg_en:
        'Another show already saves to /downloads/Bangumi/Other／Show/Season 1.',
      msg_zh: '',
    });
    const store = useBangumiStore();
    store.editRule.show = true;

    await store.updateRule(1, {
      ...ruleTemplate,
      id: 1,
      official_title: 'Other/Show',
    });

    expect(useMessage().error).toHaveBeenCalledWith(
      'Another show already saves to /downloads/Bangumi/Other／Show/Season 1.'
    );
    expect(store.editRule.show).toBe(true);
  });

  it('shows the server message when the rule is gone', async () => {
    vi.mocked(apiBangumi.updateRule).mockRejectedValue({
      status: 404,
      msg_en: 'Bangumi 1 not found.',
      msg_zh: '',
    });
    const store = useBangumiStore();

    await store.updateRule(1, { ...ruleTemplate, id: 1 });

    expect(useMessage().error).toHaveBeenCalledWith('Bangumi 1 not found.');
  });

  it('shows the server message when a re-rename finds no bangumi', async () => {
    vi.mocked(apiBangumi.retriggerRename).mockRejectedValue({
      status: 404,
      msg_en: 'Bangumi 1 not found.',
      msg_zh: '',
    });
    const store = useBangumiStore();

    await store.retriggerRename(1);

    expect(useMessage().error).toHaveBeenCalledWith('Bangumi 1 not found.');
  });

  it('holds the saved row before the list reload answers', async () => {
    const loaded = {
      ...ruleTemplate,
      id: 1,
      version: 1,
      series_version: 1,
      torrent_count: 3,
      episode_count: 2,
      completed_count: 2,
    };
    vi.mocked(apiBangumi.getAll).mockResolvedValueOnce([loaded]);
    const store = useBangumiStore();
    await store.getAll();
    vi.mocked(apiBangumi.getAll).mockReturnValueOnce(new Promise(() => {}));
    vi.mocked(apiBangumi.updateRule).mockResolvedValue({
      msg_en: 'ok',
      msg_zh: '',
      data: {
        ...loaded,
        filter: ['first'],
        version: 2,
        torrent_count: 0,
        episode_count: 0,
        completed_count: null,
      },
    });

    store.openEditPopup(store.bangumi![0]);
    await store.updateRule(1, { ...store.editRule.item, filter: ['first'] });

    expect(store.bangumi![0]).toMatchObject({
      filter: ['first'],
      version: 2,
      torrent_count: 3,
      episode_count: 2,
      completed_count: 2,
    });
    store.openEditPopup(store.bangumi![0]);
    expect(store.editRule.item.version).toBe(2);
  });

  it('shows the server message when a failed file move saved nothing', async () => {
    vi.mocked(apiBangumi.updateRule).mockRejectedValue({
      status: 502,
      msg_en:
        'Files are still in /old/Season 1. Nothing was saved; save again.',
      msg_zh: '',
    });
    const store = useBangumiStore();
    store.editRule.show = true;

    await store.updateRule(1, { ...ruleTemplate, id: 1 });

    expect(useMessage().error).toHaveBeenCalledWith(
      'Files are still in /old/Season 1. Nothing was saved; save again.'
    );
    expect(store.editRule.show).toBe(true);
  });

  it('says the update failed when a server error carries no message', async () => {
    vi.mocked(apiBangumi.updateRule).mockRejectedValue({
      status: 500,
      msg_en: '',
      msg_zh: '',
    });
    const store = useBangumiStore();

    await store.updateRule(1, { ...ruleTemplate, id: 1 });

    expect(useMessage().error).toHaveBeenCalledWith('notify.update_failed');
  });

  it('leaves the card as it was while the popup edits a copy', async () => {
    vi.mocked(apiBangumi.getAll).mockResolvedValueOnce([
      { ...ruleTemplate, id: 1, official_title: 'Old', filter: ['720'] },
    ]);
    const store = useBangumiStore();
    await store.getAll();

    store.openEditPopup(store.bangumi![0]);
    store.editRule.item.official_title = 'Unsaved';
    store.editRule.item.filter.push('1080');

    expect(store.bangumi![0].official_title).toBe('Old');
    expect(store.bangumi![0].filter).toEqual(['720']);
  });
});

describe('bangumi store list cache', () => {
  const row = (id: number, completed: number | null = 2) => ({
    ...ruleTemplate,
    id,
    torrent_count: 3,
    episode_count: 3,
    completed_count: completed,
  });

  beforeEach(() => {
    setActivePinia(createPinia());
    vi.mocked(apiBangumi.getAll)
      .mockReset()
      .mockResolvedValue([row(1)]);
  });

  afterEach(() => {
    vi.useRealTimers();
  });

  it('asks nothing when the page shows again within ten seconds', async () => {
    vi.useFakeTimers();
    const store = useBangumiStore();
    await store.getAll();
    vi.advanceTimersByTime(9_000);
    await store.getAll();
    expect(apiBangumi.getAll).toHaveBeenCalledTimes(1);
  });

  it('shows the counts with the list, from one request', async () => {
    vi.mocked(apiBangumi.getAll).mockResolvedValueOnce([row(1, 2), row(2, 0)]);
    const store = useBangumiStore();
    await store.getAll();
    expect(apiBangumi.getAll).toHaveBeenCalledTimes(1);
    expect(store.bangumi!.map((b) => [b.id, b.completed_count])).toEqual([
      [2, 0],
      [1, 2],
    ]);
  });

  it('keeps the cached list on screen while an old one is read again', async () => {
    vi.useFakeTimers();
    const store = useBangumiStore();
    await store.getAll();
    expect(store.bangumi![0].completed_count).toBe(2);

    vi.advanceTimersByTime(10_000);
    let answer!: (rows: ReturnType<typeof row>[]) => void;
    vi.mocked(apiBangumi.getAll).mockReturnValueOnce(
      new Promise((resolve) => {
        answer = resolve;
      })
    );
    const reading = store.getAll();
    expect(store.bangumi!.map((b) => [b.id, b.completed_count])).toEqual([
      [1, 2],
    ]);

    answer([row(1, 3), row(2, 1)]);
    await reading;
    expect(store.bangumi!.map((b) => [b.id, b.completed_count])).toEqual([
      [2, 1],
      [1, 3],
    ]);
  });

  it('reads again at once after a write went out', async () => {
    const store = useBangumiStore();
    await store.getAll();
    noteWrite();
    await store.getAll();
    expect(apiBangumi.getAll).toHaveBeenCalledTimes(2);
  });

  it('reads again when forced, as a re-download does', async () => {
    const store = useBangumiStore();
    await store.getAll();
    vi.mocked(apiBangumi.getAll).mockResolvedValueOnce([row(1, 1)]);
    await store.getAll({ force: true });
    expect(apiBangumi.getAll).toHaveBeenCalledTimes(2);
    expect(store.bangumi![0].completed_count).toBe(1);
  });

  it('shares one read between callers that ask at once', async () => {
    const store = useBangumiStore();
    await Promise.all([store.getAll(), store.getAll()]);
    expect(apiBangumi.getAll).toHaveBeenCalledTimes(1);
  });
});

describe('bangumi store destructive changes', () => {
  beforeEach(() => {
    setActivePinia(createPinia());
    vi.mocked(apiBangumi.disableRule).mockClear();
    vi.mocked(apiBangumi.deleteRule).mockClear();
  });

  function card(id: number, version: number) {
    return { ...ruleTemplate, id, version };
  }

  it('sends the version each card had on the page', async () => {
    const store = useBangumiStore();
    store.bangumi = [card(1, 4), card(2, 9)];

    store.ruleManage('delete', 1, true);
    store.batchManage('disable', [1, 2], false);

    expect(apiBangumi.deleteRule).toHaveBeenCalledWith(1, true, {
      cards: { '1': 4 },
    });
    expect(apiBangumi.disableRule).toHaveBeenCalledWith([1, 2], false, {
      cards: { '1': 4, '2': 9 },
    });
  });

  it('sends what the open edit popup showed, not a list read after it', async () => {
    const store = useBangumiStore();
    store.bangumi = [card(1, 6)];
    store.editRule.show = true;
    store.editRule.item = card(1, 5);

    store.ruleManage('disable', 1, true);

    expect(apiBangumi.disableRule).toHaveBeenCalledWith(1, true, {
      cards: { '1': 5 },
    });
  });

  it('closes the old popup and reads the list again when a change was stale', async () => {
    const store = useBangumiStore();
    store.editRule.show = true;
    vi.mocked(apiBangumi.getAll).mockClear();

    announceStaleView();

    expect(store.editRule.show).toBe(false);
    expect(apiBangumi.getAll).toHaveBeenCalled();
  });
});
