<script lang="ts" setup>
withDefaults(
  defineProps<{
    variant?: 'primary' | 'ghost' | 'danger' | 'soft' | 'danger-ghost';
    size?: 'sm' | 'md';
    loading?: boolean;
    disabled?: boolean;
    block?: boolean;
    href?: string | null;
  }>(),
  {
    variant: 'ghost',
    size: 'md',
    loading: false,
    disabled: false,
    block: false,
    href: null,
  }
);

defineEmits<{ (e: 'click', ev: MouseEvent): void }>();
</script>

<template>
  <a
    v-if="href"
    :href="href"
    target="_blank"
    rel="noopener noreferrer"
    class="ab-action"
    :class="[
      `ab-action--${variant}`,
      `ab-action--${size}`,
      { 'ab-action--block': block },
    ]"
  >
    <slot></slot>
  </a>
  <button
    v-else
    type="button"
    class="ab-action"
    :class="[
      `ab-action--${variant}`,
      `ab-action--${size}`,
      { 'ab-action--block': block, 'is-loading': loading },
    ]"
    :disabled="disabled || loading"
    :aria-busy="loading"
    @click="$emit('click', $event)"
  >
    <span v-if="loading" class="ab-action__spin" aria-hidden="true"></span>
    <slot></slot>
  </button>
</template>

<style lang="scss" scoped>
.ab-action {
  display: inline-flex;
  align-items: center;
  justify-content: center;
  gap: 6px;
  border-radius: 999px;
  border: 1px solid transparent;
  font-weight: 700;
  line-height: 1;
  white-space: nowrap;
  cursor: pointer;
  user-select: none;
  text-decoration: none;
  transition:
    background 0.15s ease,
    border-color 0.15s ease,
    color 0.15s ease,
    box-shadow 0.15s ease;

  &:focus-visible {
    outline: 2px solid #8a6be0;
    outline-offset: 2px;
  }

  &:disabled {
    cursor: not-allowed;
    opacity: 0.5;
  }

  &--sm {
    height: 28px;
    padding: 0 11px;
    font-size: 12px;
  }

  &--md {
    height: 36px;
    padding: 0 16px;
    font-size: 13px;
  }

  &--block {
    width: 100%;
  }

  &--primary {
    background: #4e3c94;
    color: #fff;

    &:hover:not(:disabled) {
      background: #3d2e7a;
      box-shadow: 0 4px 12px rgba(78, 60, 148, 0.28);
    }
  }

  &--danger {
    background: #943c61;
    color: #fff;

    &:hover:not(:disabled) {
      background: #7a2f50;
      box-shadow: 0 4px 12px rgba(148, 60, 97, 0.3);
    }
  }

  &--ghost {
    background: #fff;
    border-color: #d5cfe8;
    color: #4c4366;

    &:hover:not(:disabled) {
      background: #f4f1fc;
      border-color: #a58fe0;
    }
  }

  &--soft {
    background: #f0ebfc;
    color: #4e3c94;

    &:hover:not(:disabled) {
      background: #e3d9fa;
    }
  }

  &--danger-ghost {
    background: #fff;
    border-color: #d58aa6;
    color: #943c61;

    &:hover:not(:disabled) {
      background: #fdf0f4;
      border-color: #943c61;
    }
  }
}

.ab-action__spin {
  width: 12px;
  height: 12px;
  border-radius: 50%;
  border: 2px solid currentColor;
  border-right-color: transparent;
  animation: ab-action-spin 0.8s linear infinite;
}

@keyframes ab-action-spin {
  to {
    transform: rotate(360deg);
  }
}
</style>
