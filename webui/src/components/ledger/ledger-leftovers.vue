<script lang="ts" setup>
import type { InboxLeftover } from '#/ledger';
import LedgerReply from './ledger-reply.vue';
import { apiLedger } from '@/api/ledger';
import { formatFileSize, formatLocalTime } from '@/utils/episode-versions';
import { explainDecision } from '@/utils/ledger';
import { type LeftoverDownload, tally } from '@/utils/ledger-pack';

const props = defineProps<{
  downloads: readonly LeftoverDownload[];
  /** A batch is being sent. */
  locked: boolean;
}>();

const { t } = useMyI18n();
const message = useMessage();
const store = useLedgerStore();
const { replies } = storeToRefs(store);

const replyKey = (attemptId: number) => `leftover:${attemptId}`;

function busy(attemptId: number) {
  return (
    props.locked || replies.value[replyKey(attemptId)]?.phase === 'running'
  );
}

const confirming = ref(false);
const chosen = ref<InboxLeftover[]>([]);

function ask(files: readonly InboxLeftover[]) {
  chosen.value = [...files];
  confirming.value = true;
}

async function send() {
  confirming.value = false;
  const id = chosen.value[0].attempt_id;
  const files = chosen.value.map((f) => f.file_id!);
  const reply = await store.act(replyKey(id), async () => {
    const answer = await apiLedger.answer([
      { kind: 'leftover', id, action: 'trash', files },
    ]);
    return answer.results[0];
  });
  // The answer shows on the download's card; one that left the list has none.
  const listed = store.overview?.leftovers.some((f) => f.attempt_id === id);
  if (!reply || (listed && reply.result !== 'done')) return;
  const said = explainDecision(reply, t);
  if (reply.result === 'done') message.success(said);
  else message.warning(said);
}

function about(file: InboxLeftover) {
  return [
    file.episode,
    file.size === null ? '' : formatFileSize(file.size),
    file.seen_at
      ? t('ledger.leftover.seen', { time: formatLocalTime(file.seen_at) })
      : '',
  ]
    .filter(Boolean)
    .join(' · ');
}
</script>

<template>
  <section class="lg-show" data-testid="inbox-leftovers">
    <h2 class="lg-show__title">{{ $t('ledger.leftover.title') }}</h2>
    <div class="lg-note">{{ $t('ledger.leftover.note') }}</div>
    <article
      v-for="download in downloads"
      :key="download.id"
      class="lg-card"
      :data-testid="`leftover-${download.id}`"
    >
      <header class="lg-card__head">
        <div>
          <h3 class="lg-card__title">
            {{ download.show }}
            <template v-if="download.season !== null">
              {{ $t('ledger.season', { season: download.season }) }}
            </template>
          </h3>
          <p v-if="download.release !== download.show" class="lg-file__meta">
            {{ download.release }}
          </p>
        </div>
        <button
          v-if="download.trashable.length > 1"
          type="button"
          class="vs-btn vs-btn--ghost vs-btn--small"
          :disabled="busy(download.id)"
          data-testid="leftover-trash-all"
          @click="ask(download.trashable)"
        >
          {{
            $t('ledger.leftover.trash_all', { n: download.trashable.length })
          }}
        </button>
      </header>
      <ul class="lg-leftover">
        <li
          v-for="file in download.files"
          :key="`${file.folder}/${file.name}`"
          data-testid="leftover-file"
        >
          <div class="lg-leftover__file">
            <span class="lg-file__name">{{ file.name }}</span>
            <span class="lg-file__meta">{{ about(file) }}</span>
            <span class="lg-file__meta">{{ file.folder }}</span>
            <span v-if="file.held" class="vs-chip vs-chip--warn">
              {{ $t('ledger.leftover.held') }}
            </span>
            <span v-if="file.yours" class="lg-file__meta">
              {{
                $t(
                  file.given_up
                    ? 'ledger.leftover.given_up'
                    : 'ledger.leftover.yours'
                )
              }}
            </span>
          </div>
          <button
            v-if="file.can_trash"
            type="button"
            class="vs-btn vs-btn--ghost vs-btn--small"
            :disabled="busy(download.id)"
            :aria-label="$t('ledger.leftover.trash_named', { name: file.name })"
            data-testid="leftover-trash"
            @click="ask([file])"
          >
            {{ $t('ledger.leftover.trash') }}
          </button>
        </li>
      </ul>
      <LedgerReply :reply="replies[replyKey(download.id)]" />
    </article>
  </section>

  <ab-popup
    v-model:show="confirming"
    :title="
      $t('ledger.leftover.confirm.title', { n: chosen.length }, chosen.length)
    "
    css="lg-popup w-640 max-w-92vw"
  >
    <div class="lg-confirm" data-testid="leftover-confirm">
      <ul class="lg-confirm__list">
        <li v-for="file in chosen" :key="file.file_id!">
          <strong>{{ file.name }}</strong>
          <div v-if="file.held" class="lg-confirm__item--danger">
            {{ $t('ledger.leftover.confirm.held') }}
          </div>
        </li>
      </ul>
      <p class="lg-note">
        {{
          $t('ledger.leftover.confirm.text', {
            size: formatFileSize(tally(chosen).size),
          })
        }}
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
          data-testid="leftover-confirm-send"
          @click="send"
        >
          {{ $t('ledger.leftover.trash') }}
        </button>
      </div>
    </div>
  </ab-popup>
</template>
