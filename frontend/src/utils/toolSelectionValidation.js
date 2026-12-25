import { findServerConfigForMcpKey } from './mcpKeys'

/**
 * Selected tool keys the current config no longer offers.
 *
 * A server that needs per-user credentials is listed with no tools while its
 * discovery is pending or its sign-in has lapsed. That is not a removal, so its
 * selections are kept; the backend refreshes them at turn start and warns if
 * they are still unavailable.
 */
export function findStaleSelectedTools(configTools, selectedToolKeys) {
  const offered = new Set(
    configTools.flatMap(server => server.tools.map(tool => `${server.server}_${tool}`))
  )
  return [...selectedToolKeys].filter(key => {
    if (offered.has(key)) return false
    const server = findServerConfigForMcpKey(key, configTools)
    const needsSignIn = server?.auth_required || server?.auth_type === 'delegated'
    return !(needsSignIn && server.tools.length === 0)
  })
}
