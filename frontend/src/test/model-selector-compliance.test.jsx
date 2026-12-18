/**
 * The chat-bar model picker under the header compliance filter.
 *
 * Models outside the selected level stay listed but are disabled and say why
 * (issue #1333), so the list is the same at every level. The *selected* model
 * can still be one of them (a persisted choice, or no compliant model existed
 * to switch to); the button must say so rather than look normal.
 */

import { describe, it, expect, vi, beforeEach } from 'vitest'
import { render, screen, fireEvent } from '@testing-library/react'
import ModelSelector from '../components/ModelSelector'
import { useChat } from '../contexts/ChatContext'
import { isComplianceAccessible } from '../utils/complianceAccess'

const LEVELS = [
  { name: 'Public', allowed_with: ['Public'] },
  { name: 'Internal', allowed_with: ['Internal'] },
  { name: 'HIPAA', allowed_with: ['HIPAA', 'SOC2'] },
]

// What the marketplace has loaded; emptied to model definitions still loading.
const marketplaceLevels = vi.hoisted(() => ({ current: [] }))

vi.mock('../contexts/ChatContext')
vi.mock('../contexts/MarketplaceContext', () => ({
  useOptionalMarketplace: () => ({
    complianceLevels: marketplaceLevels.current,
    isComplianceAccessible: (user, resource) => isComplianceAccessible(LEVELS, user, resource),
  }),
}))
vi.mock('../hooks/useLLMAuthStatus', () => ({
  useLLMAuthStatus: () => ({
    fetchAuthStatus: vi.fn(),
    getModelAuth: () => null,
    uploadToken: vi.fn(),
    loading: false,
    error: null,
  }),
}))

const MODELS = [
  { name: 'public-model', compliance_level: 'Public' },
  { name: 'soc2-model', compliance_level: 'SOC2' },
  { name: 'soc2-hipaa-model', allowed_data_classifications: ['SOC2', 'HIPAA'] },
  { name: 'hipaa-model', compliance_level: 'HIPAA' },
]

function setup({ currentModel = 'public-model', complianceLevelFilter = null, models = MODELS } = {}) {
  const setCurrentModel = vi.fn()
  useChat.mockReturnValue({
    models,
    llmGateways: [],
    user: 'test@test.com',
    currentModel,
    setCurrentModel,
    features: { compliance_levels: true },
    complianceLevelFilter,
  })
  render(<ModelSelector />)
  return { setCurrentModel }
}

const UNAVAILABLE = 'Unavailable at the selected security level.'

beforeEach(() => {
  vi.clearAllMocks()
  marketplaceLevels.current = LEVELS
})

describe('ModelSelector - compliance filter', () => {
  it('flags a selected model outside the active level', () => {
    setup({ currentModel: 'public-model', complianceLevelFilter: 'HIPAA' })
    const button = screen.getByRole('button', { name: /Select chat model/ })
    expect(button).toHaveAttribute('aria-label', expect.stringContaining('outside the HIPAA security level'))
    expect(button.title).toMatch(/outside the HIPAA security level/)
  })

  it('does not flag a model whose classifications include the level', () => {
    setup({ currentModel: 'soc2-hipaa-model', complianceLevelFilter: 'HIPAA' })
    const button = screen.getByRole('button', { name: /Select chat model/ })
    expect(button.getAttribute('aria-label')).not.toMatch(/outside/)
  })

  it('flags a SOC2-only model under HIPAA despite allowed_with', () => {
    setup({ currentModel: 'soc2-model', complianceLevelFilter: 'HIPAA' })
    const button = screen.getByRole('button', { name: /Select chat model/ })
    expect(button).toHaveAttribute('aria-label', expect.stringContaining('outside the HIPAA security level'))
  })

  it('lists every model and disables the ones the level excludes', () => {
    const { setCurrentModel } = setup({ currentModel: 'hipaa-model', complianceLevelFilter: 'HIPAA' })
    fireEvent.click(screen.getByRole('button', { name: /Select chat model/ }))
    expect(screen.getByTitle('hipaa-model')).not.toHaveAttribute('aria-disabled')
    expect(screen.getByTitle('soc2-hipaa-model')).not.toHaveAttribute('aria-disabled')
    // Same four rows as with no level selected: two of them disabled.
    const disabled = screen.getAllByTitle(UNAVAILABLE)
    expect(disabled.map(b => b.textContent)).toEqual([
      expect.stringContaining('public-model'),
      expect.stringContaining('soc2-model'),
    ])
    disabled.forEach(button => {
      expect(button).toHaveAttribute('aria-disabled', 'true')
      expect(button).toHaveTextContent(UNAVAILABLE)
      fireEvent.click(button)
    })
    expect(setCurrentModel).not.toHaveBeenCalled()

    fireEvent.click(screen.getByTitle('soc2-hipaa-model'))
    expect(setCurrentModel).toHaveBeenCalledWith('soc2-hipaa-model')
  })

  it('keeps the list intact, all disabled, when the level permits no model', () => {
    setup({ currentModel: 'public-model', complianceLevelFilter: 'Internal' })
    fireEvent.click(screen.getByRole('button', { name: /Select chat model/ }))
    expect(screen.getAllByTitle(UNAVAILABLE)).toHaveLength(MODELS.length)
  })

  it('lists the same models with no level selected, none disabled', () => {
    setup({ currentModel: 'public-model' })
    fireEvent.click(screen.getByRole('button', { name: /Select chat model/ }))
    MODELS.forEach(m => expect(screen.getByTitle(m.name)).not.toHaveAttribute('aria-disabled'))
    expect(screen.queryByTitle(UNAVAILABLE)).not.toBeInTheDocument()
  })

  it('restricts nothing until the level definitions have loaded, like the other pickers', () => {
    marketplaceLevels.current = []
    setup({ currentModel: 'public-model', complianceLevelFilter: 'HIPAA' })
    const button = screen.getByRole('button', { name: /Select chat model/ })
    expect(button.getAttribute('aria-label')).not.toMatch(/outside/)
    fireEvent.click(button)
    expect(screen.queryByTitle(UNAVAILABLE)).not.toBeInTheDocument()
  })

  it('words a security-level restriction differently from a missing API key', () => {
    setup({
      currentModel: 'hipaa-model',
      complianceLevelFilter: 'HIPAA',
      models: [...MODELS, { name: 'byok-model', compliance_level: 'HIPAA', api_key_source: 'user', user_has_key: false }],
    })
    fireEvent.click(screen.getByRole('button', { name: /Select chat model/ }))
    const byok = screen.getByTitle('Configure your API key to use this model')
    expect(byok).toHaveTextContent('byok-model')
    expect(byok).not.toHaveTextContent(UNAVAILABLE)
  })
})
