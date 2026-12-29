<script lang="ts" setup>
import type { BangumiManage, RenameMethod } from '#/config';
import type { SettingItem } from '#/components';
import type { ReplacedFileAction } from '#/episode-version';

const { t } = useMyI18n();
const { getSettingGroup } = useConfigStore();

const manage = getSettingGroup('bangumi_manage');
const downloader = getSettingGroup('downloader');
const renameMethod: RenameMethod = ['normal', 'pn', 'advance', 'none'];

const items: SettingItem<BangumiManage>[] = [
  {
    configKey: 'enable',
    label: () => t('config.manage_set.enable'),
    type: 'switch',
  },
  {
    configKey: 'rename_method',
    label: () => t('config.manage_set.method'),
    type: 'select',
    prop: {
      items: renameMethod,
    },
    bottomLine: true,
  },
  {
    configKey: 'eps_complete',
    label: () => t('config.manage_set.eps'),
    type: 'switch',
  },
  {
    configKey: 'eps_complete_from_source',
    label: () => t('config.manage_set.eps_from_source'),
    type: 'switch',
  },
  {
    configKey: 'group_tag',
    label: () => t('config.manage_set.group_tag'),
    type: 'switch',
  },
  {
    configKey: 'remove_bad_torrent',
    label: () => t('config.manage_set.delete_bad_torrent'),
    type: 'switch',
  },
];

const replacedOptions: { value: ReplacedFileAction; label: () => string }[] = [
  { value: 'trash', label: () => t('config.manage_set.replaced_trash') },
  { value: 'delete', label: () => t('config.manage_set.replaced_delete') },
];

const silentEnabled = computed(() => manage.value.auto_upgrade_release);
/**
 * With PikPak the file ledger keeps every replaced file and leaves every
 * same-name repost to the owner: it reads neither `replaced_file_action` nor
 * `auto_upgrade_silent_repost`.
 */
const isLedger = computed(() => downloader.value.type === 'pikpak');
/** No release is replaced on its own: qBittorrent cannot trash the old file. */
const cannotReplace = computed(
  () => !isLedger.value && manage.value.replaced_file_action === 'trash'
);

function replacedLine(action: ReplacedFileAction) {
  if (isLedger.value) {
    return {
      icon: '📁',
      key: 'replaced',
      text: t('config.manage_set.summary_kept'),
    };
  }
  if (action === 'delete') {
    return {
      icon: '⚠️',
      key: 'replaced',
      text: t('config.manage_set.summary_delete'),
    };
  }
  return {
    icon: '⛔',
    key: 'replaced',
    text: t('config.manage_set.summary_qbittorrent_trash'),
  };
}

const summary = computed(() => {
  const policy = manage.value;
  const upgrades = policy.auto_upgrade_release && !cannotReplace.value;
  const lines: { icon: string; key: string; text: string }[] = [
    upgrades
      ? {
          icon: '✅',
          key: 'release',
          text: t('config.manage_set.summary_release_on'),
        }
      : {
          icon: '⏸',
          key: 'release',
          text: t(
            policy.auto_upgrade_release
              ? 'config.manage_set.summary_release_blocked'
              : 'config.manage_set.summary_release_off'
          ),
        },
  ];
  if (upgrades && isLedger.value) {
    lines.push({
      icon: '⏸',
      key: 'silent',
      text: t('config.manage_set.summary_silent_waits'),
    });
  } else if (upgrades) {
    lines.push(
      policy.auto_upgrade_silent_repost
        ? {
            icon: '✅',
            key: 'silent',
            text: t('config.manage_set.summary_silent_on'),
          }
        : {
            icon: '⏸',
            key: 'silent',
            text: t('config.manage_set.summary_silent_off'),
          }
    );
  }
  lines.push(
    replacedLine(policy.replaced_file_action),
    { icon: '🛡️', key: 'guard', text: t('config.manage_set.summary_guard') },
    policy.notify_version_conflict
      ? {
          icon: '🔔',
          key: 'notify',
          text: t('config.manage_set.summary_notify_on'),
        }
      : {
          icon: '🔕',
          key: 'notify',
          text: t('config.manage_set.summary_notify_off'),
        }
  );
  return lines;
});
</script>

<template>
  <ab-fold-panel :title="$t('config.manage_set.title')">
    <div space-y-12>
      <ab-setting
        v-for="i in items"
        :key="i.configKey"
        v-bind="i"
        v-model:data="manage[i.configKey]"
      ></ab-setting>

      <div class="vp" data-testid="version-policy">
        <div class="vp__title">
          <span>{{ $t('config.manage_set.version_title') }}</span>
          <span class="vp__line"></span>
        </div>

        <ab-label :label="$t('config.manage_set.auto_upgrade_release')">
          <div class="vp__control" data-testid="vp-release">
            <AbSwitch v-model:checked="manage.auto_upgrade_release" />
          </div>
        </ab-label>
        <div class="vp__hint">
          {{ $t('config.manage_set.auto_upgrade_release_hint') }}
        </div>

        <fieldset
          v-if="!isLedger"
          class="vp__fieldset"
          :class="{ 'vp__fieldset--off': !silentEnabled }"
          :disabled="!silentEnabled"
          data-testid="vp-silent"
        >
          <ab-label :label="$t('config.manage_set.auto_upgrade_silent_repost')">
            <AbSwitch
              v-model:checked="manage.auto_upgrade_silent_repost"
              :disabled="!silentEnabled"
            />
          </ab-label>
          <div class="vp__hint">
            {{
              silentEnabled
                ? $t('config.manage_set.auto_upgrade_silent_repost_hint')
                : $t('config.manage_set.auto_upgrade_silent_repost_disabled')
            }}
          </div>
        </fieldset>

        <ab-label
          v-if="!isLedger"
          :label="$t('config.manage_set.replaced_file_action')"
        >
          <div class="vp__segment" role="radiogroup" data-testid="vp-replaced">
            <label
              v-for="option in replacedOptions"
              :key="option.value"
              class="vp__segment-item"
              :class="{
                'vp__segment-item--on':
                  manage.replaced_file_action === option.value,
              }"
            >
              <input
                v-model="manage.replaced_file_action"
                type="radio"
                name="replaced_file_action"
                :value="option.value"
              />
              {{ option.label() }}
            </label>
          </div>
        </ab-label>
        <div v-if="!isLedger" class="vp__warn" data-testid="vp-qb-warning">
          {{ $t('config.manage_set.qbittorrent_no_trash') }}
        </div>

        <ab-label :label="$t('config.manage_set.notify_version_conflict')">
          <div class="vp__control" data-testid="vp-notify">
            <AbSwitch v-model:checked="manage.notify_version_conflict" />
          </div>
        </ab-label>
        <div class="vp__hint">
          {{ $t('config.manage_set.notify_version_conflict_hint') }}
        </div>

        <div class="vp__summary" data-testid="vp-summary">
          <div class="vp__summary-title">
            👀 {{ $t('config.manage_set.summary_title') }}
          </div>
          <div
            v-for="line in summary"
            :key="line.key"
            class="vp__summary-line"
            :data-summary="line.key"
          >
            <span>{{ line.icon }}</span>
            <span>{{ line.text }}</span>
          </div>
        </div>
      </div>
    </div>
  </ab-fold-panel>
</template>

<style scoped lang="scss">
.vp {
  display: flex;
  flex-direction: column;
  gap: 8px;
  padding-top: 4px;
}

.vp__title {
  display: flex;
  align-items: center;
  gap: 10px;
  font-weight: 700;
  color: #4e3c94;
}

.vp__line {
  flex: 1;
  height: 1px;
  background: #dfe1ef;
}

.vp__hint {
  margin-top: -4px;
  font-size: 12px;
  color: #8a879a;
}

.vp__fieldset {
  display: flex;
  flex-direction: column;
  gap: 8px;
  border: none;
  margin: 0;
  padding: 0;
  min-width: 0;
  transition: opacity 0.2s ease;
}

.vp__fieldset--off {
  opacity: 0.45;

  :deep(*) {
    cursor: not-allowed;
  }
}

.vp__segment {
  display: inline-flex;
  border: 1px solid #4e3c94;
  border-radius: 6px;
  overflow: hidden;
}

.vp__segment-item {
  position: relative;
  padding: 4px 10px;
  font-size: 12px;
  cursor: pointer;
  color: #4e3c94;
  background: #fff;
  white-space: nowrap;

  input {
    position: absolute;
    opacity: 0;
    pointer-events: none;
  }

  & + & {
    border-left: 1px solid #4e3c94;
  }
}

.vp__segment-item--on {
  color: #fff;
  background: #4e3c94;
}

.vp__warn {
  margin-top: -4px;
  font-size: 12px;
  color: #a76e18;
}

.vp__summary {
  display: flex;
  flex-direction: column;
  gap: 6px;
  margin-top: 6px;
  padding: 12px 14px;
  border-radius: 8px;
  background: #f7f5fc;
  border: 1px solid rgba(78, 60, 148, 0.14);
  font-size: 12px;
  line-height: 1.6;
}

.vp__summary-title {
  font-weight: 700;
  color: #4e3c94;
}

.vp__summary-line {
  display: flex;
  gap: 8px;
}
</style>
