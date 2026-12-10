import type { BangumiRule } from '#/bangumi';
import { ruleTemplate } from '#/bangumi';
import type { Shown } from '#/shown';
import { cardsShown, isStaleView, onStaleView } from '@/utils/stale-view';

/** The 409s of a card edit whose message the owner reads as it is. */
const UPDATE_CONFLICTS = new Set([
  'version_conflict',
  'folder_taken',
  'relocating',
  'op_in_flight',
]);

/** How long a read of the list answers for a return to the page. */
const LIST_TTL = 10_000;

export const useBangumiStore = defineStore('bangumi', () => {
  const message = useMessage();
  const { t, returnUserLangMsg } = useMyI18n();
  const bangumi = ref<BangumiRule[]>();
  const renamingIds = ref<Set<number>>(new Set());
  const editRule = reactive<{
    show: boolean;
    item: BangumiRule;
    /** Why the server refused the last Apply of a title, season, year or
     * offset change that would move the show's files (422), shown in the
     * popup with what the owner can do. */
    refusal: { code: string; message: string } | null;
  }>({
    show: false,
    item: ruleTemplate,
    refusal: null,
  });

  const selectMode = ref(false);
  const selectedIds = ref<Set<number>>(new Set());

  const selectedCount = computed(() => selectedIds.value.size);

  function enterSelectMode() {
    selectMode.value = true;
    selectedIds.value = new Set();
  }

  function exitSelectMode() {
    selectMode.value = false;
    selectedIds.value = new Set();
  }

  function toggleSelect(id: number) {
    const next = new Set(selectedIds.value);
    if (next.has(id)) {
      next.delete(id);
    } else {
      next.add(id);
    }
    selectedIds.value = next;
  }

  function selectAll() {
    if (!bangumi.value) return;
    selectedIds.value = new Set(bangumi.value.map((b) => b.id));
  }

  function isSelected(id: number) {
    return selectedIds.value.has(id);
  }

  function isRenaming(id: number) {
    return renamingIds.value.has(id);
  }

  let listSeq = 0;

  async function loadAll() {
    const seq = ++listSeq;
    const res = await apiBangumi.getAll();
    if (seq !== listSeq) return false;
    const sort = (arr: BangumiRule[]) => arr.sort((a, b) => b.id - a.id);

    const enabled = sort(res.filter((e) => !e.deleted));
    const disabled = sort(res.filter((e) => e.deleted));
    // Each card's X/Y comes with the list: the server counts from its
    // database and its last downloader scan, so the page never waits on
    // PikPak (docs/agents/card-status.md).
    bangumi.value = [...enabled, ...disabled];
  }

  // Coming back to the list within LIST_TTL of a read, with no write since,
  // shows what is cached and asks nothing; later, the cached list stays on
  // screen while it is read again. A change made here reads it at once.
  const listCache = freshRead(loadAll, LIST_TTL);

  function getAll(options?: { force?: boolean }) {
    return listCache.read(options);
  }

  function refreshData() {
    editRule.show = false;
    getAll({ force: true });
  }

  // The list reload can answer after the user reopens the card; hold the
  // saved row (and its new versions) until then. A saved row carries no
  // counts, so the card keeps the ones it has.
  function keepSaved(saved: BangumiRule) {
    if (!bangumi.value) return;
    bangumi.value = bangumi.value.map((b) =>
      b.id === saved.id
        ? {
            ...saved,
            torrent_count: b.torrent_count,
            episode_count: b.episode_count,
            completed_count: b.completed_count,
          }
        : b
    );
  }

  function showRenameBusy(error: any) {
    if (error?.status === 409) {
      message.error(t('notify.rename_busy'));
    } else if (error?.status === 404) {
      message.error(returnUserLangMsg(error) || t('notify.update_failed'));
    }
  }

  function showUpdateConflict(error: any) {
    // axios said the page was out of date and the list reloads.
    if (isStaleView(error)) return;
    if (error?.status === 409) {
      if (UPDATE_CONFLICTS.has(error?.error_type)) {
        // The server says what was kept, e.g. where the files were moved,
        // that the show's files are being moved, or which show already has
        // the folder. The popup stays open so the owner can put the old
        // values back.
        message.error(returnUserLangMsg(error) || t('notify.version_conflict'));
        return;
      }
      showRenameBusy(error);
      return;
    }
    // axios hands a 422 back as the answer's body, with no status.
    if (error?.status === undefined && error?.error_type) {
      // A move of the show's files the ledger cannot make yet: nothing was
      // saved, and the popup says what to do first.
      const text = returnUserLangMsg(error) || t('notify.update_failed');
      editRule.refusal = { code: error.error_type, message: text };
      message.error(text);
      return;
    }
    // updateRule suppresses the axios toast; it still shows these itself.
    if ([401, 406].includes(error?.status)) return;
    // A failed file move saved nothing and says where the files still are.
    message.error(returnUserLangMsg(error) || t('notify.update_failed'));
  }

  const opts = {
    showMessage: true,
    onSuccess() {
      refreshData();
    },
  };

  const update = useApi(apiBangumi.updateRule, {
    showMessage: true,
    onBeforeExecute() {
      editRule.refusal = null;
    },
    onSuccess(res) {
      // A 202 saved row carries the move it opened (`relocating`), so the
      // card shows it at once.
      if (res.data) keepSaved(res.data);
      refreshData();
    },
    onError: showUpdateConflict,
  });
  const enable = useApi(apiBangumi.enableRule, opts);
  const disable = useApi(apiBangumi.disableRule, opts);
  const remove = useApi(apiBangumi.deleteRule, opts);
  const updateRule = update.execute;
  const enableRule = enable.execute;
  const disableRule = disable.execute;
  const deleteRule = remove.execute;
  // A change may wait for another one in the backend's queue (a refresh
  // submit, a slow downloader); its buttons show that and take no second
  // click meanwhile.
  const ruleBusy = computed(() =>
    [update, enable, disable, remove, batchRemove, batchStop].some(
      (call) => call.isLoading.value
    )
  );
  const { execute: refreshPoster } = useApi(apiBangumi.refreshPoster, opts);
  const { execute: backfillSource } = useApi(apiBangumi.backfillSource, opts);

  async function retriggerRename(id: number) {
    if (renamingIds.value.has(id)) return;

    const next = new Set(renamingIds.value);
    next.add(id);
    renamingIds.value = next;

    try {
      const res = await apiBangumi.retriggerRename(id);
      refreshData();
      const msg = returnUserLangMsg(res);
      if (msg) message.success(msg);
    } catch (error) {
      showRenameBusy(error);
    } finally {
      const done = new Set(renamingIds.value);
      done.delete(id);
      renamingIds.value = done;
    }
  }

  const batchOpts = {
    showMessage: true,
    onSuccess() {
      exitSelectMode();
      getAll({ force: true });
    },
  };
  const batchRemove = useApi(apiBangumi.deleteRule, batchOpts);
  const batchStop = useApi(apiBangumi.disableRule, batchOpts);
  const batchDelete = batchRemove.execute;
  const batchDisable = batchStop.execute;

  function openEditPopup(data: BangumiRule) {
    editRule.show = true;
    editRule.refusal = null;
    // The popup edits a copy, so the card keeps what is saved until a save
    // succeeds.
    editRule.item = {
      ...data,
      filter: [...data.filter],
      rss_link: [...data.rss_link],
    };
  }

  /**
   * What the page showed of these cards: the open edit popup's copy for its
   * card, else the list. A delete or disable sends it back, so the server
   * refuses it when a card changed since (`stale_view`).
   */
  function shownOf(ids: number[]): Shown {
    const wanted = new Set(ids);
    const listed = (bangumi.value ?? []).filter((b) => wanted.has(b.id));
    const edited =
      editRule.show && wanted.has(editRule.item.id) ? [editRule.item] : [];
    const editedIds = new Set(edited.map((b) => b.id));
    return cardsShown([
      ...edited,
      ...listed.filter((b) => !editedIds.has(b.id)),
    ]);
  }

  function ruleManage(
    type: 'disable' | 'delete',
    id: number,
    deleteFile: boolean
  ) {
    const shown = shownOf([id]);
    switch (type) {
      case 'disable':
        disableRule(id, deleteFile, shown);
        break;

      case 'delete':
        deleteRule(id, deleteFile, shown);
        break;
    }
  }

  function batchManage(
    type: 'disable' | 'delete',
    ids: number[],
    deleteFile: boolean
  ) {
    const shown = shownOf(ids);
    if (type === 'delete') batchDelete(ids, deleteFile, shown);
    else batchDisable(ids, deleteFile, shown);
  }

  // A change refused because a card moved since the page showed it: the
  // popup holds the old copy, so it closes, and the list reads again.
  onStaleView(refreshData);

  return {
    bangumi,
    editRule,
    renamingIds,
    ruleBusy,
    selectMode,
    selectedIds,
    selectedCount,

    getAll,
    updateRule,
    enableRule,
    disableRule,
    deleteRule,
    refreshPoster,
    retriggerRename,
    backfillSource,
    openEditPopup,
    ruleManage,
    enterSelectMode,
    exitSelectMode,
    toggleSelect,
    selectAll,
    isSelected,
    isRenaming,
    batchDelete,
    batchDisable,
    batchManage,
    shownOf,
  };
});
