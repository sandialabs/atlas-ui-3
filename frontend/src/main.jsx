import { StrictMode } from 'react'
import { createRoot } from 'react-dom/client'
import './index.css'
import App from './App.jsx'
import { authRecovery, installAuthFailureInterceptor } from './utils/authRecovery'

// Any same-origin API call that gets a 401 (or is bounced to the identity
// provider) is checked against the session probe, so an expired login is
// handled in one place however it is first noticed (issue #1266).
installAuthFailureInterceptor(authRecovery)

createRoot(document.getElementById('root')).render(
  <StrictMode>
    <App />
  </StrictMode>,
)
