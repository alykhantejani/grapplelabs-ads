"""Telegram bot for Google Ads and Meta ads: reports on request and every Monday.

Google Ads changes happen only on approval; Meta is read-only.

Only chats in TELEGRAM_ALLOWED_CHAT_IDS get answers. A proposed change is posted with
✅ Approve / ✖️ Reject; only Telegram users in TELEGRAM_APPROVER_IDS can approve, and the change
is applied only then (see changes.py).
"""
from __future__ import annotations

import asyncio
import logging
from datetime import datetime, time

from telegram import BotCommand, InlineKeyboardButton, InlineKeyboardMarkup, Update
from telegram.ext import Application, CallbackQueryHandler, CommandHandler, ContextTypes, MessageHandler, filters
from zoneinfo import ZoneInfo

from . import ads, changes, leads, meta, reports
from .config import Config
from .fmt import b, esc, i

log = logging.getLogger(__name__)
LIMIT = 3800


def chunks(text: str) -> list[str]:
    """Split a long message on blank lines (never inside a <pre> table) to fit Telegram's limit."""
    out, cur = [], ""
    for part in text.split("\n\n"):
        if cur and len(cur) + len(part) + 2 > LIMIT:
            out.append(cur)
            cur = part
        else:
            cur = f"{cur}\n\n{part}" if cur else part
    if cur:
        out.append(cur)
    return [c[:4096] for c in out]


class AdsBot:
    def __init__(self, cfg: Config):
        if not cfg.telegram_token:
            raise SystemExit("TELEGRAM_BOT_TOKEN is not set (see .env.example)")
        self.cfg = cfg
        self.tz = ZoneInfo(cfg.tz)
        self.app = app = Application.builder().token(cfg.telegram_token).post_init(self._commands).build()
        app.add_handler(CommandHandler(["start", "whoami"], self.whoami))
        app.add_handler(CommandHandler("status", self.cmd_status))
        app.add_handler(CommandHandler("week", self.cmd_week))
        app.add_handler(CommandHandler("terms", self.cmd_terms))
        app.add_handler(CommandHandler("tracking", self.cmd_tracking))
        app.add_handler(CommandHandler("ask", self.cmd_ask))
        app.add_handler(CommandHandler("negative", self.cmd_negative))
        app.add_handler(CommandHandler("changes", self.cmd_changes))
        app.add_handler(CommandHandler("leads", self.cmd_leads))
        app.add_handler(CommandHandler("meta", self.cmd_meta))
        app.add_handler(CommandHandler("metaweek", self.cmd_metaweek))
        app.add_handler(CommandHandler("metaask", self.cmd_metaask))
        app.add_handler(MessageHandler(filters.Document.FileExtension("csv"), self.on_csv))
        app.add_handler(CallbackQueryHandler(self.on_button, pattern=r"^ch:"))
        hh, mm = map(int, str(cfg.get("weekly.time", "08:00")).split(":"))
        day = (int(cfg.get("weekly.weekday", 0)) + 1) % 7   # ours: 0 = Monday; the library's: 0 = Sunday
        app.job_queue.run_daily(self.weekly_job, time(hh, mm, tzinfo=self.tz), days=(day,), name="weekly")

    @staticmethod
    async def _commands(app: Application) -> None:
        await app.bot.set_my_commands([
            BotCommand("status", "What's running: campaigns, budgets, targeting, keywords, ads"),
            BotCommand("week", "The weekly review now"),
            BotCommand("terms", "Top search terms by cost: /terms [days]"),
            BotCommand("tracking", "How conversions are tracked, and what to fix"),
            BotCommand("ask", "/ask a question about the ads (Claude reads the account)"),
            BotCommand("negative", "/negative words: propose a negative keyword"),
            BotCommand("changes", "Changes waiting for approval"),
            BotCommand("meta", "Facebook and Instagram ads: what's running and spent"),
            BotCommand("metaweek", "Facebook and Instagram: the last 7 days, with suggestions"),
            BotCommand("metaask", "/metaask a question about the Facebook and Instagram ads"),
            BotCommand("leads", "Send a Gymdesk leads CSV"),
        ])

    def run(self) -> None:
        log.info("ads bot running")
        self.app.run_polling()

    def _allowed(self, update: Update) -> bool:
        return update.effective_chat is not None and update.effective_chat.id in self.cfg.allowed_chat_ids

    def _today(self):
        return datetime.now(self.tz).date()

    async def whoami(self, update: Update, ctx: ContextTypes.DEFAULT_TYPE) -> None:
        await update.message.reply_text(
            f"Chat id {update.effective_chat.id} (TELEGRAM_ALLOWED_CHAT_IDS), your user id "
            f"{update.effective_user.id} (TELEGRAM_APPROVER_IDS, to approve changes).")

    async def _send(self, bot, chat_id: int, text: str) -> None:
        for c in chunks(text):
            await bot.send_message(chat_id, c, parse_mode="HTML", disable_web_page_preview=True)

    async def _run(self, update: Update, fn, *args, wait: str = "", ready=ads.configured) -> None:
        """Run a report off the event loop and post it (and any proposals it made)."""
        if not self._allowed(update):
            return
        if why := ready():
            await update.message.reply_text(why)
            return
        if wait:
            await update.message.reply_text(wait)
        try:
            out = await asyncio.to_thread(fn, *args)
        except Exception as e:
            log.exception("%s failed", getattr(fn, "__name__", fn))
            out = f"⚠️ {esc(e)}"
        text, props = out if isinstance(out, tuple) else (out, [])
        await self._send(ctx_bot(update), update.effective_chat.id, text)
        for p in props:
            await self._post_proposal(ctx_bot(update), update.effective_chat.id, p)

    # ---- commands -----------------------------------------------------------------------
    async def cmd_status(self, update: Update, ctx: ContextTypes.DEFAULT_TYPE) -> None:
        await self._run(update, reports.status_report, self.cfg, self._today(), wait="Reading the account…")

    async def cmd_week(self, update: Update, ctx: ContextTypes.DEFAULT_TYPE) -> None:
        await self._run(update, reports.weekly_review, self.cfg, self._today(), wait="Putting the week together…")

    async def cmd_terms(self, update: Update, ctx: ContextTypes.DEFAULT_TYPE) -> None:
        days = int(ctx.args[0]) if ctx.args and ctx.args[0].isdigit() else 30
        await self._run(update, reports.terms_report, self.cfg, self._today(), max(1, min(days, 90)))

    async def cmd_tracking(self, update: Update, ctx: ContextTypes.DEFAULT_TYPE) -> None:
        await self._run(update, reports.tracking_report, self.cfg, self._today(), wait="Checking conversion tracking…")

    async def cmd_ask(self, update: Update, ctx: ContextTypes.DEFAULT_TYPE) -> None:
        q = " ".join(ctx.args).strip()
        if not q:
            if self._allowed(update):
                await update.message.reply_text("Ask a question after /ask, e.g. /ask which keywords cost most per trial?")
            return
        await self._run(update, reports.answer, self.cfg, q, self._today(), wait="Looking into it…")

    async def cmd_meta(self, update: Update, ctx: ContextTypes.DEFAULT_TYPE) -> None:
        await self._run(update, meta.status_report, self.cfg, self._today(), ready=meta.configured)

    async def cmd_metaweek(self, update: Update, ctx: ContextTypes.DEFAULT_TYPE) -> None:
        await self._run(update, meta.weekly_review, self.cfg, self._today(), wait="Putting the week together…",
                        ready=meta.configured)

    async def cmd_metaask(self, update: Update, ctx: ContextTypes.DEFAULT_TYPE) -> None:
        q = " ".join(ctx.args).strip()
        if not q:
            if self._allowed(update):
                await update.message.reply_text("Ask a question after /metaask, e.g. /metaask which ad is doing best?")
            return
        await self._run(update, meta.answer, self.cfg, q, self._today(), wait="Looking into it…", ready=meta.configured)

    async def cmd_negative(self, update: Update, ctx: ContextTypes.DEFAULT_TYPE) -> None:
        """/negative words [exact|phrase|broad]: propose it for every enabled campaign."""
        args = list(ctx.args)
        match = "PHRASE"
        if args and args[-1].upper() in changes.MATCH:
            match = args.pop().upper()
        text = " ".join(args)
        if not text:
            if self._allowed(update):
                await update.message.reply_text("Usage: /negative free bjj classes [exact|phrase|broad]")
            return

        def make():
            from . import account
            camps = [c for c in account.campaigns(self._today(), self._today(), with_targeting=False)
                     if c.status == "ENABLED"]
            made = [changes.propose(self.cfg, "add_negative", {"campaign_id": c.id, "text": text, "match": match},
                                    "asked for in Telegram") for c in camps]
            return (f"Proposed for {len(made)} campaign(s)." if made else "No running campaigns."), made

        await self._run(update, make)

    async def cmd_changes(self, update: Update, ctx: ContextTypes.DEFAULT_TYPE) -> None:
        if not self._allowed(update):
            return
        waiting = changes.pending()
        if not waiting:
            await update.message.reply_text("Nothing waiting for approval.")
            return
        for n, p in enumerate(sorted(waiting, key=lambda p: p.created)):
            if n:
                await asyncio.sleep(1.1)      # stay under Telegram's ~1 message/second per chat
            await self._post_proposal(ctx.bot, update.effective_chat.id, p)

    async def cmd_leads(self, update: Update, ctx: ContextTypes.DEFAULT_TYPE) -> None:
        if self._allowed(update):
            await update.message.reply_text("Send the Gymdesk leads export as a .csv file in this chat.")

    async def on_csv(self, update: Update, ctx: ContextTypes.DEFAULT_TYPE) -> None:
        if not self._allowed(update):
            return
        f = await update.message.document.get_file()
        try:
            msg = leads.save(bytes(await f.download_as_bytearray()))
        except ValueError as e:
            msg = f"⚠️ {e}"
        await update.message.reply_text(msg)

    # ---- proposals ------------------------------------------------------------------------
    async def _post_proposal(self, bot, chat_id: int, p: changes.Proposal) -> None:
        kb = InlineKeyboardMarkup([[InlineKeyboardButton("✅ Approve", callback_data=f"ch:ok:{p.id}"),
                                    InlineKeyboardButton("✖️ Reject", callback_data=f"ch:no:{p.id}")]])
        why = f"\n{i(p.reason)}" if p.reason else ""
        await bot.send_message(chat_id, f"🛠 {b('Proposed change')}\n{esc(p.label)}{why}", parse_mode="HTML",
                               reply_markup=kb)

    async def on_button(self, update: Update, ctx: ContextTypes.DEFAULT_TYPE) -> None:
        q = update.callback_query
        if not self._allowed(update):
            await q.answer()
            return
        _, act, pid = q.data.split(":", 2)
        user = q.from_user
        who = f"{user.full_name} ({user.id})"
        if user.id not in self.cfg.approver_ids:
            await q.answer("Only approvers can do that (TELEGRAM_APPROVER_IDS).", show_alert=True)
            return
        await q.answer()
        if act == "no":
            p = changes.reject(pid, who)
            await q.edit_message_text(f"✖️ Rejected: {esc(p.label if p else pid)}", parse_mode="HTML")
            return
        if act == "undo":
            src = changes.load(pid)
            inv = changes.undo_of(src) if src else None
            if not inv:
                await q.edit_message_reply_markup(None)
                return
            try:
                p = await asyncio.to_thread(changes.propose, self.cfg, inv[0], inv[1], f"undo of: {src.label}", "undo")
            except (changes.ChangeError, ads.AdsError) as e:
                await ctx.bot.send_message(q.message.chat_id, f"⚠️ Can't undo: {esc(e)}", parse_mode="HTML")
                return
            await q.edit_message_reply_markup(None)
            await self._post_proposal(ctx.bot, q.message.chat_id, p)
            return
        await q.edit_message_text(f"⏳ Applying: {esc(q.message.text_html or '')}", parse_mode="HTML")
        try:
            p = await asyncio.to_thread(changes.apply, self.cfg, pid, who)
        except (changes.ChangeError, ads.AdsError) as e:
            await q.edit_message_text(f"⚠️ {esc(e)}", parse_mode="HTML")
            return
        if p.status == "applied":
            kb = (InlineKeyboardMarkup([[InlineKeyboardButton("↩️ Undo", callback_data=f"ch:undo:{p.id}")]])
                  if changes.undo_of(p) else None)
            await q.edit_message_text(f"✅ Done: {esc(p.label)}\n{i('approved by ' + user.full_name)}",
                                      parse_mode="HTML", reply_markup=kb)
        else:
            await q.edit_message_text(f"⚠️ Not applied ({p.status}): {esc(p.label)}\n{esc(p.result)}",
                                      parse_mode="HTML")

    # ---- scheduled ----------------------------------------------------------------------
    async def weekly_job(self, ctx: ContextTypes.DEFAULT_TYPE) -> None:
        """Google first, then Meta. One failing doesn't stop the other."""
        await self._google_week(ctx)
        await self._meta_week(ctx)

    async def _meta_week(self, ctx: ContextTypes.DEFAULT_TYPE) -> None:
        if meta.configured():
            return
        try:
            text = await asyncio.to_thread(meta.weekly_review, self.cfg, self._today())
        except Exception as e:
            log.exception("Meta weekly review failed")
            text = f"⚠️ Weekly Facebook and Instagram review failed: {esc(e)}"
        for chat in self.cfg.allowed_chat_ids:
            await self._send(ctx.bot, chat, text)

    async def _google_week(self, ctx: ContextTypes.DEFAULT_TYPE) -> None:
        if ads.configured():
            return
        try:
            text, props = await asyncio.to_thread(reports.weekly_review, self.cfg, self._today())
        except Exception as e:
            log.exception("weekly review failed")
            text, props = f"⚠️ Weekly Google Ads review failed: {esc(e)}", []
        for chat in self.cfg.allowed_chat_ids:
            await self._send(ctx.bot, chat, text)
            for p in props:
                await self._post_proposal(ctx.bot, chat, p)


def ctx_bot(update: Update):
    return update.get_bot()
