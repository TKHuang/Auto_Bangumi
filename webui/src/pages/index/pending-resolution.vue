<script lang="ts" setup>
import type { PendingItem, RetryResult } from '@/api/pendingResolution';

definePage({ name: 'PendingResolution' });

const { t } = useMyI18n();
const message = useMessage();

const items = ref<PendingItem[]>([]);
const total = ref(0);
const loading = ref(false);

const showResolve = ref(false);
const resolveTarget = ref<PendingItem | null>(null);
const resolveUrl = ref('');
const resolveTitle = ref('');
const resolveSeason = ref(1);
const resolveError = ref<string | null>(null);
const resolveSubmitting = ref(false);

async function refresh() {
  loading.value = true;
  try {
    const data = await apiPendingResolution.list(200, 0);
    items.value = data.items;
    total.value = data.total;
  } finally {
    loading.value = false;
  }
}

const retrying = ref(new Set<string>());

/** What the retry did; a row that left the list before it answers 404. */
async function retryOutcome(infoHash: string): Promise<RetryResult['outcome']> {
  try {
    return (await apiPendingResolution.retry(infoHash)).outcome;
  } catch (e: unknown) {
    if ((e as { status?: number } | null)?.status === 404) return 'gone';
    throw e;
  }
}

/** Say what became of the torrent, and what the owner can do when it will not
 * download. Long enough to read; a row still in the list shows its error
 * itself. */
function sayOutcome(outcome: RetryResult['outcome']) {
  if (outcome === 'still_pending') return;
  if (outcome === 'stored') message.success(t('pending.outcome.stored'));
  else
    message.warning(t(`pending.outcome.${outcome}`), {
      duration: 12_000,
      closable: true,
    });
}

async function retryOne(infoHash: string) {
  if (retrying.value.has(infoHash)) return;
  retrying.value = new Set(retrying.value).add(infoHash);
  try {
    sayOutcome(await retryOutcome(infoHash));
    await refresh();
  } finally {
    const next = new Set(retrying.value);
    next.delete(infoHash);
    retrying.value = next;
  }
}

function resolveErrorText(e: unknown): string {
  const status = (e as { status?: number } | null)?.status;
  if (status === 409) return t('pending.resolve.error_changed');
  if (status === 404) return t('pending.resolve.error_gone');
  return t('pending.resolve.error_generic');
}

function openResolve(item: PendingItem) {
  resolveTarget.value = item;
  resolveUrl.value = '';
  resolveTitle.value = '';
  resolveSeason.value = 1;
  resolveError.value = null;
  showResolve.value = true;
}

function closeResolve() {
  showResolve.value = false;
  resolveTarget.value = null;
}

async function submitResolve() {
  if (!resolveTarget.value) return;
  const urlPattern = /\/Home\/Bangumi\/\d+#\d+/;
  if (!urlPattern.test(resolveUrl.value.trim())) {
    resolveError.value = t('pending.resolve.error_invalid_url');
    return;
  }
  if (!resolveTitle.value.trim()) {
    resolveError.value = t('pending.resolve.error_empty_title');
    return;
  }
  resolveSubmitting.value = true;
  resolveError.value = null;
  try {
    const { outcome } = await apiPendingResolution.resolve(
      resolveTarget.value.info_hash,
      {
        mikan_bangumi_url: resolveUrl.value.trim(),
        title: resolveTitle.value.trim(),
        season: resolveSeason.value,
        rss_id: resolveTarget.value.rss_id,
        first_seen_at: resolveTarget.value.first_seen_at,
      }
    );
    closeResolve();
    sayOutcome(outcome);
    await refresh();
  } catch (e: unknown) {
    resolveError.value = resolveErrorText(e);
    if ((e as { status?: number } | null)?.status === 409) await refresh();
  } finally {
    resolveSubmitting.value = false;
  }
}

onMounted(refresh);

const timer = window.setInterval(refresh, 30_000);
onBeforeUnmount(() => window.clearInterval(timer));
</script>

<template>
  <div class="pending-page">
    <div class="toolbar">
      <button class="btn" :disabled="loading" @click="refresh">
        {{ t('common.refresh') }}
      </button>
      <span class="count">{{ total }} {{ t('pending.items') }}</span>
    </div>

    <div v-if="loading && items.length === 0" class="loading">
      {{ t('pending.loading') }}
    </div>

    <div v-else-if="items.length === 0" class="empty">
      {{ t('pending.empty') }}
    </div>

    <table v-else class="pending-table">
      <thead>
        <tr>
          <th>{{ t('pending.col.name') }}</th>
          <th>{{ t('pending.col.attempts') }}</th>
          <th>{{ t('pending.col.last_error') }}</th>
          <th>{{ t('pending.col.first_seen') }}</th>
          <th>{{ t('common.actions') }}</th>
        </tr>
      </thead>
      <tbody>
        <tr v-for="item in items" :key="item.info_hash">
          <td class="name" :title="item.raw_name">
            <a
              v-if="item.homepage"
              :href="item.homepage"
              target="_blank"
              rel="noopener noreferrer"
              class="name-link"
            >
              {{ item.raw_name }}
            </a>
            <template v-else>{{ item.raw_name }}</template>
          </td>
          <td class="attempts" :data-label="t('pending.col.attempts')">
            {{ item.attempt_count }}
          </td>
          <td
            class="err"
            :class="!item.last_error && 'err--none'"
            :data-label="t('pending.col.last_error')"
          >
            {{ item.last_error || '-' }}
          </td>
          <td class="date" :data-label="t('pending.col.first_seen')">
            {{ item.first_seen_at ?? '-' }}
          </td>
          <td class="actions">
            <button
              class="btn btn-sm"
              :disabled="retrying.has(item.info_hash)"
              :aria-busy="retrying.has(item.info_hash) || undefined"
              @click="retryOne(item.info_hash)"
            >
              {{
                retrying.has(item.info_hash)
                  ? t('pending.retrying')
                  : t('pending.retry')
              }}
            </button>
            <button class="btn btn-sm btn-primary" @click="openResolve(item)">
              {{ t('pending.resolve.action') }}
            </button>
          </td>
        </tr>
      </tbody>
    </table>

    <div v-if="showResolve" class="modal-overlay" @click.self="closeResolve">
      <div class="modal">
        <h3>{{ t('pending.resolve.title') }}</h3>
        <p class="hint" :title="resolveTarget?.raw_name">
          {{ resolveTarget?.raw_name }}
        </p>

        <label class="field">
          <span>{{ t('pending.resolve.url_label') }}</span>
          <input
            v-model="resolveUrl"
            type="text"
            placeholder="https://mikanani.me/Home/Bangumi/3901#1243"
            :disabled="resolveSubmitting"
          />
          <small class="help">{{ t('pending.resolve.url_help') }}</small>
        </label>

        <label class="field">
          <span>{{ t('pending.resolve.title_label') }}</span>
          <input
            v-model="resolveTitle"
            type="text"
            :disabled="resolveSubmitting"
          />
        </label>

        <label class="field">
          <span>{{ t('pending.resolve.season_label') }}</span>
          <input
            v-model.number="resolveSeason"
            type="number"
            min="1"
            :disabled="resolveSubmitting"
          />
        </label>

        <div v-if="resolveError" class="err-banner">{{ resolveError }}</div>

        <div class="modal-actions">
          <button
            class="btn"
            :disabled="resolveSubmitting"
            @click="closeResolve"
          >
            {{ t('common.cancel') }}
          </button>
          <button
            class="btn btn-primary"
            :disabled="resolveSubmitting"
            @click="submitResolve"
          >
            {{
              resolveSubmitting
                ? t('pending.resolve.submitting')
                : t('pending.resolve.submit')
            }}
          </button>
        </div>
      </div>
    </div>
  </div>
</template>

<style lang="scss" scoped>
.pending-page {
  padding: 12px;
}

.toolbar {
  display: flex;
  align-items: center;
  gap: 12px;
  margin-bottom: 16px;
}

.count {
  color: #666;
  font-size: 13px;
}

.pending-table {
  width: 100%;
  border-collapse: collapse;

  th,
  td {
    padding: 8px 12px;
    text-align: left;
    border-bottom: 1px solid rgba(0, 0, 0, 0.06);
  }

  th {
    font-size: 12px;
    color: #888;
    font-weight: 600;
    text-transform: uppercase;
  }
}

.name {
  max-width: 300px;
  overflow: hidden;
  text-overflow: ellipsis;
  white-space: nowrap;
  font-size: 13px;
}

.err {
  color: #c05621;
  font-size: 12px;
  max-width: 280px;
  overflow: hidden;
  text-overflow: ellipsis;
  white-space: nowrap;
}

.date {
  font-size: 12px;
  color: #666;
  white-space: nowrap;
}

.loading,
.empty {
  text-align: center;
  padding: 40px;
  color: #888;
}

.btn {
  padding: 4px 12px;
  border: 1px solid #ccc;
  border-radius: 4px;
  background: #fff;
  cursor: pointer;
  font-size: 13px;

  &:hover:not(:disabled) {
    background: #f5f5f5;
  }

  &:disabled {
    opacity: 0.5;
    cursor: not-allowed;
  }
}

.btn-sm {
  padding: 2px 8px;
  font-size: 12px;
}

.btn-primary {
  background: #2563eb;
  color: #fff;
  border-color: #2563eb;

  &:hover:not(:disabled) {
    background: #1d4ed8;
  }
}

.name-link {
  color: inherit;
  text-decoration: none;
  border-bottom: 1px dotted rgba(0, 0, 0, 0.2);

  &:hover {
    color: #2563eb;
    border-bottom-color: #2563eb;
  }
}

.actions {
  display: flex;
  gap: 6px;
  white-space: nowrap;
}

.modal-overlay {
  position: fixed;
  inset: 0;
  background: rgba(0, 0, 0, 0.4);
  display: flex;
  align-items: center;
  justify-content: center;
  z-index: 50;
}

.modal {
  width: 480px;
  max-width: 92vw;
  background: #fff;
  border-radius: 8px;
  padding: 20px 24px;
  box-shadow: 0 20px 60px rgba(0, 0, 0, 0.25);

  h3 {
    margin: 0 0 8px;
    font-size: 16px;
  }
}

.hint {
  color: #666;
  font-size: 12px;
  margin: 0 0 16px;
  overflow: hidden;
  text-overflow: ellipsis;
  white-space: nowrap;
}

.field {
  display: block;
  margin-bottom: 12px;

  span {
    display: block;
    font-size: 12px;
    font-weight: 600;
    color: #444;
    margin-bottom: 4px;
  }

  input {
    width: 100%;
    padding: 6px 10px;
    border: 1px solid #ccc;
    border-radius: 4px;
    font-size: 13px;
  }
}

.help {
  display: block;
  font-size: 11px;
  color: #888;
  margin-top: 4px;
}

.err-banner {
  background: #fef2f2;
  color: #b91c1c;
  padding: 8px 10px;
  border-radius: 4px;
  font-size: 12px;
  margin-bottom: 12px;
}

.modal-actions {
  display: flex;
  gap: 8px;
  justify-content: flex-end;
  margin-top: 8px;
}

// A phone has no room for five columns: each row becomes a card, the
// name on top in full, then the counts and the buttons.
@include forMobile {
  .pending-table {
    display: block;

    thead {
      position: absolute;
      width: 1px;
      height: 1px;
      overflow: hidden;
      clip-path: inset(50%);
    }

    tbody {
      display: block;
    }

    tr {
      display: grid;
      grid-template-areas:
        'name name'
        'attempts date'
        'err err'
        'actions actions';
      grid-template-columns: auto 1fr;
      gap: 6px 16px;
      padding: 12px 2px;
      border-bottom: 1px solid rgba(0, 0, 0, 0.06);
    }

    td {
      padding: 0;
      border: 0;
    }

    td[data-label]::before {
      content: attr(data-label) ' ';
      color: #888;
      font-size: 11px;
      font-weight: 600;
      text-transform: uppercase;
    }
  }

  .name {
    grid-area: name;
    max-width: none;
    font-size: 14px;
    white-space: normal;
    overflow-wrap: anywhere;
  }

  .attempts {
    grid-area: attempts;
    font-size: 13px;
  }

  .date {
    grid-area: date;
    justify-self: end;
  }

  .err {
    grid-area: err;
    max-width: none;
    white-space: normal;
    overflow-wrap: anywhere;
  }

  .err--none {
    display: none;
  }

  .actions {
    grid-area: actions;
    justify-content: flex-end;

    .btn-sm {
      padding: 6px 14px;
      font-size: 13px;
    }
  }
}
</style>
