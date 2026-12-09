<script lang="ts" setup>
import type { LedgerMember } from '#/ledger';
import { memberFileName } from '@/utils/ledger';
import { formatFileSize, formatLocalTime } from '@/utils/episode-versions';

const props = defineProps<{ member: LedgerMember }>();

const { t } = useMyI18n();

const edition = computed(() => {
  const kind = props.member.edition_kind;
  if (!kind) return null;
  if (kind === 'other') return props.member.edition_label;
  return t(`ledger.edition.${kind}`);
});
const size = computed(() => props.member.file?.size ?? props.member.file_size);
</script>

<template>
  <div class="lg-file">
    <div class="lg-file__tags">
      <span
        v-if="member.torrent_id === null"
        class="vs-chip vs-chip--pinned"
        data-testid="kept-file"
        >{{ t('ledger.kept_file') }}</span
      >
      <span v-else-if="member.group_name" class="vs-chip vs-chip--pinned">{{
        member.group_name
      }}</span>
      <span v-if="edition" class="vs-chip vs-chip--swapping">{{
        edition
      }}</span>
      <span v-if="member.release_version > 1" class="vs-chip vs-chip--auto">
        v{{ member.release_version }}
      </span>
      <span class="lg-file__meta">
        <template v-if="size !== null">{{ formatFileSize(size) }}</template>
        <template v-if="member.first_seen_at">
          · {{ formatLocalTime(member.first_seen_at) }}
        </template>
      </span>
    </div>
    <div class="lg-file__name">{{ memberFileName(member) }}</div>
  </div>
</template>
