import { onScopeDispose, watch, type Ref } from 'vue';

/**
 * Esc closes one layer at a time: the dialog, full-screen panel, bubble or
 * sheet opened last. Every open layer registers here; one capture-phase
 * listener on window hands Esc to the top layer only and stops the event,
 * so a dialog opened over a dialog (or over the Mikan full-screen panel)
 * closes alone and keeps what is under it, unsaved edits included.
 */
interface Layer {
  onEscape: () => void;
}

const layers: Layer[] = [];

function onKeydown(e: KeyboardEvent) {
  if (e.key !== 'Escape' || layers.length === 0) return;
  const top = layers[layers.length - 1];
  e.preventDefault();
  e.stopImmediatePropagation();
  top.onEscape();
}

function push(layer: Layer) {
  if (layers.includes(layer)) return;
  if (layers.length === 0) window.addEventListener('keydown', onKeydown, true);
  layers.push(layer);
}

function remove(layer: Layer) {
  const index = layers.indexOf(layer);
  if (index === -1) return;
  layers.splice(index, 1);
  if (layers.length === 0)
    window.removeEventListener('keydown', onKeydown, true);
}

/** While ``open`` is true, Esc (when this is the top layer) calls ``onEscape``. */
export function useEscapeLayer(open: Ref<boolean>, onEscape: () => void) {
  const layer: Layer = { onEscape };
  watch(open, (value) => (value ? push(layer) : remove(layer)), {
    immediate: true,
    flush: 'sync',
  });
  onScopeDispose(() => remove(layer));
}

/** How many layers are open (tests). */
export function openEscapeLayers() {
  return layers.length;
}
