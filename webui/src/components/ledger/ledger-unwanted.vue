<script lang="ts" setup>
import type { LedgerPack } from '#/ledger';
import type { LedgerBatch } from '@/hooks/useLedgerBatch';
import { formatLocalTime } from '@/utils/episode-versions';
import { episodeRange } from '@/utils/ledger-pack';

defineProps<{ packs: readonly LedgerPack[]; batch: LedgerBatch }>();

function range(pack: LedgerPack) {
  return episodeRange(pack) ?? [1, pack.episodes.length];
}
</script>

<template>
  <section class="lg-show" data-testid="unwanted-packs">
    <h2 class="lg-show__title">{{ $t('ledger.pack.unwanted.title') }}</h2>
    <article
      v-for="pack in packs"
      :key="pack.torrent_id"
      class="lg-card lg-pack__line"
      :class="{
        'lg-card--picked': batch.packChoice(pack).action === 'pack_redownload',
      }"
      :data-testid="`unwanted-${pack.torrent_id}`"
    >
      <div class="lg-pack__head">
        <h3 class="lg-card__title">
          {{ pack.title }}
          {{
            $t('ledger.pack.range', {
              first: range(pack)[0],
              last: range(pack)[1],
            })
          }}
        </h3>
        <p class="lg-file__meta">
          {{
            [
              pack.group_name,
              pack.codec,
              $t('ledger.pack.unwanted.since', {
                time: formatLocalTime(pack.excluded_at),
              }),
            ]
              .filter(Boolean)
              .join(' · ')
          }}
        </p>
        <p v-if="pack.busy" class="lg-file__meta">
          {{ $t('ledger.pack.busy') }}
        </p>
      </div>
      <button
        v-if="pack.answers.includes('pack_redownload')"
        type="button"
        class="vs-btn lg-pack__pick"
        :class="
          batch.packChoice(pack).action === 'pack_redownload'
            ? 'vs-btn--primary'
            : 'vs-btn--ghost'
        "
        :aria-pressed="batch.packChoice(pack).action === 'pack_redownload'"
        :disabled="batch.sending.value > 0"
        data-testid="pack_redownload"
        @click="batch.pickPack(pack, 'pack_redownload')"
      >
        {{ $t('ledger.pack.again.button') }}
      </button>
    </article>
  </section>
</template>
