<script lang="ts" setup>
import type { LedgerEpisode } from '#/ledger';
import LedgerReply from './ledger-reply.vue';
import { apiLedger } from '@/api/ledger';
import { formatFileSize, formatLocalTime } from '@/utils/episode-versions';
import { fillOffered, fillSubtitles } from '@/utils/ledger';

/**
 * An official video from before the ledger: what the last read-only look at
 * its Season folder showed, and the owner's confirm of one file of it.
 */
const props = withDefaults(
  defineProps<{ episode: LedgerEpisode; locked?: boolean }>(),
  { locked: false }
);
const emit = defineEmits<{ (e: 'changed'): void }>();

const { t } = useMyI18n();
const message = useMessage();
const store = useLedgerStore();

const binding = computed(() => props.episode.legacy_binding);
const audit = computed(() => binding.value?.audit ?? null);
const fillable = computed(
  () =>
    fillOffered(props.episode) &&
    props.episode.awaiting.length + props.episode.set_aside.length > 0
);
const oldSubtitles = computed(() => fillSubtitles(props.episode));
const key = computed(() => `legacy:${props.episode.slot_id}`);
const run = computed(() => store.replies[key.value]);
const disabled = computed(
  () => props.locked || props.episode.busy || run.value?.phase === 'running'
);
/** A finished look or confirm is already shown by the panel itself. */
const reply = computed(() =>
  run.value?.phase === 'answered' && run.value.reply.result === 'done'
    ? undefined
    : run.value
);

/** The file the owner is asked about once more before it is bound. */
const asking = ref<string | null>(null);
watch(
  () => `${audit.value?.fingerprint}:${props.episode.slot_version}`,
  () => (asking.value = null)
);
onDeactivated(() => (asking.value = null));

async function look() {
  asking.value = null;
  await store.act(key.value, () =>
    apiLedger.auditLegacy(props.episode.slot_id)
  );
  emit('changed');
}

async function confirm(fileId: string) {
  const shown = binding.value;
  if (!shown?.audit) return;
  const body = {
    member_id: shown.member_id,
    file_id: fileId,
    fingerprint: shown.audit.fingerprint,
    shown_slot_version: props.episode.slot_version,
  };
  asking.value = null;
  const answer = await store.act(key.value, () =>
    apiLedger.bindLegacy(props.episode.slot_id, body)
  );
  if (answer?.result === 'done') message.success(t('ledger.legacy.bound'));
  emit('changed');
}

function size(value: number | null) {
  return value === null
    ? t('ledger.legacy.unknown_size')
    : formatFileSize(value);
}
</script>

<template>
  <section
    v-if="binding"
    class="lg-legacy"
    :data-testid="`legacy-binding-${episode.slot_id}`"
  >
    <div class="lg-legacy__head">
      <strong>{{ $t('ledger.legacy.title') }}</strong>
      <span class="lg-file__meta">
        {{ $t(`ledger.legacy.kind.${binding.kind}`) }}
      </span>
    </div>
    <div class="lg-file__meta">
      {{
        $t('ledger.legacy.on_record', {
          size: size(binding.recorded_size),
          id: binding.recorded_file_id ?? $t('ledger.legacy.no_id'),
        })
      }}
    </div>

    <template v-if="audit">
      <div
        class="lg-note"
        :class="{ 'lg-note--warn': audit.reason !== 'candidate' }"
        data-testid="legacy-reason"
      >
        {{
          $t(`ledger.legacy.reason.${audit.reason}`, {
            count: audit.candidates.length,
          })
        }}
        <div
          v-if="fillable && oldSubtitles.length > 0"
          data-testid="fill-subtitle-block"
        >
          {{
            $t('ledger.fill.old_subtitle', { names: oldSubtitles.join(', ') })
          }}
        </div>
        <div v-else-if="fillable" data-testid="fill-hint">
          {{ $t('ledger.fill.hint') }}
        </div>
      </div>
      <div class="lg-file__meta">
        {{
          $t('ledger.legacy.read_at', {
            time: formatLocalTime(audit.audited_at),
            path: audit.season_path ?? '—',
          })
        }}
      </div>

      <ul v-if="audit.candidates.length > 0" class="lg-legacy__files">
        <li
          v-for="file in audit.candidates"
          :key="file.file_id"
          class="lg-legacy__file"
          :data-testid="`legacy-candidate-${file.file_id}`"
        >
          <div class="lg-file">
            <div class="lg-file__name">{{ file.name }}</div>
            <div class="lg-file__tags">
              <span class="lg-file__meta">{{ size(file.size) }}</span>
              <span
                v-if="file.size_match !== null"
                class="vs-chip"
                :class="file.size_match ? 'vs-chip--auto' : 'vs-chip--warn'"
              >
                {{
                  $t(
                    file.size_match
                      ? 'ledger.legacy.size_same'
                      : 'ledger.legacy.size_differs'
                  )
                }}
              </span>
              <span
                v-if="file.id_match !== null"
                class="vs-chip"
                :class="file.id_match ? 'vs-chip--auto' : 'vs-chip--warn'"
              >
                {{
                  $t(
                    file.id_match
                      ? 'ledger.legacy.id_same'
                      : 'ledger.legacy.id_differs'
                  )
                }}
              </span>
              <span class="lg-file__meta">ID {{ file.file_id }}</span>
            </div>
            <div v-if="file.blocked" class="lg-row__why">
              {{ $t(`ledger.legacy.blocked.${file.blocked}`) }}
            </div>
          </div>
          <button
            v-if="!file.blocked && asking !== file.file_id"
            type="button"
            class="lg-choice"
            :disabled="disabled"
            data-testid="legacy-pick"
            @click="asking = file.file_id"
          >
            {{ $t('ledger.legacy.pick') }}
          </button>
          <div
            v-if="asking === file.file_id"
            class="lg-note lg-note--warn lg-legacy__asking"
            data-testid="legacy-asking"
          >
            <div>
              {{
                $t('ledger.legacy.ask', {
                  file: file.name,
                  episode: episode.official_name,
                })
              }}
            </div>
            <div>{{ $t('ledger.legacy.ask_after') }}</div>
            <div class="lg-card__actions">
              <button
                type="button"
                class="vs-btn vs-btn--primary"
                :disabled="disabled"
                data-testid="legacy-confirm"
                @click="confirm(file.file_id)"
              >
                {{ $t('ledger.legacy.confirm') }}
              </button>
              <button
                type="button"
                class="vs-btn vs-btn--ghost"
                @click="asking = null"
              >
                {{ $t('ledger.cancel') }}
              </button>
            </div>
          </div>
        </li>
      </ul>

      <details v-if="audit.related.length > 0" class="lg-details" open>
        <summary>{{ $t('ledger.legacy.related') }}</summary>
        <ul class="lg-list">
          <li v-for="file in audit.related" :key="file.file_id">
            <span class="lg-file__name">{{ file.name }}</span>
            <span class="lg-file__meta">
              {{ size(file.size) }} · {{ $t(`ledger.legacy.why.${file.why}`) }}
            </span>
          </li>
        </ul>
      </details>
    </template>
    <div v-else class="lg-file__meta">{{ $t('ledger.legacy.never') }}</div>

    <div class="lg-card__actions">
      <button
        type="button"
        class="vs-btn vs-btn--ghost vs-btn--small"
        :disabled="disabled"
        data-testid="legacy-audit"
        @click="look"
      >
        {{ $t(audit ? 'ledger.legacy.again' : 'ledger.legacy.look') }}
      </button>
    </div>
    <LedgerReply :reply="reply" />
  </section>
</template>
