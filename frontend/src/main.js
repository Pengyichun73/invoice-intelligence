import { createApp } from 'vue'
import { MotionPlugin } from '@vueuse/motion'
import App from './App.vue'
import './theme.css'
import './console.css'
import './workbench.css'
import './governance-design.css'
import { applyTheme, initialTheme } from './theme.js'

let themeStorage
try { themeStorage = window.localStorage } catch { /* 存储不可用时采用系统偏好。 */ }
applyTheme(initialTheme(themeStorage, window.matchMedia('(prefers-color-scheme: dark)').matches), document.documentElement)

const app = createApp(App)

app.use(MotionPlugin)
app.mount('#app')
