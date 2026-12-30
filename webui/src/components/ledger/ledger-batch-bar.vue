<script lang="ts" setup>
import type { AnswerAction, LedgerAction, PackAction } from '#/ledger';
import LedgerPackConfirm from './ledger-pack-confirm.vue';
import { BATCH_LIMIT, type LedgerBatch } from '@/hooks/useLedgerBatch';
import type { BatchLine, PackLine } from '@/utils/ledger';
import { replaceCounts } from '@/utils/ledger-pack';

const props = defineProps<{ batch: LedgerBatch }>();

const { t } = useMyI18n();

const ORDER: readonly (LedgerAction | AnswerAction | PackAction)[] = [
  'pack_replace',
  'pack_drop',
  'pack_redownload',
  'replace',
  'fill',
  'place',
  'switch',
  'shelve',
  'take_back',
  'reject',
  'keep',
  'discard',
  'retry',
  'rollback',
  'recheck',
  'abandon',
  'retry_subtitles',
];

/** Picks that trash something; the confirmation marks them. */
const DANGER: ReadonlySet<string> = new Set(['reject', 'discard', 'abandon']);

const lines = computed(() => props.batch.lines.value);
const sending = computed(() => props.batch.sending.value);
const verifying = computed(() => props.batch.verifying.value);
/** How many episodes a pack replace changes and leaves, over every picked pack. */
function replaced(list: readonly BatchLine[]) {
  let swapped = 0;
  let kept = 0;
  for (const line of list) {
    if (line.kind !== 'pack' || line.item.action !== 'pack_replace') continue;
    const counts = replaceCounts(
      line.pack,
      line.item.episodes.map((e) => e.slot_id)
    );
    swapped += counts.swapped;
    kept += counts.kept;
  }
  return { swapped, kept };
}
const summary = computed(() =>
  ORDER.flatMap((action) => {
    const count = lines.value.filter((l) => l.item.action === action).length;
    if (count === 0) return [];
    return [
      t(`ledger.batch.count.${action}`, {
        n: count,
        ...(action === 'pack_replace' ? replaced(lines.value) : {}),
      }),
    ];
  }).join(t('ledger.batch.separator'))
);
const tooMany = computed(() => lines.value.length > BATCH_LIMIT);
/** Packs alone are counted as packs: one pack is one pick, not its episodes. */
const packsOnly = computed(
  () => lines.value.length > 0 && lines.value.every((l) => l.kind === 'pack')
);

const confirming = ref(false);
const confirmed = ref<BatchLine[]>([]);
const swaps = computed(() =>
  confirmed.value.some((l) =>
    ['replace', 'switch', 'pack_replace'].includes(l.item.action)
  )
);
/** One pack replace alone is asked about as the episodes it changes. */
const episodes = computed(() => {
  const [only, ...others] = confirmed.value;
  return others.length === 0 && only?.item.action === 'pack_replace'
    ? replaced(confirmed.value).swapped
    : null;
});

function text(line: Exclude<BatchLine, PackLine>) {
  const action = line.item.action;
  let key: string = action;
  if (action === 'reject' && line.fromShelf) key = 'reject_shelf';
  else if (action === 'keep') key = 'keep_over';
  else if (
    action === 'rollback' &&
    line.kind === 'answer' &&
    line.purpose === 'relocate'
  ) {
    key = 'rollback_relocate';
  }
  return t(`ledger.will.${key}`, {
    current: line.current ?? t('ledger.no_video'),
    target: line.target ?? '',
    episode: line.official ?? '',
    title: line.title,
  });
}

function request() {
  if (
    lines.value.length === 0 ||
    sending.value ||
    verifying.value ||
    tooMany.value
  ) {
    return;
  }
  // Keeping the current version writes nothing, so it needs no second look.
  if (lines.value.every((l) => l.item.action === 'keep')) {
    props.batch.submit([...lines.value]);
    return;
  }
  confirmed.value = [...lines.value];
  confirming.value = true;
}

function send() {
  confirming.value = false;
  props.batch.submit(confirmed.value);
}

/** A read that changed what was confirmed takes the confirmation away. */
watch(verifying, (now) => {
  if (now) confirming.value = false;
});
</script>

<template>
  <div
    v-if="lines.length > 0 || sending > 0"
    class="lg-batch"
    data-testid="ledger-batch-bar"
  >
    <div class="lg-batch__summary" role="status">
      <template v-if="sending > 0">
        <span class="lg-spinner" aria-hidden="true" />
        {{ $t('ledger.batch.sending', { count: sending }) }}
      </template>
      <template v-else>
        <strong>{{
          packsOnly
            ? $t('ledger.batch.picked_packs', { n: lines.length }, lines.length)
            : $t('ledger.batch.picked', { count: lines.length })
        }}</strong>
        <span>{{ summary }}</span>
        <span v-if="tooMany" class="lg-batch__limit">
          {{ $t('ledger.batch.too_many', { limit: BATCH_LIMIT }) }}
        </span>
        <span
          v-if="verifying"
          class="lg-batch__limit"
          data-testid="ledger-batch-verifying"
        >
          {{ $t('ledger.batch.verifying') }}
        </span>
      </template>
    </div>
    <div class="lg-batch__actions">
      <button
        type="button"
        class="vs-btn vs-btn--ghost"
        :disabled="sending > 0"
        data-testid="ledger-batch-clear"
        @click="batch.clear()"
      >
        {{ $t('ledger.batch.clear') }}
      </button>
      <button
        type="button"
        class="vs-btn vs-btn--primary"
        :disabled="sending > 0 || lines.length === 0 || tooMany || verifying"
        data-testid="ledger-batch-apply"
        @click="request"
      >
        {{
          packsOnly
            ? $t('ledger.batch.apply_packs', { n: lines.length }, lines.length)
            : $t('ledger.batch.apply', { count: sending || lines.length })
        }}
      </button>
    </div>
  </div>

  <ab-popup
    v-model:show="confirming"
    :title="
      episodes === null
        ? $t(
            'ledger.batch.confirm_title',
            { count: confirmed.length },
            confirmed.length
          )
        : $t('ledger.pack.confirm.title', { n: episodes }, episodes)
    "
    css="lg-popup w-640 max-w-92vw"
  >
    <div class="lg-confirm" data-testid="ledger-confirm">
      <ol class="lg-confirm__list">
        <li
          v-for="line in confirmed"
          :key="line.key"
          :class="{ 'lg-confirm__item--danger': DANGER.has(line.item.action) }"
          :data-testid="`confirm-${line.key}`"
        >
          <strong>{{ line.title }} {{ line.episode }}</strong>
          <LedgerPackConfirm v-if="line.kind === 'pack'" :line="line" />
          <div v-else>{{ text(line) }}</div>
        </li>
      </ol>
      <p v-if="swaps" class="lg-note lg-note--warn" data-testid="swap-risk">
        {{ $t('ledger.batch.swap_risk') }}
      </p>
      <p v-if="swaps" class="lg-note" data-testid="swap-subtitles">
        {{ $t('ledger.batch.swap_subtitles') }}
      </p>
      <div class="lg-confirm__actions">
        <button
          type="button"
          class="vs-btn vs-btn--ghost"
          @click="confirming = false"
        >
          {{ $t('ledger.cancel') }}
        </button>
        <button
          type="button"
          class="vs-btn vs-btn--primary"
          data-testid="ledger-confirm-send"
          @click="send"
        >
          {{
            episodes === null
              ? $t('ledger.batch.confirm', { count: confirmed.length })
              : $t('ledger.pack.confirm.button', { n: episodes }, episodes)
          }}
        </button>
      </div>
    </div>
  </ab-popup>
</template>
