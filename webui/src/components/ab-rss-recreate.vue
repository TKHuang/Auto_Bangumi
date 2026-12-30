<script lang="ts" setup>
import { until, useDebounceFn } from '@vueuse/core';
import { onBeforeUnmount } from 'vue';
import type { SubscribeAnswer } from '#/api';
import type { BangumiAPI, BangumiRule } from '#/bangumi';
import { ruleTemplate } from '#/bangumi';
import type { RSS } from '#/rss';
import type { Shown } from '#/shown';
import { isStaleView } from '@/utils/stale-view';
import { needsBangumiRuleReview } from '@/utils/review-status';

type TorrentPreview = Awaited<
  ReturnType<typeof apiDownload.analysisTorrents>
>[number];

const props = withDefaults(
  defineProps<{
    autoDeleteOnCancel?: boolean;
  }>(),
  {
    autoDeleteOnCancel: false,
  }
);

const emit = defineEmits<{
  cancelled: [rssId: number];
  subscribed: [rssId: number];
}>();

const show = defineModel<boolean>('show', { default: false });

const rssId = ref(0);
const shown = ref<Shown>({});
const rssItem = ref<RSS | null>(null);

const bangumiList = ref<BangumiRule[]>([]);
const isBatch = computed(() => bangumiList.value.length > 1);

// Track which bangumi is currently expanded for preview (batch only)
const expandedIndex = ref<number | null>(null);

// Track if we're in pending review mode (official_title should be read-only)
const isPendingReview = ref(false);

// Parsing error state (shown as warning above the single rule built from partial data)
const parsingError = reactive({
  hasError: false,
  msgEn: '',
  msgZh: '',
});

// Track if subscription was completed
const subscriptionCompleted = ref(false);

const loading = reactive({
  bangumi: false,
  subscribe: false,
});

const deleteFilesDialog = reactive<{
  show: boolean;
  action: 'subscribe';
}>({
  show: false,
  action: 'subscribe',
});

// Request cancellation management
let abortController: AbortController | null = null;

// Torrent previews per bangumi (keyed by index in bangumiList)
const previews = ref<Map<number, TorrentPreview[]>>(new Map());
const previewLoading = ref<Set<number>>(new Set());
// Indexes whose latest preview request failed and that show no preview for
// their current parameters, so subscribe sends no keep/exclude choices for them
// and the backend downloads exactly what the filter allows.
const previewFailed = ref<Set<number>>(new Set());
// Indexes whose filter was edited and whose reload still waits for the debounce
const editedPreviews = ref<Set<number>>(new Set());
// Parameters of the latest preview request per index, and a counter bumped on
// every list reset. A response is applied only when it was sent for the
// current list with the latest parameters, so a reply for a closed dialog or
// an older filter never lands on the current list, while any reply for the
// current parameters still counts. Replies are applied in request order: one
// sent before the reply already shown is dropped, so a slow duplicate never
// overwrites keep/exclude choices made on a newer preview, while a reload sent
// later (card expand, filter change) still replaces it.
// A reply for the same parameters as the preview shown keeps the torrents the
// user clicked, matched by hash, so a retry, a resent request or a card-expand
// reload shows new episodes without undoing those clicks. A reply for other
// parameters starts from its own defaults.
const latestPreviewKey = new Map<number, string>();
const appliedPreviewKey = new Map<number, string>();
const appliedPreviewSequence = new Map<number, number>();
const userChoices = new Map<number, Map<string, boolean>>();
let previewSequence = 0;
let previewGeneration = 0;

// Unified loading state for preventing accidental close
const isAnyLoading = computed(
  () => loading.bangumi || loading.subscribe || previewLoading.value.size > 0
);

// Closing resets the list generation, so a parse or preview reply that arrives
// later is dropped. Only a subscribe in flight keeps the dialog open, because
// closing would report the dialog as cancelled while it subscribes.
const canClose = computed(() => !loading.subscribe);

// Subscribe sends the keep/exclude choices of the shown previews, so it waits
// until every edited or reloading preview matches its rule again.
const previewsPending = computed(
  () => previewLoading.value.size > 0 || editedPreviews.value.size > 0
);

function previewOf(index: number) {
  return previews.value.get(index) || [];
}

function hashesOf(torrents: TorrentPreview[]) {
  return torrents.map((t) => t.hash).filter((h): h is string => h !== null);
}

// Resends every preview still loading, for a reply that never comes. A reply
// to the older request is applied only if it arrives before the resent one.
function retryLoadingPreviews() {
  [...previewLoading.value].forEach((index) => loadPreview(index));
}

function ruleNeedsReview(index: number, b: BangumiRule) {
  return needsBangumiRuleReview({
    pendingReview: b.pending_review,
    previewLoaded: previews.value.has(index),
    previewLoading: previewLoading.value.has(index),
    torrents: previewOf(index),
  });
}

// A single bangumi previews the RSS itself. In a batch, each bangumi previews
// its season-specific RSS when it has one, else the RSS filtered by title_raw.
function previewRequest(
  b: BangumiRule
): Parameters<typeof apiDownload.analysisTorrents> | null {
  const feed = rssItem.value;
  if (!feed) return null;
  const filter = b.filter.join(',');
  if (!isBatch.value) return feed.url ? [feed, filter] : null;
  const seasonUrl = b.rss_link[0];
  if (seasonUrl && seasonUrl !== feed.url) {
    return [{ ...feed, url: seasonUrl }, filter];
  }
  return feed.url ? [feed, filter, b.title_raw] : null;
}

async function loadPreview(index: number) {
  const b = bangumiList.value[index];
  if (!b) return;
  const request = previewRequest(b);
  if (!request) return;

  const key = JSON.stringify(request);
  const generation = previewGeneration;
  const sequence = ++previewSequence;
  const isCurrent = () =>
    generation === previewGeneration && latestPreviewKey.get(index) === key;
  latestPreviewKey.set(index, key);
  previewLoading.value.add(index);
  previewFailed.value.delete(index);
  try {
    const torrents = await apiDownload.analysisTorrents(...request);
    if (isCurrent() && sequence > (appliedPreviewSequence.get(index) ?? 0)) {
      const choices =
        appliedPreviewKey.get(index) === key
          ? userChoices.get(index)
          : undefined;
      if (!choices) userChoices.delete(index);
      previews.value.set(
        index,
        choices
          ? torrents.map((torrent) => {
              const filter = torrent.hash
                ? choices.get(torrent.hash)
                : undefined;
              return filter === undefined ? torrent : { ...torrent, filter };
            })
          : torrents
      );
      appliedPreviewSequence.set(index, sequence);
      appliedPreviewKey.set(index, key);
      previewFailed.value.delete(index);
    }
  } catch (e) {
    console.error(e);
    // A preview shown for other parameters must not survive a failed reload:
    // subscribe would send its choices with the new filter.
    if (isCurrent() && appliedPreviewKey.get(index) !== key) {
      previews.value.delete(index);
      appliedPreviewKey.delete(index);
      previewFailed.value.add(index);
    }
  } finally {
    if (isCurrent()) {
      previewLoading.value.delete(index);
    }
  }
}

// Create debounced functions per bangumi
const debouncedLoadPreview = new Map<number, () => void>();

// A debounce scheduled before a list reset belongs to the old list, so it does
// nothing when it fires after the reset.
function getDebouncedLoadPreview(index: number) {
  if (!debouncedLoadPreview.has(index)) {
    const generation = previewGeneration;
    debouncedLoadPreview.set(
      index,
      useDebounceFn(() => {
        if (generation !== previewGeneration) return;
        editedPreviews.value.delete(index);
        loadPreview(index);
      }, 300)
    );
  }
  return debouncedLoadPreview.get(index)!;
}

// Filters as the list was last filled or edited. Filling or resetting the list
// goes through setBangumiList, which records them, so only a user edit to a
// filter differs here and reloads that preview. Filling the list already
// loads each preview once.
let seenFilters: string[] = [];

function setBangumiList(list: BangumiRule[]) {
  bangumiList.value = list;
  seenFilters = list.map((b) => JSON.stringify(b.filter));
}

watch(
  () => bangumiList.value.map((b) => JSON.stringify(b.filter)),
  (filters) => {
    filters.forEach((filter, index) => {
      if (filter !== seenFilters[index]) {
        editedPreviews.value.add(index);
        getDebouncedLoadPreview(index)();
      }
    });
    seenFilters = filters;
  }
);

const { t, returnUserLangText } = useMyI18n();
const message = useMessage();
const { getAll } = useBangumiStore();

// Error type guard for parsing failures
interface BangumiParsingFailedError {
  status: boolean;
  status_code: number;
  error_type: string;
  msg_en: string;
  msg_zh: string;
  partial_data: {
    raw_title: string;
    group: string | null;
    season: number | null;
    resolution: string | null;
    subtitle: string | null;
  };
}

function isBangumiParsingFailedError(
  err: unknown
): err is BangumiParsingFailedError {
  return (
    typeof err === 'object' &&
    err !== null &&
    'error_type' in err &&
    (err as BangumiParsingFailedError).error_type === 'bangumi_parsing_failed'
  );
}

function handleParsingFailedError(
  err: BangumiParsingFailedError,
  pendingBangumi: BangumiAPI[]
) {
  // Store error info for display
  parsingError.hasError = true;
  parsingError.msgEn = err.msg_en;
  parsingError.msgZh = err.msg_zh;

  // Create skeleton BangumiRule from partial data - show in ab-rule form directly
  const partial = err.partial_data;

  // If there's a pending bangumi, use its official_title (read-only)
  let officialTitle = '';
  if (pendingBangumi.length > 0) {
    officialTitle = pendingBangumi[0].official_title;
    isPendingReview.value = true;
  }

  setBangumiList([
    {
      ...ruleTemplate,
      rss_id: rssId.value,
      official_title: officialTitle, // Prefill from pending if exists, otherwise empty
      title_raw: partial.raw_title || '',
      season: partial.season ?? 1,
      group_name: partial.group || '',
      dpi: partial.resolution || '',
      subtitle: partial.subtitle || '',
      filter: [], // Empty filter - user can adjust
      rss_link: rssItem.value?.url ? [rssItem.value.url] : [],
    },
  ]);

  // Load torrents for preview (may show all since no filter)
  loadPreview(0);
}

function resetBangumi() {
  setBangumiList([]);
  previews.value.clear();
  latestPreviewKey.clear();
  appliedPreviewKey.clear();
  appliedPreviewSequence.clear();
  userChoices.clear();
  previewGeneration += 1;
  previewLoading.value.clear();
  previewFailed.value.clear();
  editedPreviews.value.clear();
  debouncedLoadPreview.clear();
  expandedIndex.value = null;
  parsingError.hasError = false;
  isPendingReview.value = false;
}

// Cleanup function to reset state and cancel pending requests
function cleanupState() {
  // Cancel any pending requests
  if (abortController) {
    abortController.abort();
    abortController = null;
  }

  resetBangumi();
  shown.value = {};
  parsingError.msgEn = '';
  parsingError.msgZh = '';

  // Reset loading states
  loading.bangumi = false;
  loading.subscribe = false;
}

// Watch for dialog close to cleanup
watch(show, (visible) => {
  if (!visible) {
    // If dialog is closing without subscription and autoDeleteOnCancel is true
    if (
      props.autoDeleteOnCancel &&
      !subscriptionCompleted.value &&
      rssId.value
    ) {
      emit('cancelled', rssId.value);
    }
    cleanupState();
  }
});

// An unmounted dialog is closed: its loads still in flight call nothing more.
onBeforeUnmount(() => {
  previewGeneration += 1;
  previewLoading.value.clear();
});

defineExpose({
  async open(id: number) {
    // Cleanup any previous state first
    cleanupState();

    subscriptionCompleted.value = false;
    rssId.value = id;
    loading.bangumi = true;
    show.value = true;

    // Create new abort controller for this session
    abortController = new AbortController();

    await loadBangumi();
  },
});

// A pending bangumi keeps its official_title (read-only) to prevent duplicates.
// One bangumi takes the first pending title. A batch matches by rss_link, the
// season feed that carries the bangumi's Mikan identity: saved rows have no
// title_raw (the pending API returns ""), and the feed's own URL is shared by
// every bangumi without a season feed, so it identifies none of them.
function officialTitleFor(
  b: BangumiAPI,
  data: BangumiAPI[],
  pendingBangumi: BangumiAPI[]
) {
  if (data.length === 1) {
    return pendingBangumi.length > 0
      ? pendingBangumi[0].official_title
      : b.official_title;
  }
  const feedUrl = rssItem.value?.url;
  const matches =
    b.rss_link && b.rss_link !== feedUrl
      ? pendingBangumi.filter((p) => p.rss_link === b.rss_link)
      : [];
  // Several pending bangumi on one season feed cannot tell which is which.
  return (
    (matches.length === 1 && matches[0].official_title) || b.official_title
  );
}

async function loadBangumi() {
  loading.bangumi = true;
  resetBangumi();
  const generation = previewGeneration;
  const closed = () => generation !== previewGeneration;

  // Fetch pending bangumi first (outside inner try-catch so it's available in error handling)
  let pendingBangumi: BangumiAPI[] = [];

  try {
    const rss = await apiRSS.get();
    if (closed()) return;
    rssItem.value = rss.find((r) => r.id === rssId.value) || null;

    try {
      pendingBangumi = await apiRSS.getPendingBangumi(rssId.value);
    } catch {
      // Ignore errors - proceed with fresh parse
    }
    if (closed()) return;

    // What the subscribe replaces, read before the preview: it sends this
    // back, so a card that changes meanwhile stops it (`stale_view`).
    const targets = await apiRSS.targets([rssId.value], 'recreate');
    if (closed()) return;
    shown.value = targets.shown;

    const data = await apiRSS.recreate(rssId.value);
    if (closed()) return;

    if (data && data.length > 0) {
      setBangumiList(
        data.map((b) => ({
          ...b,
          official_title: officialTitleFor(b, data, pendingBangumi),
          filter: b.filter.split(','),
          rss_link: b.rss_link.split(','),
        }))
      );
      isPendingReview.value = pendingBangumi.length > 0;

      // A batch keeps the skeleton until every preview has loaded, including
      // one resent from the skeleton's retry button.
      bangumiList.value.forEach((_, i) => loadPreview(i));
      if (isBatch.value) {
        await until(() => previewLoading.value.size === 0).toBe(true);
        if (closed()) return;
        expandedIndex.value = 0;
      }
    } else {
      message.info(t('rss.no_new_rules'));
      show.value = false;
    }
  } catch (e) {
    if (closed()) return;
    // Check if this is a bangumi parsing failed error
    if (isBangumiParsingFailedError(e)) {
      handleParsingFailedError(e, pendingBangumi);
    } else {
      message.error(t('notify.update_failed'));
      show.value = false;
    }
  } finally {
    if (!closed()) loading.bangumi = false;
  }
}

function toggleExpand(index: number) {
  if (expandedIndex.value === index) {
    expandedIndex.value = null;
  } else {
    expandedIndex.value = index;
    // Reload torrents when expanding
    loadPreview(index);
  }
}

// Only a hash names one torrent: two torrents without one can share a url, so
// a click on one of them is not carried over to a reload.
function toggleTorrent(
  index: number,
  torrent: { filter: boolean; hash?: string | null }
) {
  torrent.filter = !torrent.filter;
  if (!torrent.hash) return;
  if (!userChoices.has(index)) userChoices.set(index, new Map());
  userChoices.get(index)!.set(torrent.hash, torrent.filter);
}

function showDeleteFilesDialog(action: 'subscribe') {
  deleteFilesDialog.action = action;
  deleteFilesDialog.show = true;
}

async function confirmDeleteFiles(deleteFiles: boolean) {
  deleteFilesDialog.show = false;
  await doSubscribe(deleteFiles);
}

async function subscribe() {
  if (previewsPending.value || loading.subscribe) return;
  if (props.autoDeleteOnCancel) {
    await doSubscribe(false);
  } else {
    showDeleteFilesDialog('subscribe');
  }
}

// One bangumi goes to /rss/subscribe, several to /rss/subscribe/batch. Only one
// subscribe runs at a time, so the close lock lasts until it answers. A reply
// that arrives after open() replaced the dialog belongs to the old feed: it
// refreshes the list but neither closes nor unlocks the new dialog.
async function doSubscribe(deleteFiles: boolean) {
  const rss = rssItem.value;
  const list = bangumiList.value;
  if (!rss || list.length === 0 || loading.subscribe) return;
  const generation = previewGeneration;
  const replaced = () => generation !== previewGeneration;

  const selections = list.map((_, index) => {
    const torrents = previewOf(index);
    return {
      included_hashes: hashesOf(torrents.filter((t) => !t.filter)),
      excluded_hashes: hashesOf(torrents.filter((t) => t.filter)),
    };
  });

  loading.subscribe = true;
  try {
    let answer: SubscribeAnswer;
    if (list.length === 1) {
      const [only] = selections;
      answer = await apiDownload.subscribe(
        list[0],
        rss,
        shown.value,
        deleteFiles,
        only.included_hashes,
        only.excluded_hashes
      );
    } else {
      answer = await apiDownload.subscribeBatch(
        list,
        rss,
        shown.value,
        deleteFiles,
        selections
      );
    }
    // The server says what was subscribed; a count of the request would call
    // a card done whose torrents still wait.
    const waiting = !!answer.data?.waiting;
    if (list.length === 1 && !waiting) {
      message.success(t('notify.update_success'));
    } else {
      message[waiting ? 'warning' : 'success'](
        returnUserLangText({ en: answer.msg_en, 'zh-CN': answer.msg_zh })
      );
    }
    const left = answer.data?.left;
    if (left) {
      message.info(
        returnUserLangText({ en: left.msg_en, 'zh-CN': left.msg_zh })
      );
    }
    getAll({ force: true });
    emit('subscribed', rss.id);
    if (replaced()) return;
    subscriptionCompleted.value = true;
    show.value = false;
  } catch (e) {
    console.error('Subscribe failed:', e);
    if (isStaleView(e)) {
      // axios said the preview was out of date: read the feed again, so
      // the owner reviews what it holds now.
      // The reload starts a new preview generation, so this call no longer
      // owns the button: free it first.
      if (!replaced()) {
        loading.subscribe = false;
        void loadBangumi();
      }
      return;
    }
    message.error(t('notify.update_failed'));
  } finally {
    if (!replaced()) loading.subscribe = false;
  }
}
</script>

<template>
  <ab-popup
    v-model:show="show"
    :title="$t('rss.review_rules')"
    :css="bangumiList.length > 0 ? 'max-w-1000' : 'w-360'"
    :escape-close="canClose"
    :show-progress="isAnyLoading"
  >
    <!-- Loading State with Skeleton -->
    <div v-if="loading.bangumi" class="skeleton-container">
      <div class="skeleton-header">
        <span class="text-14 text-gray-500">{{
          $t('rss.parsing_torrents')
        }}</span>
        <div v-if="previewLoading.size > 0" f-cer mt-8>
          <ab-button size="small" @click="retryLoadingPreviews">
            {{ $t('rss.preview_retry') }}
          </ab-button>
        </div>
      </div>
      <div class="skeleton-grid">
        <ab-skeleton-card
          v-for="n in 3"
          :key="n"
          :show-poster="true"
          :lines="3"
          :style="{ animationDelay: `${(n - 1) * 100}ms` }"
        />
      </div>
    </div>

    <!-- Empty State -->
    <div v-else-if="bangumiList.length === 0" f-cer h-200>
      <n-empty />
    </div>

    <div
      v-else
      :class="isBatch ? 'w-full space-y-16' : 'flex flex-col gap-y-12'"
    >
      <!-- Parsing Error Warning -->
      <div
        v-if="parsingError.hasError"
        rounded-8
        bg="amber-50 dark:amber-900/20"
        p-12
        border="~ amber-200 dark:amber-700"
      >
        <div flex="~ items-start gap-x-8">
          <div
            i-carbon-warning-alt
            text="amber-500"
            text-18
            mt-2
            shrink-0
          ></div>
          <div>
            <div text="14 amber-700 dark:amber-300" font-medium mb-4>
              {{ $t('rss.manual_input.parsing_failed_title') }}
            </div>
            <div text="13 amber-600 dark:amber-400">
              {{
                returnUserLangText({
                  en: parsingError.msgEn,
                  'zh-CN': parsingError.msgZh,
                })
              }}
            </div>
          </div>
        </div>
      </div>

      <div v-if="isBatch" flex="~ justify-between items-center" px-8>
        <div text="14 gray-700 dark:gray-300" font-medium>
          {{ $t('rss.found_bangumi_count', { count: bangumiList.length }) }}
        </div>
      </div>

      <div
        :class="{ 'space-y-16 max-h-600 overflow-y-auto px-8 pb-8': isBatch }"
      >
        <ab-rss-recreate-item
          v-for="(b, index) in bangumiList"
          :key="index"
          v-model:rule="bangumiList[index]"
          :layout="isBatch ? 'card' : 'full'"
          :index="index"
          :expanded="expandedIndex === index"
          :torrents="previewOf(index)"
          :loading="previewLoading.has(index)"
          :failed="previewFailed.has(index)"
          :needs-review="ruleNeedsReview(index, b)"
          :readonly-official-title="isPendingReview"
          @toggle-expand="toggleExpand(index)"
          @toggle-torrent="(torrent) => toggleTorrent(index, torrent)"
          @retry="loadPreview(index)"
        >
          <div v-if="!isBatch" flex="~ justify-end gap-x-10" mt-16>
            <ab-button
              size="small"
              :loading="loading.subscribe || previewsPending"
              @click="subscribe"
            >
              {{ $t('topbar.add.subscribe') }}
            </ab-button>
          </div>
        </ab-rss-recreate-item>
      </div>

      <div
        v-if="isBatch"
        flex="~ justify-end gap-x-10"
        px-8
        pt-8
        border-t="1 solid gray-200 dark:gray-700"
      >
        <div text="12 gray-500" flex-1 flex="~ items-center">
          {{ $t('rss.will_subscribe_count', { count: bangumiList.length }) }}
        </div>
        <ab-button
          size="small"
          :loading="loading.subscribe || previewsPending"
          @click="subscribe"
        >
          {{ $t('topbar.add.subscribe') }}
        </ab-button>
      </div>
    </div>

    <ab-popup
      v-model:show="deleteFilesDialog.show"
      :title="$t('rss.delete_files_title')"
    >
      <div>{{ $t('rss.delete_files_message') }}</div>
      <div line my-8></div>
      <div f-cer gap-x-10>
        <ab-button
          size="small"
          type="warn"
          @click="() => confirmDeleteFiles(true)"
        >
          {{ $t('rss.delete_files_yes') }}
        </ab-button>
        <ab-button size="small" @click="() => confirmDeleteFiles(false)">
          {{ $t('rss.delete_files_no') }}
        </ab-button>
      </div>
    </ab-popup>
  </ab-popup>
</template>

<style scoped>
/* Skeleton Loading Styles */
.skeleton-container {
  min-height: 200px;
  padding: 16px;
}

.skeleton-header {
  text-align: center;
  margin-bottom: 16px;
}

.skeleton-grid {
  display: flex;
  flex-direction: column;
  gap: 12px;
}
</style>
