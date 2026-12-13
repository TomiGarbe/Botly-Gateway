from __future__ import annotations

from urllib.parse import quote, urlencode

from fastapi import APIRouter, Depends, HTTPException, Query, Request, Response, status
from fastapi.responses import RedirectResponse

from app.core.config import get_settings
from app.core.logging import get_logger
from app.models.requests import CoreChannelBindingRequest, ConnectionQuickMessageRequest, ConnectionWebhookRequest, CreateConnectionRequest, InstagramOutboundMessageRequest, UpdateConnectionRequest
from app.services.connections import (
    ConnectionManagedElsewhereError,
    ChannelDisabledError,
    ConnectionClientNotFoundError,
    ConnectionNotFoundError,
    ChannelNotImplementedError,
    ProviderDisabledError,
    ProviderNotImplementedError,
    UnsupportedConnectionProviderError,
    UnsupportedConnectionChannelError,
    get_connection_service,
)
from app.services.connection_operations import (
    ConnectionOperationUnavailableError,
    get_connection_operations_service,
)
from app.services.connection_diagnostics import get_connection_diagnostics_service
from app.services.authorization import require_reviewer_client_access, require_reviewer_connection_access
from app.services.credential_manager import ProviderAccountReference, get_credential_manager
from app.services.core_control_plane import CoreControlPlaneError, get_core_control_plane_client
from app.services.gateway_settings import get_gateway_settings_service
from app.services.normalization import list_logical_messages
from app.services.core_inbound_dispatcher import get_core_inbound_dispatcher
from app.services.connection_webhook_activity import get_connection_webhook_activity_service
from app.services.connection_setups import ConnectionSetupConflictError, ConnectionSetupNotFoundError, get_connection_setup_service
from app.services.instagram_oauth import InstagramOAuthError, InstagramOAuthIntent, InstagramOAuthService, InstagramOAuthStateStore


_service = get_connection_service()
_operations = get_connection_operations_service()
_diagnostics = get_connection_diagnostics_service()
logger = get_logger(__name__)


async def _authorize_connection_target(request: Request) -> None:
    """Apply business ownership to every per-connection management route."""
    parts = request.url.path.rstrip("/").split("/")
    if len(parts) < 3 or parts[1] != "connections":
        return
    if len(parts) >= 4 and parts[2] == "meta" and parts[3] == "instagram":
        return
    try:
        connection = await _service.get_connection(parts[2])
        require_reviewer_connection_access(request, connection)
        channel = getattr(connection, "channel", None)
        if getattr(channel, "id", None) == "instagram" and getattr(connection, "provider_account", None) and not (getattr(connection, "readiness", None) or {}).get("ready"):
            suffix = "/".join(parts[3:])
            onboarding_routes = {"instagram/readiness", "instagram/verify", "instagram/disconnect"}
            is_connection_record = len(parts) == 3 and request.method in {"GET", "DELETE"}
            if not is_connection_record and suffix not in onboarding_routes:
                raise HTTPException(
                    status_code=409,
                    detail="Instagram onboarding must pass every Meta verification before the connection can be used",
                )
    except ConnectionNotFoundError:
        raise HTTPException(status_code=404, detail="Connection not found")


router = APIRouter(prefix="/connections", tags=["connections"], dependencies=[Depends(_authorize_connection_target)])
_instagram_oauth = InstagramOAuthService()
_instagram_oauth_states = InstagramOAuthStateStore()


def _core_control_plane_http_error(exc: CoreControlPlaneError) -> HTTPException:
    # The client deliberately emits only safe, user-actionable messages.
    return HTTPException(status_code=exc.status_code, detail=str(exc))


def _authenticated_actor_id(request: Request) -> str:
    user = getattr(request.state, "user", None)
    actor_id = str(getattr(user, "id", "") or "").strip()
    if not actor_id:
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="Instagram OAuth requires an authenticated user session")
    return actor_id


def _instagram_ui_callback_url(connection_id: str, outcome: str) -> str:
    """Build a public, credential-free UI return URL after an opt-in OAuth flow."""
    frontend_base = str(getattr(get_settings(), "frontend_app_url", "") or "").strip().rstrip("/")
    if not frontend_base:
        raise InstagramOAuthError("FRONTEND_APP_URL is required for Instagram OAuth UI redirects", status_code=503)
    path = f"/connections/{quote(connection_id, safe='')}"
    return f"{frontend_base}{path}?{urlencode({'oauth': outcome})}"


def _instagram_setup_ui_callback_url(client_id: str, setup_id: str, outcome: str) -> str:
    frontend_base = str(getattr(get_settings(), "frontend_app_url", "") or "").strip().rstrip("/")
    if not frontend_base:
        raise InstagramOAuthError("FRONTEND_APP_URL is required for Instagram OAuth UI redirects", status_code=503)
    path = f"/clients/{quote(client_id, safe='')}/connections/instagram/new"
    return f"{frontend_base}{path}?{urlencode({'oauth': outcome, 'setup_id': setup_id})}"


def _instagram_intent_redirect_url(intent: InstagramOAuthIntent, outcome: str) -> str:
    if intent.setup_id:
        return _instagram_setup_ui_callback_url(intent.client_id, intent.setup_id, outcome)
    return _instagram_ui_callback_url(intent.connection_id, outcome)


_INSTAGRAM_CALLBACK_STAGE_DETAILS = {
    "state_validation": ("oauth_state", "OAuth state validation failed"),
    "token_exchange": ("POST /oauth/access_token", "Instagram authorization code exchange failed"),
    "account_discovery": ("GET /me", "Instagram account discovery failed"),
    "meta_webhook_verification": ("GET /{instagram-account-id}/subscribed_apps", "Instagram webhook verification failed"),
    "credential_persistence": ("provider_credentials.upsert", "Instagram credential persistence failed"),
    "binding": ("provider_account.binding", "Instagram provider account binding failed"),
    "connection_update": ("connection.update", "Instagram connection update failed"),
    "readiness_verification": ("instagram.readiness", "Instagram connection readiness verification failed"),
    "final_redirect": ("frontend_ui_redirect", "Instagram OAuth final redirect failed"),
}


def _log_instagram_callback_stage(
    *,
    stage: str,
    outcome: str,
    intent: InstagramOAuthIntent | None = None,
    error: Exception | None = None,
) -> None:
    """Emit bounded, credential-free callback diagnostics.

    Never serialize exception messages: transport errors and future provider
    exceptions may embed request data. The stage maps to a fixed safe message.
    Request correlation is attached by RequestLoggingMiddleware's structlog
    context in production.
    """
    operation, safe_error = _INSTAGRAM_CALLBACK_STAGE_DETAILS.get(stage, ("instagram_oauth_callback", "Instagram OAuth callback failed"))
    fields = {
        "stage": stage,
        "outcome": outcome,
        "operation": getattr(error, "operation", None) or operation,
        "provider": "meta",
        "channel": "instagram",
    }
    if intent:
        if intent.connection_id:
            fields["connection_id"] = intent.connection_id
        if intent.setup_id:
            fields["setup_id"] = intent.setup_id
    if error:
        fields["error_type"] = type(error).__name__
        fields["error"] = safe_error
        provider_status = getattr(error, "provider_http_status", None)
        if isinstance(provider_status, int):
            fields["provider_http_status"] = provider_status
        logger.warning("instagram_oauth_callback_stage", **fields)
        return
    logger.info("instagram_oauth_callback_stage", **fields)


async def _bind_instagram_core_channel(connection, channel):
    """Create the server-owned binding and persist only its encrypted credential."""
    result = await get_core_control_plane_client().bind(
        gateway_client_id=connection.client_id,
        gateway_connection_id=connection.id,
        core_channel_id=channel.id,
        channel_type="instagram",
    )
    return _service.bind_instagram_core_channel(
        connection_id=connection.id,
        core_channel_id=result.channel.id,
        dispatch_credential=result.dispatch_credential,
        core_binding_id=result.id,
        core_channel_name=result.channel.name,
    )


async def _verify_meta_subscription(oauth, access_token: str, provider_account_id: str) -> None:
    """Invoke the production Meta probe while keeping narrow test doubles usable."""
    verifier = getattr(oauth, "verify_messaging_webhook_subscription", None)
    if verifier is not None:
        await verifier(access_token, provider_account_id)


async def _verify_meta_connection(oauth, access_token: str, provider_account_id: str) -> None:
    verifier = getattr(oauth, "verify_connection", None)
    if verifier is not None:
        await verifier(access_token, provider_account_id)


async def _verify_instagram_connection(connection):
    """Promote Instagram after Meta succeeds, independently of Botly Core."""
    readiness = _service.instagram_readiness(
        connection.id,
        required_scopes=_instagram_oauth.requested_scopes(),
    )
    if readiness.get("ready"):
        return connection

    record = _service.require_instagram_meta_connection(connection.id)
    account_data = record.get("provider_account") if isinstance(record.get("provider_account"), dict) else {}
    account = ProviderAccountReference(
        "meta", "instagram", str(account_data.get("providerAccountId") or "")
    )
    access_token = get_credential_manager().get_provider_access_token(account)
    if not access_token:
        raise InstagramOAuthError("Instagram credentials are unavailable", status_code=409)
    # The callback already persisted these live Meta checks. Do not hammer
    # Graph on every UI poll; only re-run them when the durable markers are
    # absent (for example after an interrupted older onboarding).
    if not readiness.get("metaApiVerified") or not readiness.get("webhookSubscribed"):
        await _verify_meta_connection(_instagram_oauth, access_token, account.provider_account_id)
        connection = _service.mark_instagram_meta_verified(connection.id)
    verified = _service.instagram_readiness(connection.id, required_scopes=_instagram_oauth.requested_scopes())
    if verified.get("ready"):
        return connection
    raise InstagramOAuthError("Instagram connection verification did not complete", status_code=409)


@router.get("/meta/instagram/authorize")
async def authorize_instagram(
    request: Request,
    connection_id: str | None = None,
    setup_id: str | None = None,
    ui_return: bool = False,
):
    """Create a server-owned OAuth intent and redirect to Meta Instagram Login."""
    try:
        actor_id = _authenticated_actor_id(request)
        if bool(connection_id) == bool(setup_id):
            raise InstagramOAuthError("Exactly one Instagram connection or setup is required")
        if setup_id:
            setup_service = get_connection_setup_service()
            setup = setup_service.get(setup_id)
            require_reviewer_client_access(request, str(setup["client_id"]))
            if setup.get("provider") != "meta" or setup.get("channel") != "instagram":
                raise InstagramOAuthError("Instagram OAuth requires a Meta + Instagram setup")
            if setup.get("state") not in {"onboarding", "failed"}:
                raise InstagramOAuthError("Instagram setup cannot start OAuth from its current state", status_code=409)
            record = {"client_id": setup["client_id"]}
            ui_return = True
        else:
            connection = await _service.get_connection(str(connection_id))
            require_reviewer_connection_access(request, connection)
            record = _service.require_instagram_meta_connection(str(connection_id))
        get_gateway_settings_service().require_channel_available("instagram")
        get_gateway_settings_service().require_provider_available("meta")
        _instagram_oauth.validate_configuration()
        if ui_return:
            # Fail before state creation rather than persist credentials and
            # discover a missing browser UI origin only at the final redirect.
            if setup_id:
                _instagram_setup_ui_callback_url(str(record["client_id"]), setup_id, "success")
            else:
                _instagram_ui_callback_url(str(connection_id), "success")
        state = _instagram_oauth_states.create(
            InstagramOAuthIntent(
                connection_id=str(connection_id or ""),
                client_id=str(record["client_id"]),
                actor_id=actor_id,
                ui_return=ui_return,
                setup_id=setup_id,
            )
        )
        return RedirectResponse(_instagram_oauth.authorization_url(state=state), status_code=status.HTTP_307_TEMPORARY_REDIRECT)
    except (ConnectionNotFoundError, ConnectionSetupNotFoundError):
        raise HTTPException(status_code=404, detail="Connection or setup not found")
    except (UnsupportedConnectionProviderError, ConnectionSetupConflictError, InstagramOAuthError) as exc:
        raise HTTPException(status_code=getattr(exc, "status_code", 422), detail=str(exc))


@router.get("/meta/instagram/callback")
async def instagram_oauth_callback(
    state: str | None = Query(default=None),
    code: str | None = Query(default=None),
    error: str | None = Query(default=None),
    error_description: str | None = Query(default=None),
):
    """Complete a state-bound OAuth intent. This callback intentionally accepts no IDs from clients."""
    intent: InstagramOAuthIntent | None = None
    ui_outcome = "failed"
    stage = "state_validation"
    try:
        intent = _instagram_oauth_states.consume(state)
        _log_instagram_callback_stage(stage=stage, outcome="passed", intent=intent)
        if error:
            ui_outcome = "cancelled" if error == "access_denied" else "failed"
            raise InstagramOAuthError("Instagram authorization was denied" if error == "access_denied" else "Instagram authorization failed")
        if not code:
            raise InstagramOAuthError("OAuth code is required")
        if intent.provider_id != "meta" or intent.channel_type != "instagram":
            raise InstagramOAuthError("OAuth state has an invalid provider/channel binding", status_code=500)
        setup_service = get_connection_setup_service() if intent.setup_id else None
        if setup_service and intent.setup_id:
            setup = setup_service.get(intent.setup_id)
            if str(setup.get("client_id") or "") != intent.client_id or setup.get("provider") != "meta" or setup.get("channel") != "instagram":
                raise InstagramOAuthError("OAuth state tenant binding is invalid", status_code=403)
            setup_service.begin_meta_provisioning(intent.setup_id)
        else:
            record = _service.require_instagram_meta_connection(intent.connection_id)
            if str(record.get("client_id") or "") != intent.client_id:
                raise InstagramOAuthError("OAuth state tenant binding is invalid", status_code=403)
        stage = "token_exchange"
        token = await _instagram_oauth.exchange_code(code)
        _log_instagram_callback_stage(stage=stage, outcome="passed", intent=intent)
        stage = "account_discovery"
        account_data = await _instagram_oauth.discover_account(token.access_token)
        _log_instagram_callback_stage(stage=stage, outcome="passed", intent=intent)
        stage = "meta_webhook_verification"
        await _verify_meta_subscription(
            _instagram_oauth,
            token.access_token,
            account_data.provider_account_id,
        )
        _log_instagram_callback_stage(stage=stage, outcome="passed", intent=intent)
        account = ProviderAccountReference("meta", "instagram", account_data.provider_account_id)
        stage = "binding"
        if intent.setup_id:
            _service.assert_instagram_provider_account_unbound(account)
        else:
            _service.assert_instagram_provider_account_available(intent.connection_id, account)
        _log_instagram_callback_stage(stage=stage, outcome="passed", intent=intent)
        stage = "credential_persistence"
        get_credential_manager().upsert_provider_credentials(
            account=account,
            access_token=token.access_token,
            access_token_ref=f"meta://instagram/{account.provider_account_id}/token",
            source="instagram_business_login",
            scopes=token.granted_scopes,
            expires_at=token.expires_at,
            metadata={"tokenType": "bearer"},
        )
        _log_instagram_callback_stage(stage=stage, outcome="passed", intent=intent)
        stage = "connection_update"
        metadata = {**account_data.metadata(), "metaApiVerified": True, "webhookSubscribed": True}
        if setup_service and intent.setup_id:
            completed = setup_service.complete_instagram(
                intent.setup_id, provider_account_id=account.provider_account_id, metadata=metadata,
            )
            connection = await _service.get_connection(str(completed["connection_id"]))
        else:
            connection = _service.bind_instagram_provider_account(
                connection_id=intent.connection_id,
                account=account,
                metadata=metadata,
                required_scopes=_instagram_oauth.requested_scopes(),
            )
        _log_instagram_callback_stage(stage=stage, outcome="passed", intent=intent)
        # Botly channels are created and selected manually after Meta onboarding.
        # Completing OAuth must never provision or choose a Core channel.
        if not _service.instagram_readiness(connection.id, required_scopes=_instagram_oauth.requested_scopes()).get("ready"):
            stage = "readiness_verification"
            connection = await _verify_instagram_connection(connection)
            _log_instagram_callback_stage(stage=stage, outcome="passed", intent=intent)
        if intent.ui_return:
            stage = "final_redirect"
            redirect_url = _instagram_intent_redirect_url(intent, "success")
            _log_instagram_callback_stage(stage=stage, outcome="passed", intent=intent)
            return RedirectResponse(redirect_url, status_code=status.HTTP_303_SEE_OTHER)
        return {"ok": True, "connection": connection.public_dict()}
    except (ConnectionNotFoundError, ConnectionSetupNotFoundError) as exc:
        _log_instagram_callback_stage(stage=stage, outcome="failed", intent=intent, error=exc)
        if intent and intent.ui_return:
            return RedirectResponse(_instagram_intent_redirect_url(intent, "failed"), status_code=status.HTTP_303_SEE_OTHER)
        raise HTTPException(status_code=404, detail="Connection not found")
    except (UnsupportedConnectionProviderError, ConnectionSetupConflictError, InstagramOAuthError) as exc:
        if intent and intent.setup_id:
            try:
                get_connection_setup_service().mark_meta_failed(intent.setup_id)
            except Exception:
                pass
        _log_instagram_callback_stage(stage=stage, outcome="failed", intent=intent, error=exc)
        if intent and intent.ui_return:
            return RedirectResponse(_instagram_intent_redirect_url(intent, ui_outcome), status_code=status.HTTP_303_SEE_OTHER)
        raise HTTPException(status_code=getattr(exc, "status_code", 422), detail=str(exc))
    except Exception as exc:
        if intent and intent.setup_id:
            try:
                get_connection_setup_service().mark_meta_failed(intent.setup_id)
            except Exception:
                pass
        _log_instagram_callback_stage(stage=stage, outcome="failed", intent=intent, error=exc)
        if intent and intent.ui_return:
            return RedirectResponse(_instagram_intent_redirect_url(intent, ui_outcome), status_code=status.HTTP_303_SEE_OTHER)
        raise HTTPException(status_code=500, detail="Instagram OAuth callback failed")


@router.get("/{connection_id}/instagram/readiness")
async def instagram_connection_readiness(connection_id: str, request: Request):
    try:
        connection = await _service.get_connection(connection_id)
        require_reviewer_connection_access(request, connection)
        _service.require_instagram_meta_connection(connection_id)
        return _service.instagram_readiness(connection_id, required_scopes=_instagram_oauth.requested_scopes())
    except ConnectionNotFoundError:
        raise HTTPException(status_code=404, detail="Connection not found")
    except (UnsupportedConnectionProviderError, InstagramOAuthError) as exc:
        raise HTTPException(status_code=getattr(exc, "status_code", 422), detail=str(exc))


@router.get("/{connection_id}/instagram/messages")
async def list_instagram_messages(connection_id: str, request: Request, limit: int = Query(default=200, ge=1, le=500)):
    connection = await _service.get_connection(connection_id)
    require_reviewer_connection_access(request, connection)
    _service.require_instagram_meta_connection(connection_id)
    return {"items": list_logical_messages(connection_id, limit=limit)}


@router.get("/{connection_id}/instagram/inbound-deliveries")
async def list_instagram_inbound_deliveries(connection_id: str, request: Request, limit: int = Query(default=200, ge=1, le=500)):
    """Expose the safe, durable G4 delivery trace for this Instagram connection."""
    connection = await _service.get_connection(connection_id)
    require_reviewer_connection_access(request, connection)
    _service.require_instagram_meta_connection(connection_id)
    return {"items": get_core_inbound_dispatcher().list_connection_deliveries(connection_id, limit=limit)}


@router.get("/{connection_id}/groups")
async def list_connection_groups(connection_id: str, request: Request):
    """Read-only WhatsApp group transport view; capture decisions belong to Core."""
    from app.services.connection_registry import get_connection_registry
    from app.services.group_automatic import _directories
    from app.services.group_overview import group_overview

    connection = await _service.get_connection(connection_id)
    require_reviewer_connection_access(request, connection)
    record = get_connection_registry().connection_record_by_id(connection_id)
    if not record or (record.get("provider_id"), record.get("channel_id")) != ("evolution", "whatsapp"):
        raise HTTPException(status_code=404, detail="La conexión no admite grupos de WhatsApp.")
    deliveries = get_core_inbound_dispatcher().deliveries_for_connection(connection_id)
    return group_overview(record, deliveries, directory_loaded=record["legacy_name"] in _directories)


@router.get("/{connection_id}/messages")
async def list_connection_messages(connection_id: str, request: Request, limit: int = Query(default=200, ge=1, le=500)):
    """Provider-neutral timeline used by the shared connection workspace."""
    try:
        connection = await _service.get_connection(connection_id)
        require_reviewer_connection_access(request, connection)
        instance = connection_id if connection.channel.id == "instagram" else _service.connection_runtime_name(connection_id)
        return {"items": list_logical_messages(instance, limit=limit)}
    except ConnectionNotFoundError:
        raise HTTPException(status_code=404, detail="Connection not found")


@router.post("/{connection_id}/instagram/messages")
async def send_instagram_message(connection_id: str, body: InstagramOutboundMessageRequest, request: Request):
    try:
        _authenticated_actor_id(request)
        connection = await _service.get_connection(connection_id)
        require_reviewer_connection_access(request, connection)
        return await _service.send_instagram_text(connection_id=connection_id, external_id=body.external_id, text=body.text)
    except ConnectionNotFoundError:
        raise HTTPException(status_code=404, detail="Connection not found")
    except (UnsupportedConnectionProviderError, ValueError) as exc:
        raise HTTPException(status_code=422, detail=str(exc))


@router.post("/{connection_id}/instagram/disconnect")
async def disconnect_instagram(connection_id: str, request: Request):
    try:
        _authenticated_actor_id(request)
        connection = await _service.get_connection(connection_id)
        require_reviewer_connection_access(request, connection)
        binding = _service.instagram_core_channel_binding(connection_id)
        # Legacy bindings created before the control-plane have no Core binding
        # identifier. Preserve their existing local disconnect behavior.
        if binding and binding.get("bindingId"):
            try:
                await get_core_control_plane_client().revoke_binding(
                    gateway_client_id=connection.client_id,
                    binding_id=binding["bindingId"],
                )
            except CoreControlPlaneError as exc:
                # 404: Core no longer has the binding. 403: the business was deleted, and its
                # Gateway tenant with it. Either way there is nothing left to revoke in Core,
                # and the connection must still be disconnected here.
                if exc.status_code not in {403, 404}:
                    raise _core_control_plane_http_error(exc)
                logger.warning(
                    "instagram_core_binding_already_gone",
                    connection_id=connection_id,
                    status_code=exc.status_code,
                )
        return _service.disconnect_instagram_connection(connection_id).public_dict()
    except ConnectionNotFoundError:
        raise HTTPException(status_code=404, detail="Connection not found")
    except UnsupportedConnectionProviderError as exc:
        raise HTTPException(status_code=422, detail=str(exc))


@router.put("/{connection_id}/instagram/core-channel")
async def bind_instagram_core_channel(connection_id: str, body: CoreChannelBindingRequest, request: Request):
    """Bind a selected Core Channel without accepting browser credentials."""
    try:
        _authenticated_actor_id(request)
        connection = await _service.get_connection(connection_id)
        require_reviewer_connection_access(request, connection)
        _service.require_instagram_meta_connection(connection_id)
        result = await get_core_control_plane_client().bind(
            gateway_client_id=connection.client_id,
            gateway_connection_id=connection_id,
            core_channel_id=body.core_channel_id,
            channel_type="instagram",
        )
        return _service.bind_instagram_core_channel(
            connection_id=connection_id,
            core_channel_id=result.channel.id,
            dispatch_credential=result.dispatch_credential,
            core_binding_id=result.id,
            core_channel_name=result.channel.name,
        ).public_dict()
    except ConnectionNotFoundError:
        raise HTTPException(status_code=404, detail="Connection not found")
    except CoreControlPlaneError as exc:
        raise _core_control_plane_http_error(exc)
    except (UnsupportedConnectionProviderError, RuntimeError, ValueError) as exc:
        raise HTTPException(status_code=422, detail=str(exc))


@router.post("/{connection_id}/instagram/verify")
async def verify_instagram_connection(connection_id: str, request: Request):
    """Run the Meta-owned readiness gate without creating a Botly channel."""
    try:
        _authenticated_actor_id(request)
        connection = await _service.get_connection(connection_id)
        require_reviewer_connection_access(request, connection)
        _service.require_instagram_meta_connection(connection_id)
        verified = await _verify_instagram_connection(connection)
        return verified.public_dict()
    except ConnectionNotFoundError:
        raise HTTPException(status_code=404, detail="Connection not found")
    except InstagramOAuthError as exc:
        raise HTTPException(status_code=exc.status_code, detail=str(exc))
    except (UnsupportedConnectionProviderError, RuntimeError, ValueError) as exc:
        raise HTTPException(status_code=422, detail=str(exc))


@router.get("/{connection_id}/instagram/core-channels")
async def list_instagram_core_channels(connection_id: str, request: Request):
    """Expose only tenant-scoped, safe Core Channel metadata to the UI."""
    try:
        _authenticated_actor_id(request)
        connection = await _service.get_connection(connection_id)
        require_reviewer_connection_access(request, connection)
        _service.require_instagram_meta_connection(connection_id)
        channels = await get_core_control_plane_client().discover_channels(
            gateway_client_id=connection.client_id,
            channel_type="instagram",
        )
        return {"items": [channel.public_dict() for channel in channels]}
    except ConnectionNotFoundError:
        raise HTTPException(status_code=404, detail="Connection not found")
    except UnsupportedConnectionProviderError as exc:
        raise HTTPException(status_code=422, detail=str(exc))
    except CoreControlPlaneError as exc:
        raise _core_control_plane_http_error(exc)


@router.get("")
async def list_connections(request: Request, client_id: str | None = Query(default=None, min_length=1, max_length=128)):
    if client_id:
        require_reviewer_client_access(request, client_id)
    connections = await _service.list_connections(client_id)
    visible = []
    for connection in connections:
        try:
            require_reviewer_connection_access(request, connection)
        except HTTPException:
            continue
        visible.append(connection.public_dict())
    return visible


@router.get("/{connection_id}")
async def get_connection(connection_id: str, request: Request):
    try:
        connection = await _service.get_connection(connection_id)
        require_reviewer_connection_access(request, connection)
        return connection.public_dict()
    except ConnectionNotFoundError:
        raise HTTPException(status_code=404, detail="Connection not found")


@router.post("", status_code=status.HTTP_201_CREATED)
async def create_connection(body: CreateConnectionRequest, request: Request):
    try:
        require_reviewer_client_access(request, body.client_id)
        connection = _service.create_connection(
            client_id=body.client_id,
            channel=body.channel,
            name=body.name,
            provider=body.provider,
        )
        if body.provider == "evolution":
            connection = await _service.start_evolution_connection(connection.id)
        return connection.public_dict()
    except ConnectionClientNotFoundError:
        raise HTTPException(status_code=404, detail="Client not found")
    except (UnsupportedConnectionChannelError, UnsupportedConnectionProviderError) as exc:
        raise HTTPException(status_code=422, detail=str(exc))
    except (ChannelNotImplementedError, ChannelDisabledError, ProviderNotImplementedError, ProviderDisabledError) as exc:
        raise HTTPException(status_code=422, detail=str(exc))


@router.get("/{connection_id}/qr")
async def get_connection_qr(connection_id: str):
    try:
        return await _service.evolution_qr(connection_id)
    except ConnectionNotFoundError:
        raise HTTPException(status_code=404, detail="Connection not found")
    except ConnectionManagedElsewhereError as exc:
        raise HTTPException(status_code=409, detail=str(exc))
    except UnsupportedConnectionProviderError as exc:
        raise HTTPException(status_code=422, detail=str(exc))
    except (ProviderNotImplementedError, ProviderDisabledError) as exc:
        raise HTTPException(status_code=422, detail=str(exc))


@router.patch("/{connection_id}")
async def update_connection(connection_id: str, body: UpdateConnectionRequest, request: Request):
    try:
        require_reviewer_connection_access(request, await _service.get_connection(connection_id))
        return (await _service.update_connection(connection_id, name=body.name)).public_dict()
    except ConnectionNotFoundError:
        raise HTTPException(status_code=404, detail="Connection not found")
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc))


@router.delete("/{connection_id}", status_code=status.HTTP_204_NO_CONTENT)
async def delete_connection(connection_id: str, request: Request) -> Response:
    try:
        require_reviewer_connection_access(request, await _service.get_connection(connection_id))
        await _service.delete_connection(connection_id)
    except ConnectionNotFoundError:
        raise HTTPException(status_code=404, detail="Connection not found")
    return Response(status_code=status.HTTP_204_NO_CONTENT)


@router.get("/{connection_id}/webhook")
async def get_connection_webhook(connection_id: str):
    try:
        return _operations.webhook(connection_id)
    except KeyError:
        raise HTTPException(status_code=404, detail="Connection not found")


@router.get("/{connection_id}/webhook/deliveries")
async def get_connection_webhook_deliveries(connection_id: str, limit: int = Query(default=50, ge=1, le=200)):
    try:
        return _operations.webhook_deliveries(connection_id, limit=limit)
    except KeyError:
        raise HTTPException(status_code=404, detail="Connection not found")


@router.get("/{connection_id}/webhook/activity")
async def get_connection_webhook_activity(connection_id: str, request: Request, limit: int = Query(default=100, ge=1, le=200)):
    """Provider-neutral, safe transport activity for the Connection workspace."""
    try:
        connection = await _service.get_connection(connection_id)
        require_reviewer_connection_access(request, connection)
        return {"items": get_connection_webhook_activity_service().list(connection_id, limit=limit)}
    except (ConnectionNotFoundError, KeyError):
        raise HTTPException(status_code=404, detail="Connection not found")


@router.get("/{connection_id}/webhook/configuration")
async def verify_connection_webhook_configuration(connection_id: str):
    """Read-only verification; this route never sends a webhook request."""
    try:
        return _operations.verify_webhook_configuration(connection_id)
    except KeyError:
        raise HTTPException(status_code=404, detail="Connection not found")


@router.get("/{connection_id}/integration-endpoints")
async def get_connection_integration_endpoints(connection_id: str):
    try:
        return _operations.integration_endpoints(connection_id)
    except KeyError:
        raise HTTPException(status_code=404, detail="Connection not found")
    except ConnectionOperationUnavailableError as exc:
        raise HTTPException(status_code=409, detail=str(exc))
    except Exception as exc:
        logger.error("connection_reconnect_failed", connection_id=connection_id, error=str(exc))
        raise HTTPException(
            status_code=getattr(exc, "status_code", 502),
            detail="Evolution reconnect/webhook verification failed",
        )


@router.put("/{connection_id}/webhook")
async def update_connection_webhook(connection_id: str, body: ConnectionWebhookRequest):
    try:
        return _operations.update_webhook(
            connection_id,
            body.url,
            auth_type=body.auth_type,
            auth_config=body.auth_config,
            custom_headers=body.custom_headers,
        )
    except KeyError:
        raise HTTPException(status_code=404, detail="Connection not found")
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc))


@router.post("/{connection_id}/webhook/test")
async def test_connection_webhook(connection_id: str):
    try:
        return await _operations.test_webhook(connection_id)
    except KeyError:
        raise HTTPException(status_code=404, detail="Connection not found")
    except ConnectionOperationUnavailableError as exc:
        raise HTTPException(status_code=409, detail=str(exc))


@router.get("/{connection_id}/api-key")
async def get_connection_api_key(connection_id: str, reveal: bool = Query(default=False)):
    try:
        return _operations.api_key(connection_id, reveal=reveal)
    except KeyError:
        raise HTTPException(status_code=404, detail="Connection not found")


@router.post("/{connection_id}/api-key/regenerate")
async def regenerate_connection_api_key(connection_id: str):
    try:
        return _operations.regenerate_api_key(connection_id)
    except KeyError:
        raise HTTPException(status_code=404, detail="Connection not found")


@router.post("/{connection_id}/disconnect")
async def disconnect_connection(connection_id: str):
    from app.adapters.evolution.errors import EvolutionError

    try:
        result = await _operations.disconnect(connection_id)
        return {"ok": True, **result}
    except KeyError:
        raise HTTPException(status_code=404, detail="Connection not found")
    except ConnectionOperationUnavailableError as exc:
        raise HTTPException(status_code=409, detail=str(exc))
    except EvolutionError as exc:
        logger.error("connection_disconnect_failed", connection_id=connection_id, error=str(exc))
        raise HTTPException(status_code=502, detail="El proveedor no pudo desvincular la sesión. Intentá nuevamente.")


@router.get("/{connection_id}/whatsapp/coexistence")
async def get_whatsapp_coexistence(connection_id: str, request: Request):
    from app.services.connection_registry import get_connection_registry

    connection = await _service.get_connection(connection_id)
    require_reviewer_connection_access(request, connection)
    record = get_connection_registry().connection_record_by_id(connection_id) or {}
    return {"coexistence": record.get("coexistence") or {}}


@router.post("/{connection_id}/whatsapp/coexistence/sync")
async def request_whatsapp_coexistence_sync(connection_id: str, request: Request):
    """Ask Meta once for the WhatsApp Business app contacts and up to 180 days of chats."""
    from app.services.cloud_coexistence import request_coexistence_sync

    connection = await _service.get_connection(connection_id)
    require_reviewer_connection_access(request, connection)
    if (connection.provider.id, connection.channel.id) != ("meta", "whatsapp"):
        raise HTTPException(status_code=409, detail="La sincronización de la app de WhatsApp Business es solo para WhatsApp oficial.")
    try:
        return await request_coexistence_sync(_service.connection_runtime_name(connection_id))
    except ValueError as exc:
        raise HTTPException(status_code=409, detail=str(exc))


@router.post("/{connection_id}/reconnect")
async def reconnect_connection(connection_id: str):
    try:
        result = await _operations.reconnect(connection_id)
        return {"ok": True, **result}
    except KeyError:
        raise HTTPException(status_code=404, detail="Connection not found")
    except ConnectionOperationUnavailableError as exc:
        raise HTTPException(status_code=409, detail=str(exc))


@router.get("/{connection_id}/status")
async def get_connection_status(connection_id: str, request: Request):
    try:
        connection = await _service.get_connection(connection_id)
        require_reviewer_connection_access(request, connection)
        if connection.provider.id == "evolution":
            # The QR panel polls this until linked: it must reflect the WhatsApp
            # session, not whether the Gateway process is reachable.
            return await _operations.status(connection_id)
        availability = await _diagnostics.verify_availability(connection_id)
        summary = availability["diagnostics"]["summary"]
        return {
            "connected": bool(availability["runtime_available"]),
            "last_activity_at": availability.get("last_activity_at"),
            "last_heartbeat_at": summary.get("last_heartbeat_at"),
            "deprecated": True,
            "diagnostic": "verify_availability",
        }
    except KeyError:
        raise HTTPException(status_code=404, detail="Connection not found")
    except ValueError as exc:
        raise HTTPException(status_code=409, detail=str(exc))


@router.get("/{connection_id}/availability")
async def verify_connection_availability(connection_id: str):
    try:
        return await _diagnostics.verify_availability(connection_id)
    except KeyError:
        raise HTTPException(status_code=404, detail="Connection not found")
    except ValueError as exc:
        raise HTTPException(status_code=409, detail=str(exc))


@router.get("/{connection_id}/diagnostics")
async def get_connection_diagnostics(connection_id: str):
    try:
        return await _diagnostics.snapshot(connection_id)
    except KeyError:
        raise HTTPException(status_code=404, detail="Connection not found")
    except ValueError as exc:
        raise HTTPException(status_code=409, detail=str(exc))


@router.post("/{connection_id}/messages")
async def send_connection_quick_message(connection_id: str, body: ConnectionQuickMessageRequest, request: Request):
    try:
        connection = await _service.get_connection(connection_id)
        require_reviewer_connection_access(request, connection)
        if connection.channel.id == "instagram" and connection.provider.id == "meta":
            return await _service.send_instagram_text(connection_id=connection_id, external_id=body.external_id, text=body.text)
        return await _operations.send_quick_message(connection_id, number=body.external_id, text=body.text)
    except KeyError:
        raise HTTPException(status_code=404, detail="Connection not found")
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc))
    except Exception as exc:
        status_code = getattr(exc, "status_code", 502)
        raise HTTPException(status_code=status_code if isinstance(status_code, int) else 502, detail="Message delivery failed")


@router.get("/{connection_id}/activity")
async def get_connection_activity(connection_id: str, request: Request, limit: int = Query(default=5, ge=1, le=20)):
    try:
        require_reviewer_connection_access(request, await _service.get_connection(connection_id))
        return {"items": _operations.recent_activity(connection_id, limit)}
    except KeyError:
        raise HTTPException(status_code=404, detail="Connection not found")
