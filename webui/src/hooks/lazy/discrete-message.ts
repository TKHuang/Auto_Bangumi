import { createDiscreteApi } from 'naive-ui';

export function createMessageApi() {
  return createDiscreteApi(['message']).message;
}
