<script lang="ts" setup>
import { Down, Right } from '@icon-park/vue-next';
import type { EpisodeSlot } from '#/episode-version';
import { initConfig } from '#/config';
import LedgerCardPanel from '@/components/ledger/ledger-card-panel.vue';
import { isSlotSwapping } from '@/utils/episode-versions';

const props = withDefaults(
  defineProps<{
    bangumiId: number;
    title: string;
    season?: number | null;
    groupName?: string | null;
    customPath?: boolean;
    focusSlotId?: number | null;
    switchToMemberId?: number | null;
  }>(),
  {
    season: null,
    groupName: null,
    customPath: false,
    focusSlotId: null,
    switchToMemberId: null,
  }
);

const show = defineModel<boolean>('show', { default: false });

const { t } = useMyI18n();
const configStore = useConfigStore();
const { config } = storeToRefs(configStore);
const ledger = useLedgerStore();
const router = useRouter();
const isLedger = computed(() => ledger.mode === 'ledger');

const slots = ref<EpisodeSlot[]>([]);
const loading = ref(false);
const loadFailed = ref(false);
const expanded = ref<Set<number>>(new Set());

const replacedAction = computed(
  () => config.value.bangumi_manage.replaced_file_action ?? 'trash'
);
const pinnedCount = computed(
  () => slots.value.filter((s) => s.pinned_member_id !== null).length
);
const attentionCount = computed(
  () => slots.value.filter((s) => s.needs_attention).length
);

async function load() {
  if (props.customPath) return;
  loading.value = true;
  try {
    slots.value = await apiEpisodeVersions.listEpisodes(props.bangumiId);
    loadFailed.value = false;
  } catch {
    loadFailed.value = true;
  } finally {
    loading.value = false;
  }
}

async function open() {
  // With PikPak the file ledger owns the versions: its panel reads for itself.
  if (ledger.mode === null) await ledger.refreshBadge();
  if (isLedger.value) return;
  expanded.value =
    props.focusSlotId === null ? new Set() : new Set([props.focusSlotId]);
  if (toRaw(config.value) === initConfig) {
    configStore.getConfig().catch(() => undefined);
  }
  await load();
  if (props.focusSlotId !== null) {
    await nextTick();
    document
      .querySelector(`[data-slot-row="${props.focusSlotId}"]`)
      ?.scrollIntoView({ block: 'center' });
  }
}

watch(
  () => [show.value, props.bangumiId, props.focusSlotId] as const,
  ([visible]) => {
    if (visible) open();
  },
  { immediate: true }
);

function toggle(slotId: number) {
  const next = new Set(expanded.value);
  if (next.has(slotId)) next.delete(slotId);
  else next.add(slotId);
  expanded.value = next;
}

function replaceSlot(updated: EpisodeSlot) {
  slots.value = slots.value.map((s) =>
    s.slot_id === updated.slot_id ? updated : s
  );
}

function stateChip(slot: EpisodeSlot): { tone: string; text: string } {
  const label = slot.active?.label ?? '';
  switch (slot.state) {
    case 'empty':
      return { tone: 'muted', text: t('versions.state.empty') };
    case 'auto':
      return { tone: 'auto', text: t('versions.state.auto', { label }) };
    case 'auto_swapping':
      return { tone: 'swapping', text: t('versions.state.auto_swapping') };
    case 'pinned':
      return { tone: 'pinned', text: t('versions.state.pinned', { label }) };
    case 'pinned_swapping':
      return { tone: 'swapping', text: t('versions.state.pinned_swapping') };
    case 'pinned_unfinished':
      return {
        tone: 'unfinished',
        text: t('versions.state.pinned_unfinished'),
      };
    default: {
      const _exhaustive: never = slot.state;
      return _exhaustive;
    }
  }
}

function historyText(slot: EpisodeSlot) {
  const parts = [t('versions.history', { count: slot.version_count })];
  if (slot.replaced_count > 0) {
    parts.push(t('versions.history_replaced', { count: slot.replaced_count }));
  }
  if (slot.held_count > 0) {
    parts.push(t('versions.history_held', { count: slot.held_count }));
  }
  return parts.join(' · ');
}

function autoSwitchFor(slotId: number) {
  return slotId === props.focusSlotId ? props.switchToMemberId : null;
}

function openAttention() {
  show.value = false;
  router.push({ path: '/version-center', query: { tab: 'attention' } });
}
</script>

<template>
  <ab-popup
    v-model:show="show"
    :title="$t('versions.panel_title', { title })"
    :css="isLedger ? 'lg-popup w-960 max-w-94vw' : 'w-960 max-w-94vw'"
  >
    <LedgerCardPanel
      v-if="isLedger"
      :bangumi-id="bangumiId"
      @attention="openAttention"
    />
    <div v-else class="vs-panel" data-testid="episode-versions">
      <div class="vs-panel__head">
        <div class="vs-panel__title">{{ title }}</div>
        <div class="vs-panel__chips">
          <span v-if="season !== null" class="vs-chip vs-chip--pinned">
            {{ $t('versions.season', { season }) }}
          </span>
          <span v-if="groupName" class="vs-chip vs-chip--pinned">
            {{ groupName }}
          </span>
        </div>
        <div v-if="!customPath && slots.length > 0" class="vs-panel__summary">
          {{
            $t('versions.summary', {
              episodes: slots.length,
              pinned: pinnedCount,
              attention: attentionCount,
            })
          }}
        </div>
      </div>

      <div
        v-if="customPath"
        class="vs-panel__empty vs-panel__empty--custom"
        data-testid="custom-path-notice"
      >
        <div class="vs-panel__empty-title">
          {{ $t('versions.custom_path') }}
        </div>
        <div>{{ $t('versions.custom_path_hint') }}</div>
      </div>

      <div v-else-if="loadFailed" class="vs-panel__empty">
        {{ $t('versions.load_failed') }}
      </div>

      <div v-else-if="loading && slots.length === 0" class="vs-panel__empty">
        …
      </div>

      <div
        v-else-if="slots.length === 0"
        class="vs-panel__empty"
        data-testid="episodes-empty"
      >
        {{ $t('versions.empty') }}
      </div>

      <div v-else class="vs-table" role="table">
        <div class="vs-table__head" role="row">
          <span>{{ $t('versions.col.episode') }}</span>
          <span>{{ $t('versions.col.current') }}</span>
          <span>{{ $t('versions.col.official_name') }}</span>
          <span>{{ $t('versions.col.history') }}</span>
        </div>
        <div
          v-for="slot in slots"
          :key="slot.slot_id"
          class="vs-table__item"
          :data-slot-row="slot.slot_id"
        >
          <button
            type="button"
            class="vs-table__row"
            :class="{ 'vs-table__row--open': expanded.has(slot.slot_id) }"
            :aria-expanded="expanded.has(slot.slot_id)"
            :data-testid="`slot-row-${slot.slot_id}`"
            @click="toggle(slot.slot_id)"
          >
            <span class="vs-table__episode">{{ slot.label }}</span>
            <span class="vs-table__chips">
              <span class="vs-chip" :class="`vs-chip--${stateChip(slot).tone}`">
                {{ stateChip(slot).text }}
              </span>
              <span v-if="slot.needs_attention" class="vs-chip vs-chip--warn">
                {{ $t('versions.badge.attention') }}
              </span>
              <span v-if="slot.auto_paused" class="vs-chip vs-chip--unfinished">
                {{ $t('versions.badge.paused') }}
              </span>
              <span
                v-if="
                  slot.pinned_member_id !== null &&
                  slot.newer_available &&
                  !isSlotSwapping(slot)
                "
                class="vs-chip vs-chip--notify"
              >
                {{ $t('versions.badge.newer') }}
              </span>
            </span>
            <span class="vs-table__name" :title="slot.official_name">
              {{ slot.official_name }}
            </span>
            <span class="vs-table__history">
              {{ historyText(slot) }}
              <Component
                :is="expanded.has(slot.slot_id) ? Down : Right"
                size="14"
              />
            </span>
          </button>
          <ab-episode-slot
            v-if="expanded.has(slot.slot_id)"
            :episode="slot"
            :replaced-action="replacedAction"
            :auto-switch-member-id="autoSwitchFor(slot.slot_id)"
            @update="replaceSlot"
          />
        </div>
      </div>

      <div v-if="!customPath" class="vs-panel__footer">
        {{ $t('versions.footer') }}
      </div>
    </div>
  </ab-popup>
</template>

<style scoped lang="scss">
.vs-panel {
  display: flex;
  flex-direction: column;
  gap: 12px;
  text-align: left;
  max-height: 75vh;
  overflow-y: auto;
}

.vs-panel__head {
  display: flex;
  flex-wrap: wrap;
  align-items: center;
  gap: 8px 12px;
  padding: 12px 14px;
  border-radius: 10px;
  background: #f7f5fc;
  border: 1px solid rgba(78, 60, 148, 0.1);
}

.vs-panel__title {
  font-size: 16px;
  font-weight: 700;
  color: #1f1a33;
}

.vs-panel__chips {
  display: flex;
  gap: 6px;
}

.vs-panel__summary {
  width: 100%;
  font-size: 12px;
  color: #5b5670;
}

.vs-panel__empty {
  padding: 24px 16px;
  border-radius: 10px;
  background: #fafafa;
  border: 1px dashed #d6d3e2;
  color: #5b5670;
  font-size: 13px;
  text-align: center;
  line-height: 1.7;
}

.vs-panel__empty--custom {
  background: #fff4db;
  border-color: #f5c451;
  color: #a76e18;
}

.vs-panel__empty-title {
  font-weight: 700;
  font-size: 14px;
}

.vs-table {
  display: flex;
  flex-direction: column;
}

.vs-table__head,
.vs-table__row {
  display: grid;
  grid-template-columns: 90px minmax(180px, 1.3fr) minmax(160px, 1.6fr) minmax(
      140px,
      1fr
    );
  align-items: center;
  gap: 10px;
  padding: 10px;
}

.vs-table__head {
  font-size: 12px;
  color: #797979;
  border-bottom: 1px solid #ececf3;
}

.vs-table__item {
  border-bottom: 1px solid #f0eff5;
}

.vs-table__row {
  width: 100%;
  text-align: left;
  font-size: 13px;
  background: transparent;
  cursor: pointer;
  transition: background 0.15s ease;

  &:hover {
    background: #f7f5fc;
  }
}

.vs-table__row--open {
  background: #f2eefb;
}

.vs-table__episode {
  font-weight: 700;
}

.vs-table__chips {
  display: flex;
  flex-wrap: wrap;
  gap: 4px;
}

.vs-table__name {
  overflow: hidden;
  text-overflow: ellipsis;
  white-space: nowrap;
  font-family: var(--font-mono, monospace);
  font-size: 12px;
}

.vs-table__history {
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: 6px;
  font-size: 12px;
  color: #5b5670;
}

.vs-panel__footer {
  font-size: 11px;
  color: #8a879a;
}
</style>
