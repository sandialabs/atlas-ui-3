import { render, screen, fireEvent } from '@testing-library/react'
import { beforeEach, describe, expect, it, vi } from 'vitest'
import SettingsPanel from '../components/SettingsPanel'
import { ThemeProvider } from '../contexts/ThemeContext'
import { useChat } from '../contexts/ChatContext'

vi.mock('../contexts/ChatContext', () => ({ useChat: vi.fn() }))
vi.mock('../hooks/useGlobusAuth', () => ({
  useGlobusAuth: () => ({ authStatus: null, loading: false, error: null, fetchAuthStatus: vi.fn(), login: vi.fn(), logout: vi.fn(), isAuthenticated: false }),
}))
vi.mock('../components/PromptManager', () => ({ default: () => <div>Prompt manager</div> }))
vi.mock('../components/MemoryTab', () => ({ default: () => <div>Memory tab body</div> }))

const base = {
  settings: { autoApproveTools: false },
  updateSettings: vi.fn(),
  agentModeAvailable: true,
}

describe('SettingsPanel Memory tab', () => {
  beforeEach(() => { vi.clearAllMocks() })

  const open = (features) => {
    useChat.mockReturnValue({ ...base, features })
    return render(<ThemeProvider><SettingsPanel isOpen onClose={vi.fn()} /></ThemeProvider>)
  }

  it('is hidden when features.memory is off', () => {
    open({ memory: false, custom_prompts: true })
    expect(screen.queryByRole('tab', { name: /memory/i })).toBeNull()
  })

  it('is shown when features.memory is on and renders the body when selected', () => {
    open({ memory: true })
    fireEvent.click(screen.getByRole('tab', { name: /memory/i }))
    expect(screen.getByText('Memory tab body')).toBeInTheDocument()
  })
})
