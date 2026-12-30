<script lang="ts" setup>
import type { LedgerStep, OpAction, WaitingOp } from '#/ledger';
import LedgerReply from './ledger-reply.vue';
import type { ItemReply } from '@/store/ledger';
import {
  type EpisodeEntry,
  canGiveUp,
  canPutBack,
  codeText,
  currentStep,
  isDeletion,
  isUnconfirmed,
  isUnlocated,
  isWriteLost,
  observedPlace,
  oldIsHeld,
  onlyEndMissing,
  playableState,
  seasonFoldersOf,
  takeBackPlace,
  unrecordedStep,
} from '@/utils/ledger';
import { formatFileSize, formatLocalTime } from '@/utils/episode-versions';

const props = withDefaults(
  defineProps<{
    op: WaitingOp;
    entry?: EpisodeEntry;
    reply?: ItemReply;
    /** The answer picked for this op in the batch, if any. */
    picked?: OpAction | null;
    locked?: boolean;
  }>(),
  { entry: undefined, reply: undefined, picked: null, locked: false }
);

const emit = defineEmits<{ (e: 'answer', action: OpAction): void }>();

const { t } = useMyI18n();

const unconfirmed = computed(() => isUnconfirmed(props.op));
const writeLost = computed(() => isWriteLost(props.op));
const endMissing = computed(() => onlyEndMissing(props.op));
const unlocated = computed(() =>
  props.op.steps.some((s) => isUnlocated(props.op, s.file.file_ref))
);
const seasons = computed(() => seasonFoldersOf(props.entry?.show));
const oldHeld = computed(() => oldIsHeld(props.op, seasons.value));
const historical = computed(() => props.op.purpose === 'legacy_restore');
const takingBack = computed(() => props.op.purpose === 'take_back');
const deleting = computed(() => isDeletion(props.op));
/** The words of the ops that put nothing in an episode's place. */
const ownWords = computed(() => {
  if (takingBack.value) return 'take_back';
  if (historical.value) return 'restore';
  return deleting.value ? 'purge' : null;
});
const playable = computed(() => playableState(props.op));
const running = computed(
  () => props.locked || props.reply?.phase === 'running'
);
/** A file the ledger does not know holds the name: the plain story. */
const nameTaken = computed(() =>
  props.op.error_code === 'name_taken' && props.op.name_taken
    ? props.op.name_taken
    : null
);
/** A season-scope stop of an op whose old video the ledger has in recovery/. */
const heldInRecovery = computed(
  () =>
    props.op.error_code === 'left_confirmed_season' &&
    props.op.in_recovery.length > 0
);

const relocate = computed(() =>
  props.op.purpose === 'relocate' ? (props.op.relocate ?? null) : null
);

const title = computed(() => {
  if (relocate.value) return relocate.value.from.title;
  if (props.entry) {
    return `${props.entry.show.title} ${props.entry.episode.label}`;
  }
  return props.op.steps[0]?.file.name ?? `#${props.op.op_id}`;
});

const playableText = computed(() => {
  if (historical.value && playable.value === 'vacant') {
    return t('ledger.playable.vacant_restore');
  }
  if (playable.value === 'vacant' && !oldHeld.value) {
    return t('ledger.playable.vacant_moved');
  }
  return t(`ledger.playable.${playable.value}`);
});

const reason = computed(() => {
  const code = props.op.error_code;
  if (!code) return t('ledger.code.unknown', { code: '—' });
  if (heldInRecovery.value) return t('ledger.code.left_confirmed_season_held');
  if (relocate.value && code === 'destination_moved') {
    return t('ledger.code.destination_moved_relocate');
  }
  return codeText(t, code);
});

/** Whether the stopped write is left from a build that may have queued more. */
const inherited = computed(() => props.op.stop.unprovable === 'earlier_build');

const files = computed(() => {
  const arrived = unrecordedStep(props.op);
  const byFile = new Map<number, LedgerStep[]>();
  for (const step of props.op.steps) {
    const steps = byFile.get(step.file.file_ref) ?? [];
    steps.push(step);
    byFile.set(step.file.file_ref, steps);
  }
  return [...byFile.values()].map((steps) => {
    const current = currentStep(steps);
    const seen = observedPlace(props.op, current, seasons.value);
    const observed =
      'placement' in seen
        ? t(`ledger.observed.${seen.where}`, {
            place: t(`ledger.place.${seen.placement}`),
            op: props.op.op_id,
            folder: seen.placement,
          })
        : t(`ledger.observed.${seen.where}`);
    const state = current.seq === arrived?.seq ? 'unrecorded' : current.state;
    return { file: current.file, step: current, state, observed };
  });
});
</script>

<template>
  <article
    class="lg-card"
    :class="{ 'lg-card--alert': unconfirmed }"
    :data-testid="`op-${op.op_id}`"
  >
    <header class="lg-card__head">
      <h3 class="lg-card__title">
        {{ title }}
        <span class="lg-card__sub">
          {{ $t(`ledger.op_purpose.${op.purpose}`) }} ·
          {{ formatLocalTime(op.created_at ?? '') }}
        </span>
      </h3>
      <span class="vs-chip vs-chip--warn">
        {{
          $t(unconfirmed ? 'ledger.state.unconfirmed' : 'ledger.state.stopped')
        }}
      </span>
    </header>

    <template v-if="unconfirmed">
      <div class="lg-note lg-note--warn" data-testid="unconfirmed-headline">
        <strong>{{
          $t(
            ownWords
              ? `ledger.unconfirmed.${ownWords}_title`
              : 'ledger.unconfirmed.title'
          )
        }}</strong>
        <div>
          {{
            $t(
              ownWords
                ? `ledger.unconfirmed.${ownWords}_body`
                : 'ledger.unconfirmed.body'
            )
          }}
        </div>
        <div v-if="inherited">{{ $t('ledger.unconfirmed.inherited') }}</div>
      </div>
    </template>
    <div
      v-else-if="nameTaken"
      class="lg-note lg-note--warn"
      data-testid="op-name-taken"
    >
      <strong>{{
        $t(
          takingBack
            ? 'ledger.op.name_taken.take_back_title'
            : 'ledger.op.name_taken.title',
          { name: nameTaken }
        )
      }}</strong>
      <div>
        {{
          $t(
            relocate
              ? 'ledger.op.name_taken.relocate_body'
              : ownWords
                ? `ledger.op.name_taken.${ownWords}_body`
                : 'ledger.op.name_taken.body'
          )
        }}
      </div>
      <div v-if="canGiveUp(op) && !ownWords">
        {{ $t('ledger.op.name_taken.choose') }}
      </div>
    </div>
    <div
      v-else-if="writeLost"
      class="lg-note lg-note--warn"
      data-testid="op-write-lost"
    >
      <strong>{{ $t('ledger.op.write_lost.title') }}</strong>
      <div>
        {{
          $t(
            unlocated
              ? 'ledger.op.write_lost.unlocated_body'
              : 'ledger.op.write_lost.body'
          )
        }}
      </div>
    </div>
    <div v-else class="lg-note lg-note--warn" data-testid="op-reason">
      <div>{{ reason }}</div>
      <div v-if="heldInRecovery && op.placed" data-testid="op-placed-before">
        {{ $t('ledger.op.placed_before_pause') }}
      </div>
    </div>

    <div v-if="takingBack" class="lg-note" data-testid="op-take-back">
      <div>{{ $t(`ledger.op.take_back.${takeBackPlace(op)}`) }}</div>
      <div>{{ $t('ledger.op.take_back.shelf') }}</div>
      <div>
        {{
          $t(
            unconfirmed
              ? 'ledger.op.take_back.reread'
              : 'ledger.op.take_back.retry'
          )
        }}
      </div>
    </div>

    <div
      v-if="ownWords && canGiveUp(op)"
      class="lg-note"
      data-testid="op-give-up"
    >
      {{ $t(`ledger.op.give_up.${ownWords}`) }}
    </div>

    <dl class="lg-facts">
      <div>
        <dt>{{ $t('ledger.facts.effect') }}</dt>
        <dd>{{ $t(`ledger.effect.${op.purpose}`) }}</dd>
      </div>
      <div v-if="relocate" data-testid="op-relocate">
        <dt>{{ $t('ledger.facts.relocate') }}</dt>
        <dd>
          {{
            $t('ledger.op.relocate_from_to', {
              from: relocate.from.path,
              to: relocate.to.path,
              done: relocate.done,
              total: relocate.total,
            })
          }}
        </dd>
      </div>
      <div v-if="op.purpose !== 'purge'" data-testid="op-playable">
        <dt>{{ $t('ledger.facts.playable') }}</dt>
        <dd>{{ playableText }}</dd>
      </div>
      <div data-testid="op-outcome">
        <dt>{{ $t('ledger.facts.outcome') }}</dt>
        <dd>
          {{
            $t(unconfirmed ? 'ledger.facts.unconfirmed' : 'ledger.facts.open')
          }}
        </dd>
      </div>
    </dl>
    <div v-if="op.rolling_back" class="lg-note">
      {{ $t('ledger.op.rolling_back') }}
    </div>
    <div v-if="!unconfirmed && oldHeld" class="lg-note">
      {{ $t('ledger.op.in_recovery') }}
    </div>

    <ul class="lg-places" data-testid="op-files">
      <li v-for="row in files" :key="row.file.file_ref" class="lg-place">
        <div class="lg-file__name">
          {{ row.file.name }}
          <span class="lg-file__meta">
            {{ $t(`ledger.kind.${row.file.kind}`) }}
            <template v-if="row.file.size !== null">
              · {{ formatFileSize(row.file.size) }}
            </template>
          </span>
        </div>
        <div class="lg-file__meta lg-file__name">
          {{ row.file.source_rel_path }}
        </div>
        <div class="lg-place__grid">
          <span>{{ $t('ledger.facts.recorded') }}</span>
          <span>{{ $t(`ledger.place.${row.file.placement}`) }}</span>
          <span>{{ $t('ledger.facts.observed') }}</span>
          <span>{{ row.observed }}</span>
          <span>{{ $t('ledger.facts.step') }}</span>
          <span>
            {{ $t(`ledger.step.${row.step.action}`) }} →
            {{ $t(`ledger.place.${row.step.to_placement}`) }}
            · {{ $t(`ledger.step_state.${row.state}`) }}
          </span>
        </div>
      </li>
    </ul>

    <div v-if="unconfirmed" class="lg-note" data-testid="unconfirmed-advice">
      <div v-if="!deleting">{{ $t('ledger.unconfirmed.keep_in_place') }}</div>
      <div>
        {{
          $t(
            ownWords
              ? `ledger.unconfirmed.no_put_back_${ownWords}`
              : 'ledger.unconfirmed.no_put_back'
          )
        }}
      </div>
    </div>

    <div class="lg-card__actions">
      <button
        v-if="canGiveUp(op)"
        type="button"
        class="lg-choice"
        :class="{
          'lg-choice--danger': !ownWords,
          'lg-choice--on': picked === 'discard',
        }"
        :aria-pressed="picked === 'discard'"
        :disabled="running"
        data-testid="op-discard"
        @click="emit('answer', 'discard')"
      >
        {{
          $t(
            ownWords
              ? `ledger.action.discard_${op.purpose}`
              : 'ledger.op.discard'
          )
        }}
      </button>
      <button
        v-if="op.actions.includes('retry')"
        type="button"
        class="lg-choice"
        :class="{ 'lg-choice--on': picked === 'retry' }"
        :aria-pressed="picked === 'retry'"
        :disabled="running"
        data-testid="op-retry"
        @click="emit('answer', 'retry')"
      >
        {{ $t(unconfirmed ? 'ledger.op.reread' : 'ledger.op.retry') }}
      </button>
      <button
        v-if="canPutBack(op)"
        type="button"
        class="lg-choice"
        :class="{ 'lg-choice--on': picked === 'rollback' }"
        :aria-pressed="picked === 'rollback'"
        :disabled="running"
        data-testid="op-put-back"
        @click="emit('answer', 'rollback')"
      >
        {{ $t(relocate ? 'ledger.op.move_back' : 'ledger.op.put_back') }}
      </button>
      <span v-if="unconfirmed" class="lg-file__meta">
        {{ $t('ledger.op.reread_hint') }}
      </span>
      <span v-else-if="nameTaken" class="lg-file__meta">
        {{ $t('ledger.op.retry_hint') }}
      </span>
      <span v-else-if="writeLost" class="lg-file__meta">
        {{
          $t(
            endMissing
              ? 'ledger.op.write_lost.end_hint'
              : 'ledger.op.write_lost.retry_hint'
          )
        }}
      </span>
    </div>
    <LedgerReply
      :reply="reply"
      :held-in-recovery="heldInRecovery"
      :purpose="op.purpose"
    />

    <details class="lg-details">
      <summary>{{ $t('ledger.diagnostics') }}</summary>
      <code>#{{ op.op_id }} · {{ op.error_code }}</code>
      <code v-if="op.error_detail">{{ op.error_detail }}</code>
    </details>
  </article>
</template>
