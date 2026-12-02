import { createPinia } from 'pinia'
import { createApp } from 'vue'

import App from '@/App.vue'
import router from '@/router'
import '@/styles/index.scss'

const app = createApp(App)

app.use(createPinia())
app.use(router)

// 全局错误兜底：避免组件异常导致白屏且无任何提示
app.config.errorHandler = (err, _instance, info) => {
  console.error('[全局异常]', info, err)
}

app.mount('#app')
