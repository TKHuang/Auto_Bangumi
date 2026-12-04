<script lang="tsx" setup>
import {
  Calendar,
  Download,
  History,
  Home,
  HourglassFull,
  Log,
  Logout,
  MenuUnfold,
  More,
  Play,
  Protect,
  SettingTwo,
  TvOne,
  VideoOne,
} from '@icon-park/vue-next';
import rssSvg from '@/assets/rss.svg?raw';
import { CONFLICTS_TTL } from '@/store/versionCenter';
import { LEDGER_TTL } from '@/store/ledger';
import { MIKAN_STATUS_TTL } from '@/store/mikanAccount';
import { moreSignal, splitMobileNav } from './mobile-nav';

const props = withDefaults(
  defineProps<{
    open?: boolean;
  }>(),
  {
    open: false,
  }
);

const { t } = useMyI18n();
const { logout } = useAuth();
const route = useRoute();
const versionCenter = useVersionCenterStore();
const { conflictCount } = storeToRefs(versionCenter);
const ledger = useLedgerStore();
const versionBadge = computed(() =>
  ledger.mode === 'ledger' ? ledger.badgeCount : conflictCount.value
);

// The badge reads once, then every CONFLICTS_TTL while the tab is visible;
// changing pages reuses the stores' reads. The file ledger (PikPak) counts
// what waits for the owner there; otherwise the version conflicts do.
const conflictsPoll = useVisibleInterval(
  async () => {
    await ledger.refreshBadge();
    if (ledger.mode !== 'ledger') await versionCenter.refreshConflicts();
  },
  Math.min(CONFLICTS_TTL, LEDGER_TTL)
);
conflictsPoll.resume();

// The Mikan entry lights a dot when Mikan refused the saved password.
const mikanAccount = useMikanAccountStore();
const { needsAttention: mikanNeedsLogin } = storeToRefs(mikanAccount);
useVisibleInterval(() => mikanAccount.load(), MIKAN_STATUS_TTL).resume();

const show = ref(props.open);
const toggle = () => (show.value = !show.value);

const RSS = h('span', { class: 'sidebar-rss', innerHTML: rssSvg });

const items = [
  {
    id: 1,
    icon: Home,
    label: () => t('sidebar.homepage'),
    path: '/bangumi',
  },
  {
    id: 2,
    icon: Calendar,
    label: () => t('sidebar.calendar'),
    path: '/calendar',
    hidden: true,
  },
  {
    id: 3,
    icon: RSS,
    label: () => t('sidebar.rss'),
    path: '/rss',
  },
  {
    id: 12,
    icon: TvOne,
    label: () => t('sidebar.mikan'),
    path: '/mikan',
    dot: () => mikanNeedsLogin.value,
  },
  {
    id: 4,
    icon: Play,
    label: () => t('sidebar.player'),
    path: '/player',
  },
  {
    id: 5,
    icon: Download,
    label: () => t('sidebar.downloader'),
    path: '/downloader',
    hidden: localStorage.getItem('enable_downloader_iframe') !== '1',
  },
  {
    id: 6,
    icon: Log,
    label: () => t('sidebar.log'),
    path: '/log',
  },
  {
    id: 7,
    icon: SettingTwo,
    label: () => t('sidebar.config'),
    path: '/config',
  },
  {
    id: 8,
    icon: VideoOne,
    label: () => t('sidebar.series'),
    path: '/series',
  },
  {
    id: 9,
    icon: HourglassFull,
    label: () => t('sidebar.pending'),
    path: '/pending-resolution',
  },
  {
    id: 10,
    icon: History,
    label: () => t('sidebar.merge'),
    path: '/merge-history',
  },
  {
    id: 11,
    icon: Protect,
    label: () => t('sidebar.version_center'),
    path: '/version-center',
    badge: () => versionBadge.value,
  },
];

// The phone's bar: four entries and a "more" sheet with the rest.
const mobileNav = computed(() => splitMobileNav(items, [4]));
const more = computed(() => moreSignal(mobileNav.value.more, route.path));
const moreOpen = ref(false);
const moreButton = ref<HTMLButtonElement | null>(null);
const moreSheet = ref<HTMLElement | null>(null);

watch(
  () => route.path,
  () => (moreOpen.value = false)
);

async function toggleMore() {
  moreOpen.value = !moreOpen.value;
  if (moreOpen.value) {
    await nextTick();
    moreSheet.value?.querySelector<HTMLElement>('a, button')?.focus();
  }
}

function closeMore() {
  moreOpen.value = false;
  moreButton.value?.focus();
}

function onMoreKeydown(e: KeyboardEvent) {
  if (e.key !== 'Escape' || !moreOpen.value) return;
  e.preventDefault();
  e.stopPropagation();
  closeMore();
}

function onDocumentPointer(e: PointerEvent) {
  const target = e.target as Node;
  if (
    moreOpen.value &&
    !moreSheet.value?.contains(target) &&
    !moreButton.value?.contains(target)
  ) {
    moreOpen.value = false;
  }
}

onMounted(() => document.addEventListener('pointerdown', onDocumentPointer));
onUnmounted(() =>
  document.removeEventListener('pointerdown', onDocumentPointer)
);
</script>

<template>
  <media-query>
    <nav
      class="side"
      :class="show && 'side--open'"
      :aria-label="$t('sidebar.title')"
      data-testid="sidebar"
    >
      <button
        type="button"
        class="side__row side__toggle"
        :title="$t('sidebar.title')"
        :aria-expanded="show"
        data-testid="sidebar-toggle"
        @click="toggle"
      >
        <span class="sidebar-icon">
          <MenuUnfold
            :size="24"
            class="side__toggle-icon"
            :class="show && 'side__toggle-icon--open'"
          />
        </span>
        <span class="side__label">{{ $t('sidebar.title') }}</span>
      </button>

      <div class="side__items">
        <RouterLink
          v-for="i in items"
          v-show="!i.hidden"
          :key="i.id"
          :to="i.path"
          replace
          class="side__row"
          :class="route.path === i.path && 'side__row--active'"
          :title="i.label()"
          :aria-label="
            i.badge && i.badge() > 0
              ? $t('sidebar.with_count', { label: i.label(), count: i.badge() })
              : i.label()
          "
          :aria-current="route.path === i.path ? 'page' : undefined"
        >
          <span class="sidebar-icon">
            <Component :is="i.icon" :size="24" />
            <span
              v-if="i.badge && i.badge() > 0"
              class="sidebar-badge"
              data-testid="version-center-badge"
            >
              {{ i.badge() }}
            </span>
            <span
              v-if="i.dot && i.dot()"
              class="sidebar-dot"
              data-testid="mikan-attention-dot"
              :title="$t(`mikan.account.badge.${mikanAccount.state}`)"
            ></span>
          </span>
          <span class="side__label">{{ i.label() }}</span>
        </RouterLink>
      </div>

      <button
        type="button"
        class="side__row side__exit"
        :title="$t('sidebar.logout')"
        @click="logout"
      >
        <span class="sidebar-icon"><Logout :size="24" /></span>
        <span class="side__label">{{ $t('sidebar.logout') }}</span>
      </button>
    </nav>

    <template #mobile>
      <nav
        class="mnav"
        :aria-label="$t('sidebar.title')"
        @keydown="onMoreKeydown"
      >
        <RouterLink
          v-for="i in mobileNav.bar"
          :key="i.id"
          :to="i.path"
          replace
          class="mnav__item"
          :class="route.path === i.path && 'mnav__item--active'"
          :aria-label="i.label()"
          :title="i.label()"
        >
          <span class="sidebar-icon">
            <Component :is="i.icon" :size="22" />
            <span v-if="i.badge && i.badge() > 0" class="sidebar-badge">
              {{ i.badge() }}
            </span>
            <span v-if="i.dot && i.dot()" class="sidebar-dot"></span>
          </span>
        </RouterLink>

        <button
          ref="moreButton"
          type="button"
          class="mnav__item"
          :class="(more.active || moreOpen) && 'mnav__item--active'"
          :aria-label="$t('sidebar.more')"
          :title="$t('sidebar.more')"
          :aria-expanded="moreOpen"
          aria-controls="mnav-more"
          data-testid="mobile-nav-more"
          @click="toggleMore"
        >
          <span class="sidebar-icon">
            <More :size="22" />
            <span v-if="more.badge > 0" class="sidebar-badge">
              {{ more.badge }}
            </span>
            <span v-else-if="more.dot" class="sidebar-dot"></span>
          </span>
        </button>

        <Transition name="mnav-sheet">
          <div
            v-if="moreOpen"
            id="mnav-more"
            ref="moreSheet"
            class="mnav__sheet"
            data-testid="mobile-nav-sheet"
          >
            <RouterLink
              v-for="i in mobileNav.more"
              :key="i.id"
              :to="i.path"
              replace
              class="mnav__row"
              :class="route.path === i.path && 'mnav__row--active'"
              :aria-current="route.path === i.path ? 'page' : undefined"
            >
              <Component :is="i.icon" :size="20" />
              <span class="mnav__label">{{ i.label() }}</span>
              <span v-if="i.badge && i.badge() > 0" class="mnav__count">
                {{ i.badge() }}
              </span>
              <span v-if="i.dot && i.dot()" class="mnav__dot"></span>
            </RouterLink>
            <button
              type="button"
              class="mnav__row mnav__row--exit"
              @click="logout"
            >
              <Logout :size="20" />
              <span class="mnav__label">{{ $t('sidebar.logout') }}</span>
            </button>
          </div>
        </Transition>
      </nav>
    </template>
  </media-query>
</template>

<style scoped>
/*
 * Desktop sidebar: collapsed shows icons only, open shows every label in
 * full. --side-open fits the longest label of every language at 15px.
 * Labels of a collapsed bar are hidden (not just clipped), and the bar
 * clips instead of hiding its overflow, so find-in-page, focus or a test
 * driver can never scroll it sideways into a half-open state.
 */
.side {
  --side-closed: 72px;
  --side-open: 232px;
  --side-ease: cubic-bezier(0.2, 0, 0, 1);

  display: flex;
  flex-direction: column;
  flex-shrink: 0;
  gap: 2px;
  width: var(--side-closed);
  padding: 8px;
  overflow: clip;
  border-radius: 16px;
  background: linear-gradient(180deg, #492897 0%, #783674 100%);
  color: #fff;
  transition: width 0.22s var(--side-ease);
}

.side--open {
  width: var(--side-open);
}

.side__items {
  display: flex;
  flex-direction: column;
  gap: 2px;
}

.side__row {
  display: flex;
  align-items: center;
  gap: 14px;
  width: 100%;
  min-height: 44px;
  padding: 0 16px;
  border: 0;
  border-radius: 10px;
  background: transparent;
  color: inherit;
  font: inherit;
  font-size: 15px;
  font-weight: 500;
  line-height: 20px;
  text-align: left;
  white-space: nowrap;
  cursor: pointer;
  user-select: none;
  transition:
    background-color 0.15s,
    color 0.15s;
}

.side__row:hover {
  background: rgba(255, 255, 255, 0.14);
}

.side__row:focus-visible {
  outline: 2px solid #fff;
  outline-offset: -2px;
}

.side__row--active,
.side__row--active:hover {
  background: #f1f5fa;
  color: #2a1c52;
  font-weight: 600;
}

.side__toggle {
  margin-bottom: 6px;
}

.side__toggle-icon {
  display: flex;
  transition: transform 0.22s var(--side-ease);
}

.side__toggle-icon--open {
  transform: scaleX(-1);
}

.side__exit {
  margin-top: auto;
}

.side__label {
  min-width: 0;
  overflow: hidden;
  text-overflow: ellipsis;
  opacity: 0;
  visibility: hidden;
  transition:
    opacity 0.12s,
    visibility 0s linear 0.12s;
}

.side--open .side__label {
  opacity: 1;
  visibility: visible;
  transition:
    opacity 0.18s 0.06s,
    visibility 0s;
}

.sidebar-icon :deep(.sidebar-rss) {
  display: flex;
  align-items: center;
  justify-content: center;
  width: 24px;
  height: 24px;
}

.sidebar-icon :deep(.sidebar-rss svg) {
  width: 18px;
  height: 18px;
}

.mnav {
  position: relative;
  display: flex;
  align-items: center;
  gap: 4px;
  padding: 4px;
  background: #fff;
  border-radius: 12px;
}

.mnav__item {
  flex: 1 1 0;
  display: flex;
  align-items: center;
  justify-content: center;
  height: 40px;
  border: 0;
  border-radius: 10px;
  background: transparent;
  color: #2a1c52;
  cursor: pointer;
  transition: background-color 0.15s;
}

.mnav__item--active {
  background: linear-gradient(90deg, #492897, #783674);
  color: #fff;
}

.mnav__item:focus-visible,
.mnav__row:focus-visible {
  outline: 2px solid #8a6be0;
  outline-offset: 2px;
}

.mnav__sheet {
  position: absolute;
  right: 4px;
  bottom: calc(100% + 8px);
  z-index: 30;
  min-width: 220px;
  padding: 6px;
  border-radius: 14px;
  background: #fff;
  box-shadow:
    0 12px 32px rgba(42, 28, 82, 0.22),
    0 0 0 1px #e8e2f7;
}

.mnav__row {
  display: flex;
  align-items: center;
  gap: 12px;
  width: 100%;
  min-height: 44px;
  padding: 0 14px;
  border: 0;
  border-radius: 10px;
  background: transparent;
  color: #2a1c52;
  font-size: 15px;
  text-align: left;
  cursor: pointer;
}

.mnav__row:hover {
  background: #f4f1fb;
}

.mnav__row--active {
  background: #efe9fb;
  font-weight: 700;
}

.mnav__row--exit {
  margin-top: 4px;
  border-top: 1px solid #eee9f7;
  border-radius: 0 0 10px 10px;
  color: #6b6385;
}

.mnav__label {
  flex: 1;
}

.mnav__count {
  min-width: 20px;
  height: 20px;
  padding: 0 6px;
  border-radius: 999px;
  background: #f5c451;
  color: #2a1c52;
  font-size: 12px;
  font-weight: 800;
  line-height: 20px;
  text-align: center;
}

.mnav__dot {
  width: 10px;
  height: 10px;
  border-radius: 50%;
  background: #f5c451;
}

.mnav-sheet-enter-active,
.mnav-sheet-leave-active {
  transition:
    opacity 0.15s,
    transform 0.15s;
}

.mnav-sheet-enter-from,
.mnav-sheet-leave-to {
  opacity: 0;
  transform: translateY(6px);
}

.sidebar-icon {
  position: relative;
  display: inline-flex;
  flex-shrink: 0;
}

.sidebar-dot {
  position: absolute;
  top: -3px;
  right: -4px;
  width: 10px;
  height: 10px;
  border-radius: 50%;
  background: #f5c451;
  box-shadow: 0 0 0 2px #fff;
}

.sidebar-badge {
  position: absolute;
  top: -6px;
  right: -8px;
  min-width: 16px;
  height: 16px;
  padding: 0 4px;
  border-radius: 999px;
  background: #f5c451;
  color: #2a1c52;
  font-size: 10px;
  font-weight: 800;
  line-height: 16px;
  text-align: center;
}
</style>
