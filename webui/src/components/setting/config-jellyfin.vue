<script lang="ts" setup>
import type {
  JellyfinHistoryItem,
  JellyfinLibrary,
  JellyfinScanResult,
  JellyfinSettings,
  JellyfinSettingsUpdate,
} from '#/jellyfin';

/**
 * The Jellyfin panel of the settings. It has its own Save: nothing here goes
 * through the page's Apply or config.json.
 */
const { t, lang } = useMyI18n();
const message = useMessage();

/** What the server holds; null until it has been read once. */
const saved = ref<JellyfinSettings | null>(null);
const form = reactive<JellyfinSettingsUpdate>({
  url: '',
  api_key: '',
  library_id: '',
  enabled: false,
  after_download: false,
  periodic: false,
  interval_hours: 24,
  traditional: false,
});
const libraries = ref<JellyfinLibrary[]>([]);
const history = ref<JellyfinHistoryItem[] | null>(null);
const scanResult = ref<JellyfinScanResult | null>(null);

const loading = ref(false);
const saving = ref(false);
const testing = ref(false);
const scanning = ref(false);
const historyLoading = ref(false);
const undoing = ref<number | null>(null);

const settingsError = ref('');
const scanError = ref('');
const historyError = ref('');

/** The server's `detail`, or a plain line when it sent none. */
function errorText(err: unknown): string {
  const e = err as any;
  // The interceptor wraps the response body, except for a 422.
  const body = e?.status === undefined ? e : e.detail;
  const detail = body?.detail;
  if (typeof detail === 'string' && detail) return detail;
  if (Array.isArray(detail)) return detail.map((item) => item.msg).join('; ');
  return t('config.jellyfin_set.error');
}

const normalizedUrl = (url: string) => url.trim().replace(/\/+$/, '');

const sameUrl = computed(
  () =>
    !!saved.value && normalizedUrl(form.url) === normalizedUrl(saved.value.url)
);
/** A blank key field keeps the saved key, but only for the saved URL. */
const keepsKey = computed(() => !!saved.value?.has_key && sameUrl.value);
const hasCredentials = computed(
  () => !!form.url.trim() && (!!form.api_key.trim() || keepsKey.value)
);
const intervalValid = computed(
  () =>
    Number.isInteger(form.interval_hours) &&
    form.interval_hours >= 1 &&
    form.interval_hours <= 168
);
const canSave = computed(
  () =>
    !!saved.value &&
    intervalValid.value &&
    (!form.url.trim() ? !form.enabled : hasCredentials.value) &&
    (!form.enabled || !!form.library_id)
);
const dirty = computed(() => {
  const current = saved.value;
  if (!current) return false;
  if (form.api_key.trim()) return true;
  return (
    [
      'url',
      'library_id',
      'enabled',
      'after_download',
      'periodic',
      'interval_hours',
      'traditional',
    ] as const
  ).some((key) => form[key] !== current[key]);
});

/** The saved or picked library, while no connection test has listed it. */
const unlistedLibrary = computed(() =>
  form.library_id && !libraries.value.some((l) => l.id === form.library_id)
    ? form.library_id
    : ''
);

function apply(settings: JellyfinSettings) {
  saved.value = settings;
  Object.assign(form, omit(settings, ['has_key']), { api_key: '' });
}

function onUrlInput() {
  // Libraries belong to one server.
  libraries.value = [];
  form.library_id = sameUrl.value ? saved.value!.library_id : '';
}

async function loadSettings() {
  loading.value = true;
  settingsError.value = '';
  try {
    apply(await apiJellyfin.getSettings());
  } catch (err) {
    settingsError.value = errorText(err);
  } finally {
    loading.value = false;
  }
}

async function save() {
  saving.value = true;
  settingsError.value = '';
  try {
    apply(
      await apiJellyfin.updateSettings({
        ...form,
        url: form.url.trim(),
        api_key: form.api_key.trim(),
      })
    );
    scanResult.value = null;
    history.value = null;
    await loadHistory();
    message.success(t('config.jellyfin_set.saved'));
  } catch (err) {
    settingsError.value = errorText(err);
  } finally {
    saving.value = false;
  }
}

async function testConnection() {
  const url = form.url.trim();
  const apiKey = form.api_key.trim();
  // An answer for a URL or key that has since been edited is dropped.
  const current = () =>
    url === form.url.trim() && apiKey === form.api_key.trim();
  testing.value = true;
  settingsError.value = '';
  libraries.value = [];
  try {
    const found = await apiJellyfin.test(url, apiKey);
    if (!current()) return;
    libraries.value = found;
    message.success(
      t('config.jellyfin_set.test_done', { count: found.length })
    );
  } catch (err) {
    if (current()) settingsError.value = errorText(err);
  } finally {
    testing.value = false;
  }
}

// Only the newest history request may fill the list.
let historyRequest = 0;

async function loadHistory() {
  const request = ++historyRequest;
  historyLoading.value = true;
  historyError.value = '';
  try {
    const items = await apiJellyfin.history();
    if (request === historyRequest) history.value = items;
  } catch (err) {
    if (request === historyRequest) historyError.value = errorText(err);
  } finally {
    if (request === historyRequest) historyLoading.value = false;
  }
}

async function scan() {
  scanning.value = true;
  scanError.value = '';
  scanResult.value = null;
  try {
    scanResult.value = await apiJellyfin.scan();
  } catch (err) {
    scanError.value = errorText(err);
  } finally {
    scanning.value = false;
  }
  // A scan that failed partway may still have repaired titles.
  await loadHistory();
}

async function undo(id: number) {
  undoing.value = id;
  historyError.value = '';
  try {
    await apiJellyfin.undo(id);
    message.success(t('config.jellyfin_set.undo_done'));
    await loadHistory();
  } catch (err) {
    historyError.value = errorText(err);
  } finally {
    undoing.value = null;
  }
}

function time(value: string) {
  const date = new Date(value);
  return Number.isNaN(date.getTime()) ? value : date.toLocaleString(lang.value);
}

onMounted(() => {
  loadSettings();
  loadHistory();
});

// The page is kept alive, and scans also run in the background: read the
// history again on every return. The first activation is the mount itself.
let activated = false;
onActivated(() => {
  if (activated) loadHistory();
  activated = true;
});
</script>

<template>
  <ab-fold-panel :title="$t('config.jellyfin_set.title')">
    <div class="jf" data-testid="config-jellyfin">
      <div class="jf__sub">{{ $t('config.jellyfin_set.intro') }}</div>

      <div v-if="!saved" class="jf__actions">
        <span v-if="loading" class="jf__sub" role="status">
          {{ $t('config.jellyfin_set.loading') }}
        </span>
        <template v-else>
          <div class="jf__error" role="alert">{{ settingsError }}</div>
          <ab-action-button
            size="sm"
            data-testid="jf-reload"
            @click="loadSettings"
          >
            {{ $t('config.jellyfin_set.retry') }}
          </ab-action-button>
        </template>
      </div>

      <div v-else class="jf__section">
        <fieldset class="jf__fieldset" :disabled="saving">
          <ab-label :label="$t('config.jellyfin_set.url')">
            <input
              v-model="form.url"
              ab-input
              class="jf__input"
              type="url"
              placeholder="http://jellyfin:8096"
              :aria-label="$t('config.jellyfin_set.url')"
              data-testid="jf-url"
              @input="onUrlInput"
            />
          </ab-label>

          <ab-label :label="$t('config.jellyfin_set.api_key')">
            <input
              v-model="form.api_key"
              ab-input
              class="jf__input"
              type="password"
              autocomplete="new-password"
              :placeholder="keepsKey ? $t('config.jellyfin_set.key_saved') : ''"
              :aria-label="$t('config.jellyfin_set.api_key')"
              data-testid="jf-key"
              @input="libraries = []"
            />
          </ab-label>
          <div
            v-if="saved.has_key && !sameUrl && !form.api_key.trim()"
            class="jf__warn"
            data-testid="jf-key-required"
          >
            {{ $t('config.jellyfin_set.key_required') }}
          </div>

          <div class="jf__actions">
            <ab-action-button
              size="sm"
              :loading="testing"
              :disabled="!hasCredentials"
              data-testid="jf-test"
              @click="testConnection"
            >
              {{ $t('config.jellyfin_set.test') }}
            </ab-action-button>
          </div>

          <ab-label :label="$t('config.jellyfin_set.library')">
            <select
              v-model="form.library_id"
              ab-input
              class="jf__input"
              :aria-label="$t('config.jellyfin_set.library')"
              data-testid="jf-library"
            >
              <option value="">
                {{ $t('config.jellyfin_set.library_none') }}
              </option>
              <option v-if="unlistedLibrary" :value="unlistedLibrary">
                {{
                  $t('config.jellyfin_set.library_current', {
                    id: unlistedLibrary,
                  })
                }}
              </option>
              <option v-for="l in libraries" :key="l.id" :value="l.id">
                {{ l.name }}
              </option>
            </select>
          </ab-label>
          <div class="jf__hint">
            {{ $t('config.jellyfin_set.library_hint') }}
          </div>

          <div line></div>

          <ab-label :label="$t('config.jellyfin_set.enabled')">
            <div data-testid="jf-enabled">
              <AbSwitch
                v-model:checked="form.enabled"
                :disabled="saving"
                :aria-label="$t('config.jellyfin_set.enabled')"
              />
            </div>
          </ab-label>
          <ab-label :label="$t('config.jellyfin_set.after_download')">
            <div data-testid="jf-after-download">
              <AbSwitch
                v-model:checked="form.after_download"
                :disabled="saving"
                :aria-label="$t('config.jellyfin_set.after_download')"
              />
            </div>
          </ab-label>
          <ab-label :label="$t('config.jellyfin_set.periodic')">
            <div data-testid="jf-periodic">
              <AbSwitch
                v-model:checked="form.periodic"
                :disabled="saving"
                :aria-label="$t('config.jellyfin_set.periodic')"
              />
            </div>
          </ab-label>
          <ab-label :label="$t('config.jellyfin_set.interval')">
            <input
              v-model.number="form.interval_hours"
              ab-input
              class="jf__input"
              type="number"
              min="1"
              max="168"
              step="1"
              :aria-label="$t('config.jellyfin_set.interval')"
              :aria-invalid="!intervalValid"
              data-testid="jf-interval"
            />
          </ab-label>
          <div v-if="!intervalValid" class="jf__warn" role="alert">
            {{ $t('config.jellyfin_set.interval_invalid') }}
          </div>
          <ab-label :label="$t('config.jellyfin_set.traditional')">
            <div data-testid="jf-traditional">
              <AbSwitch
                v-model:checked="form.traditional"
                :disabled="saving"
                :aria-label="$t('config.jellyfin_set.traditional')"
              />
            </div>
          </ab-label>
        </fieldset>

        <div
          v-if="settingsError"
          class="jf__error"
          role="alert"
          data-testid="jf-settings-error"
        >
          {{ settingsError }}
        </div>

        <div class="jf__actions">
          <span class="jf__sub">
            {{ $t('config.jellyfin_set.saved_separately') }}
          </span>
          <ab-action-button
            size="sm"
            variant="primary"
            :loading="saving"
            :disabled="!canSave"
            data-testid="jf-save"
            @click="save"
          >
            {{ $t('config.jellyfin_set.save') }}
          </ab-action-button>
        </div>
      </div>

      <div line></div>

      <section class="jf__section">
        <div class="jf__actions">
          <span class="jf__sub" data-testid="jf-scan-note">
            {{
              !saved?.enabled
                ? $t('config.jellyfin_set.scan_disabled')
                : dirty
                  ? $t('config.jellyfin_set.scan_unsaved')
                  : ''
            }}
          </span>
          <ab-action-button
            size="sm"
            variant="soft"
            :loading="scanning"
            :disabled="!saved?.enabled || saving"
            data-testid="jf-scan"
            @click="scan"
          >
            {{ $t('config.jellyfin_set.scan') }}
          </ab-action-button>
        </div>
        <div
          v-if="scanResult"
          class="jf__result"
          role="status"
          data-testid="jf-scan-result"
        >
          {{ $t('config.jellyfin_set.scan_result', { ...scanResult }) }}
        </div>
        <div
          v-if="scanError"
          class="jf__error"
          role="alert"
          data-testid="jf-scan-error"
        >
          {{ scanError }}
        </div>
      </section>

      <section class="jf__section">
        <div class="jf__head">
          <span class="jf__title">{{ $t('config.jellyfin_set.history') }}</span>
          <ab-action-button
            size="sm"
            :loading="historyLoading"
            data-testid="jf-refresh"
            @click="loadHistory"
          >
            {{ $t('config.jellyfin_set.refresh') }}
          </ab-action-button>
        </div>
        <div
          v-if="historyError"
          class="jf__error"
          role="alert"
          data-testid="jf-history-error"
        >
          {{ historyError }}
        </div>
        <div v-if="history && !history.length" class="jf__sub">
          {{ $t('config.jellyfin_set.history_empty') }}
        </div>
        <ul v-else-if="history" class="jf__list">
          <li
            v-for="item in history"
            :key="item.id"
            class="jf__item"
            :data-history="item.id"
          >
            <div class="jf__item-main">
              <div class="jf__item-name">
                {{ item.series }} · {{ item.episode }}
              </div>
              <div class="jf__change">
                <span class="jf__before">{{ item.before }}</span>
                <span aria-hidden="true">→</span>
                <span>{{ item.after }}</span>
              </div>
              <div class="jf__sub">{{ time(item.created_at) }}</div>
            </div>
            <ab-tag
              v-if="item.undone"
              type="inactive"
              :title="$t('config.jellyfin_set.undone')"
            />
            <ab-action-button
              v-else
              size="sm"
              variant="danger-ghost"
              :loading="undoing === item.id"
              :disabled="undoing !== null"
              @click="undo(item.id)"
            >
              {{ $t('config.jellyfin_set.undo') }}
            </ab-action-button>
          </li>
        </ul>
      </section>
    </div>
  </ab-fold-panel>
</template>

<style lang="scss" scoped>
.jf {
  display: flex;
  flex-direction: column;
  gap: 16px;
  font-size: 13px;
  color: #2c2547;
}

.jf__section,
.jf__fieldset {
  display: flex;
  flex-direction: column;
  gap: 12px;
}

.jf__fieldset {
  border: none;
  margin: 0;
  padding: 0;
  min-width: 0;
}

.jf__input {
  width: 200px;
  max-width: 100%;
  text-align: left;
}

.jf__head {
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: 10px;
}

.jf__title {
  font-size: 14px;
  font-weight: 700;
  color: #3a2475;
}

.jf__actions {
  display: flex;
  align-items: center;
  justify-content: flex-end;
  flex-wrap: wrap;
  gap: 10px;
}

.jf__sub,
.jf__hint {
  font-size: 12px;
  color: #6b6385;
}

.jf__hint {
  margin-top: -8px;
}

.jf__warn {
  font-size: 12px;
  color: #9a5d00;
}

.jf__error,
.jf__result {
  padding: 9px 12px;
  border-radius: 10px;
  font-size: 12px;
  line-height: 1.55;
  overflow-wrap: anywhere;
}

.jf__error {
  border: 1px solid #f5bcc4;
  background: #fff2f4;
  color: #a62639;
  font-weight: 600;
}

.jf__result {
  border: 1px solid #d2defc;
  background: #f2f5ff;
  color: #2f4b8f;
}

.jf__list {
  display: flex;
  flex-direction: column;
  gap: 8px;
  max-height: 360px;
  overflow-y: auto;
  margin: 0;
  padding: 0;
  list-style: none;
}

.jf__item {
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: 10px;
  padding: 10px 12px;
  border: 1px solid #e3dcf7;
  border-radius: 10px;
  background: #f8f6fe;
}

.jf__item-main {
  min-width: 0;
  overflow-wrap: anywhere;
}

.jf__item-name {
  font-weight: 700;
  color: #4e3c94;
}

.jf__change {
  display: flex;
  flex-wrap: wrap;
  gap: 6px;
}

.jf__before {
  color: #6b6385;
  text-decoration: line-through;
}

@media (max-width: 640px) {
  .jf__input {
    width: 100%;
  }
}
</style>
