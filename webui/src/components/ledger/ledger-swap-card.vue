<script lang="ts" setup>
import type { LegacyProbe, LegacySwap, WaitingOp } from '#/ledger';
import LedgerReply from './ledger-reply.vue';
import type { ItemReply } from '@/store/ledger';
import { type EpisodeEntry, KNOWN_CODES } from '@/utils/ledger';
import { formatLocalTime } from '@/utils/episode-versions';

const props = defineProps<{
  swap: LegacySwap;
  entry?: EpisodeEntry;
  /** A restore of this swap that stopped for the owner. */
  restoreOp?: WaitingOp;
  probe?: LegacyProbe;
  reply?: ItemReply;
}>();

const emit = defineEmits<{
  (e: 'probe'): void;
  (e: 'restore'): void;
  (e: 'attention'): void;
}>();

const { t } = useMyI18n();

const busy = computed(() => props.entry?.episode.busy === true);
/** A restore already runs or stopped: a second one is refused. */
const pending = computed(() => props.restoreOp !== undefined || busy.value);
const running = computed(() => props.reply?.phase === 'running');
const restored = computed(() => props.swap.error_code === 'restored_by_owner');

const title = computed(() => {
  if (props.entry) {
    return `${props.entry.show.title} ${props.entry.episode.label}`;
  }
  return props.swap.official_name ?? props.swap.episode_key ?? '';
});

const SWAP_ERRORS: ReadonlySet<string> = new Set([
  'downloader_error',
  'name_taken',
  'restored_by_owner',
  'retire_refused',
  'rule_disabled',
  'source_dead',
  'timeout',
  'unsupported',
  'verify_mismatch',
]);

const failure = computed(() => {
  const code = props.swap.error_code;
  if (!code) return '';
  return SWAP_ERRORS.has(code)
    ? t(`ledger.swap.error.${code}`)
    : t('ledger.code.unknown', { code });
});

const probeText = computed(() => {
  const reason = props.probe?.reason;
  if (!reason) return '';
  return KNOWN_CODES.has(reason)
    ? t(`ledger.code.${reason}`)
    : t('ledger.code.unknown', { code: reason });
});
</script>

<template>
  <article class="lg-card" :data-testid="`legacy-swap-${swap.swap_id}`">
    <header class="lg-card__head">
      <h3 class="lg-card__title">
        {{ title }}
        <span class="lg-card__sub">
          {{ $t('ledger.swap.number', { id: swap.swap_id }) }} ·
          {{ $t(`versions.trigger.${swap.trigger}`) }} ·
          {{ formatLocalTime(swap.finished_at ?? swap.created_at ?? '') }}
        </span>
      </h3>
      <span
        class="vs-chip"
        :class="
          swap.leftover
            ? 'vs-chip--warn'
            : restored
              ? 'vs-chip--auto'
              : 'vs-chip--muted'
        "
      >
        {{
          $t(restored ? 'ledger.swap.restored' : `versions.step.${swap.step}`)
        }}
      </span>
    </header>
    <div v-if="swap.official_name" class="lg-file__name">
      {{ swap.official_name }}
    </div>
    <div v-if="failure && !restored" class="lg-file__meta">{{ failure }}</div>

    <template v-if="swap.leftover">
      <div class="lg-note lg-note--warn">{{ $t('ledger.swap.leftover') }}</div>
      <div
        v-if="pending"
        class="lg-note lg-note--warn"
        data-testid="restore-pending"
      >
        {{ $t(restoreOp ? 'ledger.swap.restore_stopped' : 'ledger.swap.busy') }}
        <button
          v-if="restoreOp"
          type="button"
          class="lg-link"
          @click="emit('attention')"
        >
          {{ $t('ledger.go_attention') }}
        </button>
      </div>
      <template v-else>
        <div v-if="probe" class="lg-note" data-testid="probe-result">
          <strong>{{
            $t(probe.safe ? 'ledger.swap.safe' : 'ledger.swap.unsafe')
          }}</strong>
          <div>{{ probeText }}</div>
          <div v-if="probe.restore_name" class="lg-file__name">
            {{ $t('ledger.swap.restore_as', { name: probe.restore_name }) }}
          </div>
          <ul v-if="probe.holders.length > 0" class="lg-list">
            <li v-for="holder in probe.holders" :key="holder.file_id">
              <span class="lg-file__name">{{ holder.name }}</span>
            </li>
          </ul>
        </div>
        <div class="lg-card__actions">
          <button
            type="button"
            class="vs-btn vs-btn--ghost"
            :disabled="running"
            data-testid="swap-probe"
            @click="emit('probe')"
          >
            {{ $t('ledger.swap.probe') }}
          </button>
          <button
            v-if="probe?.safe"
            type="button"
            class="vs-btn vs-btn--primary"
            :disabled="running"
            data-testid="swap-restore"
            @click="emit('restore')"
          >
            {{ $t('ledger.swap.restore') }}
          </button>
        </div>
      </template>
    </template>
    <LedgerReply :reply="reply" />
    <details
      v-if="swap.error_detail || swap.retired_file_id"
      class="lg-details"
    >
      <summary>{{ $t('ledger.diagnostics') }}</summary>
      <code v-if="swap.retired_file_id">{{ swap.retired_file_id }}</code>
      <code v-if="swap.error_detail">{{ swap.error_detail }}</code>
    </details>
  </article>
</template>
