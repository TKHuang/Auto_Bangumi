<script lang="ts" setup>
import type {
  ReplacedFileAction,
  ResolveAction,
  ResolveRequest,
  ResolveResult,
  SlotMember,
  VersionConflict,
} from '#/episode-version';
import { formatFileSize, formatLocalTime } from '@/utils/episode-versions';

const props = defineProps<{
  conflict: VersionConflict;
  replacedAction: ReplacedFileAction;
}>();

const emit = defineEmits<{ (e: 'resolved'): void }>();

type GroupAction = Extract<
  ResolveAction,
  'reparse' | 'dismiss' | 'assign_episode'
>;
type MemberAction = Extract<
  ResolveAction,
  'keep_current' | 'use_this' | 'keep_both' | 'recheck'
>;

const GROUP_ACTIONS: readonly ResolveAction[] = [
  'reparse',
  'assign_episode',
  'dismiss',
];

function isGroupAction(action: ResolveAction): action is GroupAction {
  return GROUP_ACTIONS.includes(action);
}

function isMemberAction(action: ResolveAction): action is MemberAction {
  return !isGroupAction(action);
}

const { t, returnUserLangText, returnUserLangMsg } = useMyI18n();
const message = useMessage();

const busy = ref(false);
const showFiles = ref(false);
const keepCurrentTarget = ref<SlotMember | null>(null);
const showKeepCurrent = ref(false);
const useThisTarget = ref<SlotMember | null>(null);
const showUseThis = ref(false);
const showAssign = ref(false);
const assignMemberId = ref<number | null>(null);
const assignInput = ref('');
const assignTouched = ref(false);

const parseReason = computed(() => isParseHoldReason(props.conflict.reason));
const actions = computed(() => orderedActions(props.conflict.actions));
const groupActions = computed(() => actions.value.filter(isGroupAction));
const memberActions = computed(() => actions.value.filter(isMemberAction));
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

function actionLabel(action: ResolveAction) {
  if (action === 'keep_current') {
    return t(`versions.action.keep_current_${props.replacedAction}`);
  }
  return t(`versions.action.${action}`);
}

function errorText(err: unknown) {
  const error = toVersionApiError(err);
  return (
    returnUserLangText({ en: error.msg_en, 'zh-CN': error.msg_zh }) ||
    t('notify.update_failed')
  );
}

function successText(reply: ResolveResult) {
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
  return returnUserLangMsg(reply);
}

async function resolve(request: ResolveRequest) {
  busy.value = true;
  try {
    const reply = await apiEpisodeVersions.resolveConflict(
      props.conflict.slot_id,
      request
    );
    const text = successText(reply);
    if (text) message.success(text);
    emit('resolved');
  } catch (err) {
    const { errorType } = toVersionApiError(err);
    if (errorType !== null && STALE_ERRORS.has(errorType)) {
      message.warning(t('versions.stale'));
      emit('resolved');
    } else {
      message.error(errorText(err));
    }
  } finally {
    busy.value = false;
    showKeepCurrent.value = false;
    showUseThis.value = false;
    showAssign.value = false;
  }
}

function runGroupAction(action: GroupAction) {
  switch (action) {
    case 'reparse':
    case 'dismiss':
      resolve({ action });
      return;
    case 'assign_episode':
      assignMemberId.value = props.conflict.held[0]?.member_id ?? null;
      assignInput.value = '';
      assignTouched.value = false;
      showAssign.value = true;
      return;
    default: {
      const _exhaustive: never = action;
      return _exhaustive;
    }
  }
}

function runMemberAction(action: MemberAction, member: SlotMember) {
  switch (action) {
    case 'keep_current':
      keepCurrentTarget.value = member;
      showKeepCurrent.value = true;
      return;
    case 'use_this':
      useThisTarget.value = member;
      showUseThis.value = true;
      return;
    case 'keep_both':
    case 'recheck':
      resolve({ action, member_id: member.member_id });
      return;
    default: {
      const _exhaustive: never = action;
      return _exhaustive;
    }
  }
}

function submitAssign() {
  assignTouched.value = true;
  const key = assignKey.value;
  if (key === null || assignMemberId.value === null) return;
  resolve({
    action: 'assign_episode',
    member_id: assignMemberId.value,
    episode_key: key,
  });
}
</script>

<template>
  <article
    class="vs-conflict"
    :class="{ 'vs-conflict--parse': parseReason }"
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
      <div class="vs-conflict__card">
        <span class="vs-chip vs-chip--auto">{{
          $t('versions.center.current')
        }}</span>
        <template v-if="conflict.active">
          <strong
            >{{ conflict.active.group_name }} ·
            {{ conflict.active.label }}</strong
          >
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
      </div>
      <div
        v-for="member in conflict.held"
        :key="member.member_id"
        class="vs-conflict__card"
        :data-testid="`held-${member.member_id}`"
      >
        <span class="vs-chip vs-chip--notify">{{
          $t('versions.center.other')
        }}</span>
        <strong>{{ member.group_name }} · {{ member.label }}</strong>
        <div class="vs-conflict__file-name">{{ member.torrent_name }}</div>
        <div class="vs-conflict__meta">
          {{ formatLocalTime(member.first_seen_at) }} ·
          {{ formatFileSize(member.file_size) }}
        </div>
        <div v-if="memberActions.length > 0" class="vs-conflict__actions">
          <button
            v-for="action in memberActions"
            :key="action"
            type="button"
            class="vs-btn vs-btn--small"
            :class="
              action === memberActions[0] ? 'vs-btn--primary' : 'vs-btn--ghost'
            "
            :data-action="action"
            :disabled="busy"
            @click="runMemberAction(action, member)"
          >
            {{ actionLabel(action) }}
          </button>
        </div>
      </div>
    </div>

    <div
      v-if="groupActions.length > 0 || !conflict.removes_files"
      class="vs-conflict__actions"
    >
      <button
        v-for="(action, index) in groupActions"
        :key="action"
        type="button"
        class="vs-btn vs-btn--small"
        :class="index === 0 ? 'vs-btn--primary' : 'vs-btn--ghost'"
        :data-action="action"
        :disabled="busy"
        @click="runGroupAction(action)"
      >
        {{ actionLabel(action) }}
      </button>
      <span v-if="!conflict.removes_files" class="vs-conflict__lock">
        🔒 {{ $t('versions.center.no_delete_note') }}
      </span>
    </div>

    <ab-popup
      v-model:show="showKeepCurrent"
      :title="$t('versions.keep_current.title')"
      css="w-460 max-w-90vw"
      :escape-close="!busy"
    >
      <div
        v-if="keepCurrentTarget"
        class="vs-modal"
        data-testid="keep-current-confirm"
      >
        <p>
          {{
            $t('versions.keep_current.body', {
              current: conflict.active?.label ?? '',
            })
          }}
        </p>
        <p
          class="vs-modal__note"
          :class="{ 'vs-modal__note--warn': replacedAction === 'delete' }"
        >
          {{
            $t(`versions.keep_current.${replacedAction}`, {
              other: `${keepCurrentTarget.group_name} · ${keepCurrentTarget.label}`,
              name: keepCurrentTarget.torrent_name,
            })
          }}
        </p>
        <div class="vs-modal__actions">
          <button
            type="button"
            class="vs-btn vs-btn--ghost"
            :disabled="busy"
            @click="showKeepCurrent = false"
          >
            {{ $t('versions.confirm.cancel') }}
          </button>
          <button
            type="button"
            class="vs-btn"
            :class="
              replacedAction === 'delete' ? 'vs-btn--warn' : 'vs-btn--primary'
            "
            data-testid="keep-current-submit"
            :disabled="busy"
            @click="
              resolve({
                action: 'keep_current',
                member_id: keepCurrentTarget.member_id,
              })
            "
          >
            {{ $t('versions.keep_current.confirm') }}
          </button>
        </div>
      </div>
    </ab-popup>

    <ab-version-switch-confirm
      v-if="useThisTarget"
      v-model:show="showUseThis"
      :episode-label="conflict.episode_label"
      :official-name="conflict.official_name"
      :from-label="conflict.active?.label ?? null"
      :to-label="`${useThisTarget.group_name} · ${useThisTarget.label}`"
      :to-size="useThisTarget.file_size"
      :needs-download="useThisTarget.file_state !== 'ready'"
      :replaced-action="replacedAction"
      :busy="busy"
      @confirm="
        resolve({ action: 'use_this', member_id: useThisTarget.member_id })
      "
    />

    <ab-popup
      v-model:show="showAssign"
      :title="$t('versions.assign.title')"
      css="w-460 max-w-90vw"
      :escape-close="!busy"
    >
      <form
        class="vs-modal"
        data-testid="assign-form"
        @submit.prevent="submitAssign"
      >
        <label class="vs-modal__label">{{ $t('versions.assign.file') }}</label>
        <div class="vs-modal__choices">
          <label
            v-for="member in conflict.held"
            :key="member.member_id"
            class="vs-modal__choice"
          >
            <input
              v-model="assignMemberId"
              type="radio"
              name="assign-member"
              :value="member.member_id"
            />
            <span class="vs-conflict__file-name">{{
              member.torrent_name
            }}</span>
          </label>
        </div>
        <label class="vs-modal__label" for="assign-episode">
          {{ $t('versions.assign.episode') }}
        </label>
        <input
          id="assign-episode"
          v-model="assignInput"
          ab-input
          class="vs-modal__input"
          data-testid="assign-episode-input"
          :placeholder="$t('versions.assign.placeholder')"
        />
        <div
          v-if="assignTouched && assignKey === null"
          class="vs-modal__error"
          data-testid="assign-invalid"
        >
          {{ $t('versions.assign.invalid') }}
        </div>
        <p class="vs-modal__note">{{ $t('versions.assign.hint') }}</p>
        <div class="vs-modal__actions">
          <button
            type="button"
            class="vs-btn vs-btn--ghost"
            :disabled="busy"
            @click="showAssign = false"
          >
            {{ $t('versions.confirm.cancel') }}
          </button>
          <button
            type="submit"
            class="vs-btn vs-btn--primary"
            data-testid="assign-submit"
            :disabled="busy"
          >
            {{ $t('versions.assign.confirm') }}
          </button>
        </div>
      </form>
    </ab-popup>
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

.vs-conflict__card {
  display: flex;
  flex-direction: column;
  align-items: flex-start;
  gap: 4px;
  padding: 10px 12px;
  border-radius: 8px;
  border: 1px solid #ececf3;
  font-size: 13px;
}

.vs-conflict__meta {
  font-size: 11px;
  color: #8a879a;
}

.vs-conflict__actions {
  display: flex;
  flex-wrap: wrap;
  align-items: center;
  gap: 8px;
  margin-top: 4px;
}

.vs-conflict__lock {
  font-size: 12px;
  color: #797979;
}

.vs-modal {
  display: flex;
  flex-direction: column;
  gap: 10px;
  font-size: 13px;
  text-align: left;
}

.vs-modal__note {
  padding: 10px 12px;
  border-radius: 8px;
  background: #f2eefb;
  color: #4e3c94;
  font-size: 12px;
  line-height: 1.6;
}

.vs-modal__note--warn {
  background: #ffdfdf;
  color: #892f2f;
  font-weight: 600;
}

.vs-modal__label {
  font-weight: 700;
}

.vs-modal__choices {
  display: flex;
  flex-direction: column;
  gap: 6px;
}

.vs-modal__choice {
  display: flex;
  align-items: center;
  gap: 8px;
}

.vs-modal__input {
  width: 100%;
}

.vs-modal__error {
  color: #ca0e0e;
  font-size: 12px;
}

.vs-modal__actions {
  display: flex;
  justify-content: flex-end;
  gap: 12px;
}
</style>
