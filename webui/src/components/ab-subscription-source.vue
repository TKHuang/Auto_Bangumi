<script lang="ts" setup>
import { Down, Up } from '@icon-park/vue-next';
import type {
  MikanApiError,
  SourceKind,
  SubscriptionSource,
  UnsubscribeCardResult,
} from '#/mikan';
import { MIKAN_SETTINGS_ROUTE } from '@/utils/mikan';

/**
 * The Edit Rule row that says where a card's episodes come from, with the
 * way to stop them. The Delete button at the bottom stays the one for the
 * local rule itself.
 */
const props = defineProps<{ bangumiId: number }>();
const emit = defineEmits<{
  (e: 'unsubscribed', result: UnsubscribeCardResult): void;
  (e: 'leave'): void;
}>();

const { t } = useMyI18n();
const router = useRouter();
const account = useMikanAccountStore();

const source = ref<SubscriptionSource | null>(null);
const loading = ref(false);
const failed = ref(false);
const open = ref(false);
const showDialog = ref(false);

async function load() {
  loading.value = true;
  failed.value = false;
  try {
    source.value = await apiMikan.subscriptionOf(props.bangumiId);
  } catch (err) {
    source.value = null;
    failed.value = (err as MikanApiError).status !== 404;
  } finally {
    loading.value = false;
  }
}

watch(
  () => props.bangumiId,
  () => {
    open.value = false;
    load();
  },
  { immediate: true }
);

/** What the owner asked of Mikan for this card that is not finished yet. */
const openHere = computed(() =>
  account.openCommands.filter((c) => c.bangumi_ids.includes(props.bangumiId))
);
watch(
  () => openHere.value.length,
  (now, before) => {
    if (now < before) load();
  }
);

const TAG: Record<SourceKind, 'primary' | 'active' | 'notify' | 'inactive'> = {
  mikan_aggregate: 'primary',
  single_rss: 'active',
  shared_rss: 'notify',
  other_aggregate: 'inactive',
  none: 'inactive',
};

const tagTitle = computed(() => {
  const s = source.value;
  if (!s) return '';
  if (s.kind === 'shared_rss') {
    return t('mikan.source.kind.shared_rss', { n: s.shared_bangumis.length });
  }
  return t(`mikan.source.kind.${s.kind}`);
});

const disabledReason = computed(() => {
  const s = source.value;
  if (!s) return '';
  if (s.kind === 'other_aggregate')
    return t('mikan.source.other_aggregate_hint');
  if (s.kind === 'none') return t('mikan.source.none_hint');
  return '';
});

// Why the button is off is said on the row itself: a title tooltip never
// shows on a phone, and a disabled button takes no keyboard focus.
const summary = computed(() => {
  const s = source.value;
  if (disabledReason.value) return disabledReason.value;
  if (!s || s.kind === 'none') return t('mikan.source.none_summary');
  return `#${s.rss_id} ${s.rss_name ?? ''}`.trim();
});

const accountText = computed(() =>
  source.value
    ? t(`mikan.account.state.${source.value.mikan_account_state}`)
    : ''
);

function goSettings() {
  router.push(MIKAN_SETTINGS_ROUTE);
  emit('leave');
}

function onDone(result: UnsubscribeCardResult) {
  emit('unsubscribed', result);
  if (result.kept_bangumi_ids.includes(props.bangumiId)) load();
}
</script>

<template>
  <div class="source" data-testid="subscription-source">
    <div class="source__row">
      <span class="source__label">{{ $t('mikan.source.label') }}</span>

      <div
        v-if="loading && !source"
        class="source__skeleton"
        aria-busy="true"
      ></div>

      <div v-else-if="failed" class="source__main">
        <span class="source__muted">{{ $t('mikan.source.load_failed') }}</span>
        <ab-action-button size="sm" variant="soft" @click="load">
          {{ $t('mikan.common.retry') }}
        </ab-action-button>
      </div>

      <template v-else-if="source">
        <ab-tag
          :type="TAG[source.kind]"
          :title="tagTitle"
          class="source__tag"
        />
        <ab-action-button
          size="sm"
          variant="danger-ghost"
          class="source__unsub"
          :disabled="Boolean(disabledReason)"
          :title="disabledReason || undefined"
          :aria-describedby="disabledReason ? 'source-why' : undefined"
          data-testid="open-unsubscribe"
          @click="showDialog = true"
        >
          {{ $t('mikan.source.unsubscribe') }}
        </ab-action-button>
      </template>
    </div>

    <button
      v-if="source"
      type="button"
      class="source__toggle"
      :aria-expanded="open"
      @click="open = !open"
    >
      <span
        id="source-why"
        class="source__summary"
        :class="{ 'source__summary--why': disabledReason }"
        :title="summary"
        data-testid="source-summary"
        >{{ summary }}</span
      >
      <Component :is="open ? Up : Down" size="14" class="source__chev" />
    </button>

    <dl v-if="source && open" class="source__details">
      <template v-if="source.rss_id !== null">
        <dt>RSS</dt>
        <dd>
          <div>#{{ source.rss_id }} {{ source.rss_name }}</div>
          <div v-if="source.rss_url_display" class="source__url">
            {{ source.rss_url_display }}
          </div>
        </dd>
      </template>
      <template v-if="source.kind === 'mikan_aggregate'">
        <dt>Mikan</dt>
        <dd>
          {{
            $t('mikan.unsub.aggregate_ids', {
              bangumi: source.mikan_bangumi_id ?? '?',
              subgroup: source.mikan_subgroup_id ?? '?',
            })
          }}
        </dd>
        <dt>{{ $t('mikan.source.account') }}</dt>
        <dd>
          {{ accountText }}
          <button
            v-if="source.mikan_account_state !== 'logged_in'"
            type="button"
            class="source__link"
            @click="goSettings"
          >
            {{ $t('mikan.common.go_settings') }}
          </button>
        </dd>
      </template>
    </dl>

    <mikan-open-commands :commands="openHere" class="source__open" />

    <ab-unsubscribe-dialog
      v-if="source"
      v-model:show="showDialog"
      :source="source"
      @done="onDone"
      @leave="emit('leave')"
    />
  </div>
</template>

<style lang="scss" scoped>
.source {
  padding: 2px 0;
  text-align: left;
}

.source__open {
  margin-top: 6px;
}

.source__link {
  display: block;
  margin-top: 4px;
  padding: 0;
  border: none;
  background: none;
  color: #5b3fc4;
  font-size: 12px;
  font-weight: 600;
  cursor: pointer;

  &:hover {
    text-decoration: underline;
  }
}

.source__row {
  display: flex;
  align-items: center;
  gap: 10px;
  min-height: 32px;
}

.source__label {
  flex-shrink: 0;
  min-width: 110px;
  margin-right: auto;
  text-align: center;
}

.source__main {
  display: flex;
  align-items: center;
  gap: 8px;
  flex: 1;
  min-width: 0;
}

.source__toggle {
  display: flex;
  align-items: center;
  justify-content: flex-end;
  gap: 6px;
  width: 100%;
  padding: 4px 6px;
  margin: 4px 0 0;
  border: none;
  border-radius: 8px;
  background: transparent;
  cursor: pointer;
  text-align: left;

  &:hover {
    background: #f4f1fc;
  }
}

.source__tag {
  flex-shrink: 0;
}

.source__summary {
  flex: 0 1 auto;
  min-width: 0;
  overflow: hidden;
  text-overflow: ellipsis;
  white-space: nowrap;
  font-size: 12px;
  color: #6b6385;
  text-align: right;

  &--why {
    white-space: normal;
    color: #7a4a00;
  }
}

.source__chev {
  flex-shrink: 0;
  color: #6b6385;
}

.source__unsub {
  flex-shrink: 0;
}

.source__skeleton {
  flex: 1;
  height: 18px;
  border-radius: 6px;
  background: linear-gradient(90deg, #eeebf5 25%, #f7f5fb 50%, #eeebf5 75%);
  background-size: 200% 100%;
  animation: source-shimmer 1.2s ease-in-out infinite;
}

.source__muted {
  font-size: 12px;
  color: #6b6385;
}

.source__details {
  display: grid;
  grid-template-columns: max-content minmax(0, 1fr);
  gap: 6px 12px;
  margin: 10px 0 0;
  padding: 10px 12px;
  border-radius: 10px;
  background: #f8f6fe;
  font-size: 12px;
  color: #433a5e;

  dt {
    color: #6b6385;
    font-weight: 600;
  }

  dd {
    margin: 0;
    min-width: 0;
    word-break: break-all;
  }
}

.source__url {
  margin-top: 2px;
  color: #6b6385;
  font-family: ui-monospace, SFMono-Regular, Menlo, monospace;
  font-size: 12px;
}

@keyframes source-shimmer {
  0% {
    background-position: 200% 0;
  }
  100% {
    background-position: -200% 0;
  }
}
</style>
