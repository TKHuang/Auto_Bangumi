<script lang="ts" setup>
import type { LedgerMember } from '#/ledger';
import LedgerFile from './ledger-file.vue';
import LedgerLegacy from './ledger-legacy.vue';
import LedgerReply from './ledger-reply.vue';
import { apiLedger } from '@/api/ledger';
import {
  type EpisodeEntry,
  type EpisodePick,
  type MemberAction,
  blockReason,
  fillBlock,
  fillOffered,
  fillSubtitles,
  keptOver,
  memberFileName,
  officialNote,
} from '@/utils/ledger';
import { formatLocalTime } from '@/utils/episode-versions';

const props = withDefaults(
  defineProps<{
    entry: EpisodeEntry;
    /** `new` shows releases waiting for a decision, `shelf` the kept ones. */
    view: 'new' | 'shelf' | 'all';
    pick?: EpisodePick | null;
    locked?: boolean;
    oldSwapSlots?: ReadonlySet<number>;
    /** The episode's op stopped and is listed under what needs the owner. */
    stopped?: boolean;
    /** Name the show in the title (the card stands outside its show's list). */
    withShow?: boolean;
  }>(),
  {
    pick: null,
    locked: false,
    oldSwapSlots: () => new Set<number>(),
    stopped: false,
    withShow: false,
  }
);

const emit = defineEmits<{
  (e: 'choose', memberId: number, action: MemberAction): void;
  (e: 'keep'): void;
  (e: 'attention'): void;
  /** The episode's legacy video was looked at or bound. */
  (e: 'changed'): void;
}>();

const { t } = useMyI18n();
const message = useMessage();
const store = useLedgerStore();

const episode = computed(() => props.entry.episode);
const note = computed(() => officialNote(episode.value, props.oldSwapSlots));
const awaiting = computed(() =>
  props.view === 'shelf' ? [] : episode.value.awaiting
);
const shelf = computed(() => (props.view === 'new' ? [] : episode.value.shelf));
const setAside = computed(() =>
  props.view === 'new' ? [] : episode.value.set_aside
);
const rejected = computed(() =>
  props.view === 'new' ? [] : episode.value.rejected
);
const picked = computed(
  () =>
    props.pick !== null &&
    (props.pick.keep || Object.keys(props.pick.members).length > 0)
);

function chosen(member: LedgerMember, action: MemberAction) {
  return props.pick?.members[member.member_id] === action;
}

function blocked(member: LedgerMember, action: MemberAction) {
  return blockReason(episode.value, member, action);
}

function disabled(member: LedgerMember, action: MemberAction) {
  return props.locked || blocked(member, action) !== null;
}

function why(member: LedgerMember, action: MemberAction) {
  const reason = blocked(member, action);
  return reason ? t(`ledger.blocked.${reason}`) : undefined;
}

/** Shelving is offered where it can run: the official video is the ledger's. */
function shelvable(member: LedgerMember) {
  return member.extra_cut === true || blocked(member, 'shelve') === null;
}

/**
 * What the owner can do about an old episode a new release waits for, in
 * plain words: fill its empty place, or answer the release itself.
 */
const whatNow = computed(() => {
  if (props.view === 'shelf' || props.stopped || episode.value.busy) {
    return null;
  }
  if (!episode.value.legacy_binding || awaiting.value.length === 0) return null;
  return fillOffered(episode.value) ? 'fill' : 'decide';
});

/** A reason that is not already said by the episode's own notice. */
function ownBlock(member: LedgerMember) {
  const reason = blocked(member, 'reject');
  return reason === 'legacy_file' || reason === 'no_file' ? reason : null;
}

/** The waiting release the owner is asked about before it fills the official place. */
const filling = ref<number | null>(null);
const fillKey = computed(() => `legacy:fill:${episode.value.slot_id}`);
const fillRun = computed(() => store.replies[fillKey.value]);
const canFill = computed(() => fillOffered(episode.value));
watch(
  () =>
    `${episode.value.slot_version}:${episode.value.legacy_binding?.audit?.fingerprint}`,
  () => (filling.value = null)
);
onDeactivated(() => (filling.value = null));

function fillDisabled(member: LedgerMember) {
  return (
    props.locked ||
    fillRun.value?.phase === 'running' ||
    fillBlock(episode.value, member) !== null
  );
}

function fillWhy(member: LedgerMember) {
  const reason = fillBlock(episode.value, member);
  if (!reason) return undefined;
  if (reason === 'old_subtitle') {
    return t('ledger.fill.old_subtitle', {
      names: fillSubtitles(episode.value).join(', '),
    });
  }
  return t(
    reason === 'other_video'
      ? 'ledger.fill.other_video'
      : `ledger.blocked.${reason}`
  );
}

async function fill(member: LedgerMember) {
  const binding = episode.value.legacy_binding;
  if (!binding?.audit) return;
  const body = {
    member_id: member.member_id,
    shown_active_member_id: binding.member_id,
    fingerprint: binding.audit.fingerprint,
    shown_slot_version: episode.value.slot_version,
  };
  filling.value = null;
  const answer = await store.act(fillKey.value, () =>
    apiLedger.fillLegacy(episode.value.slot_id, body)
  );
  if (answer?.result === 'done') {
    const others = answer.followups ?? [];
    const left = others.filter((f) => f.result !== 'done').length;
    if (left > 0)
      message.warning(t('ledger.fill.left_waiting', { count: left }));
    else if (others.length > 0) message.success(t('ledger.fill.done_shelved'));
    else message.success(t('ledger.fill.done'));
  }
  emit('changed');
}

const outcome = computed(() => {
  const pick = props.pick;
  if (!pick) return [];
  const current = memberFileName(episode.value.active) ?? t('ledger.no_video');
  const lines: string[] = [];
  for (const member of keptOver(episode.value, pick)) {
    const target = memberFileName(member) ?? '';
    lines.push(t('ledger.will.keep_over', { current, target }));
  }
  const all = [
    ...episode.value.awaiting,
    ...episode.value.set_aside,
    ...episode.value.shelf,
    ...episode.value.rejected,
  ];
  for (const [id, action] of Object.entries(pick.members)) {
    const member = all.find((m) => m.member_id === Number(id));
    if (!member) continue;
    const target = memberFileName(member) ?? '';
    const shelved = episode.value.shelf.includes(member);
    const key =
      action === 'reject' ? (shelved ? 'reject_shelf' : 'reject') : action;
    lines.push(t(`ledger.will.${key}`, { current, target }));
  }
  return lines;
});
</script>

<template>
  <article
    class="lg-card"
    :class="{ 'lg-card--picked': picked }"
    :data-testid="`episode-${episode.slot_id}`"
  >
    <header class="lg-card__head">
      <h3 class="lg-card__title">
        <template v-if="withShow">{{ entry.show.title }}</template>
        {{ episode.label }}
        <span class="lg-card__sub">{{ episode.official_name }}</span>
      </h3>
      <span v-if="stopped" class="vs-chip vs-chip--warn">
        {{ $t('ledger.state.stopped') }}
      </span>
      <span v-else-if="episode.busy" class="vs-chip vs-chip--swapping">
        {{ $t('ledger.state.busy') }}
      </span>
    </header>

    <div v-if="stopped" class="lg-note lg-note--warn">
      {{ $t('ledger.episode.stopped') }}
      <button type="button" class="lg-link" @click="emit('attention')">
        {{ $t('ledger.go_attention') }}
      </button>
    </div>
    <div v-else-if="episode.busy" class="lg-note">
      {{ $t('ledger.episode.busy') }}
    </div>
    <div
      v-else-if="note && !whatNow"
      class="lg-note lg-note--warn"
      data-testid="official-note"
    >
      {{ $t(`ledger.official_note.${note}`) }}
    </div>
    <div
      v-if="whatNow"
      class="lg-note lg-note--guide"
      :data-testid="`what-now-${whatNow}`"
    >
      {{ $t(`ledger.legacy.what_now.${whatNow}`) }}
    </div>

    <div class="lg-row lg-row--current">
      <div class="lg-row__label">
        {{ $t(episode.busy ? 'ledger.last_current' : 'ledger.current') }}
      </div>
      <LedgerFile v-if="episode.active" :member="episode.active" />
      <div v-else class="lg-file lg-file__meta">
        {{ $t('ledger.no_video') }}
      </div>
      <div v-if="awaiting.length > 0" class="lg-row__actions">
        <button
          type="button"
          class="lg-choice"
          :class="{ 'lg-choice--on': pick?.keep }"
          :aria-pressed="pick?.keep === true"
          :disabled="locked || episode.busy"
          data-testid="keep-current"
          @click="emit('keep')"
        >
          {{ $t('ledger.action.keep') }}
        </button>
      </div>
    </div>

    <LedgerLegacy
      v-if="!stopped"
      :episode="episode"
      :locked="locked"
      @changed="emit('changed')"
    />

    <div
      v-if="episode.legacy_subtitles"
      class="lg-note lg-note--warn"
      data-testid="legacy-subtitles"
    >
      <div>
        {{
          $t(
            episode.legacy_subtitles.official
              ? 'ledger.legacy.old_subtitles.before'
              : 'ledger.legacy.old_subtitles.after'
          )
        }}
      </div>
      <ul class="lg-list">
        <li v-for="file in episode.legacy_subtitles.files" :key="file.file_id">
          <span class="lg-file__name">{{ file.name }}</span>
          <span class="lg-file__meta">ID {{ file.file_id }}</span>
        </li>
      </ul>
      <div class="lg-file__meta">
        {{
          $t('ledger.legacy.old_subtitles.seen', {
            time: formatLocalTime(episode.legacy_subtitles.audited_at),
            path: episode.legacy_subtitles.season_path ?? '—',
          })
        }}
      </div>
    </div>

    <div
      v-for="member in awaiting"
      :key="member.member_id"
      class="lg-row"
      :data-testid="`awaiting-${member.member_id}`"
    >
      <div
        class="lg-row__label"
        :class="
          member.extra_cut ? 'lg-row__label--extra' : 'lg-row__label--new'
        "
      >
        {{
          $t(member.extra_cut ? 'ledger.extra_cut.label' : 'ledger.new_release')
        }}
      </div>
      <LedgerFile :member="member" />
      <div class="lg-row__actions">
        <button
          v-if="shelvable(member)"
          type="button"
          class="lg-choice"
          :class="{ 'lg-choice--on': chosen(member, 'shelve') }"
          :aria-pressed="chosen(member, 'shelve')"
          :disabled="disabled(member, 'shelve')"
          :title="why(member, 'shelve')"
          data-testid="pick-shelve"
          @click="emit('choose', member.member_id, 'shelve')"
        >
          {{ $t('ledger.action.shelve') }}
        </button>
        <button
          type="button"
          class="lg-choice"
          :class="{ 'lg-choice--on': chosen(member, 'replace') }"
          :aria-pressed="chosen(member, 'replace')"
          :disabled="disabled(member, 'replace')"
          :title="why(member, 'replace')"
          data-testid="pick-replace"
          @click="emit('choose', member.member_id, 'replace')"
        >
          {{ $t('ledger.action.replace') }}
        </button>
        <button
          v-if="canFill"
          type="button"
          class="lg-choice"
          :disabled="fillDisabled(member)"
          :title="fillWhy(member)"
          data-testid="pick-fill"
          @click="filling = member.member_id"
        >
          {{ $t('ledger.action.fill') }}
        </button>
        <button
          type="button"
          class="lg-choice lg-choice--danger"
          :class="{ 'lg-choice--on': chosen(member, 'reject') }"
          :aria-pressed="chosen(member, 'reject')"
          :disabled="disabled(member, 'reject')"
          :title="why(member, 'reject')"
          data-testid="pick-reject"
          @click="emit('choose', member.member_id, 'reject')"
        >
          {{ $t('ledger.action.reject') }}
        </button>
      </div>
      <div
        v-if="filling === member.member_id"
        class="lg-note lg-note--warn lg-row__ask"
        data-testid="fill-asking"
      >
        <div>
          {{
            $t('ledger.fill.ask', {
              file: memberFileName(member),
              episode: episode.official_name,
            })
          }}
        </div>
        <div>{{ $t('ledger.fill.only') }}</div>
        <div class="lg-card__actions">
          <button
            type="button"
            class="vs-btn vs-btn--primary"
            :disabled="fillDisabled(member)"
            data-testid="fill-confirm"
            @click="fill(member)"
          >
            {{ $t('ledger.fill.confirm') }}
          </button>
          <button
            type="button"
            class="vs-btn vs-btn--ghost"
            @click="filling = null"
          >
            {{ $t('ledger.cancel') }}
          </button>
        </div>
      </div>
      <div
        v-if="member.extra_cut"
        class="lg-row__why lg-row__why--extra"
        data-testid="extra-cut-note"
      >
        {{
          $t('ledger.extra_cut.note', {
            current: memberFileName(episode.active) ?? $t('ledger.no_video'),
          })
        }}
      </div>
      <div v-if="ownBlock(member)" class="lg-row__why">
        {{ $t(`ledger.blocked.${ownBlock(member)}`) }}
      </div>
    </div>

    <div
      v-for="member in setAside"
      :key="member.member_id"
      class="lg-row"
      :data-testid="`set-aside-${member.member_id}`"
    >
      <div class="lg-row__label">{{ $t('ledger.set_aside') }}</div>
      <LedgerFile :member="member" />
      <div class="lg-row__actions">
        <button
          v-if="shelvable(member)"
          type="button"
          class="lg-choice"
          :class="{ 'lg-choice--on': chosen(member, 'shelve') }"
          :aria-pressed="chosen(member, 'shelve')"
          :disabled="disabled(member, 'shelve')"
          :title="why(member, 'shelve')"
          data-testid="pick-shelve"
          @click="emit('choose', member.member_id, 'shelve')"
        >
          {{ $t('ledger.action.shelve') }}
        </button>
        <button
          type="button"
          class="lg-choice"
          :class="{ 'lg-choice--on': chosen(member, 'replace') }"
          :aria-pressed="chosen(member, 'replace')"
          :disabled="disabled(member, 'replace')"
          :title="why(member, 'replace')"
          data-testid="pick-replace"
          @click="emit('choose', member.member_id, 'replace')"
        >
          {{ $t('ledger.action.replace') }}
        </button>
        <button
          v-if="canFill"
          type="button"
          class="lg-choice"
          :disabled="fillDisabled(member)"
          :title="fillWhy(member)"
          data-testid="pick-fill"
          @click="filling = member.member_id"
        >
          {{ $t('ledger.action.fill') }}
        </button>
        <button
          type="button"
          class="lg-choice lg-choice--danger"
          :class="{ 'lg-choice--on': chosen(member, 'reject') }"
          :aria-pressed="chosen(member, 'reject')"
          :disabled="disabled(member, 'reject')"
          :title="why(member, 'reject')"
          data-testid="pick-reject"
          @click="emit('choose', member.member_id, 'reject')"
        >
          {{ $t('ledger.action.reject') }}
        </button>
      </div>
      <div
        v-if="filling === member.member_id"
        class="lg-note lg-note--warn lg-row__ask"
        data-testid="fill-asking"
      >
        <div>
          {{
            $t('ledger.fill.ask', {
              file: memberFileName(member),
              episode: episode.official_name,
            })
          }}
        </div>
        <div>{{ $t('ledger.fill.only') }}</div>
        <div class="lg-card__actions">
          <button
            type="button"
            class="vs-btn vs-btn--primary"
            :disabled="fillDisabled(member)"
            data-testid="fill-confirm"
            @click="fill(member)"
          >
            {{ $t('ledger.fill.confirm') }}
          </button>
          <button
            type="button"
            class="vs-btn vs-btn--ghost"
            @click="filling = null"
          >
            {{ $t('ledger.cancel') }}
          </button>
        </div>
      </div>
      <div class="lg-row__why">{{ $t('ledger.set_aside_note') }}</div>
    </div>

    <div
      v-for="member in shelf"
      :key="member.member_id"
      class="lg-row"
      :data-testid="`shelf-${member.member_id}`"
    >
      <div class="lg-row__label">{{ $t('ledger.shelved') }}</div>
      <LedgerFile :member="member" />
      <div class="lg-row__actions">
        <button
          type="button"
          class="lg-choice"
          :class="{ 'lg-choice--on': chosen(member, 'switch') }"
          :aria-pressed="chosen(member, 'switch')"
          :disabled="disabled(member, 'switch')"
          :title="why(member, 'switch')"
          data-testid="pick-switch"
          @click="emit('choose', member.member_id, 'switch')"
        >
          {{ $t('ledger.action.switch') }}
        </button>
        <button
          type="button"
          class="lg-choice lg-choice--danger"
          :class="{ 'lg-choice--on': chosen(member, 'reject') }"
          :aria-pressed="chosen(member, 'reject')"
          :disabled="disabled(member, 'reject')"
          :title="why(member, 'reject')"
          data-testid="pick-reject"
          @click="emit('choose', member.member_id, 'reject')"
        >
          {{ $t('ledger.action.reject') }}
        </button>
      </div>
      <div v-if="ownBlock(member)" class="lg-row__why">
        {{ $t(`ledger.blocked.${ownBlock(member)}`) }}
      </div>
    </div>

    <div
      v-for="member in rejected"
      :key="member.member_id"
      class="lg-row lg-row--rejected"
      :data-testid="`rejected-${member.member_id}`"
    >
      <div class="lg-row__label">{{ $t('ledger.rejected') }}</div>
      <LedgerFile :member="member" />
      <div class="lg-row__actions">
        <button
          v-if="member.can_take_back"
          type="button"
          class="lg-choice"
          :class="{ 'lg-choice--on': chosen(member, 'take_back') }"
          :aria-pressed="chosen(member, 'take_back')"
          :disabled="disabled(member, 'take_back')"
          :title="why(member, 'take_back')"
          data-testid="pick-take-back"
          @click="emit('choose', member.member_id, 'take_back')"
        >
          {{ $t('ledger.action.take_back') }}
        </button>
        <span v-else class="lg-file__meta">
          {{ $t('ledger.no_take_back') }}
        </span>
      </div>
    </div>

    <LedgerReply :reply="fillRun" />

    <ul v-if="outcome.length > 0" class="lg-will" data-testid="pick-summary">
      <li v-for="line in outcome" :key="line">{{ line }}</li>
    </ul>
  </article>
</template>
