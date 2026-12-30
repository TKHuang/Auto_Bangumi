<script lang="ts" setup>
import type { LedgerPack, PackAction } from '#/ledger';
import LedgerPackTable from './ledger-pack-table.vue';
import { formatFileSize, formatLocalTime } from '@/utils/episode-versions';
import {
  type PackChoice,
  doubts,
  episodeList,
  episodeRange,
  fillableLater,
  filledByPack,
  needsBind,
  pickedEpisodes,
  replaceable,
  skipKey,
  standingAt,
  tally,
  trashFiles,
} from '@/utils/ledger-pack';

const props = defineProps<{
  pack: LedgerPack;
  choice: PackChoice;
  locked: boolean;
  /** The show's title bar above already names it. */
  hideShow?: boolean;
  /** One line with the two answers; the rest opens on demand. */
  compact?: boolean;
}>();

const emit = defineEmits<{
  (e: 'pick', action: PackAction): void;
  (e: 'tick', slotId: number): void;
  (e: 'trash', trash: boolean): void;
  (e: 'recheck'): void;
}>();

const { t } = useMyI18n();

const stopped = computed(
  () => props.pack.status === 'incomplete' || props.pack.status === 'mismatched'
);
const downloading = computed(() => props.pack.status === 'downloading');
const retried = computed(() => props.pack.history.length >= 2);
/** PikPak may not have the whole torrent yet: waiting can help. */
const partialAgain = computed(() => retried.value && !props.pack.refused);
const total = computed(() => props.pack.episodes.length);
/** With no official video: giving the pack up leaves them missing. */
const gaps = computed(() => standingAt(props.pack, 'none'));
const lost = computed(() => standingAt(props.pack, 'lost'));
const unsure = computed(() => standingAt(props.pack, 'unsure'));
/** Of the lost ones, those whose file of the pack waits in the inbox. */
const later = computed(() => fillableLater(props.pack));
const filled = computed(() => filledByPack(props.pack));
const open = computed(() => replaceable(props.pack));
const picked = computed(() =>
  props.choice.chosen.length > 0
    ? pickedEpisodes(props.pack, props.choice.chosen)
    : []
);
const range = computed(() => {
  const found = episodeRange(props.pack);
  return found
    ? t('ledger.pack.range', { first: found[0], last: found[1] })
    : t('ledger.pack.count', { n: total.value });
});
const gapNames = computed(() => episodeList(gaps.value, t));
const lostNames = computed(() => episodeList(lost.value, t));

const headline = computed(() => {
  const { received, promised, status } = props.pack;
  const counts = { range: range.value, received, promised };
  if (props.pack.refused) return t('ledger.pack.title.refused', counts);
  if (status === 'incomplete') {
    return t(
      `ledger.pack.title.${retried.value ? 'incomplete_again' : 'incomplete'}`,
      counts
    );
  }
  if (status === 'mismatched') return t('ledger.pack.title.mismatched', counts);
  if (status === 'downloading') {
    // A queued download follows one that ended.
    const again = retried.value || props.pack.queued;
    return t(
      `ledger.pack.title.${again ? 'redownloading' : 'downloading'}`,
      counts
    );
  }
  if (filled.value.length > 0) {
    if (open.value.length === 0 && lost.value.length > 0) {
      return t('ledger.pack.title.filled_lost', {
        filled: episodeList(filled.value, t),
        lost: lostNames.value,
      });
    }
    return t('ledger.pack.title.filled', {
      filled: episodeList(filled.value, t),
      rest: open.value.length,
    });
  }
  return t('ledger.pack.title.complete', counts);
});

const banner = computed(() => {
  if (downloading.value) {
    const playing = standingAt(props.pack, 'found').length;
    return {
      tone: 'run',
      text:
        unsure.value.length > 0
          ? t('ledger.pack.say.running_unsure')
          : t('ledger.pack.say.running', { n: playing }),
    };
  }
  if (props.pack.refused) {
    return {
      tone: 'gap',
      text: t(`ledger.pack.say.refused_${props.pack.refused}`),
    };
  }
  const doubted = doubts(props.pack, t);
  if (gaps.value.length > 0) {
    const gap = t(`ledger.pack.say.${stopped.value ? 'gap_stopped' : 'gap'}`, {
      gaps: gapNames.value,
    });
    return { tone: 'gap', text: [gap, ...doubted].join('') };
  }
  if (doubted.length > 0) {
    return {
      tone: lost.value.length > 0 ? 'gap' : 'run',
      text: [...doubted, t('ledger.pack.say.untouched')].join(''),
    };
  }
  const key = stopped.value
    ? 'all_stopped'
    : filled.value.length > 0
      ? 'all_filled'
      : 'all';
  return {
    tone: 'ok',
    text: t(`ledger.pack.say.${key}`, { range: range.value }),
  };
});

const trashInbox = computed(() => {
  const { files, size } = tally(trashFiles(props.pack, 'pack_drop', []));
  if (files === 0) {
    // The drop still looks for files no listing showed: the owner may skip it.
    return stopped.value && !props.pack.refused
      ? t('ledger.pack.trash.inbox_none')
      : null;
  }
  return t(`ledger.pack.trash.${retried.value ? 'inbox_all' : 'inbox'}`, {
    n: files,
    size: formatFileSize(size),
  });
});

/** Missing episodes were filled: only the rest is asked. */
const restOnly = computed(
  () => props.pack.status === 'waiting' && filled.value.length > 0
);

const trashUnused = computed(() => {
  let action: PackAction = 'pack_replace';
  if (restOnly.value) {
    // One checkbox for both answers: it counts what the picked one sends, and
    // before a pick the whole pack until an episode is ticked.
    const unpicked = picked.value.length > 0 ? 'pack_replace' : 'pack_drop';
    action = props.choice.action ?? unpicked;
  }
  const left = tally(trashFiles(props.pack, action, props.choice.chosen));
  return left.files === 0
    ? null
    : t('ledger.pack.trash.unused', {
        n: left.files,
        size: formatFileSize(left.size),
      });
});

interface Option {
  action: PackAction;
  title: string;
  text: string | null;
  trash: string | null;
  button: string;
  danger?: boolean;
}

/** An episode is known to lack a video, so giving the pack up is no advice. */
const lacking = computed(() => gaps.value.length + lost.value.length > 0);

const dropOption = computed<Option>(() => {
  let title: string;
  if (gaps.value.length > 0) {
    title = t('ledger.pack.drop.gap_title', { gaps: gapNames.value });
  } else if (later.value.length > 0) {
    title = t('ledger.pack.drop.lost_title', {
      episodes: episodeList(later.value, t),
    });
  } else if (lost.value.length > 0) {
    title = t('ledger.pack.drop.lost_stopped_title', {
      episodes: lostNames.value,
    });
  } else if (unsure.value.length > 0) {
    title = t('ledger.pack.drop.unsure_title');
  } else {
    title = t('ledger.pack.drop.title', { n: total.value });
  }
  return {
    action: 'pack_drop',
    title,
    text: null,
    trash: trashInbox.value,
    button: t(
      lacking.value ? 'ledger.pack.drop.gap_button' : 'ledger.pack.drop.button'
    ),
    danger: lacking.value,
  };
});

const againOption = computed<Option>(() => {
  const size = formatFileSize(props.pack.size);
  let title: string;
  if (gaps.value.length > 0) {
    title = t('ledger.pack.again.gap_title', { gaps: gapNames.value });
  } else if (lost.value.length > 0) {
    title = t('ledger.pack.again.lost_title', { episodes: lostNames.value });
  } else if (partialAgain.value) {
    title = t('ledger.pack.again.later_title');
  } else if (props.pack.codec) {
    title = t('ledger.pack.again.codec_title', { codec: props.pack.codec });
  } else {
    title = t('ledger.pack.again.title');
  }
  return {
    action: 'pack_redownload',
    title,
    text: partialAgain.value
      ? t('ledger.pack.again.later_text')
      : t('ledger.pack.again.text', { size }),
    trash: null,
    button: t('ledger.pack.again.button'),
  };
});

const replaceOption = computed<Option>(() => {
  const chosen = picked.value;
  const codec = props.pack.codec ?? t('ledger.pack.pack_version');
  const rest = open.value.length - chosen.length;
  return {
    action: 'pack_replace',
    title:
      chosen.length > 0
        ? t(`ledger.pack.replace.${rest > 0 ? 'some_title' : 'picked_title'}`, {
            episodes: episodeList(chosen, t),
            codec,
            rest,
          })
        : t('ledger.pack.replace.title', { codec }),
    text: t(
      chosen.length > 0
        ? 'ledger.pack.replace.kept_text'
        : 'ledger.pack.replace.text'
    ),
    trash: chosen.length > 0 ? trashUnused.value : null,
    button:
      chosen.length > 0
        ? t('ledger.pack.replace.picked_button', { n: chosen.length })
        : t('ledger.pack.replace.button', { n: open.value.length }),
  };
});

/** Recommended first; `best` marks the one the card suggests. */
const options = computed<(Option & { best: boolean })[]>(() => {
  if (stopped.value) {
    const list = lacking.value
      ? [againOption.value, dropOption.value]
      : [dropOption.value, againOption.value];
    return list
      .filter((o) => props.pack.answers.includes(o.action))
      .map((o, i) => ({ ...o, best: i === 0 }));
  }
  if (props.pack.status !== 'waiting' || filled.value.length > 0) return [];
  // Ticked episodes lead with what the owner picked; that is no suggestion.
  const ticked = picked.value.length > 0;
  const list = ticked
    ? [replaceOption.value, dropOption.value]
    : [dropOption.value, replaceOption.value];
  return list
    .filter((o) => props.pack.answers.includes(o.action))
    .map((o, i) => ({
      ...o,
      best: !ticked && lost.value.length === 0 && i === 0,
    }));
});

/** The two answers of a pack that filled episodes. */
const restOptions = computed(() => {
  const n = open.value.length;
  const drop =
    n > 0
      ? t('ledger.pack.rest.pack_drop', { n })
      : t('ledger.pack.rest.lost', { episodes: lostNames.value });
  const taken = picked.value.length;
  const replace =
    taken > 0
      ? t('ledger.pack.replace.picked_button', { n: taken })
      : t('ledger.pack.rest.pack_replace', { n });
  return [
    { action: 'pack_drop' as const, button: drop },
    { action: 'pack_replace' as const, button: replace },
  ].filter((o) => props.pack.answers.includes(o.action));
});

const guessed = computed(() => props.pack.episodes.filter((e) => e.guessed));
const unbound = computed(() =>
  open.value.filter(
    (e) => needsBind(e) && (e.bind || e.bind_skip === 'not_audited')
  )
);
const skipped = computed(() => {
  const by = new Map<string, typeof open.value>();
  for (const e of open.value) {
    if (needsBind(e) && !e.bind && e.bind_skip !== 'not_audited') {
      const key = skipKey(e.bind_skip);
      by.set(key, [...(by.get(key) ?? []), e]);
    }
  }
  return [...by].map(([key, episodes]) => ({
    key,
    episodes: episodeList(episodes, t),
  }));
});

const newestSent = computed(() =>
  formatLocalTime(props.pack.history.at(-1)?.sent_at)
);
</script>

<template>
  <article
    class="lg-card lg-pack"
    :class="{ 'lg-card--picked': choice.action }"
    :data-testid="`pack-${pack.torrent_id}`"
  >
    <header class="lg-card__head" :class="{ 'lg-pack__top--compact': compact }">
      <div class="lg-pack__head">
        <div v-if="!hideShow" class="lg-file__meta">
          {{ pack.title }} {{ $t('ledger.season', { season: pack.season }) }}
        </div>
        <h3 class="lg-pack__title">{{ headline }}</h3>
        <template v-if="compact">
          <!-- Two packs of a show read alike but for their torrent. -->
          <div class="lg-file__name">{{ pack.torrent_name }}</div>
          <div class="lg-file__meta">{{ banner.text }}</div>
        </template>
      </div>
      <span
        v-if="!compact"
        class="vs-chip"
        :class="downloading ? 'vs-chip--swapping' : 'vs-chip--unfinished'"
      >
        {{ $t(downloading ? 'ledger.pack.running' : 'ledger.pack.decide') }}
      </span>
      <div v-else class="lg-pack__compact">
        <button
          v-for="option in options"
          :key="option.action"
          type="button"
          class="vs-btn lg-pack__pick"
          :class="
            choice.action === option.action
              ? 'vs-btn--primary'
              : 'vs-btn--ghost'
          "
          :aria-pressed="choice.action === option.action"
          :disabled="locked"
          :data-testid="option.action"
          @click="emit('pick', option.action)"
        >
          {{ option.button }}
        </button>
      </div>
    </header>

    <p v-if="pack.busy" class="lg-file__meta" data-testid="pack-busy">
      {{ $t('ledger.pack.busy') }}
    </p>

    <label
      v-if="compact && trashInbox && options.length > 0"
      class="lg-pack__check"
    >
      <input
        type="checkbox"
        :checked="choice.trash"
        :disabled="locked"
        data-testid="pack-trash"
        @change="emit('trash', ($event.target as HTMLInputElement).checked)"
      />
      {{ trashInbox }}
    </label>

    <component
      :is="compact ? 'details' : 'div'"
      class="lg-pack__body"
      :class="{ 'lg-details': compact }"
    >
      <summary v-if="compact">{{ $t('ledger.pack.compact_more') }}</summary>
      <p
        v-if="!compact"
        class="lg-pack__say"
        :class="`lg-pack__say--${banner.tone}`"
      >
        {{ banner.text }}
      </p>

      <p v-if="downloading" class="lg-file__meta" data-testid="pack-running">
        {{
          pack.queued
            ? $t('ledger.pack.queued')
            : $t('ledger.pack.sent', {
                n: pack.history.length,
                time: newestSent,
                files: pack.promised,
                size: formatFileSize(pack.size),
              })
        }}
      </p>

      <div v-if="restOnly" class="lg-pack__row">
        <label v-if="trashUnused" class="lg-pack__check">
          <input
            type="checkbox"
            :checked="choice.trash"
            :disabled="locked"
            data-testid="pack-trash"
            @change="emit('trash', ($event.target as HTMLInputElement).checked)"
          />
          {{ trashUnused }}
        </label>
        <span class="lg-pack__row-actions">
          <button
            v-for="{ action, button } in restOptions"
            :key="action"
            type="button"
            class="vs-btn lg-pack__pick"
            :class="
              action === 'pack_drop' ? 'vs-btn--primary' : 'vs-btn--ghost'
            "
            :aria-pressed="choice.action === action"
            :disabled="locked"
            :data-testid="action"
            @click="emit('pick', action)"
          >
            {{ button }}
          </button>
        </span>
      </div>

      <div v-if="options.length > 0 && !compact" class="lg-pack__options">
        <section
          v-for="option in options"
          :key="option.action"
          class="lg-pack__option"
          :class="{
            'lg-pack__option--best': option.best,
            'lg-pack__option--on': choice.action === option.action,
          }"
        >
          <div class="lg-pack__lead">
            <h4>{{ option.title }}</h4>
            <span v-if="option.best" class="vs-chip vs-chip--pinned">
              {{ $t('ledger.pack.suggested') }}
            </span>
          </div>
          <p v-if="option.text" class="lg-file__meta">{{ option.text }}</p>
          <label v-if="option.trash" class="lg-pack__check">
            <input
              type="checkbox"
              :checked="choice.trash"
              :disabled="locked"
              data-testid="pack-trash"
              @change="
                emit('trash', ($event.target as HTMLInputElement).checked)
              "
            />
            {{ option.trash }}
          </label>
          <button
            type="button"
            class="vs-btn lg-pack__pick"
            :class="
              option.best || choice.action === option.action
                ? 'vs-btn--primary'
                : option.danger
                  ? 'vs-btn--ghost lg-pack__danger'
                  : 'vs-btn--ghost'
            "
            :aria-pressed="choice.action === option.action"
            :disabled="locked"
            :data-testid="option.action"
            @click="emit('pick', option.action)"
          >
            {{ option.button }}
          </button>
        </section>
      </div>

      <div v-if="retried && !downloading" class="lg-pack__history">
        <div class="lg-file__meta">{{ $t('ledger.pack.history') }}</div>
        <ul class="lg-list">
          <li v-for="entry in pack.history" :key="entry.attempt_id">
            {{
              $t(
                entry.refused ? 'ledger.pack.try_refused' : 'ledger.pack.try',
                {
                  n: entry.number,
                  time: formatLocalTime(entry.sent_at),
                  received: entry.received,
                  promised: entry.promised,
                }
              )
            }}
          </li>
        </ul>
      </div>

      <LedgerPackTable
        v-if="!downloading"
        :pack="pack"
        :chosen="choice.chosen"
        :locked="locked"
        :collapsed="retried && stopped"
        @tick="(slot) => emit('tick', slot)"
      />

      <p v-if="guessed.length > 0" class="lg-file__meta">
        {{ $t('ledger.pack.guessed', { episodes: episodeList(guessed, t) }) }}
      </p>
      <p
        v-if="unbound.length > 0"
        class="lg-file__meta"
        data-testid="pack-unbound"
      >
        {{ $t('ledger.pack.unbound', { episodes: episodeList(unbound, t) }) }}
      </p>
      <p
        v-for="item in skipped"
        :key="item.key"
        class="lg-file__meta"
        data-testid="pack-skipped"
      >
        {{
          $t('ledger.pack.skipped', {
            episodes: item.episodes,
            reason: $t(`ledger.pack.skip.${item.key}`),
          })
        }}
      </p>

      <details class="lg-details">
        <summary>{{ $t('ledger.diagnostics') }}</summary>
        <div class="lg-pack__tech">
          <div>
            <h4>{{ $t('ledger.pack.tech.torrent') }}</h4>
            <p class="lg-file__name">{{ pack.torrent_name }}</p>
            <p>
              {{
                $t('ledger.pack.tech.hash', {
                  hash: pack.hash,
                  id: pack.attempt_id,
                })
              }}
            </p>
            <p v-if="pack.message">{{ pack.message }}</p>
          </div>
          <div>
            <h4>
              {{
                $t('ledger.pack.tech.received', {
                  n: pack.received_files.length,
                })
              }}
            </h4>
            <ol>
              <li v-for="(file, i) in pack.received_files" :key="i">
                <span class="lg-file__name">{{ file.name }}</span>
                <span>{{
                  $t('ledger.pack.tech.bytes', {
                    n: (file.size ?? 0).toLocaleString('en-US'),
                  })
                }}</span>
              </li>
            </ol>
          </div>
          <div>
            <h4>
              {{
                $t('ledger.pack.tech.manifest', {
                  n: pack.manifest.length,
                  size: pack.size.toLocaleString('en-US'),
                })
              }}
            </h4>
            <ol>
              <li v-for="file in pack.manifest" :key="file.path">
                <span class="lg-file__name">{{ file.path }}</span>
                <span>{{
                  $t('ledger.pack.tech.bytes', {
                    n: file.size.toLocaleString('en-US'),
                  })
                }}</span>
              </li>
            </ol>
          </div>
          <p v-if="pack.can_recheck">
            {{ $t('ledger.pack.tech.recheck_hint') }}
            <button
              type="button"
              class="lg-link"
              :disabled="locked"
              data-testid="pack-recheck"
              @click="emit('recheck')"
            >
              {{ $t('ledger.action.recheck') }}
            </button>
          </p>
        </div>
      </details>
    </component>
  </article>
</template>
