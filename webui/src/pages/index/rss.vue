<script lang="tsx" setup>
import { NCheckbox, NDataTable, NDropdown, NEmpty, NTooltip } from 'naive-ui';
import type { DropdownOption } from 'naive-ui';
import type { RSS } from '#/rss';
import { rssTemplate } from '#/rss';
import type { FeedTargets } from '#/shown';
import { isStaleView, onStaleView } from '@/utils/stale-view';

definePage({
  name: 'RSS',
});

const { t, returnUserLangMsg } = useMyI18n();
const { isMobile } = useBreakpointQuery();
const rssStore = useRSSStore();
const { rss, selectedRSS, pendingCounts } = storeToRefs(rssStore);
const {
  getAll,
  refreshPendingCounts,
  deleteOne,
  deleteSelected,
  disableSelected,
  enableSelected,
  refreshRSS,
} = rssStore;

const showEdit = ref(false);
const editRSS = ref<RSS>(rssTemplate);
const refreshPendingCountsAfterReview = () => refreshPendingCounts(true);

// AR Manage Dialog state
const showManageDialog = ref(false);
const manageDialogRssId = ref(0);
const manageDialogRssName = ref('');

function openManageDialog(rss: RSS) {
  manageDialogRssId.value = rss.id;
  manageDialogRssName.value = rss.name;
  showManageDialog.value = true;
}

function handlePendingClick(rss: RSS) {
  if (rss.aggregate) {
    // For aggregate RSS: open the manage dialog
    openManageDialog(rss);
  } else {
    // For non-aggregate RSS: open the recreate dialog to review and re-activate
    handleRecreate(rss.id);
  }
}

// Context menu state
const showContextMenu = ref(false);
const contextMenuX = ref(0);
const contextMenuY = ref(0);
const contextMenuRss = ref<RSS | null>(null);

const contextMenuOptions = computed<DropdownOption[]>(() => {
  const rssItem = contextMenuRss.value;
  if (!rssItem) {
    return [];
  }
  // Show context menu for aggregate RSS (always) or non-aggregate RSS with pending review
  const pendingCount = pendingCounts.value[rssItem.id] || 0;
  if (!rssItem.aggregate && pendingCount === 0) {
    return [];
  }
  return [
    {
      label: rssItem.aggregate
        ? t('rss.manage_bangumi')
        : t('rss.review_pending'),
      key: 'manage',
    },
  ];
});

function handleContextMenu(e: MouseEvent, rss: RSS) {
  e.preventDefault();
  contextMenuRss.value = rss;
  showContextMenu.value = false;
  nextTick().then(() => {
    showContextMenu.value = true;
    contextMenuX.value = e.clientX;
    contextMenuY.value = e.clientY;
  });
}

function handleContextMenuSelect(key: string | number) {
  showContextMenu.value = false;
  if (key === 'manage' && contextMenuRss.value) {
    handlePendingClick(contextMenuRss.value);
  }
}

function handleClickOutside() {
  showContextMenu.value = false;
}

function handleEdit(item: RSS) {
  editRSS.value = { ...item };
  showEdit.value = true;
}

const message = useMessage();

const recreateDialog =
  ref<
    InstanceType<typeof import('./components/ab-rss-recreate.vue').default>
  >();

async function handleRecreate(rssId: number) {
  recreateDialog.value?.open(rssId);
}

// Action dropdown options for each RSS row
const actionOptions: DropdownOption[] = [
  {
    label: t('rss.refresh'),
    key: 'refresh',
  },
  {
    label: t('rss.recreate'),
    key: 'recreate',
  },
  {
    label: t('rss.edit'),
    key: 'edit',
  },
  {
    type: 'divider',
    key: 'd1',
  },
  {
    label: t('rss.delete'),
    key: 'delete',
    props: {
      style: { color: '#e53935' },
    },
  },
];

function handleActionSelect(key: string | number, rss: RSS) {
  switch (key) {
    case 'refresh':
      refreshRSS(rss.id);
      break;
    case 'recreate':
      handleRecreate(rss.id);
      break;
    case 'edit':
      handleEdit(rss);
      break;
    case 'delete':
      handleDeleteRSS(rss);
      break;
  }
}

interface DeleteDialogState {
  show: boolean;
  mode: 'single' | 'batch';
  target: RSS | null;
  // What the delete touches, read when the dialog opens: the list it shows
  // and the versions the delete sends back (`GET /rss/targets`).
  targets: FeedTargets | null;
  loading: boolean;
  deleting: boolean;
}

const deleteDialog = reactive<DeleteDialogState>({
  show: false,
  mode: 'single',
  target: null,
  targets: null,
  loading: false,
  deleting: false,
});

let targetsRequest = 0;

async function openDeleteDialog(mode: 'single' | 'batch', ids: number[]) {
  deleteDialog.mode = mode;
  deleteDialog.targets = null;
  deleteDialog.loading = true;
  deleteDialog.show = true;
  const request = ++targetsRequest;
  try {
    const targets = await apiRSS.targets(ids, 'delete');
    if (request === targetsRequest) deleteDialog.targets = targets;
  } catch {
    if (request === targetsRequest) deleteDialog.show = false;
  } finally {
    if (request === targetsRequest) deleteDialog.loading = false;
  }
}

function handleDeleteRSS(rss: RSS) {
  deleteDialog.target = rss;
  openDeleteDialog('single', [rss.id]);
}

function handleBatchDelete() {
  if (selectedRSS.value.length === 0) return;
  deleteDialog.target = null;
  openDeleteDialog('batch', [...selectedRSS.value]);
}

const deleteTargetCards = computed(() =>
  (deleteDialog.targets?.bangumi ?? []).filter((b) => !b.deleted)
);

async function executeDelete(deleteFile: boolean) {
  const targets = deleteDialog.targets;
  if (!targets || deleteDialog.deleting) return;
  deleteDialog.deleting = true;
  try {
    if (deleteDialog.mode === 'single' && deleteDialog.target) {
      try {
        const answer = await deleteOne(
          deleteDialog.target.id,
          deleteFile,
          targets.shown
        );
        message.success(returnUserLangMsg(answer));
        await getAll();
        await refreshPendingCounts(true);
      } catch (e) {
        // The request is quiet only where axios lets it be: 401 and 406
        // already showed the server's message, and a stale page its own.
        const status = (e as { status?: number } | undefined)?.status;
        if (status !== 401 && status !== 406 && !isStaleView(e)) {
          message.error(t('rss.delete_failed'));
        }
      }
    } else {
      await deleteSelected(deleteFile, targets.shown);
    }
  } finally {
    deleteDialog.deleting = false;
    deleteDialog.show = false;
  }
}

// A delete refused because the list was out of date reloads it.
onStaleView(async () => {
  await getAll();
  await refreshPendingCounts(true);
});

onActivated(async () => {
  await getAll();
  await refreshPendingCounts(true);
});

// A feed's state: the pending-review badge, last refresh, parser,
// aggregate and on/off. ``inline`` lays it out in one wrapping row (the
// phone's card) instead of two right-aligned rows (the table).
function RssStatus({ rss, inline }: { rss: RSS; inline?: boolean }) {
  const pendingCount = pendingCounts.value[rss.id] || 0;
  const first = [
    pendingCount > 0 && (
      <NTooltip trigger="hover">
        {{
          trigger: () => (
            <button
              type="button"
              class="inline-flex items-center px-6 py-2 rounded-10 border-0
                     bg-amber-500 hover:bg-amber-600
                     text-white text-11 font-semibold
                     cursor-pointer transition-colors"
              style={{ gap: '4px' }}
              aria-label={t('rss.pending_review_count', {
                count: pendingCount,
              })}
              onClick={(e: Event) => {
                e.stopPropagation();
                handlePendingClick(rss);
              }}
            >
              <span
                class="i-mdi:alert-circle"
                style={{ width: '12px', height: '12px', flexShrink: 0 }}
              />
              <span>{pendingCount}</span>
            </button>
          ),
          default: () => t('rss.pending_review_count', { count: pendingCount }),
        }}
      </NTooltip>
    ),
    rss.last_status === 'Success' && <ab-tag type="active" title="Success" />,
    rss.last_status === 'Error' && (
      <NTooltip trigger="hover">
        {{
          trigger: () => <ab-tag type="inactive" title="Error" />,
          default: () => rss.last_error,
        }}
      </NTooltip>
    ),
    rss.parser && <ab-tag type="primary" title={rss.parser} />,
  ];
  const second = [
    rss.aggregate && <ab-tag type="primary" title="Agg" />,
    rss.enabled ? (
      <ab-tag type="active" title="On" />
    ) : (
      <ab-tag type="inactive" title="Off" />
    ),
  ];
  if (inline) {
    return (
      <div flex="~ wrap gap-4 items-center">
        {first}
        {second}
      </div>
    );
  }
  return (
    <div flex="~ col gap-y-4 items-end">
      <div flex="~ gap-x-4 items-center">{first}</div>
      <div flex="~ gap-x-4 items-center">{second}</div>
    </div>
  );
}

function RssActions({ rss }: { rss: RSS }) {
  return (
    <NDropdown
      trigger="click"
      placement="bottom-end"
      options={actionOptions}
      onSelect={(key: string | number) => handleActionSelect(key, rss)}
    >
      <button
        type="button"
        class="rss-actions"
        aria-label={t('common.actions')}
        title={t('common.actions')}
      >
        <span class="i-mdi:dots-vertical w-18 h-18" />
      </button>
    </NDropdown>
  );
}

function toggleSelected(id: number, on: boolean) {
  selectedRSS.value = on
    ? [...selectedRSS.value, id]
    : selectedRSS.value.filter((selected) => selected !== id);
}

const RSSTableOptions = computed(() => {
  // Read the counts here so the table renders again when they change.
  void pendingCounts.value;

  const columns = [
    {
      type: 'selection',
    },
    {
      title: t('rss.name'),
      key: 'name',
      className: 'text-h3',
      ellipsis: {
        tooltip: true,
      },
    },
    {
      title: t('rss.url'),
      key: 'url',
      className: 'text-h3',
      ellipsis: {
        tooltip: true,
      },
    },
    {
      title: t('rss.last_update') || 'Last Update',
      key: 'last_update',
      className: 'text-h3',
      width: 160,
      align: 'right',
    },
    {
      title: t('rss.status') || 'Status',
      key: 'status',
      className: 'text-h3',
      align: 'right',
      width: 180,
      render: (rss: RSS) => <RssStatus rss={rss} />,
    },
    {
      title: '',
      key: 'action',
      width: 50,
      align: 'center',
      render: (rss: RSS) => <RssActions rss={rss} />,
    },
  ];

  const rowKey = (rss: RSS) => rss.id;

  const rowProps = (row: RSS) => {
    return {
      onContextmenu: (e: MouseEvent) => handleContextMenu(e, row),
    };
  };

  return {
    columns,
    data: rss.value,
    pagination: false,
    bordered: false,
    rowKey,
    rowProps,
    maxHeight: 500,
  } as unknown as InstanceType<typeof NDataTable>;
});
</script>

<template>
  <div overflow-auto mt-12 flex-grow>
    <ab-container :title="$t('rss.title')">
      <NDataTable
        v-if="!isMobile"
        v-bind="RSSTableOptions"
        :checked-row-keys="selectedRSS"
        @update:checked-row-keys="(e) => (selectedRSS = (e as number[]))"
      ></NDataTable>

      <template v-else>
        <NEmpty v-if="rss.length === 0" class="rss-cards__empty" />
        <ul v-else class="rss-cards">
          <li
            v-for="item in rss"
            :key="item.id"
            class="rss-card"
            :class="selectedRSS.includes(item.id) && 'rss-card--selected'"
            @contextmenu="handleContextMenu($event, item)"
          >
            <NCheckbox
              class="rss-card__check"
              :checked="selectedRSS.includes(item.id)"
              :aria-label="item.name"
              @update:checked="(on: boolean) => toggleSelected(item.id, on)"
            />
            <div class="rss-card__main">
              <div class="rss-card__name">{{ item.name }}</div>
              <div class="rss-card__url" :title="item.url">{{ item.url }}</div>
              <div class="rss-card__meta">
                <RssStatus :rss="item" :inline="true" />
                <span v-if="item.last_update" class="rss-card__time">
                  {{ item.last_update }}
                </span>
              </div>
            </div>
            <RssActions :rss="item" />
          </li>
        </ul>
      </template>

      <div v-if="selectedRSS.length > 0">
        <div line my-12></div>
        <div flex="~ justify-end gap-x-10">
          <ab-button @click="enableSelected">{{ $t('rss.enable') }}</ab-button>
          <ab-button @click="disableSelected">{{
            $t('rss.disable')
          }}</ab-button>
          <ab-button class="type-warn" @click="handleBatchDelete">{{
            $t('rss.delete')
          }}</ab-button>
        </div>
      </div>
    </ab-container>

    <ab-add-rss v-model:show="showEdit" v-model:rss="editRSS" />

    <ab-rss-recreate
      ref="recreateDialog"
      @subscribed="refreshPendingCountsAfterReview"
    />

    <ab-ar-manage
      v-model:show="showManageDialog"
      :rss-id="manageDialogRssId"
      :rss-name="manageDialogRssName"
      @activated="refreshPendingCountsAfterReview"
      @removed="refreshPendingCountsAfterReview"
    />

    <NDropdown
      placement="bottom-start"
      trigger="manual"
      :x="contextMenuX"
      :y="contextMenuY"
      :options="contextMenuOptions"
      :show="showContextMenu"
      @select="handleContextMenuSelect"
      @clickoutside="handleClickOutside"
    />

    <ab-popup
      v-model:show="deleteDialog.show"
      :title="
        deleteDialog.mode === 'single' && deleteDialog.target
          ? $t('rss.delete_confirm', { name: deleteDialog.target.name })
          : $t('rss.delete_many_confirm', { count: selectedRSS.length })
      "
    >
      <div class="rss-delete" :aria-busy="deleteDialog.loading || undefined">
        <p v-if="deleteDialog.loading" class="rss-delete__note">
          {{ $t('rss.delete_targets_loading') }}
        </p>
        <template v-else>
          <p class="rss-delete__note">
            {{
              deleteTargetCards.length
                ? $t('rss.delete_targets', { count: deleteTargetCards.length })
                : $t('rss.delete_targets_none')
            }}
          </p>
          <ul v-if="deleteTargetCards.length" class="rss-delete__list">
            <li v-for="card in deleteTargetCards" :key="card.id">
              <span class="rss-delete__title">{{ card.official_title }}</span>
              <span v-if="card.group_name" class="rss-delete__group">{{
                card.group_name
              }}</span>
            </li>
          </ul>
        </template>
        <p class="rss-delete__note">{{ $t('rss.delete_files_confirm') }}</p>
      </div>
      <div line my-8></div>
      <div f-cer gap-x-10>
        <ab-button
          size="normal"
          type="warn"
          :loading="deleteDialog.loading || deleteDialog.deleting"
          @click="executeDelete(true)"
        >
          {{ $t('rss.delete_with_files') }}
        </ab-button>
        <ab-button
          size="normal"
          :loading="deleteDialog.loading || deleteDialog.deleting"
          @click="executeDelete(false)"
        >
          {{ $t('rss.delete_keep_files') }}
        </ab-button>
      </div>
    </ab-popup>
  </div>
</template>

<style lang="scss" scoped>
// Rendered by RssActions (TSX), which carries no scope attribute.
:deep(.rss-actions) {
  display: flex;
  flex-shrink: 0;
  align-items: center;
  justify-content: center;
  width: 32px;
  height: 32px;
  border: 0;
  border-radius: 8px;
  background: transparent;
  color: #493475;
  cursor: pointer;

  &:hover {
    background: #f1edf9;
  }

  &:focus-visible {
    outline: 2px solid #8a6be0;
  }
}

.rss-cards {
  display: flex;
  flex-direction: column;
  margin: 0;
  padding: 0;
  list-style: none;

  &__empty {
    padding: 24px 0;
  }
}

.rss-card {
  display: flex;
  align-items: flex-start;
  gap: 10px;
  padding: 12px 2px;

  & + & {
    border-top: 1px solid #eee9f7;
  }

  &--selected {
    background: #faf8fe;
  }

  &__check {
    padding-top: 2px;
  }

  &__main {
    display: flex;
    flex: 1;
    flex-direction: column;
    gap: 4px;
    min-width: 0;
  }

  &__name {
    color: #2a1c52;
    font-size: 15px;
    font-weight: 600;
    line-height: 1.35;
    overflow-wrap: anywhere;
  }

  &__url {
    overflow: hidden;
    color: #6b6385;
    font-size: 12px;
    text-overflow: ellipsis;
    white-space: nowrap;
  }

  &__meta {
    display: flex;
    flex-wrap: wrap;
    align-items: center;
    justify-content: space-between;
    gap: 6px 12px;
    margin-top: 4px;
  }

  &__time {
    color: #6b6385;
    font-size: 12px;
  }
}

.rss-delete {
  display: flex;
  flex-direction: column;
  gap: 8px;
  max-width: 360px;
  text-align: left;

  &__note {
    margin: 0;
    font-size: 13px;
    line-height: 1.5;
    color: #6b6385;
  }

  &__list {
    margin: 0;
    padding: 0;
    list-style: none;
    max-height: 180px;
    overflow-y: auto;
    border: 1px solid #e6e1f2;
    border-radius: 6px;

    li {
      display: flex;
      align-items: baseline;
      justify-content: space-between;
      gap: 12px;
      padding: 6px 10px;
      font-size: 13px;

      & + li {
        border-top: 1px solid #f0ecf8;
      }
    }
  }

  &__title {
    color: #2c2640;
    min-width: 0;
    overflow: hidden;
    text-overflow: ellipsis;
    white-space: nowrap;
  }

  &__group {
    flex-shrink: 0;
    font-size: 12px;
    color: #6b6385;
  }
}
</style>
