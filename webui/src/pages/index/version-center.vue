<script lang="ts" setup>
import type {
  ResolveResult,
  SlotMember,
  VersionConflict,
  VersionSwapRecord,
} from '#/episode-version';
import LedgerCenter from '@/components/ledger/ledger-center.vue';
import {
  type ConflictDecision,
  DECISION_ORDER,
  conflictKey,
  decisionRemovesFiles,
} from '@/utils/conflict-batch';
import { formatLocalTime, oldFileKey } from '@/utils/episode-versions';
import type { PickedConflict } from '@/store/versionCenter';

definePage({ name: 'Version Center' });

const { t, returnUserLangMsg } = useMyI18n();
const message = useMessage();
const store = useVersionCenterStore();
const {
  conflicts,
  renameConflicts,
  leftFiles,
  conflictCount,
  allClear,
  swaps,
  loading,
  loadFailed,
  decisions,
  runs,
  applying,
  applyProgress,
  renameRuns,
  retrying,
  selected,
} = storeToRefs(store);
// PikPak keeps versions in the file ledger; qBittorrent in version swaps.
const ledger = useLedgerStore();
const { mode, loading: ledgerLoading } = storeToRefs(ledger);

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

const checkingMode = ref(false);

// Coming back to the page reuses a recent read; the Refresh button and
// closing the episode panel (which may have changed a slot) read again.
async function load(force = false) {
  if (mode.value === null) {
    checkingMode.value = true;
    await ledger.refreshBadge();
    checkingMode.value = false;
  }
  if (mode.value !== 'swap') return;
  store.refresh({ force });
}

onActivated(() => {
  // The downloader may have been changed on the config page since.
  if (mode.value !== null) ledger.refreshBadge();
  load();
});

watch(
  () => panel.show,
  (visible, wasVisible) => {
    if (wasVisible && !visible) store.refresh({ force: true });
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
  if (swap.error_code === 'withdrawn') return t('versions.withdrawn');
  if (swap.step === 'failed') {
    const why = t(`versions.failed.${swap.error_code ?? 'unknown'}`);
    return `${why} ${t(oldFileKey(swap), { id: swap.retired_file_id ?? '' })}`;
  }
  if (swap.retired_action && swap.retired_file_id) {
    return t(`versions.retired.${swap.retired_action}`);
  }
  return '';
}

const showConfirm = ref(false);
const confirmItems = ref<PickedConflict[]>([]);

const selectedCounts = computed(() =>
  DECISION_ORDER.flatMap((kind) => {
    const count = selected.value.filter(
      (item) => item.decision.kind === kind
    ).length;
    return count > 0 ? [{ kind, count }] : [];
  })
);
const selectedSummary = computed(() =>
  selectedCounts.value
    .map(({ kind, count }) => t(`versions.batch.count.${kind}`, { n: count }))
    .join(t('versions.batch.separator'))
);
const removesFiles = computed(() =>
  selected.value.some((item) => decisionRemovesFiles(item.decision))
);

function memberName(member: SlotMember | null) {
  return member
    ? `${member.group_name} · ${member.label}`
    : t('versions.center.empty_label');
}

function confirmLine(conflict: VersionConflict, decision: ConflictDecision) {
  switch (decision.kind) {
    case 'keep_current':
      return t('versions.batch.line.keep_current', {
        keep: memberName(conflict.active),
        other: conflict.held.map(memberName).join('、'),
      });
    case 'use_this': {
      const target =
        conflict.held.find((m) => m.member_id === decision.memberId) ?? null;
      const line = t('versions.batch.line.use_this', {
        to: memberName(target),
        from: memberName(conflict.active),
      });
      return target && target.file_state !== 'ready'
        ? `${line}${t('versions.batch.line.download_first')}`
        : line;
    }
    case 'assign_episode':
      return t('versions.batch.line.assign_episode', {
        episode: decision.episodeKey,
      });
    case 'keep_both':
    case 'reparse':
    case 'dismiss':
    case 'recheck':
      return t(`versions.batch.line.${decision.kind}`);
    default: {
      const _exhaustive: never = decision;
      return _exhaustive;
    }
  }
}

function describeReply(reply: ResolveResult) {
  const torrents = reply.data?.torrents;
  if (reply.data?.action === 'reparse' && torrents && torrents.length > 0) {
    const list = torrents
      .map((item) =>
        t('versions.reparsed_item', {
          name: item.torrent_name,
          episode: item.episode_key ?? t('versions.unknown_episode'),
        })
      )
      .join('、');
    return t('versions.reparsed', { list });
  }
  const removal = reply.data?.removal;
  if (removal && removal !== 'done') return returnUserLangMsg(reply);
  return '';
}

function requestApply() {
  if (selected.value.length === 0 || applying.value) return;
  if (removesFiles.value) {
    confirmItems.value = [...selected.value];
    showConfirm.value = true;
    return;
  }
  apply([...selected.value]);
}

async function apply(items: readonly PickedConflict[]) {
  showConfirm.value = false;
  const outcome = await store.applyDecisions(describeReply, items);
  for (const reply of outcome.replies) message.success(reply);
  const counts = { done: outcome.done, failed: outcome.failed };
  if (outcome.failed > 0) {
    message.warning(t('versions.batch.result_failed', counts));
  } else if (outcome.done > 0) {
    message.success(t('versions.batch.result', counts));
  }
}

async function retryRenames(torrentIds: number[]) {
  const outcome = await store.retryRenameConflicts(torrentIds);
  if (outcome.failed > 0 && outcome.gone > 0) {
    message.warning(t('versions.rename.result_failed_gone', { ...outcome }));
  } else if (outcome.failed > 0) {
    message.warning(t('versions.rename.result_failed', { ...outcome }));
  } else if (outcome.gone > 0) {
    message.warning(t('versions.rename.result_gone', { ...outcome }));
  } else if (outcome.done > 0) {
    message.success(t('versions.rename.result', { ...outcome }));
  }
}

const dismissing = ref<string | null>(null);

async function dismissLeft(infoHash: string) {
  dismissing.value = infoHash;
  try {
    message.success(returnUserLangMsg(await store.dismissLeftFiles(infoHash)));
  } catch {
    // The axios interceptor said why; the list was read again.
  } finally {
    dismissing.value = null;
  }
}

async function letGo(torrentId: number) {
  const { ok, reply } = await store.letGo(torrentId);
  const text = returnUserLangMsg(reply) || t('notify.update_failed');
  if (ok) message.success(text);
  else message.warning(text);
}

function decisionOf(conflict: VersionConflict) {
  return decisions.value[conflictKey(conflict)] ?? null;
}

function runOf(conflict: VersionConflict) {
  return runs.value[conflictKey(conflict)] ?? null;
}

function stepTone(swap: VersionSwapRecord) {
  if (swap.step === 'done') return 'auto';
  if (swap.step === 'failed') return 'warn';
  if (swap.step === 'cancelled') return 'muted';
  return 'swapping';
}
</script>

<template>
  <LedgerCenter v-if="mode === 'ledger'" />
  <div v-else-if="mode === null" class="vc-page" data-testid="version-center">
    <div class="vc-section">
      <div class="vc-empty">
        <template v-if="checkingMode || ledgerLoading">
          {{ $t('ledger.loading') }}
        </template>
        <template v-else>
          <p>{{ $t('ledger.mode_failed') }}</p>
          <button
            type="button"
            class="vs-btn vs-btn--ghost"
            data-testid="mode-retry"
            @click="load(true)"
          >
            {{ $t('ledger.refresh') }}
          </button>
        </template>
      </div>
    </div>
  </div>
  <div v-else class="vc-page" data-testid="version-center">
    <div class="vc-scroll" data-testid="version-center-scroll">
      <div class="vc-stats">
        <div class="vc-stat">
          <div class="vc-stat__num vc-stat__num--warn">
            {{ conflictCount }}
          </div>
          <div class="vc-stat__label">
            {{ $t('versions.center.stat_conflicts') }}
          </div>
        </div>
        <div class="vc-stat">
          <div class="vc-stat__num">{{ swaps.length }}</div>
          <div class="vc-stat__label">
            {{ $t('versions.center.stat_swaps') }}
          </div>
        </div>
        <div class="vc-stat">
          <div class="vc-stat__num vc-stat__num--ok">{{ deletedCount }}</div>
          <div class="vc-stat__label">
            {{ $t('versions.center.stat_deleted') }}
          </div>
        </div>
        <button
          type="button"
          class="vs-btn vs-btn--ghost vc-refresh"
          :disabled="loading"
          @click="load(true)"
        >
          {{ $t('versions.center.refresh') }}
        </button>
      </div>

      <div v-if="loadFailed" class="vc-error">
        {{ $t('versions.center.load_failed') }}
      </div>

      <section v-if="conflicts.length > 0 || allClear" class="vc-section">
        <header class="vc-section__head">
          <span>⚠️ {{ $t('versions.center.conflicts_title') }}</span>
          <span class="vc-section__note">
            {{ $t('versions.center.conflicts_note') }}
          </span>
        </header>
        <div class="vc-section__body">
          <div v-if="allClear" class="vc-empty" data-testid="conflicts-empty">
            {{ $t('versions.center.conflicts_empty') }}
          </div>
          <ab-version-conflict
            v-for="conflict in conflicts"
            :key="conflictKey(conflict)"
            :conflict="conflict"
            :decision="decisionOf(conflict)"
            :run="runOf(conflict)"
            :locked="applying"
            @decide="(decision) => store.decide(conflict, decision)"
          />
        </div>
      </section>

      <section
        v-if="renameConflicts.length > 0"
        class="vc-section"
        data-testid="rename-conflicts"
      >
        <header class="vc-section__head">
          <span>🔁 {{ $t('versions.rename.title') }}</span>
          <span class="vc-section__tools">
            <span class="vc-section__note">
              {{ $t('versions.rename.note') }}
            </span>
            <button
              v-if="renameConflicts.length > 1"
              type="button"
              class="vs-btn vs-btn--ghost vs-btn--small"
              data-testid="rename-retry-all"
              :disabled="retrying"
              @click="retryRenames(renameConflicts.map((c) => c.torrent_id))"
            >
              {{
                $t('versions.rename.retry_all', {
                  count: renameConflicts.length,
                })
              }}
            </button>
          </span>
        </header>
        <ab-rename-conflicts
          :conflicts="renameConflicts"
          :runs="renameRuns"
          :busy="retrying"
          @retry="retryRenames"
          @let-go="letGo"
        />
      </section>

      <section
        v-if="leftFiles.length > 0"
        class="vc-section"
        data-testid="left-files"
      >
        <header class="vc-section__head">
          <span>🗑️ {{ $t('versions.left.title') }}</span>
        </header>
        <div class="vc-section__body">
          <p class="vc-left__why">{{ $t('versions.left.explain') }}</p>
          <div
            v-for="torrent in leftFiles"
            :key="torrent.info_hash"
            class="vc-left"
            :data-testid="`left-files-${torrent.info_hash}`"
          >
            <div class="vc-left__main">
              <div>{{ torrent.name }}</div>
              <code v-for="path in torrent.files" :key="path">{{ path }}</code>
            </div>
            <button
              type="button"
              class="vs-btn vs-btn--ghost vs-btn--small"
              data-testid="left-files-dismiss"
              :disabled="dismissing !== null"
              @click="dismissLeft(torrent.info_hash)"
            >
              {{ $t('versions.left.dismiss') }}
            </button>
          </div>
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
    </div>

    <div
      v-if="selected.length > 0 || applying"
      class="vc-batch"
      data-testid="batch-bar"
    >
      <div class="vc-batch__summary">
        <template v-if="applying">
          {{
            $t('versions.batch.applying', {
              finished: applyProgress.finished,
              total: applyProgress.total,
            })
          }}
        </template>
        <template v-else>
          <strong>{{
            $t('versions.batch.picked', { count: selected.length })
          }}</strong>
          {{ selectedSummary }}
        </template>
      </div>
      <div class="vc-batch__actions">
        <button
          type="button"
          class="vs-btn vs-btn--ghost"
          data-testid="batch-clear"
          :disabled="applying"
          @click="store.clearDecisions()"
        >
          {{ $t('versions.batch.clear') }}
        </button>
        <button
          type="button"
          class="vs-btn vs-btn--primary"
          data-testid="batch-apply"
          :disabled="applying || selected.length === 0"
          @click="requestApply"
        >
          {{
            $t('versions.batch.apply', {
              count: applying ? applyProgress.total : selected.length,
            })
          }}
        </button>
      </div>
    </div>

    <ab-popup
      v-model:show="showConfirm"
      :title="
        $t('versions.batch.confirm_title', { count: confirmItems.length })
      "
      css="w-560 max-w-92vw"
    >
      <div class="vc-confirm" data-testid="batch-confirm">
        <p>{{ $t('versions.batch.confirm_intro') }}</p>
        <ol class="vc-confirm__list">
          <li
            v-for="item in confirmItems"
            :key="conflictKey(item.conflict)"
            :class="{
              'vc-confirm__item--removes': decisionRemovesFiles(item.decision),
            }"
          >
            <strong>
              {{ item.conflict.bangumi_title }}
              {{ item.conflict.episode_label }}
            </strong>
            → {{ confirmLine(item.conflict, item.decision) }}
          </li>
        </ol>
        <p class="vc-confirm__note vc-confirm__note--warn">
          {{ $t('versions.batch.confirm_note') }}
        </p>
        <div class="vc-confirm__actions">
          <button
            type="button"
            class="vs-btn vs-btn--ghost"
            @click="showConfirm = false"
          >
            {{ $t('versions.confirm.cancel') }}
          </button>
          <button
            type="button"
            class="vs-btn vs-btn--warn"
            data-testid="batch-confirm-submit"
            @click="apply(confirmItems)"
          >
            {{ $t('versions.batch.confirm', { count: confirmItems.length }) }}
          </button>
        </div>
      </div>
    </ab-popup>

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
  flex: 1;
  gap: 12px;
  min-height: 0;
  margin-top: 12px;
}

.vc-scroll {
  display: flex;
  flex-direction: column;
  flex: 1;
  gap: 16px;
  min-height: 0;
  padding: 0 10px 24px 0;
  overflow-x: hidden;
  overflow-y: auto;

  > * {
    flex-shrink: 0;
  }
}

.vc-stats {
  display: grid;
  grid-template-columns: repeat(auto-fit, minmax(160px, 1fr));
  gap: 12px;
  align-items: stretch;
}

.vc-stat {
  min-width: 0;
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
  justify-self: end;
}

.vc-batch {
  flex-shrink: 0;
  display: flex;
  flex-wrap: wrap;
  align-items: center;
  justify-content: space-between;
  gap: 10px 16px;
  padding: 12px 16px;
  border-radius: 10px;
  background: #fff;
  border: 1px solid #9a87d6;
  margin-right: 10px;
  box-shadow: 0 -4px 14px rgba(40, 30, 82, 0.12);
  font-size: 13px;
}

.vc-batch__summary {
  min-width: 0;
  color: #1f1a33;

  strong {
    margin-right: 6px;
    color: #4e3c94;
  }
}

.vc-batch__actions {
  display: flex;
  gap: 8px;
  margin-left: auto;
}

.vc-confirm {
  display: flex;
  flex-direction: column;
  gap: 10px;
  font-size: 13px;
  text-align: left;
}

.vc-confirm__list {
  display: flex;
  flex-direction: column;
  gap: 6px;
  max-height: 50vh;
  overflow-y: auto;
  padding-left: 20px;
  list-style: decimal;
  line-height: 1.6;
}

.vc-confirm__item--removes {
  color: #892f2f;
}

.vc-confirm__note {
  padding: 10px 12px;
  border-radius: 8px;
  background: #f2eefb;
  color: #4e3c94;
  font-size: 12px;
  line-height: 1.6;
}

.vc-confirm__note--warn {
  background: #ffdfdf;
  color: #892f2f;
  font-weight: 600;
}

.vc-confirm__actions {
  display: flex;
  justify-content: flex-end;
  gap: 12px;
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

.vc-section__tools {
  display: flex;
  flex-wrap: wrap;
  align-items: center;
  justify-content: flex-end;
  gap: 8px 12px;
  min-width: 0;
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

.vc-left__why {
  margin: 0;
  font-size: 12px;
  line-height: 1.6;
  color: #5b5670;
}

.vc-left {
  display: flex;
  flex-wrap: wrap;
  align-items: center;
  gap: 8px 12px;
  padding-top: 12px;
  border-top: 1px solid #f0eff5;
  font-size: 13px;
}

.vc-left__main {
  flex: 1 1 260px;
  min-width: 0;
  overflow-wrap: anywhere;

  code {
    display: block;
    margin-top: 2px;
    font-size: 12px;
    color: #943c61;
  }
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
