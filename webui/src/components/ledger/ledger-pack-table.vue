<script lang="ts" setup>
import type { LedgerPack, PackEpisode } from '#/ledger';
import { formatFileSize } from '@/utils/episode-versions';
import { replaceable, standing } from '@/utils/ledger-pack';

const props = defineProps<{
  pack: LedgerPack;
  chosen: readonly number[];
  locked: boolean;
  /** Folded away: the card's answers come first. */
  collapsed?: boolean;
}>();

const emit = defineEmits<{ (e: 'tick', slotId: number): void }>();

const open = computed(
  () => new Set(replaceable(props.pack).map((e) => e.slot_id))
);
/** Ticking picks episodes of a waiting pack. */
const picking = computed(() => props.pack.status === 'waiting');
const stopped = computed(
  () => props.pack.status === 'incomplete' || props.pack.status === 'mismatched'
);
/** Long packs read as two columns on a wide screen. */
const halves = computed(() => {
  const all = props.pack.episodes;
  if (all.length <= 6) return [all];
  const middle = Math.ceil(all.length / 2);
  return [all.slice(0, middle), all.slice(middle)];
});

function arrival(episode: PackEpisode) {
  if (!stopped.value && episode.state !== 'none') {
    return ['waiting', 'kept'].includes(episode.state)
      ? { key: 'arrived', tone: 'auto' }
      : { key: episode.state, tone: 'muted' };
  }
  return episode.received
    ? { key: 'arrived', tone: 'auto' }
    : { key: 'missing', tone: 'muted' };
}
</script>

<template>
  <component
    :is="collapsed ? 'details' : 'div'"
    :class="{ 'lg-details': collapsed }"
    data-testid="pack-table"
  >
    <summary v-if="collapsed">{{ $t('ledger.pack.compare') }}</summary>
    <div class="lg-pack__halves">
      <table v-for="(half, i) in halves" :key="i" class="lg-pack__table">
        <!-- Fixed widths keep the columns of stacked halves aligned. -->
        <colgroup>
          <col v-if="picking" class="lg-pack__tick" />
          <col class="lg-pack__episode-col" />
          <col />
          <col />
          <col class="lg-pack__state" />
        </colgroup>
        <thead>
          <tr>
            <th v-if="picking" class="lg-pack__tick" />
            <th>{{ $t('ledger.pack.column.episode') }}</th>
            <th>{{ $t('ledger.pack.column.current') }}</th>
            <th>{{ $t('ledger.pack.column.pack') }}</th>
            <th class="lg-pack__state">
              {{ $t('ledger.pack.column.file') }}
            </th>
          </tr>
        </thead>
        <tbody>
          <tr
            v-for="episode in half"
            :key="episode.key"
            :class="{
              'lg-pack__gap': ['none', 'lost'].includes(standing(episode)),
              'lg-pack__sel':
                episode.slot_id !== null && chosen.includes(episode.slot_id),
            }"
            :data-testid="`pack-episode-${episode.key}`"
          >
            <td v-if="picking" class="lg-pack__tick">
              <input
                v-if="episode.slot_id !== null && open.has(episode.slot_id)"
                type="checkbox"
                :checked="chosen.includes(episode.slot_id)"
                :disabled="locked"
                :aria-label="$t('ledger.pack.tick', { episode: episode.label })"
                :data-testid="`pack-tick-${episode.key}`"
                @change="emit('tick', episode.slot_id)"
              />
            </td>
            <td class="lg-pack__episode">{{ episode.label }}</td>
            <td>
              <span v-if="!episode.current" class="vs-chip vs-chip--warn">
                {{ $t('ledger.pack.no_episode') }}
              </span>
              <span
                v-else-if="standing(episode) === 'lost'"
                class="vs-chip vs-chip--warn"
              >
                {{ $t('ledger.pack.not_found') }}
              </span>
              <template v-else>
                {{
                  episode.current.from_pack
                    ? $t('ledger.pack.from_pack')
                    : (episode.current.codec ?? $t('ledger.pack.existing'))
                }}
                <small v-if="episode.current.size">
                  {{ formatFileSize(episode.current.size) }}
                </small>
              </template>
            </td>
            <td>
              {{ episode.pack.codec ?? $t('ledger.pack.pack_version') }}
              <small v-if="episode.pack.size">
                {{ formatFileSize(episode.pack.size) }}
              </small>
            </td>
            <td class="lg-pack__state">
              <span
                class="vs-chip"
                :class="`vs-chip--${arrival(episode).tone}`"
              >
                {{ $t(`ledger.pack.file.${arrival(episode).key}`) }}
              </span>
            </td>
          </tr>
        </tbody>
      </table>
    </div>
  </component>
</template>
