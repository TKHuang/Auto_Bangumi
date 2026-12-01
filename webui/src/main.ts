import { createApp } from 'vue';
import { createPinia } from 'pinia';
import { router } from './router';
import App from './App.vue';

import '@unocss/reset/tailwind-compat.css';
import 'virtual:uno.css';

const pinia = createPinia();
const { i18n, ready } = useMyI18n();

const app = createApp(App);
app.use(router);
app.use(pinia);
app.use(i18n);
// Mount once the language is in, so the first paint shows no raw keys; a
// failed download still mounts the app.
ready.catch(() => undefined).then(() => app.mount('#app'));
