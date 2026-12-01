<script lang="ts" setup>
import { PreviewClose, PreviewOpen } from '@icon-park/vue-next';
import type { Mikan } from '#/config';
import type { SettingItem } from '#/components';
import type { MikanApiError } from '#/mikan';
import { errorKey } from '@/utils/mikan';

/**
 * The Mikan panel of the settings. Its account half acts at once (it never
 * goes through Apply or config.json); its site half is part of the config.
 */
withDefaults(defineProps<{ defaultOpen?: boolean }>(), { defaultOpen: false });

const { t, lang, returnUserLangText } = useMyI18n();
const message = useMessage();
const account = useMikanAccountStore();
const { status, state, busy, boundRss } = storeToRefs(account);
const { getSettingGroup } = useConfigStore();
const mikan = getSettingGroup('mikan');

const username = ref('');
const password = ref('');
const showPassword = ref(false);
const editing = ref(false);
const error = ref<MikanApiError | null>(null);
const errorFrom = ref<'login' | 'test' | 'logout' | 'bind' | null>(null);

onMounted(() => account.load());

watch(
  status,
  (s) => {
    if (s?.username && !username.value) username.value = s.username;
  },
  { immediate: true }
);

const showForm = computed(() => state.value !== 'logged_in' || editing.value);

const badge = computed(() => {
  switch (state.value) {
    case 'logged_in':
      return {
        type: 'active' as const,
        text: t('mikan.account.badge.logged_in'),
      };
    case 'auth_failed':
      return {
        type: 'notify' as const,
        text: t('mikan.account.badge.auth_failed'),
      };
    case 'site_changed':
      return {
        type: 'notify' as const,
        text: t('mikan.account.badge.site_changed'),
      };
    default:
      return {
        type: 'inactive' as const,
        text: t('mikan.account.badge.logged_out'),
      };
  }
});

const verifiedAt = computed(() => {
  const at = status.value?.last_verified_at;
  return at
    ? new Date(at).toLocaleString(lang.value, {
        year: 'numeric',
        month: '2-digit',
        day: '2-digit',
        hour: '2-digit',
        minute: '2-digit',
      })
    : '—';
});

/** The MyBangumi URL as shown, its masked token kept on one line. */
const feedParts = computed(() => {
  const url = status.value?.my_bangumi_rss_url_display ?? '';
  const at = url.indexOf('token=');
  return at === -1
    ? { head: url, token: '' }
    : { head: url.slice(0, at + 6), token: url.slice(at + 6) };
});

/** The note above already says the login needs the owner; the same
 * refusal is not shown a second time below. */
const STATE_ERRORS: Record<string, string> = {
  auth_failed: 'mikan_auth_failed',
  site_changed: 'mikan_site_changed',
};
const showError = computed(
  () =>
    !!error.value && STATE_ERRORS[state.value ?? ''] !== error.value.error_code
);

const errorText = computed(() => {
  if (!error.value) return '';
  const key = errorKey(error.value);
  const reason = key
    ? t(key)
    : returnUserLangText({
        en: error.value.msg_en,
        'zh-CN': error.value.msg_zh,
      }) || t('mikan.errors.generic');
  return errorFrom.value === 'test'
    ? t('mikan.account.test_failed', { reason })
    : reason;
});

async function login() {
  if (!username.value.trim() || !password.value) return;
  errorFrom.value = 'login';
  error.value = await account.login(username.value.trim(), password.value);
  password.value = '';
  if (!error.value) {
    editing.value = false;
    message.success(t('mikan.account.login_done'));
  }
}

async function test() {
  errorFrom.value = 'test';
  error.value = await account.test();
  if (!error.value) message.success(t('mikan.account.test_done'));
}

async function logout() {
  errorFrom.value = 'logout';
  error.value = await account.logout();
  editing.value = false;
  password.value = '';
}

async function bind() {
  errorFrom.value = 'bind';
  error.value = await account.bindRss();
  if (!error.value) message.success(t('mikan.account.bind_done'));
}

const siteItems: SettingItem<Mikan>[] = [
  {
    configKey: 'base_url',
    label: () => t('mikan.settings.base_url'),
    type: 'input',
    prop: { type: 'text', placeholder: 'https://mikanani.me' },
  },
  {
    configKey: 'timeout_seconds',
    label: () => t('mikan.settings.timeout'),
    type: 'input',
    prop: { type: 'number', min: 1 },
  },
  {
    configKey: 'max_concurrent',
    label: () => t('mikan.settings.max_concurrent'),
    type: 'input',
    prop: { type: 'number', min: 1 },
  },
  {
    configKey: 'min_interval_ms',
    label: () => t('mikan.settings.min_interval'),
    type: 'input',
    prop: { type: 'number', min: 0 },
  },
];
</script>

<template>
  <ab-fold-panel title="Mikan" :default-open="defaultOpen">
    <div class="mk" data-testid="config-mikan">
      <section class="mk__section">
        <header class="mk__head">
          <div>
            <div class="mk__title">{{ $t('mikan.account.title') }}</div>
            <div class="mk__sub">{{ $t('mikan.account.instant') }}</div>
          </div>
          <ab-tag :type="badge.type" :title="badge.text" />
        </header>

        <!-- Logged in: who, when, and the MyBangumi feed -->
        <template v-if="state === 'logged_in' && status">
          <dl class="mk__facts">
            <dt>{{ $t('mikan.account.user') }}</dt>
            <dd>
              {{ status.username
              }}<span class="mk__muted"> · {{ status.site }}</span>
            </dd>
            <dt>{{ $t('mikan.account.verified') }}</dt>
            <dd>{{ verifiedAt }}</dd>
          </dl>

          <div class="mk__feed">
            <div class="mk__feed-label">
              {{ $t('mikan.account.my_bangumi') }}
            </div>
            <code v-if="status.my_bangumi_rss_url_display" class="mk__code"
              >{{ feedParts.head
              }}<span class="mk__token">{{ feedParts.token }}</span></code
            >
            <div
              v-if="!status.my_bangumi_rss_url_display"
              class="mk__feed-state mk__feed-state--muted"
            >
              {{ $t('mikan.account.feed_unknown') }}
            </div>
            <div
              v-else-if="boundRss && boundRss.enabled"
              class="mk__feed-state mk__feed-state--ok"
            >
              ✓
              {{
                $t('mikan.account.feed_bound', {
                  id: boundRss.rss_id,
                  name: boundRss.name,
                })
              }}
            </div>
            <div v-else class="mk__feed-row">
              <span class="mk__feed-state mk__feed-state--warn">
                {{
                  boundRss
                    ? $t('mikan.account.feed_disabled', { id: boundRss.rss_id })
                    : $t('mikan.account.feed_unbound')
                }}
              </span>
              <ab-action-button
                size="sm"
                variant="primary"
                :loading="busy === 'bind'"
                data-testid="bind-rss"
                @click="bind"
              >
                {{
                  boundRss
                    ? $t('mikan.account.enable_feed')
                    : $t('mikan.account.bind')
                }}
              </ab-action-button>
            </div>
          </div>

          <div v-if="!editing" class="mk__actions">
            <ab-action-button
              size="sm"
              :loading="busy === 'test'"
              @click="test"
            >
              {{ $t('mikan.account.test') }}
            </ab-action-button>
            <ab-action-button size="sm" @click="editing = true">
              {{ $t('mikan.account.change') }}
            </ab-action-button>
            <ab-action-button
              size="sm"
              variant="danger-ghost"
              :loading="busy === 'logout'"
              @click="logout"
            >
              {{ $t('mikan.account.logout') }}
            </ab-action-button>
          </div>
        </template>

        <div
          v-if="state === 'auth_failed'"
          class="mk__note mk__note--warn"
          role="alert"
        >
          {{ $t('mikan.account.auth_failed_note') }}
        </div>
        <div
          v-else-if="state === 'site_changed'"
          class="mk__note mk__note--warn"
          role="alert"
          data-testid="site-changed-note"
        >
          {{ $t('mikan.account.site_changed_note') }}
          <span v-if="status?.site" class="mk__muted">
            · {{ status.site }}</span
          >
        </div>

        <!-- Log in, log in again, or change the password -->
        <form v-if="showForm" class="mk__form" @submit.prevent="login">
          <label class="mk__field">
            <span>{{ $t('mikan.account.username') }}</span>
            <input
              v-model="username"
              ab-input
              class="mk__input"
              autocomplete="username"
              data-testid="mikan-username"
            />
          </label>
          <label class="mk__field">
            <span>
              {{
                state === 'auth_failed' || editing
                  ? $t('mikan.account.new_password')
                  : $t('mikan.account.password')
              }}
            </span>
            <span class="mk__pw">
              <input
                v-model="password"
                ab-input
                class="mk__input"
                :type="showPassword ? 'text' : 'password'"
                autocomplete="current-password"
                data-testid="mikan-password"
              />
              <button
                type="button"
                class="mk__eye"
                :aria-label="$t('mikan.account.show_password')"
                @click="showPassword = !showPassword"
              >
                <Component
                  :is="showPassword ? PreviewClose : PreviewOpen"
                  size="16"
                />
              </button>
            </span>
          </label>
          <p v-if="state === 'logged_out'" class="mk__note mk__note--info">
            {{ $t('mikan.account.login_note') }}
          </p>
          <div class="mk__actions">
            <ab-action-button v-if="editing" size="sm" @click="editing = false">
              {{ $t('mikan.common.cancel') }}
            </ab-action-button>
            <ab-action-button
              v-if="state === 'auth_failed' || state === 'site_changed'"
              size="sm"
              variant="danger-ghost"
              :loading="busy === 'logout'"
              @click="logout"
            >
              {{ $t('mikan.account.forget') }}
            </ab-action-button>
            <ab-action-button
              size="sm"
              variant="primary"
              :loading="busy === 'login'"
              :disabled="!username.trim() || !password"
              data-testid="mikan-login"
              @click="login"
            >
              {{
                state === 'logged_out'
                  ? $t('mikan.account.login')
                  : $t('mikan.account.relogin')
              }}
            </ab-action-button>
          </div>
        </form>

        <div
          v-if="showError"
          class="mk__note mk__note--danger"
          role="alert"
          data-testid="mikan-account-error"
        >
          {{ errorText }}
        </div>
      </section>

      <div line></div>

      <section class="mk__section">
        <header class="mk__head">
          <div class="mk__title">{{ $t('mikan.settings.title') }}</div>
          <span class="mk__sub">{{ $t('mikan.settings.saved_by_apply') }}</span>
        </header>
        <div space-y-12>
          <ab-setting
            v-for="i in siteItems"
            :key="i.configKey"
            v-bind="i"
            v-model:data="mikan[i.configKey]"
          ></ab-setting>
        </div>
      </section>
    </div>
  </ab-fold-panel>
</template>

<style lang="scss" scoped>
.mk {
  display: flex;
  flex-direction: column;
  gap: 16px;
  font-size: 13px;
  color: #2c2547;
}

.mk__section {
  display: flex;
  flex-direction: column;
  gap: 12px;
}

.mk__head {
  display: flex;
  align-items: flex-start;
  justify-content: space-between;
  gap: 10px;
}

.mk__title {
  font-size: 14px;
  font-weight: 700;
  color: #3a2475;
}

.mk__sub {
  margin-top: 2px;
  font-size: 12px;
  color: #6b6385;
}

.mk__facts {
  display: grid;
  grid-template-columns: max-content minmax(0, 1fr);
  gap: 6px 14px;
  margin: 0;

  dt {
    color: #6b6385;
  }

  dd {
    margin: 0;
    min-width: 0;
    word-break: break-word;
    font-weight: 600;
  }
}

.mk__muted {
  color: #6b6385;
  font-weight: 400;
}

.mk__feed {
  display: flex;
  flex-direction: column;
  gap: 6px;
  padding: 10px 12px;
  border: 1px solid #e3dcf7;
  border-radius: 10px;
  background: #f8f6fe;
}

.mk__feed-label {
  font-size: 12px;
  font-weight: 700;
  color: #4e3c94;
}

.mk__code {
  font-family: ui-monospace, SFMono-Regular, Menlo, monospace;
  font-size: 12px;
  color: #463770;
  overflow-wrap: anywhere;
}

.mk__token {
  white-space: nowrap;
}

.mk__feed-row {
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: 10px;
  flex-wrap: wrap;
}

.mk__feed-state {
  font-size: 13px;
  font-weight: 600;

  &--ok {
    color: #1f7a42;
  }

  &--warn {
    color: #9a5d00;
  }

  &--muted {
    color: #6b6385;
    font-weight: 400;
  }
}

.mk__actions {
  display: flex;
  justify-content: flex-end;
  flex-wrap: wrap;
  gap: 8px;
}

.mk__form {
  display: flex;
  flex-direction: column;
  gap: 10px;
}

.mk__field {
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: 12px;
}

.mk__input {
  width: 200px;
  max-width: 100%;
  text-align: left;
}

.mk__pw {
  position: relative;
  display: inline-flex;
  align-items: center;

  .mk__input {
    padding-right: 32px;
  }
}

.mk__eye {
  position: absolute;
  right: 6px;
  display: inline-flex;
  padding: 2px;
  border: none;
  background: transparent;
  color: #6b6385;
  cursor: pointer;
}

.mk__note {
  margin: 0;
  padding: 9px 12px;
  border-radius: 10px;
  font-size: 12px;
  line-height: 1.55;

  &--info {
    border: 1px solid #d2defc;
    background: #f2f5ff;
    color: #2f4b8f;
  }

  &--warn {
    border: 1px solid #f1d08a;
    background: #fff8e8;
    color: #7a4a00;
    font-weight: 600;
  }

  &--danger {
    border: 1px solid #f5bcc4;
    background: #fff2f4;
    color: #a62639;
    font-weight: 600;
  }
}

@media (max-width: 640px) {
  .mk__field {
    flex-direction: column;
    align-items: stretch;
    gap: 4px;
  }

  .mk__input,
  .mk__pw {
    width: 100%;
  }
}
</style>
