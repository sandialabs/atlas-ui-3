import { useState, useEffect, useCallback, useRef } from 'react'
import { ChevronDown, Wrench, Shield, ShieldOff, Key, Eye, Info } from 'lucide-react'
import { useChat } from '../contexts/ChatContext'
import { useOptionalMarketplace } from '../contexts/MarketplaceContext'
import { isSecurityLevelRestricted, SECURITY_LEVEL_UNAVAILABLE } from '../utils/complianceAccess'
import { complianceDisplayName, classificationsDisplayLabel } from '../utils/complianceDisplay'
import { useEscapeKey } from '../hooks/useEscapeKey'
import { useLLMAuthStatus } from '../hooks/useLLMAuthStatus'
import TokenInputModal from './TokenInputModal'
import GatewayModelPicker from './GatewayModelPicker'
import CapabilityIcons from './CapabilityIcons'
import ClassificationBadge from './ClassificationBadge'

/**
 * Chat model picker.
 *
 * Moved out of the top bar and under the message box (issue #839 review):
 * the chat bar is where the work happens, so the model in use belongs there
 * rather than in a header the user is not looking at. The menu opens upward
 * because it now sits at the bottom of the viewport.
 */
const ModelSelector = () => {
  const {
    models = [],
    llmGateways = [],
    modelPickerOrder = 'models_first',
    user,
    currentModel,
    setCurrentModel,
    features,
    complianceLevelFilter,
    complianceLevels,
  } = useChat()
  const marketplace = useOptionalMarketplace()
  // The level definitions the other pickers judge by. Without a marketplace
  // provider (test harnesses, embeds) nothing is restricted.
  const securityLevels = marketplace?.complianceLevels ?? complianceLevels
  // The selected level renders as its friendly label where one is configured
  // (issue #1117); filtering keeps comparing the canonical value.
  const filterLabel = complianceDisplayName(complianceLevels, complianceLevelFilter)
  const llmAuth = useLLMAuthStatus()
  const [dropdownOpen, setDropdownOpen] = useState(false)
  const [expandedModelInfo, setExpandedModelInfo] = useState(null)
  const [llmAuthModalModel, setLlmAuthModalModel] = useState(null)
  const triggerRef = useRef(null)

  // Escape closes the menu and returns focus to its button (PR #839 review).
  const closeAndRestoreFocus = useCallback(() => {
    setDropdownOpen(false)
    setExpandedModelInfo(null)
    triggerRef.current?.focus()
  }, [])
  useEscapeKey(dropdownOpen && !llmAuthModalModel, closeAndRestoreFocus)

  useEffect(() => {
    llmAuth.fetchAuthStatus()
  // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [])

  const handleModelSelect = (model) => {
    setCurrentModel(model)
    setDropdownOpen(false)
    setExpandedModelInfo(null)
  }

  const complianceEnabled = features?.compliance_levels && !!marketplace
  const currentEntry = models.find(m => (typeof m === 'string' ? m : m.name) === currentModel)
  const currentObj = typeof currentEntry === 'string' ? { name: currentEntry } : currentEntry
  // A gateway model key is long and opaque; show the model and its team.
  const currentLabel = currentObj?.display_name || currentModel
  // Gateway models are chosen in their gateway's section, not the flat list.
  const listedModels = models.filter(m => typeof m === 'string' || !m.gateway)
  const complianceFiltering = complianceEnabled && !!complianceLevelFilter
  // A model the selected security level does not permit stays listed,
  // disabled, with the reason (issue #1333): the list is the same at every
  // level, so a model never looks removed or misconfigured. Only models the
  // user is authorized for reach the browser in the first place.
  // The shared rule (utils/complianceAccess), so this picker agrees with the
  // tool and data source pickers -- including while the level definitions
  // are still loading, when nothing is restricted yet.
  const isRestricted = model => complianceFiltering && isSecurityLevelRestricted(
    securityLevels, complianceLevelFilter, typeof model === 'string' ? { name: model } : model)
  // The selected model can sit outside the filter (a persisted choice, or no
  // compliant replacement existed when the level changed). Flag it on the
  // button too, instead of leaving it looking normal while the menu is shut.
  // llmconfig.yml `model_picker_order: gateways_first` puts the LiteLLM team
  // pickers above the static models.
  const gatewaysFirst = modelPickerOrder === 'gateways_first'
  const gatewaySections = llmGateways.map(gateway => (
    <GatewayModelPicker
      key={gateway.name}
      gateway={gateway}
      currentModel={currentModel}
      onSelect={handleModelSelect}
      user={user}
      isModelRestricted={complianceFiltering ? isRestricted : null}
      showCompliance={complianceEnabled}
      complianceLevels={complianceLevels}
      placement={gatewaysFirst ? 'before_models' : 'after_models'}
    />
  ))
  const currentOutsideFilter = !!currentObj && isRestricted(currentObj)
  const buttonTitle = currentModel
    ? (currentOutsideFilter
      ? `Model: ${currentLabel} is outside the ${filterLabel} security level; choose a compliant model`
      : `Model: ${currentLabel}`)
    : 'Select a model'

  return (
    <div className="composer-toolbar-anchor composer-model-anchor relative min-w-0">
      <button
        type="button"
        ref={triggerRef}
        onClick={() => setDropdownOpen(!dropdownOpen)}
        className={`flex items-center gap-1 px-2 py-1 max-sm:h-8 max-sm:max-w-full rounded transition-colors max-w-[16rem] ${
          currentOutsideFilter
            ? 'atlas-notice-alert border hover:brightness-110'
            : 'bg-gray-700 hover:bg-gray-600 text-gray-200'
        }`}
        title={buttonTitle}
        aria-label={currentModel
          ? `Select chat model, currently ${currentLabel}${currentOutsideFilter ? `, outside the ${filterLabel} security level` : ''}`
          : 'Select chat model'}
        aria-expanded={dropdownOpen}
        aria-haspopup="true"
      >
        {currentOutsideFilter && <Shield className="w-3 h-3 flex-shrink-0 text-amber-400" aria-hidden="true" />}
        <span className="text-xs truncate min-w-0">{currentLabel || 'Model...'}</span>
        {currentObj?.api_key_source === 'user' && (
          <Key className={`w-3 h-3 flex-shrink-0 ${
            currentObj.user_has_key || llmAuth.getModelAuth(currentModel)?.authenticated
              ? 'text-green-400'
              : 'text-orange-400'
          }`} />
        )}
        <ChevronDown className={`w-3 h-3 flex-shrink-0 transition-transform ${dropdownOpen ? 'rotate-180' : ''}`} />
      </button>

      {dropdownOpen && (
        <>
          <div className="fixed inset-0 z-40" onClick={() => { setDropdownOpen(false); setExpandedModelInfo(null) }} />
          <div className="composer-toolbar-popover absolute bottom-full left-0 mb-1 w-72 max-w-[calc(100vw-2rem)] bg-gray-800 border border-gray-600 rounded-lg shadow-lg z-50 max-h-[28rem] overflow-y-auto">
            {gatewaysFirst && gatewaySections}
            {listedModels.length === 0 && llmGateways.length === 0 ? (
              <div className="px-4 py-2 text-gray-400 text-sm">No models available</div>
            ) : (
              listedModels.map(m => {
                const model = typeof m === 'string' ? { name: m } : m
                const modelName = model.name || m
                const needsUserKey = model.api_key_source === 'user'
                const hasUserKey = model.user_has_key === true || llmAuth.getModelAuth(modelName)?.authenticated === true
                const restricted = isRestricted(m)
                const isDisabled = restricted || (needsUserKey && !hasUserKey)
                const isExpanded = expandedModelInfo === modelName
                return (
                  <div key={modelName} className="border-b border-gray-700 last:border-b-0 first:rounded-t-lg last:rounded-b-lg">
                    <div className="flex items-center">
                      {/* A model awaiting the user's API key, or disabled by
                          the security level, stays focusable (aria-disabled,
                          not `disabled`) so keyboard users can still reach its
                          explanation and classification list (#1055, #1333). */}
                      <button
                        type="button"
                        onClick={() => !isDisabled && handleModelSelect(modelName)}
                        className={`group flex-1 min-w-0 text-left px-3 py-2 text-sm ${
                          isDisabled ? 'text-gray-500 cursor-not-allowed' : 'text-gray-200 hover:bg-gray-700'
                        }`}
                        aria-disabled={isDisabled || undefined}
                        title={restricted
                          ? SECURITY_LEVEL_UNAVAILABLE
                          : isDisabled ? 'Configure your API key to use this model' : modelName}
                      >
                        {/* The name gets the full row width and wraps rather
                            than being crowded out; classifications sit on
                            their own line below it (issue #1055). */}
                        <span className="flex items-start gap-2">
                          <span className="min-w-0 flex-1 [overflow-wrap:anywhere]">{modelName}</span>
                          <span className="flex items-center gap-1 flex-shrink-0 mt-0.5">
                            <CapabilityIcons vision={model.supports_vision} tools={model.supports_tools} />
                          </span>
                        </span>
                        {complianceEnabled && <ClassificationBadge resource={model} levels={complianceLevels} />}
                        {restricted && (
                          <span className="mt-0.5 flex items-center gap-1 text-[11px] text-gray-400" data-testid="security-level-unavailable">
                            <ShieldOff className="w-3 h-3 flex-shrink-0" aria-hidden="true" />
                            {SECURITY_LEVEL_UNAVAILABLE}
                          </span>
                        )}
                      </button>
                      {needsUserKey && (
                        <button
                          onClick={(e) => {
                            e.stopPropagation()
                            setLlmAuthModalModel(modelName)
                            setDropdownOpen(false)
                          }}
                          className="px-1.5 py-2 hover:bg-gray-700 transition-colors"
                          title={hasUserKey ? 'API key configured (click to change)' : 'Click to add your API key'}
                        >
                          <Key className={`w-3.5 h-3.5 ${hasUserKey ? 'text-green-400' : 'text-orange-400'}`} />
                        </button>
                      )}
                      <button
                        onClick={(e) => {
                          e.stopPropagation()
                          setExpandedModelInfo(isExpanded ? null : modelName)
                        }}
                        className={`px-2 py-2 hover:bg-gray-700 transition-colors ${isExpanded ? 'text-blue-400' : 'text-gray-500 hover:text-gray-300'}`}
                        title="Model info"
                      >
                        <Info className="w-3.5 h-3.5" />
                      </button>
                    </div>
                    {isExpanded && (
                      <div className="px-3 pb-3 pt-2 text-xs bg-gray-900/50 border-t border-gray-700 space-y-2">
                        {model.model_card && (
                          <p className="text-gray-300 leading-relaxed whitespace-pre-line">{model.model_card}</p>
                        )}
                        {!model.model_card && model.description && (
                          <p className="text-gray-400">{model.description}</p>
                        )}
                        <div className="flex flex-wrap gap-1.5">
                          <span className={`inline-flex items-center gap-1 px-1.5 py-0.5 rounded text-[11px] font-medium ${model.supports_vision ? 'atlas-notice-success border' : 'bg-gray-800 text-gray-500 border border-gray-700'}`}>
                            <Eye className="w-3 h-3" />
                            Vision {model.supports_vision ? '' : '(no)'}
                          </span>
                          <span className={`inline-flex items-center gap-1 px-1.5 py-0.5 rounded text-[11px] font-medium ${model.supports_tools !== false ? 'atlas-notice-info border' : 'bg-gray-800 text-gray-500 border border-gray-700'}`}>
                            <Wrench className="w-3 h-3" />
                            Tools {model.supports_tools !== false ? '' : '(no)'}
                          </span>
                          {complianceEnabled && classificationsDisplayLabel(model, complianceLevels) && (
                            <span className="inline-flex items-start gap-1 min-w-0 max-w-full px-1.5 py-0.5 rounded text-[11px] font-medium bg-blue-600 text-white [overflow-wrap:anywhere]">
                              <Shield className="w-3 h-3 flex-shrink-0 mt-px" />
                              {classificationsDisplayLabel(model, complianceLevels)}
                            </span>
                          )}
                        </div>
                      </div>
                    )}
                  </div>
                )
              })
            )}
            {!gatewaysFirst && gatewaySections}
          </div>
        </>
      )}

      <TokenInputModal
        isOpen={llmAuthModalModel !== null}
        serverName={llmAuthModalModel || ''}
        onClose={() => setLlmAuthModalModel(null)}
        onUpload={async (tokenData) => {
          await llmAuth.uploadToken(llmAuthModalModel, tokenData)
          setLlmAuthModalModel(null)
        }}
        isLoading={llmAuth.loading}
        error={llmAuth.error}
      />
    </div>
  )
}

export default ModelSelector
