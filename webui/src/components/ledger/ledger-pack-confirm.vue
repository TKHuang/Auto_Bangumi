<script lang="ts" setup>
import { formatFileSize } from '@/utils/episode-versions';
import {
  canReplace,
  episodeList,
  missing,
  needsBind,
  pickedEpisodes,
  skipKey,
  unused,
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
const left = computed(() => unused(pack.value, chosen.value));

const drop = computed(() => {
  const gaps = missing(pack.value);
  const { files, size } = pack.value.inbox;
  const lines = [
    gaps.length > 0
      ? t('ledger.pack.confirm.drop_gap', { gaps: episodeList(gaps, t) })
      : t('ledger.pack.confirm.drop', { n: pack.value.episodes.length }),
  ];
  if (files > 0) {
    lines.push(
      props.line.item.trash
        ? t('ledger.pack.confirm.trash', {
            n: files,
            size: formatFileSize(size),
          })
        : t('ledger.pack.confirm.stay', { n: files })
    );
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
      <div v-if="left.files > 0">
        <dt>{{ $t('ledger.pack.confirm.rest') }}</dt>
        <dd>
          {{
            $t(
              `ledger.pack.confirm.${line.item.trash ? 'rest_trash' : 'rest_stay'}`,
              { n: left.files, size: formatFileSize(left.size) }
            )
          }}
        </dd>
      </div>
    </dl>
  </div>
</template>
