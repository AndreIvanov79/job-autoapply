"""Logging in to the Telegram account (userbot): by code or by QR code.

Telegram itself chooses where to send the code: the app (the "Telegram" chat), SMS, a call, the login email;
sometimes it first requires setting up a login email. Here we show where the code went, request another delivery
method on Enter, and offer a QR login when there are problems (scanned with the phone, no code needed).
"""
from __future__ import annotations

import asyncio
import getpass
import html
import subprocess
from datetime import datetime, timezone
from pathlib import Path

from telethon import TelegramClient, errors
from telethon.tl import functions, types

from .i18n import t as tr

A = types.auth
INVALID_CODE = tuple(getattr(errors, n) for n in ("PhoneCodeInvalidError", "CodeInvalidError", "EmailCodeInvalidError")
                     if hasattr(errors, n))

NEXT_TYPE = {
    A.CodeTypeSms: "SMS",
    A.CodeTypeCall: "by a call (the code is read out)",
    A.CodeTypeFlashCall: "by a flash call",
    A.CodeTypeMissedCall: "by a missed call",
    A.CodeTypeFragmentSms: "via Fragment",
}


def describe(sent_type, phone: str) -> str:
    t = sent_type
    if isinstance(t, A.SentCodeTypeApp):
        return tr("The code was sent to the Telegram app, not by SMS. Open Telegram on a phone or computer where "
                  "you are logged in: the chat list has a \"Telegram\" chat with a blue tick and a \"Login code\" "
                  "message.")
    if isinstance(t, A.SentCodeTypeSms):
        return tr("The code was sent by SMS to {phone}.", phone=phone)
    if isinstance(t, (A.SentCodeTypeSmsWord, A.SentCodeTypeSmsPhrase)):
        what = tr("the word") if isinstance(t, A.SentCodeTypeSmsWord) else tr("the phrase")
        start = tr(" (starts with \"{b}\")", b=t.beginning) if t.beginning else ""
        return tr("Telegram sent an SMS to {phone} — type {what} from it{start}.", phone=phone, what=what, start=start)
    if isinstance(t, A.SentCodeTypeCall):
        return tr("{phone} will get a call with the code read out.", phone=phone)
    if isinstance(t, A.SentCodeTypeFlashCall):
        return tr("{phone} will get a flash call — the code is the last digits of the caller's number ({pattern}).", phone=phone, pattern=t.pattern)
    if isinstance(t, A.SentCodeTypeMissedCall):
        return tr("{phone} will get a missed call from {prefix}… — the code is the last {length} digits of that "
                  "number.", phone=phone, prefix=t.prefix, length=t.length)
    if isinstance(t, A.SentCodeTypeEmailCode):
        return tr("The code was sent to {email} (the account has a login email). Check the spam folder too.", email=t.email_pattern)
    if isinstance(t, A.SentCodeTypeFragmentSms):
        return tr("A Fragment number — the code comes to {url}", url=t.url)
    if isinstance(t, A.SentCodeTypeFirebaseSms):
        return tr("Telegram chose a delivery method that works only in the official apps — the code will probably "
                  "not arrive. Press Enter to request another method, or type qr.")
    return tr("The code was sent ({kind}).", kind=type(t).__name__)


def _flood_text(e: errors.FloodWaitError) -> str:
    s = int(getattr(e, "seconds", 0) or 0)
    when = tr("{h} h {m} min", h=s // 3600, m=s % 3600 // 60) if s >= 3600 else tr("{m} min", m=max(1, s // 60))
    return tr("Telegram temporarily limited code logins for this number — wait {when} or log in by QR code.", when=when)


class Login:
    def __init__(self, client: TelegramClient, data_dir: Path, ask=input, ask_secret=getpass.getpass, out=print):
        self.c = client
        self.data_dir = data_dir
        self.ask = ask
        self.ask_secret = ask_secret
        self.out = out

    async def run(self, phone: str = "") -> types.User:
        await self.c.connect()
        if await self.c.is_user_authorized():
            return await self.c.get_me()
        self.out("\n" + tr("Telegram login (once — then the session is kept in data/userbot.session)."))
        self.out("  1 — " + tr("by code (Telegram sends it to the app, by SMS or email)"))
        self.out("  2 — " + tr("by QR code (scan it with the phone, no code needed)"))
        choice = (self.ask(tr("How to log in? [1]: ")) or "1").strip()
        if choice == "2" or choice.lower() == "qr":
            return await self.qr()
        return await self.by_code(phone)

    # ---------- by code ----------
    async def by_code(self, phone: str = "") -> types.User:
        phone = (phone or self.ask(tr("Telegram phone number (like +373...): "))).strip().replace(" ", "")
        try:
            sent = await self.c(functions.auth.SendCodeRequest(phone, self.c.api_id, self.c.api_hash,
                                                               types.CodeSettings()))
        except errors.FloodWaitError as e:
            self.out("⚠ " + _flood_text(e))
            return await self.qr()
        except errors.PhoneNumberInvalidError:
            self.out("⚠ " + tr("Telegram did not accept the number. Type it in full, with the country code: +373XXXXXXXX"))
            return await self.by_code()
        except (errors.ApiIdInvalidError, errors.ApiIdPublishedFloodError) as e:
            raise SystemExit(tr("Telegram rejected TG_API_ID/TG_API_HASH ({kind}). Check them at "
                                "my.telegram.org → API development tools.", kind=type(e).__name__))

        bad = 0
        while True:
            if isinstance(sent, A.SentCodeSuccess):
                return await self.c._on_login(sent.authorization.user)
            if isinstance(sent, A.SentCodePaymentRequired):
                self.out("⚠ " + tr("Telegram wants a payment for an SMS code for this number. Logging in by QR code."))
                return await self.qr()
            if isinstance(sent.type, A.SentCodeTypeSetUpEmailRequired):
                sent = await self.setup_email(phone, sent)
                continue

            self.out("\n→ " + describe(sent.type, phone))
            hint = tr("Enter — the code did not come")
            if sent.next_type:
                hint += tr(", send it {how}", how=tr(NEXT_TYPE.get(type(sent.next_type), "another way")))
                if sent.timeout:
                    hint += tr(" (possible in {s} s)", s=sent.timeout)
            hint += tr("; qr — log in by QR code")
            code = self.ask(tr("Code ({hint}): ", hint=hint)).strip().replace(" ", "").replace("-", "")

            if code.lower() == "qr":
                return await self.qr()
            if not code:
                if not sent.next_type:
                    self.out(tr("Telegram offers no other delivery method. Type qr to log in by QR code."))
                    continue
                try:
                    sent = await self.c(functions.auth.ResendCodeRequest(phone, sent.phone_code_hash))
                except errors.FloodWaitError as e:
                    self.out("⚠ " + _flood_text(e))
                except errors.SendCodeUnavailableError:
                    self.out("⚠ " + tr("Telegram can no longer send the code this way. Type qr."))
                except errors.RPCError as e:
                    self.out("⚠ " + tr("Resending failed ({kind}). Wait a little or type qr.", kind=e.__class__.__name__))
                continue

            if isinstance(sent.type, A.SentCodeTypeEmailCode):
                req = functions.auth.SignInRequest(phone, sent.phone_code_hash,
                                                   email_verification=types.EmailVerificationCode(code))
            else:
                req = functions.auth.SignInRequest(phone, sent.phone_code_hash, phone_code=code)
            try:
                res = await self.c(req)
            except INVALID_CODE:
                bad += 1
                self.out("⚠ " + tr("Wrong code.") + (" " + tr("Type qr to log in by QR code.") if bad >= 2 else ""))
                if bad >= 5:
                    return await self.qr()
                continue
            except errors.PhoneCodeExpiredError:
                self.out("⚠ " + tr("The code expired — sending a new one."))
                return await self.by_code(phone)
            except errors.SessionPasswordNeededError:
                return await self.password()
            except errors.FloodWaitError as e:
                self.out("⚠ " + _flood_text(e))
                return await self.qr()
            if isinstance(res, A.AuthorizationSignUpRequired):
                raise SystemExit(tr("There is no Telegram account for this number. Sign up in the official app and "
                                    "start again."))
            return await self.c._on_login(res.user)

    async def setup_email(self, phone: str, sent):
        self.out("\n" + tr("Telegram wants a login email set up before it lets a third-party client in.\n"
                           "This is a standard Telegram feature: login codes may then come to this email.\n"
                           "If you do not want to set up an email — type qr and log in by QR code."))
        email = self.ask(tr("Telegram login email (or qr): ")).strip()
        if email.lower() == "qr":
            raise _UseQR()
        purpose = types.EmailVerifyPurposeLoginSetup(phone, sent.phone_code_hash)
        await self.c(functions.account.SendVerifyEmailCodeRequest(purpose, email))
        code = self.ask(tr("Code from the email to {email}: ", email=email)).strip()
        res = await self.c(functions.account.VerifyEmailRequest(purpose, types.EmailVerificationCode(code)))
        if isinstance(res, types.account.EmailVerifiedLogin):
            return res.sent_code
        raise SystemExit(tr("The email is verified, but Telegram sent no login code. Start again."))

    async def password(self) -> types.User:
        for _ in range(3):
            pw = self.ask_secret(tr("Telegram two-step verification password (cloud password): "))
            try:
                return await self.c.sign_in(password=pw)
            except errors.PasswordHashInvalidError:
                self.out("⚠ " + tr("Wrong password."))
        raise SystemExit(tr("The password was wrong three times. Start again."))

    # ---------- by QR code ----------
    async def qr(self) -> types.User:
        try:
            import qrcode
        except ImportError:
            raise SystemExit(tr("QR login needs the qrcode package: .venv/bin/pip install qrcode — then start again."))
        self.out("\n" + tr("QR login. On the phone: Telegram → Settings → Devices → \"Link Desktop Device\" → point "
                           "the camera at the QR code.\nThe QR code renews every ~30 seconds. Ctrl+C — cancel."))
        qr_login = await self.c.qr_login()
        page = self.data_dir / "telegram_login_qr.html"
        opened = False
        for _ in range(20):
            self._show_qr(qrcode, qr_login.url, page)
            if not opened:
                opened = self._open(page)
            left = (qr_login.expires - datetime.now(timezone.utc)).total_seconds()
            try:
                user = await qr_login.wait(timeout=max(5.0, left))
                break
            except asyncio.TimeoutError:
                await qr_login.recreate()
            except errors.SessionPasswordNeededError:
                user = await self.password()
                break
        else:
            raise SystemExit(tr("The QR code was not scanned. Start again."))
        try:
            page.write_text("<p>" + tr("Logged in — you can close this window.") + "</p>", encoding="utf-8")
        except Exception:
            pass
        return user

    def _show_qr(self, qrcode, url: str, page: Path):
        q = qrcode.QRCode(border=2)
        q.add_data(url)
        q.make(fit=True)
        try:
            q.print_ascii(invert=True)
        except Exception:
            pass
        try:
            import qrcode.image.svg as svg

            img = q.make_image(image_factory=svg.SvgPathFillImage)
            svg_code = img.to_string(encoding="unicode")
            page.parent.mkdir(parents=True, exist_ok=True)
            page.write_text(
                "<!doctype html><meta charset=utf-8><meta http-equiv=refresh content=5>"
                f"<title>{tr('Telegram login')}</title>"
                "<body style='font-family:sans-serif;text-align:center;background:#fff'>"
                f"<h2>{tr('Scan it in Telegram on your phone')}</h2><p>{tr('Settings → Devices → Link Desktop Device')}</p>"
                f"<div style='width:360px;margin:auto'>{svg_code}</div>"
                f"<p style='color:#888;font-size:12px'>{html.escape(datetime.now().strftime('%H:%M:%S'))} · "
                f"{tr('the code renews itself')}</p></body>", encoding="utf-8")
            self.out(tr("(If the QR in the terminal does not scan — the same one is open in the browser: {page})",
                        page=page))
        except Exception:
            pass

    @staticmethod
    def _open(page: Path) -> bool:
        try:
            subprocess.Popen(["xdg-open", str(page)], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
            return True
        except Exception:
            return False


class _UseQR(Exception):
    pass


async def login_user(client: TelegramClient, phone: str, data_dir: Path, **kw) -> types.User:
    lg = Login(client, data_dir, **kw)
    try:
        return await lg.run(phone)
    except _UseQR:
        return await lg.qr()
