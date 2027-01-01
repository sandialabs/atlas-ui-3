import { describe, it, expect, vi, beforeEach, afterEach } from 'vitest'
import { render, screen, fireEvent, waitFor } from '@testing-library/react'
import BannerPanel from '../components/BannerPanel'

const mockRefreshFullConfig = vi.fn()

vi.mock('../contexts/ChatContext', () => ({
  useChat: () => ({
    refreshFullConfig: mockRefreshFullConfig,
  }),
}))

vi.mock('../hooks/useUserActivity', () => ({
  useUserActivity: () => true,
}))

describe('BannerPanel', () => {
  beforeEach(() => {
    vi.clearAllMocks()
  })

  afterEach(() => {
    vi.unstubAllGlobals()
  })

  it('refreshes shared full config via ChatContext and renders banners when enabled', async () => {
    mockRefreshFullConfig.mockResolvedValue({
      banner_enabled: true,
      tools: [{ server: 'oauth_svc', tools: ['search'] }],
    })
    const fetchMock = vi.fn((url) => {
      if (url === '/api/banners') {
        return Promise.resolve({
          ok: true,
          json: () => Promise.resolve({ messages: ['Scheduled maintenance tonight'] }),
        })
      }
      return Promise.reject(new Error(`Unexpected fetch: ${url}`))
    })
    vi.stubGlobal('fetch', fetchMock)

    render(<BannerPanel />)

    await waitFor(() => {
      expect(screen.getByText('Scheduled maintenance tonight')).toBeInTheDocument()
    })

    // Must go through ChatContext so client tool state updates too, never a raw /api/config fetch.
    expect(mockRefreshFullConfig).toHaveBeenCalledWith({ dedupe: true, background: true })
    expect(fetchMock).toHaveBeenCalledWith('/api/banners')
    expect(fetchMock).not.toHaveBeenCalledWith('/api/config')

    // Dismissing hides the banner.
    fireEvent.click(screen.getByRole('button', { name: /dismiss banner/i }))
    expect(screen.queryByText('Scheduled maintenance tonight')).not.toBeInTheDocument()
  })

  it('does not fetch /api/banners when banner_enabled is false', async () => {
    mockRefreshFullConfig.mockResolvedValue({
      banner_enabled: false,
      tools: [],
    })
    const fetchMock = vi.fn()
    vi.stubGlobal('fetch', fetchMock)

    const { container } = render(<BannerPanel />)

    await waitFor(() => {
      expect(mockRefreshFullConfig).toHaveBeenCalledWith({ dedupe: true, background: true })
    })
    expect(fetchMock).not.toHaveBeenCalled()
    expect(container.firstChild).toBeNull()
  })

  it('stays hidden when refreshFullConfig fails', async () => {
    mockRefreshFullConfig.mockResolvedValue(null)
    const fetchMock = vi.fn()
    vi.stubGlobal('fetch', fetchMock)

    const { container } = render(<BannerPanel />)

    await waitFor(() => {
      expect(mockRefreshFullConfig).toHaveBeenCalledWith({ dedupe: true, background: true })
    })
    expect(fetchMock).not.toHaveBeenCalled()
    expect(container.firstChild).toBeNull()
  })
})
