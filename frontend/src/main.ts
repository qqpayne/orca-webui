import { createApp } from 'vue'
import PrimeVue from 'primevue/config'
import App from './App.vue'
import { router } from './router'
import { theme } from './theme'
import './style.css'

createApp(App)
  .use(PrimeVue, { theme: { preset: theme, options: { darkModeSelector: false } } })
  .use(router)
  .mount('#app')
