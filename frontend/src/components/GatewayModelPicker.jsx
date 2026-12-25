import { useEffect, useState } from 'react'
import { Users, Loader2, RefreshCw, ShieldOff } from 'lucide-react'
import CapabilityIcons from './CapabilityIcons'
import ClassificationBadge from './ClassificationBadge'
import { SECURITY_LEVEL_UNAVAILABLE } from '../utils/complianceAccess'
import {
  parseGatewayModelKey,
  rememberTeamLabel,
  rememberLastTeam,
  lastTeamFor,
} from '../utils/gatewayModels'

async function fetchJson(url) {
  const res = await fetch(url)
  let body = null
  try {
    body = await res.json()
  } catch {
    body = null
  }
  if (!res.ok) {
    const detail = body && typeof body.detail === 'string' ? body.detail : `HTTP ${res.status}`
    const error = new Error(detail)
    // Set by the backend when a fresh sign-in can fix the failure (the
    // session has no usable token to delegate to the gateway).
    const signIn = res.status === 401 ? res.headers?.get('X-Atlas-Sign-In') : null
    error.signInUrl = sameOriginPath(signIn)
    throw error
  }
  return body
}

// Only a path on this origin may become a link: browsers resolve values such
// as `//host` or `/\host` to another site, so parse rather than prefix-check.
function sameOriginPath(value) {
  if (!value || !value.startsWith('/')) return null
  try {
    const url = new URL(value, window.location.origin)
    return url.origin === window.location.origin ? url.pathname : null
  } catch {
    return null
  }
}

function signInHref(signInUrl) {
  return `${signInUrl}?next=${encodeURIComponent(window.location.pathname + window.location.search)}`
}

const LoadError = ({ prefix, error }) => (
  <p className="text-xs atlas-fg-danger" role="alert">
    {prefix}: {error.message}
    {error.signInUrl && (
      <>
        {' '}
        <a
          href={signInHref(error.signInUrl)}
          className="underline font-medium hover:decoration-2"
          data-testid="gateway-signin-link"
        >
          Sign in again
        </a>
      </>
    )}
  </p>
)

/**
 * Team-then-model selection for one enterprise LiteLLM gateway.
 *
 * The user's LiteLLM teams load when the section is shown; choosing a team
 * loads the models that team may call. Choosing a model selects its gateway
 * model key, which carries the team to the backend with every chat turn.
 * `isModelRestricted` (optional) says which models the selected security
 * level disables; they stay listed, greyed out and unselectable (issue
 * #1333). Each model carries its own level when the admin set one.
 *
 * The team shown first is, in order: the team of the selected model, the
 * user's last pick on this gateway, then llmconfig.yml's `default_team`
 * (`gateway.default_team_id`) -- each only while the gateway still lists it
 * for the user. `default_model_id` is marked as the default in its team.
 * `placement` is 'before_models' when llmconfig.yml puts gateways first.
 */
const GatewayModelPicker = ({
  gateway, currentModel, onSelect, user, isModelRestricted, showCompliance, complianceLevels,
  placement = 'after_models',
}) => {
  const current = parseGatewayModelKey(currentModel, [gateway])
  const [teams, setTeams] = useState(null)
  const [teamsError, setTeamsError] = useState(null)
  const [teamId, setTeamId] = useState(
    current?.teamId || lastTeamFor(gateway.name, user) || gateway.default_team_id || ''
  )
  const [models, setModels] = useState(null)
  const [modelsError, setModelsError] = useState(null)
  // Bumped by the refresh button; asks the backend to bypass its cache.
  const [refreshCount, setRefreshCount] = useState(0)
  const base = `/api/llm/gateways/${encodeURIComponent(gateway.name)}`

  useEffect(() => {
    let cancelled = false
    setTeamsError(null)
    fetchJson(`${base}/teams${refreshCount ? '?refresh=true' : ''}`)
      .then(body => {
        if (cancelled) return
        const list = body?.teams || []
        setTeams(list)
        // Drop a remembered team the user no longer belongs to; the
        // configured default team takes its place when the user is in it.
        setTeamId(prev => {
          if (list.some(t => t.team_id === prev)) return prev
          const fallback = gateway.default_team_id
          return fallback && list.some(t => t.team_id === fallback) ? fallback : ''
        })
      })
      .catch(err => { if (!cancelled) setTeamsError(err) })
    return () => { cancelled = true }
  }, [base, refreshCount, gateway.default_team_id])

  useEffect(() => {
    if (!teamId || !teams) {
      setModels(null)
      return
    }
    let cancelled = false
    setModels(null)
    setModelsError(null)
    fetchJson(`${base}/models?team_id=${encodeURIComponent(teamId)}${refreshCount ? '&refresh=true' : ''}`)
      .then(body => { if (!cancelled) setModels(body?.models || []) })
      .catch(err => { if (!cancelled) setModelsError(err) })
    return () => { cancelled = true }
  }, [base, teamId, teams, refreshCount])

  const handleTeamChange = (event) => {
    setTeamId(event.target.value)
    if (event.target.value) rememberLastTeam(gateway.name, event.target.value, user)
  }

  const handleModelSelect = (model) => {
    const team = (teams || []).find(t => t.team_id === teamId)
    rememberTeamLabel(gateway.name, teamId, team?.label || teamId, user)
    onSelect(model.name)
  }

  const selectId = `gateway-team-${gateway.name}`
  // The saved selection names a team the gateway no longer lists for this
  // user (removed from the team, or the team was deleted).
  const currentTeamGone = !!(current && teams && !teams.some(t => t.team_id === current.teamId))
  const currentModelGone = !!(current && models && teamId === current.teamId &&
    !models.some(m => m.name === currentModel))

  return (
    <div
      className={`${placement === 'before_models' ? 'border-b' : 'border-t'} border-gray-600 px-3 py-2 space-y-2`}
      data-testid={`gateway-${gateway.name}`}
      data-placement={placement}
    >
      <div className="flex items-center gap-1.5 text-xs font-semibold text-gray-300">
        <Users className="w-3.5 h-3.5 atlas-fg-agent" />
        <span className="truncate">{gateway.display_name || gateway.name}</span>
        <button
          type="button"
          onClick={() => { setTeams(null); setRefreshCount(n => n + 1) }}
          className="ml-auto p-0.5 text-gray-400 hover:text-gray-300"
          title="Refresh teams and models"
          aria-label="Refresh teams and models"
        >
          <RefreshCw className="w-3 h-3" />
        </button>
      </div>
      {(currentTeamGone || currentModelGone) && (
        <p className="text-xs atlas-fg-warning" role="status">
          Your selected {currentTeamGone ? 'team' : 'model'} is no longer available to you. Choose another.
        </p>
      )}
      {gateway.description && (
        <p className="text-[11px] text-gray-400">{gateway.description}</p>
      )}

      {teamsError ? (
        <LoadError prefix="Could not load teams" error={teamsError} />
      ) : teams === null ? (
        <p className="text-xs text-gray-400 flex items-center gap-1">
          <Loader2 className="w-3 h-3 animate-spin" /> Loading teams...
        </p>
      ) : teams.length === 0 ? (
        <p className="text-xs text-gray-400">You are not a member of any team on this gateway.</p>
      ) : (
        <div>
          <label htmlFor={selectId} className="block text-[11px] text-gray-400 mb-1">1. Team</label>
          <select
            id={selectId}
            value={teamId}
            onChange={handleTeamChange}
            className="w-full bg-gray-700 border border-gray-600 rounded px-2 py-1 text-sm text-gray-200"
          >
            <option value="">Select a team...</option>
            {teams.map(team => (
              <option key={team.team_id} value={team.team_id}>{team.label}</option>
            ))}
          </select>
        </div>
      )}

      {teamId && teams && teams.length > 0 && (
        <div>
          <div className="text-[11px] text-gray-400 mb-1">2. Model</div>
          {modelsError ? (
            <LoadError prefix="Could not load models" error={modelsError} />
          ) : models === null ? (
            <p className="text-xs text-gray-400 flex items-center gap-1">
              <Loader2 className="w-3 h-3 animate-spin" /> Loading models...
            </p>
          ) : models.length === 0 ? (
            <p className="text-xs text-gray-400">This team has no models available.</p>
          ) : (
            <div className="rounded border border-gray-700">
              {models.map(model => {
                const selected = model.name === currentModel
                const isDefault = !!gateway.default_model_id &&
                  teamId === gateway.default_team_id && model.model_id === gateway.default_model_id
                // The team's models listing gives each model's capabilities;
                // the gateway's defaults cover an older backend that doesn't.
                const vision = model.supports_vision ?? gateway.supports_vision
                const tools = model.supports_tools ?? gateway.supports_tools
                const restricted = !!isModelRestricted && isModelRestricted(model)
                return (
                  <button
                    key={model.name}
                    type="button"
                    onClick={() => { if (!restricted) handleModelSelect(model) }}
                    className={`group w-full text-left px-2 py-1.5 text-sm block border-b border-gray-700 last:border-b-0 ${
                      restricted
                        ? 'text-gray-400 opacity-60 cursor-not-allowed'
                        : `hover:bg-gray-700 ${selected ? 'atlas-fg-info' : 'text-gray-200'}`
                    }`}
                    aria-pressed={selected}
                    aria-disabled={restricted || undefined}
                    title={restricted ? SECURITY_LEVEL_UNAVAILABLE : model.model_id}
                  >
                    {/* Same layout as the flat model list: the name wraps at
                        full width, classifications go below (issue #1055). */}
                    <span className="flex items-start gap-2">
                      <span className="min-w-0 flex-1 [overflow-wrap:anywhere]">
                        {model.label || model.model_id}
                        {isDefault && (
                          <span className="ml-1 text-[10px] uppercase tracking-wide text-gray-400" data-testid="gateway-default-model">
                            default
                          </span>
                        )}
                      </span>
                      <span className="flex items-center gap-1 flex-shrink-0 mt-0.5">
                        <CapabilityIcons vision={vision} tools={tools} />
                      </span>
                    </span>
                    {showCompliance && <ClassificationBadge resource={model} levels={complianceLevels} />}
                    {restricted && (
                      <span className="mt-0.5 flex items-center gap-1 text-[11px] text-gray-400" data-testid="security-level-unavailable">
                        <ShieldOff className="w-3 h-3 flex-shrink-0" aria-hidden="true" />
                        {SECURITY_LEVEL_UNAVAILABLE}
                      </span>
                    )}
                  </button>
                )
              })}
            </div>
          )}
        </div>
      )}
    </div>
  )
}

export default GatewayModelPicker
