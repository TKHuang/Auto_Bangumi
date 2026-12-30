<script lang="ts" setup>
import type { RenameConflict } from '#/episode-version';
import type { RenameRetryRun } from '@/store/versionCenter';

const props = defineProps<{
  conflicts: RenameConflict[];
  runs: Record<number, RenameRetryRun>;
  busy: boolean;
}>();

const emit = defineEmits<{
  (e: 'retry', torrentIds: number[]): void;
  (e: 'letGo', torrentId: number): void;
}>();

const { t, returnUserLangText } = useMyI18n();

interface RenameRow {
  conflict: RenameConflict;
  run: RenameRetryRun | null;
}

interface BangumiGroup {
  key: string;
  title: string;
  rows: RenameRow[];
}

const groups = computed<BangumiGroup[]>(() => {
  const byBangumi = new Map<string, BangumiGroup>();
  for (const conflict of props.conflicts) {
    const key = String(conflict.bangumi_id ?? 'none');
    const row = { conflict, run: props.runs[conflict.torrent_id] ?? null };
    const group = byBangumi.get(key);
    if (group) {
      group.rows.push(row);
    } else {
      byBangumi.set(key, {
        key,
        title: conflict.bangumi_title || t('versions.rename.unknown_bangumi'),
        rows: [row],
      });
    }
  }
  return [...byBangumi.values()];
});

function retry(rows: readonly RenameRow[]) {
  emit(
    'retry',
    rows.map((row) => row.conflict.torrent_id)
  );
}

// The reasons the settle writes (backend RenameError).
const REASONS = [
  'no_media',
  'unparsed',
  'downloader',
  'subtitle',
  'move',
  'same_file',
  'not_held',
  'owners',
  'file_gone',
  'shared',
];

function errorText({ status, error }: RenameConflict) {
  if (!error || !REASONS.includes(error)) {
    return t('versions.rename.error.unknown');
  }
  return error === 'subtitle' && status === 'conflict'
    ? t('versions.rename.error.subtitle_waits')
    : t(`versions.rename.error.${error}`);
}

const LOST = ['not_held', 'owners', 'file_gone', 'shared'];

/**
 * No retry puts it in place by itself: it is gone, it is a torrent of the
 * owner's own, or another show's card names it.
 */
const isLost = ({ status, error }: RenameConflict) =>
  status === 'conflict' && error !== null && LOST.includes(error);

const isTakenName = ({ status, error }: RenameConflict) =>
  status === 'conflict' && error === null;

function inFlight(run: RenameRetryRun | null) {
  return run?.phase === 'queued' || run?.phase === 'running';
}

function runText(run: RenameRetryRun) {
  switch (run.phase) {
    case 'queued':
    case 'running':
    case 'done':
      return t(`versions.rename.run.${run.phase}`);
    case 'error':
      return t('versions.rename.run.error', {
        error:
          returnUserLangText({
            en: run.error.msg_en,
            'zh-CN': run.error.msg_zh,
          }) || t('notify.update_failed'),
      });
    default: {
      const _exhaustive: never = run;
      return _exhaustive;
    }
  }
}
</script>

<template>
  <div class="rc-body">
    <p class="rc-lock">🔒 {{ $t('versions.rename.lock_note') }}</p>
    <div
      v-for="group in groups"
      :key="group.key"
      class="rc-group"
      :data-testid="`rename-group-${group.key}`"
    >
      <div class="rc-group__head">
        <strong class="rc-group__title">{{ group.title }}</strong>
        <span class="vs-chip vs-chip--warn" data-testid="rename-group-count">
          {{ $t('versions.rename.count', { count: group.rows.length }) }}
        </span>
        <button
          v-if="group.rows.length > 1"
          type="button"
          class="vs-btn vs-btn--primary vs-btn--small rc-group__retry"
          data-testid="rename-retry-group"
          :disabled="busy"
          @click="retry(group.rows)"
        >
          {{ $t('versions.rename.retry_group', { count: group.rows.length }) }}
        </button>
      </div>
      <p
        v-if="group.rows.some((row) => isTakenName(row.conflict))"
        class="rc-group__why"
      >
        {{ $t('versions.rename.explain') }}
      </p>
      <p
        v-if="group.rows.some((row) => row.conflict.status === 'error')"
        class="rc-group__why"
      >
        {{ $t('versions.rename.explain_error') }}
      </p>
      <ul class="rc-list">
        <li
          v-for="row in group.rows"
          :key="row.conflict.torrent_id"
          class="rc-item"
          :data-testid="`rename-conflict-${row.conflict.torrent_id}`"
        >
          <div class="rc-item__main">
            <div class="rc-item__name">{{ row.conflict.torrent_name }}</div>
            <div
              v-if="!isTakenName(row.conflict)"
              class="rc-item__target"
              data-testid="rename-error"
            >
              {{ $t('versions.rename.error_label') }}
              <span class="rc-item__error">{{ errorText(row.conflict) }}</span>
              <template v-if="row.conflict.conflict_target">
                {{ $t('versions.rename.target') }}
                <code>{{ row.conflict.conflict_target }}</code>
              </template>
            </div>
            <div v-else class="rc-item__target">
              {{ $t('versions.rename.target') }}
              <code>{{
                row.conflict.conflict_target ??
                $t('versions.rename.target_unknown')
              }}</code>
            </div>
          </div>
          <span
            v-if="row.run"
            class="rc-status"
            :class="`rc-status--${row.run.phase}`"
            data-testid="rename-run"
          >
            {{ runText(row.run) }}
          </span>
          <button
            type="button"
            class="vs-btn vs-btn--ghost vs-btn--small"
            data-testid="rename-retry"
            :disabled="busy || inFlight(row.run)"
            @click="retry([row])"
          >
            {{ $t('versions.rename.retry') }}
          </button>
          <button
            v-if="isLost(row.conflict)"
            type="button"
            class="vs-btn vs-btn--ghost vs-btn--small"
            data-testid="rename-let-go"
            :disabled="busy"
            @click="emit('letGo', row.conflict.torrent_id)"
          >
            {{ $t('versions.rename.let_go') }}
          </button>
        </li>
      </ul>
    </div>
  </div>
</template>

<style lang="scss" scoped>
.rc-body {
  display: flex;
  flex-direction: column;
  gap: 12px;
  padding: 16px 20px;
}

.rc-lock {
  margin: 0;
  padding: 8px 12px;
  border-radius: 8px;
  background: #f2eefb;
  color: #4e3c94;
  font-size: 12px;
}

.rc-group {
  display: flex;
  flex-direction: column;
  gap: 8px;
  padding: 12px 14px;
  border: 1px solid #e7e3f3;
  border-radius: 10px;
}

.rc-group__head {
  display: flex;
  flex-wrap: wrap;
  align-items: center;
  gap: 8px;
}

.rc-group__title {
  min-width: 0;
  font-size: 14px;
  overflow-wrap: anywhere;
}

.rc-group__retry {
  margin-left: auto;
}

.rc-group__why {
  margin: 0;
  font-size: 12px;
  line-height: 1.6;
  color: #5b5670;
}

.rc-list {
  display: flex;
  flex-direction: column;
  margin: 0;
  padding: 0;
  list-style: none;
}

.rc-item {
  display: flex;
  flex-wrap: wrap;
  align-items: center;
  gap: 8px 12px;
  padding: 8px 0;
  border-top: 1px solid #f0eff5;
  font-size: 13px;
}

.rc-item__main {
  flex: 1 1 260px;
  min-width: 0;
}

.rc-item__name,
.rc-item__target {
  overflow-wrap: anywhere;
}

.rc-item__target {
  margin-top: 2px;
  font-size: 12px;
  color: #8a879a;

  code {
    color: #943c61;
  }
}

.rc-item__error {
  color: #892f2f;
}

.rc-status {
  padding: 2px 10px;
  border-radius: 999px;
  font-size: 12px;
  font-weight: 600;
}

.rc-status--queued,
.rc-status--running {
  color: #a76e18;
  background: #fff4db;
}

.rc-status--done {
  color: #104931;
  background: #e5f4e0;
}

.rc-status--error {
  color: #892f2f;
  background: #ffdfdf;
}
</style>
