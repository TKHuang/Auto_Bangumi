<script lang="ts" setup>
import type { LedgerAttention, LedgerShow } from '#/ledger';
import LedgerBatchBar from './ledger-batch-bar.vue';
import LedgerEpisodeCard from './ledger-episode.vue';
import LedgerResults from './ledger-results.vue';
import { apiLedger } from '@/api/ledger';
import { useLedgerBatch } from '@/hooks/useLedgerBatch';
import { indexEpisodes } from '@/utils/ledger';

/** One rule's episodes in the file ledger, with their own batch of picks. */
const props = defineProps<{ bangumiId: number }>();
const emit = defineEmits<{ (e: 'attention'): void }>();

const shows = ref<LedgerShow[]>([]);
const attention = ref<LedgerAttention | null>(null);
const loading = ref(false);
const loadFailed = ref(false);
const entries = computed(() => indexEpisodes(shows.value));

let seq = 0;
async function load() {
  const mine = ++seq;
  loading.value = true;
  const [episodes, waiting] = await Promise.allSettled([
    apiLedger.overview({ bangumiId: props.bangumiId }),
    apiLedger.attention(),
  ]);
  if (mine !== seq) return;
  if (episodes.status === 'fulfilled') shows.value = episodes.value.shows;
  if (waiting.status === 'fulfilled') attention.value = waiting.value;
  loadFailed.value =
    episodes.status === 'rejected' || waiting.status === 'rejected';
  loading.value = false;
}

const batch = useLedgerBatch(() => entries.value, load);
const { selection, dropped, sending, outcomes, failure } = batch;

watch(shows, () => batch.prune());
watch(
  () => props.bangumiId,
  () => {
    batch.clear();
    shows.value = [];
    load();
  },
  { immediate: true }
);

const oldSwapSlots = computed(
  () => new Set(attention.value?.legacy_swaps.map((s) => s.slot_id) ?? [])
);
const stoppedSlots = computed(
  () => new Set(attention.value?.ops.flatMap((op) => op.slots) ?? [])
);
const subtitleSlots = computed(
  () => new Set(attention.value?.subtitles.map((s) => s.slot_id) ?? [])
);
const episodeCount = computed(() => entries.value.size);
</script>

<template>
  <div class="lg lg-panel" data-testid="ledger-card-panel">
    <div class="lg-scroll">
      <div v-if="loadFailed" class="lg-note lg-note--warn" role="alert">
        {{ $t('ledger.load_failed') }}
      </div>
      <div v-if="dropped > 0" class="lg-note lg-note--warn">
        {{ $t('ledger.dropped', { count: dropped }) }}
      </div>
      <LedgerResults
        v-if="outcomes.length > 0 || failure"
        :outcomes="outcomes"
        :failure="failure"
        :subtitle-slots="subtitleSlots"
        @dismiss="batch.dismissOutcomes()"
        @attention="emit('attention')"
      />
      <div v-if="loading && episodeCount === 0" class="lg-empty">
        {{ $t('ledger.loading') }}
      </div>
      <div v-else-if="!loadFailed && episodeCount === 0" class="lg-empty">
        {{ $t('ledger.empty.card') }}
      </div>
      <section
        v-for="show in shows"
        :key="`${show.series_id}-${show.season}`"
        class="lg-show"
      >
        <LedgerEpisodeCard
          v-for="episode in show.episodes"
          :key="episode.slot_id"
          :entry="{ show, episode }"
          view="all"
          :pick="selection[episode.slot_id]"
          :locked="sending > 0"
          :old-swap-slots="oldSwapSlots"
          :stopped="stoppedSlots.has(episode.slot_id)"
          @choose="(id, action) => batch.choose(episode, id, action)"
          @keep="batch.keep(episode)"
          @attention="emit('attention')"
          @changed="load"
        />
      </section>
    </div>
    <LedgerBatchBar :batch="batch" />
  </div>
</template>
