<script lang="ts" setup>
import type { AnswerAction, LedgerAction } from '#/ledger';
import { BATCH_LIMIT, type LedgerBatch } from '@/hooks/useLedgerBatch';
import type { BatchLine } from '@/utils/ledger';

const props = defineProps<{ batch: LedgerBatch }>();

const { t } = useMyI18n();

const ORDER: readonly (LedgerAction | AnswerAction)[] = [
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
  'restore',
  'recheck',
  'abandon',
  'retry_subtitles',
];

/** Picks that trash something; the confirmation marks them. */
const DANGER: ReadonlySet<string> = new Set(['reject', 'discard', 'abandon']);

const lines = computed(() => props.batch.lines.value);
const sending = computed(() => props.batch.sending.value);
const verifying = computed(() => props.batch.verifying.value);
const summary = computed(() =>
  ORDER.flatMap((action) => {
    const count = lines.value.filter((l) => l.item.action === action).length;
    return count > 0 ? [t(`ledger.batch.count.${action}`, { n: count })] : [];
  }).join(t('ledger.batch.separator'))
);
const tooMany = computed(() => lines.value.length > BATCH_LIMIT);

const confirming = ref(false);
const confirmed = ref<BatchLine[]>([]);
const swaps = computed(() =>
  confirmed.value.some(
    (l) => l.item.action === 'replace' || l.item.action === 'switch'
  )
);

function text(line: BatchLine) {
  const action = line.item.action;
  const key =
    action === 'reject'
      ? line.fromShelf
        ? 'reject_shelf'
        : 'reject'
      : action === 'keep'
        ? 'keep_over'
        : action;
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
          $t('ledger.batch.picked', { count: lines.length })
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
        {{ $t('ledger.batch.apply', { count: sending || lines.length }) }}
      </button>
    </div>
  </div>

  <ab-popup
    v-model:show="confirming"
    :title="
      $t(
        'ledger.batch.confirm_title',
        { count: confirmed.length },
        confirmed.length
      )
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
          <div>{{ text(line) }}</div>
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
          {{ $t('ledger.batch.confirm', { count: confirmed.length }) }}
        </button>
      </div>
    </div>
  </ab-popup>
</template>
