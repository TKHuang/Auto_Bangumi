<script lang="ts" setup>
import type { VersionSwapRecord } from '#/episode-version';
import { initConfig } from '#/config';
import { formatLocalTime } from '@/utils/episode-versions';

definePage({ name: 'VersionCenter' });

const { t } = useMyI18n();
const store = useVersionCenterStore();
const { conflicts, swaps, loading, loadFailed } = storeToRefs(store);
const configStore = useConfigStore();
const { config } = storeToRefs(configStore);

const replacedAction = computed(
  () => config.value.bangumi_manage.replaced_file_action ?? 'trash'
);
const deletedCount = computed(
  () =>
    swaps.value.filter(
      (swap) => swap.retired_action === 'delete' && swap.retired_file_id
    ).length
);

const panel = reactive<{
  show: boolean;
  bangumiId: number;
  title: string;
  focusSlotId: number | null;
  switchToMemberId: number | null;
}>({
  show: false,
  bangumiId: 0,
  title: '',
  focusSlotId: null,
  switchToMemberId: null,
});

function load() {
  if (toRaw(config.value) === initConfig) {
    configStore.getConfig().catch(() => undefined);
  }
  store.refresh();
}

onActivated(load);

watch(
  () => panel.show,
  (visible, wasVisible) => {
    if (wasVisible && !visible) store.refresh();
  }
);

function openEpisode(swap: VersionSwapRecord, switchBack: boolean) {
  if (swap.bangumi_id === null) return;
  panel.bangumiId = swap.bangumi_id;
  panel.title = swap.bangumi_title;
  panel.focusSlotId = swap.slot_id;
  panel.switchToMemberId = switchBack ? swap.from_member_id : null;
  panel.show = true;
}

function canSwitchBack(swap: VersionSwapRecord) {
  return (
    swap.step === 'done' &&
    swap.from_member_id !== null &&
    (swap.trigger === 'auto_upgrade' || swap.trigger === 'follow_latest')
  );
}

function ruleText(swap: VersionSwapRecord) {
  return t(`versions.rule.${swap.rule}`, { label: swap.to_label ?? '' });
}

function outcomeText(swap: VersionSwapRecord) {
  if (swap.step === 'failed') {
    return t(`versions.failed.${swap.error_code ?? 'unknown'}`, {
      id: swap.retired_file_id ?? '—',
    });
  }
  if (swap.retired_action && swap.retired_file_id) {
    return t(`versions.retired.${swap.retired_action}`);
  }
  return '';
}

function stepTone(swap: VersionSwapRecord) {
  if (swap.step === 'done') return 'auto';
  if (swap.step === 'failed') return 'warn';
  if (swap.step === 'cancelled') return 'muted';
  return 'swapping';
}
</script>

<template>
  <div class="vc-page" data-testid="version-center">
    <div class="vc-stats">
      <div class="vc-stat">
        <div class="vc-stat__num vc-stat__num--warn">
          {{ conflicts.length }}
        </div>
        <div class="vc-stat__label">
          {{ $t('versions.center.stat_conflicts') }}
        </div>
      </div>
      <div class="vc-stat">
        <div class="vc-stat__num">{{ swaps.length }}</div>
        <div class="vc-stat__label">{{ $t('versions.center.stat_swaps') }}</div>
      </div>
      <div class="vc-stat">
        <div class="vc-stat__num vc-stat__num--ok">{{ deletedCount }}</div>
        <div class="vc-stat__label">
          {{ $t('versions.center.stat_deleted') }}
          <span v-if="deletedCount === 0">
            {{ $t('versions.center.stat_deleted_hint') }}
          </span>
        </div>
      </div>
      <button
        type="button"
        class="vs-btn vs-btn--ghost vc-refresh"
        :disabled="loading"
        @click="load"
      >
        {{ $t('versions.center.refresh') }}
      </button>
    </div>

    <div v-if="loadFailed" class="vc-error">
      {{ $t('versions.center.load_failed') }}
    </div>

    <section class="vc-section">
      <header class="vc-section__head">
        <span>⚠️ {{ $t('versions.center.conflicts_title') }}</span>
        <span class="vc-section__note">
          {{ $t('versions.center.conflicts_note') }}
        </span>
      </header>
      <div class="vc-section__body">
        <div
          v-if="conflicts.length === 0"
          class="vc-empty"
          data-testid="conflicts-empty"
        >
          {{ $t('versions.center.conflicts_empty') }}
        </div>
        <ab-version-conflict
          v-for="conflict in conflicts"
          :key="`${conflict.slot_id}-${conflict.reason}`"
          :conflict="conflict"
          :replaced-action="replacedAction"
          @resolved="store.refresh()"
        />
      </div>
    </section>

    <section class="vc-section">
      <header class="vc-section__head">
        <span>✨ {{ $t('versions.center.swaps_title') }}</span>
      </header>
      <div class="vc-section__body vc-section__body--list">
        <div v-if="swaps.length === 0" class="vc-empty">
          {{ $t('versions.center.swaps_empty') }}
        </div>
        <div
          v-for="swap in swaps"
          :key="swap.swap_id"
          class="vc-swap"
          :data-testid="`swap-${swap.swap_id}`"
        >
          <div class="vc-swap__time">
            {{ formatLocalTime(swap.finished_at ?? swap.created_at) }}
          </div>
          <div class="vc-swap__main">
            <div class="vc-swap__line">
              <span class="vs-chip vs-chip--pinned">
                {{ $t(`versions.trigger.${swap.trigger}`) }}
              </span>
              <strong>{{ swap.bangumi_title }}</strong>
              <span>{{ swap.episode_label }}</span>
              <span class="vc-swap__labels">
                {{ swap.from_label ?? $t('versions.center.empty_label') }}
                →
                <strong>{{ swap.to_label }}</strong>
              </span>
              <span
                v-if="swap.step !== 'done'"
                class="vs-chip"
                :class="`vs-chip--${stepTone(swap)}`"
              >
                {{ $t(`versions.step.${swap.step}`) }}
              </span>
            </div>
            <div class="vc-swap__sub">
              {{ ruleText(swap) }}
              <template v-if="outcomeText(swap)">
                · {{ outcomeText(swap) }}
              </template>
            </div>
          </div>
          <div class="vc-swap__actions">
            <button
              v-if="canSwitchBack(swap)"
              type="button"
              class="vs-btn vs-btn--primary vs-btn--small"
              data-testid="swap-switch-back"
              @click="openEpisode(swap, true)"
            >
              {{ $t('versions.center.switch_back') }}
            </button>
            <button
              v-if="swap.bangumi_id !== null"
              type="button"
              class="vs-btn vs-btn--ghost vs-btn--small"
              data-testid="swap-view"
              @click="openEpisode(swap, false)"
            >
              {{ $t('versions.center.view_episode') }}
            </button>
          </div>
        </div>
      </div>
    </section>

    <ab-episode-versions
      v-model:show="panel.show"
      :bangumi-id="panel.bangumiId"
      :title="panel.title"
      :focus-slot-id="panel.focusSlotId"
      :switch-to-member-id="panel.switchToMemberId"
    />
  </div>
</template>

<style lang="scss" scoped>
.vc-page {
  display: flex;
  flex-direction: column;
  gap: 16px;
  padding: 12px 4px 24px 0;
  overflow-y: auto;
  height: 100%;
}

.vc-stats {
  display: grid;
  grid-template-columns: repeat(3, minmax(0, 1fr)) auto;
  gap: 12px;
  align-items: stretch;

  @include forMobile {
    grid-template-columns: repeat(2, minmax(0, 1fr));
  }
}

.vc-stat {
  padding: 14px 16px;
  border-radius: 10px;
  background: #fff;
}

.vc-stat__num {
  font-size: 24px;
  font-weight: 800;
  color: #4e3c94;
}

.vc-stat__num--warn {
  color: #943c61;
}

.vc-stat__num--ok {
  color: #104931;
}

.vc-stat__label {
  font-size: 12px;
  color: #5b5670;
}

.vc-refresh {
  align-self: center;
}

.vc-error {
  padding: 10px 12px;
  border-radius: 8px;
  background: #fff4db;
  border: 1px solid #f5c451;
  color: #a76e18;
  font-size: 13px;
}

.vc-section {
  border-radius: 10px;
  overflow: hidden;
  background: #fff;
}

.vc-section__head {
  display: flex;
  justify-content: space-between;
  align-items: center;
  gap: 12px;
  padding: 12px 20px;
  color: #fff;
  font-size: 16px;
  font-weight: 700;
  background: linear-gradient(90.5deg, #492897 1.53%, #783674 96.48%);
}

.vc-section__note {
  font-size: 12px;
  font-weight: 500;
  opacity: 0.9;
}

.vc-section__body {
  display: flex;
  flex-direction: column;
  gap: 12px;
  padding: 16px 20px;
}

.vc-section__body--list {
  gap: 0;
}

.vc-empty {
  padding: 20px;
  text-align: center;
  color: #8a879a;
  font-size: 13px;
}

.vc-swap {
  display: grid;
  grid-template-columns: 110px minmax(0, 1fr) auto;
  align-items: center;
  gap: 12px;
  padding: 12px 0;
  border-bottom: 1px solid #f0eff5;
  font-size: 13px;

  &:last-child {
    border-bottom: none;
  }
}

.vc-swap__time {
  color: #5b5670;
  font-size: 12px;
}

.vc-swap__line {
  display: flex;
  flex-wrap: wrap;
  align-items: center;
  gap: 6px;
}

.vc-swap__labels {
  margin-left: 6px;
}

.vc-swap__sub {
  margin-top: 2px;
  font-size: 12px;
  color: #8a879a;
}

.vc-swap__actions {
  display: flex;
  gap: 8px;
}
</style>
