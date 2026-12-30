<script lang="ts" setup>
import { Close } from '@icon-park/vue-next';
import type {
  MikanAccountState,
  MikanApiError,
  MikanCard,
  MikanDetail,
  MikanEpisode,
  MikanLanguage,
  MikanSubgroup,
} from '#/mikan';
import type { RSS } from '#/rss';
import { rssTemplate } from '#/rss';
import {
  abStateOf,
  canWriteMikan,
  copyText,
  errorKey,
  languageKey,
  mikanDate,
  remedyOf,
  subgroupAbState,
} from '@/utils/mikan';
import { useEscapeLayer } from '@/hooks/useEscapeLayer';
import { isStaleView } from '@/utils/stale-view';

/**
 * One show opened like Mikan's own ExpandBangumi: subgroups on the left
 * (all / followed, subscribe with a language, the AutoBangumi rule), the
 * chosen subgroup's releases in the middle, the show's facts on the right.
 */
const props = withDefaults(
  defineProps<{
    mikanId: number;
    card?: MikanCard | null;
    fullscreen?: boolean;
    accountState: MikanAccountState;
    boundRssId: number | null;
  }>(),
  { card: null, fullscreen: false }
);
const emit = defineEmits<{
  (e: 'close'): void;
  (e: 'changed'): void;
}>();

const { t, returnUserLangMsg, returnUserLangText } = useMyI18n();
const message = useMessage();
const router = useRouter();
const account = useMikanAccountStore();

const detail = ref<MikanDetail | null>(null);
const loading = ref(false);
const loadError = ref<MikanApiError | null>(null);
const selectedId = ref<number | null>(null);
const onlyFollowed = ref(false);
const langFor = ref<number | null>(null);
const draftLang = ref<MikanLanguage>(2);
const busyId = ref<number | null>(null);
const rowError = ref<{ id: number; text: string; login: boolean } | null>(null);
const refreshing = ref(false);

const canWrite = computed(() => canWriteMikan(props.accountState));

/** What of this show is not finished yet. */
const openHere = computed(() =>
  account.openCommands.filter((c) => c.mikan_bangumi_id === props.mikanId)
);
const groupNames = computed(() =>
  Object.fromEntries(
    (detail.value?.subgroups ?? []).map((s) => [s.subgroup_id, s.name])
  )
);

function describe(err: MikanApiError): string {
  const key = errorKey(err);
  if (key) return t(key);
  return (
    returnUserLangText({ en: err.msg_en, 'zh-CN': err.msg_zh }) ||
    t('mikan.errors.generic')
  );
}

// Each read is numbered: an answer for a show the panel no longer shows
// (the user opened another one meanwhile) is dropped, never drawn.
let loadSeq = 0;

async function load(keepSelection = false) {
  const seq = ++loadSeq;
  const id = props.mikanId;
  loading.value = !detail.value || !keepSelection;
  loadError.value = null;
  try {
    const data = await apiMikan.detail(id);
    if (seq !== loadSeq || id !== props.mikanId) return;
    detail.value = data;
    if (
      !keepSelection ||
      !data.subgroups.some((s) => s.subgroup_id === selectedId.value)
    ) {
      const first =
        data.subgroups.find((s) => s.mikan_subscribed) ?? data.subgroups[0];
      selectedId.value = first?.subgroup_id ?? null;
    }
  } catch (err) {
    if (seq !== loadSeq) return;
    loadError.value = err as MikanApiError;
  } finally {
    if (seq === loadSeq) loading.value = false;
  }
}

watch(
  () => openHere.value.length,
  (now, before) => {
    if (now < before) load(true);
  }
);

/** After a failed change: what is open now, and Mikan's side when it did it. */
function rereadAfter(err: MikanApiError) {
  account.load();
  if (err.remote === 'subscribed' || err.remote === 'unsubscribed') {
    emit('changed');
    load(true);
  }
}

const title = computed(() => detail.value?.title ?? props.card?.title ?? '');
const poster = computed(
  () => detail.value?.poster_url ?? props.card?.poster_url ?? null
);
const subscribedCount = computed(
  () => detail.value?.subgroups.filter((s) => s.mikan_subscribed).length ?? 0
);

function followed(s: MikanSubgroup) {
  return s.mikan_subscribed || s.ab_active;
}

const visible = computed(() => {
  const all = detail.value?.subgroups ?? [];
  return onlyFollowed.value ? all.filter(followed) : all;
});

const selected = computed(
  () =>
    detail.value?.subgroups.find((s) => s.subgroup_id === selectedId.value) ??
    null
);

function select(s: MikanSubgroup) {
  selectedId.value = s.subgroup_id;
  if (langFor.value !== s.subgroup_id) langFor.value = null;
}

function setOnlyFollowed(value: boolean) {
  onlyFollowed.value = value;
  langFor.value = null;
  if (value && selected.value && !followed(selected.value)) {
    selectedId.value = visible.value[0]?.subgroup_id ?? selectedId.value;
  }
}

function chipOf(id: number) {
  return document.querySelector<HTMLElement>(`[data-testid="sub-chip-${id}"]`);
}

/** Close the language bubble; focus goes back to its ＋ button. */
function closeLang() {
  const id = langFor.value;
  langFor.value = null;
  if (id !== null) nextTick(() => chipOf(id)?.focus());
}

const LANGS: MikanLanguage[] = [2, 1, 0];

// On a wide screen the poster is cut to about 175px high (192px wide), as in
// the design, so the show's facts sit beside the releases instead of
// pushing the panel taller than the middle column.
const POSTER_WIDE = 1.1;

function focusLang(lang: MikanLanguage) {
  nextTick(() =>
    document.querySelector<HTMLElement>(`[data-testid="lang-${lang}"]`)?.focus()
  );
}

/** Arrow keys move the choice, as in any radio group. */
function onLangKey(e: KeyboardEvent) {
  const step =
    e.key === 'ArrowRight' || e.key === 'ArrowDown'
      ? 1
      : e.key === 'ArrowLeft' || e.key === 'ArrowUp'
        ? -1
        : 0;
  if (!step) return;
  e.preventDefault();
  const i = LANGS.indexOf(draftLang.value);
  draftLang.value = LANGS[(i + step + LANGS.length) % LANGS.length];
  focusLang(draftLang.value);
}

function goLogin() {
  emit('close');
  router.push({ path: '/config', query: { panel: 'mikan' } });
}

function onChip(s: MikanSubgroup) {
  select(s);
  rowError.value = null;
  if (s.mikan_subscribed) {
    openUnsub(s);
    return;
  }
  draftLang.value = s.language ?? 2;
  if (langFor.value === s.subgroup_id) {
    closeLang();
    return;
  }
  langFor.value = s.subgroup_id;
  if (canWrite.value) focusLang(draftLang.value);
}

async function subscribe(s: MikanSubgroup) {
  busyId.value = s.subgroup_id;
  rowError.value = null;
  try {
    const result = await apiMikan.subscribe({
      mikan_bangumi_id: props.mikanId,
      subgroup_id: s.subgroup_id,
      language: draftLang.value,
      subgroup_name: s.name,
    });
    langFor.value = null;
    const what = {
      title: title.value,
      group: s.name,
      lang: t(languageKey(draftLang.value)),
    };
    message.success(
      result.refresh_scheduled
        ? t('mikan.expand.subscribed_refreshing', what)
        : result.aggregate_rss_id === null
          ? t('mikan.expand.subscribed_unbound', what)
          : t('mikan.expand.subscribed', what)
    );
    account.load();
    emit('changed');
    await load(true);
  } catch (err) {
    const e = err as MikanApiError;
    rowError.value = {
      id: s.subgroup_id,
      text: describe(e),
      login: remedyOf(e) === 'login',
    };
    rereadAfter(e);
  } finally {
    busyId.value = null;
  }
}

// ---------------------------------------------------------------- unsubscribe

// The dialog keeps the whole target (show id, title, subgroup) it was
// opened for; opening another show closes it.
const unsub = reactive<{
  show: boolean;
  mikanId: number;
  title: string;
  sub: MikanSubgroup | null;
  keep: boolean;
  running: boolean;
  error: MikanApiError | null;
}>({
  show: false,
  mikanId: 0,
  title: '',
  sub: null,
  keep: true,
  running: false,
  error: null,
});

function openUnsub(s: MikanSubgroup) {
  Object.assign(unsub, {
    show: true,
    mikanId: props.mikanId,
    title: title.value,
    sub: s,
    keep: true,
    running: false,
    error: null,
  });
}

/** The card a Mikan unsubscribe handles: one MyBangumi built for this subgroup. */
const unsubHasCard = computed(
  () =>
    !!unsub.sub &&
    unsub.sub.ab_bangumi_id !== null &&
    !unsub.sub.ab_unsubscribed &&
    unsub.sub.ab_source_type === 'mikan_aggregate'
);
const unsubSingleFeed = computed(
  () =>
    !!unsub.sub &&
    unsub.sub.ab_bangumi_id !== null &&
    ['single_rss', 'shared_rss'].includes(unsub.sub.ab_source_type)
);
const unsubDeletes = computed(() =>
  unsub.sub && unsub.sub.ab_owned_torrent_count > 0
    ? t(
        'mikan.unsub.keep_off_files',
        { n: unsub.sub.ab_owned_torrent_count },
        unsub.sub.ab_owned_torrent_count
      )
    : t('mikan.unsub.keep_off')
);

async function confirmUnsub() {
  const s = unsub.sub;
  if (!s) return;
  unsub.running = true;
  unsub.error = null;
  try {
    const keep = unsubHasCard.value ? unsub.keep : true;
    const result = await apiMikan.unsubscribe({
      mikan_bangumi_id: unsub.mikanId,
      subgroup_id: s.subgroup_id,
      keep_bangumi: keep,
      shown: s.ab_shown,
    });
    unsub.show = false;
    message.success(
      t('mikan.expand.unsubscribed', { title: unsub.title, group: s.name })
    );
    if (result?.left) message.info(returnUserLangMsg(result.left));
    if (result?.skipped_bangumi_ids?.length) {
      message.warning(
        t('mikan.expand.unsub_left_alone', {
          ids: result.skipped_bangumi_ids.map((id) => `#${id}`).join(', '),
        })
      );
    }
    account.load();
    emit('changed');
    await load(true);
  } catch (err) {
    if (isStaleView(err)) {
      // The cards this subgroup acts on changed since the page showed them:
      // axios said so; show what holds now and let the owner decide again.
      unsub.show = false;
      await load(true);
      return;
    }
    unsub.error = err as MikanApiError;
    rereadAfter(unsub.error);
  } finally {
    unsub.running = false;
  }
}

// -------------------------------------------------------------------- actions

async function copy(text: string | null | undefined) {
  if (!text) return;
  if (await copyText(text)) message.success(t('mikan.common.copied'));
  else message.error(t('mikan.common.copy_failed'));
}

const addRss = reactive<{ show: boolean; rss: RSS }>({
  show: false,
  rss: { ...rssTemplate },
});

function addSingleFeed(s: MikanSubgroup) {
  addRss.rss = {
    ...rssTemplate,
    url: s.rss_url,
    name: `${title.value} · ${s.name}`,
    aggregate: false,
    parser: 'mikan',
  };
  addRss.show = true;
}

watch(
  () => addRss.show,
  (open, was) => {
    if (was && !open) {
      emit('changed');
      load(true);
    }
  }
);

watch(
  () => props.mikanId,
  () => {
    detail.value = null;
    onlyFollowed.value = false;
    langFor.value = null;
    rowError.value = null;
    unsub.show = false;
    addRss.show = false;
    load();
  },
  { immediate: true }
);

async function refreshMyBangumi() {
  if (props.boundRssId === null) return;
  refreshing.value = true;
  try {
    await apiMikan.refreshFeed(props.boundRssId);
    message.success(t('mikan.expand.refresh_started'));
    emit('changed');
    await load(true);
  } catch (err) {
    message.error(describe(err as MikanApiError));
  } finally {
    refreshing.value = false;
  }
}

async function bindMyBangumi() {
  const err = await account.bindRss();
  if (err) message.error(describe(err));
  else message.success(t('mikan.account.bind_done'));
}

function episodeKey(e: MikanEpisode, i: number) {
  return e.info_hash ?? `${i}-${e.title}`;
}

const abRules = computed(() => detail.value?.ab_rules ?? []);
const abSummary = computed(() => abStateOf(abRules.value));

function ruleLine(rule: MikanDetail['ab_rules'][number]) {
  const state = rule.active
    ? t('mikan.expand.rule_active')
    : rule.unsubscribed
      ? t('mikan.expand.rule_unsubscribed')
      : rule.pending_review && !rule.deleted
        ? t('mikan.expand.rule_pending')
        : t('mikan.expand.rule_disabled');
  return `${rule.group_name} · ${state}`;
}

function subMeta(s: MikanSubgroup) {
  switch (subgroupAbState(s)) {
    case 'active':
      return { cls: 'sg__ab--on', text: t('mikan.expand.ab_on') };
    case 'disabled':
      return { cls: 'sg__ab--off', text: t('mikan.expand.ab_disabled') };
    case 'unsubscribed':
      return { cls: 'sg__ab--off', text: t('mikan.expand.ab_unsubscribed') };
    default:
      return {
        cls: '',
        text: t('mikan.expand.recent_count', { n: s.episodes.length }),
      };
  }
}

// Esc closes the top layer only: a dialog over the panel, then the language
// bubble, then the panel itself (full screen or not). A page kept alive in
// the background holds no layer.
const pageActive = ref(true);
onActivated(() => (pageActive.value = true));
onDeactivated(() => (pageActive.value = false));
useEscapeLayer(
  computed(() => pageActive.value),
  () => emit('close')
);
useEscapeLayer(
  computed(() => pageActive.value && langFor.value !== null),
  closeLang
);
</script>

<template>
  <section
    class="mx"
    :class="{ 'mx--full': fullscreen }"
    role="region"
    :aria-label="title"
    data-testid="mikan-expand"
  >
    <header class="mx__top">
      <div class="mx__title-wrap">
        <h3 class="mx__title">{{ title }}</h3>
        <span v-if="detail?.jp_title" class="mx__jp">{{
          detail.jp_title
        }}</span>
        <span class="mx__id">ID {{ mikanId }}</span>
        <span v-if="subscribedCount" class="mx__badge">
          ◆ {{ $t('mikan.expand.subscribed_groups', { n: subscribedCount }) }}
        </span>
      </div>
      <div class="mx__links">
        <a
          v-if="detail"
          class="mx__ext"
          :href="detail.mikan_url"
          target="_blank"
          rel="noopener noreferrer"
        >
          {{ $t('mikan.expand.mikan_page') }} ↗
        </a>
        <a
          v-if="detail?.bgm_url"
          class="mx__ext"
          :href="detail.bgm_url"
          target="_blank"
          rel="noopener noreferrer"
        >
          {{ $t('mikan.expand.bgm') }} ↗
        </a>
        <button
          type="button"
          class="mx__close"
          :aria-label="$t('mikan.common.close')"
          @click="emit('close')"
        >
          <Close size="18" />
        </button>
      </div>
    </header>

    <div v-if="loading" class="mx__grid" aria-busy="true">
      <div class="mx__col mx__col--left">
        <div v-for="i in 4" :key="i" class="sk sk--row"></div>
      </div>
      <div class="mx__col mx__col--mid">
        <div v-for="i in 5" :key="i" class="sk sk--ep"></div>
      </div>
      <div class="mx__col mx__col--right">
        <div class="sk sk--poster"></div>
        <div class="sk sk--line"></div>
        <div class="sk sk--line"></div>
      </div>
    </div>

    <div v-else-if="loadError" class="mx__state">
      <p>{{ describe(loadError) }}</p>
      <ab-action-button size="sm" variant="primary" @click="load()">
        {{ $t('mikan.common.retry') }}
      </ab-action-button>
    </div>

    <div v-else-if="detail" class="mx__grid">
      <!-- Left: subgroups -->
      <div class="mx__col mx__col--left">
        <div class="mx__left-head">
          <span class="mx__left-title">{{
            $t('mikan.expand.subgroups', { n: detail.subgroups.length })
          }}</span>
          <div class="seg" role="group">
            <button
              type="button"
              class="seg__btn"
              :class="{ 'is-on': !onlyFollowed }"
              @click="setOnlyFollowed(false)"
            >
              {{ $t('mikan.expand.all') }}
            </button>
            <button
              type="button"
              class="seg__btn"
              :class="{ 'is-on': onlyFollowed }"
              @click="setOnlyFollowed(true)"
            >
              {{ $t('mikan.expand.followed') }}
            </button>
          </div>
        </div>

        <div class="mx__sg-list">
          <mikan-open-commands :commands="openHere" :groups="groupNames" />
          <p v-if="visible.length === 0" class="mx__empty">
            {{
              onlyFollowed
                ? $t('mikan.expand.none_followed')
                : $t('mikan.expand.no_subgroups')
            }}
          </p>
          <div
            v-for="s in visible"
            :key="s.subgroup_id"
            class="sg"
            :class="{ 'is-selected': s.subgroup_id === selectedId }"
            :data-testid="`subgroup-${s.subgroup_id}`"
            @click="select(s)"
          >
            <div class="sg__top">
              <button
                type="button"
                class="sg__name"
                :title="s.name"
                :aria-pressed="s.subgroup_id === selectedId"
                @click.stop="select(s)"
              >
                {{ s.name }}
              </button>
              <button
                type="button"
                class="chip"
                :class="{ 'chip--on': s.mikan_subscribed }"
                :disabled="busyId === s.subgroup_id"
                :data-testid="`sub-chip-${s.subgroup_id}`"
                @click.stop="onChip(s)"
              >
                <template v-if="s.mikan_subscribed">
                  ✓
                  {{
                    $t('mikan.expand.subscribed_chip', {
                      lang: $t(languageKey(s.language)),
                    })
                  }}
                </template>
                <template v-else
                  >＋ {{ $t('mikan.expand.subscribe_chip') }}</template
                >
              </button>
            </div>
            <div class="sg__meta">
              <span class="sg__date">{{ s.updated_at ?? '—' }}</span>
              <span class="sg__ab" :class="subMeta(s).cls">{{
                subMeta(s).text
              }}</span>
            </div>

            <!-- Mikan's language popover, inline -->
            <div v-if="langFor === s.subgroup_id" class="pop" @click.stop>
              <template v-if="canWrite">
                <div class="pop__title">
                  <span>{{ $t('mikan.expand.lang_title') }}</span>
                  <button
                    type="button"
                    class="pop__x"
                    :aria-label="$t('mikan.common.close')"
                    @click="closeLang"
                  >
                    ✕
                  </button>
                </div>
                <div
                  class="pop__langs"
                  role="radiogroup"
                  :aria-label="$t('mikan.expand.lang_title')"
                  @keydown="onLangKey"
                >
                  <button
                    v-for="lang in LANGS"
                    :key="lang"
                    type="button"
                    role="radio"
                    class="pop__lang"
                    :class="{ 'is-on': draftLang === lang }"
                    :aria-checked="draftLang === lang"
                    :tabindex="draftLang === lang ? 0 : -1"
                    :data-testid="`lang-${lang}`"
                    @click="draftLang = lang"
                  >
                    {{ $t(languageKey(lang)) }}
                  </button>
                </div>
                <p class="pop__note">{{ $t('mikan.expand.lang_note') }}</p>
                <p v-if="s.ab_unsubscribed" class="pop__note pop__note--accent">
                  {{ $t('mikan.expand.revive_note') }}
                </p>
                <div class="pop__actions">
                  <ab-action-button size="sm" @click="closeLang">{{
                    $t('mikan.common.cancel')
                  }}</ab-action-button>
                  <ab-action-button
                    size="sm"
                    variant="primary"
                    :loading="busyId === s.subgroup_id"
                    data-testid="confirm-subscribe"
                    @click="subscribe(s)"
                  >
                    {{ $t('mikan.expand.confirm_subscribe') }}
                  </ab-action-button>
                </div>
              </template>
              <template v-else>
                <p class="pop__note">
                  {{
                    accountState === 'site_changed'
                      ? $t('mikan.unsub.need_site_login')
                      : accountState === 'auth_failed'
                        ? $t('mikan.unsub.need_relogin')
                        : $t('mikan.expand.login_to_subscribe')
                  }}
                </p>
                <div class="pop__actions">
                  <ab-action-button
                    size="sm"
                    variant="primary"
                    @click="goLogin"
                  >
                    {{ $t('mikan.common.go_settings') }}
                  </ab-action-button>
                </div>
              </template>
            </div>

            <div
              v-if="rowError?.id === s.subgroup_id"
              class="sg__error"
              role="alert"
              @click.stop
            >
              <span>{{ rowError.text }}</span>
              <button
                v-if="rowError.login"
                type="button"
                class="sg__error-link"
                @click="goLogin"
              >
                {{ $t('mikan.common.go_settings') }}
              </button>
            </div>
          </div>
        </div>
      </div>

      <!-- Middle: the chosen subgroup's releases -->
      <div class="mx__col mx__col--mid">
        <template v-if="selected">
          <div class="mid__head">
            <div class="mid__title">
              <span class="mid__name">{{ selected.name }}</span>
              <span class="tag tag--gray">ID {{ selected.subgroup_id }}</span>
              <span v-if="selected.mikan_subscribed" class="tag tag--purple">
                ◆
                {{
                  $t('mikan.expand.aggregate_tag', {
                    lang: $t(languageKey(selected.language)),
                  })
                }}
              </span>
              <span v-if="selected.ab_active" class="tag tag--green"
                >◇ {{ $t('mikan.expand.ab_rule_tag') }}</span
              >
            </div>
            <div class="mid__tools">
              <ab-action-button size="sm" @click="copy(selected.rss_url)">
                {{ $t('mikan.expand.copy_rss') }}
              </ab-action-button>
              <ab-action-button
                size="sm"
                variant="soft"
                @click="addSingleFeed(selected)"
              >
                ＋ {{ $t('mikan.expand.add_single') }}
              </ab-action-button>
            </div>
          </div>

          <ol class="eps">
            <li v-if="selected.episodes.length === 0" class="mx__empty">
              {{ $t('mikan.expand.no_episodes') }}
            </li>
            <li
              v-for="(e, i) in selected.episodes"
              :key="episodeKey(e, i)"
              class="ep"
            >
              <div class="ep__title">{{ e.title }}</div>
              <div class="ep__bottom">
                <div class="ep__meta">
                  <span v-if="e.size" class="ep__size">{{ e.size }}</span>
                  <span v-if="e.published_at">{{
                    $t('mikan.expand.published', { date: e.published_at })
                  }}</span>
                </div>
                <div class="ep__actions">
                  <button
                    v-if="e.magnet"
                    type="button"
                    class="ep__act"
                    @click="copy(e.magnet)"
                  >
                    {{ $t('mikan.expand.copy_magnet') }}
                  </button>
                  <a
                    v-if="e.torrent_url"
                    class="ep__act"
                    :href="e.torrent_url"
                    target="_blank"
                    rel="noopener noreferrer"
                    download
                  >
                    {{ $t('mikan.expand.torrent') }}
                  </a>
                  <a
                    v-if="e.episode_url"
                    class="ep__act"
                    :href="e.episode_url"
                    target="_blank"
                    rel="noopener noreferrer"
                  >
                    {{ $t('mikan.expand.episode_page') }} ↗
                  </a>
                </div>
              </div>
            </li>
          </ol>

          <div class="mid__foot">
            <span>{{
              $t(
                'mikan.expand.shown_count',
                { n: selected.episodes.length },
                selected.episodes.length
              )
            }}</span>
            <ab-action-button size="sm" :href="selected.see_more_url">
              {{ $t('mikan.expand.see_more') }} ↗
            </ab-action-button>
          </div>
        </template>
        <p v-else class="mx__empty">{{ $t('mikan.expand.pick_subgroup') }}</p>
      </div>

      <!-- Right: the show -->
      <aside class="mx__col mx__col--right">
        <div class="info__poster">
          <ab-image
            :src="poster"
            :thumb="false"
            :aspect-ratio="fullscreen ? 1 / 1.4 : POSTER_WIDE"
            w-full
          ></ab-image>
          <span v-if="detail.mikan_subscribed" class="info__corner"
            >◆ {{ $t('mikan.page.mark_mikan') }}</span
          >
        </div>
        <div class="info__text">
          <div class="info__name">{{ title }}</div>
          <div v-if="detail.jp_title" class="info__jp">
            {{ detail.jp_title }}
          </div>
          <dl class="info__kv">
            <dt>{{ $t('mikan.expand.air_day') }}</dt>
            <dd>{{ detail.air_day ?? '—' }}</dd>
            <dt>{{ $t('mikan.expand.start_date') }}</dt>
            <dd>{{ mikanDate(detail.start_date) }}</dd>
            <dt>{{ $t('mikan.expand.official') }}</dt>
            <dd>
              <a
                v-if="detail.official_url"
                :href="detail.official_url"
                target="_blank"
                rel="noopener noreferrer"
              >
                {{ $t('mikan.expand.official_link') }} ↗
              </a>
              <span v-else>—</span>
            </dd>
            <dt>{{ $t('mikan.expand.show_rss') }}</dt>
            <dd>
              <button
                type="button"
                class="info__link"
                @click="copy(detail.rss_url)"
              >
                {{ $t('mikan.expand.copy_rss') }}
              </button>
            </dd>
          </dl>
        </div>
        <div class="info__ab">
          <div class="info__ab-title">AutoBangumi</div>
          <ul v-if="abRules.length" class="info__rules">
            <li
              v-for="r in abRules"
              :key="r.bangumi_id"
              :class="r.active ? 'is-on' : 'is-off'"
            >
              {{ ruleLine(r) }}
            </li>
          </ul>
          <p v-else class="info__none">{{ $t('mikan.expand.ab_none') }}</p>
          <p v-if="abSummary === 'unsubscribed'" class="info__none">
            {{ $t('mikan.expand.revive_hint') }}
          </p>
          <ab-action-button
            v-if="boundRssId !== null"
            size="sm"
            block
            :loading="refreshing"
            data-testid="refresh-my-bangumi"
            @click="refreshMyBangumi"
          >
            ⟳ {{ $t('mikan.expand.refresh_my_bangumi') }}
          </ab-action-button>
          <ab-action-button
            v-else-if="canWrite"
            size="sm"
            block
            variant="soft"
            :loading="account.busy === 'bind'"
            @click="bindMyBangumi"
          >
            {{ $t('mikan.account.bind') }}
          </ab-action-button>
          <ab-action-button
            v-else
            size="sm"
            block
            variant="soft"
            @click="goLogin"
          >
            {{ $t('mikan.common.go_settings') }}
          </ab-action-button>
        </div>
      </aside>
    </div>

    <ab-popup
      v-model:show="unsub.show"
      :title="
        unsub.sub
          ? $t('mikan.expand.unsub_title', { title, group: unsub.sub.name })
          : ''
      "
      css="w-420 max-w-92vw"
      :escape-close="!unsub.running"
    >
      <div v-if="unsub.sub" class="dlg">
        <p class="dlg__lead">
          {{
            $t('mikan.expand.unsub_lead', {
              group: unsub.sub.name,
              id: unsub.sub.subgroup_id,
            })
          }}
        </p>
        <mikan-keep-switch
          v-if="unsubHasCard"
          v-model="unsub.keep"
          :deletes="unsubDeletes"
        />
        <p v-else-if="unsubSingleFeed" class="dlg__info">
          {{ $t('mikan.expand.unsub_single_kept') }}
        </p>
        <p v-else class="dlg__info">{{ $t('mikan.expand.unsub_no_card') }}</p>
        <div v-if="!canWrite" class="dlg__error" role="alert">
          <span>{{
            accountState === 'site_changed'
              ? $t('mikan.unsub.need_site_login')
              : accountState === 'auth_failed'
                ? $t('mikan.unsub.need_relogin')
                : $t('mikan.unsub.need_login')
          }}</span>
          <ab-action-button
            size="sm"
            variant="primary"
            @click="
              unsub.show = false;
              goLogin();
            "
          >
            {{ $t('mikan.common.go_settings') }}
          </ab-action-button>
        </div>
        <div v-if="unsub.error" class="dlg__error" role="alert">
          {{ describe(unsub.error) }}
          <template v-if="unsub.error.pending_bangumi_ids?.length">
            {{
              $t('mikan.expand.pending_cards', {
                ids: unsub.error.pending_bangumi_ids
                  .map((id) => `#${id}`)
                  .join(', '),
              })
            }}
          </template>
        </div>
        <div class="dlg__footer">
          <ab-action-button
            :disabled="unsub.running"
            @click="unsub.show = false"
          >
            {{ $t('mikan.common.cancel') }}
          </ab-action-button>
          <ab-action-button
            :variant="unsubHasCard && !unsub.keep ? 'danger' : 'primary'"
            :loading="unsub.running"
            :disabled="!canWrite"
            data-testid="confirm-unsubscribe"
            @click="confirmUnsub"
          >
            {{
              unsubHasCard && !unsub.keep
                ? $t('mikan.unsub.submit_delete')
                : $t('mikan.unsub.submit_keep')
            }}
          </ab-action-button>
        </div>
      </div>
    </ab-popup>

    <ab-add-rss
      v-model:show="addRss.show"
      v-model:rss="addRss.rss"
    ></ab-add-rss>
  </section>
</template>

<style lang="scss" scoped>
$line: #ebe5f7;

.mx {
  overflow: hidden;
  border: 1.5px solid #d4c6f5;
  border-radius: 14px;
  background: #fff;
  box-shadow: 0 10px 28px rgba(45, 28, 95, 0.12);
  text-align: left;
}

.mx--full {
  position: fixed;
  inset: 0;
  // Above the page and its fixed bars (z-index auto), below ab-popup (10).
  z-index: 9;
  display: flex;
  flex-direction: column;
  border: none;
  border-radius: 0;
  box-shadow: none;
}

.mx__top {
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: 10px;
  padding: 10px 14px;
  background: linear-gradient(90.5deg, #492897 1.53%, #783674 96.48%);
  color: #fff;

  .mx--full & {
    position: relative;
    flex-shrink: 0;
    flex-wrap: wrap;
    padding: 12px 48px 12px 14px;
  }
}

.mx__title-wrap {
  display: flex;
  align-items: baseline;
  flex-wrap: wrap;
  gap: 4px 10px;
  min-width: 0;
}

.mx__title {
  margin: 0;
  font-size: 15px;
  font-weight: 800;
  line-height: 1.35;
  word-break: break-word;
}

.mx__jp,
.mx__id {
  font-size: 12px;
  opacity: 0.85;
}

.mx__badge {
  padding: 1px 8px;
  border-radius: 999px;
  background: #fff;
  color: #4b2ea8;
  font-size: 11px;
  font-weight: 700;
  align-self: center;
}

.mx__links {
  display: flex;
  align-items: center;
  gap: 6px;
  flex-shrink: 0;
}

.mx__ext {
  padding: 4px 10px;
  border-radius: 999px;
  background: rgba(255, 255, 255, 0.16);
  color: #fff;
  font-size: 12px;
  font-weight: 600;
  text-decoration: none;
  white-space: nowrap;

  &:hover {
    background: rgba(255, 255, 255, 0.28);
  }
}

.mx__close {
  display: inline-flex;
  padding: 5px;
  border: none;
  border-radius: 8px;
  background: transparent;
  color: rgba(255, 255, 255, 0.9);
  cursor: pointer;

  &:hover {
    background: rgba(255, 255, 255, 0.18);
  }

  .mx--full & {
    position: absolute;
    top: 10px;
    right: 10px;
  }
}

.mx__grid {
  display: grid;
  grid-template-columns: 240px minmax(0, 1fr) 216px;
  min-height: 420px;

  .mx--full & {
    display: flex;
    flex-direction: column;
    flex: 1;
    min-height: 0;
    overflow-y: auto;
  }
}

.mx__col {
  min-width: 0;
  display: flex;
  flex-direction: column;
}

.mx__col--left {
  border-right: 1px solid $line;
  background: #faf8ff;
}

.mx__col--mid {
  border-right: 1px solid $line;
}

.mx__col--right {
  gap: 12px;
  padding: 12px;
  background: #faf8ff;
}

.mx--full {
  .mx__col--left,
  .mx__col--mid {
    border-right: none;
    border-bottom: 1px solid $line;
  }

  .mx__col--right {
    order: -1;
    display: grid;
    grid-template-columns: 96px minmax(0, 1fr);
    align-items: start;
    border-bottom: 1px solid $line;
  }

  .info__ab {
    grid-column: 1 / -1;
  }
}

.mx__state {
  display: flex;
  flex-direction: column;
  align-items: center;
  gap: 10px;
  padding: 48px 16px;
  color: #6b6385;
  font-size: 13px;
  text-align: center;
}

.mx__empty {
  margin: 0;
  padding: 20px 10px;
  color: #6b6385;
  font-size: 12px;
  text-align: center;
  list-style: none;
}

/* left */
.mx__left-head {
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: 6px;
  padding: 10px 11px;
  border-bottom: 1px solid $line;
}

.mx__left-title {
  font-size: 12px;
  font-weight: 700;
  color: #3a2475;
}

.seg {
  display: inline-flex;
  overflow: hidden;
  border: 1px solid #d5c9f2;
  border-radius: 999px;
  background: #fff;
}

.seg__btn {
  padding: 3px 9px;
  border: none;
  background: transparent;
  color: #5b4d82;
  font-size: 11px;
  font-weight: 600;
  cursor: pointer;

  &.is-on {
    background: #6c46d9;
    color: #fff;
  }
}

.mx__sg-list {
  display: flex;
  flex-direction: column;
  gap: 6px;
  padding: 8px;
  max-height: 440px;
  overflow-y: auto;

  .mx--full & {
    max-height: none;
  }
}

.sg {
  display: flex;
  flex-direction: column;
  gap: 5px;
  padding: 8px 9px;
  border: 1.5px solid #e6dff6;
  border-radius: 10px;
  background: #fff;
  cursor: pointer;
  transition: border-color 0.14s ease;

  &:hover {
    border-color: #a98fed;
  }

  &:focus-visible {
    outline: 2px solid #8a6be0;
    outline-offset: 1px;
  }

  &.is-selected {
    border-color: #6c46d9;
    background: #f3eeff;
    box-shadow: 0 2px 8px rgba(108, 70, 217, 0.12);
  }
}

.sg__top {
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: 6px;
}

.sg__name {
  flex: 1;
  min-width: 0;
  padding: 0;
  border: 0;
  background: none;
  font: inherit;
  text-align: left;
  overflow: hidden;
  text-overflow: ellipsis;
  white-space: nowrap;
  font-size: 13px;
  font-weight: 700;
  color: #271d45;
  cursor: pointer;
}

.sg__name:focus-visible {
  outline: 2px solid #8a6be0;
  outline-offset: 2px;
  border-radius: 4px;
}

.chip {
  flex-shrink: 0;
  padding: 2px 9px;
  border: 1.5px solid #6c46d9;
  border-radius: 999px;
  background: #fff;
  color: #5b3cc4;
  font-size: 11px;
  font-weight: 700;
  cursor: pointer;
  white-space: nowrap;

  &:hover:not(:disabled) {
    background: #ede6ff;
  }

  &--on {
    background: #6c46d9;
    color: #fff;

    &:hover:not(:disabled) {
      background: #943c61;
      border-color: #943c61;
    }
  }

  &:disabled {
    opacity: 0.6;
    cursor: progress;
  }
}

.sg__meta {
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: 6px;
  font-size: 12px;
  color: #6b6385;
}

.sg__date {
  flex-shrink: 0;
  white-space: nowrap;
}

.sg__ab {
  min-width: 0;
  overflow: hidden;
  text-overflow: ellipsis;
  white-space: nowrap;

  &--on {
    color: #1f7a42;
    font-weight: 700;
  }

  &--off {
    color: #6b6385;
    font-weight: 600;
  }
}

.sg__error {
  display: flex;
  flex-wrap: wrap;
  align-items: center;
  gap: 6px;
  padding: 6px 8px;
  border-radius: 8px;
  background: #fff2f4;
  color: #a62639;
  font-size: 12px;
  font-weight: 600;
  cursor: default;
}

.sg__error-link {
  padding: 0;
  border: none;
  background: none;
  color: #4e3c94;
  font-weight: 700;
  text-decoration: underline;
  cursor: pointer;
}

.pop {
  display: flex;
  flex-direction: column;
  gap: 7px;
  margin-top: 2px;
  padding: 9px;
  border: 1.5px solid #8a6be0;
  border-radius: 9px;
  background: #fff;
  box-shadow: 0 4px 14px rgba(62, 36, 138, 0.15);
  cursor: default;
}

.pop__title {
  display: flex;
  justify-content: space-between;
  font-size: 12px;
  font-weight: 700;
  color: #3a2475;
}

.pop__x {
  padding: 0 2px;
  border: none;
  background: none;
  color: #6b6385;
  cursor: pointer;
}

.pop__langs {
  display: grid;
  grid-template-columns: repeat(3, 1fr);
  gap: 5px;
}

.pop__lang {
  padding: 5px 0;
  border: 1px solid #d4c9f0;
  border-radius: 7px;
  background: #faf8ff;
  color: #3e2e6b;
  font-size: 12px;
  font-weight: 600;
  cursor: pointer;

  &.is-on {
    border-color: #6c46d9;
    background: #6c46d9;
    color: #fff;
  }
}

.pop__note {
  margin: 0;
  font-size: 12px;
  line-height: 1.45;
  color: #746c8c;

  &--accent {
    color: #1f7a42;
    font-weight: 600;
  }
}

.pop__actions {
  display: flex;
  justify-content: flex-end;
  gap: 6px;
}

/* middle */
.mid__head {
  display: flex;
  flex-wrap: wrap;
  align-items: center;
  justify-content: space-between;
  gap: 8px;
  padding: 10px 13px;
  border-bottom: 1px solid #ece7f7;
  background: #fcfbfe;
}

.mid__title {
  display: flex;
  flex-wrap: wrap;
  align-items: center;
  gap: 6px;
  min-width: 0;
}

.mid__name {
  font-size: 13px;
  font-weight: 800;
  color: #2d1f59;
}

.mid__tools {
  display: flex;
  flex-wrap: wrap;
  gap: 6px;
}

.tag {
  padding: 2px 7px;
  border-radius: 999px;
  font-size: 11px;
  font-weight: 600;
  white-space: nowrap;

  &--gray {
    border: 1px solid #d9d5e6;
    background: #f0eef5;
    color: #5b546e;
  }

  &--purple {
    border: 1px solid #d1c2fb;
    background: #ede7ff;
    color: #522ec2;
  }

  &--green {
    border: 1px solid #bce8cc;
    background: #e8f8ee;
    color: #1f7a42;
  }
}

.eps {
  display: flex;
  flex-direction: column;
  gap: 6px;
  margin: 0;
  padding: 8px 12px;
  max-height: 400px;
  overflow-y: auto;
  list-style: none;

  .mx--full & {
    max-height: none;
  }
}

.ep {
  display: flex;
  flex-direction: column;
  gap: 6px;
  padding: 8px 10px;
  border: 1px solid #eee9f8;
  border-radius: 9px;

  &:hover {
    border-color: #dcd2f5;
    background: #faf8ff;
  }
}

.ep__title {
  font-size: 12px;
  font-weight: 600;
  line-height: 1.45;
  color: #241d3b;
  word-break: break-word;
}

.ep__bottom {
  display: flex;
  flex-wrap: wrap;
  align-items: center;
  justify-content: space-between;
  gap: 6px;
  font-size: 12px;
  color: #6e6687;
}

.ep__meta {
  display: flex;
  flex-wrap: wrap;
  align-items: center;
  gap: 8px;
}

.ep__size {
  padding: 1px 6px;
  border-radius: 5px;
  background: #f3f0fa;
  color: #473775;
  font-family: ui-monospace, SFMono-Regular, Menlo, monospace;
  font-size: 11px;
  font-weight: 600;
}

.ep__actions {
  display: flex;
  flex-wrap: wrap;
  gap: 6px;
}

.ep__act {
  padding: 3px 8px;
  border: none;
  border-radius: 6px;
  background: #f3efff;
  color: #522ec2;
  font-size: 11px;
  font-weight: 600;
  text-decoration: none;
  cursor: pointer;

  &:hover {
    background: #e3d7ff;
  }
}

.mid__foot {
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: 8px;
  margin-top: auto;
  padding: 8px 12px;
  border-top: 1px solid #f0ebf8;
  background: #fcfbfe;
  font-size: 12px;
  color: #6b6385;
}

/* right */
.info__poster {
  position: relative;
  overflow: hidden;
  border-radius: 10px;
  box-shadow: 0 4px 12px rgba(45, 28, 95, 0.16);
}

.info__corner {
  position: absolute;
  top: 6px;
  right: 6px;
  padding: 2px 7px;
  border-radius: 999px;
  background: rgba(255, 255, 255, 0.92);
  color: #4b2ea8;
  font-size: 11px;
  font-weight: 700;
}

.info__text {
  display: flex;
  flex-direction: column;
  gap: 4px;
  min-width: 0;
}

.info__name {
  font-size: 13px;
  font-weight: 800;
  line-height: 1.4;
  color: #2d1f59;
  word-break: break-word;
}

.info__jp {
  font-size: 12px;
  color: #6b6385;
  word-break: break-word;
}

.info__kv {
  display: grid;
  grid-template-columns: max-content minmax(0, 1fr);
  gap: 5px 10px;
  margin: 6px 0 0;
  font-size: 12px;
  color: #433a5e;

  dt {
    color: #6b6385;
  }

  dd {
    margin: 0;
    min-width: 0;
    text-align: right;
    font-weight: 600;
    word-break: break-word;
  }

  a,
  .info__link {
    padding: 0;
    border: none;
    background: none;
    color: #5b3cc4;
    font: inherit;
    font-weight: 600;
    text-decoration: none;
    cursor: pointer;

    &:hover {
      text-decoration: underline;
    }
  }
}

.info__ab {
  display: flex;
  flex-direction: column;
  gap: 6px;
  padding: 9px 10px;
  border: 1px solid #e3dcf5;
  border-radius: 10px;
  background: #fff;
  font-size: 12px;
}

.info__ab-title {
  font-weight: 700;
  color: #3a2475;
}

.info__rules {
  display: flex;
  flex-direction: column;
  gap: 3px;
  margin: 0;
  padding: 0;
  list-style: none;

  li {
    word-break: break-word;
  }

  .is-on {
    color: #1f7a42;
    font-weight: 600;
  }

  .is-off {
    color: #6b6385;
  }
}

.info__none {
  margin: 0;
  color: #6b6385;
  line-height: 1.45;
}

/* skeleton */
.sk {
  border-radius: 8px;
  background: linear-gradient(90deg, #eeebf5 25%, #f7f5fb 50%, #eeebf5 75%);
  background-size: 200% 100%;
  animation: mx-shimmer 1.2s ease-in-out infinite;

  &--row {
    height: 52px;
    margin: 8px;
  }

  &--ep {
    height: 58px;
    margin: 8px 12px 0;
  }

  &--poster {
    aspect-ratio: 1.1;
    border-radius: 10px;

    .mx--full & {
      aspect-ratio: 1 / 1.4;
    }
  }

  &--line {
    height: 14px;
  }
}

@keyframes mx-shimmer {
  0% {
    background-position: 200% 0;
  }
  100% {
    background-position: -200% 0;
  }
}

/* dialog */
.dlg {
  display: flex;
  flex-direction: column;
  gap: 12px;
  text-align: left;
  font-size: 13px;
  color: #2c2547;
}

.dlg__lead {
  margin: 0;
  line-height: 1.55;
}

.dlg__info {
  margin: 0;
  padding: 9px 12px;
  border: 1px solid #d2defc;
  border-radius: 10px;
  background: #f2f5ff;
  color: #2f4b8f;
  font-size: 12px;
}

.dlg__error {
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: 8px;
  padding: 9px 12px;
  border: 1px solid #f5bcc4;
  border-radius: 10px;
  background: #fff2f4;
  color: #a62639;
  font-size: 12px;
  font-weight: 600;
}

.dlg__footer {
  display: flex;
  justify-content: flex-end;
  gap: 8px;
}
</style>
