<script lang="ts" setup>
import type { AttemptAction, WaitingAttempt } from '#/ledger';
import LedgerReply from './ledger-reply.vue';
import type { ItemReply } from '@/store/ledger';
import { KNOWN_PROBLEMS } from '@/utils/ledger';
import { formatFileSize, formatLocalTime } from '@/utils/episode-versions';

const props = withDefaults(
  defineProps<{
    attempt: WaitingAttempt;
    reply?: ItemReply;
    /** The answer picked for this download in the batch, if any. */
    picked?: PlainAction | null;
    locked?: boolean;
  }>(),
  { reply: undefined, picked: null, locked: false }
);

type PlainAction = 'recheck' | 'abandon';

const emit = defineEmits<{
  (e: 'answer', action: PlainAction): void;
  (e: 'confirm', fingerprint: string): void;
  (e: 'assign', episode: number): void;
}>();

const { t } = useMyI18n();

const failed = computed(() => props.attempt.state === 'failed');
const problem = computed(() => {
  const key = props.attempt.problem;
  if (!key) return t('ledger.problem.unknown', { code: '—' });
  return KNOWN_PROBLEMS.has(key)
    ? t(`ledger.problem.${key}`)
    : t('ledger.problem.unknown', { code: key });
});
/** PikPak no longer lists the task: ended (failed) or still waiting on files in its folder. */
const taskGone = computed(
  () => props.attempt.problem === 'task_gone' && !props.attempt.unwanted
);
const running = computed(
  () => props.locked || props.reply?.phase === 'running'
);

const episode = ref('');
const episodeNumber = computed(() => {
  const value = Number(episode.value);
  return episode.value.trim() !== '' && Number.isFinite(value) && value > 0
    ? value
    : null;
});

/**
 * `confirm_files` sends the listed files' fingerprint and cannot be taken
 * back: ask once more. `recheck` and `abandon` are picks the batch confirms.
 */
const asking = ref<'confirm_files' | null>(null);

/** The files a confirm is about; with none listed there is nothing to confirm. */
const candidates = computed(() => props.attempt.candidates);

function press(action: Exclude<AttemptAction, 'assign_episode'>) {
  if (action !== 'confirm_files') {
    emit('answer', action);
    return;
  }
  if (asking.value !== action) {
    asking.value = action;
    return;
  }
  asking.value = null;
  if (candidates.value) emit('confirm', candidates.value.fingerprint);
}

/** A new list (or none) means the owner has not seen what a confirm would send. */
watch(
  () => candidates.value?.fingerprint,
  () => {
    if (asking.value === 'confirm_files') asking.value = null;
  }
);

const buttons = computed(() =>
  props.attempt.actions.filter(
    (a): a is Exclude<AttemptAction, 'assign_episode'> =>
      a !== 'assign_episode' && (a !== 'confirm_files' || !!candidates.value)
  )
);

/** The files of a download the owner removed go to the trash once confirmed. */
function confirmWords(words: string) {
  return `ledger.attempt.${words}${props.attempt.unwanted ? '_unwanted' : ''}`;
}

/** Still on its way, or ended with files the owner has to decide about. */
const unwantedWords = computed(() =>
  candidates.value ? 'unwanted_unproven' : 'unwanted'
);

const counts = computed(() => ({
  count: candidates.value?.count ?? 0,
  size: formatFileSize(candidates.value?.total_size ?? 0),
}));

/** Exact bytes beside the rounded size: files a byte apart read the same in MiB. */
function exactSize(size: number) {
  return `${formatFileSize(size)} · ${t('ledger.attempt.bytes', { n: size.toLocaleString() })}`;
}

/** `unmatched_files`: what the list promises beside what PikPak shows. */
const unmatched = computed(
  () =>
    props.attempt.problem === 'unmatched_files' &&
    ((props.attempt.expected_files?.length ?? 0) > 0 ||
      (props.attempt.seen_files?.length ?? 0) > 0)
);
</script>

<template>
  <article class="lg-card" :data-testid="`attempt-${attempt.attempt_id}`">
    <header class="lg-card__head">
      <h3 class="lg-card__title lg-file__name">{{ attempt.torrent_name }}</h3>
      <span
        class="vs-chip"
        :class="failed ? 'vs-chip--warn' : 'vs-chip--unfinished'"
      >
        {{ $t(failed ? 'ledger.state.failed' : 'ledger.state.waiting_you') }}
      </span>
    </header>
    <template v-if="attempt.unwanted">
      <div class="lg-note lg-note--warn" data-testid="unwanted">
        {{ $t(`ledger.attempt.${unwantedWords}`) }}
      </div>
      <div class="lg-note lg-note--guide" data-testid="unwanted-hint">
        {{ $t(`ledger.attempt.${unwantedWords}_hint`) }}
      </div>
    </template>
    <div
      v-if="attempt.problem || !attempt.unwanted"
      class="lg-note lg-note--warn"
    >
      {{ problem }}
    </div>
    <div
      v-if="attempt.duplicate_unverified"
      class="lg-note"
      data-testid="duplicate-hint"
    >
      {{ $t('ledger.attempt.duplicate') }}
    </div>
    <div
      v-if="taskGone"
      class="lg-note lg-note--guide"
      data-testid="task-gone-hint"
    >
      {{
        $t(
          failed
            ? 'ledger.attempt.task_gone_failed'
            : 'ledger.attempt.task_gone_waiting'
        )
      }}
    </div>
    <ul v-if="attempt.files.length > 0" class="lg-list">
      <li v-for="file in attempt.files" :key="file.file_ref">
        <span class="lg-file__name">{{ file.name }}</span>
        <span v-if="file.size !== null" class="lg-file__meta">
          {{ formatFileSize(file.size) }}
        </span>
      </li>
    </ul>
    <section
      v-if="candidates"
      class="lg-candidates"
      data-testid="attempt-candidates"
    >
      <div class="lg-file__meta">
        {{ $t('ledger.attempt.candidates', counts) }}
      </div>
      <ul class="lg-list">
        <li v-for="file in candidates.files" :key="file.path">
          <span class="lg-file__name">{{ file.path }}</span>
          <span class="lg-file__meta">{{ formatFileSize(file.size) }}</span>
        </li>
      </ul>
    </section>
    <div
      v-else-if="attempt.problem === 'manifest_missing'"
      class="lg-note"
      data-testid="no-candidates"
    >
      {{ $t('ledger.attempt.no_candidates') }}
    </div>
    <section v-if="unmatched" class="lg-compare" data-testid="unmatched-files">
      <div class="lg-compare__col">
        <h4 class="lg-compare__title">
          {{ $t('ledger.attempt.expected_files') }}
        </h4>
        <ul class="lg-list">
          <li v-for="file in attempt.expected_files" :key="file.path">
            <span class="lg-file__name">{{ file.path }}</span>
            <span class="lg-file__meta">{{ exactSize(file.size) }}</span>
          </li>
        </ul>
      </div>
      <div class="lg-compare__col">
        <h4 class="lg-compare__title">
          {{ $t('ledger.attempt.seen_files') }}
        </h4>
        <ul class="lg-list">
          <li v-for="file in attempt.seen_files" :key="file.path">
            <span class="lg-file__name">{{ file.path }}</span>
            <span class="lg-file__meta">
              {{
                file.size === null
                  ? $t('ledger.attempt.size_unknown')
                  : exactSize(file.size)
              }}
            </span>
          </li>
        </ul>
      </div>
      <div class="lg-note lg-note--guide" data-testid="unmatched-hint">
        {{ $t('ledger.attempt.unmatched_hint') }}
      </div>
    </section>
    <div
      v-if="attempt.checks_stopped"
      class="lg-file__meta"
      data-testid="checks-stopped"
    >
      {{ $t('ledger.attempt.checks_stopped') }}
    </div>
    <div v-if="attempt.next_check_at" class="lg-file__meta">
      {{
        $t('ledger.attempt.next_check', {
          time: formatLocalTime(attempt.next_check_at),
        })
      }}
    </div>
    <div v-if="buttons.length === 0 && !attempt.actions.length" class="lg-note">
      {{ $t('ledger.attempt.no_action') }}
    </div>

    <form
      v-if="attempt.actions.includes('assign_episode')"
      class="lg-assign"
      @submit.prevent="episodeNumber && emit('assign', episodeNumber)"
    >
      <label :for="`assign-${attempt.attempt_id}`">
        {{ $t('ledger.attempt.assign_label') }}
      </label>
      <input
        :id="`assign-${attempt.attempt_id}`"
        v-model="episode"
        class="lg-input lg-input--episode"
        inputmode="decimal"
        autocomplete="off"
        data-testid="assign-input"
      />
      <button
        type="submit"
        class="vs-btn vs-btn--primary"
        :disabled="running || episodeNumber === null"
        data-testid="assign-submit"
      >
        {{ $t('ledger.attempt.assign') }}
      </button>
    </form>

    <div v-if="asking" class="lg-note lg-note--warn" data-testid="asking">
      {{ $t(confirmWords(`ask_${asking}`), counts) }}
    </div>
    <div class="lg-card__actions">
      <button
        v-for="action in buttons"
        :key="action"
        type="button"
        :class="
          action === 'confirm_files'
            ? 'vs-btn vs-btn--primary'
            : [
                'lg-choice',
                {
                  'lg-choice--danger': action === 'abandon',
                  'lg-choice--on': picked === action,
                },
              ]
        "
        :aria-pressed="
          action === 'confirm_files' ? undefined : picked === action
        "
        :disabled="running"
        :data-testid="`attempt-${action}`"
        @click="press(action)"
      >
        {{
          asking === action
            ? $t('ledger.attempt.really')
            : $t(
                action === 'confirm_files'
                  ? confirmWords(action)
                  : `ledger.attempt.${action}`,
                counts
              )
        }}
      </button>
      <button
        v-if="asking"
        type="button"
        class="vs-btn vs-btn--ghost"
        @click="asking = null"
      >
        {{ $t('ledger.cancel') }}
      </button>
    </div>
    <LedgerReply :reply="reply" />
    <details v-if="attempt.message" class="lg-details">
      <summary>{{ $t('ledger.diagnostics') }}</summary>
      <code>{{ attempt.message }}</code>
    </details>
  </article>
</template>
