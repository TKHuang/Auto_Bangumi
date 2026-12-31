<script lang="ts" setup>
import type { MikanOpenCommand } from '#/mikan';

/** What the owner asked of Mikan and is not finished yet, and who ends it.
 * One that no longer finishes by itself, or takes long, can be taken off the
 * list. */
const props = withDefaults(
  defineProps<{
    commands: MikanOpenCommand[];
    /** The names of the subgroups the page knows. */
    groups?: Record<number, string>;
  }>(),
  { groups: () => ({}) }
);

const { t, returnUserLangText } = useMyI18n();
const message = useMessage();
const account = useMikanAccountStore();

async function stopFollowing(command: MikanOpenCommand) {
  const err = await account.stopFollowing(command.id);
  if (!err) return;
  message.error(
    returnUserLangText({ en: err.msg_en, 'zh-CN': err.msg_zh }) ||
      t('mikan.errors.generic')
  );
}

function groupOf(command: MikanOpenCommand): string {
  const id = command.subgroup_id;
  if (id === null) return t('mikan.open.whole_show');
  return props.groups[id] ?? t('mikan.open.subgroup', { id });
}

function whatOf(command: MikanOpenCommand): string {
  const here = command.in_force_here ? '_here' : '';
  return t(`mikan.open.${command.wanted}${here}`, {
    title: command.title ?? `Mikan #${command.mikan_bangumi_id}`,
    group: groupOf(command),
  });
}

function endedByOwner(command: MikanOpenCommand): boolean {
  return !command.finishes_itself || command.takes_long;
}

function nextOf(command: MikanOpenCommand): string {
  if (command.finishes_itself && command.takes_long) {
    return t('mikan.open.takes_long');
  }
  if (command.in_force_here) {
    return command.finishes_itself
      ? t('mikan.open.checks_once_more')
      : t('mikan.open.cannot_check');
  }
  if (!command.finishes_itself) return t('mikan.open.needs_you');
  return command.asks_again
    ? t('mikan.open.asks_again')
    : t('mikan.open.finishes_itself');
}
</script>

<template>
  <ul
    v-if="commands.length"
    class="open"
    role="status"
    data-testid="mikan-open-commands"
  >
    <li
      v-for="c in commands"
      :key="c.id"
      class="open__item"
      :class="{ 'open__item--warn': endedByOwner(c) }"
    >
      <span class="open__what">{{ whatOf(c) }}</span>
      <span>{{ nextOf(c) }}</span>
      <template v-if="endedByOwner(c)">
        <span>{{ $t('mikan.open.stop_means') }}</span>
        <ab-action-button
          size="sm"
          variant="soft"
          class="open__stop"
          :disabled="account.busy !== null"
          data-testid="mikan-stop-following"
          @click="stopFollowing(c)"
        >
          {{ $t('mikan.open.stop') }}
        </ab-action-button>
      </template>
    </li>
  </ul>
</template>

<style lang="scss" scoped>
.open {
  display: flex;
  flex-direction: column;
  gap: 6px;
  margin: 0;
  padding: 0;
  list-style: none;
  text-align: left;
}

.open__item {
  display: flex;
  flex-direction: column;
  gap: 2px;
  padding: 9px 12px;
  border: 1px solid #d2defc;
  border-radius: 10px;
  background: #f2f5ff;
  color: #2f4b8f;
  font-size: 12px;
  line-height: 1.5;

  &--warn {
    border-color: #f4d28b;
    background: #fff8e8;
    color: #7a4a00;
  }
}

.open__stop {
  align-self: flex-start;
  margin-top: 4px;
}

.open__what {
  font-weight: 700;
  word-break: break-word;
}
</style>
