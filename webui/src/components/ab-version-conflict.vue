<script lang="ts" setup>
import type { SlotMember, VersionConflict } from '#/episode-version';
import {
  type ConflictDecision,
  type ConflictDecisionKind,
  type ConflictRun,
  allows,
  conflictBlocks,
} from '@/utils/conflict-batch';
import {
  formatFileSize,
  formatLocalTime,
  normalizeEpisodeKey,
} from '@/utils/episode-versions';

const props = defineProps<{
  conflict: VersionConflict;
  decision: ConflictDecision | null;
  run: ConflictRun | null;
  locked: boolean;
}>();

const emit = defineEmits<{ (e: 'decide', decision: ConflictDecision): void }>();

type FooterKind = Extract<
  ConflictDecisionKind,
  'keep_both' | 'recheck' | 'reparse' | 'assign_episode' | 'dismiss'
>;

const FOOTER_ORDER: readonly FooterKind[] = [
  'reparse',
  'assign_episode',
  'dismiss',
  'keep_both',
  'recheck',
];

const { t, returnUserLangText } = useMyI18n();

const showFiles = ref(false);
const showAssign = ref(false);
const assignMemberId = ref<number | null>(null);
const assignInput = ref('');
const assignTouched = ref(false);

const parseReason = computed(() => props.conflict.hold_kind === 'parse');
const many = computed(() => props.conflict.held.length > 1);
/** The releases an episode can be assigned to. */
const assignable = computed(() =>
  props.conflict.held.filter((m) =>
    allows(props.conflict, 'assign_episode', [m])
  )
);
const footerKinds = computed(() =>
  FOOTER_ORDER.filter((kind) =>
    kind === 'assign_episode'
      ? assignable.value.length > 0
      : allows(props.conflict, kind)
  )
);
const blocks = computed(() => conflictBlocks(props.conflict));
const assignKey = computed(() => normalizeEpisodeKey(assignInput.value));

const summary = computed(() =>
  t(`versions.reason_summary.${props.conflict.reason}`, {
    count: props.conflict.held.length,
    episode: props.conflict.episode_label,
    name: props.conflict.official_name,
  })
);
const why = computed(() =>
  parseReason.value
    ? t('versions.reason_why.parse')
    : t(`versions.reason_why.${props.conflict.reason}`)
);
const rightChip = computed(() => {
  switch (props.conflict.reason) {
    case 'pre_existing':
      return t('versions.side.newer');
    case 'pinned_before':
      return t('versions.side.pinned_before');
    default:
      return t('versions.side.other');
  }
});

function memberName(member: SlotMember | null) {
  return member
    ? `${member.group_name} · ${member.label}`
    : t('versions.center.empty_label');
}

const keepLeftLabel = computed(() =>
  t(`versions.action.keep_left${many.value ? '_many' : ''}`, {
    count: props.conflict.held.length,
  })
);

function footerLabel(kind: FooterKind) {
  if (kind === 'keep_both' && many.value) return t('versions.action.keep_all');
  return t(`versions.action.${kind}`);
}

const keepsLeft = computed(() => props.decision?.kind === 'keep_current');

function picksRight(member: SlotMember) {
  return (
    props.decision?.kind === 'use_this' &&
    props.decision.memberId === member.member_id
  );
}

function picks(kind: FooterKind) {
  return props.decision?.kind === kind;
}

const pickedText = computed(() => {
  const decision = props.decision;
  if (!decision) return '';
  switch (decision.kind) {
    case 'keep_current':
      return t('versions.picked.keep_current');
    case 'use_this':
      return t('versions.picked.use_this', {
        name: memberName(
          props.conflict.held.find((m) => m.member_id === decision.memberId) ??
            null
        ),
      });
    case 'assign_episode':
      return t('versions.picked.assign_episode', {
        episode: decision.episodeKey,
      });
    case 'keep_both':
      return t(`versions.picked.${many.value ? 'keep_all' : 'keep_both'}`);
    case 'reparse':
    case 'dismiss':
    case 'recheck':
      return t(`versions.picked.${decision.kind}`);
    default: {
      const _exhaustive: never = decision;
      return _exhaustive;
    }
  }
});

const runText = computed(() => {
  const run = props.run;
  if (!run) return '';
  switch (run.phase) {
    case 'queued':
    case 'running':
      return t(`versions.run.${run.phase}`);
    case 'done':
      return run.reply
        ? `${t('versions.run.done')} · ${run.reply}`
        : t('versions.run.done');
    case 'failed':
      return t('versions.run.failed', {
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
});

function pickFooter(kind: FooterKind) {
  switch (kind) {
    case 'assign_episode':
      if (props.decision?.kind === 'assign_episode') {
        emit('decide', props.decision);
        return;
      }
      assignMemberId.value = assignable.value[0]?.member_id ?? null;
      assignInput.value = '';
      assignTouched.value = false;
      showAssign.value = !showAssign.value;
      return;
    case 'keep_both':
    case 'recheck':
    case 'reparse':
    case 'dismiss':
      showAssign.value = false;
      emit('decide', { kind });
      return;
    default: {
      const _exhaustive: never = kind;
      return _exhaustive;
    }
  }
}

function submitAssign() {
  assignTouched.value = true;
  const key = assignKey.value;
  if (key === null || assignMemberId.value === null) return;
  emit('decide', {
    kind: 'assign_episode',
    memberId: assignMemberId.value,
    episodeKey: key,
  });
  showAssign.value = false;
}
</script>

<template>
  <article
    class="vs-conflict"
    :class="{
      'vs-conflict--parse': parseReason,
      'vs-conflict--picked': decision !== null,
      [`vs-conflict--${run?.phase}`]: run !== null,
    }"
    :data-testid="`conflict-${conflict.slot_id}-${conflict.reason}`"
  >
    <header class="vs-conflict__head">
      <div>
        <span class="vs-conflict__title">{{ conflict.bangumi_title }}</span>
        <span class="vs-conflict__episode">{{ conflict.episode_label }}</span>
      </div>
      <span class="vs-chip vs-chip--warn">
        {{ $t(`versions.reason.${conflict.reason}`) }}
      </span>
    </header>

    <p class="vs-conflict__summary">{{ summary }}</p>

    <div class="vs-conflict__why">
      <strong>{{ $t('versions.center.why') }}</strong>
      {{ why }}
    </div>

    <template v-if="parseReason">
      <button
        type="button"
        class="vs-conflict__toggle"
        @click="showFiles = !showFiles"
      >
        {{ showFiles ? '▾' : '▸' }}
        {{
          showFiles
            ? $t('versions.center.hide_files')
            : $t('versions.center.show_files', { count: conflict.held.length })
        }}
      </button>
      <ul v-if="showFiles" class="vs-conflict__files">
        <li v-for="member in conflict.held" :key="member.member_id">
          <span class="vs-conflict__file-label">{{ member.label }}</span>
          <span class="vs-conflict__file-name">{{ member.torrent_name }}</span>
        </li>
      </ul>
    </template>

    <div v-else class="vs-conflict__compare">
      <div
        class="vs-side vs-side--left"
        :class="{ 'vs-side--picked': keepsLeft }"
        data-testid="side-left"
      >
        <span class="vs-chip vs-chip--auto">{{
          $t('versions.side.current')
        }}</span>
        <template v-if="conflict.active">
          <strong class="vs-side__name">{{
            memberName(conflict.active)
          }}</strong>
          <div class="vs-conflict__file-name">
            {{ conflict.active.torrent_name }}
          </div>
          <div class="vs-conflict__meta">
            {{ formatLocalTime(conflict.active.first_seen_at) }} ·
            {{ formatFileSize(conflict.active.file_size) }}
          </div>
        </template>
        <div v-else class="vs-conflict__meta">
          {{ $t('versions.center.current_none') }}
        </div>
        <button
          v-if="allows(conflict, 'keep_current')"
          type="button"
          class="vs-btn vs-btn--small vs-side__pick"
          :class="keepsLeft ? 'vs-btn--primary' : 'vs-btn--ghost'"
          data-action="keep_current"
          :aria-pressed="keepsLeft"
          :disabled="locked"
          @click="emit('decide', { kind: 'keep_current' })"
        >
          <span v-if="keepsLeft">✓</span>
          {{ keepLeftLabel }}
        </button>
      </div>

      <div
        v-for="member in conflict.held"
        :key="member.member_id"
        class="vs-side vs-side--right"
        :class="{ 'vs-side--picked': picksRight(member) }"
        :data-testid="`held-${member.member_id}`"
      >
        <span class="vs-chip vs-chip--notify">{{ rightChip }}</span>
        <strong class="vs-side__name">{{ memberName(member) }}</strong>
        <div class="vs-conflict__file-name">{{ member.torrent_name }}</div>
        <div class="vs-conflict__meta">
          {{ formatLocalTime(member.first_seen_at) }} ·
          {{ formatFileSize(member.file_size) }}
        </div>
        <button
          v-if="allows(conflict, 'use_this', [member])"
          type="button"
          class="vs-btn vs-btn--small vs-side__pick"
          :class="picksRight(member) ? 'vs-btn--primary' : 'vs-btn--ghost'"
          data-action="use_this"
          :data-member="member.member_id"
          :aria-pressed="picksRight(member)"
          :disabled="locked"
          @click="
            emit('decide', { kind: 'use_this', memberId: member.member_id })
          "
        >
          <span v-if="picksRight(member)">✓</span>
          {{ $t('versions.action.use_right') }}
        </button>
      </div>
    </div>

    <p
      v-for="block in blocks"
      :key="block"
      class="vs-conflict__blocked"
      data-testid="conflict-blocked"
    >
      ⛔ {{ $t(`versions.blocked.${block}`) }}
    </p>

    <div class="vs-conflict__footer">
      <button
        v-for="kind in footerKinds"
        :key="kind"
        type="button"
        class="vs-btn vs-btn--small"
        :class="picks(kind) ? 'vs-btn--primary' : 'vs-btn--ghost'"
        :data-action="kind"
        :aria-pressed="picks(kind)"
        :disabled="locked"
        @click="pickFooter(kind)"
      >
        <span v-if="picks(kind)">✓</span>
        {{ footerLabel(kind) }}
      </button>
      <span v-if="!conflict.removes_files" class="vs-conflict__lock">
        🔒 {{ $t('versions.center.no_delete_note') }}
      </span>
      <span
        v-if="run"
        class="vs-conflict__status"
        :class="`vs-conflict__status--${run.phase}`"
        data-testid="conflict-run"
      >
        {{ runText }}
      </span>
      <span
        v-else-if="decision"
        class="vs-conflict__status vs-conflict__status--picked"
        data-testid="conflict-picked"
      >
        {{ pickedText }}
      </span>
    </div>

    <form
      v-if="showAssign"
      class="vs-assign"
      data-testid="assign-form"
      @submit.prevent="submitAssign"
    >
      <div v-if="many" class="vs-assign__choices">
        <span class="vs-assign__label">{{ $t('versions.assign.file') }}</span>
        <label
          v-for="member in assignable"
          :key="member.member_id"
          class="vs-assign__choice"
        >
          <input
            v-model="assignMemberId"
            type="radio"
            :name="`assign-${conflict.slot_id}`"
            :value="member.member_id"
          />
          <span class="vs-conflict__file-name">{{ member.torrent_name }}</span>
        </label>
      </div>
      <label class="vs-assign__label" :for="`assign-${conflict.slot_id}-key`">
        {{ $t('versions.assign.episode') }}
      </label>
      <div class="vs-assign__row">
        <input
          :id="`assign-${conflict.slot_id}-key`"
          v-model="assignInput"
          ab-input
          class="vs-assign__input"
          data-testid="assign-episode-input"
          :placeholder="$t('versions.assign.placeholder')"
        />
        <button
          type="submit"
          class="vs-btn vs-btn--primary vs-btn--small"
          data-testid="assign-submit"
        >
          {{ $t('versions.assign.confirm') }}
        </button>
      </div>
      <div
        v-if="assignTouched && assignKey === null"
        class="vs-assign__error"
        data-testid="assign-invalid"
      >
        {{ $t('versions.assign.invalid') }}
      </div>
      <p class="vs-assign__hint">{{ $t('versions.assign.hint') }}</p>
    </form>
  </article>
</template>

<style scoped lang="scss">
.vs-conflict {
  display: flex;
  flex-direction: column;
  gap: 10px;
  padding: 14px 16px;
  border-radius: 10px;
  background: #fff;
  border: 1px solid #ececf3;
  border-left: 4px solid #943c61;
  text-align: left;
  transition:
    border-color 0.2s ease,
    box-shadow 0.2s ease;
}

.vs-conflict--picked {
  border-color: #9a87d6;
  border-left-color: #4e3c94;
}

.vs-conflict--done {
  border-left-color: #2f8a4c;
}

.vs-conflict--failed {
  border-left-color: #ca0e0e;
}

.vs-conflict__head {
  display: flex;
  justify-content: space-between;
  align-items: flex-start;
  gap: 10px;
}

.vs-conflict__title {
  font-size: 15px;
  font-weight: 700;
  margin-right: 8px;
}

.vs-conflict__episode {
  font-size: 13px;
  color: #5b5670;
}

.vs-conflict__summary {
  font-size: 13px;
  color: #1f1a33;
}

.vs-conflict__why {
  padding: 10px 12px;
  border-radius: 8px;
  background: #f7f7fa;
  font-size: 12px;
  line-height: 1.7;
  color: #3f3b50;
}

.vs-conflict__blocked {
  font-size: 12px;
  line-height: 1.6;
  color: #a76e18;
}

.vs-conflict__toggle {
  align-self: flex-start;
  font-size: 12px;
  color: #4e3c94;
  background: transparent;
  cursor: pointer;
}

.vs-conflict__files {
  display: flex;
  flex-direction: column;
  gap: 4px;
  padding-left: 12px;

  li {
    display: flex;
    gap: 8px;
    font-size: 12px;
  }
}

.vs-conflict__file-label {
  flex-shrink: 0;
  font-weight: 600;
}

.vs-conflict__file-name {
  font-family: var(--font-mono, monospace);
  font-size: 11px;
  color: #5b5670;
  word-break: break-all;
}

.vs-conflict__compare {
  display: grid;
  grid-template-columns: repeat(auto-fit, minmax(240px, 1fr));
  gap: 10px;
}

.vs-side {
  display: flex;
  flex-direction: column;
  align-items: flex-start;
  gap: 4px;
  min-width: 0;
  padding: 10px 12px;
  border-radius: 8px;
  border: 2px solid #ececf3;
  font-size: 13px;
  transition:
    border-color 0.2s ease,
    background 0.2s ease;
}

.vs-side--picked {
  border-color: #4e3c94;
  background: #f7f4fd;
}

.vs-side__name {
  word-break: break-word;
}

.vs-side__pick {
  margin-top: auto;
  white-space: normal;
  text-align: left;
  min-height: 28px;
  padding-top: 4px;
  padding-bottom: 4px;
}

.vs-conflict__meta {
  font-size: 11px;
  color: #8a879a;
}

.vs-conflict__footer {
  display: flex;
  flex-wrap: wrap;
  align-items: center;
  gap: 8px;
  padding-top: 8px;
  border-top: 1px dashed #ececf3;
}

.vs-conflict__lock {
  font-size: 12px;
  color: #797979;
}

.vs-conflict__status {
  margin-left: auto;
  padding: 2px 10px;
  border-radius: 999px;
  font-size: 12px;
  font-weight: 600;
}

.vs-conflict__status--picked {
  color: #4e3c94;
  background: #f2eefb;
}

.vs-conflict__status--queued,
.vs-conflict__status--running {
  color: #a76e18;
  background: #fff4db;
}

.vs-conflict__status--done {
  color: #104931;
  background: #e5f4e0;
}

.vs-conflict__status--failed {
  color: #892f2f;
  background: #ffdfdf;
}

.vs-assign {
  display: flex;
  flex-direction: column;
  gap: 6px;
  padding: 10px 12px;
  border-radius: 8px;
  background: #f7f7fa;
  font-size: 13px;
}

.vs-assign__label {
  font-weight: 700;
}

.vs-assign__choices {
  display: flex;
  flex-direction: column;
  gap: 6px;
}

.vs-assign__choice,
.vs-assign__row {
  display: flex;
  align-items: center;
  gap: 8px;
}

.vs-assign__input {
  flex: 1;
  min-width: 0;
}

.vs-assign__error {
  color: #ca0e0e;
  font-size: 12px;
}

.vs-assign__hint {
  font-size: 12px;
  color: #5b5670;
}
</style>
