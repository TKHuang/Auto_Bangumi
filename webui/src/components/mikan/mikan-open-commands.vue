<script lang="ts" setup>
import type { MikanOpenCommand } from '#/mikan';

/** What the owner asked of Mikan and is not finished yet, and who ends it. */
const props = withDefaults(
  defineProps<{
    commands: MikanOpenCommand[];
    /** The names of the subgroups the page knows. */
    groups?: Record<number, string>;
  }>(),
  { groups: () => ({}) }
);

const { t } = useMyI18n();

function groupOf(command: MikanOpenCommand): string {
  const id = command.subgroup_id;
  if (id === null) return t('mikan.open.whole_show');
  return props.groups[id] ?? t('mikan.open.subgroup', { id });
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
      :key="`${c.mikan_bangumi_id}-${c.subgroup_id}`"
      class="open__item"
      :class="{ 'open__item--warn': !c.finishes_itself }"
    >
      <span class="open__what">{{
        $t(`mikan.open.${c.wanted}`, {
          title: c.title ?? `Mikan #${c.mikan_bangumi_id}`,
          group: groupOf(c),
        })
      }}</span>
      <span>{{
        c.finishes_itself
          ? $t('mikan.open.finishes_itself')
          : $t('mikan.open.needs_you')
      }}</span>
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

.open__what {
  font-weight: 700;
  word-break: break-word;
}
</style>
