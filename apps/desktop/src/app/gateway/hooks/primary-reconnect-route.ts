import type { HermesConnection } from '@/global'
import { withTimeout } from '@/lib/with-timeout'
import { resetBackgroundPollingGuard } from '@/store/composer-status'
import { gatewayActivationEpoch } from '@/store/gateway'
import { liveSecondaryConnectionIds, liveSecondaryGatewayScopes } from '@/store/gateway-live-secondaries'
import { reconcileBusyStatesOnReconnect, resetTileRuntimeBindings } from '@/store/session-states'

function wsUrlOrigin(url: string): null | string {
  try {
    return new URL(url).origin
  } catch {
    return null
  }
}

export function fetchPrimaryRouteConnection(
  desktop: NonNullable<Window['hermesDesktop']>,
  primaryConnection: HermesConnection | null,
  wakeOpts?: { wake?: boolean }
): Promise<HermesConnection> {
  if (primaryConnection?.registryScoped && primaryConnection.connectionId) {
    return (
      desktop.getConnectionFor?.({
        connectionId: primaryConnection.connectionId,
        profile: primaryConnection.profile,
        ...wakeOpts
      }) ?? Promise.reject(new Error('Registry gateway connection is unavailable'))
    )
  }

  return desktop.getConnection(primaryConnection?.profile, wakeOpts)
}

/**
 * When re-minting the WS URL moved the local canonical gateway onto a new
 * loopback port (#162473), re-read main's refreshed connection descriptor and
 * publish it via `onRefreshed` if the caller's fence still holds.
 */
export async function syncMovedPrimaryConnection(params: {
  budget: () => number
  conn: HermesConnection
  fetchPrimaryConnection: () => Promise<HermesConnection>
  isCurrent: () => boolean
  onRefreshed: (conn: HermesConnection) => void
  wsUrl: string
}): Promise<HermesConnection> {
  const { budget, conn, fetchPrimaryConnection, isCurrent, onRefreshed, wsUrl } = params
  const mintedOrigin = wsUrlOrigin(wsUrl)

  if (!mintedOrigin || mintedOrigin === wsUrlOrigin(conn.wsUrl)) {
    return conn
  }

  const refreshed = await withTimeout(
    fetchPrimaryConnection(),
    budget(),
    'Timed out refreshing the gateway connection'
  ).catch(() => null)

  if (!refreshed || !isCurrent()) {
    return conn
  }

  onRefreshed(refreshed)

  return refreshed
}

/** Invalidate runtime-derived state after a successful reconnect, scoped to its dialed owner. */
export function resetReconnectedRuntimeState(
  primaryConnectionId: null | string,
  manual: { profile: string; activationEpoch: number } | undefined,
  isActivePrimary: () => boolean
): boolean {
  // A respawned backend re-mints (recycles) runtime ids, so any tile's
  // bound runtime id is now stale — drop them so each tile re-resumes.
  // A legacy remote primary has no registry identity to scope by; fall
  // back to preserving only Bot runtimes owned by provably-live
  // secondaries so the restarted backend's own tiles still rebind.
  resetTileRuntimeBindings(
    manual && primaryConnectionId
      ? { connectionId: primaryConnectionId, profile: manual.profile }
      : (primaryConnectionId ?? { liveConnectionIds: liveSecondaryConnectionIds() })
  )
  // The status-stack poll guard latches session ids the OLD runtime
  // reported gone (4001). A respawned backend re-mints runtimes, so
  // those ids may be live again after re-resume — clear the latch with
  // the same lifetime as the runtime bindings it shadows.
  resetBackgroundPollingGuard()

  // Same staleness, other half: pre-reconnect busy flags are keyed by
  // those dead runtime ids and would never receive their terminal
  // busy:false — clear them or the sidebar running arc lies forever
  // (#53902/#73082). A genuinely live turn re-asserts busy on its next
  // post-reconnect event.
  // A manual retry may finish after the user has moved to another route.
  if (!manual || (isActivePrimary() && gatewayActivationEpoch() === manual.activationEpoch)) {
    reconcileBusyStatesOnReconnect(
      primaryConnectionId
        ? { connectionId: primaryConnectionId, liveSecondaryScopes: liveSecondaryGatewayScopes(), primary: true }
        : undefined
    )
    return true
  }

  return false
}
