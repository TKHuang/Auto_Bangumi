import { createSharedComposable } from '@vueuse/core';
import type { MessageApi, MessageOptions } from 'naive-ui';

type Kind = 'success' | 'error' | 'warning' | 'info';
type Show = (content: string, options?: MessageOptions) => void;

/**
 * Toasts through naive-ui's message API. Its code (and the providers it
 * brings) loads with the first toast instead of with the app: no page needs
 * it to draw, and every caller only fires a toast and forgets it.
 */
export const useMessage = createSharedComposable(() => {
  let api: Promise<MessageApi> | null = null;

  function load() {
    api ??= import('@/hooks/lazy/discrete-message').then(
      ({ createMessageApi }) => createMessageApi()
    );
    return api;
  }

  function show(kind: Kind): Show {
    return (content, options) => {
      load().then(
        (message) => message[kind](content, options),
        () => {
          api = null;
        }
      );
    };
  }

  return {
    success: show('success'),
    error: show('error'),
    warning: show('warning'),
    info: show('info'),
  };
});
