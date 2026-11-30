<script lang="ts" setup>
import type { ReplacedFileAction } from '#/episode-version';
import { formatFileSize } from '@/utils/episode-versions';

const props = withDefaults(
  defineProps<{
    episodeLabel: string;
    officialName: string;
    fromLabel: string | null;
    toLabel: string;
    toSize: number | null;
    needsDownload: boolean;
    replacedAction: ReplacedFileAction;
    busy?: boolean;
  }>(),
  { busy: false }
);

const emit = defineEmits<{ (e: 'confirm'): void }>();

const show = defineModel<boolean>('show', { default: false });

const { t } = useMyI18n();

const step2Text = computed(() => {
  if (props.fromLabel === null) return t('versions.confirm.step2_empty');
  const ready = props.needsDownload ? '' : '_ready';
  return t(`versions.confirm.step2_${props.replacedAction}${ready}`, {
    from: props.fromLabel,
    to: props.toLabel,
  });
});

const guaranteeText = computed(() => {
  const ready = props.needsDownload ? '' : '_ready';
  if (props.fromLabel === null) {
    return t(`versions.confirm.guarantee_empty${ready}`);
  }
  return t(`versions.confirm.guarantee${ready}`, { from: props.fromLabel });
});
</script>

<template>
  <ab-popup
    v-model:show="show"
    :title="$t('versions.confirm.title')"
    css="w-520 max-w-90vw"
    :escape-close="!busy"
  >
    <div class="vs-confirm" data-testid="switch-confirm">
      <p class="vs-confirm__intro">
        {{
          fromLabel === null
            ? $t('versions.confirm.intro_empty', {
                episode: episodeLabel,
                to: toLabel,
              })
            : $t('versions.confirm.intro', {
                episode: episodeLabel,
                from: fromLabel,
                to: toLabel,
              })
        }}
      </p>

      <ol class="vs-confirm__steps">
        <li>
          <span class="vs-confirm__num">1</span>
          <div>
            <div class="vs-confirm__head">
              {{
                needsDownload
                  ? $t('versions.confirm.step1_download', { to: toLabel })
                  : $t('versions.confirm.step1_ready', { to: toLabel })
              }}
            </div>
            <div class="vs-confirm__hint">
              {{
                needsDownload
                  ? $t('versions.confirm.step1_download_hint', {
                      size: formatFileSize(toSize),
                    })
                  : $t('versions.confirm.step1_ready_hint')
              }}
            </div>
          </div>
        </li>
        <li>
          <span class="vs-confirm__num">2</span>
          <div>
            <div class="vs-confirm__head">
              {{ $t('versions.confirm.step2') }}
            </div>
            <div
              class="vs-confirm__hint"
              :class="{ 'vs-confirm__hint--warn': replacedAction === 'delete' }"
            >
              {{ step2Text }}
            </div>
          </div>
        </li>
        <li>
          <span class="vs-confirm__num">3</span>
          <div>
            <div class="vs-confirm__head">
              {{ $t('versions.confirm.step3') }}
            </div>
            <div class="vs-confirm__hint">
              {{ $t('versions.confirm.step3_hint', { name: officialName }) }}
            </div>
          </div>
        </li>
      </ol>

      <div class="vs-confirm__note vs-confirm__note--safe">
        🛟 {{ guaranteeText }}
      </div>
      <div class="vs-confirm__note vs-confirm__note--pin">
        📌 {{ $t('versions.confirm.pin', { to: toLabel }) }}
      </div>

      <div class="vs-confirm__actions">
        <button
          type="button"
          class="vs-btn vs-btn--ghost"
          :disabled="busy"
          @click="show = false"
        >
          {{ $t('versions.confirm.cancel') }}
        </button>
        <button
          type="button"
          class="vs-btn vs-btn--primary"
          data-testid="switch-confirm-submit"
          :disabled="busy"
          @click="emit('confirm')"
        >
          {{ $t('versions.confirm.confirm') }}
        </button>
      </div>
    </div>
  </ab-popup>
</template>

<style scoped lang="scss">
.vs-confirm {
  display: flex;
  flex-direction: column;
  gap: 12px;
  font-size: 13px;
  color: #1f1a33;
  text-align: left;
}

.vs-confirm__steps {
  display: flex;
  flex-direction: column;
  gap: 10px;

  li {
    display: flex;
    gap: 10px;
  }
}

.vs-confirm__num {
  flex-shrink: 0;
  width: 22px;
  height: 22px;
  border-radius: 999px;
  display: inline-flex;
  align-items: center;
  justify-content: center;
  font-size: 12px;
  font-weight: 700;
  color: #4e3c94;
  background: #f2eefb;
}

.vs-confirm__head {
  font-weight: 700;
}

.vs-confirm__hint {
  margin-top: 2px;
  font-size: 12px;
  color: #5b5670;
}

.vs-confirm__hint--warn {
  color: #943c61;
  font-weight: 600;
}

.vs-confirm__note {
  padding: 10px 12px;
  border-radius: 8px;
  font-size: 12px;
  line-height: 1.6;
}

.vs-confirm__note--safe {
  background: #e5f4e0;
  border: 1px solid #b9dcb0;
  color: #104931;
}

.vs-confirm__note--pin {
  background: #fff4db;
  border: 1px solid #f5c451;
  color: #a76e18;
}

.vs-confirm__actions {
  display: flex;
  justify-content: flex-end;
  gap: 12px;
  margin-top: 4px;
}
</style>
