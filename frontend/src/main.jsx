import { StrictMode } from 'react'
import { createRoot } from 'react-dom/client'
import './index.css'
import './themes/theme-presets.css'
import './themes/baseThemes.generated.css'
import './themes/modernThemes.generated.css'
import './themes/theme-customization.css'
import App from './App.jsx'
import { authRecovery, installAuthFailureInterceptor } from './utils/authRecovery'

// Any same-origin API call that gets a 401 (or is bounced to the identity
// provider) is checked against the session probe, so an expired login is
// handled in one place however it is first noticed (issue #1266).
installAuthFailureInterceptor(authRecovery)
// Back from an automatic sign-in redirect: confirm it worked, which clears
// the loop guard's record. Until a probe succeeds, no second automatic
// redirect is made, however long the sign-in took.
if (authRecovery.hasPendingReauth()) authRecovery.check('return from sign-in')

createRoot(document.getElementById('root')).render(
  <StrictMode>
    <App />
  </StrictMode>,
)
