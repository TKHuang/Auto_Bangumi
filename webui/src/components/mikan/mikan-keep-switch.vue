<script lang="ts" setup>
/** The one choice of every unsubscribe: keep the card and its files. */
withDefaults(
  defineProps<{
    /** What turning it off deletes, already worded. */
    deletes: string;
    disabled?: boolean;
  }>(),
  { disabled: false }
);

const keep = defineModel<boolean>({ default: true });
</script>

<template>
  <label
    class="keep"
    :class="{ 'keep--off': !keep, 'keep--disabled': disabled }"
  >
    <span class="keep__text">
      <span class="keep__title">{{ $t('mikan.unsub.keep_title') }}</span>
      <span class="keep__desc">
        {{ keep ? $t('mikan.unsub.keep_on') : deletes }}
      </span>
    </span>
    <input
      v-model="keep"
      type="checkbox"
      role="switch"
      class="keep__input"
      :disabled="disabled"
      data-testid="keep-switch"
    />
    <span class="keep__track" aria-hidden="true"
      ><span class="keep__thumb"></span
    ></span>
  </label>
</template>

<style lang="scss" scoped>
.keep {
  position: relative;
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: 14px;
  padding: 12px 14px;
  border: 1.5px solid #dfd7f3;
  border-radius: 12px;
  background: #fbfaff;
  cursor: pointer;
  transition:
    border-color 0.15s ease,
    background 0.15s ease;

  &--off {
    border-color: #f0b1bc;
    background: #fff6f8;
  }

  &--disabled {
    cursor: not-allowed;
    opacity: 0.6;
  }
}

.keep__text {
  display: flex;
  flex-direction: column;
  gap: 3px;
  min-width: 0;
}

.keep__title {
  font-size: 13px;
  font-weight: 700;
  color: #2c1f57;

  .keep--off & {
    color: #a62639;
  }
}

.keep__desc {
  font-size: 12px;
  line-height: 1.45;
  color: #665e80;

  .keep--off & {
    color: #a62639;
    font-weight: 600;
  }
}

.keep__input {
  position: absolute;
  opacity: 0;
  width: 1px;
  height: 1px;
}

.keep__track {
  position: relative;
  flex-shrink: 0;
  width: 42px;
  height: 24px;
  border-radius: 999px;
  background: #d4cedf;
  transition: background 0.18s ease;

  .keep__input:checked + & {
    background: #4e3c94;
  }

  .keep__input:focus-visible + & {
    outline: 2px solid #8a6be0;
    outline-offset: 2px;
  }
}

.keep__thumb {
  position: absolute;
  top: 3px;
  left: 3px;
  width: 18px;
  height: 18px;
  border-radius: 50%;
  background: #fff;
  box-shadow: 0 1px 3px rgba(0, 0, 0, 0.2);
  transition: transform 0.18s ease;

  .keep__input:checked + .keep__track & {
    transform: translateX(18px);
  }
}
</style>
