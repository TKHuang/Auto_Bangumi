<script lang="ts" setup>
import type { LedgerOutcome } from '@/hooks/useLedgerBatch';
import {
  explainDecision,
  leftLines,
  resultTone,
  wordsKey,
} from '@/utils/ledger';
import type { LedgerError } from '@/utils/ledger-errors';
import { explainPack } from '@/utils/ledger-pack';

const props = withDefaults(
  defineProps<{
    outcomes: LedgerOutcome[];
    failure?: LedgerError | null;
    /** Episodes with a subtitle still to be placed. */
    subtitleSlots?: ReadonlySet<number>;
  }>(),
  { failure: null, subtitleSlots: () => new Set<number>() }
);

const emit = defineEmits<{
  (e: 'dismiss'): void;
  (e: 'attention'): void;
}>();

const { t, returnUserLangText } = useMyI18n();

const needsOwner = computed(() =>
  props.outcomes.some(
    (o) => o.reply.result === 'needs_owner' || subtitleLeft(o)
  )
);
const finished = computed(
  () =>
    props.outcomes.filter(
      (o) => o.reply.result === 'done' || o.reply.result === 'kept'
    ).length
);

function subtitleLeft(outcome: LedgerOutcome) {
  return (
    outcome.reply.result === 'done' &&
    outcome.reply.slot_id !== null &&
    props.subtitleSlots.has(outcome.reply.slot_id)
  );
}

function explain(outcome: LedgerOutcome) {
  if (subtitleLeft(outcome)) return t('ledger.results.subtitle_left');
  const { line } = outcome;
  return explainDecision(outcome.reply, t, {
    purpose: line.kind === 'answer' ? line.purpose : null,
  });
}

/**
 * Each outcome with what it says and, line by line, what is left to read: a
 * pack's episodes, or the files a given-up deletion left.
 */
const said = computed(() =>
  ordered.value.map((outcome) => ({
    outcome,
    ...(outcome.line.kind === 'pack'
      ? explainPack(outcome.reply, outcome.line.pack, t)
      : { text: explain(outcome), problems: leftLines(outcome.reply, t) }),
  }))
);

function tone(outcome: LedgerOutcome) {
  return subtitleLeft(outcome) ? 'warn' : resultTone(outcome.reply.result);
}

/** What did not finish comes first; the order sent is kept within each. */
const ordered = computed(() => {
  const settled = (o: LedgerOutcome) =>
    ['ok', 'info'].includes(tone(o)) ? 1 : 0;
  return [...props.outcomes].sort((a, b) => settled(a) - settled(b));
});

const failureText = computed(() => {
  const error = props.failure;
  if (!error) return '';
  const said = returnUserLangText({
    en: error.msg_en,
    'zh-CN': error.msg_zh,
  });
  // A 409 refused the whole request before any decision ran.
  if (error.status === 409 && said) {
    return t('ledger.results.not_run', { reason: said });
  }
  return t('ledger.results.unknown_request');
});
</script>

<template>
  <section class="lg-results" aria-live="polite" data-testid="ledger-results">
    <header class="lg-results__head">
      <strong v-if="failure">{{ $t('ledger.results.failed_title') }}</strong>
      <strong v-else>
        {{
          $t(
            finished === outcomes.length
              ? 'ledger.results.all_finished'
              : 'ledger.results.title',
            {
              total: outcomes.length,
              finished,
              open: outcomes.length - finished,
            }
          )
        }}
      </strong>
      <span class="lg-results__tools">
        <button
          v-if="needsOwner"
          type="button"
          class="vs-btn vs-btn--ghost vs-btn--small"
          data-testid="results-attention"
          @click="emit('attention')"
        >
          {{ $t('ledger.go_attention') }}
        </button>
        <button
          type="button"
          class="vs-btn vs-btn--ghost vs-btn--small"
          data-testid="results-dismiss"
          @click="emit('dismiss')"
        >
          {{ $t('ledger.results.dismiss') }}
        </button>
      </span>
    </header>
    <p v-if="failure" class="lg-results__failure">{{ failureText }}</p>
    <ul v-else class="lg-results__list">
      <li
        v-for="{ outcome, text, problems } in said"
        :key="outcome.line.key"
        class="lg-results__item"
        :data-testid="`result-${outcome.line.key}`"
      >
        <span class="lg-tone" :class="`lg-tone--${tone(outcome)}`">
          {{ $t(`ledger.results.result.${outcome.reply.result}`) }}
        </span>
        <div class="lg-results__text">
          <div>
            <strong>{{ outcome.line.title }} {{ outcome.line.episode }}</strong>
            · {{ $t(`ledger.action.${wordsKey(outcome.line)}`) }}
            <template v-if="outcome.line.group">
              （{{ outcome.line.group }}）
            </template>
          </div>
          <div class="lg-results__why">{{ text }}</div>
          <ul v-if="problems.length > 0" class="lg-list">
            <li v-for="problem in problems" :key="problem">{{ problem }}</li>
          </ul>
          <details v-if="outcome.reply.detail" class="lg-details">
            <summary>{{ $t('ledger.diagnostics') }}</summary>
            <code>{{ outcome.reply.detail }}</code>
          </details>
        </div>
      </li>
    </ul>
  </section>
</template>
