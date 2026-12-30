<script lang="ts" setup>
import type {
  EpisodeDetail,
  EpisodeSlot,
  SlotMember,
  VersionSwap,
} from '#/episode-version';
import {
  formatFileSize,
  formatLocalTime,
  isCancellableStep,
  oldFileKey,
} from '@/utils/episode-versions';

const props = withDefaults(
  defineProps<{
    episode: EpisodeSlot;
    autoSwitchMemberId?: number | null;
  }>(),
  { autoSwitchMemberId: null }
);

const emit = defineEmits<{ (e: 'update', slot: EpisodeSlot): void }>();

const POLL_MS = 3000;

const { t, returnUserLangText } = useMyI18n();
const message = useMessage();

const detail = ref<EpisodeDetail | null>(null);
const loadFailed = ref(false);
const busy = ref(false);
const confirmMember = ref<SlotMember | null>(null);
const showConfirm = ref(false);
let pollTimer: ReturnType<typeof setTimeout> | null = null;
let watchedSwapId: number | null = null;
let disposed = false;
let offeredAutoSwitch = false;

const slot = computed(() => detail.value?.slot ?? props.episode);
const swapping = computed(() => isSlotSwapping(slot.value));
const currentSwap = computed<VersionSwap | null>(() => {
  const summary = slot.value.swap;
  if (!summary || !detail.value) return null;
  return detail.value.swaps.find((s) => s.swap_id === summary.swap_id) ?? null;
});
const stage = computed(() =>
  slot.value.swap ? swapStage(slot.value.swap.step) : 1
);
const failed = computed(() => slot.value.swap?.step === 'failed');
/** A version whose file is gone has to be downloaded again first. */
const canRetry = computed(() => {
  const target = detail.value?.members.find(
    (m) => m.member_id === currentSwap.value?.to_member_id
  );
  return target?.file_state !== 'missing' && target?.file_state !== 'trashed';
});
const pinnedMember = computed(
  () => detail.value?.members.find((m) => m.is_pinned) ?? null
);

function stopPolling() {
  if (pollTimer !== null) {
    clearTimeout(pollTimer);
    pollTimer = null;
  }
}

function errorText(err: unknown) {
  const error = toVersionApiError(err);
  return (
    returnUserLangText({ en: error.msg_en, 'zh-CN': error.msg_zh }) ||
    t('notify.update_failed')
  );
}

function announceFinished(next: EpisodeDetail) {
  if (watchedSwapId === null) return;
  const finished = next.swaps.find((s) => s.swap_id === watchedSwapId);
  if (!finished || !isSwapFinished(finished.step)) return;
  watchedSwapId = null;
  if (finished.step === 'done') {
    message.success(
      t('versions.progress.done', {
        episode: next.slot.label,
        label: finished.to_label ?? '',
      })
    );
  } else if (finished.step === 'cancelled') {
    message.info(t('versions.progress.cancelled'));
  }
}

async function load() {
  stopPolling();
  try {
    const next = await apiEpisodeVersions.getEpisode(props.episode.slot_id);
    if (disposed) return;
    detail.value = next;
    loadFailed.value = false;
    emit('update', next.slot);
    announceFinished(next);
    if (isSlotSwapping(next.slot)) {
      watchedSwapId = next.slot.swap?.swap_id ?? watchedSwapId;
      pollTimer = setTimeout(load, POLL_MS);
    }
    offerAutoSwitch(next);
  } catch {
    if (!disposed) loadFailed.value = true;
  }
}

function offerAutoSwitch(next: EpisodeDetail) {
  if (offeredAutoSwitch || props.autoSwitchMemberId === null) return;
  offeredAutoSwitch = true;
  const member = next.members.find(
    (m) => m.member_id === props.autoSwitchMemberId
  );
  if (member?.can_switch) askSwitch(member);
}

async function onStale(err: unknown) {
  const { errorType } = toVersionApiError(err);
  if (errorType !== null && STALE_ERRORS.has(errorType)) {
    message.warning(t('versions.stale'));
    await load();
    return true;
  }
  return false;
}

function askSwitch(member: SlotMember) {
  confirmMember.value = member;
  showConfirm.value = true;
}

async function confirmSwitch() {
  const member = confirmMember.value;
  if (!member || !detail.value) return;
  busy.value = true;
  try {
    const reply = await apiEpisodeVersions.switchVersion({
      slotId: slot.value.slot_id,
      memberId: member.member_id,
      slotVersion: slot.value.slot_version,
    });
    showConfirm.value = false;
    watchedSwapId = reply.data.swap_id;
    message.success(
      reply.data.swap_id === null
        ? t('versions.confirm.pinned_only', { to: member.label })
        : t('versions.confirm.started')
    );
    await load();
  } catch (err) {
    showConfirm.value = false;
    if (!(await onStale(err))) message.error(errorText(err));
  } finally {
    busy.value = false;
  }
}

async function followLatest() {
  busy.value = true;
  try {
    const reply = await apiEpisodeVersions.followLatest({
      slotId: slot.value.slot_id,
      slotVersion: slot.value.slot_version,
    });
    watchedSwapId = reply.data.swap_id;
    if (reply.data.cannot_stage) {
      message.warning(t('versions.follow_latest_cannot_stage'));
    } else if (reply.data.switch_block) {
      message.warning(
        t('versions.follow_latest_blocked', {
          why: t(`versions.blocked.${reply.data.switch_block}`),
        })
      );
    } else {
      message.success(t('versions.follow_latest_done'));
    }
    await load();
  } catch (err) {
    if (!(await onStale(err))) message.error(errorText(err));
  } finally {
    busy.value = false;
  }
}

async function cancelSwap() {
  const summary = slot.value.swap;
  if (!summary) return;
  busy.value = true;
  try {
    await apiEpisodeVersions.cancelSwap(summary.swap_id);
    await load();
  } catch (err) {
    if (!(await onStale(err))) message.error(errorText(err));
  } finally {
    busy.value = false;
  }
}

async function retrySwap() {
  const summary = slot.value.swap;
  if (!summary) return;
  busy.value = true;
  try {
    const reply = await apiEpisodeVersions.retrySwap(summary.swap_id);
    watchedSwapId = reply.data.swap_id;
    message.success(t('versions.failed.retried'));
    await load();
  } catch (err) {
    if (!(await onStale(err))) message.error(errorText(err));
  } finally {
    busy.value = false;
  }
}

const failureText = computed(() =>
  t(`versions.failed.${slot.value.swap?.error_code ?? 'unknown'}`)
);

function memberChip(member: SlotMember): { tone: string; text: string } {
  if (member.is_active)
    return { tone: 'auto', text: t('versions.member.active') };
  if (member.hold_reason !== null) {
    return {
      tone: 'warn',
      text: `${t('versions.member.held')} · ${t(
        `versions.reason.${member.hold_reason}`
      )}`,
    };
  }
  const gone = ['trashed', 'missing'].includes(member.file_state);
  if (member.is_pinned && !gone)
    return { tone: 'pinned', text: t('versions.member.target') };
  switch (member.file_state) {
    case 'trashed':
      if (member.removing)
        return { tone: 'swapping', text: t('versions.member.removing') };
      if (member.file_stayed)
        return { tone: 'warn', text: t('versions.member.stayed') };
      return { tone: 'muted', text: t('versions.member.trashed') };
    case 'missing':
      return { tone: 'warn', text: t('versions.member.missing') };
    case 'pending':
      return { tone: 'swapping', text: t('versions.member.pending') };
    case 'ready':
      return { tone: 'muted', text: t('versions.member.ready') };
    default: {
      const _exhaustive: never = member.file_state;
      return _exhaustive;
    }
  }
}

const stepItems = computed(() =>
  ([1, 2, 3] as const).map((index) => ({
    index,
    title: t(`versions.progress.step${index}`),
    hint:
      index > stage.value
        ? t('versions.progress.waiting')
        : t(`versions.progress.step${index}_hint`),
    status:
      index < stage.value
        ? 'done'
        : index === stage.value
          ? 'active'
          : 'waiting',
  }))
);

onMounted(load);
onBeforeUnmount(() => {
  disposed = true;
  stopPolling();
});
</script>

<template>
  <div class="vs-slot" :data-testid="`slot-detail-${slot.slot_id}`">
    <div v-if="loadFailed" class="vs-slot__notice vs-slot__notice--warn">
      {{ $t('versions.load_failed') }}
    </div>

    <div v-if="slot.auto_paused" class="vs-slot__notice vs-slot__notice--warn">
      ⏸ {{ $t('versions.paused_notice') }}
    </div>

    <div v-if="swapping" class="vs-slot__progress" data-testid="swap-progress">
      <div class="vs-slot__progress-head">
        <span class="vs-slot__spinner" animate-spin>◌</span>
        <span>
          {{
            $t('versions.progress.title', {
              label: currentSwap?.to_label ?? '',
            })
          }}
        </span>
        <button
          v-if="slot.swap && isCancellableStep(slot.swap.step)"
          type="button"
          class="vs-btn vs-btn--ghost vs-btn--small"
          data-testid="swap-cancel"
          :disabled="busy"
          @click="cancelSwap"
        >
          {{ $t('versions.progress.cancel') }}
        </button>
      </div>
      <ol class="vs-slot__steps">
        <li
          v-for="item in stepItems"
          :key="item.index"
          :class="`vs-slot__step--${item.status}`"
          :data-step-status="item.status"
        >
          <span class="vs-slot__step-num">
            {{ item.status === 'done' ? '✓' : item.index }}
          </span>
          <div>
            <div class="vs-slot__step-title">{{ item.title }}</div>
            <div class="vs-slot__step-hint">{{ item.hint }}</div>
          </div>
        </li>
      </ol>
    </div>

    <div
      v-else-if="failed"
      class="vs-slot__notice vs-slot__notice--failed"
      data-testid="swap-failed"
    >
      <div class="vs-slot__notice-title">{{ $t('versions.failed.title') }}</div>
      <div>{{ failureText }}</div>
      <div
        v-if="currentSwap"
        :class="{ 'vs-slot__notice-safe': !currentSwap.retired_file_id }"
      >
        {{
          $t(oldFileKey(currentSwap), { id: currentSwap.retired_file_id ?? '' })
        }}
      </div>
      <button
        v-if="canRetry"
        type="button"
        class="vs-btn vs-btn--primary vs-btn--small"
        data-testid="swap-retry"
        :disabled="busy"
        @click="retrySwap"
      >
        {{ $t('versions.failed.retry') }}
      </button>
    </div>

    <div
      v-if="slot.pinned_member_id !== null && !swapping"
      class="vs-slot__notice vs-slot__notice--pin"
      data-testid="pinned-notice"
    >
      <div>
        📌
        {{
          $t('versions.pinned_notice', {
            label: pinnedMember?.label ?? slot.active?.label ?? '',
          })
        }}
        <span v-if="slot.newer_available" class="vs-chip vs-chip--notify">
          {{ $t('versions.badge.newer') }}
        </span>
      </div>
      <button
        type="button"
        class="vs-btn vs-btn--ghost vs-btn--small"
        data-testid="follow-latest"
        :disabled="busy"
        @click="followLatest"
      >
        {{ $t('versions.follow_latest') }}
      </button>
    </div>

    <table v-if="detail" class="vs-members">
      <thead>
        <tr>
          <th>{{ $t('versions.col.version') }}</th>
          <th>{{ $t('versions.col.first_seen') }}</th>
          <th>{{ $t('versions.col.size') }}</th>
          <th>{{ $t('versions.col.group') }}</th>
          <th>{{ $t('versions.col.status') }}</th>
          <th>{{ $t('versions.col.action') }}</th>
        </tr>
      </thead>
      <tbody>
        <tr
          v-for="member in detail.members"
          :key="member.member_id"
          :class="{ 'vs-members__row--active': member.is_active }"
          :data-testid="`member-${member.member_id}`"
        >
          <td>
            <div class="vs-members__label">{{ member.label }}</div>
            <div class="vs-members__torrent" :title="member.torrent_name">
              #{{ member.torrent_id }} · {{ member.torrent_name }}
            </div>
          </td>
          <td>{{ formatLocalTime(member.first_seen_at) }}</td>
          <td>{{ formatFileSize(member.file_size) }}</td>
          <td>{{ member.group_name }}</td>
          <td>
            <span
              class="vs-chip"
              :class="`vs-chip--${memberChip(member).tone}`"
            >
              {{ memberChip(member).text }}
            </span>
          </td>
          <td>
            <button
              v-if="member.can_switch"
              type="button"
              class="vs-btn vs-btn--primary vs-btn--small"
              data-testid="member-switch"
              :disabled="busy"
              @click="askSwitch(member)"
            >
              {{ $t('versions.member.switch') }}
            </button>
            <span
              v-else-if="member.switch_block"
              class="vs-members__blocked"
              data-testid="member-blocked"
            >
              {{ $t(`versions.blocked.${member.switch_block}`) }}
            </span>
            <span v-else class="vs-members__none">—</span>
          </td>
        </tr>
      </tbody>
    </table>
    <div v-else-if="!loadFailed" class="vs-slot__loading">…</div>

    <ab-version-switch-confirm
      v-if="confirmMember"
      v-model:show="showConfirm"
      :episode-label="slot.label"
      :official-name="slot.official_name"
      :from-label="slot.active?.label ?? null"
      :to-label="confirmMember.label"
      :to-size="confirmMember.file_size"
      :needs-download="confirmMember.file_state !== 'ready'"
      :busy="busy"
      @confirm="confirmSwitch"
    />
  </div>
</template>

<style scoped lang="scss">
.vs-slot {
  display: flex;
  flex-direction: column;
  gap: 10px;
  padding: 12px 14px;
  background: #faf9fd;
  border-top: 1px solid rgba(78, 60, 148, 0.08);
  text-align: left;
}

.vs-slot__notice {
  display: flex;
  flex-wrap: wrap;
  align-items: center;
  justify-content: space-between;
  gap: 8px;
  padding: 10px 12px;
  border-radius: 8px;
  font-size: 12px;
  line-height: 1.6;
}

.vs-slot__notice--warn {
  color: #a76e18;
  background: #fff4db;
  border: 1px solid #f5c451;
}

.vs-slot__notice--pin {
  color: #4e3c94;
  background: #f2eefb;
  border: 1px solid rgba(78, 60, 148, 0.2);
}

.vs-slot__notice--failed {
  flex-direction: column;
  align-items: flex-start;
  color: #892f2f;
  background: #fff1f1;
  border: 1px solid #e7b3b3;
}

.vs-slot__notice-title {
  font-weight: 700;
}

.vs-slot__notice-safe {
  color: #104931;
  font-weight: 600;
}

.vs-slot__progress {
  padding: 12px;
  border-radius: 8px;
  background: #fff;
  border: 1px solid rgba(29, 78, 216, 0.18);
}

.vs-slot__progress-head {
  display: flex;
  align-items: center;
  gap: 8px;
  font-size: 13px;
  font-weight: 700;
  color: #1d4ed8;

  button {
    margin-left: auto;
  }
}

.vs-slot__spinner {
  display: inline-block;
}

.vs-slot__steps {
  display: grid;
  grid-template-columns: repeat(3, minmax(0, 1fr));
  gap: 10px;
  margin-top: 10px;

  li {
    display: flex;
    gap: 8px;
    font-size: 12px;
  }
}

.vs-slot__step-num {
  flex-shrink: 0;
  width: 22px;
  height: 22px;
  border-radius: 999px;
  display: inline-flex;
  align-items: center;
  justify-content: center;
  font-weight: 700;
  background: #eeeeee;
  color: #797979;
}

.vs-slot__step--active .vs-slot__step-num {
  background: #1d4ed8;
  color: #fff;
}

.vs-slot__step--done .vs-slot__step-num {
  background: #e5f4e0;
  color: #104931;
}

.vs-slot__step--waiting {
  opacity: 0.55;
}

.vs-slot__step-title {
  font-weight: 700;
}

.vs-slot__step-hint {
  color: #5b5670;
}

.vs-members {
  width: 100%;
  border-collapse: collapse;
  background: #fff;
  border-radius: 8px;
  overflow: hidden;
  font-size: 12px;

  th {
    padding: 8px 10px;
    text-align: left;
    font-weight: 600;
    color: #797979;
    border-bottom: 1px solid #ececf3;
  }

  td {
    padding: 10px;
    border-bottom: 1px solid #f3f2f8;
    vertical-align: middle;
  }
}

.vs-members__row--active {
  background: #f6fbf4;
}

.vs-members__label {
  font-weight: 700;
  font-size: 13px;
}

.vs-members__torrent {
  max-width: 260px;
  overflow: hidden;
  text-overflow: ellipsis;
  white-space: nowrap;
  color: #8a879a;
  font-family: var(--font-mono, monospace);
  font-size: 11px;
}

.vs-members__none {
  color: #b5b3c2;
}

.vs-members__blocked {
  display: inline-block;
  max-width: 240px;
  font-size: 12px;
  line-height: 1.5;
  color: #a76e18;
}

.vs-slot__loading {
  color: #8a879a;
  font-size: 12px;
}
</style>
