"""Telegram bot notifier: long polling (no public URL needed), inline Approve / Reject /
Explain buttons, approver allowlist by Telegram user ID."""

from __future__ import annotations

import html
import io
import logging

from telegram import ForceReply, InlineKeyboardButton, InlineKeyboardMarkup, Update
from telegram.constants import ParseMode
from telegram.ext import Application, CallbackQueryHandler, CommandHandler, ContextTypes, MessageHandler, filters

from agent.notify.base import STATE_ICONS, ApprovalHandler, approval_card, tag

log = logging.getLogger("devon.telegram")
REJECT_PROMPT = "Reply to this message with the reason for rejecting incident #"
MAX_MSG = 3800


class TelegramNotifier:
    def __init__(self, token: str, chat_id: str, approvers: list[str], web_url: str = "", name: str = ""):
        # Accept numeric user IDs and @usernames. IDs are safer: usernames can be changed or given up.
        self.chat_id, self.web_url, self.name = chat_id, web_url, name
        # A bot token is "<bot id>:<secret>", so the bot's own user id is known without a network call.
        head = token.split(":", 1)[0]
        self.bot_id = int(head) if head.isdigit() else None
        self.approvers = {str(a).strip().lstrip("@").lower() for a in approvers if str(a).strip()}
        self.app = Application.builder().token(token).build()
        self.handler: ApprovalHandler | None = None

    async def start(self, handler: ApprovalHandler) -> None:
        self.handler = handler
        self.app.add_handler(CallbackQueryHandler(self._on_button))
        self.app.add_handler(CommandHandler(["trust", "notrust", "mode"], self._on_mode))
        self.app.add_handler(CommandHandler(["remember", "forget", "rules"], self._on_memory))
        self.app.add_handler(MessageHandler(filters.REPLY & filters.TEXT, self._on_reply))
        await self.app.initialize()
        await self.app.start()
        await self.app.updater.start_polling(drop_pending_updates=True)
        log.info("telegram bot polling; approvers=%s", sorted(self.approvers) or "ANYONE (set TELEGRAM_APPROVERS)")

    async def stop(self) -> None:
        if self.app.updater.running:
            await self.app.updater.stop()
        await self.app.stop()
        await self.app.shutdown()

    async def _send(self, text: str, **kw) -> None:
        try:
            await self.app.bot.send_message(self.chat_id, text[:4096], parse_mode=ParseMode.HTML,
                                            disable_web_page_preview=True, **kw)
        except Exception as e:  # never let chat problems break the loop
            log.warning("telegram send failed: %s", e)

    async def update(self, inc: dict, text: str) -> None:
        icon = STATE_ICONS.get(inc.get("state", ""), "•")
        await self._send(f"{icon} {html.escape(tag(self.name))}<b>#{inc['id']} {html.escape(inc['workload'])}</b>: {html.escape(text)}")

    async def announce(self, text: str) -> None:
        await self._send(html.escape(text))

    async def request_approval(self, inc: dict) -> None:
        iid = inc["id"]
        kb = InlineKeyboardMarkup([[
            InlineKeyboardButton("✅ Approve", callback_data=f"approve:{iid}"),
            InlineKeyboardButton("❌ Reject", callback_data=f"reject:{iid}"),
            InlineKeyboardButton("💬 Explain", callback_data=f"explain:{iid}"),
        ]])
        card = approval_card(inc, f"{self.web_url}/#incident-{iid}" if self.web_url else "", self.name)
        diff = (inc.get("gate") or {}).get("diff", "")
        if diff and len(card) + len(diff) < MAX_MSG:
            card += f"\n\n<pre>{html.escape(diff)}</pre>"
        elif diff:
            try:
                await self.app.bot.send_document(self.chat_id, io.BytesIO(diff.encode()),
                                                 filename=f"incident-{iid}.diff", caption=f"Diff for incident #{iid}")
            except Exception as e:
                log.warning("telegram document send failed: %s", e)
        await self._send(card, reply_markup=kb)

    def _authorized(self, user) -> bool:
        if not self.approvers:
            return True
        if not user:
            return False
        return str(user.id) in self.approvers or bool(user.username and user.username.lower() in self.approvers)

    async def _on_button(self, update: Update, ctx: ContextTypes.DEFAULT_TYPE) -> None:
        q = update.callback_query
        action, _, iid_s = (q.data or "").partition(":")
        iid = int(iid_s) if iid_s.isdigit() else -1
        who = (q.from_user.username or str(q.from_user.id)) if q.from_user else "unknown"
        if action in ("approve", "reject") and not self._authorized(q.from_user):
            await q.answer("You are not on the approver list.", show_alert=True)
            return
        await q.answer()
        if action == "approve":
            msg = await self.handler.approve(iid, who)
            await q.edit_message_reply_markup(None)
            await self._send(f"{html.escape(tag(self.name))}#{iid}: {html.escape(msg)}")
        elif action == "reject":
            await self.app.bot.send_message(self.chat_id, f"{REJECT_PROMPT}{iid}", reply_markup=ForceReply(selective=True))
        elif action == "explain":
            await self._send(f"💬 {html.escape(tag(self.name))}<b>#{iid}</b>\n{html.escape(await self.handler.explain(iid))}")

    async def _on_mode(self, update: Update, ctx: ContextTypes.DEFAULT_TYPE) -> None:
        """/trust, /notrust (approvers only) and /mode (anyone in the chat)."""
        msg = update.effective_message
        if str(update.effective_chat.id) != str(self.chat_id):
            return  # commands only count in the team chat
        cmd = (msg.text or "").split()[0].lstrip("/").split("@")[0].lower()
        if cmd == "mode":
            current = getattr(self.handler, "mode", "?")
            await self._send(f"Mode: <b>{'Trust' if current == 'trust' else 'NoTrust'}</b>. Switch with /trust or /notrust.")
            return
        if not self._authorized(update.effective_user):
            await msg.reply_text("Only approvers can switch the mode.")
            return
        who = update.effective_user.username or str(update.effective_user.id)
        result = await self.handler.set_mode(cmd, who)
        if result.startswith("already"):
            await self._send(html.escape(result))

    async def _on_memory(self, update: Update, ctx: ContextTypes.DEFAULT_TYPE) -> None:
        """/remember <rule> and /forget <n> (approvers only), /rules (anyone in the chat)."""
        msg = update.effective_message
        if str(update.effective_chat.id) != str(self.chat_id):
            return
        cmd, _, arg = (msg.text or "").partition(" ")
        cmd = cmd.lstrip("/").split("@")[0].lower()
        if cmd == "rules":
            await self._send(html.escape(self.handler.rules_text()))
            return
        if not self._authorized(update.effective_user):
            await msg.reply_text("Only approvers can change Devon's rules.")
            return
        who = update.effective_user.username or str(update.effective_user.id)
        result = await (self.handler.remember(arg, who) if cmd == "remember" else self.handler.forget(arg, who))
        await self._send(html.escape(result))

    async def _on_reply(self, update: Update, ctx: ContextTypes.DEFAULT_TYPE) -> None:
        msg = update.effective_message
        reply_to = msg.reply_to_message
        parent = reply_to.text if reply_to else ""
        if not parent or not parent.startswith(REJECT_PROMPT):
            return
        # Several Devons (one bot each) can share a chat, and incident numbers repeat between them:
        # only a reply to this bot's own prompt is about this Devon's incident.
        if not reply_to.from_user or reply_to.from_user.id != self.bot_id:
            return
        if not self._authorized(update.effective_user):
            return
        iid = int(parent.removeprefix(REJECT_PROMPT).strip() or -1)
        who = update.effective_user.username or str(update.effective_user.id)
        res = await self.handler.reject(iid, who, msg.text)
        await self._send(f"{html.escape(tag(self.name))}#{iid}: {html.escape(res)}")
