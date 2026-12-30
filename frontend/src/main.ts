import { createApp } from 'vue'
import PrimeVue from 'primevue/config'
import App from './App.vue'
import { locale } from './locale'
import { router } from './router'
import { theme } from './theme'
import './style.css'

createApp(App)
  .use(PrimeVue, { theme: { preset: theme, options: { darkModeSelector: false } }, locale })
  .use(router)
  .mount('#app')
