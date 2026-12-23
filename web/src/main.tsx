import '@yggdrasil-lab/ui/style.css'
import './index.css'

import { StrictMode } from 'react'
import { createRoot } from 'react-dom/client'
import { registerProductionServiceWorker } from '@yggdrasil-lab/ui'

import { App } from './App'

const rootElement = document.getElementById('root')
if (!rootElement) {
  throw new Error('#root element is missing from index.html')
}

registerProductionServiceWorker({
  isProd: import.meta.env.PROD,
  onError: (err) => {
    console.error('Odysseus Service Worker registration failed:', err)
  },
})

createRoot(rootElement).render(
  <StrictMode>
    <App />
  </StrictMode>,
)
