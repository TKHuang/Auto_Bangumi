<script lang="ts" setup>
import { Search } from '@icon-park/vue-next';
import { useElementSize } from '@vueuse/core';
import type {
  MikanApiError,
  MikanCard,
  MikanCatalog,
  MikanDayGroup,
} from '#/mikan';
import {
  DAY_ORDER,
  errorKey,
  filterGroups,
  isFollowed,
  needsRelogin,
} from '@/utils/mikan';

definePage({
  name: 'Mikan',
});

const { t, returnUserLangText } = useMyI18n();
const { isMobile } = useBreakpointQuery();
const router = useRouter();
const message = useMessage();
const account = useMikanAccountStore();
const { status, state, boundRss, busy, openCommands } = storeToRefs(account);

const catalog = ref<MikanCatalog | null>(null);
const loading = ref(false);
const error = ref<MikanApiError | null>(null);
const seasonKey = ref('');

const day = ref<number | null>(null);
const onlySubscribed = ref(false);

const query = ref('');
const searching = ref(false);
const searchResults = ref<MikanCard[] | null>(null);
const searchedFor = ref('');

const bannerHidden = ref(false);
const selected = ref<{ group: number; id: number } | null>(null);

function describe(err: MikanApiError) {
  const key = errorKey(err);
  if (key) return t(key);
  return (
    returnUserLangText({ en: err.msg_en, 'zh-CN': err.msg_zh }) ||
    t('mikan.errors.generic')
  );
}

async function loadCatalog(
  year?: number,
  season?: string,
  { quiet = false } = {}
) {
  if (!quiet) loading.value = true;
  error.value = null;
  try {
    const data = await apiMikan.catalog(year, season);
    catalog.value = data;
    seasonKey.value = `${data.year}-${data.season}`;
    // Reading the catalog may have renewed the saved login, or found that
    // Mikan refuses it; the saved state says which (no Mikan call).
    account.load();
  } catch (err) {
    if (!quiet) error.value = err as MikanApiError;
  } finally {
    loading.value = false;
  }
}

function onSeason(key: string) {
  const option = catalog.value?.seasons.find(
    (s) => `${s.year}-${s.season}` === key
  );
  if (!option) return;
  selected.value = null;
  loadCatalog(option.year, option.season);
}

async function runSearch() {
  const q = query.value.trim();
  if (!q) return clearSearch();
  searching.value = true;
  error.value = null;
  selected.value = null;
  try {
    const data = await apiMikan.search(q);
    searchResults.value = data.results;
    searchedFor.value = data.query;
  } catch (err) {
    error.value = err as MikanApiError;
  } finally {
    searching.value = false;
  }
}

function clearSearch() {
  query.value = '';
  searchResults.value = null;
  searchedFor.value = '';
  selected.value = null;
}

/** After a subscribe, an unsubscribe or a refresh: reread without a skeleton. */
function reloadQuietly() {
  if (searchResults.value !== null) {
    apiMikan.search(searchedFor.value).then(
      (data) => (searchResults.value = data.results),
      () => {}
    );
  } else if (catalog.value) {
    loadCatalog(catalog.value.year, catalog.value.season, { quiet: true });
  }
}

// The full-screen panel is teleported to <body>, outside this kept-alive
// page, so it hides while another page shows.
const pageActive = ref(true);
onDeactivated(() => (pageActive.value = false));

onActivated(() => {
  pageActive.value = true;
  account.load();
  if (!catalog.value && !loading.value) loadCatalog();
  else reloadQuietly();
});

watch(
  () => [state.value, status.value?.username],
  (now, before) => {
    if (before && (now[0] !== before[0] || now[1] !== before[1]))
      reloadQuietly();
  }
);

// A change that was open is finished: both sides may read differently now.
watch(
  () => openCommands.value.length,
  (now, before) => {
    if (now < before && pageActive.value) reloadQuietly();
  }
);

const inSearch = computed(() => searchResults.value !== null);
const mikanKnown = computed(
  () => state.value === 'logged_in' && !inSearch.value
);

const SEARCH_GROUP = -1;

const groups = computed<MikanDayGroup[]>(() => {
  if (inSearch.value) {
    const cards = onlySubscribed.value
      ? searchResults.value!.filter(isFollowed)
      : searchResults.value!;
    return cards.length
      ? [{ day_of_week: SEARCH_GROUP, label: '', cards }]
      : [];
  }
  if (!catalog.value) return [];
  return filterGroups(catalog.value.groups, {
    day: day.value,
    onlySubscribed: onlySubscribed.value,
  });
});

const dayPills = computed(() => {
  const present = new Set(
    catalog.value?.groups.map((g) => g.day_of_week) ?? []
  );
  return DAY_ORDER.filter((d) => present.has(d));
});

function dayLabel(d: number) {
  return t(`mikan.page.day.${d}`);
}

// ------------------------------------------------------------ card grid

const MIN_CARD = 150;
const GAP = 14;
const gridHost = ref<HTMLElement | null>(null);
const { width } = useElementSize(gridHost);
const cols = computed(() =>
  isMobile.value
    ? 2
    : Math.max(1, Math.floor((width.value + GAP) / (MIN_CARD + GAP)))
);

function isSelected(group: number, id: number) {
  return selected.value?.group === group && selected.value.id === id;
}

/** The index in ``cards`` after which the open show unfolds: its row's end. */
function unfoldAfter(group: MikanDayGroup): number {
  if (isMobile.value || selected.value?.group !== group.day_of_week) return -1;
  const at = group.cards.findIndex((c) => c.bangumi_id === selected.value!.id);
  if (at < 0) return -1;
  const rowEnd = Math.floor(at / cols.value) * cols.value + cols.value - 1;
  return Math.min(rowEnd, group.cards.length - 1);
}

let expandEl: HTMLElement | null = null;
function setExpandEl(el: unknown) {
  expandEl = el instanceof HTMLElement ? el : null;
}

function open(group: number, card: MikanCard) {
  if (isSelected(group, card.bangumi_id)) {
    selected.value = null;
    return;
  }
  selected.value = { group, id: card.bangumi_id };
  if (!isMobile.value) {
    nextTick(() =>
      expandEl?.scrollIntoView({ block: 'nearest', behavior: 'smooth' })
    );
  }
}

const selectedCard = computed(() => {
  if (!selected.value) return null;
  for (const g of groups.value) {
    if (g.day_of_week !== selected.value.group) continue;
    const found = g.cards.find((c) => c.bangumi_id === selected.value!.id);
    if (found) return found;
  }
  return null;
});

watch(groups, () => {
  if (selected.value && !selectedCard.value) selected.value = null;
});

// ------------------------------------------------------------ account strip

function goSettings() {
  router.push({ path: '/config', query: { panel: 'mikan' } });
}

async function bind() {
  const err = await account.bindRss();
  if (err) message.error(describe(err));
  else message.success(t('mikan.account.bind_done'));
}

const showBanner = computed(
  () =>
    !bannerHidden.value && state.value !== 'logged_in' && status.value !== null
);
</script>

<template>
  <div class="mp" data-testid="mikan-page">
    <div
      v-if="showBanner"
      class="mp__banner"
      :class="{ 'mp__banner--warn': needsRelogin(state) }"
      role="status"
    >
      <span>
        {{
          state === 'auth_failed'
            ? $t('mikan.page.banner_auth_failed')
            : state === 'site_changed'
              ? $t('mikan.page.banner_site_changed')
              : $t('mikan.page.banner_logged_out')
        }}
      </span>
      <span class="mp__banner-actions">
        <ab-action-button size="sm" variant="primary" @click="goSettings">
          {{ $t('mikan.common.go_settings') }}
        </ab-action-button>
        <button
          type="button"
          class="mp__banner-x"
          :aria-label="$t('mikan.common.close')"
          @click="bannerHidden = true"
        >
          ✕
        </button>
      </span>
    </div>

    <mikan-open-commands :commands="openCommands" />

    <div class="mp__toolbar">
      <div class="mp__row">
        <div class="mp__left">
          <select
            v-if="catalog"
            class="mp__season"
            :value="seasonKey"
            :disabled="inSearch || loading"
            :aria-label="$t('mikan.page.season')"
            @change="onSeason(($event.target as HTMLSelectElement).value)"
          >
            <option
              v-for="s in catalog.seasons"
              :key="`${s.year}-${s.season}`"
              :value="`${s.year}-${s.season}`"
            >
              {{ s.label }}
            </option>
          </select>

          <form class="mp__search" role="search" @submit.prevent="runSearch">
            <Search size="15" class="mp__search-icon" />
            <input
              v-model="query"
              class="mp__search-input"
              type="search"
              maxlength="100"
              :placeholder="$t('mikan.page.search_placeholder')"
              data-testid="mikan-search"
            />
          </form>
        </div>

        <div class="mp__right">
          <button
            type="button"
            class="pill-state"
            :class="`pill-state--${state}`"
            :title="$t('mikan.page.account_hint')"
            @click="goSettings"
          >
            <template v-if="state === 'logged_in'"
              >● {{ status?.username }}</template
            >
            <template v-else-if="needsRelogin(state)"
              >⚠ {{ $t(`mikan.account.badge.${state}`) }}</template
            >
            <template v-else
              >○ {{ $t('mikan.account.badge.logged_out') }}</template
            >
          </button>
          <template v-if="state === 'logged_in'">
            <span v-if="boundRss" class="pill-state pill-state--feed">
              {{ $t('mikan.page.feed_bound', { id: boundRss.rss_id }) }}
            </span>
            <ab-action-button
              v-else
              size="sm"
              variant="soft"
              :loading="busy === 'bind'"
              @click="bind"
            >
              {{ $t('mikan.account.bind') }}
            </ab-action-button>
          </template>
        </div>
      </div>

      <div class="mp__row mp__row--filters">
        <div v-if="!inSearch" class="mp__days" role="tablist">
          <button
            type="button"
            class="day"
            :class="{ 'is-on': day === null }"
            @click="day = null"
          >
            {{ $t('mikan.page.all_days') }}
          </button>
          <button
            v-for="d in dayPills"
            :key="d"
            type="button"
            class="day"
            :class="{ 'is-on': day === d }"
            @click="day = day === d ? null : d"
          >
            {{ $t(`mikan.page.day_short.${d}`) }}
          </button>
        </div>
        <div v-else class="mp__search-head">
          <span>{{
            $t(
              'mikan.page.search_results',
              { q: searchedFor, n: searchResults?.length ?? 0 },
              searchResults?.length ?? 0
            )
          }}</span>
          <ab-action-button size="sm" @click="clearSearch">{{
            $t('mikan.page.back_to_season')
          }}</ab-action-button>
        </div>
        <ab-checkbox v-model="onlySubscribed" small class="mp__only">
          <template #after>
            <span
              class="mp__only-text"
              :title="$t('mikan.page.only_subscribed_hint')"
              >{{ $t('mikan.page.only_subscribed') }}</span
            >
          </template>
        </ab-checkbox>
      </div>
    </div>

    <div ref="gridHost" class="mp__content">
      <div
        v-if="loading || searching"
        class="mp__grid"
        :style="{ gridTemplateColumns: `repeat(${cols}, minmax(0, 1fr))` }"
      >
        <ab-skeleton-card v-for="i in cols * 2" :key="i" :lines="2" />
      </div>

      <div v-else-if="error" class="mp__state">
        <p>{{ describe(error) }}</p>
        <ab-action-button
          size="sm"
          variant="primary"
          @click="inSearch || query ? runSearch() : loadCatalog()"
        >
          {{ $t('mikan.common.retry') }}
        </ab-action-button>
      </div>

      <div v-else-if="groups.length === 0" class="mp__state">
        <p>
          {{
            onlySubscribed
              ? $t('mikan.page.empty_followed')
              : inSearch
                ? $t('mikan.page.empty_search')
                : $t('mikan.page.empty_season')
          }}
        </p>
      </div>

      <template v-else>
        <section v-for="g in groups" :key="g.day_of_week" class="mp__group">
          <h3 v-if="g.day_of_week !== SEARCH_GROUP" class="mp__group-head">
            <span>{{ dayLabel(g.day_of_week) }}</span>
            <span class="mp__group-line"></span>
            <span class="mp__group-count">{{
              $t('mikan.page.count', { n: g.cards.length }, g.cards.length)
            }}</span>
          </h3>
          <div
            class="mp__grid"
            :style="{ gridTemplateColumns: `repeat(${cols}, minmax(0, 1fr))` }"
          >
            <template v-for="(c, i) in g.cards" :key="c.bangumi_id">
              <mikan-card
                :card="c"
                :mikan-known="mikanKnown"
                :selected="isSelected(g.day_of_week, c.bangumi_id)"
                @open="open(g.day_of_week, c)"
              />
              <div
                v-if="i === unfoldAfter(g) && selected"
                :ref="setExpandEl"
                class="mp__unfold"
              >
                <mikan-expand
                  :key="selected.id"
                  :mikan-id="selected.id"
                  :card="selectedCard"
                  :account-state="state"
                  :bound-rss-id="boundRss?.enabled ? boundRss.rss_id : null"
                  @close="selected = null"
                  @changed="reloadQuietly"
                />
              </div>
            </template>
          </div>
        </section>
      </template>
    </div>

    <Teleport to="body">
      <mikan-expand
        v-if="isMobile && selected && pageActive"
        :key="selected.id"
        fullscreen
        :mikan-id="selected.id"
        :card="selectedCard"
        :account-state="state"
        :bound-rss-id="boundRss?.enabled ? boundRss.rss_id : null"
        @close="selected = null"
        @changed="reloadQuietly"
      />
    </Teleport>
  </div>
</template>

<style lang="scss" scoped>
.mp {
  display: flex;
  flex-direction: column;
  gap: 12px;
  flex-grow: 1;
  margin-top: 12px;
  overflow-y: auto;
  overflow-x: hidden;
  padding-bottom: 16px;
}

.mp__banner {
  display: flex;
  flex-wrap: wrap;
  align-items: center;
  justify-content: space-between;
  gap: 8px;
  padding: 9px 12px;
  border: 1px solid #d2defc;
  border-radius: 10px;
  background: #f2f5ff;
  color: #2f4b8f;
  font-size: 13px;

  &--warn {
    border-color: #f4d28b;
    background: #fff8e8;
    color: #7a4a00;
  }
}

.mp__banner-actions {
  display: inline-flex;
  align-items: center;
  gap: 6px;
}

.mp__banner-x {
  padding: 2px 6px;
  border: none;
  background: none;
  color: inherit;
  opacity: 0.7;
  cursor: pointer;
}

.mp__toolbar {
  display: flex;
  flex-direction: column;
  gap: 10px;
  padding: 12px 14px;
  border: 1px solid #e5dff4;
  border-radius: 12px;
  background: #fff;
}

.mp__row {
  display: flex;
  flex-wrap: wrap;
  align-items: center;
  justify-content: space-between;
  gap: 10px;

  &--filters {
    flex-wrap: nowrap;
  }
}

.mp__left,
.mp__right {
  display: flex;
  flex-wrap: wrap;
  align-items: center;
  gap: 8px;
  min-width: 0;
}

.mp__season {
  height: 32px;
  padding: 0 28px 0 12px;
  border: 1.5px solid #d5c9f2;
  border-radius: 999px;
  background: #faf8ff
    url("data:image/svg+xml,%3Csvg xmlns='http://www.w3.org/2000/svg' width='10' height='6'%3E%3Cpath d='M0 0l5 6 5-6z' fill='%234e3c94'/%3E%3C/svg%3E")
    no-repeat right 11px center;
  appearance: none;
  color: #3c247c;
  font-size: 13px;
  font-weight: 700;
  cursor: pointer;

  &:disabled {
    opacity: 0.55;
    cursor: not-allowed;
  }
}

.mp__search {
  position: relative;
  display: flex;
  align-items: center;
  width: 260px;
  max-width: 100%;
}

.mp__search-icon {
  position: absolute;
  left: 11px;
  color: #6b6385;
  pointer-events: none;
}

.mp__search-input {
  width: 100%;
  height: 32px;
  padding: 0 12px 0 32px;
  border: 1.5px solid #d5cfe8;
  border-radius: 999px;
  outline: none;
  font-size: 13px;

  &:focus {
    border-color: #8a6be0;
  }
}

.pill-state {
  max-width: 220px;
  padding: 4px 10px;
  overflow: hidden;
  border: 1px solid transparent;
  border-radius: 999px;
  font-size: 12px;
  font-weight: 700;
  text-overflow: ellipsis;
  white-space: nowrap;
  cursor: pointer;

  &--logged_in {
    border-color: #bce8cc;
    background: #e8f8ee;
    color: #1f7a42;
  }

  &--auth_failed,
  &--site_changed {
    border-color: #f4d28b;
    background: #fff4df;
    color: #9a5d00;
  }

  &--logged_out {
    border-color: #d9d5e6;
    background: #f0eef5;
    color: #5b546e;
  }

  &--feed {
    border-color: #d1c2fb;
    background: #ede7ff;
    color: #522ec2;
    cursor: default;
  }
}

.mp__days {
  display: flex;
  flex-wrap: wrap;
  gap: 6px;
  min-width: 0;
}

.day {
  flex-shrink: 0;
  padding: 4px 11px;
  border: 1px solid #d8d1ee;
  border-radius: 999px;
  background: #fff;
  color: #302847;
  font-size: 12px;
  font-weight: 600;
  cursor: pointer;

  &:hover {
    border-color: #a58fe0;
  }

  &.is-on {
    border-color: #5b3cc4;
    background: #5b3cc4;
    color: #fff;
  }
}

.mp__search-head {
  display: flex;
  flex-wrap: wrap;
  align-items: center;
  gap: 10px;
  min-width: 0;
  font-size: 13px;
  font-weight: 600;
  color: #3c247c;
}

.mp__only {
  flex-shrink: 0;
}

.mp__only-text {
  font-size: 13px;
  color: #3c3354;
  white-space: nowrap;
}

.mp__content {
  display: flex;
  flex-direction: column;
  gap: 18px;
  min-width: 0;
}

.mp__group {
  display: flex;
  flex-direction: column;
  gap: 10px;
}

.mp__group-head {
  display: flex;
  align-items: center;
  gap: 10px;
  margin: 0;
  font-size: 15px;
  font-weight: 800;
  color: #3c247c;
}

.mp__group-line {
  flex: 1;
  height: 1px;
  background: #dfd9ef;
}

.mp__group-count {
  font-size: 12px;
  font-weight: 600;
  color: #6b6385;
}

.mp__grid {
  display: grid;
  gap: 14px;
}

.mp__unfold {
  grid-column: 1 / -1;
  scroll-margin: 12px;
}

.mp__state {
  display: flex;
  flex-direction: column;
  align-items: center;
  gap: 10px;
  padding: 56px 16px;
  border: 1px dashed #d8d1ee;
  border-radius: 12px;
  background: #fff;
  color: #6b6385;
  font-size: 13px;
  text-align: center;
}

@media (max-width: 1023px) {
  .mp__row--filters {
    flex-direction: column;
    align-items: stretch;
  }

  .mp__left,
  .mp__search {
    width: 100%;
  }

  .mp__search {
    flex: 1;
  }

  .mp__grid {
    gap: 10px;
  }
}
</style>
