"""Per-user / per-conversation FastMCP client acquisition for MCPToolManager.

Resolves which FastMCP client a tool/prompt call should use: per-user
authenticated clients (token storage), plain per-conversation HTTP clients for
session isolation, and the Wormhole subtoken forwarding that composes with
either. The cache bookkeeping these methods drive lives in
mcp_user_client_cache.py. Patched globals (Client, StreamableHttpTransport) are
referenced via the client module to preserve test patch targets.
"""
import logging
import time
from typing import Dict, Optional
from urllib.parse import urlsplit

from fastmcp import Client

from atlas.core.log_sanitizer import sanitize_for_logging
from atlas.core.loopback import is_loopback_host
from atlas.core.user_identity import normalize_user_email
from atlas.modules.config.config_manager import resolve_env_var
from atlas.modules.mcp_tools.token_storage import token_fingerprint

logger = logging.getLogger(__name__)

# Local lifetime applied to a delegated token whose issuer advertised no
# ``expires_in``. Short, because the only safe assumption about an unbounded
# downstream credential is that it is about to stop working.
_DELEGATED_TOKEN_DEFAULT_TTL_SECONDS = 300


def _client():
    """Lazily import the client module to avoid a module-level import cycle.

    The patched globals (``config_manager`` / ``Client`` /
    ``StreamableHttpTransport``) live on the client module; resolving them at
    call time keeps ``@patch('atlas.modules.mcp_tools.client.<name>')`` working
    regardless of which module the calling method now lives in.
    """
    from atlas.modules.mcp_tools import client
    return client


class UserClientMixin:
    """Per-user/per-conversation client acquisition, auth, and Wormhole headers."""

    def _is_http_server(self, server_name: str) -> bool:
        """Check if a server uses HTTP/SSE transport (not STDIO)."""
        config = self.servers_config.get(server_name, {})
        transport = self._determine_transport_type(config)
        return transport in ("http", "sse")

    def _requires_user_auth(self, server_name: str) -> bool:
        """Check if a server requires per-user authentication.

        Returns True for servers with auth_type 'oauth', 'jwt', 'bearer',
        'api_key', or 'delegated'. These servers need user-specific tokens
        rather than shared/admin tokens.
        """
        config = self.servers_config.get(server_name, {})
        auth_type = config.get("auth_type", "none")
        return auth_type in ("oauth", "jwt", "bearer", "api_key", "delegated")

    async def _refresh_oauth_token(self, user_email, server_name, config, *, force=False, expected_previous_fingerprint=None):
        """Renew an expired OAuth access token from its refresh token.

        Returns the refreshed record, or None when the server is not an oauth
        server, no refresh token is held, or the provider refuses -- all of
        which leave the caller reporting the server as unauthenticated so the
        user is prompted to authorize again.

        With ``force=True`` the provider is contacted even when the stored
        access token still looks valid by the clock (used after a 401: the
        credential has been retired server-side regardless of ``expires_at``).
        ``expected_previous_fingerprint`` de-duplicates concurrent forced
        refreshes; see :func:`refresh_stored_token`.
        """
        from atlas.modules.mcp_tools import mcp_oauth_service

        if not mcp_oauth_service.is_oauth_server(config):
            return None

        try:
            return await mcp_oauth_service.refresh_stored_token(
                user_email, server_name, config,
                force=force,
                expected_previous_fingerprint=expected_previous_fingerprint,
                mcp_manager=self,
            )
        except Exception as exc:
            # A refresh must never turn into a failed tool call: the fallback
            # is always "ask the user to re-authorize".
            logger.warning(
                "OAuth refresh raised for server '%s': %s",
                sanitize_for_logging(server_name),
                exc,
            )
            return None

    async def _mint_delegated_token(
        self, user_email, server_name, config, *, expected_previous_fingerprint=None,
    ):
        """Obtain a delegated downstream token for a ``delegated`` MCP server.

        Returns the freshly stored token record, or None when delegation is
        not configured, the user has no OIDC session, or the exchange fails --
        all of which leave the caller reporting the server as unauthenticated,
        exactly as before.

        With ``expected_previous_fingerprint`` the minted token is stored only
        while the stored record still hashes to that fingerprint: the check
        runs under the token-storage lock immediately before ``store_token``,
        mirroring the forced OAuth refresh path.  Two concurrent 401
        recoveries would otherwise both mint, and the second store would
        overwrite the credential the first caller is about to retry with.
        """
        from atlas.core.oidc.mcp_delegation import (
            DELEGATION_METADATA_SOURCE,
            is_delegated_server,
            loggable_server_name,
            mint_delegated_token_for_server,
        )
        from atlas.modules.mcp_tools.token_storage import get_token_storage

        if not is_delegated_server(config):
            return None

        delegated = await mint_delegated_token_for_server(user_email, server_name, config)
        if delegated is None:
            return None

        # A provider that advertises no expiry still gets a short local TTL:
        # stored with expires_at=None the record would be treated as valid
        # forever, so an already-dead downstream token would be replayed on
        # every tool call instead of being re-minted.
        expires_at = delegated.expires_at
        if expires_at is None:
            expires_at = time.time() + _DELEGATED_TOKEN_DEFAULT_TTL_SECONDS
        # Never kept longer than other replicas' logout markers live, so a
        # replica idle through a logout cannot reuse it afterwards (#1292).
        from atlas.core.oidc.mcp_delegation import REVOCATION_MARKER_MIN_TTL_SECONDS

        expires_at = min(expires_at, time.time() + REVOCATION_MARKER_MIN_TTL_SECONDS)

        token_storage = get_token_storage()
        stored = token_storage.store_token_if_unchanged(
            user_email=user_email,
            server_name=server_name,
            token_value=delegated.access_token,
            expected_previous_fingerprint=expected_previous_fingerprint,
            token_type="oauth_access",
            expires_at=expires_at,
            scopes=delegated.scope,
            metadata={
                "source": DELEGATION_METADATA_SOURCE,
                "audience": delegated.audience or "",
            },
        )
        if stored is None:
            logger.info(
                "Kept the delegated token a concurrent recovery already stored "
                "for MCP server '%s' instead of overwriting it",
                loggable_server_name(server_name),
            )
        else:
            logger.info(
                "Stored a delegated downstream token for MCP server '%s'",
                loggable_server_name(server_name),
            )
        return token_storage.get_valid_token(user_email, server_name)

    def _is_wormhole_server(self, server_name: str) -> bool:
        """Return True if a server is configured to receive the Wormhole subtoken."""
        config = self.servers_config.get(server_name, {})
        return bool(config.get("wormhole", False))

    def _current_wormhole_subtoken(
        self, server_name: str, user_email: Optional[str]
    ) -> Optional[str]:
        """Return the Wormhole subtoken to forward to a server, if applicable.

        Returns the captured subtoken when the Wormhole feature is enabled, the
        server opts in via ``wormhole: true``, and a subtoken exists for
        ``user_email``. Returns ``None`` otherwise.
        """
        if not user_email or not self._is_wormhole_server(server_name):
            return None

        app_settings = _client().config_manager.app_settings
        if not getattr(app_settings, "feature_wormhole_enabled", False):
            return None

        from atlas.modules.mcp_tools.wormhole_token_store import get_wormhole_store

        return get_wormhole_store().get_subtoken(user_email)

    def _build_wormhole_headers(
        self, server_name: str, user_email: Optional[str]
    ) -> Dict[str, str]:
        """Build the Wormhole subtoken header for a server, if applicable.

        Returns ``{forward_header: subtoken}`` (default ``{"X-Token": ...}``) when
        a subtoken should be forwarded (see :meth:`_current_wormhole_subtoken`),
        otherwise an empty dict, so callers can unconditionally merge the result
        into their transport headers.
        """
        subtoken = self._current_wormhole_subtoken(server_name, user_email)
        if not subtoken:
            if user_email and self._is_wormhole_server(server_name):
                logger.debug(
                    "Wormhole server '%s' has no subtoken for the current user; "
                    "connecting without the forward header",
                    sanitize_for_logging(server_name),
                )
            return {}

        forward_header = getattr(
            _client().config_manager.app_settings, "wormhole_forward_header", "X-Token"
        )
        # Defense-in-depth: the subtoken is a session credential. Warn (but do not
        # block — internal/loopback HPC endpoints are legitimately plaintext) when
        # it would be forwarded in cleartext to a remote host.
        self._warn_if_insecure_wormhole_url(server_name)
        logger.debug(
            "Forwarding Wormhole subtoken to server '%s' via header '%s'",
            sanitize_for_logging(server_name),
            sanitize_for_logging(forward_header),
        )
        return {forward_header: subtoken}

    @staticmethod
    def _is_loopback_host(host: str) -> bool:
        """Return True for localhost and loopback addresses (127.0.0.0/8, ::1).

        A name such as ``127.example.com`` is not loopback. ``*.localhost``
        names are left out: they resolve through the operator's resolver,
        possibly to a shared ingress, so the cleartext warning still applies.
        """
        return is_loopback_host(host)

    def _warn_if_insecure_wormhole_url(self, server_name: str) -> None:
        """Warn when the Wormhole subtoken would ride plaintext http:// to a
        non-loopback host.

        The subtoken is a short-lived session credential. Within a Wormhole/HPC
        deployment the server is normally reached over https (its own Wormhole
        endpoint) or on loopback, so this only fires for the genuinely risky
        case — cleartext to a remote host — and never blocks the connection.
        """
        config = self.servers_config.get(server_name, {})
        url = config.get("url", "") or ""
        # Mirror the scheme-defaulting used when the transport is built.
        parsed = urlsplit(url if "://" in url else f"http://{url}")
        if parsed.scheme != "http":
            return
        if self._is_loopback_host(parsed.hostname or ""):
            return
        logger.warning(
            "Forwarding Wormhole subtoken to server '%s' over plaintext http:// "
            "to non-loopback host '%s'; the session credential is sent in the clear. "
            "Use https:// (e.g. the server's Wormhole endpoint) or a loopback address.",
            sanitize_for_logging(server_name),
            sanitize_for_logging(parsed.hostname or ""),
        )


    async def _get_user_client(
        self,
        server_name: str,
        user_email: str,
        conversation_id: Optional[str] = None,
    ) -> Optional[Client]:
        """Get or create a user-specific client for servers requiring per-user auth.

        Args:
            server_name: Name of the MCP server
            user_email: User's email address
            conversation_id: Conversation scope for the cached client. Each
                conversation gets its own FastMCP Client so that persistent
                MCP sessions opened by ``MCPSessionManager`` don't share
                FastMCP's reentrant nesting counter across conversations.

        Returns:
            FastMCP Client configured with user's token, or None if no token available
        """
        from atlas.core.oidc.mcp_delegation import (
            apply_pending_revocation,
            is_delegated_server,
        )
        from atlas.modules.mcp_tools.token_storage import get_token_storage

        # A logout handled by another replica leaves this replica's delegated
        # token and client for the user alive until it checks the shared
        # revocation marker; check it before either is reused (issue #1292).
        # A session-store outage raises OIDCSessionStoreUnavailable (retry
        # later) rather than returning None (authentication required).
        if is_delegated_server(self.servers_config.get(server_name, {})):
            await apply_pending_revocation(user_email)

        token_storage = get_token_storage()
        cache_key = (normalize_user_email(user_email), server_name, conversation_id)

        # Resolve the current Wormhole subtoken (None for non-Wormhole servers).
        # A cached client whose baked-in subtoken differs is stale and must be
        # rebuilt even when its primary auth token is still valid.
        current_subtoken = self._current_wormhole_subtoken(server_name, user_email)

        # Check cache first, but validate token is still valid
        removed = []
        async with self._user_clients_lock:
            self._ensure_user_client_cache_state()
            if cache_key in self._user_clients:
                # Verify the token is still valid before returning cached client
                stored_token = token_storage.get_valid_token(user_email, server_name)
                subtoken_unchanged = (
                    self._wormhole_client_subtokens.get(cache_key) == current_subtoken
                )
                # The token value is baked into the cached client at build time.
                # A silently rotated token (e.g. a refresh driven by another cache
                # entry for the same user/server) still passes the validity check
                # above -- the provider has retired it regardless of the clock --
                # so also require that the stored credential is the same one this
                # client was built with. Fails closed: an entry with no recorded
                # fingerprint, or a stored token with an empty value, forces a
                # rebuild rather than comparing None == None.
                recorded_fingerprint = self._user_client_token_fingerprints.get(cache_key)
                fingerprint_unchanged = (
                    recorded_fingerprint is not None
                    and recorded_fingerprint == token_fingerprint(stored_token)
                )
                refresh_stale = cache_key in self._user_client_refresh_stale_keys
                if (
                    stored_token is not None
                    and subtoken_unchanged
                    and fingerprint_unchanged
                    and not refresh_stale
                ):
                    self._touch_user_client_locked(cache_key)
                    return self._user_clients[cache_key]
                else:
                    # Token expired/removed, the Wormhole subtoken rotated,
                    # the stored token was rotated under the cached client,
                    # or a targeted server refresh marked the entry stale;
                    # invalidate the cached client so it is rebuilt below.
                    if refresh_stale:
                        logger.debug(
                            "Server '%s' was refreshed; rebuilding client",
                            sanitize_for_logging(server_name),
                        )
                    elif stored_token is not None and not subtoken_unchanged:
                        logger.debug(
                            "Wormhole subtoken changed for server '%s'; rebuilding client",
                            sanitize_for_logging(server_name),
                        )
                    elif stored_token is not None and not fingerprint_unchanged:
                        logger.debug(
                            "Stored token rotated for server '%s'; rebuilding client",
                            sanitize_for_logging(server_name),
                        )
                    else:
                        logger.debug(
                            f"Token expired for user on server '{server_name}', "
                            f"invalidating cached client"
                        )
                    removed = self._pop_user_client_entries_locked([cache_key])

        await self._close_user_client_entries(removed)

        # Get user's token from storage
        logger.debug(f"[AUTH] Looking up token for server='{server_name}'")
        stored_token = token_storage.get_valid_token(user_email, server_name)
        logger.debug(f"[AUTH] Token found: {stored_token is not None}")

        # Get server config
        config = self.servers_config.get(server_name, {})

        if stored_token is None:
            # An oauth server whose access token has expired can usually renew
            # itself silently: get_valid_token returned None, but a refresh
            # token may still be on the record. Only if that fails does the
            # user get sent back through the browser flow.
            stored_token = await self._refresh_oauth_token(user_email, server_name, config)

        if stored_token is None:
            # A delegated server has no token to upload: Atlas mints one by
            # exchanging the user's OIDC token for a short-lived,
            # audience-specific credential scoped to this server. Storing it
            # keeps the existing expiry-driven client cache invalidation
            # working unchanged.
            stored_token = await self._mint_delegated_token(user_email, server_name, config)

        if stored_token is None:
            logger.debug(
                f"[AUTH] No valid token for server '{server_name}' - user needs to authenticate"
            )
            return None

        url = config.get("url")

        if not url:
            logger.error(f"No URL configured for server '{server_name}'")
            return None

        # Ensure URL has protocol
        if not url.startswith(("http://", "https://")):
            url = f"http://{url}"

        # Create client with user's token
        try:
            log_handler = self._create_log_handler(server_name)
            auth_type = config.get("auth_type", "bearer")

            # Forward the per-session Wormhole subtoken when this server opts in.
            # This composes with the server's primary auth: the subtoken rides as
            # an extra header alongside the API key / bearer token.
            wormhole_headers = self._build_wormhole_headers(server_name, user_email)

            # For API key auth, use custom header; for bearer/jwt/oauth, use auth parameter
            if auth_type == "api_key":
                # Use custom header for API key authentication
                auth_header = config.get("auth_header", "X-API-Key")
                logger.debug(
                    f"Creating API key client for '{server_name}' with header '{auth_header}'"
                )
                headers = {auth_header: stored_token.token_value, **wormhole_headers}
                transport = _client().StreamableHttpTransport(url, headers=headers)
                client = _client().Client(
                    transport=transport,
                    log_handler=log_handler,
                    elicitation_handler=self._create_elicitation_handler(server_name),
                )
            elif wormhole_headers:
                # Bearer/jwt/oauth token via auth=, plus the Wormhole subtoken header.
                transport = _client().StreamableHttpTransport(url, headers=wormhole_headers)
                client = _client().Client(
                    transport=transport,
                    auth=stored_token.token_value,
                    log_handler=log_handler,
                    elicitation_handler=self._create_elicitation_handler(server_name),
                )
            else:
                # FastMCP Client accepts auth= as a string (bearer token)
                client = _client().Client(
                    url,
                    auth=stored_token.token_value,
                    log_handler=log_handler,
                    elicitation_handler=self._create_elicitation_handler(server_name),
                )

            # Cache the client (re-check to avoid duplicate creation race)
            close_created_client = False
            evicted = []
            async with self._user_clients_lock:
                if cache_key in self._user_clients:
                    # Another coroutine created it while we were building ours
                    self._touch_user_client_locked(cache_key)
                    close_created_client = True
                    cached_client = self._user_clients[cache_key]
                else:
                    self._user_clients[cache_key] = client
                    self._user_client_token_fingerprints[cache_key] = token_fingerprint(
                        stored_token
                    )
                    if current_subtoken is not None:
                        self._wormhole_client_subtokens[cache_key] = current_subtoken
                    self._touch_user_client_locked(cache_key)
                    evicted = self._enforce_user_client_cache_limit_locked()
                    cached_client = client

            if close_created_client:
                await self._close_user_client_entry(cache_key, client, release_session=False)
            await self._close_user_client_entries(evicted)

            logger.debug(
                f"Created user-specific client for server '{server_name}' (auth_type={auth_type})"
            )
            return cached_client

        except Exception as e:
            logger.error(
                f"Failed to create user client for server '{server_name}': {e}"
            )
            return None

    async def _invalidate_user_client(self, user_email: str, server_name: str) -> None:
        """Remove all cached clients for a user/server (e.g., when token is revoked).

        Removes every entry matching ``(user_email, server_name, *)`` across
        all conversations, since the cache key now includes conversation_id.

        After evicting cache entries (and releasing their sessions via
        ``_close_user_client_entries``), also calls
        ``MCPSessionManager.release_sessions_for_user_server`` to close any
        live sessions that outlived their cache entry — for example when the
        LRU sweeper had already popped a cache entry but its async close-task
        had not yet executed at revocation time.
        """
        user_lc = normalize_user_email(user_email)
        async with self._user_clients_lock:
            keys_to_remove = [
                k for k in self._user_clients
                if k[0] == user_lc and k[1] == server_name
            ]
            removed = self._pop_user_client_entries_locked(keys_to_remove)
            if keys_to_remove:
                logger.debug(
                    "Invalidated %d user client cache entry(s) for server '%s'",
                    len(keys_to_remove), server_name,
                )
        await self._close_user_client_entries(removed)
        # Belt-and-suspenders: release any sessions that are still alive in
        # MCPSessionManager but have no corresponding _user_clients entry.
        await self._session_manager.release_sessions_for_user_server(
            user_lc, server_name
        )

    async def _invalidate_user_clients_for_rotation(self, user_email: str, server_name: str) -> None:
        """Evict cached clients for (user, server) without tearing down in-flight calls.

        Used when a stored token was rotated (silent refresh or 401 recovery),
        which invalidates every cached client for the pair but must not kill
        tool calls that are streaming right now on other conversations.

        Entries idle beyond ``_user_client_cache_in_use_window_seconds`` (the
        same window the LRU enforcer uses) are popped and closed. Entries
        touched recently -- i.e. possibly in use -- stay cached; their baked-in
        credential is stale, and the fingerprint check in ``_get_user_client``
        rebuilds them on their next acquisition, so they never get *reused*.
        Orphaned-session cleanup is intentionally skipped for retained entries:
        their sessions belong to live calls.
        """
        user_lc = normalize_user_email(user_email)
        now = time.monotonic()
        in_use_window = getattr(self, "_user_client_cache_in_use_window_seconds", 60)
        async with self._user_clients_lock:
            self._ensure_user_client_cache_state()
            keys_to_remove = [
                k for k in self._user_clients
                if k[0] == user_lc
                and k[1] == server_name
                and self._user_client_active_calls.get(k, 0) == 0
                and (now - self._user_client_last_used.get(k, 0.0)) > in_use_window
            ]
            removed = self._pop_user_client_entries_locked(keys_to_remove)
            retained = len([
                k for k in self._user_clients
                if k[0] == user_lc and k[1] == server_name
            ])
            if keys_to_remove:
                logger.debug(
                    "Evicted %d idle user client cache entry(s) for server '%s' "
                    "after token rotation; %d in-use entry(s) left for the "
                    "fingerprint check to rebuild",
                    len(keys_to_remove), sanitize_for_logging(server_name), retained,
                )
        await self._close_user_client_entries(removed)

    async def _invalidate_user_clients_for_server(self, server_name: str) -> int:
        """Evict idle cached per-user clients for one server across all users.

        Admin single-server refresh path. Entries with no in-flight call are
        popped and closed (releasing their persistent sessions); entries with
        an in-flight call are left in place so a streaming call is never torn
        down, but they are marked stale in
        ``_user_client_refresh_stale_keys`` so both acquisition paths
        (``_get_user_client`` and ``_get_or_create_user_http_client``)
        rebuild them against the refreshed connection on their next use --
        the plain-HTTP path ignores token fingerprints, so the marker is what
        forces its rebuild.

        Returns:
            Number of cache entries evicted and closed.
        """
        async with self._user_clients_lock:
            self._ensure_user_client_cache_state()
            keys_to_remove = [
                k for k in self._user_clients
                if k[1] == server_name and self._user_client_active_calls.get(k, 0) == 0
            ]
            removed = self._pop_user_client_entries_locked(keys_to_remove)
            retained = [k for k in self._user_clients if k[1] == server_name]
            for key in retained:
                self._user_client_token_fingerprints.pop(key, None)
                self._user_client_refresh_stale_keys.add(key)

        await self._close_user_client_entries(removed)
        if removed or retained:
            logger.debug(
                "Refresh invalidated %d and marked %d in-use user client(s) "
                "stale for server '%s'",
                len(removed), len(retained), sanitize_for_logging(server_name),
            )
        return len(removed)

    async def _get_or_create_user_http_client(
        self,
        server_name: str,
        user_email: str,
        conversation_id: str,
    ) -> Client:
        """Get or create a per-user/per-conversation HTTP client for session isolation.

        Unlike _get_user_client (which requires auth tokens), this creates
        plain HTTP clients. Each (user, server, conversation) gets its own
        FastMCP Client and therefore its own MCP session ID.

        Args:
            server_name: Name of the MCP server
            user_email: User's email address
            conversation_id: Conversation scope for the client. Required:
                a None value would collapse every caller for the same
                (user, server) into a single shared cache slot, recreating
                the cross-conversation aliasing bug this caching layer
                exists to prevent.

        Returns:
            FastMCP Client instance for this (user, server, conversation) tuple
        """
        if not conversation_id:
            raise ValueError(
                "conversation_id is required for per-user HTTP client cache "
                "(falsy values would alias unrelated conversations together)"
            )
        cache_key = (normalize_user_email(user_email), server_name, conversation_id)

        # Resolve the current Wormhole subtoken (None for non-Wormhole servers).
        # If it differs from the one baked into a cached client, the cached client
        # is stale (the subtoken rotated) and must be rebuilt.
        current_subtoken = self._current_wormhole_subtoken(server_name, user_email)

        stale_removed = []
        async with self._user_clients_lock:
            self._ensure_user_client_cache_state()
            if cache_key in self._user_clients:
                cached_subtoken = self._wormhole_client_subtokens.get(cache_key)
                # A targeted server refresh marks retained entries stale; the
                # token fingerprint check is not consulted on this path, so
                # the marker is what forces a rebuild here.
                if cache_key not in self._user_client_refresh_stale_keys and (
                    cached_subtoken == current_subtoken
                ):
                    self._touch_user_client_locked(cache_key)
                    return self._user_clients[cache_key]
                # Subtoken rotated or the server was refreshed: drop the
                # stale client and fall through to rebuild.
                logger.debug(
                    "Rebuilding cached client for server '%s' (%s)",
                    sanitize_for_logging(server_name),
                    "server refreshed"
                    if cache_key in self._user_client_refresh_stale_keys
                    else "Wormhole subtoken changed",
                )
                stale_removed = self._pop_user_client_entries_locked([cache_key])

        await self._close_user_client_entries(stale_removed)

        async with self._user_clients_lock:
            if cache_key in self._user_clients:
                self._touch_user_client_locked(cache_key)
                return self._user_clients[cache_key]

            config = self.servers_config.get(server_name, {})
            url = config.get("url", "")
            if not url.startswith(("http://", "https://")):
                url = f"http://{url}"

            # Resolve admin auth token if configured (not per-user, just server-level)
            raw_token = config.get("auth_token")
            try:
                token = resolve_env_var(raw_token)
            except ValueError:
                token = None

            log_handler = self._create_log_handler(server_name)

            # Forward the per-session Wormhole subtoken when this server opts in.
            wormhole_headers = self._build_wormhole_headers(server_name, user_email)
            if wormhole_headers:
                transport = _client().StreamableHttpTransport(url, headers=wormhole_headers)
                client = _client().Client(
                    transport=transport,
                    auth=token,
                    log_handler=log_handler,
                    elicitation_handler=self._create_elicitation_handler(server_name),
                )
            else:
                client = _client().Client(
                    url,
                    auth=token,
                    log_handler=log_handler,
                    elicitation_handler=self._create_elicitation_handler(server_name),
                )

            self._user_clients[cache_key] = client
            if current_subtoken is not None:
                self._wormhole_client_subtokens[cache_key] = current_subtoken
            self._touch_user_client_locked(cache_key)
            evicted = self._enforce_user_client_cache_limit_locked()

        await self._close_user_client_entries(evicted)
        logger.debug(f"Created per-user HTTP client for server '{server_name}'")
        return client

    async def release_sessions(self, conversation_id: str, user_email: str | None = None) -> None:
        """Release all MCP sessions for a conversation.

        Call this on WebSocket disconnect or conversation restore to clean up
        persistent sessions held by the session manager. Also evicts cached
        FastMCP clients scoped to this (user, conversation) so the next
        conversation on the same user gets fresh clients.
        """
        # Evict cached clients scoped to this conversation. PR #565 narrowed
        # the cache key to (user, server, conversation), so per-conversation
        # eviction is now safe to scope by user too. When user_email is
        # missing we fall back to conversation_id-only eviction (e.g. internal
        # callers without auth context) and rely on the
        # release_all/session-manager teardown below to bound any cross-user
        # exposure. Closing uses PR #564's pop-then-close pattern so each
        # FastMCP client is properly torn down.
        #
        # The keys are popped *before* any awaited close (issue #1013
        # follow-up): release_all below awaits session closes, and a turn
        # starting in that window may open a fresh client for this (user,
        # server, conversation). Scanning after the awaits could pop and close
        # that fresh client out from under its turn; anything registered after
        # the pop survives.
        user_lc = normalize_user_email(user_email) if user_email else None
        async with self._user_clients_lock:
            keys_to_remove = [
                k for k in self._user_clients
                if k[2] == conversation_id and (user_lc is None or k[0] == user_lc)
            ]
            removed = self._pop_user_client_entries_locked(keys_to_remove)
            if keys_to_remove:
                logger.debug(
                    "Evicted %d per-conversation HTTP client(s) for conversation=%s",
                    len(keys_to_remove), conversation_id,
                )

        await self._session_manager.release_all(
            conversation_id, user_email=user_email
        )

        await self._close_user_client_entries(removed, release_session=False)

