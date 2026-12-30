<script lang="ts" setup>
import { formatFileSize } from '@/utils/episode-versions';
import {
  canReplace,
  doubts,
  episodeList,
  fillableLater,
  needsBind,
  pickedEpisodes,
  skipKey,
  standingAt,
  tally,
} from '@/utils/ledger-pack';
import type { PackLine } from '@/utils/ledger';

const props = defineProps<{ line: PackLine }>();

const { t } = useMyI18n();

const pack = computed(() => props.line.pack);
const chosen = computed(() => props.line.item.episodes.map((e) => e.slot_id));
const picked = computed(() => pickedEpisodes(pack.value, chosen.value));
const swapped = computed(() => picked.value.filter(canReplace));
/** Videos bound in this same answer. */
const binding = computed(() => swapped.value.filter(needsBind));
const skipped = computed(() => picked.value.filter((e) => !canReplace(e)));
const replacedOld = computed(() => swapped.value.filter((e) => e.current));
/** What is sent for the trash, and what stays in the inbox. */
const trashed = computed(() =>
  tally(pack.value.inbox.filter((f) => props.line.item.files?.includes(f.id)))
);
const stays = computed(() => {
  const taken = new Set(
    props.line.item.action === 'pack_replace'
      ? swapped.value.map((e) => e.slot_id)
      : []
  );
  return tally([
    ...pack.value.held,
    ...pack.value.inbox.filter(
      (f) =>
        !props.line.item.files?.includes(f.id) &&
        !(f.goes && taken.has(f.slot_id))
    ),
  ]);
});

/** Old videos not found: the pack's file of each stays for the shelf. */
const later = computed(() => fillableLater(pack.value));

const drop = computed(() => {
  const gaps = standingAt(pack.value, 'none');
  const doubted = doubts(pack.value, t);
  let first = t('ledger.pack.confirm.drop', { n: pack.value.episodes.length });
  if (gaps.length > 0) {
    first = t('ledger.pack.confirm.drop_gap', { gaps: episodeList(gaps, t) });
  } else if (doubted.length > 0) {
    first = t('ledger.pack.confirm.drop_plain');
  }
  const lines = [first, ...doubted];
  if (trashed.value.files > 0) {
    lines.push(
      t('ledger.pack.confirm.trash', {
        n: trashed.value.files,
        size: formatFileSize(trashed.value.size),
      })
    );
  }
  if (stays.value.files > 0) {
    lines.push(t('ledger.pack.confirm.stay', { n: stays.value.files }));
  }
  return lines;
});
</script>

<template>
  <div v-if="line.item.action === 'pack_drop'">
    <div v-for="said in drop" :key="said">{{ said }}</div>
  </div>
  <div v-else-if="line.item.action === 'pack_redownload'">
    {{
      $t('ledger.pack.confirm.again', {
        files: pack.promised,
        size: formatFileSize(pack.size),
      })
    }}
    <template v-if="pack.status === 'unwanted'">
      {{ $t('ledger.pack.confirm.again_wanted') }}
    </template>
  </div>
  <div v-else class="lg-pack__confirm" data-testid="confirm-pack-table">
    <table class="lg-pack__table">
      <thead>
        <tr>
          <th>{{ $t('ledger.pack.column.episode') }}</th>
          <th>{{ $t('ledger.pack.confirm.now') }}</th>
          <th>{{ $t('ledger.pack.confirm.next') }}</th>
        </tr>
      </thead>
      <tbody>
        <tr v-for="episode in swapped" :key="episode.key">
          <td class="lg-pack__episode">{{ episode.label }}</td>
          <td>
            <span v-if="!episode.current" class="vs-chip vs-chip--warn">
              {{ $t('ledger.pack.no_episode') }}
            </span>
            <template v-else>
              <span class="lg-file__name">
                {{ episode.bind?.name ?? episode.current.name }}
              </span>
              <small>
                {{ formatFileSize(episode.bind?.size ?? episode.current.size) }}
              </small>
            </template>
          </td>
          <td>
            {{ episode.pack.codec ?? $t('ledger.pack.pack_version') }}
            <small>{{ formatFileSize(episode.pack.size) }}</small>
          </td>
        </tr>
      </tbody>
    </table>
    <dl class="lg-facts">
      <div v-if="replacedOld.length > 0">
        <dt>{{ $t('ledger.pack.confirm.old_where') }}</dt>
        <dd>
          {{ $t('ledger.pack.confirm.old_text', { n: replacedOld.length }) }}
        </dd>
      </div>
      <div v-if="replacedOld.length > 0">
        <dt>{{ $t('ledger.pack.confirm.back') }}</dt>
        <dd>{{ $t('ledger.pack.confirm.back_text') }}</dd>
      </div>
      <div v-if="binding.length > 0" data-testid="confirm-bind">
        <dt>{{ episodeList(binding, t) }}</dt>
        <dd>{{ $t('ledger.pack.confirm.bind_text') }}</dd>
      </div>
      <div
        v-for="episode in skipped"
        :key="episode.key"
        data-testid="confirm-skip"
      >
        <dt>{{ episode.label }}</dt>
        <dd>
          {{
            $t('ledger.pack.confirm.skip_text', {
              reason: $t(`ledger.pack.skip.${skipKey(episode.bind_skip)}`),
            })
          }}
        </dd>
      </div>
      <div v-if="later.length > 0" data-testid="confirm-lost">
        <dt>{{ episodeList(later, t) }}</dt>
        <dd>
          {{ $t('ledger.pack.say.lost', { episodes: episodeList(later, t) })
          }}{{
            $t('ledger.pack.say.lost_kept', { episodes: episodeList(later, t) })
          }}
        </dd>
      </div>
      <div v-if="trashed.files > 0" data-testid="confirm-trashed">
        <dt>{{ $t('ledger.pack.confirm.rest') }}</dt>
        <dd>
          {{
            $t('ledger.pack.confirm.rest_trash', {
              n: trashed.files,
              size: formatFileSize(trashed.size),
            })
          }}
        </dd>
      </div>
      <div v-if="stays.files > 0" data-testid="confirm-stays">
        <dt>{{ $t('ledger.pack.confirm.left') }}</dt>
        <dd>
          {{
            $t('ledger.pack.confirm.rest_stay', {
              n: stays.files,
              size: formatFileSize(stays.size),
            })
          }}
        </dd>
      </div>
    </dl>
  </div>
</template>
