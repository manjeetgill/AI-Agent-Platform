"""Inbound-only WhatsApp support. Credentials are operator supplied, never returned by APIs."""

import asyncio
import hashlib
import hmac
import json
import logging
import os
import re
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Literal
from urllib.parse import urlsplit
from uuid import UUID, uuid4

from fastapi import APIRouter, Header, HTTPException, Query, Request
from fastapi.responses import PlainTextResponse
from pydantic import Field, model_validator

from . import knowledge
from .service_identity import authenticate
from .tasks import Strict, TaskError


class Channel(Strict):
    phone_id: str = Field(pattern=r"^\d{5,30}$")
    name: str = Field(min_length=1, max_length=80)
    documents: list[UUID] = Field(default_factory=list, max_length=50)
    execution_mode: Literal['RAG', 'SAHAYAK'] = 'RAG'

    @model_validator(mode='after')
    def validate_documents(self):
        if self.execution_mode == 'RAG' and not self.documents:
            raise ValueError('RAG channels require documents')
        return self


class ClinicBridge(Strict):
    clinic_id: UUID
    url: str = Field(max_length=2048)
    secret: str = Field(min_length=32, max_length=256)


class Workflow(Strict):
    execution_mode: Literal["RAG", "SAHAYAK"]


class Activation(Strict):
    enabled: bool


class ProviderUpdate(Strict):
    provider: Literal["chakra", "meta"]


class HumanReply(Strict):
    text: str = Field(min_length=1, max_length=4000)


class Takeover(Strict):
    mode: str = Field(pattern=r"^(AUTO|HUMAN)$")


class AgentDetails(Strict):
    name: str = Field(min_length=1, max_length=80)
    documents: list[UUID] = Field(min_length=1, max_length=50)


def connection_configs():
    values = json.loads(os.environ.get("AI_WHATSAPP_CONNECTIONS", "{}"))
    filename = os.environ.get("AI_WHATSAPP_CONNECTIONS_FILE")
    if filename:
        path = Path(filename)
        if path.is_symlink():
            raise HTTPException(503, "Unsafe WhatsApp credential file")
        if path.exists():
            if path.stat().st_mode & 0o077 or path.stat().st_uid != os.getuid():
                raise HTTPException(503, "WhatsApp credential file must be private")
            values.update(json.loads(path.read_text()))
    return values


def connection(phone, app=None, provider=None):
    raw_value = connection_configs().get(phone)
    if not raw_value:
        raise HTTPException(503, "WhatsApp connection not provisioned for this app")
    if isinstance(raw_value, dict) and ("chakra" in raw_value or "meta" in raw_value):
        selected_provider = provider or ("chakra" if "chakra" in raw_value else "meta")
        prov_dict = raw_value.get(selected_provider)
        if not prov_dict:
            raise HTTPException(503, f"WhatsApp provider {selected_provider} not provisioned for this number")
        root_fields = {k: v for k, v in raw_value.items() if k not in ("chakra", "meta")}
        value = {**root_fields, **prov_dict}
        if "provider" not in value:
            value["provider"] = selected_provider
    else:
        value = raw_value
        if provider and value.get("provider") and value.get("provider") != provider:
            raise HTTPException(503, f"WhatsApp provider {provider} not provisioned for this number")

    if not value or (app is not None and str(value.get("app_id") or "") != str(app)):
        raise HTTPException(503, "WhatsApp connection not provisioned for this app")
    if value.get('provider') == 'chakra':
        secret = value.get('webhook_secret')
        if (not all(value.get(k) for k in ('access_token', 'plugin_id', 'waba_id'))
            or not secret or len(secret) < 32
            or value.get('phone_id') != phone
            or not re.fullmatch(r'v\d+\.\d+', value.get('graph_version', ''))):
            raise HTTPException(503, 'Chakra connection incomplete')
        return {**value, 'webhook_secret': secret, 'provider': 'chakra'}
    if value.get('provider', 'meta') != 'meta':
        raise HTTPException(503, 'Unsupported WhatsApp provider')
    verify = value.get("verify_token") or os.environ.get("AI_META_VERIFY_TOKEN")
    if not all(value.get(k) for k in ("access_token", "app_secret", "graph_version")) or not verify:
        raise HTTPException(503, "WhatsApp connection incomplete")
    if not re.fullmatch(r"v\d+\.\d+", value["graph_version"]):
        raise HTTPException(503, "Invalid Graph API version")
    return {**value, "verify_token": verify, "provider": "meta"}


async def audit(conn, channel, conversation, event, actor):
    await conn.execute(
        "INSERT INTO whatsapp_audit(channel_id,conversation_id,event,actor) VALUES(%s,%s,%s,%s)",
        (channel, conversation, event, actor),
    )


async def ingest(pool, channel, payload):
    """Atomic message + queue record; retrying a webhook cannot create a second job."""
    from .calling_worker import ingest as ingest_calls
    await ingest_calls(pool, channel, payload)
    async with pool.connection() as conn, conn.transaction():
        for entry in payload.get("entry", []):
            for change in entry.get("changes", []):
                value = change.get("value", {})
                metadata = value.get("metadata", {})
                if metadata.get("phone_number_id") != channel["phone_id"]:
                    continue
                display = re.sub(r'[^0-9]', '', str(metadata.get('display_phone_number', '')))
                if re.fullmatch(r'[1-9]\d{7,14}', display):
                    await conn.execute('''UPDATE whatsapp_channels SET display_number=%s
                        WHERE id=%s AND (display_number IS NULL OR display_number<>%s)''',
                        ('+' + display, channel['id'], '+' + display))
                for status in value.get("statuses", []):
                    if status.get("status") in {"sent", "delivered", "read", "failed"}:
                        await conn.execute(
                            """UPDATE whatsapp_outbound SET delivery=%s,updated_at=now()
                            WHERE channel_id=%s AND outbound_id=%s AND
                            (delivery IS NULL OR delivery NOT IN ('read','delivered')
                             OR (delivery='delivered' AND %s='read'))""",
                            (status["status"], channel["id"], status.get("id"), status["status"]),
                        )
                        err = None
                        if status["status"] == "failed" and status.get("errors"):
                            first_err = status["errors"][0] if isinstance(status["errors"], list) else status["errors"]
                            if isinstance(first_err, dict):
                                err = first_err.get("title") or first_err.get("message") or str(first_err.get("code") or "")
                        await conn.execute(
                            """UPDATE whatsapp_alert_deliveries SET delivery=%s,
                            error=COALESCE(NULLIF(%s,''),error),updated_at=now()
                            WHERE channel_id=%s AND provider_id=%s AND
                            (delivery IS NULL OR delivery NOT IN ('read','delivered')
                             OR (delivery='delivered' AND %s='read'))""",
                            (status['status'], err or '', channel['id'], status.get('id'), status['status']),
                        )
                        # Ignore stale receipts; sent/read evidence takes precedence over uncertainty.
                        await conn.execute(
                            """UPDATE whatsapp_messages m SET delivery=%s,updated_at=now()
                            FROM whatsapp_conversations c WHERE m.conversation_id=c.id AND c.channel_id=%s
                            AND m.outbound_id=%s AND (m.delivery IS NULL OR m.delivery NOT IN ('read','delivered')
                                OR (m.delivery='delivered' AND %s='read'))""",
                            (status["status"], channel["id"], status.get("id"), status["status"]),
                        )
                for msg in value.get("messages", []):
                    sender, mid = msg.get("from", ""), msg.get("id", "")
                    if (
                        not re.fullmatch(r"\d{5,20}", sender)
                        or not isinstance(mid, str)
                        or not 1 <= len(mid) <= 300
                    ):
                        continue
                    try:
                        at = datetime.fromtimestamp(int(msg["timestamp"]), UTC)
                    except (KeyError, ValueError, TypeError, OverflowError, OSError):
                        continue
                    if at > datetime.now(UTC) + timedelta(minutes=5):
                        continue
                    body = msg.get("text", {}).get("body", "") if msg.get("type") == "text" else ""
                    if msg.get('type') == 'interactive' and channel.get('execution_mode') == 'SAHAYAK':
                        selection = msg.get('interactive', {})
                        if isinstance(selection, dict):
                            chosen = selection.get('button_reply') or selection.get('list_reply') or {}
                            body = chosen.get('id', '') if isinstance(chosen, dict) else ''
                            if not isinstance(body, str) or not re.fullmatch(r'(?:sc|wp):[a-f0-9]{20}:\d', body):
                                body = ''
                    if not isinstance(body, str):
                        body = ""
                    conversation = await (
                        await conn.execute(
                            """INSERT INTO whatsapp_conversations(id,channel_id,customer)
                        VALUES(%s,%s,%s) ON CONFLICT(channel_id,customer) DO UPDATE SET updated_at=now() RETURNING *""",
                            (uuid4(), channel["id"], sender),
                        )
                    ).fetchone()
                    from .whatsapp_alerts import consume_verification
                    verification = await consume_verification(conn, channel['id'], sender, body)
                    clean_text = body.strip().lower()
                    clinic_mode = channel.get('execution_mode') == 'SAHAYAK'
                    clinic_control = clinic_mode and clean_text in {'human', 'agent', 'stop', 'unsubscribe'}
                    # If conversation is currently in HUMAN mode, sending "agent" or "bot" or "menu" restores AUTO mode
                    if conversation["mode"] == "HUMAN" and clean_text in {"agent", "bot", "menu", "start"}:
                        await conn.execute("UPDATE whatsapp_conversations SET mode='AUTO' WHERE id=%s", (conversation["id"],))
                        conversation["mode"] = "AUTO"
                    handoff = (
                        (not body.strip() and not clinic_mode)
                        or len(body) > 1500
                        or (not clinic_control and clean_text in {"human", "agent", "stop", "unsubscribe"})
                    )
                    state = (
                        "CANCELLED" if verification else "HANDOFF"
                        if handoff or conversation["mode"] == "HUMAN" or not channel["enabled"]
                        else "PENDING"
                    )
                    inserted = await (
                        await conn.execute(
                            """INSERT INTO whatsapp_messages
                        (id,conversation_id,provider_id,body,received_at,status) VALUES(%s,%s,%s,%s,%s,%s)
                        ON CONFLICT(provider_id) DO NOTHING RETURNING id""",
                            (uuid4(), conversation["id"], mid, body[:1500], at, state),
                        )
                    ).fetchone()
                    if inserted:
                        from .whatsapp_opt_in import consume_alert_start
                        await consume_alert_start(conn, channel['id'], conversation['id'], inserted['id'], body, at)
                        if verification:
                            await audit(conn, channel['id'], conversation['id'], 'recipient:verified', 'provider')
                        if clinic_control:
                            # Let Sahayak persist consent/handoff, but cancel older queued automatic replies immediately.
                            await conn.execute("UPDATE whatsapp_messages SET status='CANCELLED' WHERE conversation_id=%s AND id<>%s AND NOT human_reply AND status IN ('PENDING','GENERATING','READY')", (conversation['id'], inserted['id']))
                        if clean_text in {"stop", "unsubscribe"}:
                            await conn.execute('UPDATE whatsapp_conversations SET opted_out=true WHERE id=%s', (conversation['id'],))
                        if handoff and not clinic_mode:
                            await conn.execute(
                                "UPDATE whatsapp_conversations SET mode='HUMAN' WHERE id=%s",
                                (conversation["id"],),
                            )
                            await conn.execute(
                                "UPDATE whatsapp_messages SET status='CANCELLED' WHERE conversation_id=%s AND NOT human_reply AND status IN ('PENDING','GENERATING','READY')",
                                (conversation["id"],),
                            )
                        await audit(conn, channel["id"], conversation["id"], "inbound:" + state, "provider")


def install_whatsapp(app):
    router = APIRouter()

    async def context(request, scope):
        pool = request.app.state.repository.pool
        claims = await authenticate(
            pool, request.headers.get("authorization", ""), request.headers.get("X-External-User-ID"), scope
        )
        return pool, claims

    async def owned(conn, channel_id, claims, lock=False):
        row = await (
            await conn.execute(
                """SELECT * FROM whatsapp_channels
            WHERE id=%s AND app_id=%s AND owner_id=%s"""
                + (" FOR UPDATE" if lock else ""),
                (channel_id, claims["app_id"], claims["user"]),
            )
        ).fetchone()
        if not row:
            raise HTTPException(404, "Channel not found")
        return row

    @router.get("/v1/whatsapp/setup")
    async def setup(request: Request):
        pool, claims = await context(request, "channels:read")
        numbers = []
        for phone, raw in connection_configs().items():
            app_id = raw.get("app_id") if isinstance(raw, dict) else None
            if not app_id and isinstance(raw, dict):
                app_id = (raw.get("chakra") or {}).get("app_id") or (raw.get("meta") or {}).get("app_id")
            if app_id and str(app_id) == str(claims["app_id"]):
                try:
                    connection(phone, claims["app_id"])
                    numbers.append(phone)
                except HTTPException:
                    continue
        async with pool.connection() as conn:
            managed = await (await conn.execute("SELECT phone_id FROM meta_connections WHERE app_id=%s AND owner_id=%s AND state='CONNECTED' AND checked_at>now()-interval '15 minutes' AND (token_expires_at IS NULL OR token_expires_at>now())", (claims['app_id'],claims['user']))).fetchall()
            reserved = await (await conn.execute('SELECT phone_id FROM meta_connections UNION SELECT phone_id FROM whatsapp_channels WHERE app_id<>%s OR owner_id<>%s', (claims['app_id'], claims['user']))).fetchall()
            numbers = [phone for phone in numbers if phone not in {row['phone_id'] for row in reserved}]
            chakra = await (await conn.execute("SELECT phone_id FROM chakra_customer_connections WHERE app_id=%s AND owner_id=%s AND state='CONNECTED'", (claims['app_id'],claims['user']))).fetchall()
            managed_numbers = [row['phone_id'] for row in managed + chakra]
            numbers = list(dict.fromkeys(numbers + managed_numbers))
            health = await (
                await conn.execute(
                    "SELECT * FROM whatsapp_worker_health WHERE id='worker' AND last_seen>now()-interval '90 seconds'"
                )
            ).fetchone()
        public = os.environ.get("AI_PLATFORM_PUBLIC_URL", "").rstrip("/")
        if urlsplit(public).scheme != "https" or not urlsplit(public).hostname:
            public = ""
        verify_token = os.environ.get("AI_META_VERIFY_TOKEN", "")
        return {
            "app_id": claims["app_id"],
            "phone_ids": numbers,
            "managed_phone_ids": managed_numbers,
            "public_url": public,
            "verify_token": verify_token,
            "worker_online": bool(health),
            "model_configured": bool(health and health["model_configured"]),
        }

    @router.get('/v1/whatsapp/usage')
    async def usage(request: Request):
        pool, claims = await context(request, 'channels:read')
        async with pool.connection() as conn:
            policy = await (await conn.execute('SELECT expires_at,whatsapp_turns,whatsapp_sends,voice_calls FROM channel_trial_policies WHERE app_id=%s', (claims['app_id'],))).fetchone()
            rows = await (await conn.execute("SELECT resource,units FROM channel_trial_usage WHERE app_id=%s AND day=(now() AT TIME ZONE 'UTC')::date", (claims['app_id'],))).fetchall()
        return {'trial_policy': policy, 'usage_today': rows, 'unit': 'operations', 'monetary_budget': False}

    @router.post("/v1/whatsapp/channels", status_code=201)
    async def create(body: Channel, request: Request):
        pool, claims = await context(request, "channels:write")
        from .meta_worker import managed_config
        await managed_config(pool, body.phone_id, claims["app_id"], claims['user'])
        async with pool.connection() as conn, conn.transaction():
            for document in body.documents:
                row = await (
                    await conn.execute(
                        "SELECT id FROM knowledge_documents WHERE id=%s AND app_id=%s AND visibility='app'",
                        (document, claims["app_id"]),
                    )
                ).fetchone()
                if not row:
                    raise HTTPException(422, "Select app-shared customer-facing documents")
            row = await (
                await conn.execute(
                    """INSERT INTO whatsapp_channels(id,app_id,owner_id,phone_id,name,documents,execution_mode)
                VALUES(%s,%s,%s,%s,%s,%s,%s) ON CONFLICT(phone_id) DO NOTHING RETURNING *""",
                    (uuid4(), claims["app_id"], claims["user"], body.phone_id, body.name, body.documents, body.execution_mode),
                )
            ).fetchone()
            if not row:
                raise HTTPException(409, "Number already connected")
            await audit(conn, row["id"], None, "created:disabled", claims["principal"])
            return row

    @router.put("/v1/whatsapp/channels/{channel_id}")
    async def edit_agent(channel_id: UUID, body: AgentDetails, request: Request):
        pool, claims = await context(request, "channels:write")
        async with pool.connection() as conn, conn.transaction():
            row = await owned(conn, channel_id, claims, True)
            if row["enabled"]:
                raise HTTPException(409, "Pause automatic replies before editing your agent")
            for document in body.documents:
                found = await (await conn.execute(
                    "SELECT id FROM knowledge_documents WHERE id=%s AND app_id=%s AND visibility='app'",
                    (document, claims["app_id"]))).fetchone()
                if not found:
                    raise HTTPException(422, "Select customer-facing documents from your application")
            await conn.execute("UPDATE whatsapp_channels SET name=%s,documents=%s WHERE id=%s",
                               (body.name, body.documents, channel_id))
            await audit(conn, channel_id, None, "agent:updated", claims["principal"])
        return {"saved": True}

    @router.put('/v1/whatsapp/channels/{channel_id}/sahayak')
    async def configure_clinic(channel_id: UUID, body: ClinicBridge, request: Request):
        from .meta_crypto import seal, unseal
        from .sahayak_bridge import binding
        from .sahayak_bridge import context as bridge_context
        pool, claims = await context(request, 'channels:write')
        url = urlsplit(body.url)
        allowed = json.loads(os.environ.get('AI_SAHAYAK_ALLOWED_ORIGINS', '[]'))
        if url.scheme+'://'+url.netloc not in allowed or url.path != '/integrations/agent-platform/whatsapp':
            raise HTTPException(422, 'Clinic endpoint must use an operator-approved origin and bridge path')
        async with pool.connection() as conn, conn.transaction():
            row = await owned(conn, channel_id, claims, True)
            if row['execution_mode'] != 'SAHAYAK':
                raise HTTPException(409, 'Select the clinic workflow first')
            cfg = {'app_id':str(row['app_id']), 'clinic_id':str(body.clinic_id), 'url':body.url, 'secret':body.secret}
            try:
                binding(row, cfg)
            except ValueError:
                raise HTTPException(422, 'Invalid clinic bridge configuration') from None
            existing = await (await conn.execute('SELECT config_cipher FROM sahayak_channel_bridges WHERE channel_id=%s', (channel_id,))).fetchone()
            if existing:
                old = json.loads(unseal(existing['config_cipher'], bridge_context(row)))
                if old == cfg:
                    return {'configured':True}
                raise HTTPException(409, 'Existing clinic binding cannot be reassigned through setup')
            if row['enabled']:
                raise HTTPException(409, 'Pause before configuring the clinic bridge')
            await conn.execute('INSERT INTO sahayak_channel_bridges(channel_id,config_cipher) VALUES(%s,%s)', (channel_id,seal(json.dumps(cfg),bridge_context(row))))
            await audit(conn, channel_id, None, 'sahayak:configured', claims['principal'])
        return {'configured':True}

    @router.put('/v1/whatsapp/channels/{channel_id}/workflow')
    async def workflow(channel_id: UUID, body: Workflow, request: Request):
        pool, claims = await context(request, 'channels:write')
        async with pool.connection() as conn, conn.transaction():
            row = await owned(conn, channel_id, claims, True)
            pending = await (await conn.execute("SELECT 1 FROM whatsapp_messages m JOIN whatsapp_conversations c ON c.id=m.conversation_id WHERE c.channel_id=%s AND m.status IN ('PENDING','GENERATING','READY','SENDING','UNKNOWN') LIMIT 1", (channel_id,))).fetchone()
            if row['enabled'] or pending:
                raise HTTPException(409, 'Pause the channel and reconcile pending messages before changing its workflow')
            if body.execution_mode == 'RAG' and not row['documents']:
                raise HTTPException(409, 'RAG requires customer-facing documents')
            await conn.execute('UPDATE whatsapp_channels SET execution_mode=%s WHERE id=%s', (body.execution_mode, channel_id))
            await audit(conn, channel_id, None, 'workflow:'+body.execution_mode, claims['principal'])
        return {'execution_mode': body.execution_mode, 'enabled': False}

    @router.post("/v1/whatsapp/channels/{channel_id}/preview")
    async def preview(channel_id: UUID, body: knowledge.Ask, request: Request):
        pool, claims = await context(request, "channels:write")
        async with pool.connection() as conn:
            row = await owned(conn, channel_id, claims)
        if row.get('execution_mode') == 'SAHAYAK':
            raise HTTPException(409, 'Use the Sahayak clinic simulator for booking previews')
        try:
            async with asyncio.timeout(45):
                result = await knowledge.answer(pool, knowledge.gateway(), row["app_id"], row["id"],
                    body.question, "preview:" + body.idempotency_key, documents=row["documents"])
            return {"result": result, "handoff": not result["claims"] or bool(result["missing"]),
                    "sent_to_whatsapp": False}
        except TaskError as exc:
            raise HTTPException(409, str(exc)) from None
        except Exception:  # noqa: BLE001 -- do not expose provider errors or credentials
            raise HTTPException(503, "Preview unavailable. Check again with the same request key.") from None

    @router.get("/v1/whatsapp/channels")
    async def channels(request: Request, before: UUID | None = None, limit: int = Query(25, ge=1, le=100)):
        pool, claims = await context(request, "channels:read")
        async with pool.connection() as conn:
            return await (
                await conn.execute(
                    """SELECT * FROM whatsapp_channels WHERE app_id=%s AND owner_id=%s
                AND (%s::uuid IS NULL OR id<%s) ORDER BY id DESC LIMIT %s""",
                    (claims["app_id"], claims["user"], before, before, limit),
                )
            ).fetchall()

    @router.patch("/v1/whatsapp/channels/{channel_id}/provider")
    @router.put("/v1/whatsapp/channels/{channel_id}/provider")
    async def update_provider(channel_id: UUID, body: ProviderUpdate, request: Request):
        pool, claims = await context(request, "channels:write")
        async with pool.connection() as conn, conn.transaction():
            row = await owned(conn, channel_id, claims, True)
            if row.get("provider") != body.provider:
                from .meta_worker import managed_config
                try:
                    await managed_config(pool, row["phone_id"], claims["app_id"], claims["user"], provider=body.provider)
                except HTTPException as exc:
                    detail = exc.detail if hasattr(exc, "detail") else "Connection unavailable"
                    raise HTTPException(409, f"Cannot switch provider to {body.provider}: {detail}") from None
                await conn.execute(
                    "UPDATE whatsapp_channels SET provider=%s WHERE id=%s",
                    (body.provider, channel_id),
                )
                await audit(conn, channel_id, None, "channel:provider_updated:" + body.provider, claims["principal"])
        return {"channel_id": channel_id, "provider": body.provider}

    @router.post("/v1/whatsapp/channels/{channel_id}/activation")
    async def activate(channel_id: UUID, body: Activation, request: Request):
        pool, claims = await context(request, "channels:write")
        async with pool.connection() as conn, conn.transaction():
            row = await owned(conn, channel_id, claims, True)
            from .meta_worker import managed_config
            await managed_config(pool, row["phone_id"], claims["app_id"], claims['user'], provider=row.get("provider"))
            if body.enabled:
                clinic_mode = row.get('execution_mode') == 'SAHAYAK'
                if clinic_mode:
                    try:
                        from .sahayak_bridge import probe
                        await probe(row, pool=pool)
                    except Exception:  # noqa: BLE001 -- fail closed without exposing bridge credentials or errors
                        raise HTTPException(409, 'Sahayak clinic bridge must be configured and reachable before activation') from None
                health = await (
                    await conn.execute(
                        "SELECT 1 FROM whatsapp_worker_health WHERE id='worker' AND (model_configured OR %s) AND last_seen>now()-interval '90 seconds'",
                        (clinic_mode,),
                    )
                ).fetchone()
                if not row["webhook_verified_at"] or not health:
                    raise HTTPException(
                        409,
                        "Verify the Meta webhook and start the configured WhatsApp worker before activation",
                    )
            await conn.execute(
                "UPDATE whatsapp_channels SET enabled=%s WHERE id=%s", (body.enabled, channel_id)
            )
            if not body.enabled:
                await conn.execute(
                    """UPDATE whatsapp_messages SET status='CANCELLED' WHERE status IN ('PENDING','GENERATING','READY') AND NOT human_reply
                    AND conversation_id IN (SELECT id FROM whatsapp_conversations WHERE channel_id=%s)""",
                    (channel_id,),
                )
            await audit(conn, channel_id, None, "enabled:" + str(body.enabled), claims["principal"])
        return {"enabled": body.enabled}

    @router.get("/v1/whatsapp/channels/{channel_id}/conversations")
    async def conversations(
        channel_id: UUID, request: Request, before: UUID | None = None, limit: int = Query(25, ge=1, le=100)
    ):
        pool, claims = await context(request, "channels:read")
        async with pool.connection() as conn:
            await owned(conn, channel_id, claims)
            return await (
                await conn.execute(
                    """SELECT * FROM whatsapp_conversations WHERE channel_id=%s
                AND (%s::uuid IS NULL OR id<%s) ORDER BY id DESC LIMIT %s""",
                    (channel_id, before, before, limit),
                )
            ).fetchall()

    @router.get("/v1/whatsapp/channels/{channel_id}/conversations/{conversation_id}")
    async def history(
        channel_id: UUID,
        conversation_id: UUID,
        request: Request,
        before: UUID | None = None,
        limit: int = Query(50, ge=1, le=100),
    ):
        pool, claims = await context(request, "channels:read")
        async with pool.connection() as conn:
            await owned(conn, channel_id, claims)
            return await (
                await conn.execute(
                    """SELECT m.* FROM whatsapp_messages m JOIN whatsapp_conversations c
                ON c.id=m.conversation_id WHERE c.id=%s AND c.channel_id=%s
                AND (%s::uuid IS NULL OR m.id<%s) ORDER BY m.id DESC LIMIT %s""",
                    (conversation_id, channel_id, before, before, limit),
                )
            ).fetchall()

    @router.post("/v1/whatsapp/channels/{channel_id}/conversations/{conversation_id}/mode")
    async def mode(channel_id: UUID, conversation_id: UUID, body: Takeover, request: Request):
        pool, claims = await context(request, "channels:write")
        async with pool.connection() as conn, conn.transaction():
            await owned(conn, channel_id, claims, True)
            row = await (
                await conn.execute(
                    """UPDATE whatsapp_conversations SET mode=%s,updated_at=now()
                WHERE id=%s AND channel_id=%s RETURNING id""",
                    (body.mode, conversation_id, channel_id),
                )
            ).fetchone()
            if not row:
                raise HTTPException(404, "Conversation not found")
            # Never replay old questions when automation resumes.
            await conn.execute(
                "UPDATE whatsapp_messages SET status='CANCELLED' WHERE conversation_id=%s AND status IN ('PENDING','GENERATING','READY')",
                (conversation_id,),
            )
            await audit(conn, channel_id, conversation_id, "mode:" + body.mode, claims["principal"])
        return {"mode": body.mode}

    @router.post("/v1/whatsapp/channels/{channel_id}/messages/{message_id}/reply")
    async def human_reply(channel_id: UUID, message_id: UUID, body: HumanReply, request: Request):
        pool, claims = await context(request, "channels:write")
        async with pool.connection() as conn, conn.transaction():
            channel = await owned(conn, channel_id, claims, True)
            if not channel["webhook_verified_at"]:
                raise HTTPException(409, "Verify the business connection before sending replies")
            row = await (
                await conn.execute(
                    """SELECT m.*,c.mode FROM whatsapp_messages m
                JOIN whatsapp_conversations c ON c.id=m.conversation_id
                WHERE m.id=%s AND c.channel_id=%s FOR UPDATE OF c,m""",
                    (message_id, channel_id),
                )
            ).fetchone()
            if not row:
                raise HTTPException(404, "Message not found")
            if row["human_reply"] and row["reply"] == body.text:
                return {"status": row["status"]}
            if row["mode"] != "HUMAN" or row["status"] not in {"HANDOFF", "CANCELLED"}:
                raise HTTPException(
                    409, "Take over first; uncertain or dispatched replies cannot be replaced"
                )
            if row["received_at"] < datetime.now(UTC) - timedelta(hours=23, minutes=55):
                raise HTTPException(409, "Reply window expired; wait for a new customer message")
            await conn.execute(
                "UPDATE whatsapp_messages SET reply=%s,human_reply=true,status='READY',evidence=NULL WHERE id=%s",
                (body.text, message_id),
            )
            await audit(conn, channel_id, row["conversation_id"], "human:reply-queued", claims["principal"])
        return {"status": "READY"}

    async def webhook_channel(request, channel_id):
        pool = request.app.state.repository.pool
        from .db_scope import connection_identity
        await connection_identity(pool, "channel", channel_id)
        async with pool.connection() as conn:
            row = await (
                await conn.execute("SELECT * FROM whatsapp_channels WHERE id=%s", (channel_id,))
            ).fetchone()
        if not row:
            raise HTTPException(404, "Channel not found")
        from .meta_worker import managed_config
        return pool, row, await managed_config(pool, row["phone_id"], row["app_id"], row["owner_id"], provider=row.get("provider"))

    @router.get("/webhooks/whatsapp/{channel_id}", response_class=PlainTextResponse)
    async def verify(channel_id: UUID, request: Request):
        pool, _, config = await webhook_channel(request, channel_id)
        if config.get('provider') == 'chakra':
            raise HTTPException(405, 'Chakra verifies signed POST events')
        if request.query_params.get("hub.mode") != "subscribe" or not hmac.compare_digest(
            request.query_params.get("hub.verify_token", ""), config["verify_token"]
        ):
            raise HTTPException(403, "Verification failed")
        async with pool.connection() as conn:
            await conn.execute(
                "UPDATE whatsapp_channels SET webhook_verified_at=now() WHERE id=%s", (channel_id,)
            )
        return request.query_params.get("hub.challenge", "")[:200]

    @router.post("/webhooks/whatsapp/{channel_id}")
    async def webhook(channel_id: UUID, request: Request, x_hub_signature_256: str = Header(default="")):
        pool, row, config = await webhook_channel(request, channel_id)
        raw = bytearray()
        async for part in request.stream():
            raw.extend(part)
            if len(raw) > 256000:
                raise HTTPException(413, "Webhook too large")
        if config.get('provider') == 'chakra':
            from .chakra_client import ChakraError, verify_event
            try:
                payload = verify_event(bytes(raw), request.headers.get('X-Chakra-Signature-256', ''),
                                       config['webhook_secret'], phone_id=row['phone_id'],
                                       waba_id=config['waba_id'])
            except ChakraError as exc:
                logging.getLogger(__name__).warning(
                    'Chakra webhook rejected channel=%s reason=%s signature_present=%s',
                    channel_id, exc.code, bool(request.headers.get('X-Chakra-Signature-256')))
                raise HTTPException(403, 'Invalid Chakra webhook') from exc
            try:
                await ingest(pool, row, payload)
            except (ValueError, TypeError, AttributeError):
                raise HTTPException(400, 'Invalid webhook payload') from None
            async with pool.connection() as conn:
                await conn.execute('UPDATE whatsapp_channels SET webhook_verified_at=now() WHERE id=%s',
                                   (channel_id,))
            return {'received': True}
        signature = "sha256=" + hmac.new(config["app_secret"].encode(), raw, hashlib.sha256).hexdigest()
        if not hmac.compare_digest(signature, x_hub_signature_256):
            raise HTTPException(403, "Invalid webhook signature")
        try:
            payload = json.loads(raw)
            if payload.get("object") != "whatsapp_business_account":
                raise ValueError()
            await ingest(pool, row, payload)
        except (ValueError, TypeError, AttributeError):
            raise HTTPException(400, "Invalid webhook payload") from None
        return {"received": True}

    app.include_router(router)
