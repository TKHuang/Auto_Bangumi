<script lang="ts" setup>
withDefaults(
  defineProps<{
    small?: boolean;
  }>(),
  {
    small: false,
  }
);

const checked = defineModel<boolean>({ default: false });
</script>

<template>
  <button
    type="button"
    role="checkbox"
    :aria-checked="checked"
    flex="~ items-center gap-x-8"
    is-btn
    class="ab-checkbox"
    @click="checked = !checked"
  >
    <slot name="before"></slot>

    <span
      rel
      f-cer
      shrink-0
      bg-white
      border="solid #3c239f"
      :class="[
        small ? 'wh-16 border-2 rounded-4' : 'wh-32 border-4 rounded-6',
        !checked && 'group',
      ]"
    >
      <span
        block
        rounded-2
        transition="all duration-300"
        :class="[
          small ? 'wh-8' : 'wh-16',
          checked ? 'bg-[#3c239f]' : 'bg-transparent',
        ]"
        group-hover:bg="#cccad4"
        group-active:bg="#3c239f"
      ></span>
    </span>

    <slot name="after"></slot>
  </button>
</template>

<style scoped>
.ab-checkbox {
  padding: 0;
  border: 0;
  background: none;
  font: inherit;
  color: inherit;
  text-align: left;
}
</style>
