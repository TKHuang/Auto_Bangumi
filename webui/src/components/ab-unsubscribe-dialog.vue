<script lang="ts" setup>
import type {
  MikanApiError,
  SubscriptionSource,
  UnsubscribeCardResult,
} from '#/mikan';
import { canWriteMikan, errorKey, remedyOf } from '@/utils/mikan';
import { isStaleView } from '@/utils/stale-view';

/**
 * Stop where a card's episodes come from (design §6 v2): one switch, keep
 * the card and its files. A Mikan aggregate unsubscribes on Mikan first; a
 * single feed is only removed from the RSS list and never names Mikan; a
 * shared feed needs the owner to accept every card it takes along.
 */
const props = defineProps<{ source: SubscriptionSource }>();
const emit = defineEmits<{
  (e: 'done', result: UnsubscribeCardResult): void;
  (e: 'leave'): void;
}>();

const show = defineModel<boolean>('show', { default: false });

const { t, returnUserLangMsg, returnUserLangText } = useMyI18n();
const router = useRouter();
const message = useMessage();
const account = useMikanAccountStore();

const keep = ref(true);
const confirmShared = ref(false);
// The cards a removed feed takes along, as the owner last saw them; the
// backend checks this list again under the feed's lock.
const sharedList = ref(props.source.shared_bangumis);
const listChanged = ref(false);
const manualUrl = ref('');
const running = ref(false);
const error = ref<MikanApiError | null>(null);

watch(show, (open) => {
  if (!open) return;
  keep.value = true;
  confirmShared.value = false;
  sharedList.value = props.source.shared_bangumis;
  listChanged.value = false;
  manualUrl.value = '';
  error.value = null;
});

const kind = computed(() => props.source.kind);
const isAggregate = computed(() => kind.value === 'mikan_aggregate');
const isShared = computed(
  () => kind.value === 'shared_rss' || sharedList.value.length > 1
);
const needsLogin = computed(
  () => isAggregate.value && !canWriteMikan(props.source.mikan_account_state)
);
/** The card hangs off another Mikan account's MyBangumi feed (or the
 * account's feed is not known yet): this login may not unsubscribe it. */
const accountMismatch = computed(
  () =>
    isAggregate.value &&
    !needsLogin.value &&
    props.source.mikan_account_matches === false
);
const idsMissing = computed(
  () =>
    isAggregate.value &&
    !(props.source.mikan_bangumi_id && props.source.mikan_subgroup_id)
);
const sharedCount = computed(() => sharedList.value.length);

const deletesText = computed(() =>
  isShared.value
    ? t('mikan.unsub.keep_off_shared', { n: sharedCount.value })
    : props.source.owned_torrent_count > 0
      ? t(
          'mikan.unsub.keep_off_files',
          { n: props.source.owned_torrent_count },
          props.source.owned_torrent_count
        )
      : t('mikan.unsub.keep_off')
);

const canSubmit = computed(
  () =>
    !running.value &&
    !needsLogin.value &&
    !accountMismatch.value &&
    (!isShared.value || confirmShared.value) &&
    (!idsMissing.value || manualUrl.value.trim().length > 0)
);

const errorText = computed(() => {
  if (!error.value) return '';
  const key = errorKey(error.value);
  if (key) return t(key);
  return (
    returnUserLangText({
      en: error.value.msg_en,
      'zh-CN': error.value.msg_zh,
    }) || t('mikan.errors.generic')
  );
});
const remedy = computed(() => (error.value ? remedyOf(error.value) : 'none'));

function goLogin() {
  show.value = false;
  emit('leave');
  router.push({ path: '/config', query: { panel: 'mikan' } });
}

async function submit() {
  if (!canSubmit.value) return;
  running.value = true;
  error.value = null;
  try {
    const result = await apiMikan.unsubscribeCard(props.source.bangumi_id, {
      keep_bangumi: keep.value,
      shown: props.source.shown,
      confirm_shared_rss: isShared.value ? confirmShared.value : false,
      confirmed_bangumi_keys: isShared.value
        ? sharedList.value.map((b) => b.key)
        : null,
      manual_mikan_url: idsMissing.value ? manualUrl.value.trim() : null,
    });
    const done = keep.value
      ? 'done_kept'
      : result.left
        ? 'done_removed'
        : 'done_deleted';
    message.success(
      t(`mikan.unsub.${done}`, { title: props.source.official_title })
    );
    if (result.left) message.info(returnUserLangMsg(result.left));
    show.value = false;
    emit('done', result);
    // Mikan may have to be checked once more.
    if (isAggregate.value) account.load();
  } catch (err) {
    const e = err as MikanApiError;
    if (isStaleView(e)) {
      // The card or its feed changed since this dialog read them: axios
      // said so and the page reloads; this dialog's facts are old.
      show.value = false;
      emit('leave');
      return;
    }
    if (e.error_code === 'shared_rss_confirm_required' && e.shared_bangumis) {
      // The feed's cards changed meanwhile: show the new list and ask again.
      sharedList.value = e.shared_bangumis;
      confirmShared.value = false;
      listChanged.value = true;
      error.value = null;
      return;
    }
    error.value = e;
    // Mikan may have done it, or refused the login: show what is open now.
    account.load();
  } finally {
    running.value = false;
  }
}
</script>

<template>
  <ab-popup
    v-model:show="show"
    :title="t('mikan.unsub.title', { title: source.official_title })"
    css="w-440 max-w-92vw"
    :escape-close="!running"
  >
    <div class="unsub" data-testid="unsubscribe-dialog">
      <!-- What stopping the source means, per source -->
      <template v-if="isAggregate">
        <p class="unsub__lead">
          {{ $t('mikan.unsub.aggregate_lead') }}
        </p>
        <div class="unsub__target">
          <span class="unsub__target-name">{{ source.official_title }}</span>
          <span v-if="source.mikan_bangumi_id" class="unsub__target-meta">
            {{
              $t('mikan.unsub.aggregate_ids', {
                bangumi: source.mikan_bangumi_id,
                subgroup: source.mikan_subgroup_id ?? '?',
              })
            }}
          </span>
        </div>
      </template>

      <template v-else-if="kind === 'single_rss'">
        <p class="unsub__lead">{{ $t('mikan.unsub.single_lead') }}</p>
        <div class="unsub__target">
          <span class="unsub__target-name">
            #{{ source.rss_id }} {{ source.rss_name }}
          </span>
        </div>
      </template>

      <template v-else-if="isShared">
        <div class="unsub__warn">
          <div class="unsub__warn-title">
            {{ $t('mikan.unsub.shared_lead', { n: sharedCount }) }}
          </div>
          <p v-if="listChanged" class="unsub__changed" role="alert">
            {{ $t('mikan.unsub.shared_changed') }}
          </p>
          <ul class="unsub__shared">
            <li v-for="b in sharedList" :key="b.id">
              <span class="unsub__shared-name">{{ b.official_title }}</span>
              <span v-if="b.id === source.bangumi_id" class="unsub__chip">
                {{ $t('mikan.unsub.shared_this') }}
              </span>
              <span v-else-if="b.deleted" class="unsub__chip unsub__chip--gray">
                {{ $t('mikan.unsub.shared_disabled') }}
              </span>
            </li>
          </ul>
        </div>
        <ab-checkbox v-model="confirmShared" small data-testid="confirm-shared">
          <template #after>
            <span class="unsub__confirm">
              {{ $t('mikan.unsub.shared_confirm', { n: sharedCount }) }}
            </span>
          </template>
        </ab-checkbox>
      </template>

      <!-- The Mikan login it needs, or the IDs it cannot work out -->
      <div v-if="needsLogin" class="unsub__note unsub__note--warn">
        <span>
          {{
            source.mikan_account_state === 'site_changed'
              ? $t('mikan.unsub.need_site_login')
              : source.mikan_account_state === 'auth_failed'
                ? $t('mikan.unsub.need_relogin')
                : $t('mikan.unsub.need_login')
          }}
        </span>
        <ab-action-button size="sm" variant="primary" @click="goLogin">
          {{ $t('mikan.common.go_settings') }}
        </ab-action-button>
      </div>

      <div
        v-else-if="accountMismatch"
        class="unsub__note unsub__note--warn"
        data-testid="account-mismatch"
      >
        <span>{{ $t('mikan.errors.mikan_account_mismatch') }}</span>
        <ab-action-button size="sm" variant="primary" @click="goLogin">
          {{ $t('mikan.common.go_settings') }}
        </ab-action-button>
      </div>

      <label v-else-if="idsMissing" class="unsub__manual">
        <span>{{ $t('mikan.unsub.manual_url') }}</span>
        <input
          v-model="manualUrl"
          ab-input
          class="unsub__manual-input"
          placeholder="https://mikanani.me/Home/Bangumi/4031#583"
        />
      </label>

      <mikan-keep-switch v-model="keep" :deletes="deletesText" />

      <p v-if="isAggregate && !needsLogin" class="unsub__hint">
        {{ $t('mikan.unsub.aggregate_order') }}
      </p>

      <div v-if="error" class="unsub__note unsub__note--error" role="alert">
        <span>{{ errorText }}</span>
        <ab-action-button
          v-if="remedy === 'login'"
          size="sm"
          variant="primary"
          @click="goLogin"
        >
          {{ $t('mikan.common.go_settings') }}
        </ab-action-button>
      </div>

      <div class="unsub__footer">
        <ab-action-button :disabled="running" @click="show = false">
          {{ $t('mikan.common.cancel') }}
        </ab-action-button>
        <ab-action-button
          :variant="keep ? 'primary' : 'danger'"
          :loading="running"
          :disabled="!canSubmit"
          data-testid="unsubscribe-submit"
          @click="submit"
        >
          {{
            remedy === 'retry'
              ? $t('mikan.common.retry')
              : keep
                ? $t('mikan.unsub.submit_keep')
                : $t('mikan.unsub.submit_delete')
          }}
        </ab-action-button>
      </div>
    </div>
  </ab-popup>
</template>

<style lang="scss" scoped>
.unsub {
  display: flex;
  flex-direction: column;
  gap: 14px;
  text-align: left;
  font-size: 13px;
  color: #2c2547;
}

.unsub__changed {
  margin: 0 0 6px;
  font-weight: 700;
  color: #8a4b00;
}

.unsub__lead {
  margin: 0;
  line-height: 1.55;
}

.unsub__target {
  display: flex;
  flex-direction: column;
  gap: 2px;
  padding: 10px 12px;
  border-radius: 10px;
  background: #f6f3fd;
}

.unsub__target-name {
  font-weight: 700;
  color: #2d1f59;
  word-break: break-word;
}

.unsub__target-meta {
  font-size: 12px;
  color: #6b6385;
}

.unsub__warn {
  padding: 10px 12px;
  border: 1px solid #f4d28b;
  border-radius: 10px;
  background: #fff8e8;
}

.unsub__warn-title {
  font-weight: 700;
  color: #8a5300;
}

.unsub__shared {
  margin: 8px 0 0;
  padding: 0;
  list-style: none;
  display: flex;
  flex-direction: column;
  gap: 4px;
}

.unsub__shared li {
  display: flex;
  align-items: center;
  gap: 8px;
  min-width: 0;
}

.unsub__shared-name {
  min-width: 0;
  overflow: hidden;
  text-overflow: ellipsis;
  white-space: nowrap;
}

.unsub__chip {
  flex-shrink: 0;
  padding: 1px 7px;
  border-radius: 999px;
  font-size: 11px;
  font-weight: 600;
  background: #ede7ff;
  color: #522ec2;

  &--gray {
    background: #f0eef5;
    color: #5b546e;
  }
}

.unsub__confirm {
  font-size: 13px;
  font-weight: 600;
  color: #8a5300;
}

.unsub__note {
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: 10px;
  padding: 10px 12px;
  border-radius: 10px;
  font-size: 13px;
  line-height: 1.5;

  &--warn {
    border: 1px solid #f4d28b;
    background: #fff8e8;
    color: #7a4a00;
  }

  &--error {
    border: 1px solid #f5bcc4;
    background: #fff2f4;
    color: #a62639;
    font-weight: 600;
  }
}

.unsub__manual {
  display: flex;
  flex-direction: column;
  gap: 6px;
  font-size: 13px;
  color: #4a4166;
}

.unsub__manual-input {
  width: 100%;
  text-align: left;
}

.unsub__hint {
  margin: -4px 0 0;
  font-size: 12px;
  color: #6b6385;
}

.unsub__footer {
  display: flex;
  justify-content: flex-end;
  gap: 8px;
  padding-top: 4px;
}

@media (max-width: 480px) {
  .unsub__note {
    flex-direction: column;
    align-items: stretch;
  }

  .unsub__footer > * {
    flex: 1;
  }
}
</style>
