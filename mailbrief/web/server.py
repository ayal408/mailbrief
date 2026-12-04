"""The local web server (127.0.0.1 only, shown as http://mailbrief.localhost) and all its routes."""
import datetime as dt
import json
import os
import re
import secrets
import threading
import subprocess
import traceback
import ctypes
import socket
from email.message import EmailMessage
from http.server import BaseHTTPRequestHandler
from http.server import ThreadingHTTPServer
from urllib.parse import parse_qs
from urllib.parse import quote
from urllib.parse import unquote
from urllib.parse import urlparse

from mailbrief import config, net
from mailbrief.address import base_url, link, remember
from mailbrief.profile import FORMS, g, has_profile, profile, save_profile
from mailbrief.features import notify
from mailbrief.mail import imap
from mailbrief.mail import smtp
from mailbrief.features.alerts import check_alerts
from mailbrief.features.archive import archive_backfill, archive_old_newsletters, write_archive_index
from mailbrief.features.automations import ACTIONS, COND_FIELDS, COND_OPS, log_run, RECIPES, run_action, SCHEDULE_ACTIONS, schedule_context, test_workflow, TRIGGERS, WEEKDAYS, workflows
from mailbrief.features.brief import import_receipts, run_all
from mailbrief.features import google_apps
from mailbrief.features.calendar import CITIES, pause_for
from mailbrief.features.history import build_history
from mailbrief.features.invites import event_resource, invite_key
from mailbrief.features.maintenance import make_backup, restore_backup
from mailbrief.features.reminders import add_reminder
from mailbrief.features.replies import create_draft_reply, reply_templates, VACATION_DEFAULT
from mailbrief.features.search import download_search_attachments
from mailbrief.features.unsubscribe import unsubscribe
from mailbrief.mail.accounts import finish_oauth, friendly_error
from mailbrief.mail.domains import guess_host
from mailbrief.mail.oauth import PROVIDERS, start_oauth
from mailbrief.storage import encrypt, load_json, save_json
from mailbrief.tray import close_tray, run_tray
from mailbrief import window
from mailbrief.window import open_window
from mailbrief.util import e
from mailbrief.web.automations import automations_page
from mailbrief.web.clients import client_page, clients_page
from mailbrief.web.dashboard import dashboard_page, stats_page
from mailbrief.web.help import health_page, help_page
from mailbrief.web.layout import FONT, STYLE
from mailbrief.web.reading import reading_page
from mailbrief.web.search import search_page
from mailbrief.web.settings import FIELD_NAMES, settings_page
from mailbrief.web.today import today_page
from mailbrief.web.welcome import welcome_page
from mailbrief.web.insights import insights_page
from mailbrief.web.triage import triage_page
from mailbrief.web.compose import compose_page
from mailbrief.web.greetings import greetings_page
from mailbrief.features import greetings, snooze
from mailbrief.features.replies import reply_details, reply_now
from mailbrief.features import lock, migrate, outbox, triage
from mailbrief.features.diag import log_error, problem_report
from mailbrief.features import cleanup, clientcare, cloud_backup, files, quotes, security, sharing, toast_actions, undo
from mailbrief.money import budget
from mailbrief.web.files import files_page
from mailbrief.mail.accounts import DRIVE_SCOPE
from mailbrief.money import books
from mailbrief import view
from mailbrief.money import accountant
from mailbrief.util import money
from mailbrief.features.insights import first_look
from mailbrief.features.daily import daily_account, send_daily
from mailbrief.features import setup
from mailbrief.web.token import TOKEN
from mailbrief.web import inbox
from mailbrief.mail import mailbox, sanitize
from mailbrief.mail.message import decode
from mailbrief.features import live


UNDO_SEND = dt.timedelta(seconds=10)      # "send now" leaves this long to change your mind (↩️) — then it goes out


def send_soon():
    """Right after the undo window: send what's due now, instead of waiting for the next round of the outbox."""
    threading.Timer(UNDO_SEND.total_seconds() + 1, lambda: outbox.send_due()).start()


class Handler(BaseHTTPRequestHandler):
    def log_message(self, *args):
        pass

    def _host_ok(self):
        return self.headers.get('Host', '').lower() in allowed_hosts()

    def _send(self, body, ctype='text/html; charset=utf-8', code=200, frame='DENY'):
        data = body.encode('utf-8') if isinstance(body, str) else body
        self.send_response(code)
        self.send_header('Content-Type', ctype)
        self.send_header('Content-Length', str(len(data)))
        self.send_header('X-Frame-Options', frame)
        self.send_header('X-Content-Type-Options', 'nosniff')
        for header in getattr(self, '_extra', ()):
            self.send_header(*header)
        self.end_headers()
        self.wfile.write(data)

    def _redirect(self, to):
        self.send_response(303)
        self.send_header('Location', to)
        for header in getattr(self, '_extra', ()):
            self.send_header(*header)
        self.end_headers()

    def _unlocked(self):
        """🔒 True when there is no PIN, or it was entered lately (the cookie is renewed on every page)."""
        self._extra = []
        if not lock.enabled():
            return True
        from http.cookies import SimpleCookie
        jar = SimpleCookie()
        try:
            jar.load(self.headers.get('Cookie', ''))
        except Exception:
            return False
        if lock.valid(jar[lock.COOKIE].value if lock.COOKIE in jar else '', TOKEN):
            self._extra = [('Set-Cookie', f'{lock.COOKIE}={lock.ticket(TOKEN)}; Path=/; HttpOnly; SameSite=Strict')]
            return True
        return False

    def do_GET(self):
        try:
            self._get()
        except (BrokenPipeError, ConnectionResetError, ConnectionAbortedError):
            pass
        except Exception:                      # a page that crashed: say so (instead of an empty window) and keep a log
            log_error(f'GET {urlparse(self.path).path}')
            try:
                self._send(f'<!doctype html><html lang="he" dir="rtl"><head><meta charset="utf-8"><title>תקלה</title>{FONT}<style>{STYLE}</style></head>'
                           '<body><main><h1>😕 משהו השתבש בדף הזה</h1><p>התקלה נרשמה ביומן השגיאות. אפשר לחזור <a href="/today">להיום שלי</a>, '
                           'ואם זה חוזר — ב<a href="/help#report">מדריך</a> יש כפתור ״📋 דוח תקלה״ שמכין קובץ לשליחה.</p></main></body></html>', code=500)
            except Exception:
                pass

    def _get(self):
        if self.path == '/_whoami':                               # start-up check: is it really this MailBrief on the port?
            return self._send(INSTANCE, 'text/plain')             # (just a random number, so before the host check)
        if not self._host_ok():
            return self._send('forbidden', code=403)
        url = urlparse(self.path)
        nice = urlparse(base_url()).netloc
        if url.path == '/_show':                                  # a second start of MailBrief: show this window
            page = parse_qs(url.query).get('page', [''])[0]
            threading.Thread(target=open_window, args=(link(page if re.fullmatch(r'[\w/?=&.-]*', page) else ''),), daemon=True).start()
            return self._send('ok', 'text/plain')
        if url.path != '/oauth/callback' and self.headers.get('Host', '').lower() != nice:
            return self._redirect(base_url() + self.path)        # old 127.0.0.1:8765 links -> the nice address
        if url.path not in ('/oauth/callback', '/toast_act') and not self._unlocked():
            from mailbrief.web.lockpage import lock_page
            return self._send(lock_page(self.path if url.path != '/' or url.query else '/today'))
        if url.path == '/inbox' or url.path.startswith('/inbox_'):
            return self._inbox_get(url)
        if url.path == '/welcome':
            return self._send(welcome_page())
        if not has_profile() and url.path in ('/', '/today', '/dashboard', '/stats', '/automations', '/clients', '/reading', '/search', '/help', '/insights', '/triage', '/compose', '/greetings'):
            return self._redirect('/welcome')                     # first run: name and form of address first
        if url.path == '/':
            q = parse_qs(url.query)
            month = q.get('month', [''])[0]
            return self._send(settings_page(q.get('msg', [''])[0], q.get('s', ['boxes'])[0],
                                            month if re.fullmatch(r'\d{4}-\d{2}', month) else ''))
        if url.path == '/oauth/callback':
            try:
                msg = finish_oauth(parse_qs(url.query))
            except Exception as exc:
                msg = net.netfree_block(exc) or f'שגיאה: {exc}'
            first = (msg.startswith('✓') and len(load_json(config.ACCOUNTS_FILE, [])) == 1
                     and not os.path.exists(config.INSIGHTS_FILE))
            target = link(('insights?run=1&msg=' if first else '?msg=') + quote(msg))   # first mailbox: show its 30 days
            if window.in_app():
                threading.Thread(target=window.show, args=(target,), daemon=True).start()
                return self._send(f'<!doctype html><html lang="he" dir="rtl"><head><meta charset="utf-8">{FONT}<style>{STYLE}</style></head>'
                                  f'<body><main style="text-align:center;margin-top:60px"><div style="font-size:60px">📬</div>'
                                  f'<h1>{e(msg)}</h1><p class="muted">אפשר לסגור את הלשונית הזו ולחזור לחלון של MailBrief.</p>'
                                  '<script>setTimeout(function(){ window.close(); }, 2500);</script></main></body></html>')
            return self._redirect(target)
        if url.path == '/triage':
            return self._send(triage_page())
        if url.path == '/greetings':
            return self._send(greetings_page(parse_qs(url.query).get('msg', [''])[0]))
        if url.path == '/compose':
            return self._send(compose_page(parse_qs(url.query).get('msg', [''])[0]))
        if url.path == '/insights':
            q = parse_qs(url.query)
            return self._send(insights_page(q.get('msg', [''])[0], run=q.get('run', [''])[0] == '1'))
        if url.path.startswith('/reports/'):
            name = os.path.basename(unquote(url.path[9:]))
            path = os.path.join(config.REPORTS, name)
            if name.endswith('.html') and os.path.isfile(path):
                with open(path, 'rb') as f:
                    return self._send(f.read())
        if url.path == '/dashboard':
            return self._send(dashboard_page())
        if url.path == '/reminders':
            from mailbrief.web.reminders import reminders_page
            number = parse_qs(url.query).get('p', ['0'])[0]
            return self._send(reminders_page(int(number) if number.isdigit() else 0))
        if url.path == '/today_widgets.json':
            return self._json(today_page(widgets=True))
        if url.path == '/sent-tracking':
            from mailbrief.web.sent_tracking import tracking_page
            q = parse_qs(url.query)
            address = q.get('a', [view.current_account()])[0]
            if address == '*':
                address = ''
            elif address and address.lower() not in {a.lower() for a in view.emails()}:
                return self._send('תיבת הדואר לא נמצאה', code=400)
            return self._send(tracking_page(address, q.get('status', ['all'])[0], q.get('q', [''])[0][:200]))
        if url.path == '/today':
            q = parse_qs(url.query)
            return self._send(today_page(q.get('msg', [''])[0], show_all=q.get('all', [''])[0] == '1',
                                         print_now=q.get('print', [''])[0] == '1'))
        if url.path == '/stats':
            return self._send(stats_page())
        if url.path == '/notices':               # the licenses of what is inside MailBrief.exe
            try:
                with open(config.NOTICES_FILE, encoding='utf-8') as f:
                    return self._send(f.read(), 'text/plain; charset=utf-8')
            except OSError:
                return self._send('THIRD-PARTY-NOTICES.txt is missing', 'text/plain', code=404)
        if url.path == '/settings_index.json':
            import json
            from mailbrief.web.settings_search import index
            return self._send(json.dumps(index(), ensure_ascii=False), 'application/json; charset=utf-8')
        if url.path == '/quote':
            from mailbrief.web.quote import quote_page
            q = parse_qs(url.query)
            return self._send(quote_page(q.get('msg', [''])[0], q.get('to', [''])[0], q.get('name', [''])[0]))
        if url.path == '/free_slots':
            import json
            from mailbrief.features.slots import suggest
            text, error = suggest()
            return self._send(json.dumps({'text': text, 'error': error}, ensure_ascii=False), 'application/json; charset=utf-8')
        if url.path == '/merge':
            from mailbrief.web.merge import merge_page
            return self._send(merge_page(parse_qs(url.query).get('msg', [''])[0]))
        if url.path == '/year_report':
            from mailbrief.web.year_report import year_report_page
            return self._send(year_report_page(parse_qs(url.query).get('year', [''])[0]))
        if url.path == '/client_stats':
            from mailbrief.web.clients import client_stats_page
            return self._send(client_stats_page())
        if url.path == '/calendar':
            from mailbrief.web.hebcalendar import calendar_page
            return self._send(calendar_page())
        if url.path == '/calendar.json':
            from mailbrief.web.hebcalendar import calendar_json
            q = {k: v[0] for k, v in parse_qs(url.query).items()}
            return self._send(calendar_json(q), 'application/json; charset=utf-8')
        if url.path == '/contacts':
            from mailbrief.web.contacts import contacts_page
            return self._send(contacts_page(parse_qs(url.query).get('msg', [''])[0]))
        if url.path == '/month_report':
            from mailbrief.web.month_report import month_report_page
            return self._send(month_report_page(parse_qs(url.query).get('month', [''])[0]))
        if url.path == '/preview':
            from mailbrief.web.files import preview_page
            q = parse_qs(url.query)
            n = q.get('n', ['0'])[0]
            return self._send(preview_page(q.get('k', [''])[0], int(n) if n.isdigit() else 0))
        if url.path.startswith('/preview_file/'):       # a PDF or picture from an email, shown inside the preview page only
            from mailbrief.features.files import PREVIEW_TYPES, preview_dir
            match = re.fullmatch(r'/preview_file/([0-9a-f]{16})/(\d{1,3})\.([a-z]{3,4})', url.path)
            path = os.path.join(preview_dir(), match[1], f'{match[2]}.{match[3]}') if match and match[3] in PREVIEW_TYPES else ''
            if path and os.path.isfile(path):
                with open(path, 'rb') as f:
                    return self._send(f.read(), PREVIEW_TYPES[match[3]], frame='SAMEORIGIN')
            return self._send('not found', code=404)
        if url.path.startswith('/avatar/'):          # a mailbox's profile picture, kept on the computer
            name = url.path.rsplit('/', 1)[-1]
            path = os.path.join(config.DATA, 'avatars', name)
            if re.fullmatch(r'[0-9a-f]{16}\.jpg', name) and os.path.isfile(path):
                with open(path, 'rb') as f:
                    return self._send(f.read(), 'image/jpeg')
            return self._send('not found', code=404)
        if url.path == '/toast_act':                 # a button on a Windows notification (signed; see toast_actions)
            q = parse_qs(url.query)
            try:
                when = toast_actions.act(q.get('id', [''])[0], q.get('do', [''])[0], q.get('sig', [''])[0])
                text = when if isinstance(when, str) else f'⏰ תזכורת נקבעה ל-{when:%d/%m %H:%M}'
            except ValueError as exc:
                text = f'⚠️ {exc}'
            return self._send(f'<!doctype html><html lang="he" dir="rtl"><head><meta charset="utf-8"><title>MailBrief</title>{FONT}'
                              f'<style>{STYLE}</style></head><body><main style="text-align:center"><h1>{e(text)}</h1>'
                              '<p class="muted">אפשר לסגור את הלשונית.</p><script>setTimeout(function(){window.close()},1800)</script></main></body></html>')
        if url.path == '/client_summary':            # a monthly summary for a client, ready to edit and send
            from mailbrief.web.clients import client_summary
            return self._send(compose_page('', *client_summary(parse_qs(url.query).get('key', [''])[0])))
        if url.path == '/about':
            from mailbrief.web.about import about_page
            return self._send(about_page(parse_qs(url.query).get('msg', [''])[0]))
        if url.path == '/files':
            return self._send(files_page(parse_qs(url.query).get('msg', [''])[0]))
        if url.path == '/snippets.json':             # the text shortcuts, for the page script
            return self._send(json.dumps(load_json(config.SETTINGS_FILE, {}).get('snippets') or [], ensure_ascii=False),
                              'application/json; charset=utf-8')
        if url.path == '/help':
            return self._send(help_page(parse_qs(url.query).get('msg', [''])[0]))
        if url.path == '/clients':
            return self._send(clients_page())
        if url.path == '/client':
            q = parse_qs(url.query)
            return self._send(client_page(q.get('key', [''])[0], q.get('msg', [''])[0]))
        if url.path == '/reading':
            return self._send(reading_page(parse_qs(url.query).get('msg', [''])[0]))
        if url.path == '/automations':
            return self._send(automations_page(parse_qs(url.query).get('msg', [''])[0]))
        if url.path == '/search':
            from mailbrief.web.search import build_query
            return self._send(search_page(build_query(parse_qs(url.query))))
        if url.path == '/unsub':                # link from a report: confirm first, never act on GET
            key = parse_qs(url.query).get('id', [''])[0]
            entry = load_json(config.UNSUBS_FILE, {}).get(key)
            if entry:
                return self._send(
                    f'<!doctype html><html lang="he" dir="rtl"><head><meta charset="utf-8"><title>ביטול מנוי</title>{FONT}'
                    f'<style>{STYLE} button{{font:inherit;border:0;background:var(--accent);color:#fff;padding:10px 18px;border-radius:10px;cursor:pointer}}</style>'
                    f'</head><body><main><h1>ביטול מנוי</h1><p dir="auto">לבטל את המנוי של <b>{e(entry.get("name") or entry["sender"])}</b>'
                    f' ({e(entry["sender"])}) בתיבה {e(entry["account"])}?</p>'
                    f'<form method="post" action="/unsubscribe"><input type="hidden" name="t" value="{TOKEN}">'
                    f'<input type="hidden" name="id" value="{e(key)}"><button>כן, לבטל</button></form></main></body></html>')
        self._send('not found', code=404)

    def do_POST(self):
        if not self._host_ok():
            return self._send('forbidden', code=403)
        length = int(self.headers.get('Content-Length', 0))
        if length > config.MAX_UPLOAD + 1_000_000:
            return self._redirect('/?msg=' + quote('הקבצים גדולים מדי — עד 20MB ביחד'))
        body = self.rfile.read(length)
        ctype = self.headers.get('Content-Type', '')
        files = []
        if ctype.startswith('multipart/form-data'):
            raw, files = parse_multipart(ctype, body)
        else:
            raw = parse_qs(body.decode('utf-8'))
        form = {k: v[0] for k, v in raw.items()}
        form['_lists'] = raw                     # multi-value fields (checkbox groups)
        form['_files'] = files                   # [(file name, bytes)]
        if not secrets.compare_digest(form.get('t', ''), TOKEN):
            return self._redirect('/?msg=' + quote('הדף היה ישן (MailBrief עודכן או הופעל מחדש) — הפעולה לא בוצעה. אפשר לנסות שוב עכשיו.'))
        route = urlparse(self.path).path
        # The installer owns TOKEN through this Windows user's private data
        # folder and uses /quit to stop the tray copy before an upgrade. A PIN
        # protects the UI, but must not turn a safe upgrade into a forced kill.
        if route not in ('/unlock', '/quit') and not self._unlocked():
            return self._redirect('/today')
        try:
            msg = getattr(self, 'post_' + route.strip('/'))(form)
        except AttributeError:
            if not hasattr(self, 'post_' + route.strip('/')):
                return self._send('not found', code=404)
            log_error(f'POST {route}')
            msg = 'שגיאה פנימית — נרשמה ביומן השגיאות'
        except Exception as exc:
            log_error(f'POST {route}')
            msg = net.netfree_block(exc) or f'שגיאה: {exc}'
        if msg is None:                         # handler already answered
            return
        if isinstance(msg, tuple):              # (redirect target, None)
            target = msg[0]
            if window.in_app() and target.startswith(('http://', 'https://')) and not target.startswith(base_url()):
                window.open_external(target)
                back = urlparse(self.headers.get('Referer', '')).path or '/'
                sign_in = route in ('/connect', '/gapps_connect')
                note = ('🔐 נפתח חלון התחברות בדפדפן — אחרי האישור שם, MailBrief יתעדכן כאן לבד' if sign_in
                        else '↗ נפתח בדפדפן')
                return self._redirect(back + ('&' if '?' in back else '?') + 'msg=' + quote(note))
            return self._redirect(target)
        ref = urlparse(self.headers.get('Referer', ''))
        sec = parse_qs(ref.query).get('s', [''])[0] if ref.path == '/' else ''
        self._redirect(('/?s=' + quote(sec) + '&' if re.fullmatch(r'[a-z]{2,10}', sec) else '/?') + 'msg=' + quote(msg))

    def post_add(self, f):
        address = f.get('email', '').strip()
        acc = {'id': secrets.token_hex(4), 'email': address, 'user': address,
               'host': f.get('host', '').strip() or guess_host(address),
               'port': int(f.get('port') or 993), 'tag': 'tag' in f,
               'password': encrypt(f.get('password', ''))}
        try:
            imap.connect(acc).logout()
        except Exception as exc:
            return f'לא הצלחתי להתחבר ל-{address}: {friendly_error(exc, acc)}'
        accounts = [a for a in load_json(config.ACCOUNTS_FILE, []) if a['email'].lower() != address.lower()]
        save_json(config.ACCOUNTS_FILE, accounts + [acc])
        return f'✓ {address} נוספה בהצלחה'

    def post_connect(self, f):
        if f.get('provider') not in PROVIDERS:
            return 'ספק לא מוכר'
        return (start_oauth(f['provider']), None)

    def post_oauth_config(self, f):
        provider = f.get('provider')
        if provider not in PROVIDERS:
            return 'ספק לא מוכר'
        settings = load_json(config.SETTINGS_FILE, {})
        cfg = settings.get(provider) or {}
        cfg['client_id'] = f.get('client_id', '').strip()
        if f.get('client_secret', '').strip():
            cfg['client_secret'] = encrypt(f['client_secret'].strip())
        settings[provider] = cfg
        save_json(config.SETTINGS_FILE, settings)
        return f'✓ ההגדרות של {PROVIDERS[provider]["name"]} נשמרו — אפשר ללחוץ על כפתור החיבור'

    def post_remove(self, f):
        accounts = load_json(config.ACCOUNTS_FILE, [])
        save_json(config.ACCOUNTS_FILE, [a for a in accounts if a['id'] != f.get('id')])
        return 'התיבה הוסרה (המייל עצמו לא נגעתי בו)'

    def post_test(self, f):
        accounts = load_json(config.ACCOUNTS_FILE, [])
        acc = next((a for a in accounts if a['id'] == f.get('id')), None)
        if not acc:
            return 'התיבה לא נמצאה'
        try:
            imap.connect(acc).logout()
            return f'✓ החיבור ל-{acc["email"]} עובד'
        except Exception as exc:
            return f'{acc["email"]}: {friendly_error(exc, acc)}'
        finally:
            save_json(config.ACCOUNTS_FILE, accounts)     # keep a rotated refresh token

    def post_run(self, f):
        if not load_json(config.ACCOUNTS_FILE, []):
            return 'קודם צריך להוסיף תיבה'
        only = f.get('only', '') or view.current_account()
        path, _ = run_all(open_report=False, only=only or None)
        return ('/reports/' + quote(os.path.basename(path)), None)

    def post_rule_add(self, f):
        contains = f.get('contains', '').strip()
        forward_to = f.get('forward_to', '').strip()
        label = (f.get('label', '').strip() or (f'העברה ל-{forward_to.split("@")[0]}' if forward_to else '')).replace('/', '-')[:40]
        if not contains or not label:
            return 'צריך למלא ״מכיל״, וגם תווית או כתובת להעברה'
        if forward_to and not re.fullmatch(r'[^@\s<>",;]+@[^@\s<>",;]+\.[^@\s<>",;]+', forward_to):
            return f'הכתובת ״{forward_to}״ לא נראית תקינה'
        own = {a['email'].lower() for a in load_json(config.ACCOUNTS_FILE, [])}
        rules = load_json(config.RULES_FILE, [])
        rules.append({'id': secrets.token_hex(4), 'field': f.get('field') if f.get('field') in FIELD_NAMES else 'any',
                      'contains': contains, 'label': label, 'notify': 'notify' in f,
                      'forward_to': forward_to, 'created': dt.datetime.now().astimezone().isoformat()})
        save_json(config.RULES_FILE, rules)
        extra = f' מיילים חדשים שמתאימים יועברו אל {forward_to}.' if forward_to else ''
        loop = f' ({g("שימי לב", "שים לב", "לתשומת לב")}: זו אחת התיבות שלך — שלא ייווצר כלל הפוך שמחזיר אותם.)' if forward_to.lower() in own else ''
        return f'✓ נוסף כלל: {label}.{extra}{loop}'

    def post_test_send(self, f):
        accounts = load_json(config.ACCOUNTS_FILE, [])
        if not accounts:
            return 'קודם צריך לחבר תיבה'
        results = []
        for acc in accounts:
            msg = EmailMessage()
            msg['From'] = msg['To'] = acc['email']
            msg['Subject'] = '✉️ MailBrief — בדיקת שליחה'
            msg['X-MailBrief-Forwarded'] = '1'
            msg.set_content('אם המייל הזה הגיע — MailBrief יכול לשלוח מהתיבה הזו, וההעברות לפי כללים יעבדו.')
            try:
                smtp.send_mail(acc, msg)
                results.append(f'✓ {acc["email"]}')
            except Exception as exc:
                results.append(f'⚠️ {acc["email"]}: {friendly_error(exc, acc)}')
        save_json(config.ACCOUNTS_FILE, accounts)
        return ' · '.join(results)

    def post_rule_delete(self, f):
        rules = load_json(config.RULES_FILE, [])
        gone = next((r for r in rules if r['id'] == f.get('id')), None)
        save_json(config.RULES_FILE, [r for r in rules if r['id'] != f.get('id')])
        if gone:
            undo.record('rule', f'הכלל ״{gone["contains"]}״ נמחק', gone)
        return 'הכלל נמחק (תוויות קיימות ב-Gmail נשארות)'

    def post_nudge(self, f):
        """A polite reminder in the same conversation, from the user's mailbox, in a minute (after Shabbat / Yom Tov)."""
        from mailbrief.features.greetings import first_name
        name = first_name(f.get('name', '')) or f.get('name', '')
        body = g(f'שלום {name},\n\nרק מקפיצה את ההודעה הקודמת — אשמח לתשובה כשיתאפשר 🙂\n\nתודה,\n{profile().get("name", "")}',
                 f'שלום {name},\n\nרק מקפיץ את ההודעה הקודמת — אשמח לתשובה כשיתאפשר 🙂\n\nתודה,\n{profile().get("name", "")}',
                 f'שלום {name},\n\nרק להזכיר את ההודעה הקודמת — נשמח לתשובה כשיתאפשר 🙂\n\nתודה')
        subject = f.get('subject', '')
        subject = subject if subject.lower().startswith('re:') else f'Re: {subject}'
        mid = f.get('message_id', '')
        try:
            item = outbox.schedule(f.get('account', ''), f.get('to', ''), subject, body,
                                   outbox.out_of_holy(dt.datetime.now().astimezone() + dt.timedelta(minutes=1)),
                                   thread={'in_reply_to': mid, 'references': mid})
        except ValueError as exc:
            return (('/today?msg=' + quote(f'⚠️ {exc}')), None)
        return ('/today?msg=' + quote(f'📨 תזכורת מנומסת ל{f.get("name", "")} תצא בעוד דקה ({dt.datetime.fromisoformat(item["send_at"]):%d/%m %H:%M}). '
                                      'אפשר לבטל ב״מייל מתוזמן״.'), None)

    def post_search_save(self, f):
        q = f.get('q', '').strip()[:200]
        settings = load_json(config.SETTINGS_FILE, {})
        saved = [s for s in settings.get('saved_searches') or [] if s != q]
        settings['saved_searches'] = ([q] + saved)[:12] if q else saved
        save_json(config.SETTINGS_FILE, settings)
        return ('/search?q=' + quote(q), None)

    def post_search_forget(self, f):
        settings = load_json(config.SETTINGS_FILE, {})
        settings['saved_searches'] = [s for s in settings.get('saved_searches') or [] if s != f.get('q')]
        save_json(config.SETTINGS_FILE, settings)
        return ('/search', None)

    def post_client_note(self, f):
        path = os.path.join(config.DATA, 'client-notes.json')
        notes = load_json(path, {})
        key = f.get('key', '')[:200]
        if f.get('note', '').strip():
            notes[key] = f['note'].strip()[:5000]
        else:
            notes.pop(key, None)
        save_json(path, notes)
        return ('/client?key=' + quote(key), None)

    def post_reconnect(self, f):
        """Sign in again to the same Google mailbox (e.g. to add the profile picture)."""
        acc = next((a for a in load_json(config.ACCOUNTS_FILE, []) if a['id'] == f.get('id')), None)
        return (start_oauth(acc['auth'] if acc else 'google', '', acc['email'] if acc else ''), None)

    def post_reply_quick(self, f):
        """Answer from "My day": now, or after Shabbat / tomorrow morning."""
        text, when_choice = f.get('text', ''), f.get('when', 'now')
        try:
            if not text.strip():
                raise RuntimeError('התשובה ריקה')
            if when_choice == 'now':                    # ↩️ goes out in about a minute — until then "undo" stops it
                d = reply_details(f.get('account', ''), f.get('message_id', ''))
                item = outbox.schedule(f['account'], d['to'], d['subject'], text, outbox.out_of_holy(dt.datetime.now().astimezone() + UNDO_SEND),
                                       thread=d)
                undo.record('send', f'✉️ התשובה ל-{d["to"]} יוצאת בעוד 10 שניות', {'ids': [item['id']]})
                send_soon()
                result = f'✉️ התשובה ל-{d["to"]} יוצאת בעוד 10 שניות (↩️ אפשר לבטל למעלה)'
            else:
                when = outbox.when_for(when_choice)
                d = reply_details(f.get('account', ''), f.get('message_id', ''))
                outbox.schedule(f['account'], d['to'], d['subject'], text, when, thread=d)
                result = f'⏳ התשובה תצא ב-{when:%d/%m %H:%M}'
            triage.dismiss(f"{f.get('account', '')}|{f.get('message_id', '')}")
        except Exception as exc:
            result = f'⚠️ {exc}'
        return ('/today?msg=' + quote(result), None)

    def post_prefs(self, f):
        settings = load_json(config.SETTINGS_FILE, {})
        if f.get('startup') in ('page', 'toast', 'none'):
            settings['startup'] = f['startup']
        if f.get('sound') in ('urgent', 'all', 'off'):
            settings['sound'] = f['sound']
        if f.get('badge') in ('primary', 'all'):
            settings['badge'] = f['badge']
            from mailbrief import badge
            badge.refresh()
        save_json(config.SETTINGS_FILE, settings)
        return '✓ נשמר'

    def post_quote_add(self, f):
        try:
            q = quotes.add_quote(self._first_account(f), f.get('email', ''), f.get('name', ''), f.get('subject', ''),
                                 f.get('amount', ''), f.get('sent', ''))
        except ValueError as exc:
            return f'⚠️ {exc}'
        return f'✓ הצעת המחיר ל{q["name"]} במעקב — אם לא יענו תוך שבוע, תקבל{g("י", "", "ו")} תזכורת'

    def post_quote_set(self, f):
        status = f.get('status', '')
        if status not in ('won', 'lost', 'deleted'):
            return 'פעולה לא מוכרת'
        quotes.set_quote(f.get('id', ''), status)
        return {'won': '🎉 מזל טוב! ההצעה התקבלה', 'lost': 'נרשם — ההצעה לא התקבלה', 'deleted': 'נמחק'}[status]

    def post_client_folders(self, f):
        settings = load_json(config.SETTINGS_FILE, {})
        settings['client_folders'] = f.get('on') == '1'
        save_json(config.SETTINGS_FILE, settings)
        if settings['client_folders']:
            os.makedirs(config.CLIENTS_DIR, exist_ok=True)
        return ('📁 מעכשיו קבצים מלקוחות נשמרים בתיקייה ״לקוחות״' if settings['client_folders'] else 'שמירת הקבצים לתיקיות לקוחות כובתה')

    def post_open_clients(self, f):
        os.makedirs(config.CLIENTS_DIR, exist_ok=True)
        os.startfile(config.CLIENTS_DIR)
        return '📁 תיקיית הלקוחות נפתחה'

    def post_dismiss(self, f):
        """✕ next to an email that waits: it doesn't need an answer (can be undone)."""
        key = f.get('key', '')[:400]
        triage.dismiss(key)
        undo.record('dismiss', f'״{f.get("subject", "")[:50]}״ הוסר מהרשימה', {'key': key})
        return ('/today', None)

    def post_simple(self, f):
        settings = load_json(config.SETTINGS_FILE, {})
        settings['simple'] = f.get('on') == '1'
        save_json(config.SETTINGS_FILE, settings)
        return ('🌱 מצב פשוט פעיל — רק מה שצריך. הכול עדיין זמין ב-Ctrl+K.' if settings['simple'] else '✓ כל הלשוניות מוצגות')

    def post_undo(self, f):
        try:
            return undo.undo(f.get('id', ''))
        except RuntimeError as exc:
            return f'⚠️ {exc}'

    def post_unsubscribe(self, f):
        unsubs = load_json(config.UNSUBS_FILE, {})
        entry = unsubs.get(f.get('id', ''))
        if not entry:
            return 'השולח לא נמצא'
        kind, value = unsubscribe(entry)
        if kind == 'done' and value.startswith('✓'):
            entry['done'] = dt.date.today().strftime('%d/%m')
            save_json(config.UNSUBS_FILE, unsubs)
        if kind == 'open':
            return (value, None)
        if f.get('back') in ('/insights', '/reading'):
            return (f['back'] + '?msg=' + quote(value), None)
        return value

    def post_first_look(self, f):
        if not load_json(config.ACCOUNTS_FILE, []):
            return 'קודם צריך לחבר תיבת מייל'
        first_look()
        return ('/insights', None)

    def post_remind(self, f):
        days = int(f.get('days', '1')) if f.get('days', '1').isdigit() else 1
        link = f.get('link', '')
        due = add_reminder(days, f.get('subject', '')[:200], f.get('from', '')[:100],
                           link if link.startswith('https://mail.google.com/') else '', f.get('account', ''))
        return (('/sent-tracking' if f.get('back') == '/sent-tracking' else '/today'), None) if due else 'שגיאה'

    def post_gapps_connect(self, f):
        accounts = load_json(config.ACCOUNTS_FILE, [])
        acc = next((a for a in accounts if a['id'] == f.get('id') and a.get('auth') == 'google'), None)
        return (start_oauth('google', google_apps.SCOPES, acc['email'] if acc else ''), None)

    def post_gapps_choose(self, f):
        settings = load_json(config.SETTINGS_FILE, {})
        settings['gapps_account'] = f.get('email', '')
        save_json(config.SETTINGS_FILE, settings)
        google_apps.forget_cache()
        return f'✓ היומן והמשימות יוצגו מ-{f.get("email", "")}'

    def post_gapps_disconnect(self, f):
        accounts = load_json(config.ACCOUNTS_FILE, [])
        for a in accounts:
            if a['id'] == f.get('id'):
                a['gapps'] = False
        save_json(config.ACCOUNTS_FILE, accounts)
        google_apps.forget_cache()
        return 'היומן והמשימות נותקו מ-MailBrief (המייל ממשיך לעבוד). לביטול מלא אצל Google: myaccount.google.com/connections'

    def _gapps_or_back(self):
        acc = google_apps.gapps_account()
        if not acc:
            raise RuntimeError('היומן והמשימות לא מחוברים — ״📅 חיבור יומן ומשימות״ בדף ההגדרות')
        return acc

    def _today_back(self, msg=''):
        return ('/today' + ('?msg=' + quote(msg) if msg else ''), None)

    def post_gtask_add(self, f):
        title = f.get('title', '').strip()[:300]
        if not title:
            return self._today_back('צריך לכתוב מה המשימה')
        link = f.get('link', '')
        notes = '\n'.join(x for x in (f.get('from', '')[:100], link if link.startswith('https://mail.google.com/') else '') if x)
        due = f.get('due', '') if re.fullmatch(r'\d{4}-\d{2}-\d{2}', f.get('due', '')) else ''
        try:
            google_apps.add_task(self._gapps_or_back(), title, notes, due)
        except Exception as exc:
            return self._today_back(f'⚠️ {exc}')
        return self._today_back(f'✅ נוספה משימה: {title}')

    def post_gtask_done(self, f):
        try:
            google_apps.complete_task(self._gapps_or_back(), f.get('id', ''))
        except Exception as exc:
            return self._today_back(f'⚠️ {exc}')
        return self._today_back()

    def post_gevent_add(self, f):
        title = f.get('title', '').strip()[:300]
        try:
            day = dt.date.fromisoformat(f.get('day', ''))
        except ValueError:
            return self._today_back('צריך לבחור תאריך')
        at = f.get('at', '') if re.fullmatch(r'\d{2}:\d{2}', f.get('at', '')) else None
        if not title:
            return self._today_back('צריך לכתוב כותרת לאירוע')
        try:
            google_apps.add_event(self._gapps_or_back(), title, day, at=at)
        except Exception as exc:
            return self._today_back(f'⚠️ {exc}')
        return self._today_back(f'📅 נוסף ליומן: {title} ({day:%d/%m}{f" {at}" if at else ""})')

    def post_invite_add(self, f):
        invite = next((i for i in load_json(config.SNAPSHOT_FILE, {}).get('invites', []) if invite_key(i) == f.get('key')), None)
        if not invite:
            return self._today_back('ההזמנה כבר לא ברשימה — אולי היא עברה או בוטלה')
        notes = '\n'.join(x for x in (f'הוזמנת על ידי {invite["from"]} ({invite["account"]})', invite.get('link', '')) if x)
        try:
            google_apps.import_invite(self._gapps_or_back(), event_resource(invite, notes))
        except Exception as exc:
            return self._today_back(f'⚠️ {exc}')
        cache = load_json(config.CACHE_FILE, {})
        cache['invites_added'] = (cache.get('invites_added', []) + [invite_key(invite)])[-300:]
        save_json(config.CACHE_FILE, cache)
        return self._today_back(f'📅 נוסף ליומן: {invite["title"]}')

    def post_welcome(self, f):
        me = save_profile(f.get('name', ''), f.get('form', ''), f['_lists'].get('goal', []))
        hello = f'שלום{" " + me["name"] if me["name"] else ""}! '
        if not load_json(config.ACCOUNTS_FILE, []):
            return hello + g('עכשיו נחברי', 'עכשיו נחבר', 'עכשיו מחברים') + ' את תיבת המייל הראשונה 👇'
        return ('/today' if os.path.exists(config.INSIGHTS_FILE) else '/insights', None)

    def post_view_account(self, f):
        view.set_account(f.get('account', ''))
        back = urlparse(self.headers.get('Referer', '')).path or '/today'
        return (back, None)

    def post_triage_done(self, f):
        triage.dismiss(f.get('key', '')[:400])
        self._send('ok', 'text/plain')
        return None

    def post_triage_undo(self, f):
        triage.undo(f.get('key', '')[:400])
        self._send('ok', 'text/plain')
        return None

    def post_schedule_mail(self, f):
        back = lambda m: ('/compose?msg=' + quote(m), None)
        accounts = load_json(config.ACCOUNTS_FILE, [])
        if not any(a['email'] == f.get('account') for a in accounts):
            return back('צריך לבחור תיבה לשליחה')
        try:
            when = outbox.when_for(f.get('when', 'after_holy'), f.get('custom', ''))
            from mailbrief.features.replies import template_files
            attached = [x for x in f['_files'] if x[1]] + template_files(f.get('template', ''))
            follow = {'days': f.get('follow_days', '3'), 'text': f.get('follow_text', '')} if f.get('follow') == '1' else None
            outbox.schedule(f['account'], f.get('to', ''), f.get('subject', ''), f.get('body', ''), when, files=attached, follow=follow)
        except (ValueError, KeyError) as exc:
            return back(f'⚠️ {exc}')
        return back(f'✓ יישלח ב-{when:%d/%m} בשעה {when:%H:%M}' + (f' · ⏰ תזכורת אם אין תשובה תוך {follow["days"]} ימים' if follow else ''))

    # ---- 📨 mass mailing · 🚫 blocking · 📅 free times ----------------------------------------------------------------------
    def post_merge_load(self, f):
        from mailbrief.features.mailmerge import read_table, recipients_from_table
        from mailbrief.web.merge import draft_path
        name, data = next(((n, d) for n, d in f['_files'] if d), ('', b''))
        try:
            rows = recipients_from_table(read_table(name, data)) if data else []
        except Exception:
            rows = []
        if not rows:
            return ('/merge?msg=' + quote('⚠️ לא מצאתי כתובות מייל בקובץ — צריך עמודה של כתובות (ואפשר גם עמודת שם)'), None)
        save_json(draft_path(), {'name': os.path.basename(name), 'rows': rows[:300]})
        return ('/merge?msg=' + quote(f'📥 נטענו {len(rows[:300])} נמענים מ-״{os.path.basename(name)}״'), None)

    def post_merge_clear(self, f):
        from mailbrief.web.merge import draft_path
        if os.path.exists(draft_path()):
            os.remove(draft_path())
        return ('/merge', None)

    def post_merge_send(self, f):
        from mailbrief.features.mailmerge import send_merge
        from mailbrief.web.contacts import people
        from mailbrief.web.merge import draft_path
        back = lambda m: ('/merge?msg=' + quote(m), None)
        wanted = [a.strip() for a in f['_lists'].get('to', []) if a.strip()]
        names = {a.lower(): n for a, n in load_json(draft_path(), {}).get('rows', [])} or {p['email']: p['name'] for p in people()}
        choice = f.get('when', 'now')
        try:
            when = (outbox.out_of_holy(dt.datetime.now().astimezone() + UNDO_SEND) if choice == 'now'
                    else outbox.when_for(choice, f.get('custom', '')))
            count = send_merge(f.get('account', ''), [(a, names.get(a.lower(), '')) for a in wanted], f.get('subject', ''),
                               f.get('body', ''), when, files=[x for x in f['_files'] if x[1]])
        except ValueError as exc:
            return back(f'⚠️ {exc}')
        if os.path.exists(draft_path()):
            os.remove(draft_path())
        queued = [m['id'] for m in outbox.outbox() if m['status'] == 'waiting'][-count:]
        undo.record('send', f'📨 {count} מיילים אישיים בתור', {'ids': queued})
        if choice == 'now':
            send_soon()
        return ('/compose?msg=' + quote(f'📨 {count} מיילים אישיים בתור — יוצאים מ-{when:%d/%m %H:%M} בסבבים של 25') + '#queue', None)

    def post_payment_cfg(self, f):
        settings = load_json(config.SETTINGS_FILE, {})
        link = lambda v: v.strip()[:200] if v.strip().startswith('https://') else ''
        settings['payment'] = {'bit': link(f.get('bit', '')), 'paybox': link(f.get('paybox', '')), 'bank': f.get('bank', '').strip()[:200]}
        save_json(config.SETTINGS_FILE, settings)
        from mailbrief.features.clientcare import payment_text
        return '💳 פרטי התשלום יצורפו לכל תזכורת תשלום' if payment_text() else 'פרטי התשלום הוסרו מהתזכורות'

    def post_holiday_reply(self, f):
        settings = load_json(config.SETTINGS_FILE, {})
        settings['holiday_reply'] = {'on': f.get('action') == 'on', 'message': f.get('message', '').strip()[:2000]}
        save_json(config.SETTINGS_FILE, settings)
        return ('🕯️ המענה האוטומטי בחגים פעיל — בסוכות ובפסח, פעם אחת לכל אדם' if settings['holiday_reply']['on']
                else 'המענה האוטומטי בחגים כבוי')

    def post_block(self, f):
        from mailbrief.features.blocking import block
        try:
            who = block(f.get('who', ''))
        except ValueError as exc:
            return f'⚠️ {exc}'
        text = f'🚫 {who} חסום — מיילים חדשים ממנו יעברו לארכיון לבד (ביטול: הגדרות ← כללים ותבניות)'
        return ('/today?msg=' + quote(text), None) if f.get('back') == '/today' else text

    def post_unblock(self, f):
        from mailbrief.features.blocking import unblock
        unblock(f.get('who', ''))
        return f'✓ החסימה של {f.get("who", "")} בוטלה'

    def post_follow_cancel(self, f):
        from mailbrief.features.autofollow import cancel
        cancel(f.get('id', ''))
        return ('/compose?msg=' + quote('התזכורת האוטומטית בוטלה') + '#queue', None)

    def post_greetings(self, f):
        back = lambda m: ('/greetings?msg=' + quote(m), None)
        wanted = set(f['_lists'].get('to', []))
        people = [p for p in greetings.recipients() if p['email'] in wanted]
        try:
            when = outbox.when_for('custom', f"{f.get('day', '')}T{f.get('at', '10:00') or '10:00'}")
            count = greetings.schedule_greetings(f.get('account', ''), people, f.get('subject', ''), f.get('text', ''), when,
                                                 f.get('my_name', '').strip())
        except ValueError as exc:
            return back(f'⚠️ {exc}')
        return ('/compose?msg=' + quote(f'🗓️ {count} ברכות אישיות יישלחו ב-{when:%d/%m} מ-{when:%H:%M} (בקבוצות קטנות). אפשר לבטל כל אחת כאן.'), None)

    # ---- 📥 the inbox (web/inbox.py): JSON in and out ------------------------------------------------------------------

    def _json(self, data, code=200):
        self._send(json.dumps(data, ensure_ascii=False), 'application/json; charset=utf-8', code=code)

    def _inbox_error(self, exc):
        from mailbrief.mail.accounts import friendly_error
        if not isinstance(exc, (LookupError, ValueError, RuntimeError)):
            log_error('inbox')
        try:
            text = friendly_error(exc, mailbox.account(self._inbox_acc)) if getattr(self, '_inbox_acc', '') else str(exc)
        except Exception:
            text = str(exc)
        return self._json({'error': net.netfree_block(exc) or text or 'שגיאה'}, code=400)

    def _inbox_get(self, url):
        site = self.headers.get('Sec-Fetch-Site', '')
        if site and site not in ('same-origin', 'none') and url.path != '/inbox':
            return self._send('forbidden', code=403)        # another website can't make it mark mail read / prefetch
        q = {k: v[0] for k, v in parse_qs(url.query).items()}
        self._inbox_acc = q.get('a', '') if q.get('a', '') != '*' else ''
        uid = int(q['u']) if q.get('u', '').isdigit() else None
        try:
            if url.path == '/inbox':
                return self._send(inbox.inbox_page({k: q.get(k, '') for k in ('a', 'f', 'u', 'q', 'compose', 'to', 'solo')}))
            if url.path == '/inbox_poll.json':
                return self._json({'v': live.version()})
            if url.path == '/inbox_sender.json':
                return self._json(inbox.sender_profile(q.get('a', ''), q.get('email', '')))
            if url.path == '/inbox_folders.json':
                return self._json({'folders': inbox.with_prefs(q.get('a', ''), mailbox.folders(q.get('a', ''), fresh=bool(q.get('fresh'))))})
            if url.path == '/inbox_overview.json':
                boxes = view.emails()
                address = q.get('a', '')
                if address and address != '*':
                    boxes = [a for a in boxes if a.lower() == address.lower()]
                    if not boxes:
                        raise ValueError('תיבת הדואר לא נמצאה')
                return self._json(mailbox.overview(boxes))
            if url.path == '/inbox_list.json':
                page_no = int(q['p']) if q.get('p', '').isdigit() else 0
                if q.get('a') == '*':
                    if q.get('cached'):
                        rows = [dict(r, account=a) for a in view.emails() for r in mailbox.cached_list(a.lower(), 'INBOX')]
                        rows.sort(key=lambda r: r['at'], reverse=True)
                        return self._json({'items': rows[:mailbox.PER_PAGE], 'total': sum(mailbox.cached_total(a, 'INBOX') for a in view.emails()), 'offline': False})
                    return self._json(mailbox.unified(view.emails(), page_no, q.get('q', ''), bool(q.get('unread'))))
                if q.get('cached'):
                    rows = mailbox.cached_list(q.get('a', '').lower(), q.get('f', 'INBOX'), page_no)
                    return self._json({'items': rows, 'total': mailbox.cached_total(q.get('a', ''), q.get('f', 'INBOX')), 'offline': False})
                return self._json(mailbox.list_messages(q.get('a', ''), q.get('f', 'INBOX'), page_no, q.get('q', ''), bool(q.get('unread'))))
            if url.path == '/inbox_translate.json' and uid:
                return self._json(inbox.translate(q.get('a', ''), q.get('f', 'INBOX'), uid))
            if url.path == '/inbox_msg.json' and uid:
                return self._json(inbox.message_info(q.get('a', ''), q.get('f', 'INBOX'), uid))
            if url.path == '/inbox_templates.json':
                return self._json({'templates': [{'id': t.get('id', ''), 'name': t.get('name', ''), 'text': t.get('text', '')}
                                                 for t in reply_templates()]})
            if url.path == '/inbox_print' and uid:             # 🖨️ the message on a plain page that prints itself
                nonce = secrets.token_urlsafe(12)
                doc = inbox.print_document(q.get('a', ''), q.get('f', 'INBOX'), uid, nonce)
                self._extra = list(getattr(self, '_extra', [])) + [
                    ('Content-Security-Policy', f"default-src 'none'; style-src 'unsafe-inline'; img-src data:; script-src 'nonce-{nonce}'"),
                    ('Referrer-Policy', 'no-referrer'), ('Cache-Control', 'no-store')]
                return self._send(doc)
            if url.path == '/inbox_people.json':
                return self._json({'people': inbox.people()})
            if url.path == '/inbox_compose.json':
                return self._json(inbox.compose_data(q.get('mode', 'new'), q.get('a', ''), q.get('f', ''), uid))
            if url.path == '/inbox_body' and uid:                 # the email itself: sandboxed, no scripts, its own origin
                images = bool(q.get('img'))
                nonce = secrets.token_urlsafe(12)
                doc = inbox.body_document(q.get('a', ''), q.get('f', 'INBOX'), uid, images, nonce)
                self._extra = list(getattr(self, '_extra', [])) + [('Content-Security-Policy', sanitize.csp(images, nonce)),
                                                                   ('Referrer-Policy', 'no-referrer'), ('Cache-Control', 'no-store')]
                return self._send(doc, frame='SAMEORIGIN')
            if url.path == '/inbox_file' and uid:
                raw = mailbox.fetch_raw(q.get('a', ''), q.get('f', 'INBOX'), uid, mark_seen=False)
                self._extra = list(getattr(self, '_extra', [])) + [('Content-Security-Policy', sanitize.csp(False)), ('Cache-Control', 'no-store')]
                if q.get('n') == 'eml':                           # "show original": the raw message as plain text
                    return self._send(raw, 'text/plain; charset=utf-8', frame='SAMEORIGIN')
                part = mailbox.part_at(mailbox.parse(raw), int(q.get('n', '-1')))
                data, ctype = part.get_payload(decode=True) or b'', part.get_content_type()
                name = decode(part.get_filename()) or 'file'
                if q.get('view') and inbox.viewable(ctype, name):
                    if ctype == 'application/pdf' or ctype.startswith(('audio/', 'video/')):   # built-in players don't run sandboxed
                        self._extra = [h for h in self._extra if h[0] != 'Content-Security-Policy']
                    elif ctype.startswith('text/') or ctype not in inbox.VIEW_TYPES or ctype in ('application/json', 'application/xml'):
                        return self._send(data, 'text/plain; charset=' + (part.get_content_charset() or 'utf-8'), frame='SAMEORIGIN')
                    return self._send(data, ctype, frame='SAMEORIGIN')
                self._extra.append(('Content-Disposition', f"attachment; filename*=UTF-8''{quote(name)}"))
                return self._send(data, 'application/octet-stream')
        except Exception as exc:
            return self._inbox_error(exc)
        return self._send('not found', code=404)

    def _inbox_post(self, f, work):
        self._inbox_acc = f.get('a', '')
        try:
            self._json(work())
        except Exception as exc:
            self._inbox_error(exc)

    def post_auto_update(self, f):
        from mailbrief.storage import file_lock
        from mailbrief.features.auto_update import schedule_check
        with file_lock(config.SETTINGS_FILE):
            settings = load_json(config.SETTINGS_FILE, {})
            settings['auto_update'] = f.get('enabled') == '1'
            save_json(config.SETTINGS_FILE, settings)
        schedule_check()
        return ('/about', None)

    def post_inbox_sender_note(self, f):
        def work():
            from mailbrief.features.sender_notes import save_note
            revision = f.get('revision', '')
            if not revision.isdigit():
                raise ValueError('גרסת ההערה אינה תקינה. יש לפתוח את הפרופיל מחדש')
            return save_note(f.get('a', ''), f.get('email', ''), f.get('text', ''), int(revision))
        return self._inbox_post(f, work)

    def post_inbox_act(self, f):
        def work():
            address, folder, what = f.get('a', ''), f.get('f', 'INBOX'), f.get('act', '')
            uids = [int(u) for u in f.get('uids', '').split(',') if u.strip().isdigit()]
            flags = {'read': ('\\Seen', True), 'unread': ('\\Seen', False), 'star': ('\\Flagged', True), 'unstar': ('\\Flagged', False)}
            if what == 'move' and f.get('to', '').startswith(mailbox.CATEGORY_PREFIX):   # into a Gmail category
                what, f['to'] = 'category', f['to'][len(mailbox.CATEGORY_PREFIX):]
            if what in flags:
                mailbox.set_flag(address, folder, uids, *flags[what])
            elif what == 'category':                    # 🗂️ another inbox category, through the Gmail API
                from mailbrief.mail import gmail_labels
                gmail_labels.set_category(mailbox.account(address), mailbox.gmail_ids(address, folder, uids), f.get('to', ''))
                live.bump()
                return {'ok': True}
            elif what in ('archive', 'delete', 'spam', 'notspam', 'move'):
                if what == 'archive':
                    target, new = mailbox.archive(address, folder, uids)
                elif what == 'delete':
                    target, new = mailbox.delete(address, folder, uids)
                elif what == 'move':
                    target = f.get('to', '')
                    new = mailbox.move(address, folder, uids, target)
                else:
                    target, new = mailbox.spam(address, folder, uids, back=what == 'notspam')
                live.bump()
                return {'ok': True, 'undo': {'folder': target, 'uids': new, 'back': folder} if target and new else None}
            elif what == 'readall':
                return {'ok': True, 'count': mailbox.mark_all_read(address, folder)}
            elif what == 'empty':
                return {'ok': True, 'count': mailbox.empty(address, folder)}
            elif what == 'delete_draft':
                mailbox.delete_for_good(address, folder, uids)
            else:
                raise ValueError('פעולה לא מוכרת')
            live.bump()
            return {'ok': True}
        return self._inbox_post(f, work)

    def post_popout(self, f):
        """🗗 A message in a window of its own (inside the app); in a browser the page opens a tab itself."""
        url = f.get('url', '')
        ok = url.startswith('/inbox?') and window.popout(url, f.get('title', ''))
        return self._json({'ok': bool(ok)}) or None

    def post_inbox_folder(self, f):
        """🏷️ Folders and labels: create / rename / delete on the server; pin / hide / colour on this computer."""
        def work():
            address, folder, op = f.get('a', ''), f.get('f', ''), f.get('op', '')
            if op == 'create':
                result = mailbox.create_folder(address, f.get('name', ''), folder)
            elif op == 'rename':
                result = mailbox.rename_folder(address, folder, f.get('name', ''))
            elif op == 'delete':
                mailbox.delete_folder(address, folder)
                result = ''
            elif op in ('hide', 'pin'):
                inbox.set_folder_pref(address, folder, 'hidden' if op == 'hide' else 'pinned', f.get('on') == '1')
                result = folder
            elif op == 'color':
                color = f.get('color', '') if f.get('color', '') in inbox.LABEL_COLORS else ''
                acc = mailbox.account(address)
                path = next((x.get('path', '') for x in mailbox.folders(address, fresh=False) if x['id'] == folder), '')
                if color and acc.get('auth') == 'google' and path:
                    try:                                # 🎨 a Gmail label: the colour changes in Gmail itself
                        from mailbrief.mail import gmail_labels
                        gmail_labels.set_color(acc, path, color)
                        inbox.set_folder_pref(address, folder, 'color', '')
                        return {'ok': True, 'folder': folder, 'gmail': True}
                    except Exception as exc:            # no Gmail API: kept on this computer only
                        inbox.set_folder_pref(address, folder, 'color', color)
                        return {'ok': True, 'folder': folder, 'note': f'הצבע נשמר רק במחשב הזה ({exc})'}
                inbox.set_folder_pref(address, folder, 'color', color)
                result = folder
            else:
                raise ValueError('פעולה לא מוכרת')
            return {'ok': True, 'folder': result}
        return self._inbox_post(f, work)

    def _inbox_message(self, f):
        """(fields for outbox.schedule / build) from the writing window."""
        from mailbrief.features.drafts import message_fields
        return message_fields(f)

    def post_inbox_send(self, f):
        def work():
            acc = mailbox.account(f.get('a', ''))
            choice = f.get('when', 'now')
            send_at = dt.datetime.now().astimezone() + UNDO_SEND if choice == 'now' else outbox.when_for(choice, f.get('at', ''))
            item = outbox.schedule(acc['email'], f.get('to', ''), f.get('subject', ''), f.get('body', ''), send_at,
                                   files=f['_files'], html=f.get('html', ''), **self._inbox_message(f))
            if choice == 'now':
                send_soon()
                return {'id': item['id'], 'undo': int(UNDO_SEND.total_seconds()), 'msg': '✉️ נשלח'}
            return {'id': item['id'], 'undo': 10, 'msg': f'🕒 יישלח ב-{send_at:%d/%m} בשעה {send_at:%H:%M}'}
        return self._inbox_post(f, work)

    def post_inbox_cancel(self, f):
        def work():
            item = next((it for it in outbox.outbox() if it['id'] == f.get('id') and it['status'] == 'waiting'), None)
            if not item:
                raise RuntimeError('כבר מאוחר מדי — המייל יצא')
            outbox.cancel(item['id'])
            return {'ok': True}
        return self._inbox_post(f, work)

    def post_inbox_draft(self, f):
        def work():
            from mailbrief.features.drafts import save
            result = save(f)
            live.bump()
            return result
        return self._inbox_post(f, work)

    def post_inbox_save(self, f):
        """💾 An attachment into הורדות (and open it with its program, or show the folder)."""
        def work():
            from mailbrief.util import safe_name, write_once
            msg = mailbox.parse(mailbox.fetch_raw(f.get('a', ''), f.get('f', 'INBOX'), int(f.get('u', '0')), mark_seen=False))
            name, who = mailbox.sender(msg)
            folder = os.path.join(config.DOWNLOADS_DIR, safe_name(f"{dt.date.today():%Y-%m-%d} {name or who}")[:80])
            chosen = mailbox.attachments(msg) if f.get('n') == 'all' else \
                [a for a in mailbox.attachments(msg) if str(a[0]) == f.get('n')]
            if not chosen:
                raise LookupError('לא נמצאו קבצים מצורפים')
            paths = [write_once(folder, safe_name(fname), part.get_payload(decode=True) or b'') for _, fname, _, _, part in chosen]
            if f.get('open') and len(paths) == 1:
                os.startfile(paths[0])
                return {'msg': f'📂 נפתח: {os.path.basename(paths[0])}'}
            os.startfile(folder)
            return {'msg': f'💾 נשמר{"ו " + str(len(paths)) + " קבצים" if len(paths) > 1 else ""} בהורדות'}
        return self._inbox_post(f, work)

    def post_inbox_tool(self, f):
        """The ⋯ menu of a message: remind, snooze, task, receipt, unsubscribe, all files, pictures from this sender."""
        def work():
            address, folder, uid, tool = f.get('a', ''), f.get('f', 'INBOX'), int(f.get('u', '0')), f.get('tool', '')
            msg = mailbox.parse(mailbox.fetch_raw(address, folder, uid, mark_seen=False))
            name, who = mailbox.sender(msg)
            subject = decode(msg.get('Subject')).strip()[:200]
            row = next((r for r in mailbox.cached_list(address.lower(), folder) if r['uid'] == uid), {})
            glink = inbox.gmail_link(address, row.get('gid', ''))
            if tool == 'remind_at':                       # 📅 a day and hour from the Hebrew date picker
                from mailbrief.features.reminders import remind_at
                when = dt.datetime.fromisoformat(f.get('at', '')).astimezone()
                if when <= dt.datetime.now().astimezone():
                    raise ValueError('הזמן שנבחר כבר עבר')
                remind_at(when, subject, name or who, glink, address)
                return {'msg': f'⏰ תזכורת ב-{when:%d/%m} בשעה {when:%H:%M}'}
            if tool.startswith('remind'):
                days = int(tool[6:] or 1)
                due = add_reminder(days, subject, name or who, glink, address)
                return {'msg': f'⏰ תזכורת ב-{due:%d/%m} בבוקר'}
            if tool.startswith('snooze_'):
                until = self._snooze_until(tool[7:])
                snooze.snooze(address, str(msg.get('Message-ID') or '').strip(), subject, until, glink)
                return {'msg': f'💤 יחזור לתיבה ב-{until:%d/%m} בשעה {until:%H:%M}'}
            if tool == 'task':
                acc = google_apps.gapps_account()
                if not acc:
                    raise RuntimeError('צריך לחבר קודם את היומן והמשימות של Google (בהגדרות)')
                google_apps.add_task(acc, subject or 'מייל', f'מאת {name or who}\n{glink}'.strip())
                return {'msg': '✅ נוספה משימה ב-Google Tasks'}
            if tool == 'receipt':
                it = inbox.receipt_from(address, msg)
                amount = f' · {it["amount"]}' if it.get('amount') else ''
                return {'msg': f'🧾 נשמר בקבלות{amount}'}
            if tool == 'unsub':
                from mailbrief.mail.classify import classify
                it = classify(msg, address)
                if not it.get('unsub'):
                    raise RuntimeError('לשולח הזה אין קישור ביטול רשמי — אפשר לסמן כספאם')
                entry = {'account': address, 'sender': who, 'name': name, **it['unsub']}
                kind, value = unsubscribe(entry)
                if kind == 'open':
                    if window.in_app():
                        window.open_external(value)
                        return {'msg': '↗ דף הביטול נפתח בדפדפן'}
                    return {'open': value, 'msg': '↗ דף הביטול נפתח'}
                return {'msg': value}
            if tool == 'files':
                chosen = mailbox.attachments(msg)
                if not chosen:
                    raise LookupError('אין קבצים מצורפים בהודעה הזו')
                from mailbrief.util import safe_name, write_once
                folder_path = os.path.join(config.DOWNLOADS_DIR, safe_name(f"{dt.date.today():%Y-%m-%d} {name or who}")[:80])
                for _, fname, _, _, part in chosen:
                    write_once(folder_path, safe_name(fname), part.get_payload(decode=True) or b'')
                os.startfile(folder_path)
                return {'msg': f'💾 {len(chosen)} קבצים נשמרו בהורדות'}
            if tool == 'block':                                # 🚫 their next emails go to the archive by themselves
                from mailbrief.features.blocking import block
                who = block(who)
                return {'msg': f'🚫 {who} נחסם — המיילים הבאים ממנו יעברו לארכיון לבד (ביטול: הגדרות ← חסומים)'}
            if tool == 'images':
                settings = load_json(config.SETTINGS_FILE, {})
                allowed = settings.setdefault('images_from', [])
                if who.lower() not in {a.lower() for a in allowed}:
                    allowed.append(who.lower())
                save_json(config.SETTINGS_FILE, settings)
                return {'msg': f'📷 תמונות מ-{who} יוצגו תמיד'}
            raise ValueError('פעולה לא מוכרת')
        return self._inbox_post(f, work)

    def _snooze_until(self, choice):
        if choice == 'week':
            now = dt.datetime.now().astimezone()
            return outbox.out_of_holy((now + dt.timedelta(days=7)).replace(hour=8, minute=0, second=0, microsecond=0))
        return outbox.when_for(choice)

    def post_snooze(self, f):
        back = urlparse(self.headers.get('Referer', '')).path or '/today'
        try:
            until = self._snooze_until(f.get('when', 'tomorrow8'))
            snooze.snooze(f.get('account', ''), f.get('message_id', ''), f.get('subject', ''), until, f.get('link', ''))
            triage.dismiss(f"{f.get('account', '')}|{f.get('message_id', '')}")
        except Exception as exc:
            if f.get('ajax'):
                self._send(str(exc), 'text/plain; charset=utf-8', code=400)
                return None
            return (back + '?msg=' + quote(f'⚠️ {exc}'), None)
        if f.get('ajax'):
            self._send(f'{until:%d/%m %H:%M}', 'text/plain; charset=utf-8')
            return None
        return (back + '?msg=' + quote(f'💤 יחזור לתיבה ב-{until:%d/%m} בשעה {until:%H:%M}'), None)

    def post_snooze_wake(self, f):
        item = snooze.wake_now(f.get('id', ''))
        return ('/today?msg=' + quote(f'💤 ״{item["subject"]}״ חזר לתיבה' if item else 'כבר חזר'), None)

    def post_reply_now(self, f):
        """From quick sorting: answer now, or schedule the answer (after Shabbat, tomorrow morning), with files."""
        text, when_choice = f.get('text', ''), f.get('when', 'now')
        try:
            if not text.strip():
                raise RuntimeError('התשובה ריקה')
            if when_choice == 'now':
                to = reply_now(f.get('account', ''), f.get('message_id', ''), text, f['_files'])
                result = f'✉️ נשלח ל-{to}'
            else:
                when = outbox.when_for(when_choice)
                d = reply_details(f.get('account', ''), f.get('message_id', ''))
                outbox.schedule(f['account'], d['to'], d['subject'], text, when, files=f['_files'], thread=d)
                result = f'⏳ יישלח ב-{when:%d/%m %H:%M}'
            triage.dismiss(f"{f.get('account', '')}|{f.get('message_id', '')}")
        except Exception as exc:
            self._send(str(exc), 'text/plain; charset=utf-8', code=400)
            return None
        self._send(result, 'text/plain; charset=utf-8')
        return None

    # ---- 🔒 PIN -------------------------------------------------------------------------------------------------------------
    def post_unlock(self, f):
        from mailbrief.web.lockpage import lock_page
        target = f.get('next', '/today')
        target = target if target.startswith('/') and not target.startswith('//') else '/today'
        try:
            ok = lock.check(f.get('pin', ''))
        except RuntimeError as exc:
            self._send(lock_page(target, str(exc)))
            return None
        if not ok:
            self._send(lock_page(target, 'הקוד לא נכון'))
            return None
        self._extra = [('Set-Cookie', f'{lock.COOKIE}={lock.ticket(TOKEN)}; Path=/; HttpOnly; SameSite=Strict')]
        self._redirect(target)
        return None

    def post_lock(self, f):
        self._extra = [('Set-Cookie', f'{lock.COOKIE}=; Path=/; Max-Age=0; HttpOnly; SameSite=Strict')]
        self._redirect('/today')
        return None

    def post_pin_set(self, f):
        if f.get('action') == 'off':
            lock.clear_pin()
            return 'הקוד בוטל — MailBrief נפתח בלי קוד'
        idle = f.get('idle', '15')
        if not f.get('pin') and lock.enabled():               # only the minutes changed
            c = lock.cfg()
            settings = load_json(config.SETTINGS_FILE, {})
            settings['pin'] = dict(c, idle=max(1, min(int(idle) if idle.isdigit() else 15, 240)))
            save_json(config.SETTINGS_FILE, settings)
            return f'✓ ננעל אחרי {settings["pin"]["idle"]} דקות בלי שימוש'
        try:
            lock.set_pin(f.get('pin', ''), int(idle) if idle.isdigit() else 15)
        except ValueError as exc:
            return f'⚠️ {exc}'
        self._extra = [('Set-Cookie', f'{lock.COOKIE}={lock.ticket(TOKEN)}; Path=/; HttpOnly; SameSite=Strict')]
        return f'🔒 הקוד הופעל — ננעל אחרי {lock.idle_minutes()} דקות בלי שימוש'

    # ---- 💚 income · 🔁 recurring · ⏰ deadlines · 🧪 backups · 📇 contacts -----------------------------------------------------
    def post_income_remove(self, f):
        from mailbrief.features import income
        income.remove(f.get('key', ''))
        return 'הוסר מההכנסות'

    def post_recurring_add(self, f):
        from mailbrief.features import recurring
        freq = f.get('freq', 'monthly')
        try:
            r = recurring.add(f.get('account', ''), f.get('to', ''), f.get('subject', ''), f.get('body', ''), freq,
                              f.get('mday' if freq == 'monthly' else 'wday', '1'), f.get('at', '09:00'))
        except ValueError as exc:
            return f'⚠️ {exc}'
        return f'🔁 נשמר: ״{r["subject"]}״ — {recurring.when_text(r)}'

    def post_recurring_set(self, f):
        from mailbrief.features import recurring
        recurring.set_item(f.get('id', ''), f.get('action', ''))
        return {'on': '▶️ הופעל', 'off': '⏸️ הושהה', 'delete': 'נמחק'}.get(f.get('action', ''), 'עודכן')

    def post_deadline_done(self, f):
        from mailbrief.features import deadlines
        deadlines.done(f.get('key', ''))
        return ('/today', None)

    def post_backup_check(self, f):
        from mailbrief.features.maintenance import check_backups
        ok, lines = check_backups(force=True)
        return ('🧪 ' + ('הגיבוי תקין' if ok else 'נמצאה בעיה') + ' — ' + ' · '.join(lines))

    # ---- 📝 quotes · 📅 meetings from replies · 📱 contacts to the phone ------------------------------------------------------
    def post_quote_make(self, f):
        from mailbrief.features import quotes
        from mailbrief.features.quote_pdf import make_quote
        num = lambda v: float(v) if re.fullmatch(r'\d+(\.\d+)?', (v or '').strip()) else 0.0
        lists = f['_lists']
        items = list(zip(lists.get('desc', []), map(num, lists.get('qty', [])), map(num, lists.get('price', []))))
        client = {'name': f.get('name', '').strip()[:80], 'email': f.get('email', '').strip()}
        back = lambda m: ('/quote?msg=' + quote(m) + '&to=' + quote(client['email']) + '&name=' + quote(client['name']), None)
        if f.get('action') == 'send' and not outbox.EMAIL.fullmatch(client['email']):
            return back('⚠️ כדי לשלוח צריך את המייל של הלקוח')
        try:
            path, number, total = make_quote(f.get('account', ''), client, items, vat=f.get('vat') == '1',
                                             notes=f.get('notes', '')[:2000], valid_days=int(f.get('valid') or 30))
        except (ValueError, RuntimeError) as exc:
            return back(f'⚠️ {exc}')
        if f.get('action') != 'send':
            os.startfile(path)
            return back(f'📄 הצעת מחיר {number} נוצרה (₪{total:,.2f}) — בתיקייה ״הצעות מחיר״')
        from mailbrief.profile import profile
        me = profile().get('business') or profile().get('name') or ''
        subject = f'הצעת מחיר {number}' + (f' — {me}' if me else '')
        body = f'שלום {client["name"]},\n\nמצורפת הצעת המחיר (מס׳ {number}) על סך ₪{total:,.2f}.\nאשמח לעמוד לרשותך בכל שאלה.\n\nבברכה,\n{profile().get("name", "")}'
        with open(path, 'rb') as pdf:
            item = outbox.schedule(f['account'], client['email'], subject, body, outbox.out_of_holy(dt.datetime.now().astimezone() + UNDO_SEND),
                                   files=[(os.path.basename(path), pdf.read())])
        quotes.add_quote(f['account'], client['email'], client['name'], subject, f'₪{total:,.0f}')
        undo.record('send', f'📝 הצעת מחיר {number} ל{client["name"]} יוצאת בעוד 10 שניות', {'ids': [item['id']]})
        send_soon()
        return ('/?s=clients&msg=' + quote(f'📨 הצעת מחיר {number} (₪{total:,.2f}) יוצאת ל{client["name"]} ונוספה למעקב הצעות המחיר') + '#quotes', None)

    def post_meeting_add(self, f):
        from mailbrief.features.meeting_reply import add_meeting
        try:
            start = dt.datetime.fromisoformat(f.get('start', ''))
            add_meeting(f'פגישה עם {f.get("who", "")[:60]}', start, f.get('sender', ''), notes=f.get('subject', '')[:200])
        except (ValueError, RuntimeError) as exc:
            return ('/today?msg=' + quote(f'⚠️ {exc}'), None)
        return ('/today?msg=' + quote(f'📅 הפגישה נקבעה ביומן ל-{start:%d/%m} בשעה {start:%H:%M}, וההזמנה נשלחה ל-{f.get("who", "")}'), None)

    def post_contacts_vcf(self, f):
        from mailbrief.web.contacts import export_vcf
        path, count = export_vcf()
        os.startfile(os.path.dirname(path))
        return ('/contacts?msg=' + quote(f'📱 {count} אנשי קשר נשמרו ב-״{os.path.basename(path)}״ — מעבירים לטלפון (או מייבאים ב-contacts.google.com)'), None)

    def post_email_note(self, f):
        from mailbrief.features.email_notes import set_note
        saved = set_note(f.get('key', '')[:400], f.get('text', ''))
        return ('/today?msg=' + quote('📝 ההערה נשמרה' if saved else 'ההערה נמחקה'), None)

    def post_open_file(self, f):
        from mailbrief.features.pdfsearch import known
        path = f.get('path', '')
        if not known(path):
            return 'הקובץ לא נמצא'
        os.startfile(path)
        return ('/search?q=' + quote(f.get('q', '')), None)

    def post_client_docs(self, f):
        from mailbrief.features.client_docs import client_zip
        key = f.get('key', '')
        back = f'/client?key={quote(key)}&msg='
        try:
            path, count, errors = client_zip(key)
        except RuntimeError as exc:
            return (back + quote(f'⚠️ {exc}'), None)
        if not count:
            return (back + quote('לא נמצאו מסמכים מהשנה האחרונה' + (' · ' + ' | '.join(errors) if errors else '')), None)
        os.startfile(os.path.dirname(path))
        return (back + quote(f'📦 {count} מסמכים נשמרו ב-״{os.path.basename(path)}״ (בתוך ״הורדות״)'
                             + (' · ' + ' | '.join(errors) if errors else '')), None)

    def post_contacts_export(self, f):
        from mailbrief.web.contacts import export_csv
        path = export_csv()
        os.startfile(os.path.dirname(path))
        return ('/contacts?msg=' + quote(f'📥 נשמר: {os.path.basename(path)} (בתוך ״הורדות״)'), None)

    def post_client_phone(self, f):
        from mailbrief.features.contacts import set_phone
        phone = set_phone(f.get('address', ''), f.get('phone', ''))
        return (f'/client?key={quote(f.get("key", ""))}', None) if phone or not f.get('phone', '').strip() else 'המספר לא נראה תקין'

    def post_signature(self, f):
        accounts = load_json(config.ACCOUNTS_FILE, [])
        acc = next((a for a in accounts if a['id'] == f.get('id')), None)
        if not acc:
            return 'התיבה לא נמצאה'
        acc['signature'] = f.get('signature', '').strip()[:1000]
        from mailbrief.features.contacts import normalize
        site = f.get('site', '').strip()[:200]
        acc['signature_links'] = {'site': site if site.startswith(('https://', 'http://')) else ('https://' + site if site else ''),
                                  'whatsapp': normalize(f.get('whatsapp', '')) if normalize(f.get('whatsapp', '')).startswith('05') else ''}
        path = outbox.logo_path(acc)
        logo = next((d for n, d in f['_files'] if d), b'')
        kind = 'png' if logo[:8] == b'\x89PNG\r\n\x1a\n' else 'jpeg' if logo[:3] == b'\xff\xd8\xff' else 'gif' if logo[:4] == b'GIF8' else ''
        if logo and (not kind or len(logo) > 300_000):
            return '⚠️ הלוגו צריך להיות PNG, JPG או GIF עד 300KB'
        if logo:
            os.makedirs(os.path.dirname(path), exist_ok=True)
            with open(path, 'wb') as out:
                out.write(logo)
            acc['signature_logo'] = kind
        elif f.get('remove_logo'):
            acc.pop('signature_logo', None)
            if os.path.exists(path):
                os.remove(path)
        save_json(config.ACCOUNTS_FILE, accounts)
        has = acc['signature'] or acc.get('signature_logo') or any(acc['signature_links'].values())
        return f'✍️ החתימה של {acc["email"]} נשמרה' if has else f'החתימה של {acc["email"]} הוסרה'

    def post_schedule_edit(self, f):
        try:
            at = dt.datetime.fromisoformat(f.get('at', '')).astimezone() if f.get('at') else None
            item = outbox.update(f.get('id', ''), f.get('to', ''), f.get('subject', ''), f.get('body', ''), at)
        except ValueError as exc:
            return ('/compose?msg=' + quote(f'⚠️ {exc}') + '#queue', None)
        when = dt.datetime.fromisoformat(item['send_at'])
        return ('/compose?msg=' + quote(f'✓ נשמר · יישלח ב-{when:%d/%m %H:%M}') + '#queue', None)

    def post_schedule_now(self, f):
        now = dt.datetime.now().astimezone() + UNDO_SEND
        try:
            item = outbox.update(f.get('id', ''), send_at=now)
        except ValueError as exc:
            return ('/compose?msg=' + quote(f'⚠️ {exc}') + '#queue', None)
        if dt.datetime.fromisoformat(item['send_at']) > now + dt.timedelta(minutes=1):
            return ('/compose?msg=' + quote(f'🕯️ עכשיו שבת/חג — יישלח במוצאי ({dt.datetime.fromisoformat(item["send_at"]):%d/%m %H:%M})') + '#queue', None)
        undo.record('send', f'📤 ״{item["subject"][:40]}״ יוצא בעוד 10 שניות', {'ids': [item['id']]})
        send_soon()
        return ('/compose?msg=' + quote('📤 יוצא בעוד 10 שניות (↩️ אפשר לבטל למעלה)') + '#queue', None)

    def post_schedule_cancel(self, f):
        outbox.cancel(f.get('id', ''))
        return ('/compose?msg=' + quote('המייל בוטל ולא יישלח'), None)

    def post_accountant(self, f):
        settings = load_json(config.SETTINGS_FILE, {})
        email = f.get('email', '').strip()
        if email and not outbox.EMAIL.fullmatch(email):
            return 'כתובת הרו״ח לא נראית תקינה'
        day = int(f['day']) if f.get('day', '').isdigit() and 1 <= int(f['day']) <= 28 else 2
        settings['accountant'] = {'email': email, 'name': f.get('name', '').strip()[:40], 'day': day,
                                  'account': f.get('account', ''), 'on': f.get('action') == 'on' and bool(email)}
        save_json(config.SETTINGS_FILE, settings)
        return (f'✓ ב-{day} לכל חודש תישלח חבילת החודש הקודם ל-{email}' if settings['accountant']['on']
                else 'השליחה האוטומטית לרו״ח כבויה (ההגדרות נשמרו)')

    def post_accountant_package(self, f):
        month = f.get('month') or accountant.previous_month()
        if not re.fullmatch(r'\d{4}-\d{2}', month):
            return 'חודש לא תקין'
        if f.get('action') == 'send':
            cfg = accountant.accountant_cfg()
            accounts = load_json(config.ACCOUNTS_FILE, [])
            acc = next((a for a in accounts if a['email'] == cfg['account']), accounts[0] if accounts else None)
            if not cfg['email'] or not acc:
                return 'קודם למלא את כתובת הרו״ח ולחבר תיבה'
            count, total, big = accountant.send_package(month, acc, cfg['email'], cfg['name'])
            save_json(config.ACCOUNTS_FILE, accounts)
            return (f'✓ נשלח ל-{cfg["email"]}: {count} מסמכים, {money(total)}' +
                    (' (החבילה גדולה מדי למייל — נשלח האקסל בלבד, והחבילה המלאה בתיקיית הקבלות)' if big else ''))
        path, rows, total = accountant.month_package(month)
        os.startfile(os.path.dirname(path))
        return f'📦 החבילה מוכנה: {len(rows)} מסמכים, {money(total)} — התיקייה נפתחה'

    def post_yearly(self, f):
        year = f.get('year', '')
        if not re.fullmatch(r'20\d\d', year):
            return 'שנה לא תקינה'
        path, count = accountant.yearly_report(int(year))
        os.startfile(os.path.dirname(path))
        return f'📊 הסיכום השנתי ל-{year} מוכן ({count} מסמכים) — ״סיכום שנתי {year}.xlsx״ בתיקיית הקבלות'

    def post_quiet(self, f):
        settings = load_json(config.SETTINGS_FILE, {})
        start = int(f['from']) if f.get('from', '').isdigit() and int(f['from']) < 24 else 22
        end = int(f['to']) if f.get('to', '').isdigit() and int(f['to']) < 24 else 7
        vip = [v.strip() for v in re.split(r'[\s,;]+', f.get('vip', '')) if '.' in v.strip()][:100]
        settings['quiet'] = {'on': f.get('action') != 'off', 'from': start, 'to': end, 'vip': vip}
        save_json(config.SETTINGS_FILE, settings)
        return f'🔕 שעות שקטות: {start:02d}:00–{end:02d}:00 — בלי התראות קופצות (הכול עדיין מופיע ב״היום שלי״)' if settings['quiet']['on'] else '🔔 שעות שקטות כבויות'

    def post_migrate(self, f):
        try:
            count = migrate.import_from(f.get('folder', '') or migrate.previous_copy())
        except ValueError as exc:
            return f'⚠️ {exc}'
        return f'✓ הועברו {count} קבצים — התיבות, הקבלות, הכללים וההגדרות כאן. מה שהיה קודם נשמר בגיבוי.'

    def post_note_save(self, f):
        save_json(config.NOTES_FILE, {'text': f.get('text', '')[:20000], 'at': dt.datetime.now().isoformat(timespec='seconds')})
        self._send('ok', 'text/plain; charset=utf-8')
        return None

    def post_reminder_delete(self, f):
        from mailbrief.features.reminders import remove
        remove(f.get('id'))
        back = f.get('back', '')
        return (back if re.fullmatch(r'/reminders(?:\?p=\d+)?', back) else '/today', None)

    def post_reminders_clear(self, f):
        from mailbrief.features.reminders import clear
        clear()
        return ('/reminders' if f.get('back') == '/reminders' else '/today', None)

    def post_reminder_prefs(self, f):
        from mailbrief.storage import file_lock
        with file_lock(config.SETTINGS_FILE):
            settings = load_json(config.SETTINGS_FILE, {})
            for key in ('notifications_enabled', 'reminders_enabled', 'auto_reminders'):
                settings[key] = f.get(key) == 'on'
            if f.get('mail_alert_level') in ('important', 'all'):
                settings['mail_alert_level'] = f['mail_alert_level']
            save_json(config.SETTINGS_FILE, settings)
        return ('/?s=me&msg=' + quote('✓ העדפות התזכורות נשמרו') + '#reminderprefs', None)

    def post_search_download(self, f):
        query = f.get('q', '').strip()[:200]
        if not query:
            return 'אין מה לחפש'
        folder, count, errors = download_search_attachments(query)
        if count:
            os.startfile(folder)
        return (f'✓ נשמרו {count} קבצים בתיקייה ״{os.path.basename(folder)}״ (בתוך ״הורדות״)' if count else 'לא נמצאו קבצים מצורפים')\
            + (' · ' + ' | '.join(errors) if errors else '')

    def post_health(self, f):
        self._send(health_page())
        return None

    # ---- money --------------------------------------------------------------------------------------------------------
    def post_vendor_set(self, f):
        key = f.get('key', '')
        if not key:
            return 'ספק לא מוכר'
        book = f.get('book', '') if f.get('book', '') in books.BOOKS else None
        months = books.set_vendor(key, book=book, no_vat='no_vat' in f, account=f.get('account', '').strip()[:20])
        return f'✓ נשמר — {key}: {book or ""}' + (f' (עודכנו {months} חודשים באקסל)' if months else '')

    def post_export_cfg(self, f):
        settings = load_json(config.SETTINGS_FILE, {})
        settings['export'] = {'vat_account': f.get('vat_account', '').strip()[:20], 'supplier_account': f.get('supplier_account', '').strip()[:20],
                              'accounts': {b: f.get(f'acc_{i}', '').strip()[:20] for i, b in enumerate(books.BOOKS) if f.get(f'acc_{i}', '').strip()}}
        save_json(config.SETTINGS_FILE, settings)
        return '✓ מספרי החשבונות נשמרו'

    def post_export_month(self, f):
        month = f.get('month', '')
        if not re.fullmatch(r'\d{4}-\d{2}', month):
            return 'חודש לא תקין'
        path, count = books.export_month(month)
        subprocess.Popen(['explorer', '/select,', path])
        return f'✓ נוצר ״{os.path.basename(path)}״ עם {count} שורות (בתיקיית הקבלות של החודש)'

    # ---- clients ------------------------------------------------------------------------------------------------------
    def _first_account(self, f):
        return f.get('account', '') or next((a['email'] for a in load_json(config.ACCOUNTS_FILE, [])), '')

    def post_debt_add(self, f):
        try:
            d = clientcare.add_debt(self._first_account(f), f.get('email', ''), f.get('name', ''), f.get('amount', ''),
                                    f.get('invoice', ''), f.get('sent', ''), int(f.get('due_days') or 30), int(f.get('every') or 7),
                                    f.get('text', ''))
        except ValueError as exc:
            return f'⚠️ {exc}'
        return f'✓ {d["name"]} במעקב — תזכורת ראשונה ב-{d["due"][8:10]}/{d["due"][5:7]} אם לא יסומן ״שולם״'

    def post_debt_set(self, f):
        status = f.get('status', '')
        if status not in ('paid', 'stopped', 'deleted'):
            return 'פעולה לא מוכרת'
        thanks, mail_id = '', ''
        before = next((d for d in clientcare.debts() if d['id'] == f.get('id')), None)
        if status == 'paid' and 'thanks' in f:
            try:
                mail_id = clientcare.send_thanks(f.get('id', ''), f.get('_files', []))['id']
                thanks = ' · 💌 מייל תודה' + (' עם הקבלה' if f.get('_files') else '') + ' יוצא בעוד שתי דקות'
            except ValueError as exc:
                thanks = f' · ⚠️ {exc}'
        clientcare.set_debt(f.get('id', ''), status)
        if before and status == 'paid':
            undo.record('debt_paid', f'{before["name"]} סומן כשולם', {'id': before['id'], 'outbox': mail_id})
        elif before and status == 'deleted':
            undo.record('debt', f'המעקב אחרי {before["name"]} נמחק', before)
        return {'paid': '✓ סומן כשולם — לא יישלחו עוד תזכורות 🎉', 'stopped': '⏹ התזכורות הופסקו', 'deleted': 'נמחק'}[status] + thanks

    def post_date_add(self, f):
        try:
            d = clientcare.add_date(self._first_account(f), f.get('email', ''), f.get('name', ''), f.get('day', ''),
                                    f.get('kind', 'birthday'), f.get('text', ''), hebrew='hebrew' in f)
        except ValueError as exc:
            return f'⚠️ {exc}'
        return f'✓ נשמר — ב-{d["day"]:02d}/{d["month"]:02d} תצא ברכה ל{d["name"]}'

    def post_date_remove(self, f):
        gone = next((d for d in clientcare.client_dates() if d['id'] == f.get('id')), None)
        clientcare.remove_date(f.get('id', ''))
        if gone:
            undo.record('date', f'התאריך של {gone["name"]} נמחק', gone)
        return 'נמחק'

    # ---- tidy ---------------------------------------------------------------------------------------------------------
    def _days(self, f):
        return int(f['days']) if f.get('days', '').isdigit() and int(f['days']) >= 7 else 30

    def post_clean_preview(self, f):
        days = self._days(f)
        rows = cleanup.inbox_preview(days, view.current_account() or None)
        cache = load_json(config.CACHE_FILE, {})
        cache['clean_preview'] = {'at': dt.datetime.now().strftime('%d/%m %H:%M'), 'days': days, 'rows': rows}
        save_json(config.CACHE_FILE, cache)
        return f'🔍 יועברו לארכיון {sum(n for _, n, _ in rows)} מיילים (ישנים מ-{days} ימים, בלי מסומנים ובלי ממתינים). שום דבר לא זז עדיין.'

    def post_clean_inbox(self, f):
        days = self._days(f)
        steps = []
        moved, errors = cleanup.clean_inbox(days, view.current_account() or None, undo_log=steps)
        if moved:
            undo.record('clean_inbox', f'{moved} מיילים עברו לארכיון', {'accounts': steps})
        cache = load_json(config.CACHE_FILE, {})
        cache.pop('clean_preview', None)
        save_json(config.CACHE_FILE, cache)
        return f'🧹 {moved} מיילים עברו לארכיון — תיבת הדואר הנכנס נקייה יותר ✨' + (' · ' + ' | '.join(errors) if errors else '')

    def post_never_opened(self, f):
        rows = cleanup.never_opened()
        return f'🔍 נמצאו {len(rows)} ניוזלטרים שאף פעם לא נפתחו' if rows else '✓ לא נמצאו ניוזלטרים שלא נפתחו'

    def post_unsub_many(self, f):
        ids = f['_lists'].get('ids', [])
        done, pages = cleanup.unsubscribe_many(ids)
        cache = load_json(config.CACHE_FILE, {})
        if cache.get('never_opened'):
            unsubs = load_json(config.UNSUBS_FILE, {})
            cache['never_opened']['rows'] = [r for r in cache['never_opened']['rows'] if not (unsubs.get(r['id']) or {}).get('done')]
            save_json(config.CACHE_FILE, cache)
        for _, url in pages[:10]:
            window.open_external(url)
        return f'✂️ {done} מנויים בוטלו' + (f' · {len(pages)} נפתחו בדפדפן לסיום הביטול באתר של השולח' if pages else '')

    # ---- budgets, suppliers, tax -------------------------------------------------------------------------------------
    def post_budgets(self, f):
        settings = load_json(config.SETTINGS_FILE, {})
        settings['budgets'] = {b: float(f[f'b_{i}']) for i, b in enumerate(books.BOOKS)
                               if re.fullmatch(r'\d{1,7}(\.\d+)?', f.get(f'b_{i}', '').strip()) and float(f[f'b_{i}']) > 0}
        save_json(config.SETTINGS_FILE, settings)
        return f'✓ נשמרו {len(settings["budgets"])} תקציבים'

    def post_tax_collect(self, f):
        year = int(f['year']) if f.get('year', '').isdigit() else dt.date.today().year
        folder, count = budget.collect_tax_documents(year)
        os.startfile(folder)
        return f'📁 נאספו {count} קבצים להחזר מס {year} — עם אקסל מסכם'

    # ---- snippets -----------------------------------------------------------------------------------------------------
    def post_snippet_add(self, f):
        key, text = f.get('key', '').strip().lstrip(';')[:20], f.get('text', '').strip()[:3000]
        if not key or not text or re.search(r'[\s;]', key):
            return 'צריך קיצור בלי רווחים ונוסח'
        settings = load_json(config.SETTINGS_FILE, {})
        settings['snippets'] = [s for s in settings.get('snippets') or [] if s['key'] != key] + [{'key': key, 'text': text}]
        save_json(config.SETTINGS_FILE, settings)
        return f'✓ הקיצור ;{key} נשמר — כותבים ;{key} ורווח'

    def post_snippet_delete(self, f):
        settings = load_json(config.SETTINGS_FILE, {})
        gone = next((s for s in settings.get('snippets') or [] if s['key'] == f.get('key')), None)
        if gone:
            undo.record('snippet', f'הקיצור ;{gone["key"]} נמחק', gone)
        settings['snippets'] = [s for s in settings.get('snippets') or [] if s['key'] != f.get('key')]
        save_json(config.SETTINGS_FILE, settings)
        return 'הקיצור נמחק'

    # ---- leaks, sharing -----------------------------------------------------------------------------------------------
    def post_hibp(self, f):
        settings = load_json(config.SETTINGS_FILE, {})
        if f.get('action') == 'off':
            settings.pop('hibp', None)
            save_json(config.SETTINGS_FILE, settings)
            return 'המפתח הוסר'
        if f.get('key', '').strip():
            settings['hibp'] = {'key': encrypt(f['key'].strip())}
            save_json(config.SETTINGS_FILE, settings)
        if f.get('action') == 'check' or f.get('key', '').strip():
            fresh, error = security.check_leaks(force=True)
            if error:
                return f'⚠️ {error}'
            found = sum(len(v) for v in (load_json(config.CACHE_FILE, {}).get('leaks') or {}).get('results', {}).values())
            return f'🔓 נמצאו {found} דליפות ישנות או חדשות — הפרטים למטה. כדאי להחליף סיסמה בשירותים האלה.' if found else '✓ הכתובות שלך לא נמצאו בדליפות ידועות'
        return 'צריך מפתח'

    def post_share(self, f):
        settings = load_json(config.SETTINGS_FILE, {})
        labels = [l for l in f['_lists'].get('label', []) if l]
        before = (settings.get('share') or {}).get('on', False)
        settings['share'] = {'on': True if f.get('action') == 'on' else False if f.get('action') == 'off' else before,
                             'email': f.get('email', '').strip(), 'name': f.get('name', '').strip()[:40], 'labels': labels,
                             'account': f.get('account', '')}
        save_json(config.SETTINGS_FILE, settings)
        if f.get('action') == 'test':
            try:
                count = sharing.send_share(load_json(config.ACCOUNTS_FILE, []))
            except RuntimeError as exc:
                return f'⚠️ {exc}'
            return f'📨 נשלח לניסיון ל-{settings["share"]["email"]} ({count} מיילים בשבוע האחרון)'
        return ('✓ הדוח השבועי פעיל — כל יום ראשון בבוקר' if settings['share']['on'] else 'הדוח השבועי כבוי')

    # ---- attachments --------------------------------------------------------------------------------------------------
    def post_files_scan(self, f):
        rows, errors = files.scan_files()
        return ('/files?msg=' + quote(f'📎 {len(rows)} קבצים ב-30 הימים האחרונים' + (' · ' + ' | '.join(errors) if errors else '')), None)

    def post_file_preview(self, f):
        try:
            key = files.preview_files(f.get('account', ''), f.get('message_id', ''))
        except RuntimeError as exc:
            return ('/files?msg=' + quote(f'⚠️ {exc}'), None)
        return (f'/preview?k={key}', None)

    def post_file_get(self, f):
        try:
            folder = files.save_message_files(f.get('account', ''), f.get('message_id', ''))
        except RuntimeError as exc:
            return ('/files?msg=' + quote(f'⚠️ {exc}'), None)
        os.startfile(folder)
        return ('/files?msg=' + quote(f'⬇️ נשמר בתיקייה ״{os.path.basename(folder)}״ (בתוך ״הורדות״)'), None)

    # ---- Google Drive backup ------------------------------------------------------------------------------------------
    def post_drive_connect(self, f):
        accounts = load_json(config.ACCOUNTS_FILE, [])
        acc = next((a for a in accounts if a['id'] == f.get('id') and a.get('auth') == 'google'), None)
        return (start_oauth('google', DRIVE_SCOPE, acc['email'] if acc else ''), None)

    def post_cloud_upload(self, f):
        password = f.get('password', '')
        try:
            name = cloud_backup.upload(password)
        except RuntimeError as exc:
            return f'⚠️ {exc}'
        cloud_backup.save_cfg('auto' in f, password if 'auto' in f else '')
        return f'☁️ הגיבוי המוצפן נשמר ב-Google Drive ({name})' + (' · מעכשיו גם אוטומטית כל שבוע' if 'auto' in f else '')

    def post_cloud_list(self, f):
        acc = cloud_backup.drive_account()
        if not acc:
            return 'קודם צריך לחבר את Google Drive'
        files = cloud_backup.remote_backups(acc)
        cache = load_json(config.CACHE_FILE, {})
        cache['cloud_files'] = files
        save_json(config.CACHE_FILE, cache)
        return f'☁️ {len(files)} גיבויים ב-Drive' if files else 'עוד אין גיבויים ב-Drive'

    def post_cloud_restore(self, f):
        try:
            name = cloud_backup.download(f.get('id', ''), f.get('password', ''))
        except (RuntimeError, ValueError) as exc:
            return f'⚠️ {exc}'
        count = restore_backup(name)
        return f'✓ שוחזרו {count} קבצים מהגיבוי ב-Drive. אם זה מחשב חדש — צריך להתחבר מחדש לתיבות (בלשונית 📬 תיבות).'

    def post_problem_report(self, f):
        path = problem_report()
        subprocess.Popen(['explorer', '/select,', path])
        return ('/help?msg=' + quote(f'✓ הדוח נשמר בשולחן העבודה: {os.path.basename(path)} — בלי תוכן מיילים, סיסמאות או מפתחות, '
                                     'והכתובות מוסתרות. אפשר לצרף אותו לפנייה.') + '#report', None)

    def post_backup_now(self, f):
        path = make_backup('manual')
        return ('/help?msg=' + quote(f'✓ נשמר גיבוי: {os.path.basename(path)}'), None)

    def post_restore(self, f):
        count = restore_backup(f.get('name', ''))
        return ('/help?msg=' + quote(f'✓ שוחזרו {count} קבצים. גיבוי של המצב הקודם נשמר, למקרה שצריך לחזור אליו.'), None)

    def post_news_archive_now(self, f):
        moved, errors = archive_old_newsletters(3)
        return ('/reading?msg=' + quote(f'✓ {moved} ניוזלטרים הועברו לארכיון (לא נמחקו)' + (' · ' + ' | '.join(errors) if errors else '')), None)

    def post_news_auto(self, f):
        settings = load_json(config.SETTINGS_FILE, {})
        settings['auto_archive_news'] = not settings.get('auto_archive_news', False)
        save_json(config.SETTINGS_FILE, settings)
        return ('/reading?msg=' + quote('✓ ארכוב אוטומטי הופעל — בכל ריצה שבועית' if settings['auto_archive_news'] else 'ארכוב אוטומטי כובה'), None)

    def post_archive_backfill(self, f):
        count, errors = archive_backfill(90)
        return f'✓ נשמרו {count} הודעות בארכיון המקומי' + (' · ' + ' | '.join(errors) if errors else '')

    def post_open_archive(self, f):
        index = os.path.join(config.ARCHIVE_DIR, 'index.html')
        if not os.path.exists(index):
            write_archive_index(load_json(config.ARCHIVE_MANIFEST, {}))
        os.startfile(index)
        return '🗄️ הארכיון נפתח'

    def post_daily(self, f):
        settings = load_json(config.SETTINGS_FILE, {})
        hour = int(f['hour']) if f.get('hour', '').isdigit() and 5 <= int(f['hour']) <= 22 else 7
        settings['daily'] = {'on': f.get('action') != 'off', 'hour': hour, 'account': f.get('account', '')}
        save_json(config.SETTINGS_FILE, settings)
        if f.get('action') == 'off':
            return 'הסיכום היומי כבוי'
        return f'✓ כל יום ב-{hour:02d}:00 יגיע סיכום קצר ל-{f.get("account", "")} (לא בשבת ובחג)'

    def post_daily_test(self, f):
        accounts = load_json(config.ACCOUNTS_FILE, [])
        acc = daily_account(accounts)
        if not acc:
            return 'קודם צריך לחבר תיבת מייל'
        subject = send_daily(acc)
        save_json(config.ACCOUNTS_FILE, accounts)
        return f'✓ נשלח ל-{acc["email"]}: ״{subject}״ — אפשר לבדוק בטלפון'

    def post_profile(self, f):
        me = save_profile(f.get('name', ''), f.get('form', ''), f['_lists'].get('goal', []))
        return f'✓ נשמר — {me["name"] or "בלי שם"}, {FORMS[me["form"]][1]}'

    def post_projects_root(self, f):
        root = f.get('root', '').strip().strip('"')
        if root and not os.path.isdir(root):
            return f'התיקייה ״{root}״ לא נמצאה'
        settings = load_json(config.SETTINGS_FILE, {})
        settings['projects_root'] = root
        save_json(config.SETTINGS_FILE, settings)
        cache = load_json(config.CACHE_FILE, {})
        cache.pop('projects', None)
        save_json(config.CACHE_FILE, cache)
        return f'✓ תיקיית הפרויקטים: {root}' if root else 'כרטיס הפרויקטים הוסתר'

    def post_vacation(self, f):
        settings = load_json(config.SETTINGS_FILE, {})
        if f.get('action') == 'off':
            settings.pop('vacation', None)
            save_json(config.SETTINGS_FILE, settings)
            return '✓ מצב חופשה כובה'
        start, end = f.get('from', ''), f.get('to', '')
        try:
            if dt.date.fromisoformat(end) < dt.date.fromisoformat(start):
                return 'תאריך הסיום לפני תאריך ההתחלה'
        except ValueError:
            return 'צריך לבחור תאריך התחלה וסיום'
        settings['vacation'] = {'from': start, 'to': end, 'message': f.get('message', '').strip()[:2000] or VACATION_DEFAULT}
        save_json(config.SETTINGS_FILE, settings)
        return f'✓ מצב חופשה נשמר: {start[8:10]}/{start[5:7]} עד {end[8:10]}/{end[5:7]}. המענה יוצא בבדיקה השעתית, פעם אחת לכל אדם.'

    def post_template_add(self, f):
        name, text = f.get('name', '').strip()[:40], f.get('text', '').strip()[:3000]
        if not name or not text:
            return 'צריך שם ונוסח'
        settings = load_json(config.SETTINGS_FILE, {})
        tid = secrets.token_hex(4)
        settings['templates'] = reply_templates() + [{'id': tid, 'name': name, 'text': text}]
        save_json(config.SETTINGS_FILE, settings)
        saved = [n for n, data in f['_files'] if data]
        if saved:
            from mailbrief.features.replies import template_dir
            from mailbrief.util import safe_name
            os.makedirs(template_dir(tid), exist_ok=True)
            for n, data in f['_files']:
                if data:
                    with open(os.path.join(template_dir(tid), safe_name(n) or 'file'), 'wb') as out:
                        out.write(data)
        return f'✓ התבנית ״{name}״ נוספה' + (f' עם {len(saved)} קבצים' if saved else '')

    def post_template_delete(self, f):
        gone = next((t for t in reply_templates() if t['id'] == f.get('id')), None)
        if gone:
            undo.record('template', f'התבנית ״{gone["name"]}״ נמחקה', gone)
        settings = load_json(config.SETTINGS_FILE, {})
        settings['templates'] = [t for t in reply_templates() if t['id'] != f.get('id')]
        save_json(config.SETTINGS_FILE, settings)
        return 'התבנית נמחקה'

    def post_draft(self, f):
        template = next((t for t in reply_templates() if t['id'] == f.get('template')), None)
        if not template:
            return 'התבנית לא נמצאה'
        link = create_draft_reply(f.get('account', ''), f.get('message_id', ''), template['text'])
        return (link, None) if link else ('/today', None)

    def _wf_back(self, msg):
        return ('/automations?msg=' + quote(msg), None)

    def post_wf_add(self, f):
        name = f.get('name', '').strip()[:60]
        trigger = f.get('trigger') if f.get('trigger') in TRIGGERS else 'new_mail'
        conditions = [{'field': f[f'cf{i}'], 'op': f[f'co{i}'], 'value': f[f'cv{i}'].strip()}
                      for i in range(3) if f.get(f'cv{i}', '').strip() and f.get(f'cf{i}') in COND_FIELDS and f.get(f'co{i}') in COND_OPS]
        actions = [{'type': f[f'at{i}'], 'param': f.get(f'ap{i}', '').strip()} for i in range(3) if f.get(f'at{i}') in ACTIONS]
        if not name or not actions:
            return self._wf_back('צריך שם ולפחות פעולה אחת')
        for a in actions:
            if a['type'] in ('forward', 'webhook', 'draft_reply', 'auto_reply') and not a['param']:
                return self._wf_back(f'לפעולה ״{ACTIONS[a["type"]][0]}״ צריך למלא את השדה שלידה')
            if a['type'] == 'forward' and not re.fullmatch(r'[^@\s<>",;]+@[^@\s<>",;]+\.[^@\s<>",;]+', a['param']):
                return self._wf_back(f'הכתובת ״{a["param"]}״ לא נראית תקינה')
        if trigger == 'schedule':
            bad = [ACTIONS[a['type']][0] for a in actions if a['type'] not in SCHEDULE_ACTIONS]
            if bad:
                return self._wf_back(f'בתזמון אפשר רק: {", ".join(ACTIONS[k][0] for k in sorted(SCHEDULE_ACTIONS))} (לא: {", ".join(bad)})')
        wf = {'id': secrets.token_hex(4), 'name': name, 'enabled': True, 'trigger': trigger, 'conditions': conditions,
              'actions': actions, 'created': dt.datetime.now().astimezone().isoformat()}
        if trigger == 'waiting':
            wf['wait_days'] = max(1, min(30, int(f.get('wait_days') or 3)))
        if trigger == 'schedule':
            days = [int(d) for d in f['_lists'].get('day', []) if d.isdigit() and int(d) in dict((d, n) for n, d in WEEKDAYS)]
            wf['schedule'] = {'days': days or [6], 'hour': max(7, min(23, int(f.get('hour') or 9)))}
        save_json(config.WF_FILE, workflows() + [wf])
        warn = f' {g("שימי לב", "שים לב", "לתשומת לב")}: תשובה אוטומטית נשלחת לאנשים אמיתיים.' if any(a['type'] == 'auto_reply' for a in actions) else ''
        return self._wf_back(f'✓ האוטומציה ״{name}״ נשמרה ופעילה. אפשר ללחוץ 🧪 כדי לראות מה היא הייתה תופסת.{warn}')

    def post_wf_recipe(self, f):
        try:
            recipe = RECIPES[int(f.get('recipe', -1))]
        except (ValueError, IndexError):
            return self._wf_back('מתכון לא נמצא')
        wf = json.loads(json.dumps(recipe)) | {'id': secrets.token_hex(4), 'enabled': True,
                                               'created': dt.datetime.now().astimezone().isoformat()}
        save_json(config.WF_FILE, workflows() + [wf])
        return self._wf_back(f'✓ נוסף: ״{wf["name"]}״. אפשר לבדוק אותו עם 🧪 או להשבית.')

    def post_wf_toggle(self, f):
        items = workflows()
        for w in items:
            if w['id'] == f.get('id'):
                w['enabled'] = not w.get('enabled', True)
        save_json(config.WF_FILE, items)
        return self._wf_back('✓ עודכן')

    def post_wf_delete(self, f):
        save_json(config.WF_FILE, [w for w in workflows() if w['id'] != f.get('id')])
        return self._wf_back('האוטומציה נמחקה')

    def post_wf_test(self, f):
        wf = next((w for w in workflows() if w['id'] == f.get('id')), None)
        if not wf:
            return self._wf_back('האוטומציה לא נמצאה')
        if wf['trigger'] == 'schedule':        # a timed automation has nothing to "catch": run it once now
            accounts = load_json(config.ACCOUNTS_FILE, [])
            if not accounts:
                return self._wf_back('קודם צריך לחבר תיבה')
            results = [run_action(a, wf, accounts[0], schedule_context()) for a in wf['actions']]
            save_json(config.ACCOUNTS_FILE, accounts)
            log_run(wf, '🧪 הרצה ידנית', results)
            return self._wf_back('הורץ עכשיו: ' + ' · '.join(results))
        found, errors = test_workflow(wf)
        self._send(automations_page(test=(wf, found, errors)))
        return None

    def post_build_history(self, f):
        count, errors = build_history(30)
        return ('/stats', None) if not errors else f'נבנתה היסטוריה מ-{count} מיילים · ' + ' | '.join(errors)

    def post_set_city(self, f):
        if f.get('city') in CITIES:
            settings = load_json(config.SETTINGS_FILE, {})
            settings['city'] = f['city']
            save_json(config.SETTINGS_FILE, settings)
        return ('/today', None)

    def post_open_receipts(self, f):
        os.makedirs(config.RECEIPTS_DIR, exist_ok=True)
        os.startfile(config.RECEIPTS_DIR)
        return '📂 תיקיית הקבלות נפתחה'

    def post_import_receipts(self, f):
        if not load_json(config.ACCOUNTS_FILE, []):
            return 'קודם צריך לחבר תיבה'
        count, errors = import_receipts(90)
        return f'✓ יובאו {count} קבלות מ-90 הימים האחרונים' + (' · ' + ' | '.join(errors) if errors else '')

    def post_test_toast(self, f):
        status = notify.toast_status('📬 MailBrief — התראת ניסיון', ['ככה ייראו התראות על מייל דחוף או חריג.'], link())
        return {
            'submitted': '✓ ההתראה הועברה ל-Windows. אם היא לא מופיעה, בדקו את מרכז ההתראות ואת מצב ״נא לא להפריע״.',
            'disabled': '⚠️ לא נשלחה התראה: ההתראות כבויות בהגדרות MailBrief.',
            'stopped': '⚠️ לא נשלחה התראה: ההתראות הושהו ביציאה. פתחו שוב את MailBrief.',
            'holy_time': '⚠️ לא נשלחה התראה: MailBrief לא מציג התראות בשבת ובחג.',
            'paused': '⚠️ לא נשלחה התראה: MailBrief נמצא בהשהיה.',
            'quiet': '⚠️ לא נשלחה התראה: עכשיו שעות השקט שהוגדרו ב-MailBrief.',
            'unavailable': '⚠️ לא ניתן להעביר את ההתראה ל-Windows. בדקו שההתראות עבור MailBrief מופעלות בהגדרות Windows.',
        }[status]

    def post_check(self, f):
        only = f.get('only', '') or view.current_account()
        count = check_alerts(only=only or None)
        if only:
            return (f'✓ {only} נבדקה — ' + (f'{count} הודעות להתראה' if count else 'אין כרגע משהו דחוף או חריג'))
        return f'✓ נמצאו {count} הודעות חדשות להתראה' if count else '✓ נבדק — אין כרגע משהו דחוף או חריג'

    def post_quit(self, f):
        # The updater calls this endpoint without this field; it is not a user exit.
        stop_notifications = f.get('stop_notifications') == '1'
        if stop_notifications:
            notify.stop_until_opened()
        notice = ('ההתראות יישארו שקטות עד הפתיחה הבאה. ריצות מתוזמנות ממשיכות בשקט. '
                  if stop_notifications else 'הריצות המתוזמנות ממשיכות לעבוד. ')
        self._send(f'<!doctype html><html lang="he" dir="rtl"><head><meta charset="utf-8">{FONT}<style>{STYLE}</style></head>'
                   f'<body><main><h1>MailBrief נסגר 👋</h1><p class="muted">{notice}'
                   'לפתיחה מחדש: הקיצור MailBrief בשולחן העבודה.</p></main></body></html>')
        threading.Thread(target=self.server.shutdown, daemon=True).start()
        close_tray()
        window.quit_app()
        return None

    def post_setup(self, f):
        if f.get('action') == 'remove':
            setup.remove()
            return 'התזמונים הוסרו — MailBrief ירוץ רק כשפותחים אותו. אפשר להחזיר באותו כפתור.'
        setup.install()
        return '✓ התזמונים נרשמו: תדריך ביום ראשון 8:00, בדיקה כל שעה 7:00–23:00, ״היום שלי״ בכניסה ל-Windows'

    def post_pause(self, f):
        until = pause_for(f.get('mode', 'off'))
        return f'⏸️ האוטומציות וההתראות מושהות עד {until:%d/%m %H:%M}' if until else '▶️ ההשהיה בוטלה — הכול פועל כרגיל'


def _ensure_setup():
    try:
        setup.ensure()
    except Exception:
        with open(os.path.join(config.DATA, 'setup.log'), 'w', encoding='utf-8') as f:
            f.write(traceback.format_exc())


def allowed_hosts():
    ports = {config.PORT, config.NICE_PORT}
    hosts = {f'{h}:{p}' for h in ('127.0.0.1', 'localhost', config.NICE_HOST) for p in ports}
    return hosts | ({config.NICE_HOST} if config.NICE_PORT == 80 else set())


def parse_multipart(ctype, body):
    """Fields and files of a multipart form — with the standard email parser (the cgi module is gone since 3.13)."""
    import email
    from email import policy
    msg = email.message_from_bytes(b'Content-Type: ' + ctype.encode('latin-1') + b'\r\n\r\n' + body, policy=policy.HTTP)
    fields, files = {}, []
    for part in msg.iter_parts():
        name = part.get_param('name', header='content-disposition')
        filename = part.get_filename()
        data = part.get_payload(decode=True) or b''
        if filename:
            if data:
                files.append((filename, data))
        elif name:
            fields.setdefault(name, []).append(data.decode('utf-8', 'replace'))
    return fields, files


class LocalServer(ThreadingHTTPServer):
    """On Windows, SO_REUSEADDR lets a second program bind the same port — that is how two MailBriefs (and two icons
    next to the clock) could run at once. Exclusive binding makes the second attempt fail instead."""
    allow_reuse_address = False
    daemon_threads = True

    def server_bind(self):
        if hasattr(socket, 'SO_EXCLUSIVEADDRUSE'):
            self.socket.setsockopt(socket.SOL_SOCKET, socket.SO_EXCLUSIVEADDRUSE, 1)
        super().server_bind()


class LocalServer6(LocalServer):
    """The same on ::1. Browsers try *.localhost on IPv6 first — without this, another program listening there (a Node /
    Vite dev server, Docker, IIS) is what the MailBrief window shows."""
    address_family = socket.AF_INET6


INSTANCE = secrets.token_hex(8)         # answered at /_whoami, so start-up can tell this copy from any other program
NO_IPV6 = (10047, 10049)                # WSAEAFNOSUPPORT, WSAEADDRNOTAVAIL: IPv6 is off — browsers won't use ::1 either


def _answers(ip, port):
    """Does this very process answer on ip:port? (A socket bind can succeed while another program still gets the traffic.)"""
    import http.client
    try:
        conn = http.client.HTTPConnection(ip, port, timeout=3)
        conn.request('GET', '/_whoami', headers={'Host': f'127.0.0.1:{port}'})
        body = conn.getresponse().read()
        conn.close()
        return body.decode('ascii', 'replace') == INSTANCE
    except (OSError, http.client.HTTPException):
        return False


def _claim(port):
    """Listens on 127.0.0.1 and ::1. Returns (servers, ipv4_ok, ipv6_ok); the servers are already running.
    ipv6_ok is also True when the computer has no IPv6 (then nothing can be reached there)."""
    try:
        servers = [LocalServer(('127.0.0.1', port), Handler)]
    except OSError:
        return [], False, False
    no_ipv6 = False
    try:
        servers.append(LocalServer6(('::1', port), Handler))
    except OSError as exc:                       # taken by another program — unless the computer simply has no IPv6
        no_ipv6 = not socket.has_ipv6 or getattr(exc, 'winerror', None) in NO_IPV6
    for s in servers:
        s.worker = threading.Thread(target=s.serve_forever, daemon=True)
        s.worker.start()
    v6 = _answers('::1', port) if len(servers) == 2 else no_ipv6
    return servers, _answers('127.0.0.1', port), v6


def _release(servers):
    for s in servers:
        s.shutdown()
        s.server_close()


def _port_owner(port):
    """'node.exe' (or '') — the program listening on the port, for the message to the user."""
    try:
        out = subprocess.run(['netstat', '-ano', '-p', 'TCP'], capture_output=True, text=True, timeout=5,
                             creationflags=0x08000000).stdout
        out += subprocess.run(['netstat', '-ano', '-p', 'TCPv6'], capture_output=True, text=True, timeout=5,
                              creationflags=0x08000000).stdout
        pid = next(parts[-1] for parts in (line.split() for line in out.splitlines())
                   if len(parts) >= 5 and parts[1].endswith(f':{port}') and parts[3] == 'LISTENING' and parts[-1] != str(os.getpid()))
        task = subprocess.run(['tasklist', '/FI', f'PID eq {pid}', '/FO', 'CSV', '/NH'], capture_output=True, text=True,
                              timeout=5, creationflags=0x08000000).stdout
        return task.split('","')[0].strip('"\r\n ') if task.startswith('"') else f'PID {pid}'
    except (OSError, subprocess.SubprocessError, StopIteration):
        return ''


def _is_mailbrief(port):
    """An older MailBrief (without the single-instance mutex) answers /_show with 'ok' — and shows its window."""
    import urllib.request
    try:
        req = urllib.request.Request(f'http://127.0.0.1:{port}/_show', headers={'Host': f'127.0.0.1:{port}'})
        with urllib.request.urlopen(req, timeout=5) as resp:
            return resp.read() == b'ok'
    except Exception:
        return False


def _port_busy_message(port):
    owner = _port_owner(port)
    text = (f'תוכנה אחרת{" (" + owner + ")" if owner else ""} כבר משתמשת בכתובת של MailBrief (פורט {port}),\n'
            'ולכן MailBrief לא יכול להיפתח — אחרת החלון היה מציג את התוכנה ההיא.\n\n'
            'סגרו את התוכנה האחרת (או שנו לה את הפורט) ופתחו את MailBrief שוב.')
    try:
        ctypes.windll.user32.MessageBoxW(None, text, 'MailBrief', 0x30 | 0x80000 | 0x100000 | 0x40000)   # warning, RTL, top-most
    except Exception:
        pass


_INSTANCE = []      # keeps the mutex handle for the life of the process


def first_instance():
    """One MailBrief window/tray per Windows user: a named mutex, released automatically when the process ends."""
    try:
        kernel32 = ctypes.WinDLL('kernel32', use_last_error=True)
        kernel32.CreateMutexW.restype = ctypes.c_void_p
        handle = kernel32.CreateMutexW(None, False, 'Local\\MailBrief-app')
        already = ctypes.get_last_error() == 183          # ERROR_ALREADY_EXISTS
    except Exception:
        return True
    _INSTANCE.append(handle)
    return not already


def serve(start_page=''):
    os.makedirs(config.DATA, exist_ok=True)
    if not first_instance():                     # already running: ask it to show its window
        _show_running_copy(start_page)
        return
    from mailbrief.features.auto_update import launch_staged, schedule_check
    if launch_staged():
        return
    schedule_check()
    servers, v4, v6 = _claim(config.PORT)
    if not v4:                                   # the port is taken: an older copy is shown; another program never is
        _release(servers)
        if not _is_mailbrief(config.PORT):
            _port_busy_message(config.PORT)
        return
    nice, nice_v4, nice_v6 = _claim(config.NICE_PORT)     # the port-less address, only when port 80 is all ours
    if nice_v4 and nice_v6:
        servers += nice
        remember(config.NICE_PORT)
    else:
        _release(nice)
        remember(config.PORT, config.NICE_HOST if v6 else '127.0.0.1')
    threading.Thread(target=_ensure_setup, daemon=True).start()    # a new computer: scheduled runs + Start menu
    threading.Thread(target=_outbox_timer, daemon=True).start()
    live.start()                                 # 🔴 new mail shows up in the inbox page at once
    try:
        if window.available():                   # a real window (WebView2) on the main thread, the tray icon beside it
            threading.Thread(target=_tray_thread, daemon=True).start()
            window.run_app(link(start_page))
            close_tray()
        else:                                    # from source without pywebview: browser window + tray
            open_window(link(start_page))
            try:
                run_tray()                       # returns when the user picks "Exit"
            except Exception:
                _log_tray()
                servers[0].worker.join()         # no tray: keep serving until "⏻ Close" on the page
    finally:
        for s in servers:
            s.shutdown()


def _outbox_timer():
    import time
    while True:
        time.sleep(120)
        try:
            from mailbrief.features.auto_update import schedule_check
            schedule_check()
            live.start()                         # a mailbox connected since: watch it too
            if any(it['status'] == 'waiting' for it in outbox.outbox()):
                outbox.send_due()
            if snooze.snoozed():
                snooze.wake_due()
        except Exception:
            pass


def _log_tray():
    with open(os.path.join(config.DATA, 'tray.log'), 'w', encoding='utf-8') as f:
        f.write(traceback.format_exc())


def _tray_thread():
    try:
        run_tray(on_exit=window.quit_app)
    except Exception:
        _log_tray()


def _show_running_copy(start_page):
    import urllib.request
    try:
        req = urllib.request.Request(f'http://127.0.0.1:{config.PORT}/_show?page={quote(start_page)}',
                                     headers={'Host': f'127.0.0.1:{config.PORT}'})
        urllib.request.urlopen(req, timeout=5).read()
    except Exception:
        open_window(link(start_page))            # an older copy without /_show: at least open a window
