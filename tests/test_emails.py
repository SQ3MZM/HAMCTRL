"""E-mails come in the right language, also through a real MIME message.
Nothing is sent - SMTP is replaced by a fake.

Run: PYTHONIOENCODING=utf-8 python tests/test_emails.py
"""
import _root
import asyncio, re, smtplib, sys
import webapp
box = []
class SMTP:
    def __init__(s, *a, **k): pass
    def __enter__(s): return s
    def __exit__(s, *a): pass
    def ehlo(s): pass
    starttls = login = lambda s, *a: None
    def send_message(s, m): box.append((str(m["Subject"]), m.get_content(), m.as_bytes()))
smtplib.SMTP = SMTP
class A(webapp.App):
    def __init__(self, lang):
        self.cfg = {"lang": lang, "alertEmail": True, "smtp": {"host": "x", "user": "u", "password": webapp.encrypt_secret("p")}}
        self.users = [{"id": "1", "role": "admin", "username": "adm", "email": "a@example.com"}]
        self._tfa_email_codes, self._alert_last = {}, {}
        self._audit = type("L", (), {"add": lambda s, *a: None})()
bad = 0
def ok(name, cond):
    global bad
    print(("OK    " if cond else "FAIL  ") + name); bad += not cond
PL = re.compile(r"[ąćęłńóśźżĄĆĘŁŃÓŚŹŻ]|\b(hasla|haslo|konta|kod|jest)\b")
async def main():
    for lang in ("pl", "en"):
        for app in (A("pl"), A("en")):          # the user's choice wins over the server's language
            l = app._lang({"lang": lang})
            for f in (app._send_reset_email("b@example.com", "user1", "TOK.EN", "https://x.example", l),
                      app._send_2fa_email_code(app.users[0], l), app._send_2fa_email_code(app.users[0], l, enable=True)):
                box.clear(); assert (await f)[0]
                ok(f"{lang}: {box[0][0]}", bool(PL.search(box[0][0] + box[0][1])) == (lang == "pl"))
                if "x.example" in box[0][1]:
                    ok(f"{lang}: link intact", f"  https://x.example/reset.html?token=TOK.EN&lang={lang}\n" in box[0][1])
        app = A(lang); box.clear()
        await app._admin_alert("radio", "Utracono połączenie z radiem", "Connection to the radio lost")
        ok(f"alert in the server's language: {box[0][0]}", ("Utracono" in box[0][1]) == (lang == "pl") and ("Station:" in box[0][1]) == (lang == "en"))
    ok("no / odd language: the server's one", A("en")._lang({}) == "en" and A("pl")._lang({"lang": "xx"}) == "pl" and A("en")._lang(None) == "en")
asyncio.run(main())
print("ALL OK" if not bad else f"FAILED: {bad}"); sys.exit(bool(bad))
