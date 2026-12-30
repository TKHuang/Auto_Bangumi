<script lang="ts" setup>
import type {
  LedgerEpisode,
  PackStatus,
  WaitingBinding,
  WaitingAttempt,
  WaitingOp,
} from '#/ledger';
import type { RenameConflict, VersionConflict } from '#/episode-version';
import LedgerAttemptCard from './ledger-attempt-card.vue';
import LedgerBatchBar from './ledger-batch-bar.vue';
import LedgerEpisodeCard from './ledger-episode.vue';
import LedgerLeftovers from './ledger-leftovers.vue';
import LedgerLegacy from './ledger-legacy.vue';
import LedgerOpCard from './ledger-op-card.vue';
import LedgerPacks from './ledger-packs.vue';
import LedgerReply from './ledger-reply.vue';
import LedgerResults from './ledger-results.vue';
import LedgerSwapCard from './ledger-swap-card.vue';
import LedgerUnwanted from './ledger-unwanted.vue';
import { apiLedger } from '@/api/ledger';
import { useLedgerBatch } from '@/hooks/useLedgerBatch';
import {
  type EpisodeEntry,
  codeText,
  isUnconfirmed,
  useAction,
} from '@/utils/ledger';
import { byDownload, lacksNone, standingAt } from '@/utils/ledger-pack';

type Tab = 'new' | 'attention' | 'shelf' | 'legacy' | 'history';
type ShelfFilter = 'all' | 'cuts' | 'other';

/** How often an episode with an op in flight is read again. */
const BUSY_POLL = 15_000;

const { t } = useMyI18n();
const message = useMessage();
const store = useLedgerStore();
const {
  overview,
  attention,
  swaps,
  shows,
  entries,
  loading,
  loadFailed,
  replies,
  probes,
  busy,
} = storeToRefs(store);
const conflictStore = useVersionCenterStore();
const { conflicts, renameConflicts } = storeToRefs(conflictStore);

const collections = computed(() => overview.value?.collections ?? []);
const batch = useLedgerBatch(
  () => entries.value,
  () => store.refresh(),
  () => attention.value,
  () => collections.value
);
const { selection, dropped, sending, outcomes, failure } = batch;

watch([overview, attention], () => batch.checked());

const tab = ref<Tab>('new');
const shelfFilter = ref<ShelfFilter>('all');
const search = ref('');
/** Only the episode lists can be filtered by show. */
const searchable = computed(() =>
  ['new', 'shelf', 'legacy'].includes(tab.value)
);
const scroller = ref<HTMLElement | null>(null);

function open(next: Tab) {
  tab.value = next;
  scroller.value?.scrollTo?.({ top: 0 });
  // A link's `?tab=` is spent once the owner picks a section themselves.
  if (route?.query.tab && next !== route.query.tab) {
    router.replace({ path: route.path });
  }
}

watch(tab, () => scroller.value?.scrollTo?.({ top: 0 }));
watch([outcomes, failure], () => scroller.value?.scrollTo?.({ top: 0 }));

const route = useRoute();
const router = useRouter();
watch(
  () => route?.query.tab,
  (wanted) => {
    if (wanted === 'attention') open('attention');
  },
  { immediate: true }
);

function matches(title: string) {
  return title.toLowerCase().includes(search.value.trim().toLowerCase());
}

function showsWith(keep: (entry: EpisodeEntry) => boolean) {
  return shows.value.flatMap((show) => {
    if (!matches(show.title)) return [];
    const episodes = show.episodes.filter((episode) => keep({ show, episode }));
    return episodes.length > 0 ? [{ show, episodes }] : [];
  });
}

/** A waiting pack's videos are decided on its card, not per episode. */
function outsidePacks(episode: LedgerEpisode): LedgerEpisode {
  const awaiting = episode.awaiting.filter((m) => !m.in_pack);
  return awaiting.length === episode.awaiting.length
    ? episode
    : { ...episode, awaiting };
}

const newShows = computed(() =>
  showsWith(({ episode }) => episode.awaiting.some((m) => !m.in_pack)).map(
    (group) => ({ ...group, episodes: group.episodes.map(outsidePacks) })
  )
);
/** The search box filters the New and shelf lists only. */
function packsOf(searched: boolean, ...statuses: PackStatus[]) {
  return collections.value.filter(
    (p) => statuses.includes(p.status) && (!searched || matches(p.title))
  );
}
const waitingPacks = computed(() => packsOf(true, 'waiting'));
const stoppedPacks = computed(() => packsOf(false, 'incomplete', 'mismatched'));
const runningPacks = computed(() => packsOf(false, 'downloading'));
const unwantedPacks = computed(() => packsOf(true, 'unwanted'));
/** What given-up downloads left in the inbox, one card per download. */
const inboxLeftovers = computed(() =>
  byDownload(overview.value?.leftovers ?? [])
);
const shownLeftovers = computed(() =>
  inboxLeftovers.value.filter((d) => matches(`${d.show} ${d.release}`))
);
/** Packs that lack no known episode: given up together. */
const droppable = computed(() =>
  (tab.value === 'new' ? waitingPacks.value : stoppedPacks.value).filter(
    (p) => lacksNone(p) && p.answers.includes('pack_drop')
  )
);
const droppableFound = computed(() =>
  droppable.value.every((p) => standingAt(p, 'unsure').length === 0)
);
const shelfShows = computed(() =>
  showsWith(({ episode }) => {
    const kept = [...episode.shelf, ...episode.set_aside, ...episode.rejected];
    if (kept.length === 0) return false;
    if (shelfFilter.value === 'all') return true;
    const cuts = [episode.active, ...kept].some(
      (m) => m?.edition_kind === 'tv' || m?.edition_kind === 'uncensored'
    );
    return shelfFilter.value === 'cuts' ? cuts : !cuts;
  })
);
const newEpisodes = computed(() => newShows.value.flatMap((s) => s.episodes));
/** Episodes whose one waiting release would fill an empty official place. */
const fillable = computed(
  () =>
    newEpisodes.value.filter(
      (e) => e.awaiting.length === 1 && useAction(e) !== 'replace'
    ).length
);
/** Waiting cuts of a download whose other cut already plays. */
const extraCuts = computed(
  () =>
    newEpisodes.value.flatMap((e) => e.awaiting.filter((m) => m.extra_cut))
      .length
);
/**
 * Every episode whose video in use is from before the ledger and unbound, so
 * the owner can look at one when they choose. Nothing looks at them all.
 */
const legacyShows = computed(() =>
  showsWith(({ episode }) => episode.legacy_binding !== null)
);
const legacyCount = computed(
  () =>
    [...entries.value.values()].filter((e) => e.episode.legacy_binding !== null)
      .length
);
const opened = ref(new Set<string>());
function showKey(show: { series_id: number; season: number }) {
  return `${show.series_id}-${show.season}`;
}
function toggleShow(key: string) {
  const next = new Set(opened.value);
  if (!next.delete(key)) next.add(key);
  opened.value = next;
}

const ops = computed(() => attention.value?.ops ?? []);
const bindings = computed(() => attention.value?.legacy_bindings ?? []);
const attempts = computed(() => attention.value?.attempts ?? []);
const subtitles = computed(() => attention.value?.subtitles ?? []);
const leftovers = computed(() => attention.value?.legacy_swaps ?? []);
const subtitleSlots = computed(
  () => new Set(subtitles.value.map((s) => s.slot_id))
);
const oldSwapSlots = computed(
  () => new Set(leftovers.value.map((s) => s.slot_id))
);
const stoppedSlots = computed(
  () => new Set(ops.value.flatMap((op) => op.slots))
);
const processing = computed(() =>
  busy.value.filter((e) => !stoppedSlots.value.has(e.episode.slot_id))
);
const attentionCount = computed(() => attention.value?.count ?? 0);
/** Ops a file the ledger does not know stopped, that may be discarded. */
const nameConflicts = computed(() =>
  ops.value.filter(
    (op) =>
      op.purpose === 'place' &&
      op.error_code === 'name_taken' &&
      op.actions.includes('discard')
  )
);
const retryable = computed(() =>
  ops.value.filter((op) => op.actions.includes('retry') && !isUnconfirmed(op))
);
function asOps(list: readonly WaitingOp[]) {
  return list.map((op) => ({ kind: 'op' as const, id: op.op_id }));
}
/** One per card the Shelf shows: an episode, or a download with leftovers. */
const shelfCount = computed(
  () =>
    [...entries.value.values()].filter(
      (e) =>
        e.episode.shelf.length +
          e.episode.set_aside.length +
          e.episode.rejected.length >
        0
    ).length + inboxLeftovers.value.length
);

const tabs = computed(() => [
  { id: 'new' as const, count: overview.value?.waiting_count ?? 0 },
  { id: 'attention' as const, count: attentionCount.value },
  { id: 'shelf' as const, count: shelfCount.value },
  ...(legacyCount.value > 0 || tab.value === 'legacy'
    ? [{ id: 'legacy' as const, count: legacyCount.value }]
    : []),
  { id: 'history' as const, count: swaps.value?.length ?? 0 },
]);

function entryOf(slotId: number | undefined) {
  return slotId === undefined ? undefined : entries.value.get(slotId);
}

/** An old episode under Needs you, as the episode list shows it when it can. */
function bindingEntry(item: WaitingBinding): EpisodeEntry {
  return (
    entryOf(item.slot_id) ?? {
      show: {
        series_id: item.series_id,
        season: item.season,
        title: item.title,
        bangumi_ids: [],
        waiting_count: 0,
        episodes: [item.episode],
      },
      episode: item.episode,
    }
  );
}

function restoreOpOf(swapId: number): WaitingOp | undefined {
  return ops.value.find((op) => op.legacy_swap_id === swapId);
}

function refresh() {
  batch.revalidate();
  conflictStore.refreshConflicts({ force: true });
}

function load() {
  store.refresh();
  conflictStore.refreshConflicts();
}

const poll = useVisibleInterval(() => store.refresh(), BUSY_POLL, {
  immediate: false,
});
const active = ref(true);
watch(
  () =>
    active.value &&
    (busy.value.length > 0 || runningPacks.value.length > 0) &&
    sending.value === 0,
  (wanted) => (wanted ? poll.resume() : poll.pause()),
  { immediate: true }
);

onMounted(load);
// The page is kept alive: read everything again on every return before a
// pick from the last visit can be sent, and stop polling while away. This
// component mounts after the page (once the mode is known), so its first
// activation is a return, not the mount.
let away = false;
onActivated(() => {
  active.value = true;
  if (!away) return;
  away = false;
  batch.revalidate();
  conflictStore.refreshConflicts();
});
onDeactivated(() => {
  active.value = false;
  away = true;
});

async function confirmFiles(attempt: WaitingAttempt, fingerprint: string) {
  const reply = await store.act(`attempt:${attempt.attempt_id}`, () =>
    apiLedger.confirmFiles(attempt.attempt_id, fingerprint)
  );
  settled(reply);
}

async function assign(attempt: WaitingAttempt, episode: number) {
  const reply = await store.act(`attempt:${attempt.attempt_id}`, () =>
    apiLedger.assignEpisode(attempt.attempt_id, episode)
  );
  settled(reply);
}

function opPick(op: WaitingOp) {
  const picked = batch.answered('op', op.op_id);
  return picked === 'recheck' ||
    picked === 'abandon' ||
    picked === 'retry_subtitles'
    ? null
    : picked;
}

function attemptPick(attempt: WaitingAttempt) {
  const picked = batch.answered('attempt', attempt.attempt_id);
  return picked === 'recheck' || picked === 'abandon' ? picked : null;
}

/** A placed release waiting beside an official video is decided under New. */
function settled(reply: { result: string; code: string | null } | null) {
  if (reply?.code === 'awaiting_decision') {
    message.warning(t('ledger.code.awaiting_decision'));
    open('new');
    return;
  }
  announce(reply);
}

async function restore(swapId: number) {
  announce(await store.restore(swapId));
}

async function dismiss(swapId: number) {
  announce(await store.dismiss(swapId));
}

/** A finished item leaves the list, so say it finished. */
function announce(reply: { result: string } | null) {
  if (reply?.result === 'done') message.success(t('ledger.reply.done'));
  if (reply?.result === 'rolled_back') {
    message.warning(t('ledger.results.explain.rolled_back'));
  }
}

function conflictLine(conflict: VersionConflict) {
  return `${conflict.bangumi_title} ${conflict.episode_label}`;
}

function renameLine(conflict: RenameConflict) {
  return conflict.torrent_name;
}
</script>

<template>
  <div class="lg lg-page" data-testid="ledger-center">
    <div class="lg-head">
      <nav class="lg-tabs" :aria-label="$t('ledger.tabs_label')">
        <button
          v-for="item in tabs"
          :key="item.id"
          type="button"
          class="lg-tab"
          :class="{
            'lg-tab--on': tab === item.id,
            'lg-tab--alert': item.id === 'attention' && item.count > 0,
          }"
          :aria-current="tab === item.id ? 'page' : undefined"
          :data-testid="`tab-${item.id}`"
          @click="open(item.id)"
        >
          {{ $t(`ledger.tab.${item.id}`) }}
          <span class="lg-tab__count">{{ item.count }}</span>
        </button>
      </nav>
      <div class="lg-tools">
        <input
          v-if="searchable"
          v-model="search"
          type="search"
          class="lg-input lg-search"
          :placeholder="$t('ledger.search')"
          :aria-label="$t('ledger.search')"
          data-testid="ledger-search"
        />
        <button
          type="button"
          class="vs-btn vs-btn--ghost"
          :disabled="loading || sending > 0"
          data-testid="ledger-refresh"
          @click="refresh"
        >
          {{ $t('ledger.refresh') }}
        </button>
      </div>
      <div
        v-if="(tab === 'new' || tab === 'attention') && droppable.length > 1"
        class="lg-bulk"
        data-testid="pack-bulk"
      >
        <button
          type="button"
          class="vs-btn vs-btn--ghost vs-btn--small"
          :disabled="sending > 0"
          data-testid="bulk-drop-packs"
          @click="batch.dropEach(droppable)"
        >
          {{
            $t(
              droppableFound ? 'ledger.pack.bulk' : 'ledger.pack.bulk_unsure',
              {
                count: droppable.length,
              }
            )
          }}
        </button>
        <span class="lg-file__meta">{{ $t('ledger.bulk.answer_hint') }}</span>
      </div>
      <div v-if="tab === 'new' && newEpisodes.length > 0" class="lg-bulk">
        <button
          v-if="extraCuts > 0"
          type="button"
          class="vs-btn vs-btn--ghost vs-btn--small"
          :disabled="sending > 0"
          data-testid="bulk-shelve"
          @click="batch.shelveExtras(newEpisodes)"
        >
          {{ $t('ledger.bulk.shelve', { count: extraCuts }) }}
        </button>
        <button
          v-if="fillable > 0"
          type="button"
          class="vs-btn vs-btn--ghost vs-btn--small"
          :disabled="sending > 0"
          data-testid="bulk-fill"
          @click="batch.fillAll(newEpisodes)"
        >
          {{ $t('ledger.bulk.fill', { count: fillable }) }}
        </button>
        <button
          type="button"
          class="vs-btn vs-btn--ghost vs-btn--small"
          :disabled="sending > 0"
          data-testid="bulk-replace"
          @click="batch.replaceAll(newEpisodes)"
        >
          {{ $t('ledger.bulk.replace') }}
        </button>
        <button
          type="button"
          class="vs-btn vs-btn--ghost vs-btn--small"
          :disabled="sending > 0"
          data-testid="bulk-keep"
          @click="batch.keepAll(newEpisodes)"
        >
          {{ $t('ledger.bulk.keep') }}
        </button>
        <span class="lg-file__meta">{{ $t('ledger.bulk.hint') }}</span>
      </div>
      <div
        v-if="
          tab === 'attention' &&
          (nameConflicts.length > 0 || retryable.length > 1)
        "
        class="lg-bulk"
        data-testid="attention-bulk"
      >
        <button
          v-if="nameConflicts.length > 0"
          type="button"
          class="vs-btn vs-btn--ghost vs-btn--small"
          :disabled="sending > 0"
          data-testid="bulk-discard"
          @click="batch.answerEach(asOps(nameConflicts), 'discard')"
        >
          {{ $t('ledger.bulk.discard', { count: nameConflicts.length }) }}
        </button>
        <button
          v-if="retryable.length > 1"
          type="button"
          class="vs-btn vs-btn--ghost vs-btn--small"
          :disabled="sending > 0"
          data-testid="bulk-retry"
          @click="batch.answerEach(asOps(retryable), 'retry')"
        >
          {{ $t('ledger.bulk.retry', { count: retryable.length }) }}
        </button>
        <span class="lg-file__meta">{{ $t('ledger.bulk.answer_hint') }}</span>
      </div>
      <div v-if="tab === 'shelf'" class="lg-bulk">
        <button
          v-for="filter in ['all', 'cuts', 'other'] as const"
          :key="filter"
          type="button"
          class="lg-choice"
          :class="{ 'lg-choice--on': shelfFilter === filter }"
          :aria-pressed="shelfFilter === filter"
          :data-testid="`shelf-filter-${filter}`"
          @click="shelfFilter = filter"
        >
          {{ $t(`ledger.filter.${filter}`) }}
        </button>
      </div>
    </div>

    <div ref="scroller" class="lg-scroll" data-testid="ledger-scroll">
      <div v-if="loadFailed" class="lg-note lg-note--warn" role="alert">
        {{ $t('ledger.load_failed') }}
      </div>
      <div
        v-if="dropped > 0"
        class="lg-note lg-note--warn"
        data-testid="dropped"
      >
        {{ $t('ledger.dropped', { count: dropped }) }}
        <button type="button" class="lg-link" @click="dropped = 0">
          {{ $t('ledger.results.dismiss') }}
        </button>
      </div>
      <LedgerResults
        v-if="outcomes.length > 0 || failure"
        :outcomes="outcomes"
        :failure="failure"
        :subtitle-slots="subtitleSlots"
        @dismiss="batch.dismissOutcomes()"
        @attention="open('attention')"
      />
      <div v-if="!overview && loading" class="lg-empty">
        {{ $t('ledger.loading') }}
      </div>

      <template v-else-if="tab === 'new' || tab === 'shelf'">
        <div
          v-if="
            overview &&
            (tab === 'new' ? newShows : shelfShows).length === 0 &&
            (tab === 'new' ? waitingPacks : unwantedPacks).length === 0 &&
            (tab === 'new' || shownLeftovers.length === 0)
          "
          class="lg-empty"
          data-testid="ledger-empty"
        >
          {{ $t(search ? 'ledger.empty.search' : `ledger.empty.${tab}`) }}
        </div>
        <LedgerPacks
          v-if="tab === 'new'"
          :packs="waitingPacks"
          :batch="batch"
          by-show
        />
        <section
          v-for="group in tab === 'new' ? newShows : shelfShows"
          :key="`${group.show.series_id}-${group.show.season}`"
          class="lg-show"
        >
          <h2 class="lg-show__title">
            {{ group.show.title }}
            <span>{{
              $t('ledger.season', { season: group.show.season })
            }}</span>
          </h2>
          <LedgerEpisodeCard
            v-for="episode in group.episodes"
            :key="episode.slot_id"
            :entry="{ show: group.show, episode }"
            :view="tab === 'new' ? 'new' : 'shelf'"
            :pick="selection[episode.slot_id]"
            :locked="sending > 0"
            :old-swap-slots="oldSwapSlots"
            :stopped="stoppedSlots.has(episode.slot_id)"
            @choose="(id, action) => batch.choose(episode, id, action)"
            @keep="batch.keep(episode)"
            @attention="open('attention')"
          />
        </section>
        <LedgerUnwanted
          v-if="tab === 'shelf' && unwantedPacks.length > 0"
          :packs="unwantedPacks"
          :batch="batch"
        />
        <LedgerLeftovers
          v-if="tab === 'shelf' && shownLeftovers.length > 0"
          :downloads="shownLeftovers"
          :locked="sending > 0"
        />
      </template>

      <template v-else-if="tab === 'attention'">
        <div
          v-if="
            attention &&
            attentionCount === 0 &&
            processing.length === 0 &&
            runningPacks.length === 0
          "
          class="lg-empty"
          data-testid="ledger-empty"
        >
          {{ $t('ledger.empty.attention') }}
        </div>
        <section
          v-if="stoppedPacks.length > 0"
          class="lg-show"
          data-testid="stopped-packs"
        >
          <h2 class="lg-show__title">{{ $t('ledger.section.packs') }}</h2>
          <LedgerPacks
            :packs="stoppedPacks"
            :batch="batch"
            :compact="stoppedPacks.length > 1"
          />
        </section>
        <section
          v-if="processing.length > 0 || runningPacks.length > 0"
          class="lg-show"
          data-testid="processing"
        >
          <h2 class="lg-show__title">{{ $t('ledger.section.processing') }}</h2>
          <LedgerPacks :packs="runningPacks" :batch="batch" />
          <article
            v-for="item in processing"
            :key="item.episode.slot_id"
            class="lg-card"
          >
            <header class="lg-card__head">
              <h3 class="lg-card__title">
                {{ item.show.title }} {{ item.episode.label }}
              </h3>
              <span class="vs-chip vs-chip--swapping">
                {{ $t('ledger.state.busy') }}
              </span>
            </header>
            <div class="lg-note">{{ $t('ledger.episode.busy') }}</div>
            <div class="lg-file__meta">
              {{ $t('ledger.op_number', { id: item.episode.op_id }) }}
            </div>
          </article>
        </section>
        <section v-if="ops.length > 0" class="lg-show">
          <h2 class="lg-show__title">{{ $t('ledger.section.ops') }}</h2>
          <LedgerOpCard
            v-for="op in ops"
            :key="op.op_id"
            :op="op"
            :entry="entryOf(op.slots[0])"
            :reply="replies[`op:${op.op_id}`]"
            :picked="opPick(op)"
            :locked="sending > 0"
            @answer="(action) => batch.answer('op', op.op_id, action)"
          />
        </section>
        <section
          v-if="bindings.length > 0"
          class="lg-show"
          data-testid="legacy-todo"
        >
          <h2 class="lg-show__title">{{ $t('ledger.section.legacy') }}</h2>
          <div
            v-for="item in bindings"
            :key="item.slot_id"
            :data-testid="`legacy-todo-${item.slot_id}`"
          >
            <LedgerEpisodeCard
              :entry="bindingEntry(item)"
              view="new"
              with-show
              :pick="selection[item.slot_id]"
              :locked="sending > 0"
              :old-swap-slots="oldSwapSlots"
              :stopped="stoppedSlots.has(item.slot_id)"
              @choose="
                (id, action) =>
                  batch.choose(bindingEntry(item).episode, id, action)
              "
              @keep="batch.keep(bindingEntry(item).episode)"
              @attention="open('attention')"
            />
          </div>
        </section>
        <section v-if="attempts.length > 0" class="lg-show">
          <h2 class="lg-show__title">{{ $t('ledger.section.attempts') }}</h2>
          <LedgerAttemptCard
            v-for="attempt in attempts"
            :key="attempt.attempt_id"
            :attempt="attempt"
            :reply="replies[`attempt:${attempt.attempt_id}`]"
            :picked="attemptPick(attempt)"
            :locked="sending > 0"
            @answer="
              (action) => batch.answer('attempt', attempt.attempt_id, action)
            "
            @confirm="(fingerprint) => confirmFiles(attempt, fingerprint)"
            @assign="(episode) => assign(attempt, episode)"
          />
        </section>
        <section v-if="subtitles.length > 0" class="lg-show">
          <h2 class="lg-show__title">{{ $t('ledger.section.subtitles') }}</h2>
          <article
            v-for="item in subtitles"
            :key="item.slot_id"
            class="lg-card"
            :data-testid="`subtitles-${item.slot_id}`"
          >
            <header class="lg-card__head">
              <h3 class="lg-card__title">
                {{ entryOf(item.slot_id)?.show.title }}
                {{ entryOf(item.slot_id)?.episode.label ?? item.episode_key }}
              </h3>
              <span class="vs-chip vs-chip--unfinished">
                {{ $t('ledger.state.subtitle') }}
              </span>
            </header>
            <div class="lg-note">{{ $t('ledger.subtitle.body') }}</div>
            <ul class="lg-list">
              <li v-for="file in item.files" :key="file.file_ref">
                <span class="lg-file__name">{{ file.name }}</span>
                <span class="lg-file__meta">
                  {{ $t(`ledger.place.${file.placement}`) }}
                </span>
                <div
                  v-if="file.blocked_by && !file.blocked_by.in_ledger"
                  class="lg-note lg-note--warn"
                  data-testid="subtitle-blocked-by-old"
                >
                  {{
                    $t('ledger.subtitle.old_blocks', {
                      name: file.blocked_by.name,
                      id: file.blocked_by.file_id,
                    })
                  }}
                </div>
                <div
                  v-else-if="file.code"
                  class="lg-note"
                  data-testid="subtitle-reason"
                >
                  {{ codeText(t, file.code) }}
                </div>
                <details v-if="file.detail" class="lg-details">
                  <summary>{{ $t('ledger.diagnostics') }}</summary>
                  <code>{{ file.detail }}</code>
                </details>
              </li>
            </ul>
            <div class="lg-card__actions">
              <button
                type="button"
                class="lg-choice"
                :class="{
                  'lg-choice--on':
                    batch.answered('subtitles', item.slot_id) ===
                    'retry_subtitles',
                }"
                :aria-pressed="
                  batch.answered('subtitles', item.slot_id) ===
                  'retry_subtitles'
                "
                :disabled="sending > 0"
                data-testid="retry-subtitles"
                @click="
                  batch.answer('subtitles', item.slot_id, 'retry_subtitles')
                "
              >
                {{ $t('ledger.subtitle.retry') }}
              </button>
            </div>
            <LedgerReply :reply="replies[`subtitles:${item.slot_id}`]" />
          </article>
        </section>
        <section v-if="leftovers.length > 0" class="lg-show">
          <h2 class="lg-show__title">{{ $t('ledger.section.leftovers') }}</h2>
          <LedgerSwapCard
            v-for="swap in leftovers"
            :key="swap.swap_id"
            :swap="swap"
            :entry="entryOf(swap.slot_id)"
            :restore-op="restoreOpOf(swap.swap_id)"
            :probe="probes[swap.swap_id]"
            :reply="replies[`swap:${swap.swap_id}`]"
            @probe="store.probe(swap.swap_id)"
            @restore="restore(swap.swap_id)"
            @dismiss="dismiss(swap.swap_id)"
            @attention="open('attention')"
          />
        </section>
      </template>

      <template v-else-if="tab === 'legacy'">
        <div class="lg-note">{{ $t('ledger.legacy.list_note') }}</div>
        <div v-if="overview && legacyShows.length === 0" class="lg-empty">
          {{ $t(search ? 'ledger.empty.search' : 'ledger.empty.legacy') }}
        </div>
        <section
          v-for="group in legacyShows"
          :key="showKey(group.show)"
          class="lg-show"
        >
          <button
            type="button"
            class="lg-legacy__show"
            :aria-expanded="opened.has(showKey(group.show))"
            :data-testid="`legacy-show-${showKey(group.show)}`"
            @click="toggleShow(showKey(group.show))"
          >
            <span class="lg-file__name">
              {{ group.show.title }}
              {{ $t('ledger.season', { season: group.show.season }) }}
            </span>
            <span class="lg-file__meta">
              {{
                $t('ledger.legacy.episodes', { count: group.episodes.length })
              }}
              {{ opened.has(showKey(group.show)) ? '▾' : '▸' }}
            </span>
          </button>
          <template v-if="opened.has(showKey(group.show))">
            <article
              v-for="episode in group.episodes"
              :key="episode.slot_id"
              class="lg-card"
              :data-testid="`legacy-episode-${episode.slot_id}`"
            >
              <header class="lg-card__head">
                <h3 class="lg-card__title">
                  {{ episode.label }}
                  <span class="lg-card__sub">{{ episode.official_name }}</span>
                </h3>
              </header>
              <LedgerLegacy :episode="episode" :locked="sending > 0" />
            </article>
          </template>
        </section>
      </template>

      <template v-else>
        <div v-if="swaps && swaps.length === 0" class="lg-empty">
          {{ $t('ledger.empty.history') }}
        </div>
        <div v-else class="lg-note">{{ $t('ledger.history_note') }}</div>
        <LedgerSwapCard
          v-for="swap in swaps ?? []"
          :key="swap.swap_id"
          :swap="swap"
          :entry="entryOf(swap.slot_id)"
          :restore-op="restoreOpOf(swap.swap_id)"
          :probe="probes[swap.swap_id]"
          :reply="replies[`swap:${swap.swap_id}`]"
          @probe="store.probe(swap.swap_id)"
          @restore="restore(swap.swap_id)"
          @dismiss="dismiss(swap.swap_id)"
          @attention="open('attention')"
        />
        <section
          v-if="conflicts.length + renameConflicts.length > 0"
          class="lg-show"
          data-testid="old-conflicts"
        >
          <h2 class="lg-show__title">{{ $t('ledger.section.old') }}</h2>
          <div class="lg-note">{{ $t('ledger.old_note') }}</div>
          <article class="lg-card">
            <ul class="lg-list">
              <li v-for="item in conflicts" :key="`v${item.slot_id}`">
                <span class="lg-file__name">{{ conflictLine(item) }}</span>
                <span class="lg-file__meta">{{ item.official_name }}</span>
              </li>
              <li v-for="item in renameConflicts" :key="`r${item.torrent_id}`">
                <span class="lg-file__name">{{ renameLine(item) }}</span>
              </li>
            </ul>
          </article>
        </section>
      </template>
    </div>

    <LedgerBatchBar :batch="batch" />
  </div>
</template>
