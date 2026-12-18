/**
 * The RAG picker must not offer a source the server will exclude at query time.
 *
 * Each source carries two classification sets (issue #1032):
 *   - its per-corpus classifications (the RAG backend's discovery response);
 *   - its RAG server's classifications (rag-sources.json), which the server
 *     checks against the active compliance level on every turn.
 * A source the selected level does not permit at either granularity stays
 * listed but is disabled and says why (issue #1333), so the list is the same
 * at every level and a selected row is always reachable to deselect.
 * `allowed_with` in the level definitions no longer widens either check, and
 * the selected model no longer bounds which sources are offered.
 */

import { describe, it, expect, vi, beforeEach } from 'vitest'
import { render, screen, fireEvent } from '@testing-library/react'
import RagPanel from '../components/RagPanel'
import { useChat } from '../contexts/ChatContext'
import { useMarketplace } from '../contexts/MarketplaceContext'
import { isComplianceAccessible } from '../utils/complianceAccess'

vi.mock('../contexts/ChatContext')
vi.mock('../contexts/MarketplaceContext')

const COMPLIANCE_LEVELS = [
  { name: 'Public', allowed_with: ['Public'] },
  // allowed_with still lists Public, but it no longer grants access.
  { name: 'Internal', allowed_with: ['Internal', 'Public'] }
]

const RAG_SOURCES = [
  {
    id: 'public-docs',
    label: 'public-docs',
    serverName: 'atlas_rag',
    complianceLevel: 'Public',
    serverClassifications: ['Public', 'Internal']
  },
  {
    id: 'shared-docs',
    label: 'shared-docs',
    serverName: 'atlas_rag',
    allowedDataClassifications: ['Public', 'Internal'],
    serverClassifications: ['Public', 'Internal']
  },
  {
    // The corpus says Internal, but its server is only approved for Public.
    id: 'internal-docs',
    label: 'internal-docs',
    serverName: 'legacy_rag',
    complianceLevel: 'Internal',
    serverClassifications: ['Public']
  }
]

function setup({
  complianceLevelFilter = null,
  complianceLevels = COMPLIANCE_LEVELS,
  selectedDataSources = new Set(),
  ragSources = RAG_SOURCES,
  toggleDataSource = vi.fn(),
  addDataSources = vi.fn(),
  currentModel = 'public-model'
} = {}) {
  useChat.mockReturnValue({
    ragSources,
    selectedDataSources,
    toggleDataSource,
    addDataSources,
    clearDataSources: vi.fn(),
    features: { compliance_levels: true },
    complianceLevelFilter,
    models: [
      { name: 'public-model', compliance_level: 'Public' },
      { name: 'internal-model', compliance_level: 'Internal' }
    ],
    currentModel
  })

  useMarketplace.mockReturnValue({
    complianceLevels,
    // The real shared rule, bound to this test's level definitions.
    isComplianceAccessible: (userLevel, classifications) =>
      isComplianceAccessible(complianceLevels, userLevel, classifications)
  })

  render(<RagPanel isOpen={true} onClose={vi.fn()} />)
}

const BOUNDARY_HINT = /Unavailable at the selected security level\./
const rowOf = label => screen.getByText(label).closest('button')

describe('RagPanel - header compliance filter vs. server classifications', () => {
  beforeEach(() => {
    vi.clearAllMocks()
  })

  it('renders a listed source whose server is not approved for the level disabled, not hidden', () => {
    const toggleDataSource = vi.fn()
    setup({ complianceLevelFilter: 'Internal', toggleDataSource })

    expect(screen.getByText('shared-docs')).toBeInTheDocument()
    // internal-docs' corpus is Internal but its server is not approved for
    // Internal: it stays rendered (so a selected row remains reachable) but
    // is disabled and explains why.
    expect(rowOf('internal-docs')).toHaveAttribute('aria-disabled', 'true')
    expect(rowOf('internal-docs').title).toMatch(BOUNDARY_HINT)
    expect(rowOf('internal-docs')).toHaveTextContent(BOUNDARY_HINT)

    fireEvent.click(screen.getByText('internal-docs'))
    expect(toggleDataSource).not.toHaveBeenCalled()
  })

  it('does not disable anything when no compliance level is selected', () => {
    // The selected model no longer bounds the picker: with a Public model and
    // no header filter, every source is listed and enabled.
    setup({ currentModel: 'public-model' })

    expect(screen.getByText('public-docs')).toBeInTheDocument()
    expect(screen.getByText('shared-docs')).toBeInTheDocument()
    expect(screen.getByText('internal-docs')).toBeInTheDocument()
    expect(screen.queryByTitle(BOUNDARY_HINT)).not.toBeInTheDocument()
  })

  it('lists and enables every source approved for the level at both granularities', () => {
    setup({ complianceLevelFilter: 'Public' })

    expect(screen.getByText('public-docs')).toBeInTheDocument()
    expect(screen.getByText('shared-docs')).toBeInTheDocument()
    expect(rowOf('public-docs')).not.toHaveAttribute('aria-disabled')
    expect(rowOf('shared-docs')).not.toHaveAttribute('aria-disabled')
    // The same three rows as with no level selected; the one the level
    // excludes is disabled instead of dropped.
    expect(rowOf('internal-docs')).toHaveAttribute('aria-disabled', 'true')
    expect(screen.getAllByTitle(BOUNDARY_HINT)).toHaveLength(1)
  })

  it('disables by the corpus classifications, not by allowed_with', () => {
    // Internal's allowed_with lists Public, but a Public-only corpus is
    // disabled under Internal; one classified for both is not.
    const toggleDataSource = vi.fn()
    setup({ complianceLevelFilter: 'Internal', toggleDataSource })

    expect(rowOf('public-docs')).toHaveAttribute('aria-disabled', 'true')
    expect(rowOf('public-docs').title).toMatch(BOUNDARY_HINT)
    fireEvent.click(rowOf('public-docs'))
    expect(toggleDataSource).not.toHaveBeenCalled()
    expect(rowOf('shared-docs')).not.toHaveAttribute('aria-disabled')
  })

  it('disables untagged sources while a header filter is active', () => {
    const untagged = { id: 'untagged-docs', label: 'untagged-docs', serverName: 'atlas_rag', serverClassifications: ['Internal'] }
    setup({ complianceLevelFilter: 'Internal', ragSources: [...RAG_SOURCES, untagged] })

    expect(rowOf('untagged-docs')).toHaveAttribute('aria-disabled', 'true')
  })

  it('disables a source whose server declares no classifications under an active filter', () => {
    // An undeclared server is approved for no classified session.
    const undeclaredServer = {
      id: 'orphan-docs',
      label: 'orphan-docs',
      serverName: 'orphan_rag',
      complianceLevel: 'Internal',
      serverClassifications: null
    }
    setup({ complianceLevelFilter: 'Internal', ragSources: [undeclaredServer] })

    expect(rowOf('orphan-docs')).toHaveAttribute('aria-disabled', 'true')
    expect(screen.getByTitle(BOUNDARY_HINT)).toBeInTheDocument()
  })

  it('renders all sources when compliance levels are not loaded', () => {
    // An empty config (fetch pending or failed) must not blank the panel.
    setup({ complianceLevels: [] })

    expect(screen.getByText('public-docs')).toBeInTheDocument()
    expect(screen.getByText('internal-docs')).toBeInTheDocument()
    expect(screen.queryByTitle(BOUNDARY_HINT)).not.toBeInTheDocument()
  })

  it('enableAll skips sources whose server is not approved for the level', () => {
    const addDataSources = vi.fn()
    setup({ complianceLevelFilter: 'Internal', addDataSources })

    fireEvent.click(screen.getByRole('button', { name: /Enable All/i }))
    expect(addDataSources).toHaveBeenCalledWith(['atlas_rag:shared-docs'])
  })

  it('marks a selected out-of-boundary source as excluded', () => {
    setup({
      complianceLevelFilter: 'Internal',
      selectedDataSources: new Set(['legacy_rag:internal-docs'])
    })

    expect(screen.getByText(/Selected but will not be searched/)).toBeInTheDocument()
    expect(screen.getByTitle(/Click to deselect/)).toBeInTheDocument()
  })

  it('lets a selected out-of-boundary source be deselected', () => {
    // The server's denial message tells the user to "Deselect it". Disabling
    // the row must not take that away: an out-of-boundary row that is already
    // selected stays clickable, and clicking it deselects.
    const toggleDataSource = vi.fn()
    setup({
      complianceLevelFilter: 'Internal',
      selectedDataSources: new Set(['legacy_rag:internal-docs']),
      toggleDataSource
    })

    fireEvent.click(screen.getByText('internal-docs'))
    expect(toggleDataSource).toHaveBeenCalledWith('legacy_rag:internal-docs')
  })
})
