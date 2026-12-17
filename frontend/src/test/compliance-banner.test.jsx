/**
 * Compliance classification banner rendering (issue #1045).
 *
 * The shell banner is driven by the open conversation's recorded
 * classification, or by the selected level for a new conversation. It renders
 * only for levels that configure a banner and is never dismissible.
 */

import { describe, it, expect, vi, beforeEach, afterEach } from 'vitest'
import { readFileSync } from 'node:fs'
import React from 'react'
import { render, screen, cleanup } from '@testing-library/react'

vi.mock('../contexts/ChatContext', () => ({
  useChat: vi.fn(),
}))

import ComplianceBanner, { CLASSIFICATION_FONT } from '../components/ComplianceBanner'
import { useChat } from '../contexts/ChatContext'

const LEVELS = [
  { name: 'UUR', aliases: [], allowed_with: ['UUR'], banner: { label: 'UUR', background_color: '#007A33', text_color: '#FFFFFF' } },
  {
    name: 'CUI',
    aliases: [],
    allowed_with: ['CUI'],
    banner: {
      label: 'CONTROLLED UNCLASSIFIED INFORMATION',
      background_color: '#502B85',
      text_color: '#FFFFFF',
      pattern: { type: 'edge_stripes', color: '#9871B9', width: 8, angle: 45 },
    },
  },
  { name: 'Internal', aliases: [], allowed_with: ['Internal'] },
]

const setChat = (over = {}) => {
  useChat.mockReturnValue({
    complianceEnabled: true,
    complianceLevels: LEVELS,
    activeComplianceFilter: null,
    activeConversationId: null,
    messages: [],
    activeConversationClassification: null,
    ...over,
  })
}

const banner = () => screen.queryByTestId('compliance-banner')

beforeEach(() => vi.clearAllMocks())
afterEach(cleanup)

describe('ComplianceBanner', () => {
  it('renders the selected level for a new conversation', () => {
    setChat({ activeComplianceFilter: 'UUR' })
    render(<ComplianceBanner />)

    expect(banner()).toBeTruthy()
    expect(screen.getByText('UUR')).toBeTruthy()
    expect(banner().dataset.level).toBe('UUR')
    expect(banner().dataset.unknown).toBe('false')
  })

  it('renders nothing when no level configures a banner', () => {
    setChat({
      complianceLevels: [{ name: 'Internal', aliases: [], allowed_with: ['Internal'] }],
      activeComplianceFilter: 'Internal',
    })
    render(<ComplianceBanner />)

    expect(banner()).toBeNull()
  })

  it('renders nothing when compliance levels are disabled', () => {
    setChat({ complianceEnabled: false, activeComplianceFilter: 'UUR' })
    render(<ComplianceBanner />)

    expect(banner()).toBeNull()
  })

  it('uses the recorded classification for an open conversation, not the selector', () => {
    setChat({
      activeComplianceFilter: 'UUR',
      activeConversationId: 'conv-1',
      messages: [{ role: 'user', content: 'hi' }],
      activeConversationClassification: { state: 'classified', level: 'CUI' },
    })
    render(<ComplianceBanner />)

    expect(screen.getByText('CONTROLLED UNCLASSIFIED INFORMATION')).toBeTruthy()
    expect(banner().dataset.level).toBe('CUI')
  })

  it('shows a neutral unavailable marking for an untrustworthy record', () => {
    setChat({
      activeComplianceFilter: 'UUR',
      activeConversationId: 'conv-1',
      messages: [{ role: 'user', content: 'hi' }],
      activeConversationClassification: { state: 'legacy', level: null },
    })
    render(<ComplianceBanner />)

    expect(screen.getByText('CLASSIFICATION UNAVAILABLE')).toBeTruthy()
    expect(banner().dataset.unknown).toBe('true')
    // Never silently shows the less restrictive selector level.
    expect(screen.queryByText('UUR')).toBeNull()
  })

  it('draws two bounded bands for edge stripes, leaving a solid center', () => {
    setChat({ activeComplianceFilter: 'CUI' })
    const { container } = render(<ComplianceBanner />)

    // The banner body stays solid so the label sits on the base color.
    expect(banner().style.backgroundImage).toBe('')
    const bands = container.querySelectorAll('[aria-hidden="true"]')
    expect(bands).toHaveLength(2)
    for (const band of bands) {
      expect(band.style.backgroundImage).toContain('repeating-linear-gradient')
      expect(parseFloat(band.style.height)).toBeLessThanOrEqual(8)
    }
  })

  it('colours a solid banner and keeps the label uppercase', () => {
    setChat({ activeComplianceFilter: 'UUR' })
    render(<ComplianceBanner />)

    expect(banner().style.backgroundColor).toBe('rgb(0, 122, 51)')
    const label = screen.getByText('UUR')
    expect(label.className).toContain('uppercase')
    expect(label.className).toContain('text-[10px]')
    expect(label.className).toContain('sm:text-[12px]')
  })

  it('is not dismissible', () => {
    setChat({ activeComplianceFilter: 'UUR' })
    render(<ComplianceBanner />)

    expect(screen.queryByRole('button')).toBeNull()
  })
})


// The shell classification marking must remain independent of every themed
// desktop/background, including saturated and highly decorative presets.
describe('classification marking is independent of the active UI theme', () => {
  it.each(['dark', 'light', 'windows-xp-luna', 'dos-cga', 'vaporwave', 'maximalist-banners',
    // Modern tier and accessibility themes (issue #1308).
    'oled-black', 'warm-paper', 'nord', 'catppuccin-latte', 'high-contrast-dark',
    'high-contrast-light', 'colorblind-safe-light'])(
    'keeps the same CUI marking and solid contrast region under %s', id => {
      document.documentElement.setAttribute('data-atlas-theme', id)
      setChat({ activeComplianceFilter: 'CUI' })
      const { container, unmount } = render(<ComplianceBanner />)
      const el = banner()
      expect(el).toHaveAttribute('role', 'status')
      expect(el).toHaveAttribute('aria-label', 'Compliance classification: CONTROLLED UNCLASSIFIED INFORMATION')
      expect(el.style.backgroundColor).toBe('rgb(80, 43, 133)')
      expect(screen.getByText('CONTROLLED UNCLASSIFIED INFORMATION').style.color)
        .toBe('rgb(255, 255, 255)')
      expect(container.querySelectorAll('[aria-hidden="true"]')).toHaveLength(2)
      unmount()
      document.documentElement.removeAttribute('data-atlas-theme')
    },
  )
})

// User customization (accent, density, width, font) must not recolor or
// resize the classification marking either (issue #1308).
describe('classification marking is independent of user theme customization', () => {
  it.each([
    ['nord', { 'data-atlas-accent': 'rose', 'data-atlas-density': 'compact' }],
    ['dark', { 'data-atlas-accent': 'amber', 'data-atlas-width': 'narrow', 'data-atlas-font': 'mono' }],
    ['high-contrast-light', { 'data-atlas-accent': 'violet', 'data-atlas-font': 'readable' }],
  ])('keeps the CUI marking under %s with %o', (id, attrs) => {
    const root = document.documentElement
    root.setAttribute('data-atlas-theme', id)
    for (const [name, value] of Object.entries(attrs)) root.setAttribute(name, value)
    try {
      setChat({ activeComplianceFilter: 'CUI' })
      const { unmount } = render(<ComplianceBanner />)
      const el = banner()
      expect(el.style.backgroundColor).toBe('rgb(80, 43, 133)')
      const label = screen.getByText('CONTROLLED UNCLASSIFIED INFORMATION')
      expect(label.style.color).toBe('rgb(255, 255, 255)')
      // Fixed pixel sizes and font: compact density (a root font-size change)
      // and the body-font choice (--atlas-font-ui) cannot resize or restyle it.
      expect(label.className).toContain('text-[10px]')
      expect(label.className).toContain('sm:text-[12px]')
      expect(label.className).not.toMatch(/\btext-(xs|sm|base)\b/)
      expect(el.className).toContain('min-h-[24px]')
      expect(el.className).not.toMatch(/rem\]/)
      expect(label.style.fontFamily).toContain('Inter')
      expect(label.style.fontFamily).not.toContain('var(')
      // The Readable preset's body word-spacing must not reach the marking.
      expect(label.style.wordSpacing).toBe('normal')
      unmount()
    } finally {
      for (const name of ['data-atlas-theme', ...Object.keys(attrs)]) root.removeAttribute(name)
    }
  })
})

describe('classification marking font stack', () => {
  it('matches the Atlas base body font stack in index.css', () => {
    const indexCss = readFileSync('src/index.css', 'utf8')
    const body = indexCss.match(/body \{\s*font-family: ([^;]+);/)
    expect(body).not.toBeNull()
    expect(CLASSIFICATION_FONT).toBe(body[1].trim())
  })
})
