<script lang="ts" setup>
import type { PendingTorrentPreview } from '@/api/rss';

type PreviewTorrent = Pick<PendingTorrentPreview, 'name' | 'url' | 'filter'>;

const props = defineProps<{
  torrents: PreviewTorrent[];
  loading: boolean;
  maxHeight: 200 | 300 | 400;
  rowSize: 11 | 12;
}>();

const emit = defineEmits<{
  toggle: [torrent: PreviewTorrent];
}>();

const listHeightClass = {
  200: 'max-h-200',
  300: 'max-h-300',
  400: 'max-h-400',
} as const;

const rowTextClass = {
  11: 'text-11',
  12: 'text-12',
} as const;

const keep = computed(() => props.torrents.filter((t) => !t.filter));
const exclude = computed(() => props.torrents.filter((t) => t.filter));
</script>

<template>
  <div flex="~ gap-x-8" flex-1 overflow-hidden>
    <div flex="~ col" flex-1 overflow-hidden>
      <div text="12 gray-400" mb-4 px-4>
        {{ $t('rss.keep') }} ({{ keep.length }})
      </div>
      <div
        flex-1
        overflow-y-auto
        rounded-8
        bg="green-50 dark:green-900/20"
        p-8
        space-y-4
        :class="listHeightClass[maxHeight]"
      >
        <div
          v-for="torrent in keep"
          :key="torrent.url"
          text="green-700 dark:green-300"
          :class="rowTextClass[rowSize]"
          p-4
          rounded-4
          cursor-pointer
          hover:bg="green-100 dark:green-800/30"
          transition-colors
          @click="emit('toggle', torrent)"
        >
          {{ torrent.name }}
        </div>
        <div
          v-if="keep.length === 0 && !loading"
          text="12 gray-400 center"
          py-20
        >
          {{ $t('rss.no_torrents') }}
        </div>
      </div>
    </div>

    <div flex="~ col" flex-1 overflow-hidden>
      <div text="12 gray-400" mb-4 px-4>
        {{ $t('rss.exclude') }} ({{ exclude.length }})
      </div>
      <div
        flex-1
        overflow-y-auto
        rounded-8
        bg="red-50 dark:red-900/20"
        p-8
        space-y-4
        :class="listHeightClass[maxHeight]"
      >
        <div
          v-for="torrent in exclude"
          :key="torrent.url"
          text="red-700 dark:red-300"
          :class="rowTextClass[rowSize]"
          p-4
          rounded-4
          class="opacity-60 line-through"
          cursor-pointer
          hover:bg="red-100 dark:red-800/30"
          hover:opacity-80
          transition-colors
          @click="emit('toggle', torrent)"
        >
          {{ torrent.name }}
        </div>
        <div
          v-if="exclude.length === 0 && !loading"
          text="12 gray-400 center"
          py-20
        >
          {{ $t('rss.no_torrents') }}
        </div>
      </div>
    </div>
  </div>
</template>
