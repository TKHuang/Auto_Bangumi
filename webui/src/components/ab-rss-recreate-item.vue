<script lang="ts" setup>
import type { BangumiRule } from '#/bangumi';
import type { PendingTorrentPreview } from '@/api/rss';

type PreviewTorrent = Pick<PendingTorrentPreview, 'name' | 'url' | 'filter'>;

const props = defineProps<{
  layout: 'full' | 'card';
  index: number;
  expanded: boolean;
  torrents: PreviewTorrent[];
  loading: boolean;
  failed?: boolean;
  needsReview: boolean;
  readonlyOfficialTitle: boolean;
}>();

const emit = defineEmits<{
  'toggle-expand': [];
  'toggle-torrent': [torrent: PreviewTorrent];
  retry: [];
}>();

const rule = defineModel<BangumiRule>('rule', { required: true });

const layouts = {
  full: {
    row: 'gap-x-12',
    rule: 'w-360 space-y-12',
    preview: 'w-500',
    maxHeight: 400,
    rowSize: 12,
  },
  card: {
    row: 'gap-x-16',
    rule: 'w-320 shrink-0',
    preview: 'flex-1 overflow-hidden min-w-0',
    maxHeight: 300,
    rowSize: 11,
  },
} as const;

const styles = computed(() => layouts[props.layout]);
const isCard = computed(() => props.layout === 'card');
const keepCount = computed(
  () => props.torrents.filter((t) => !t.filter).length
);
</script>

<template>
  <div :class="isCard ? ['bangumi-card', { expanded }] : undefined">
    <div
      v-if="isCard"
      flex="~ items-center justify-between gap-x-16"
      mb-12
      pb-12
      border-b="1 solid gray-100 dark:gray-700"
      cursor-pointer
      @click="emit('toggle-expand')"
    >
      <div flex="~ items-center gap-x-12">
        <div class="expand-icon" :class="{ rotated: expanded }">
          <svg
            xmlns="http://www.w3.org/2000/svg"
            viewBox="0 0 24 24"
            fill="none"
            stroke="currentColor"
            stroke-width="2"
            stroke-linecap="round"
            stroke-linejoin="round"
            class="w-16 h-16"
          >
            <polyline points="9 18 15 12 9 6"></polyline>
          </svg>
        </div>
        <div flex="~ items-center gap-x-8" min-w-0>
          <div text="14 gray-700 dark:gray-300" font-medium truncate>
            {{ rule.official_title || `${$t('rss.bangumi')} #${index + 1}` }}
          </div>
          <span
            v-if="needsReview"
            text="11 amber-700 dark:amber-300"
            bg="amber-100 dark:amber-900/30"
            px-6
            py-2
            rounded-4
            shrink-0
          >
            {{ $t('rss.needs_review_badge') }}
          </span>
        </div>
      </div>
      <div text="12 gray-500">
        {{ keepCount }}
        {{ $t('rss.torrents_will_download') }}
      </div>
    </div>

    <div v-show="!isCard || expanded" :class="{ 'bangumi-content': isCard }">
      <div flex :class="styles.row">
        <div :class="styles.rule">
          <ab-rule
            v-model:rule="rule"
            :readonly-official-title="readonlyOfficialTitle"
          ></ab-rule>
          <slot />
        </div>

        <div flex="~ col" :class="styles.preview">
          <div text="14 gray-500" mb-8 flex="~ justify-between items-center">
            <span>{{ $t('rss.torrent_list') }}</span>
            <span v-if="loading" animate-spin>
              <div i-carbon-renew></div>
            </span>
            <ab-button
              v-if="loading || failed"
              size="small"
              @click="emit('retry')"
            >
              {{ $t('rss.preview_retry') }}
            </ab-button>
          </div>

          <div v-if="failed" text="12 amber-600 dark:amber-400" mb-8>
            {{ $t('rss.preview_failed') }}
          </div>

          <ab-torrent-preview
            :torrents="torrents"
            :loading="loading"
            :max-height="styles.maxHeight"
            :row-size="styles.rowSize"
            @toggle="(torrent) => emit('toggle-torrent', torrent)"
          />
        </div>
      </div>
    </div>
  </div>
</template>

<style scoped>
.bangumi-card {
  border: 2px solid rgb(229, 231, 235);
  padding: 16px 20px;
  box-shadow:
    0 1px 3px 0 rgba(0, 0, 0, 0.1),
    0 1px 2px 0 rgba(0, 0, 0, 0.06);
}

.dark .bangumi-card {
  border-color: rgb(55, 65, 81);
  box-shadow:
    0 1px 3px 0 rgba(0, 0, 0, 0.3),
    0 1px 2px 0 rgba(0, 0, 0, 0.2);
}

.bangumi-card.expanded {
  border-color: rgb(59, 130, 246);
  box-shadow:
    0 0 0 3px rgba(59, 130, 246, 0.12),
    0 4px 6px -1px rgba(0, 0, 0, 0.1);
}

.dark .bangumi-card.expanded {
  box-shadow:
    0 0 0 3px rgba(59, 130, 246, 0.2),
    0 4px 6px -1px rgba(0, 0, 0, 0.3);
}

.bangumi-card:hover {
  border-color: rgb(156, 163, 175);
}

.dark .bangumi-card:hover {
  border-color: rgb(107, 114, 128);
}

.bangumi-card.expanded:hover {
  border-color: rgb(59, 130, 246);
}

.bangumi-content {
  padding-top: 12px;
  animation: slideDown 0.2s ease-out;
}

@keyframes slideDown {
  from {
    opacity: 0;
    transform: translateY(-8px);
  }
  to {
    opacity: 1;
    transform: translateY(0);
  }
}

.expand-icon {
  transition: transform 0.2s ease;
  color: rgb(107, 114, 128);
}

.expand-icon.rotated {
  transform: rotate(90deg);
}
</style>
