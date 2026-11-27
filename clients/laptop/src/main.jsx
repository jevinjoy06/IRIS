import { StrictMode } from 'react'
import { createRoot } from 'react-dom/client'
import '@fontsource-variable/onest'
import '@fontsource-variable/jetbrains-mono'
import './index.css'
import App from './App'
import { installEarcons } from './lib/earcons'
import { getState, subscribe } from './lib/store'
import { registerShell } from './lib/pwa'
import { installClientLog } from './lib/clientLog'

installEarcons({ subscribe, getState })
registerShell()
installClientLog()

createRoot(document.getElementById('root')).render(
  <StrictMode>
    <App />
  </StrictMode>
)
