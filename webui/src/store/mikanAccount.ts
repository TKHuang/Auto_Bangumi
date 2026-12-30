import { needsRelogin } from '@/utils/mikan';
import type { MikanAccountStatus, MikanApiError } from '#/mikan';

/** How often the sidebar rereads the saved login state (no Mikan call). */
const STATUS_TTL = 5 * 60_000;
/** The same while a subscribe or unsubscribe is open. */
const OPEN_TTL = 30_000;

/**
 * The saved Mikan login as the WebUI shows it. Reading it never calls
 * Mikan; ``test`` does. Every write answers the new status, kept here.
 */
export const useMikanAccountStore = defineStore('mikanAccount', () => {
  const status = ref<MikanAccountStatus | null>(null);
  const loading = ref(false);
  const busy = ref<null | 'login' | 'test' | 'logout' | 'bind' | 'stop'>(null);

  const state = computed(() => status.value?.state ?? 'logged_out');
  const loggedIn = computed(() => state.value === 'logged_in');
  /** Mikan refused the saved password: the sidebar lights its dot. */
  const needsAttention = computed(() => needsRelogin(state.value));
  const boundRss = computed(() => status.value?.bound_rss ?? null);
  /** The subscribes and unsubscribes that are not finished yet. */
  const openCommands = computed(() => status.value?.open_commands ?? []);
  const pollEvery = computed(() =>
    openCommands.value.length ? OPEN_TTL : STATUS_TTL
  );

  async function load() {
    loading.value = true;
    try {
      status.value = await apiMikan.accountStatus();
    } catch {
      // Reading the saved state fails only when AutoBangumi itself does.
    } finally {
      loading.value = false;
    }
  }

  async function run(
    kind: NonNullable<typeof busy.value>,
    action: () => Promise<MikanAccountStatus>
  ): Promise<MikanApiError | null> {
    busy.value = kind;
    try {
      status.value = await action();
      return null;
    } catch (err) {
      const failure = err as MikanApiError & { account?: MikanAccountStatus };
      await load();
      return failure;
    } finally {
      busy.value = null;
    }
  }

  const login = (username: string, password: string) =>
    run('login', () => apiMikan.login(username, password));
  const test = () => run('test', () => apiMikan.testLogin());
  const logout = () => run('logout', () => apiMikan.logout());
  const bindRss = () =>
    run('bind', async () => (await apiMikan.bindRss()).account);

  /** Take an open change that no longer finishes by itself off the list. */
  const stopFollowing = (id: number) =>
    run('stop', () => apiMikan.stopFollowing(id));

  return {
    status,
    loading,
    busy,
    state,
    loggedIn,
    needsAttention,
    boundRss,
    openCommands,
    pollEvery,
    load,
    login,
    test,
    logout,
    bindRss,
    stopFollowing,
  };
});
