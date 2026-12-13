<script lang="ts" setup>
import { h } from 'vue';
import { NButton, NDataTable, NEmpty, NSpin, NTag } from 'naive-ui';

const props = defineProps<{
  bangumiId: number;
}>();

const show = defineModel<boolean>('show', { default: false });

const torrents = ref<any[]>([]);
const loading = ref(false);
const checkedRowKeys = ref<number[]>([]);

const { t, returnUserLangText } = useMyI18n();
const message = useMessage();

const totalCount = computed(() => torrents.value.length);
const absentStatuses = new Set(['missing', 'error', 'queued', 'refused']);
const existCount = computed(
  () => torrents.value.filter((row) => !absentStatuses.has(row.status)).length
);
const dialogTitle = computed(() =>
  totalCount.value > 0
    ? `${t('rss.torrents')} (${existCount.value}/${totalCount.value})`
    : t('rss.torrents')
);

/**
 * Whether Download may be pressed for a row: missing files or an error
 * (e.g. a file deleted on PikPak), an archived episode, or a send PikPak
 * refused. The row's button and Batch Download ask the same question.
 */
function canRedownload(row: any): boolean {
  return (
    row?.status === 'missing' ||
    row?.status === 'error' ||
    row?.status === 'archived' ||
    row?.status === 'refused'
  );
}

const columns = computed<any[]>(() => [
  {
    type: 'selection',
    width: 40,
    fixed: 'left',
  },
  {
    title: t('rss.torrent_name'),
    key: 'name',
    minWidth: 400,
    resizable: true,
    ellipsis: {
      tooltip: true,
    },
  },
  {
    title: 'Status',
    key: 'status',
    width: 100,
    fixed: 'right',
    render: (row: any) => {
      return h(
        NTag,
        {
          type:
            row.status === 'missing' ||
            row.status === 'error' ||
            row.status === 'refused'
              ? 'error'
              : row.status === 'downloading' || row.status === 'queued'
                ? 'info'
                : row.status === 'archived'
                  ? 'warning'
                  : 'success',
          size: 'small',
          round: true,
          title: row.status === 'refused' ? row.refusal : undefined,
        },
        { default: () => row.status }
      );
    },
  },
  {
    title: 'Progress',
    key: 'progress',
    width: 80,
    fixed: 'right',
    render: (row: any) => {
      return !absentStatuses.has(row.status)
        ? `${(row.progress * 100).toFixed(1)}%`
        : '-';
    },
  },
  {
    title: 'Action',
    key: 'action',
    width: 120,
    fixed: 'right',
    render: (row: any) => {
      const allowed = canRedownload(row);
      const queued = row.status === 'queued';
      return h(
        NButton,
        {
          size: 'small',
          type: allowed ? 'primary' : undefined,
          disabled: !allowed || redownloading.value.has(row.id),
          loading: redownloading.value.has(row.id),
          onClick: () => handleDownload(row.id),
        },
        {
          default: () =>
            allowed
              ? t('bangumi.download')
              : t(queued ? 'bangumi.queued' : 'bangumi.downloaded'),
        }
      );
    },
  },
]);

async function getTorrents() {
  if (!props.bangumiId) return;
  loading.value = true;
  try {
    const res = await apiBangumi.getTorrentStatus(props.bangumiId);
    torrents.value = res;
    // Backend returns DB-only rows when the downloader is unreachable.
    // Surface that explicitly so the user knows progress info is stale,
    // not "the page broke".
    const unreachable = res.find(
      (row: any) => row?.status === 'downloader_unreachable'
    );
    if (unreachable) {
      const detail = unreachable.downloader_error || '';
      message.warning(
        returnUserLangText({
          en: detail
            ? `Downloader unreachable: ${detail}`
            : 'Downloader unreachable; showing database state only.',
          'zh-CN': detail
            ? `下载器无法连线：${detail}`
            : '下载器无法连线，仅显示数据库内容。',
        })
      );
    }
  } catch (e: any) {
    // The axios interceptor already toasts the structured msg_en/msg_zh
    // for 4xx/5xx; only surface a generic fallback when the error has no
    // detail at all (e.g. transport-level failure).
    if (!e?.msg_en && !e?.msg_zh) {
      message.error(t('notify.update_failed'));
    }
  } finally {
    loading.value = false;
  }
}

// A re-download may wait for another downloader change (a refresh submit,
// a slow PikPak); its button spins meanwhile and takes no second click.
const redownloading = ref(new Set<number>());

async function handleDownload(torrentId: number) {
  if (redownloading.value.has(torrentId)) return;
  redownloading.value = new Set(redownloading.value).add(torrentId);
  try {
    const res = await apiBangumi.downloadTorrent(torrentId);
    message.success(
      res?.msg_en || res?.msg_zh
        ? returnUserLangText({ en: res.msg_en, 'zh-CN': res.msg_zh })
        : t('notify.update_success')
    );
    getTorrents();
    // The card behind this window counts the episode out at once.
    useBangumiStore().getAll({ force: true });
  } catch (e: any) {
    // The request layer already showed the server's words for these.
    const shown = [404, 406, 409, 500, 502, 503, 504].includes(e?.status);
    if (!(shown && (e?.msg_en || e?.msg_zh))) {
      message.error(
        e?.msg_en || e?.msg_zh
          ? returnUserLangText({ en: e.msg_en || '', 'zh-CN': e.msg_zh || '' })
          : t('notify.update_failed')
      );
    }
  } finally {
    const next = new Set(redownloading.value);
    next.delete(torrentId);
    redownloading.value = next;
  }
}

function serverWords(e: any): string {
  return e?.msg_en || e?.msg_zh
    ? returnUserLangText({ en: e.msg_en || '', 'zh-CN': e.msg_zh || '' })
    : t('notify.update_failed');
}

/**
 * Sends only the selected rows whose own Download button is enabled (not
 * a row whose own request still runs), one request each, and says what
 * really happened: how many were queued, how many were skipped (already
 * downloading, queued or downloaded), how many the server could not queue
 * (409: a live attempt, a torrent qBittorrent shares, ... with the
 * server's own reason), and how many failed otherwise. It never reports
 * "all accepted" unless every selected row was queued.
 */
async function handleBatchDownload() {
  if (checkedRowKeys.value.length === 0) {
    message.warning('Please select torrents first');
    return;
  }

  const requested = [...checkedRowKeys.value];
  const byId = new Map(torrents.value.map((row) => [row.id, row]));
  const sendable = requested.filter(
    (id) => canRedownload(byId.get(id)) && !redownloading.value.has(id)
  );
  const skipped = requested.length - sendable.length;
  let accepted = 0;
  const conflicts: string[] = [];
  const failures: string[] = [];
  redownloading.value = new Set([...redownloading.value, ...sendable]);
  for (const torrentId of sendable) {
    try {
      await apiBangumi.downloadTorrent(torrentId, { quiet: true });
      accepted++;
    } catch (e: any) {
      (e?.status === 409 ? conflicts : failures).push(serverWords(e));
    } finally {
      const next = new Set(redownloading.value);
      next.delete(torrentId);
      redownloading.value = next;
    }
  }

  const total = requested.length;
  const parts = [t('bangumi.batch_download_queued', { accepted, total })];
  if (skipped > 0) {
    parts.push(t('bangumi.batch_download_skipped', { count: skipped }));
  }
  if (conflicts.length > 0) {
    parts.push(
      t('bangumi.batch_download_conflict', {
        count: conflicts.length,
        reason: conflicts[0],
      })
    );
  }
  if (failures.length > 0) {
    parts.push(
      t('bangumi.batch_download_failed', {
        count: failures.length,
        reason: failures[0],
      })
    );
  }
  const text = parts.join(t('bangumi.batch_download_sep'));
  if (accepted === total) {
    message.success(text);
  } else {
    message.warning(text);
  }
  checkedRowKeys.value = [];
  getTorrents();
  if (accepted > 0) useBangumiStore().getAll({ force: true });
}

watch(
  () => props.bangumiId,
  () => {
    if (show.value) {
      getTorrents();
    }
  }
);

watch(show, (val) => {
  if (val) {
    getTorrents();
  } else {
    torrents.value = [];
    checkedRowKeys.value = [];
  }
});
</script>

<template>
  <ab-popup v-model:show="show" :title="dialogTitle" css="!max-w-95vw !w-auto">
    <div class="resize-wrapper-outer">
      <div class="resize-wrapper-inner">
        <div v-if="loading" f-cer h-200>
          <NSpin size="large" />
        </div>
        <div v-else-if="torrents.length === 0" f-cer h-200 flex-col gap-y-12>
          <NEmpty :description="$t('bangumi.no_torrents_hint')">
            <template #icon>
              <div
                class="i-mdi-file-document-outline w-48 h-48 text-gray-400"
              />
            </template>
          </NEmpty>
        </div>
        <div v-else class="flex flex-col h-full bg-white">
          <div
            class="mb-12 flex items-center justify-between px-8 flex-shrink-0"
          >
            <div class="flex items-center gap-x-8 h-34">
              <template v-if="checkedRowKeys.length > 0">
                <span class="text-14 font-medium"
                  >{{ checkedRowKeys.length }} selected</span
                >
                <NButton
                  size="small"
                  type="primary"
                  @click="handleBatchDownload"
                >
                  Batch Download
                </NButton>
              </template>
            </div>
            <NButton size="small" :loading="loading" @click="getTorrents">
              <template #icon>
                <div class="i-mdi-refresh w-16 h-16" />
              </template>
              {{ $t('rss.refresh') }}
            </NButton>
          </div>
          <div class="flex-1 overflow-hidden">
            <NDataTable
              v-model:checked-row-keys="checkedRowKeys"
              :columns="columns"
              :data="torrents"
              :row-key="(row: any) => row.id"
              :scroll-x="1200"
              flex-height
              class="h-full"
              size="small"
            />
          </div>
        </div>
      </div>
    </div>
  </ab-popup>
</template>

<style scoped>
.resize-wrapper-outer {
  position: relative;
  width: 800px;
  height: 600px;
  min-width: 600px;
  min-height: 400px;
  max-width: 90vw;
  max-height: 80vh;
  resize: both;
  overflow: hidden;
  border: 1px solid transparent; /* Helps with resize handle in some browsers */
}

.resize-wrapper-inner {
  position: absolute;
  top: 0;
  left: 0;
  right: 0;
  bottom: 0;
  padding: 4px;
}

/* Ensure fixed columns have background and stay on top */
:deep(.n-data-table .n-data-table-td--fixed-left),
:deep(.n-data-table .n-data-table-th--fixed-left),
:deep(.n-data-table .n-data-table-td--fixed-right),
:deep(.n-data-table .n-data-table-th--fixed-right) {
  background-color: #fff !important;
  z-index: 10 !important;
}

/* Apply background color on hover to fixed cells too */
:deep(.n-data-table .n-data-table-tr:hover .n-data-table-td--fixed-left),
:deep(.n-data-table .n-data-table-tr:hover .n-data-table-td--fixed-right) {
  background-color: #f7f7f7 !important; /* Slightly darker than white */
}

/* Ensure the resize handle is visible and at the very front */
.resize-wrapper-outer::-webkit-resizer {
  background-color: rgba(0, 0, 0, 0.1);
  border-radius: 4px;
}
</style>
