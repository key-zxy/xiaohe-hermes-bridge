"""Canonical WebApp transport for an explicitly provisioned public-only Xiaohe session.

The connection factory MUST be backed by a trusted issuer with server-side profile,
principal and tool restrictions. This module deliberately never discovers/starts a
gateway, mints a host/owner ticket, creates sessions, or falls back to the owner.
It exposes only resume, submit, receipt and targeted cancel.
"""
import asyncio
from dataclasses import dataclass, field
import contextlib
import re
import time
import uuid

PROFILE = "xiaohe-speaker"
AUTHORITY = "speaker-session-only"
# Exact names for the proposed dedicated MCP registration. Private reads remain in
# the existing offline-read/piper route. An empty native toolset is also safe.
PUBLIC_TOOLS = frozenset({
    "xiaohe_public_clock", "xiaohe_public_weather", "xiaohe_get_connection",
    "xiaohe_web_search", "xiaohe_get_status", "xiaohe_get_settings",
    "xiaohe_list_weather_cities",
})
PUBLIC_TOOLS |= frozenset(("mcp__speaker__" + x) for x in ("xiaohe_public_clock", "xiaohe_public_weather", "xiaohe_get_connection", "xiaohe_get_status", "xiaohe_get_settings", "xiaohe_list_weather_cities", "xiaohe_end_conversation", "xiaohe_set_media_volume", "xiaohe_set_brightness", "xiaohe_web_search", "xiaohe_read_tasks", "xiaohe_read_history", "xiaohe_recall_memory"))
# Generic voice profile exposes only this separate, no-argument current-session action.
PUBLIC_TOOLS |= frozenset({"mcp__speaker__end_conversation"})
RPC_METHODS = frozenset({"session.resume", "prompt.submit", "prompt.receipt", "prompt.cancel"})
BUSY = "小赫正在处理上一轮，请等一下。"
FAIL = "暂时无法确认这轮对话的结果，没有重复执行。"
BLOCKED = "这件事需要你在自己的聊天里确认。"
FINISHED = "这轮已经结束。"
PENDING = "这轮还没有返回结果，处理没有被取消。"
_UNCERTAIN = frozenset({"pending","unknown","unbound","cancel_requested","cancel_unconfirmed"})
_ID = re.compile(r"^[A-Za-z0-9_:-]{1,120}$")

class SpeakerScopeError(ValueError):
    pass

class SpeakerRpcRefusal(ValueError):
    def __init__(self,method):
        self.method=method
        super().__init__("Speaker request explicitly refused")

@dataclass(frozen=True)
class SpeakerScope:
    """Issuer-authenticated claims from the trusted connection factory, not user input."""
    profile: str
    session_id: str
    principal: str
    authority: str
    tools: frozenset
    owner_session: bool

    def validate(self):
        if (self.profile != PROFILE or self.authority != AUTHORITY or
            self.owner_session is not False or
            not isinstance(self.session_id,str) or not _ID.fullmatch(self.session_id) or
            not isinstance(self.principal,str) or not _ID.fullmatch(self.principal) or
            not self.principal.startswith("xiaohe-speaker:") or
            type(self.tools) is not frozenset or not self.tools<=PUBLIC_TOOLS):
            raise SpeakerScopeError("An independently authorized, public-only speaker scope is required")

@dataclass(frozen=True)
class BoundGateway:
    client: object
    scope: SpeakerScope

@dataclass(frozen=True)
class GatewayDecision:
    text: str = ""
    end: bool = False
    private: bool = False
    outcome: str = "ok"

@dataclass(frozen=True)
class CancelStatus:
    accepted: bool = False  # acknowledgement, NOT confirmation of stop
    terminal: bool = False
    outcome: str | None = None
    @property
    def stopped(self):
        return self.terminal and self.outcome in ("cancelled","interrupted")
    def __bool__(self):
        return self.accepted

@dataclass
class _Run:
    key: str
    admission: str | None = None
    submit_attempts: int = 0
    cancelled: bool = False
    cancel_done: bool = False
    cancellation: CancelStatus = field(default_factory=CancelStatus)
    cancel_lock: asyncio.Lock = field(default_factory=asyncio.Lock)
    phase: str | None = None
    began: float = field(default_factory=time.monotonic)
    soft_notified: bool = False

def _decision(content, outcome):
    if outcome in ("cancelled","interrupted","withdrawn"):
        return GatewayDecision(outcome="cancelled")
    if outcome in ("failed","error","unknown", "uncertain"):
        return GatewayDecision(FAIL,outcome="failed")
    if not isinstance(content,str) or not content.strip():
        return GatewayDecision(FAIL,outcome="failed")
    return GatewayDecision(content.strip()[:1500],outcome="ok")

class SpeakerGateway:
    """Bridge for a dedicated public Xiaohe session; returns VoiceDecision-compatible fields.

    Provide a factory returning an async context manager that yields BoundGateway
    for the known speaker scope. Authentication and capability proof remain on
    the server/issuer, not a caller-supplied token or a URL in this module.
    """

    def __init__(self, authorized_scope, connect, *, wall_s=900, rpc_s=5, reconnects=2, receipt_s=7, soft_wait_s=24):
        authorized_scope.validate()
        self.scope=authorized_scope
        self.connect=connect
        self.wall_s=min(3600.,max(.1,float(wall_s)))
        self.rpc_s=min(8.,max(.05,float(rpc_s)))
        self.reconnects=min(3,max(0,int(reconnects)))
        self.receipt_s=min(45.,max(.08,float(receipt_s)))
        self.soft_wait_s=min(300.,max(.08,float(soft_wait_s)))
        self._active=None
        self._watching=False
        self._last_cancel=CancelStatus()

    @contextlib.asynccontextmanager
    async def _dial(self):
        async with self.connect() as bound:
            if type(bound) is not BoundGateway or bound.scope!=self.scope:
                raise SpeakerScopeError("Authenticated speaker binding changed on connect")
            bound.scope.validate()
            yield bound.client

    async def _rpc(self,client,method,**args):
        if method not in RPC_METHODS or "session_id" in args:
            raise SpeakerScopeError("Only the four bound speaker RPCs are permitted")
        from hermes_cli.gateway_client import GatewayRPCError
        try:
            async with asyncio.timeout(self.rpc_s):
                response=await client.rpc(method,_timeout=self.rpc_s,session_id=self.scope.session_id,**args)
        except GatewayRPCError as exc:
            if getattr(exc,"reason",None) in ("invalid_params","permission_denied","method_not_found","not_found"):
                raise SpeakerRpcRefusal(method) from None
            raise
        if not isinstance(response,dict):
            raise ValueError("Invalid speaker session response")
        if response.get("session_id", self.scope.session_id)!=self.scope.session_id:
            raise SpeakerScopeError("Unexpected response session")
        return response

    async def _resume(self,client):
        snap=await self._rpc(client,"session.resume",omit_messages=True)
        if (snap.get("session_id")!=self.scope.session_id or
                snap.get("messages_omitted") is not True or snap.get("messages")):
            raise SpeakerScopeError("Resume did not prove the requested session and omitted transcript")
        return snap

    async def _phase(self,run,name,callback):
        if run.phase==name or run.cancelled:
            return
        run.phase=name
        if callback is not None:
            await callback(name)

    def _confirm_cancel(self,run,receipt):
        if receipt.get("admission_id")!=run.admission:
            raise SpeakerScopeError("Cancellation changed admission")
        outcome=receipt.get("outcome")
        if outcome not in ("cancelled","interrupted","completed","failed","unknown"):
            outcome=None
        terminal=receipt.get("status")=="terminal"
        run.cancel_done=terminal
        run.cancellation=CancelStatus(True,terminal,outcome)
        self._last_cancel=run.cancellation
        return run.cancellation

    async def _cancel(self,run,client=None):
        run.cancelled=True
        if run.admission is None:
            # No known admission: do not resubmit a cancelled turn merely to get
            # an identity, and never interrupt the session or someone else's turn.
            return run.cancellation
        async with run.cancel_lock:
            if run.cancellation.accepted:
                return run.cancellation
            try:
                if client is not None:
                    reply=await self._rpc(client,"prompt.cancel",admission_id=run.admission)
                else:
                    async with asyncio.timeout(self.rpc_s+1):
                        async with self._dial() as peer:
                            await self._resume(peer)
                            reply=await self._rpc(peer,"prompt.cancel",admission_id=run.admission)
                return self._confirm_cancel(run,reply)
            except Exception:
                return run.cancellation

    async def cancel_current(self):
        """Request explicit stop; truthy only acknowledges, not terminal stop."""
        run=self._active
        if run is None:
            return CancelStatus()
        result=await self._cancel(run)
        if result.terminal and not self._watching and self._active is run:
            self._active=None
        return result

    async def wait_cancelled(self,*,timeout=8):
        """Poll this exact admission to distinguish acknowledgement from stopped."""
        run=self._active
        if run is None:
            return self._last_cancel
        if not run.cancelled or run.admission is None or not run.cancellation.accepted:
            return run.cancellation
        try:
            async with asyncio.timeout(min(30.,max(.1,float(timeout)))):
                async with self._dial() as peer:
                    await self._resume(peer)
                    while not run.cancel_done:
                        state=await self._rpc(peer,"prompt.receipt",admission_id=run.admission,include_result=False)
                        self._confirm_cancel(run,state)
                        if not run.cancel_done:
                            await asyncio.sleep(.12)
        except (ValueError,OSError,TimeoutError):
            pass
        if run.cancel_done and not self._watching and self._active is run:
            self._active=None
        return run.cancellation

    def _detached(self,run):
        # Watcher disconnect/timeout is not a message cancellation. Keep an
        # accepted ID for receipt recovery without resubmitting the utterance.
        if run.cancelled:
            if run.cancellation.stopped:
                return GatewayDecision(outcome="cancelled")
            if run.cancellation.terminal:
                return GatewayDecision(outcome="settled")
            return GatewayDecision(outcome="cancel_requested" if run.cancellation.accepted else "cancel_unconfirmed")
        return GatewayDecision(PENDING,outcome="pending") if run.admission else GatewayDecision(FAIL,outcome="unknown")

    async def _receipt(self,client,run):
        reply=await self._rpc(client,"prompt.receipt",admission_id=run.admission,include_result=True)
        if reply.get("admission_id")!=run.admission:
            raise SpeakerScopeError("Receipt changed admission")
        if reply.get("status")=="terminal":
            val=reply.get("result")
            return _decision(val.get("final_response") if isinstance(val,dict) else None,reply.get("outcome"))
        if reply.get("status")=="unknown":
            return GatewayDecision(FAIL,outcome="unknown")
        return None

    async def _watch(self,client,run,user,still_current,callback):
        await self._resume(client)
        if run.cancelled or not still_current():
            return self._detached(run)
        if run.admission is None:
            # Retransmit at most once, under the exact same server idempotency key.
            # A transport drop is not an excuse to mint a fresh key for this run.
            if user is None or run.submit_attempts>=2:
                return GatewayDecision(FAIL,outcome="unknown")
            run.submit_attempts+=1
            reply=await self._rpc(client,"prompt.submit",submission_id=run.key,text=user)
            if reply.get("voice_stopped") is True:
                return GatewayDecision(FINISHED,end=True)
            aid=reply.get("admission_id")
            if not isinstance(aid,str) or not _ID.fullmatch(aid):
                return GatewayDecision(FAIL,outcome="unknown")
            run.admission=aid
        if run.cancelled:
            await self._cancel(run,client)
            return self._detached(run)
        if not still_current():
            return self._detached(run)
        done=await self._receipt(client,run)
        if done is not None:
            return done
        next_receipt=time.monotonic()+self.receipt_s
        while not run.cancelled and still_current():
            now=time.monotonic()
            if now>=next_receipt:
                done=await self._receipt(client,run)
                if done is not None:
                    return done
                next_receipt=time.monotonic()+self.receipt_s
            if not run.soft_notified and now-run.began>=self.soft_wait_s and run.phase!="tool":
                run.soft_notified=True
                await self._phase(run,"waiting",callback)
            try:
                event=await asyncio.wait_for(client.events.get(),timeout=min(.5,self.receipt_s,self.soft_wait_s))
            except TimeoutError:
                continue
            if isinstance(event,Exception):
                raise ConnectionError("Speaker event stream disconnected")
            p=event.get("params",{}) if isinstance(event,dict) else {}
            if not isinstance(p,dict) or p.get("session_id")!=self.scope.session_id:
                continue
            body=p.get("payload",{})
            if not isinstance(body,dict):
                body={}
            kind=p.get("type")
            if kind=="session.replay_gap":
                # In-place canonical re-attach and terminal receipt recovery,
                # never draft a second utterance from the incomplete stream.
                await self._resume(client)
                done=await self._receipt(client,run)
                if done is not None:
                    return done
                continue
            if (p.get("admission_id") or body.get("admission_id"))!=run.admission:
                continue
            if kind=="tool.start":
                tool=body.get("tool_name") or body.get("name")
                if tool not in self.scope.tools:
                    await self._cancel(run,client)
                    return GatewayDecision(BLOCKED,outcome="unsafe_tool")
                await self._phase(run,"tool",callback)
            elif kind=="tool.complete":
                await self._phase(run,"thinking",callback)
            elif kind in ("approval.request","clarify.request"):
                await self._cancel(run,client)
                return GatewayDecision(BLOCKED,outcome="blocked")
            elif kind=="message.complete":
                out=body.get("outcome") or body.get("status")
                return _decision(body.get("text") or body.get("content"),out)
        return self._detached(run)

    async def turn(self,user,bridge=None,*,still_current=lambda:True,on_phase=None):
        # Inputs selected for existing offline/private tools never go to this
        # public adapter. Through the selected device the caller owns that prior routing.
        if type(user) is not str or not user.strip() or not still_current():
            return GatewayDecision(outcome="cancelled" if not still_current() else "empty")
        if self._active is not None:
            return GatewayDecision(BUSY,outcome="busy")
        user=user.strip()[:1500]
        run=self._active=_Run(uuid.uuid4().hex)
        return await self._observe(run,user,still_current,on_phase)

    async def resume_current(self,*,still_current=lambda:True,on_phase=None):
        """Reattach in the same process; never sends prompt.submit after detaching."""
        run=self._active
        if run is None:
            return GatewayDecision(outcome="empty")
        if self._watching:
            return GatewayDecision(BUSY,outcome="busy")
        if run.admission is None:
            # A pre-receipt outage needs server-side lookup by submission id
            # or a human; do not introduce a second run to find out.
            return GatewayDecision(FAIL,outcome="unknown")
        return await self._observe(run,None,still_current,on_phase)

    async def _observe(self,run,user,still_current,on_phase):
        terminal=False
        self._watching=True
        try:
            async with asyncio.timeout(self.wall_s):
                # A fresh observer gets a generic processing state without
                # replaying any output text from the previous connection.
                run.phase=None
                await self._phase(run,"thinking",on_phase)
                for i in range(self.reconnects+1):
                    if run.cancelled or not still_current():
                        terminal=run.cancel_done
                        return self._detached(run)
                    try:
                        async with self._dial() as client:
                            result=await self._watch(client,run,user,still_current,on_phase)
                            terminal=result.outcome not in _UNCERTAIN and (not run.cancelled or run.cancel_done)
                            return result if still_current() and not (run.cancelled and result.outcome=="ok") else GatewayDecision(outcome="detached")
                    except SpeakerScopeError:
                        terminal=run.submit_attempts==0 and run.admission is None
                        return GatewayDecision(BLOCKED,outcome="unbound")
                    except SpeakerRpcRefusal as exc:
                        terminal=run.admission is None and (exc.method=="prompt.submit" or run.submit_attempts==0)
                        return GatewayDecision(BLOCKED,outcome="rejected")
                    except (ConnectionError,OSError,ValueError,TimeoutError):
                        if i==self.reconnects:
                            return self._detached(run)
                        await asyncio.sleep(.1)
            return self._detached(run)
        except TimeoutError:
            # This is a local observation window only. Do not cancel gateway
            # admissions solely because work is slow or the audio link left.
            return self._detached(run)
        finally:
            self._watching=False
            if self._active is run and (terminal or run.cancel_done or run.submit_attempts==0):
                self._active=None
