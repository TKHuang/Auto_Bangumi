<script lang="ts" setup>
import type { LedgerPack, PackAction } from '#/ledger';
import LedgerPackCard from './ledger-pack-card.vue';
import LedgerReply from './ledger-reply.vue';
import { apiLedger } from '@/api/ledger';
import type { LedgerBatch } from '@/hooks/useLedgerBatch';
import { missing, needsBind, replaceable } from '@/utils/ledger-pack';

const props = defineProps<{
  packs: readonly LedgerPack[];
  batch: LedgerBatch;
  /** Each under its show's title bar, as the New list reads. */
  byShow?: boolean;
  /** Several stopped packs read as one line each. */
  compact?: boolean;
}>();

const store = useLedgerStore();
const { replies } = storeToRefs(store);

const locked = computed(() => props.batch.sending.value > 0);

function compactFor(pack: LedgerPack) {
  return props.compact === true && missing(pack).length === 0;
}

function pick(pack: LedgerPack, action: PackAction) {
  props.batch.pickPack(pack, action);
  if (props.batch.packChoice(pack).action !== 'pack_replace') return;
  // The confirm lists each file a replace binds: read the folders not yet read.
  const unread = replaceable(pack)
    .filter((e) => needsBind(e) && e.bind_skip === 'not_audited')
    .map((e) => e.slot_id!);
  if (unread.length > 0) props.batch.audit(unread);
}

function recheck(pack: LedgerPack) {
  store.act(`pack:${pack.torrent_id}`, async () => {
    const reply = await apiLedger.answer([
      { kind: 'attempt', id: pack.attempt_id, action: 'recheck' },
    ]);
    return reply.results[0];
  });
}
</script>

<template>
  <component
    :is="byShow ? 'section' : 'div'"
    v-for="pack in packs"
    :key="pack.torrent_id"
    class="lg-show"
  >
    <h2 v-if="byShow" class="lg-show__title">
      {{ pack.title }}
      <span>{{ $t('ledger.season', { season: pack.season }) }}</span>
    </h2>
    <LedgerPackCard
      :pack="pack"
      :choice="batch.packChoice(pack)"
      :locked="locked"
      :hide-show="byShow"
      :compact="compactFor(pack)"
      @pick="(action) => pick(pack, action)"
      @tick="(slot) => batch.tickPack(pack, slot)"
      @trash="(trash) => batch.trashPack(pack, trash)"
      @recheck="recheck(pack)"
    />
    <LedgerReply :reply="replies[`pack:${pack.torrent_id}`]" />
  </component>
</template>
