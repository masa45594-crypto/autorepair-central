"""AutoRepair central metering pilot. Python 3.11+, standard library only.
Not a production billing or payment entitlement system. Bind loopback behind TLS.
"""
import argparse, contextlib, hashlib, hmac, json, os, re, secrets, sqlite3, sys, threading, time
import urllib.error, urllib.request
from datetime import datetime, timedelta, timezone
from http.server import BaseHTTPRequestHandler, HTTPServer, ThreadingHTTPServer
from urllib.parse import urlparse, parse_qs
from stripe_draft import verify_webhook, create_checkout_session, create_portal_session, record_meter_event, create_subscription_item, update_subscription_item_quantity, delete_subscription_item
import mailer

class Invalid(Exception): pass
class Conflict(Exception): pass
class Unauthorized(Exception): pass

SIGNUP_PAGE_HTML="""<!doctype html><html lang="__LANG__"><head><meta charset="utf-8"><title>__TITLE__</title></head>
<body style="font-family:sans-serif;max-width:480px;margin:80px auto;text-align:center">
<h1>AutoRepair AI Hosting</h1>
<p>__NOTICE__</p>
<p style="font-size:15px;font-weight:700;color:#0a7d32;margin:14px 0 4px">__TRIAL__</p>
<p style="font-size:14px;color:#444">__PRICE__</p>
<p><input id="email" type="email" placeholder="__EMAIL_PLACEHOLDER__" style="width:100%;padding:8px;box-sizing:border-box;margin-bottom:12px"></p>
<p><button id="go" style="padding:10px 24px;font-size:16px">__BUTTON__</button>
<button id="free" style="padding:10px 24px;font-size:16px;background:#0a7d32;color:#fff;border:none">__FREE_BUTTON__</button></p>
<p id="err" style="color:#c00"></p>
<script>
document.getElementById('go').addEventListener('click',async function(){
  var btn=this;btn.disabled=true;document.getElementById('err').textContent='';
  try{
    var email=document.getElementById('email').value;
    var payload={locale:'__LOCALE__'}; if(email)payload.email=email;
    var res=await fetch('/v1/signup',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify(payload)});
    var data=await res.json();
    if(!res.ok||!data.url)throw new Error('failed');
    location.href=data.url;
  }catch(e){
    document.getElementById('err').textContent='__ERROR__';
    btn.disabled=false;
  }
});
document.getElementById('free').addEventListener('click',async function(){
  var btn=this;var err=document.getElementById('err');btn.disabled=true;err.textContent='';err.style.color='#c00';
  var olddl=document.getElementById('dl-link');if(olddl)olddl.remove();
  var email=document.getElementById('email').value.trim();
  if(!email){err.textContent='__EMAIL_REQUIRED__';btn.disabled=false;return;}
  if(!/^[^@\\s]{1,64}@[^@\\s]{1,190}\\.[^@\\s]{2,24}$/.test(email)){err.textContent='__EMAIL_INVALID__';btn.disabled=false;return;}
  try{
    var res=await fetch('/v1/signup/free',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify({email:email,locale:'__LOCALE__'})});
    var data=await res.json();
    if(!res.ok||!data.hub_token)throw new Error('failed');
    err.style.color='#0a7d32';
    err.textContent=data.email_delivered?'__FREE_SUCCESS_EMAIL__':'__FREE_SUCCESS_NO_EMAIL__';
    var dl=document.createElement('a');dl.id='dl-link';dl.href='https://raw.githubusercontent.com/masa45594-crypto/autorepair-central/main/autorepair-ai-hosting-beta-0.20.54-install.zip';dl.textContent='__DOWNLOAD__';dl.style.display='inline-block';dl.style.marginTop='8px';err.after(dl);
  }catch(e){
    err.style.color='#c00';
    err.textContent='__FREE_ERROR__';
    btn.disabled=false;
  }
});
</script>
</body></html>
"""

SIGNUP_COMPLETE_HTML="""<!doctype html><html lang="__LANG__"><head><meta charset="utf-8"><title>__TITLE__</title></head>
<body style="font-family:sans-serif;max-width:480px;margin:80px auto;text-align:center">
<h1>AutoRepair AI Hosting</h1>
<p style="font-size:15px;font-weight:700;color:#0a7d32;margin:14px 0 4px">__HEADLINE__</p>
<p style="font-size:14px;color:#444">__BODY__</p>
</body></html>
"""

def utc(): return datetime.now(timezone.utc).isoformat()
def digest(x): return hashlib.sha256(x.encode()).hexdigest()
def period_start(now,anchor_day):
    # Billing period anchored to the account's contract day (1-28, to stay valid in every month).
    dt=datetime.fromisoformat(now)
    y,m=(dt.year,dt.month) if dt.day>=anchor_day else ((dt.year,dt.month-1) if dt.month>1 else (dt.year-1,12))
    return f'{y:04d}-{m:02d}-{anchor_day:02d}'


def _resolve_invoice_period(store,obj,meta):
    """Resolve (account,month) for an invoice.* event.

    Metadata is preferred; when 'month' is absent (the Checkout Session that creates
    the subscription does not set it yet) fall back to the account's own anchor day
    plus the invoice period_start, so a paid invoice is still recorded instead of
    being silently skipped.
    """
    account=(meta.get('account') or '').strip()
    month=(meta.get('month') or '').strip()
    if not account:
        customer=obj.get('customer') or ''
        if isinstance(customer,str) and customer.startswith('cus_'):
            with store.db() as c:
                row=c.execute('SELECT id FROM accounts WHERE stripe_customer_id=?',(customer,)).fetchone()
            if row:account=row['id']
    if not account:return None,None,'no account (metadata missing and customer not linked)'
    if not month:
        start=obj.get('period_start')
        if isinstance(start,(int,float)) and start>0:
            with store.db() as c:
                row=c.execute('SELECT anchor_day FROM accounts WHERE id=?',(account,)).fetchone()
            if row:
                month=period_start(datetime.fromtimestamp(start,timezone.utc).isoformat(),row['anchor_day'])
    if not month:return account,None,'no month (metadata missing and no usable period_start)'
    return account,month,None

def _stripe_get(path,params,key,timeout=20):
    """Minimal read-only Stripe GET. Lives here rather than in stripe_draft so the reconciler
    needs no second file deployed; it never writes anything to Stripe."""
    import urllib.parse,urllib.request
    req=urllib.request.Request('https://api.stripe.com/v1/'+path+'?'+urllib.parse.urlencode(params),
        headers={'Authorization':'Bearer '+key},method='GET')
    with urllib.request.urlopen(req,timeout=timeout) as r:return json.load(r)

def backfill_account(store,account,key,apply=False,transport=None,limit=100,now=None):
    """Compare one account's paid Stripe invoices with our own payments table.

    Writes only when apply=True, and writes through record_payment() -- the same path the
    invoice.paid webhook uses -- so a webhook arriving later cannot double-count the month.
    The default is a dry run: the shell prints what it would do and changes nothing.
    """
    with store.db() as c:
        row=c.execute('SELECT stripe_customer_id,anchor_day FROM accounts WHERE id=?',(account,)).fetchone()
    if not row:raise Invalid('unknown account')
    customer=row['stripe_customer_id']
    if not customer:
        return {'account':account,'customer':None,'skipped':True,'reason':'no stripe customer linked','actions':[]}
    transport=transport or _stripe_get
    listing=transport('invoices',{'customer':customer,'status':'paid','limit':limit},key)
    actions=[]
    for inv in (listing.get('data') or []):
        if inv.get('status')!='paid':continue
        amount=inv.get('amount_paid');period=inv.get('period_start')
        if not isinstance(amount,int) or amount<=0:
            actions.append({'invoice':inv.get('id'),'action':'skip','reason':'nonpositive amount'});continue
        if not isinstance(period,(int,float)) or period<=0:
            actions.append({'invoice':inv.get('id'),'action':'skip','reason':'no period_start'});continue
        # Same rule the invoice.paid webhook uses: the account's own anchor day, applied to
        # the invoice's period_start, is what names the billing month.
        month=period_start(datetime.fromtimestamp(period,timezone.utc).isoformat(),row['anchor_day'])
        existing=store.payment_status(account,month)
        if existing and existing['status']=='paid' and existing['amount']==amount:
            actions.append({'invoice':inv.get('id'),'month':month,'amount':amount,'action':'already_recorded'});continue
        if not apply:
            actions.append({'invoice':inv.get('id'),'month':month,'amount':amount,'action':'would_record','previous':existing});continue
        store.record_payment(account,month,'paid',amount,now=now)
        actions.append({'invoice':inv.get('id'),'month':month,'amount':amount,'action':'recorded','previous':existing})
    return {'account':account,'customer':customer,'skipped':False,'actions':actions}

class Store:
    def __init__(self, path):
        self.path=path
        with self.db() as c:
            c.executescript('''
            CREATE TABLE IF NOT EXISTS accounts(id TEXT PRIMARY KEY, base INTEGER NOT NULL, unit INTEGER NOT NULL, anchor_day INTEGER NOT NULL DEFAULT 1, suspended TEXT NOT NULL DEFAULT '', suspend_reason TEXT NOT NULL DEFAULT '', spending_cap INTEGER NOT NULL DEFAULT 0, stripe_subscription_id TEXT NOT NULL DEFAULT '', stripe_subscription_item_id TEXT NOT NULL DEFAULT '', stripe_overage_item_id TEXT NOT NULL DEFAULT '', stripe_customer_id TEXT NOT NULL DEFAULT '', created TEXT NOT NULL);
            CREATE TABLE IF NOT EXISTS hubs(id TEXT PRIMARY KEY, account TEXT NOT NULL REFERENCES accounts(id), token_hash TEXT UNIQUE NOT NULL, sequence INTEGER NOT NULL DEFAULT 0, payload_hash TEXT NOT NULL DEFAULT '', updated TEXT NOT NULL DEFAULT '', revoked TEXT NOT NULL DEFAULT '');
            CREATE TABLE IF NOT EXISTS sites(hub TEXT NOT NULL REFERENCES hubs(id), site TEXT NOT NULL, PRIMARY KEY(hub,site));
            CREATE TABLE IF NOT EXISTS months(account TEXT NOT NULL, month TEXT NOT NULL, peak INTEGER NOT NULL, base INTEGER NOT NULL, unit INTEGER NOT NULL, PRIMARY KEY(account,month));
            CREATE TABLE IF NOT EXISTS events(id INTEGER PRIMARY KEY, hub TEXT NOT NULL, sequence INTEGER NOT NULL, digest TEXT NOT NULL, received TEXT NOT NULL, count INTEGER NOT NULL, UNIQUE(hub,sequence));
            CREATE TABLE IF NOT EXISTS stripe_events(id TEXT PRIMARY KEY, type TEXT NOT NULL, received TEXT NOT NULL, payload TEXT NOT NULL);
            CREATE TABLE IF NOT EXISTS audit_log(id INTEGER PRIMARY KEY, at TEXT NOT NULL, actor TEXT NOT NULL, action TEXT NOT NULL, detail TEXT NOT NULL DEFAULT '');
            CREATE TABLE IF NOT EXISTS payments(account TEXT NOT NULL REFERENCES accounts(id), month TEXT NOT NULL, status TEXT NOT NULL, amount INTEGER, recorded_at TEXT NOT NULL, PRIMARY KEY(account,month));
            CREATE TABLE IF NOT EXISTS management_tokens(account TEXT PRIMARY KEY REFERENCES accounts(id), token_hash TEXT UNIQUE NOT NULL, stripe_customer TEXT NOT NULL, created TEXT NOT NULL);
            CREATE TABLE IF NOT EXISTS reconciliation_runs(id INTEGER PRIMARY KEY, started TEXT NOT NULL, finished TEXT NOT NULL, mode TEXT NOT NULL, apply INTEGER NOT NULL, accounts INTEGER NOT NULL, recorded INTEGER NOT NULL, detail TEXT NOT NULL);
            ''')
            # Migrations for databases created before these columns existed.
            try: c.execute('ALTER TABLE accounts ADD COLUMN anchor_day INTEGER NOT NULL DEFAULT 1')
            except sqlite3.OperationalError: pass
            try: c.execute("ALTER TABLE hubs ADD COLUMN revoked TEXT NOT NULL DEFAULT ''")
            except sqlite3.OperationalError: pass
            try: c.execute("ALTER TABLE accounts ADD COLUMN suspended TEXT NOT NULL DEFAULT ''")
            except sqlite3.OperationalError: pass
            try: c.execute("ALTER TABLE accounts ADD COLUMN suspend_reason TEXT NOT NULL DEFAULT ''")
            except sqlite3.OperationalError: pass
            try: c.execute('ALTER TABLE accounts ADD COLUMN spending_cap INTEGER NOT NULL DEFAULT 0')
            except sqlite3.OperationalError: pass
            migrate_pricing_to_usd_cents(c)
            try: c.execute("ALTER TABLE accounts ADD COLUMN stripe_subscription_id TEXT NOT NULL DEFAULT ''")
            except sqlite3.OperationalError: pass
            try: c.execute("ALTER TABLE accounts ADD COLUMN stripe_subscription_item_id TEXT NOT NULL DEFAULT ''")
            except sqlite3.OperationalError: pass
            try: c.execute("ALTER TABLE accounts ADD COLUMN stripe_overage_item_id TEXT NOT NULL DEFAULT ''")
            except sqlite3.OperationalError: pass
            try: c.execute("ALTER TABLE accounts ADD COLUMN stripe_customer_id TEXT NOT NULL DEFAULT ''")
            except sqlite3.OperationalError: pass
            try: c.execute("ALTER TABLE accounts ADD COLUMN last_webhook_type TEXT NOT NULL DEFAULT ''")
            except sqlite3.OperationalError: pass
            try: c.execute("ALTER TABLE accounts ADD COLUMN last_webhook_at TEXT NOT NULL DEFAULT ''")
            except sqlite3.OperationalError: pass
            # payments was created without a foreign key in earlier releases and SQLite cannot
            # add one in place, so rebuild the table once (rows whose account no longer exists
            # are dropped first, so the rebuilt table's constraint holds).
            row=c.execute("SELECT sql FROM sqlite_master WHERE type='table' AND name='payments'").fetchone()
            if row and 'REFERENCES' not in (row[0] or ''):
                c.execute("CREATE TABLE IF NOT EXISTS payments_orphans(account TEXT NOT NULL, month TEXT NOT NULL, status TEXT NOT NULL, amount INTEGER, recorded_at TEXT NOT NULL, moved_at TEXT NOT NULL)")
                c.execute("INSERT INTO payments_orphans(account,month,status,amount,recorded_at,moved_at) SELECT account,month,status,amount,recorded_at,? FROM payments WHERE account NOT IN (SELECT id FROM accounts)",(utc(),))
                c.execute('DELETE FROM payments WHERE account NOT IN (SELECT id FROM accounts)')
                c.execute("CREATE TABLE payments_fk(account TEXT NOT NULL REFERENCES accounts(id), month TEXT NOT NULL, status TEXT NOT NULL, amount INTEGER, recorded_at TEXT NOT NULL, PRIMARY KEY(account,month))")
                c.execute('INSERT INTO payments_fk SELECT account,month,status,amount,recorded_at FROM payments')
                c.execute('DROP TABLE payments')
                c.execute('ALTER TABLE payments_fk RENAME TO payments')
    @contextlib.contextmanager
    def db(self):
        c=sqlite3.connect(self.path,timeout=15,isolation_level=None);c.row_factory=sqlite3.Row
        # WAL survives a process crash mid-write without corrupting the file (unlike the
        # default rollback journal on some filesystems); NORMAL is the safe pairing for WAL.
        c.execute('PRAGMA journal_mode=WAL');c.execute('PRAGMA synchronous=NORMAL')
        c.execute('PRAGMA foreign_keys=ON')
        try:
            c.execute('BEGIN IMMEDIATE');yield c;c.commit()
        except BaseException: c.rollback();raise
        finally:c.close()
    def backup(self,target):
        # Uses SQLite's own online backup API so this is safe to run against a live server
        # (unlike copying the file directly, which can capture a half-written page).
        src=sqlite3.connect(self.path)
        try:
            dest=sqlite3.connect(target)
            try: src.backup(dest)
            finally: dest.close()
        finally: src.close()
    def check(self):
        with self.db() as c:
            return c.execute('PRAGMA integrity_check').fetchone()[0]
    def record_stripe_event(self,event,now=None):
        """Durably record an already-verified Stripe webhook event, once. Returns False for a
        duplicate delivery (Stripe retries at-least-once) so callers can skip reprocessing.
        Recording is all this does for now; no event type triggers any account action yet."""
        eid=event.get('id');etype=event.get('type')
        if not isinstance(eid,str) or not eid or not isinstance(etype,str) or not etype:raise Invalid('event missing id/type')
        with self.db() as c:
            cur=c.execute('INSERT OR IGNORE INTO stripe_events(id,type,received,payload) VALUES(?,?,?,?)',(eid,etype,now or utc(),json.dumps(event)))
            return cur.rowcount==1
    # ---- audit trail (who did what, when) ---------------------------------
    def audit(self,actor,action,detail=''):
        """Append one audit row. Never raises: an audit failure must not fail a request."""
        try:
            with self.db() as c:
                c.execute('INSERT INTO audit_log(at,actor,action,detail) VALUES(?,?,?,?)',
                          (utc(),str(actor)[:32],str(action)[:64],str(detail)[:500]))
        except Exception:pass
    def audit_tail(self,limit=50):
        with self.db() as c:
            rows=c.execute('SELECT at,actor,action,detail FROM audit_log ORDER BY id DESC LIMIT ?',
                           (max(1,int(limit)),)).fetchall()
        return [{'at':r[0],'actor':r[1],'action':r[2],'detail':r[3]} for r in rows]
    # ---- refunds ----------------------------------------------------------
    def account_by_customer(self,customer):
        with self.db() as c:
            r=c.execute('SELECT id FROM accounts WHERE stripe_customer_id=?',(customer,)).fetchone()
        return r[0] if r else None
    def refund_payment(self,account,month,amount,now=None):
        """Reverse a recorded payment idempotently.

        A refund is money going back, not a payment: it never unsuspends an account and
        never deletes the row, so the month keeps a 'refunded' record that reconciliation
        can still see. Re-delivered Stripe events hit the already_refunded branch.
        """
        now=now or utc()
        with self.db() as c:
            r=c.execute('SELECT status,amount FROM payments WHERE account=? AND month=?',(account,month)).fetchone()
            if not r:
                return {'action':'refund_without_payment','account':account,'month':month,'amount':amount}
            if r[0]=='refunded':
                return {'action':'already_refunded','account':account,'month':month,'amount':r[1]}
            c.execute("UPDATE payments SET status='refunded', amount=?, recorded_at=? WHERE account=? AND month=?",
                      (amount,now,account,month))
        return {'action':'refunded','account':account,'month':month,'amount':amount}

    def record_payment(self,account,month,status,amount,now=None):
        # Recording only: no automatic reaction (e.g. auto-suspend on failure) is wired up.
        # Refund rules and any failure-triggered action are deliberately still manual.
        if status not in ('paid','failed'):raise Invalid('invalid payment status')
        with self.db() as c:
            # Explicit check: the new foreign key also blocks this, but a raw IntegrityError
            # would be reported as the unrelated "hub already provisioned" skip.
            if not c.execute('SELECT 1 FROM accounts WHERE id=?',(account,)).fetchone():raise Invalid('unknown account')
            c.execute('''INSERT INTO payments(account,month,status,amount,recorded_at) VALUES(?,?,?,?,?)
                         ON CONFLICT(account,month) DO UPDATE SET status=excluded.status,amount=excluded.amount,recorded_at=excluded.recorded_at''',
                      (account,month,status,amount,now or utc()))
    def payment_status(self,account,month):
        with self.db() as c:
            row=c.execute('SELECT * FROM payments WHERE account=? AND month=?',(account,month)).fetchone()
            return dict(row) if row else None
    def account_ids(self):
        with self.db() as c:return [r['id'] for r in c.execute('SELECT id FROM accounts ORDER BY id').fetchall()]
    def latest_month(self):
        with self.db() as c:
            r=c.execute('SELECT month FROM months ORDER BY month DESC LIMIT 1').fetchone()
        return r['month'] if r else None
    def reconcile_month(self,month):
        """Read-only: for every account, put the peak we observed against the payment we
        recorded for one billing month, and say whether the two agree."""
        with self.db() as c:
            rows=c.execute("SELECT a.id AS account,m.peak,m.base,m.unit,p.status,p.amount "
                           "FROM accounts a "
                           "LEFT JOIN months m ON m.account=a.id AND m.month=? "
                           "LEFT JOIN payments p ON p.account=a.id AND p.month=? "
                           "ORDER BY a.id",(month,month)).fetchall()
        out=[]
        for r in rows:
            # Compared in USD cents, against Stripe's own amount: only sites above the
            # plan's included allowance are charged, so a peak inside the allowance
            # expects the base price alone.
            if r['peak'] is None:billable_sites=None;expected=None
            else:billable_sites,expected=billing_amounts(r['base'],r['unit'],r['peak'],included_sites())
            if r['peak'] is None and r['amount'] is None:state='no_observation'
            elif r['amount'] is None:state='missing_payment'
            elif r['status']!='paid':state='unpaid'
            elif expected is not None and r['amount']!=expected:state='amount_mismatch'
            else:state='ok'
            out.append({'account':r['account'],'peak':r['peak'],'billable_sites':billable_sites,
                        'expected_usd_cents':expected,'expected_yen':(None if expected is None else cents_to_yen(expected)),
                        'recorded_status':r['status'],'recorded_usd_cents':r['amount'],'state':state})
        return out
    def record_reconciliation(self,started,mode,apply,accounts,recorded,detail,now=None):
        """Audit trail: one row per reconcile run, so a monthly gap stays visible afterwards."""
        with self.db() as c:
            c.execute('INSERT INTO reconciliation_runs(started,finished,mode,apply,accounts,recorded,detail) VALUES(?,?,?,?,?,?,?)',
                      (started,now or utc(),mode,1 if apply else 0,accounts,recorded,detail))
    def reconciliation_runs(self,limit=20):
        with self.db() as c:
            rows=c.execute('SELECT * FROM reconciliation_runs ORDER BY id DESC LIMIT ?',(limit,)).fetchall()
        return [dict(r) for r in rows]
    def issue_management_token(self,account,stripe_customer,now=None):
        # One live token per account (re-issuing replaces the previous one, so an old link
        # a customer forwarded or lost stops working once a new one is issued).
        token=secrets.token_hex(32)
        with self.db() as c:
            if not c.execute('SELECT 1 FROM accounts WHERE id=?',(account,)).fetchone():raise Invalid('unknown account')
            c.execute('''INSERT INTO management_tokens(account,token_hash,stripe_customer,created) VALUES(?,?,?,?)
                         ON CONFLICT(account) DO UPDATE SET token_hash=excluded.token_hash,stripe_customer=excluded.stripe_customer,created=excluded.created''',
                      (account,digest(token),stripe_customer,now or utc()))
        return token
    def auth_manage_or_hub(self,c,token):
        """Accept either the account's management token (the billing-link credential) or any
        hub token belonging to that account (what the WordPress site itself stores). Returns
        the account id. The hub-token path exists so the self-service screen can list, revoke
        and issue hubs without the operator opening the Render shell; it can never reach
        another account's rows because the hub row itself carries the account."""
        if isinstance(token,str) and re.fullmatch('[a-f0-9]{64}',token):
            row=c.execute('SELECT account FROM management_tokens WHERE token_hash=?',(digest(token),)).fetchone()
            if row:return row['account']
        h=self.auth(c,token)
        return h['account']
    def auth_management(self,c,token):
        if not isinstance(token,str) or not re.fullmatch('[a-f0-9]{64}',token):raise Unauthorized()
        row=c.execute('SELECT * FROM management_tokens WHERE token_hash=?',(digest(token),)).fetchone()
        if not row:raise Unauthorized()
        return row
    def set_stripe_subscription(self,account,subscription_id,item_id,customer_id=None,now=None):
        # Recorded once at subscription creation so an existing hub's own status/portal shim
        # (see handler()) knows which customer and subscription to ask Stripe about later.
        if not re.fullmatch(r'sub_[A-Za-z0-9]+',subscription_id):raise Invalid('invalid stripe subscription id')
        if not re.fullmatch(r'si_[A-Za-z0-9]+',item_id):raise Invalid('invalid stripe subscription item id')
        if customer_id is not None and not re.fullmatch(r'cus_[A-Za-z0-9]+',customer_id):raise Invalid('invalid stripe customer id')
        with self.db() as c:
            row=c.execute('SELECT stripe_customer_id FROM accounts WHERE id=?',(account,)).fetchone()
            if not row:raise Invalid('unknown account')
            c.execute('UPDATE accounts SET stripe_subscription_id=?,stripe_subscription_item_id=?,stripe_customer_id=? WHERE id=?',
                      (subscription_id,item_id,customer_id or row['stripe_customer_id'],account))
    def set_stripe_customer(self,account,customer_id):
        """Persist the Checkout customer as soon as it exists.

        Checkout and subscription webhooks can arrive in either order.  Meter events only
        need the customer ID, so do not wait for a subscription-item webhook.
        """
        if not re.fullmatch(r'cus_[A-Za-z0-9]+',customer_id):raise Invalid('invalid stripe customer id')
        with self.db() as c:
            if not c.execute('SELECT 1 FROM accounts WHERE id=?',(account,)).fetchone():raise Invalid('unknown account')
            c.execute('UPDATE accounts SET stripe_customer_id=? WHERE id=?',(customer_id,account))
    def stripe_subscription_item(self,account):
        with self.db() as c:
            row=c.execute('SELECT stripe_subscription_item_id FROM accounts WHERE id=?',(account,)).fetchone()
            return row['stripe_subscription_item_id'] or None if row else None
    def stripe_overage_item(self,account):
        with self.db() as c:
            row=c.execute('SELECT stripe_overage_item_id FROM accounts WHERE id=?',(account,)).fetchone()
            return row['stripe_overage_item_id'] or None if row else None
    def set_stripe_overage_item(self,account,item_id):
        if item_id is not None and not re.fullmatch(r'si_[A-Za-z0-9]+',item_id):raise Invalid('invalid stripe subscription item id')
        with self.db() as c:
            if not c.execute('SELECT 1 FROM accounts WHERE id=?',(account,)).fetchone():raise Invalid('unknown account')
            c.execute('UPDATE accounts SET stripe_overage_item_id=? WHERE id=?',(item_id or '',account))
    def record_webhook(self,account,etype,now=None):
        """Best-effort marker of 'this account has actually received a verified webhook',
        for the WordPress-side contract-check screen. A no-op (0 rows) if the account
        doesn't exist yet -- callers only invoke this once the account is guaranteed to
        exist (see handle_stripe_event)."""
        with self.db() as c:
            c.execute('UPDATE accounts SET last_webhook_type=?,last_webhook_at=? WHERE id=?',(etype,now or utc(),account))
    def webhook_state(self,account):
        with self.db() as c:
            row=c.execute('SELECT last_webhook_type,last_webhook_at FROM accounts WHERE id=?',(account,)).fetchone()
            if not row:raise Invalid('unknown account')
            return {'last_webhook_type':row['last_webhook_type'] or None,'last_webhook_at':row['last_webhook_at'] or None}
    def stale_webhook_accounts(self,threshold_hours=48,now=None):
        """Accounts whose last verified webhook is older than threshold_hours, or that never
        received one. Lets the alert command notice a broken Stripe webhook before the next
        invoice silently goes unrecorded."""
        now=now or utc()
        cut=(datetime.fromisoformat(now)-timedelta(hours=threshold_hours)).isoformat()
        with self.db() as c:
            rows=c.execute("SELECT id,last_webhook_type,last_webhook_at FROM accounts WHERE last_webhook_at='' OR last_webhook_at<? ORDER BY id",(cut,)).fetchall()
            return [{'account':r['id'],'last_webhook_type':r['last_webhook_type'] or None,'last_webhook_at':r['last_webhook_at'] or None} for r in rows]
    def list_hubs(self,account,now=None):
        """Every hub of one account, for the WordPress self-service screen: site count,
        last sync time, whether it is revoked, and whether it has gone stale (no snapshot
        for two hours, the same threshold result() reports as stale_hubs)."""
        now=now or utc()
        cut=(datetime.fromisoformat(now)-timedelta(hours=2)).isoformat()
        with self.db() as c:
            rows=c.execute("SELECT h.id,h.sequence,h.updated,h.revoked,"
                           "(SELECT COUNT(*) FROM sites s WHERE s.hub=h.id) AS sites "
                           "FROM hubs h WHERE h.account=? ORDER BY h.id",(account,)).fetchall()
            return [{'hub':r['id'],'sequence':r['sequence'],'updated':r['updated'] or None,
                     'revoked':bool(r['revoked']),'revoked_at':r['revoked'] or None,
                     'sites':r['sites'],
                     'stale':(not r['revoked']) and ((not r['updated']) or r['updated']<cut)}
                    for r in rows]
    def revoke_owned(self,account,hub,now=None):
        """Revoke a hub only when it belongs to this account. A management token must never
        be able to disable another account's hub."""
        with self.db() as c:
            row=c.execute('SELECT account FROM hubs WHERE id=?',(hub,)).fetchone()
            if not row or row['account']!=account:raise Invalid('unknown hub')
        self.revoke(hub,now)
    def stripe_account_state(self,account):
        # subscription_id/customer_id on file for this account, if any -- used by the
        # existing-hub self-upgrade shim (see handler()) to re-check live Stripe status and
        # open a portal session without needing a management token or new signup.
        with self.db() as c:
            row=c.execute('SELECT stripe_subscription_id,stripe_customer_id FROM accounts WHERE id=?',(account,)).fetchone()
            if not row:raise Invalid('unknown account')
            return {'subscription_id':row['stripe_subscription_id'] or None,'customer_id':row['stripe_customer_id'] or None}
    def set_spending_cap(self,account,cap):
        # Warning-only: this never blocks usage or new site registrations (see result()).
        if type(cap) is not int or cap<0:raise Invalid('spending_cap must be a nonnegative integer (0 disables it)')
        with self.db() as c:
            if not c.execute('SELECT 1 FROM accounts WHERE id=?',(account,)).fetchone():raise Invalid('unknown account')
            c.execute('UPDATE accounts SET spending_cap=? WHERE id=?',(cap,account))
    def issue_additional_hub(self,account):
        # Self-service hub add for an existing, already-verified (via management token)
        # account: pricing is always inherited from the account, never chosen by the caller.
        with self.db() as c:
            acc=c.execute('SELECT base,unit,anchor_day,suspended FROM accounts WHERE id=?',(account,)).fetchone()
            if not acc:raise Invalid('unknown account')
            if acc['suspended']:raise Invalid('account is suspended; contact support to add hubs')
            # Cheap abuse cap, not a real capacity limit: nothing about this project's
            # architecture caps hubs-per-account otherwise.
            if c.execute('SELECT COUNT(*) FROM hubs WHERE account=?',(account,)).fetchone()[0]>=50:
                raise Invalid('hub limit reached for this account; contact support')
        hub='hub-'+secrets.token_hex(8)
        token=self.provision(account,hub,acc['base'],acc['unit'],acc['anchor_day'])
        return hub,token
    def provision(self,account,hub,base=None,unit=None,anchor_day=None,now=None):
        # Defaults come from the environment so a Stripe price change never needs a code edit.
        base=price_base_usd_cents() if base is None else base
        unit=price_unit_usd_cents() if unit is None else unit
        if not all(re.fullmatch(r'[a-z0-9_-]{1,64}',x) for x in (account,hub)):raise Invalid('invalid account or hub ID')
        if type(base) is not int or type(unit) is not int or min(base,unit)<0:raise Invalid('invalid pricing')
        now=now or utc()
        # Default anchor is this account's first contract date; capped at 28 so every month has that day.
        if anchor_day is None:anchor_day=min(datetime.fromisoformat(now).day,28)
        if type(anchor_day) is not int or not 1<=anchor_day<=28:raise Invalid('anchor_day must be between 1 and 28')
        token=secrets.token_hex(32)
        with self.db() as c:
            c.execute('INSERT OR IGNORE INTO accounts(id,base,unit,anchor_day,created) VALUES(?,?,?,?,?)',(account,base,unit,anchor_day,now))
            price=c.execute('SELECT base,unit,anchor_day FROM accounts WHERE id=?',(account,)).fetchone()
            if tuple(price)!=(base,unit,anchor_day):raise Conflict('existing account pricing differs')
            c.execute('INSERT INTO hubs(id,account,token_hash) VALUES(?,?,?)',(hub,account,digest(token)))
        return token
    def hub_provisioned(self,account,hub):
        """True once provision() has recorded this exact account/hub pair -- the same
        accounts/hubs tables checkout.session.completed writes to. Used by
        /signup/complete as a best-effort check that a Checkout Session's metadata
        actually turned into a real registration, not as a hard gate (see the handler)."""
        with self.db() as c:
            return bool(c.execute('SELECT 1 FROM hubs WHERE id=? AND account=?',(hub,account)).fetchone())
    def auth(self,c,token):
        if not isinstance(token,str) or not re.fullmatch('[a-f0-9]{64}',token):raise Unauthorized()
        h=c.execute('SELECT * FROM hubs WHERE token_hash=?',(digest(token),)).fetchone()
        if not h or h['revoked']:raise Unauthorized()
        a=c.execute('SELECT suspended FROM accounts WHERE id=?',(h['account'],)).fetchone()
        if a['suspended']:raise Unauthorized()
        return h
    def revoke(self,hub,now=None):
        with self.db() as c:
            if not c.execute('SELECT 1 FROM hubs WHERE id=?',(hub,)).fetchone():raise Invalid('unknown hub')
            c.execute('UPDATE hubs SET revoked=? WHERE id=?',(now or utc(),hub))
    def suspend(self,account,now=None,reason='manual'):
        # Freezes an account: existing site counts are kept as-is (billing is unaffected),
        # but every hub under it is denied sync/status until unsuspend() is called.
        # reason is recorded so an automatic unsuspend (see handle_stripe_event's
        # invoice.paid handling) only ever reverses its own automatic suspend, never a
        # manual one an operator put in place for an unrelated reason (e.g. abuse).
        if not isinstance(reason,str) or not reason:raise Invalid('a suspend reason is required')
        with self.db() as c:
            if not c.execute('SELECT 1 FROM accounts WHERE id=?',(account,)).fetchone():raise Invalid('unknown account')
            c.execute('UPDATE accounts SET suspended=?,suspend_reason=? WHERE id=?',(now or utc(),reason,account))
    def unsuspend(self,account):
        with self.db() as c:
            if not c.execute('SELECT 1 FROM accounts WHERE id=?',(account,)).fetchone():raise Invalid('unknown account')
            c.execute("UPDATE accounts SET suspended='',suspend_reason='' WHERE id=?",(account,))
    def count(self,c,account):
        # Revoked hubs stop counting immediately; their past observed peaks are not rewritten.
        return c.execute("SELECT COUNT(DISTINCT s.site) FROM sites s JOIN hubs h ON h.id=s.hub WHERE h.account=? AND h.revoked=''",(account,)).fetchone()[0]
    def observe(self,c,account,now):
        # Only observed periods are materialized; no invented historical usage.
        a=c.execute('SELECT * FROM accounts WHERE id=?',(account,)).fetchone()
        month=period_start(now,a['anchor_day']);n=self.count(c,account)
        c.execute('INSERT OR IGNORE INTO months VALUES(?,?,?,?,?)',(account,month,n,a['base'],a['unit']))
        c.execute('UPDATE months SET peak=MAX(peak,?) WHERE account=? AND month=?',(n,account,month))
        return month
    def result(self,c,h,now):
        period=self.observe(c,h['account'],now)
        m=c.execute('SELECT * FROM months WHERE account=? AND month=?',(h['account'],period)).fetchone()
        stale=c.execute("SELECT COUNT(*) FROM hubs WHERE account=? AND revoked='' AND (updated='' OR updated<?)",(h['account'],datetime.fromtimestamp(datetime.fromisoformat(now).timestamp()-7200,timezone.utc).isoformat())).fetchone()[0]
        cap=c.execute('SELECT spending_cap FROM accounts WHERE id=?',(h['account'],)).fetchone()['spending_cap']
        # The charge is computed in USD cents -- what Stripe actually stores -- and yen is
        # derived for display, so the two can never drift apart by an exchange rate.
        included=included_sites()
        billable_sites,estimate_cents=billing_amounts(m['base'],m['unit'],m['peak'],included)
        base_yen,unit_yen=cents_to_yen(m['base']),cents_to_yen(m['unit'])
        # Yen must follow the same basis as the charge: only the excess sites above the
        # plan's allowance are billed, so multiplying the unit price by the whole peak
        # (which the base price already covers up to `included`) would show a total the
        # customer is never charged. The authoritative figures stay in USD cents.
        estimate_yen=base_yen+unit_yen*billable_sites
        current=self.count(c,h['account'])
        # Warning only: a cap never blocks new site registrations or usage (see README).
        return dict(mode='pilot',month=period,current=current,peak=m['peak'],currency='usd',base_usd_cents=m['base'],unit_usd_cents=m['unit'],estimate_usd_cents=estimate_cents,billable_sites=billable_sites,included_sites=included,fx_rate_usd_jpy=usd_jpy_rate(),base_yen=base_yen,unit_yen=unit_yen,estimate_yen=estimate_yen,stale_hubs=stale,sequence=h['sequence'],observed_at=now,billable=False,spending_cap_yen=cap,over_spending_cap=bool(cap) and estimate_yen>cap,overage_sites=max(0,current-included))
    def status(self,token,now=None):
        now=now or utc()
        with self.db() as c:
            h=self.auth(c,token)
            # An authenticated read proves this hub is alive. When it had already gone stale
            # (no snapshot for two hours) refresh the liveness stamp so the operator's
            # "unsynced hub" warning clears. A hub that never contacts us stays stale, so the
            # alarm still works; only a live hub is refreshed, and no snapshot is invented.
            if not h['revoked'] and (not h['updated'] or h['updated']<datetime.fromtimestamp(datetime.fromisoformat(now).timestamp()-7200,timezone.utc).isoformat()):
                c.execute('UPDATE hubs SET updated=? WHERE id=?',(now,h['id']))
                h=c.execute('SELECT * FROM hubs WHERE id=?',(h['id'],)).fetchone()
            return self.result(c,h,now)
    def snapshot(self,token,data,now=None):
        now=now or utc()
        if not isinstance(data,dict) or set(data)!={'sequence','sites'}:raise Invalid('expected sequence and sites only')
        seq=data['sequence'];sites=data['sites']
        if type(seq) is not int or not 1<=seq<=9007199254740991:raise Invalid('invalid sequence')
        if not isinstance(sites,list) or len(sites)>100000 or any(not isinstance(s,str) or not re.fullmatch('[a-f0-9]{64}',s) for s in sites):raise Invalid('invalid sites')
        if len(set(sites))!=len(sites):raise Invalid('duplicate site ID')
        body=digest(json.dumps(sorted(sites),separators=(',',':')))
        with self.db() as c:
            h=self.auth(c,token)
            if seq<h['sequence'] or (seq==h['sequence'] and body!=h['payload_hash']):raise Conflict('stale or conflicting sequence')
            if seq==h['sequence']:return self.result(c,h,now)
            # Count existing registrations before removals at a billing-period boundary.
            self.observe(c,h['account'],now)
            c.execute('DELETE FROM sites WHERE hub=?',(h['id'],))
            c.executemany('INSERT INTO sites VALUES(?,?)',((h['id'],s) for s in sites))
            c.execute('UPDATE hubs SET sequence=?,payload_hash=?,updated=? WHERE id=?',(seq,body,now,h['id']))
            c.execute('INSERT INTO events(hub,sequence,digest,received,count) VALUES(?,?,?,?,?)',(h['id'],seq,body,now,len(sites)))
            h=c.execute('SELECT * FROM hubs WHERE id=?',(h['id'],)).fetchone()
            return self.result(c,h,now)
    def export(self,account,month,now=None,force=False):
        if not re.fullmatch(r'\d{4}-\d{2}-\d{2}',month):raise Invalid('invalid period; use the period start date (YYYY-MM-DD) shown in observation results')
        now=now or utc()
        y,m,d=(int(x) for x in month.split('-'));y,m=(y,m+1) if m<12 else (y+1,1)
        end=f'{y:04d}-{m:02d}-{d:02d}T00:00:00+00:00'
        with self.db() as c:
            row=c.execute('SELECT * FROM months WHERE account=? AND month=?',(account,month)).fetchone()
            if not row:raise Invalid('no observations for period')
            # A hub that hasn't reported since the period ended may still be holding
            # data for it; only trust the peak once it has, or once the grace period lapses.
            unsynced=c.execute("SELECT COUNT(*) FROM hubs WHERE account=? AND revoked='' AND (updated='' OR updated<?)",(account,end)).fetchone()[0]
            grace_hours=(datetime.fromisoformat(now)-datetime.fromisoformat(end)).total_seconds()/3600
            if unsynced and grace_hours<72 and not force:raise Invalid(f'{unsynced} hub(s) have not reported since this period ended at {end}; wait until 72h after that, or pass force=True to accept the risk')
            r=dict(row);_bill,_cents=billing_amounts(r['base'],r['unit'],r['peak'],included_sites());r.update(mode='pilot',currency='usd',base_usd_cents=r['base'],unit_usd_cents=r['unit'],estimate_usd_cents=_cents,billable_sites=_bill,included_sites=included_sites(),base_yen=cents_to_yen(r['base']),unit_yen=cents_to_yen(r['unit']),estimate_yen=cents_to_yen(r['base'])+cents_to_yen(r['unit'])*_bill,amount_yen=cents_to_yen(r['base'])+cents_to_yen(r['unit'])*_bill,billable=False,unsynced_hubs=unsynced)
            return r

def _base_subscription_item_id(items):
    """Pick the $29 base-plan item from a Stripe subscription."""
    if not items:return None
    price_id=os.environ.get('STRIPE_PRICE_ID','')
    matched=next((it for it in items if price_id and (it.get('price') or {}).get('id')==price_id),None)
    return (matched or items[0]).get('id')

def _overage_subscription_item_id(items):
    """Pick the $3-per-site overage item, if it has been created already."""
    price_id=os.environ.get('STRIPE_OVERAGE_PRICE_ID','')
    matched=next((it for it in items if price_id and (it.get('price') or {}).get('id')==price_id),None)
    return matched.get('id') if matched else None

def handle_stripe_event(store,event):
    """Wire specific verified Stripe events to account actions; everything else is left as
    just recorded (see Store.record_stripe_event). Requires 'account' (and for provisioning,
    'hub') in the Stripe object's metadata -- set this on the Checkout Session, using
    subscription_data.metadata so it carries onto the subscription for later events too.
    POST /v1/signup creates that Checkout Session, and create_checkout_session() in
    stripe_draft.py sets metadata[account]/[hub]/[base]/[unit] plus the same keys under
    subscription_data.metadata, so the events this function receives already carry them."""
    etype=event.get('type');obj=(event.get('data') or {}).get('object') or {}
    store.audit('stripe',str(etype),str(obj.get('id') or '')[:64])
    meta=obj.get('metadata') or {}
    if etype in ('invoice.paid','invoice.payment_failed'):
        # A subscription invoice normally carries no metadata of its own: Stripe copies the
        # subscription's metadata onto invoice.subscription_details. Read both (the invoice's
        # own keys win) so a Checkout-created subscription still resolves account/month instead
        # of being silently skipped while billing runs live.
        sub_meta=(obj.get('subscription_details') or {}).get('metadata') or {}
        meta={**sub_meta,**{k:v for k,v in meta.items() if v}}
    try:
        if etype=='checkout.session.completed':
            account=meta.get('account');hub=meta.get('hub')
            if not account or not hub:return {'action':'skipped','reason':'missing account/hub metadata'}
            base=int(meta['base']) if 'base' in meta else price_base_usd_cents()
            unit=int(meta['unit']) if 'unit' in meta else price_unit_usd_cents()
            token=store.provision(account,hub,base,unit)
            # A management token doubles as this account's proof-of-identity for the manage
            # link, without building a login system: whoever holds the (random, unguessable)
            # token can request a fresh Stripe Portal session for this account's subscription.
            manage_url=None
            stripe_customer=obj.get('customer')
            if stripe_customer:
                store.set_stripe_customer(account,stripe_customer)
                manage_token=store.issue_management_token(account,stripe_customer)
                manage_base=os.environ.get('MANAGE_BASE_URL','')
                if manage_base:manage_url=manage_base.rstrip('/')+'/v1/manage/portal?token='+manage_token
            # Stripe does not guarantee webhook delivery order: customer.subscription.created
            # for this same purchase can (and in practice does) arrive before this event. That
            # handler requires the account to already exist, so if it arrives first it finds
            # nothing to link to and silently gives up for good (Stripe does not redeliver a
            # successfully-received event). Link the subscription here too, right after the
            # account is guaranteed to exist, using the subscription id Checkout already
            # carries -- so linkage no longer depends on event arrival order. Best-effort: a
            # failure here must not undo the provisioning that already happened above.
            subscription_id=obj.get('subscription')
            if subscription_id:
                key=stripe_secret_key()
                if key:
                    try:
                        sub=stripe_get('subscriptions/'+subscription_id,key)
                        items=((sub.get('items') or {}).get('data') or [])
                        item_id=_base_subscription_item_id(items)
                        if item_id:
                            store.set_stripe_subscription(account,subscription_id,item_id,customer_id=stripe_customer)
                            store.set_stripe_overage_item(account,_overage_subscription_item_id(items))
                    except Exception:pass
            # Webhook responses are not seen by the customer, so email is the only delivery
            # channel; a delivery failure must not undo the provision that already happened.
            email=(obj.get('customer_details') or {}).get('email') or obj.get('customer_email')
            delivered=False
            if email:
                try:
                    locale=meta.get('locale') if meta.get('locale') in ('ja','en') else 'ja'
                    subject='Your AutoRepair AI Hosting access is ready' if locale=='en' else 'ご利用開始のご案内'
                    mailer.send(email,subject,mailer.hub_token_email_body(account,hub,token,manage_url,locale=locale))
                    delivered=True
                except Exception:delivered=False
            store.record_webhook(account,etype)
            return {'action':'provisioned','account':account,'hub':hub,'hub_token':token,'email_delivered':delivered}
        if etype=='customer.subscription.created':
            account=meta.get('account')
            if not account:return {'action':'skipped','reason':'missing account metadata'}
            subscription_id=obj.get('id');items=((obj.get('items') or {}).get('data') or [])
            item_id=_base_subscription_item_id(items)
            if not subscription_id or not item_id:return {'action':'skipped','reason':'missing subscription or item id'}
            store.set_stripe_subscription(account,subscription_id,item_id,customer_id=obj.get('customer'))
            store.set_stripe_overage_item(account,_overage_subscription_item_id(items))
            store.record_webhook(account,etype)
            return {'action':'subscription_linked','account':account,'subscription':subscription_id}
        if etype=='customer.subscription.deleted':
            account=meta.get('account')
            if not account:return {'action':'skipped','reason':'missing account metadata'}
            store.suspend(account,reason='subscription_canceled')
            store.record_webhook(account,etype)
            return {'action':'suspended','account':account}
        if etype=='charge.refunded':
            # A refund reverses money, not usage: the month's observed peak still stands,
            # only the recorded payment is marked refunded (idempotently).
            charge=obj
            account=meta.get('account') or store.account_by_customer(charge.get('customer'))
            month=None
            invoice_id=charge.get('invoice')
            if invoice_id:
                key=stripe_secret_key()
                if key:
                    try:
                        inv=stripe_get('invoices/'+invoice_id,key)
                        sub_meta=(inv.get('subscription_details') or {}).get('metadata') or {}
                        merged={**sub_meta,**{k:v for k,v in (inv.get('metadata') or {}).items() if v}}
                        resolved,month,_why=_resolve_invoice_period(store,inv,merged)
                        account=account or resolved
                    except Exception:pass
            if not account or not month:
                return {'action':'skipped','reason':'refund could not be mapped to a recorded payment',
                        'event':etype,'charge':charge.get('id')}
            amount=charge.get('amount_refunded') or charge.get('amount')
            result=store.refund_payment(account,month,amount)
            store.record_webhook(account,etype)
            return result
        if etype in ('invoice.paid','invoice.payment_failed'):
            account,month,why=_resolve_invoice_period(store,obj,meta)
            if not account or not month:return {'action':'skipped','reason':why or 'missing account/month metadata','event':etype,'invoice':obj.get('id'),'customer':obj.get('customer'),'metadata_keys':sorted(meta.keys())}
            status='paid' if etype=='invoice.paid' else 'failed'
            amount=obj.get('amount_paid') if status=='paid' else obj.get('amount_due')
            store.record_payment(account,month,status,amount)
            dunning=None
            if status=='failed':
                store.suspend(account,reason='payment_failed');dunning='suspended'
            else:
                # Only reverse our own automatic suspend; a manual one (e.g. abuse) stands.
                with store.db() as c:acc=c.execute('SELECT suspend_reason FROM accounts WHERE id=?',(account,)).fetchone()
                if acc and acc['suspend_reason']=='payment_failed':store.unsuspend(account);dunning='unsuspended'
            store.record_webhook(account,etype)
            return {'action':'payment_recorded','account':account,'month':month,'status':status,'dunning_action':dunning}
    except sqlite3.IntegrityError:
        return {'action':'skipped','reason':'hub already provisioned'}
    except (Invalid,ValueError):
        return {'action':'skipped','reason':'invalid or unknown account/hub in metadata'}
    return {'action':'recorded'}

def stripe_secret_key():
    """Use the live key when it is configured, otherwise retain test compatibility."""
    return os.environ.get('STRIPE_SECRET_KEY','') or os.environ.get('STRIPE_TEST_SECRET_KEY','')

def stripe_live_enabled():
    """An explicit second switch prevents accidental live charging after a key is pasted."""
    return os.environ.get('STRIPE_LIVE_ENABLED','')=='1'

def stripe_signup_available():
    """True only when /v1/signup can start a Checkout Session without mixing key modes.

    A live key with STRIPE_LIVE_ENABLED off raises inside create_checkout_session(),
    so the page is withheld instead of being shown and then failing on the button.
    """
    # A Checkout subscription must contain both the fixed $29 plan and the
    # metered $3-per-extra-site price. Showing the paid button with either
    # value absent would create a base-only subscription that can never bill
    # the 11th and later sites correctly.
    if not (os.environ.get('STRIPE_PRICE_ID') and os.environ.get('STRIPE_OVERAGE_PRICE_ID')):
        return False
    key=stripe_secret_key()
    if key.startswith('sk_live_'):return stripe_live_enabled()
    if key.startswith('sk_test_'):return True
    return False

def _signup_price_text(locale='ja'):
    """Price line for the live signup screen, derived from the same env values the
    billing maths uses. Falls back to a neutral sentence rather than showing a wrong
    number if those values are unreadable."""
    try:
        base=int(os.environ.get('PRICE_BASE_USD_CENTS','2900'))
        unit=int(os.environ.get('PRICE_UNIT_USD_CENTS','300'))
        inc=included_sites()
        first_total=base+unit
        if locale=='en':
            return ('At %d sites: $%d.%02d/month ($%d.%02d base fee + $%d.%02d for the %dth site). Each additional site is +$%d.%02d/month.'
                    % (inc+1,first_total//100,first_total%100,
                       base//100,base%100,unit//100,unit%100,
                       inc+1,unit//100,unit%100))
        return ('%dサイト目は月額 $%d.%02d（基本料金 $%d.%02d ＋ %dサイト目の $%d.%02d）。以後1サイト増えるごとに月額 $%d.%02d。'
                % (inc+1,first_total//100,first_total%100,
                   base//100,base%100,inc+1,unit//100,unit%100,
                   unit//100,unit%100))
    except Exception:
        return 'Pricing is shown at Stripe Checkout.' if locale=='en' else '料金は Stripe の請求内容に従います。'

def signup_page_html(locale='ja'):
    """Render the signup screen for the mode the button will actually use.

    The page used to hard-code 'テストモード ... 実際の課金は発生しません' even while
    live billing was enabled, so a real subscription could be started from a screen
    that promised no charge. The wording now follows the key in use plus
    STRIPE_LIVE_ENABLED, so the page can never describe a different mode than the one
    the click starts.
    """
    english=locale=='en'
    if stripe_secret_key().startswith('sk_live_') and stripe_live_enabled():
        title='AutoRepair AI Hosting Signup' if english else 'AutoRepair AI Hosting お申し込み'
        notice=('This is the live signup page. Completing payment starts a paid subscription.' if english else 'これは本番のお申し込み画面です。ボタンを押して決済を完了すると、実際に課金されます。')
        trial=('Manage up to 10 WordPress sites free of charge. At 11 sites, the monthly charge is $32.00 ($29.00 base fee + $3.00 for the 11th site). Each additional site is $3.00/month. Your subscription begins when signup is completed.' if english else '管理サイト10サイトまで、全機能が無料で使えます（期間制限なし）。11サイト目では月額$32.00（基本料金$29.00＋11サイト目の$3.00）となり、以後1サイト増えるごとに月額$3.00が加算されます。ご契約の請求はお申し込みと同時に始まります。')
        price=_signup_price_text(locale)
    else:
        title='AutoRepair AI Hosting Signup (Test)' if english else 'AutoRepair AI Hosting お申し込み（テスト）'
        notice='This is a test signup page. No real charge will be made.' if english else 'これはテストモードのお申し込み画面です。実際の課金は発生しません。'
        trial=('Manage up to 10 WordPress sites free of charge. At 11 sites, the monthly charge is $32.00 ($29.00 base fee + $3.00 for the 11th site). Each additional site is $3.00/month.' if english else '管理サイト10サイトまで、全機能が無料で使えます（期間制限なし）。11サイト目では月額$32.00（基本料金$29.00＋11サイト目の$3.00）となり、以後1サイト増えるごとに月額$3.00が加算されます。')
        price='Test keys are in use. No real charge will be created.' if english else 'テスト用の鍵を使用します。実際の請求は作成されません。'
    return (SIGNUP_PAGE_HTML.replace('__LANG__',locale).replace('__TITLE__',title)
            .replace('__NOTICE__',notice).replace('__TRIAL__',trial).replace('__PRICE__',price)
            .replace('__EMAIL_PLACEHOLDER__','Email address (required)' if english else 'メールアドレス（必須）')
            .replace('__BUTTON__','Continue to secure checkout' if english else 'お申し込みへ進む')
            .replace('__FREE_BUTTON__','Start free (up to 10 sites · no card required)' if english else '無料で始める（10サイトまで・カード不要）')
            .replace('__ERROR__','We could not start checkout. Please try again in a moment.' if english else 'お申し込みを開始できませんでした。しばらくしてから再度お試しください。')
            .replace('__EMAIL_REQUIRED__','Enter your email address.' if english else 'メールアドレスを入力してください')
            .replace('__EMAIL_INVALID__','Enter a valid email address.' if english else 'メールアドレスの形式が正しくありません')
            .replace('__FREE_SUCCESS_EMAIL__','Your hub token has been issued and sent by email. Next, download and install the WordPress plugin, then enter the central server URL and token under Usage & Billing.' if english else '拠点トークンを発行しました（案内メールも送信しました）。次に プラグイン（ZIP）をダウンロードして WordPress にインストールし、「利用数と料金」画面に中央サーバーURLとトークンを入力してください。')
            .replace('__FREE_SUCCESS_NO_EMAIL__','Your hub token has been issued, but the email could not be sent. Download and install the WordPress plugin below, then enter the central server URL and token under Usage & Billing.' if english else '拠点トークンを発行しました。案内メールの送信に失敗したため、下のリンクからプラグイン（ZIP）をダウンロードして WordPress にインストールし、「利用数と料金」画面に中央サーバーURLとトークンを入力してください。')
            .replace('__DOWNLOAD__','Download the WordPress plugin (ZIP)' if english else 'プラグイン（ZIP）をダウンロード')
            .replace('__FREE_ERROR__','We could not create your free account. Please try again in a moment.' if english else '発行できませんでした。しばらくしてから再度お試しください。')
            .replace('__LOCALE__',locale))

def signup_complete_html(locale='ja',confirmed=True):
    """Render the page Stripe Checkout redirects the customer back to after signup.

    Stripe has already collected payment by the time anyone sees this page -- that is
    what causes the redirect. The actual registration (hub token, email) is produced by
    the checkout.session.completed webhook, not by this page, so this is a confirmation
    screen, not a second provisioning step. ``confirmed`` reflects a best-effort check
    (Stripe's own Checkout Session plus the same accounts/hubs tables the webhook writes
    to via Store.provision()); it only changes the wording below, never whether a success
    message is shown at all, since the redirect itself is the real guarantee.
    """
    english=locale=='en'
    title='Signup complete' if english else 'お申し込み完了'
    headline='Thank you for signing up!' if english else 'お申し込みありがとうございます！'
    if confirmed:
        body=('A confirmation email with your hub token and setup instructions is on its way. If it does not arrive within a few minutes, please check your spam folder.' if english
              else '拠点トークンと設定手順を記載した確認メールをお送りしています。数分経っても届かない場合は、迷惑メールフォルダもご確認ください。')
    else:
        body=('We could not confirm this session just now, but if you completed payment, a confirmation email is on its way. If it does not arrive within a few minutes, please check your spam folder or contact support.' if english
              else 'このお申し込みの確認が取れませんでしたが、決済が完了している場合は確認メールをお送りしています。数分経っても届かない場合は、迷惑メールフォルダのご確認、またはサポートまでご連絡ください。')
    return (SIGNUP_COMPLETE_HTML.replace('__LANG__',locale).replace('__TITLE__',title)
            .replace('__HEADLINE__',headline).replace('__BODY__',body))

def signup_success_url(base_url):
    """Stripe fills {CHECKOUT_SESSION_ID} in on redirect; /signup/complete reads session_id
    back off the query string to look up what this specific purchase provisioned."""
    return base_url+('&' if '?' in base_url else '?')+'session_id={CHECKOUT_SESSION_ID}'

def stripe_mode(key):
    if key.startswith('sk_live_') and stripe_live_enabled():return 'live'
    if key.startswith('sk_test_'):return 'test'
    raise ValueError('Stripe billing is not safely configured')

def included_sites():
    raw=os.environ.get('STRIPE_INCLUDED_SITES','10')
    try:value=int(raw)
    except (TypeError,ValueError):raise ValueError('STRIPE_INCLUDED_SITES must be an integer')
    if not 0<=value<=100000:return (_ for _ in ()).throw(ValueError('STRIPE_INCLUDED_SITES is out of range'))
    return value

def price_base_usd_cents():
    """Authoritative base price, in USD cents (the $29.00 plan -> 2900).

    USD cents -- not yen -- is the source of truth: it is exactly the integer Stripe
    stores in a price's unit_amount, so a charge can be compared with an invoice without
    ever going through an exchange rate. Yen exists only for display (see cents_to_yen).
    """
    raw=os.environ.get('PRICE_BASE_USD_CENTS','2900')
    try:value=int(raw)
    except (TypeError,ValueError):raise ValueError('PRICE_BASE_USD_CENTS must be an integer')
    if value<0:raise ValueError('PRICE_BASE_USD_CENTS must not be negative')
    return value

def price_unit_usd_cents():
    """Authoritative per-extra-site price, in USD cents ($3.00 -> 300)."""
    raw=os.environ.get('PRICE_UNIT_USD_CENTS','300')
    try:value=int(raw)
    except (TypeError,ValueError):raise ValueError('PRICE_UNIT_USD_CENTS must be an integer')
    if value<0:raise ValueError('PRICE_UNIT_USD_CENTS must not be negative')
    return value

def usd_jpy_rate():
    """Yen per USD, for display only -- never used to compute or reconcile a charge.

    The default 157.83 is the rate implied by Stripe's own dashboard, which shows this
    plan's MRR as 4,577 yen for $29.00. Pin it with USD_JPY_RATE when a fixed display
    rate matters more than following Stripe.
    """
    raw=os.environ.get('USD_JPY_RATE','157.83')
    try:value=float(raw)
    except (TypeError,ValueError):raise ValueError('USD_JPY_RATE must be a number')
    if value<=0:raise ValueError('USD_JPY_RATE must be positive')
    return value

def cents_to_yen(cents):
    """Display conversion. Rounded once, to the whole yen: JPY has no minor unit."""
    return int(round(cents*usd_jpy_rate()/100.0))

def usd_text(cents):
    """Human-readable USD for a cent amount ('$29.00'), or an em dash when there is none.

    Reports print money through this so a USD cent value can never be labelled as yen.
    """
    if cents is None:return '—'
    return '$%.2f'%(cents/100.0)

def yen_text(cents):
    """The same amount with its yen reference appended, for a report line."""
    if cents is None:return '—'
    return '%s（約%s円）'%(usd_text(cents),format(cents_to_yen(cents),','))

def billing_amounts(base_cents,unit_cents,peak,included):
    """The one place a charge is computed, in USD cents.

    Sites inside the plan's included allowance are already covered by the base price, so
    only the excess is charged per site -- the same shape as the separate per-unit Stripe
    price item. Returns (billable_sites, estimate_cents).
    """
    billable=max(0,peak-included)
    return billable,base_cents+unit_cents*billable

def migrate_pricing_to_usd_cents(c):
    """One-time re-basing of the pricing columns from yen to USD cents.

    accounts.base/unit used to hold yen (10000/100). They now hold USD cents (2900/300),
    so a charge is compared with Stripe's own unit_amount and a month's snapshot keeps
    the price that applied when it was observed. Only rows still carrying the old yen
    defaults are re-based; any other value is left alone and reported, so a hand-set
    price is never silently rewritten. schema_flags makes it run exactly once.
    """
    c.execute('CREATE TABLE IF NOT EXISTS schema_flags(name TEXT PRIMARY KEY, done TEXT NOT NULL)')
    if c.execute("SELECT 1 FROM schema_flags WHERE name='pricing_usd_cents'").fetchone():return
    base,unit=price_base_usd_cents(),price_unit_usd_cents()
    c.execute('UPDATE accounts SET base=?,unit=? WHERE base=10000 AND unit=100',(base,unit))
    c.execute('UPDATE months SET base=?,unit=? WHERE base=10000 AND unit=100',(base,unit))
    left=c.execute('SELECT COUNT(*) FROM accounts WHERE base<>? OR unit<>?',(base,unit)).fetchone()[0]
    c.execute("INSERT INTO schema_flags(name,done) VALUES('pricing_usd_cents',?)",(utc(),))
    if left:print('[warn] %d account(s) still carry a non-USD price; review before billing'%left)


def with_billing_contract(usage):
    """Return the public billing state without exposing Stripe identifiers or secrets."""
    key=stripe_secret_key()
    live=bool(key and stripe_live_enabled() and os.environ.get('STRIPE_PRICE_ID') and os.environ.get('STRIPE_OVERAGE_PRICE_ID'))
    result=dict(usage)
    result.update(mode='live' if live else 'test',billable=live,included_sites=included_sites(),overage_sites=max(0,usage['current']-included_sites()))
    return result

def sync_stripe_meter(store,account,period,current,sequence,raise_on_error=False):
    """Report the *current* extra-site count to the Stripe Billing Meter.

    The Dashboard meter is configured with ``last`` aggregation, so the value must be the
    current number of excess sites -- never a running total or this period's peak. Replaying
    the same snapshot uses a stable identifier, so a retry cannot add another site's worth of
    usage. Reporting 0 is meaningful: with ``last`` aggregation it clears a previous charge
    after sites are removed again.

    Best-effort by default: a Stripe outage never fails the hub's snapshot response, and the
    next snapshot retries. When ``raise_on_error`` is true the caller is about to admit a site
    that only exists above the included allowance, so the error propagates instead -- hiding
    it would let that extra site run without a matching charge.
    """
    key=stripe_secret_key();event_name=os.environ.get('STRIPE_METER_EVENT_NAME','')
    if not (key and event_name):
        if raise_on_error:raise Invalid('Stripe meter billing is not configured')
        return {'reported':False,'reason':'not_configured'}
    state=store.stripe_account_state(account);customer=state['customer_id']
    if not customer:
        if raise_on_error:raise Invalid('no Stripe customer recorded for this account yet')
        return {'reported':False,'reason':'no_customer'}
    overage=max(0,current-included_sites())
    identifier='arai_'+digest(account+'|'+period+'|'+str(sequence)+'|'+str(overage))[:48]
    try:
        if stripe_live_enabled():record_meter_event(event_name,customer,overage,key,identifier,allow_live=True)
        else:record_meter_event(event_name,customer,overage,key,identifier)
    except Exception:
        if raise_on_error:raise
        return {'reported':False,'reason':'stripe_error'}
    return {'reported':True,'overage_sites':overage,'identifier':identifier}

def sync_stripe_overage_quantity(store,account,current):
    """Synchronise only sites 11+ to Stripe's separate $3 subscription item.

    A failed Stripe update is deliberately raised to the caller: hiding it would let an
    extra site operate without a matching charge. The base $29 item is never modified.
    """
    key=stripe_secret_key();overage_price=os.environ.get('STRIPE_OVERAGE_PRICE_ID','')
    if not (key and overage_price):raise Invalid('Stripe overage billing is not configured')
    state=store.stripe_account_state(account);subscription_id=state['subscription_id']
    if not subscription_id:raise Invalid('no active Stripe subscription for this account')
    live=stripe_get('subscriptions/'+subscription_id,key)
    if live.get('status') not in ('active','trialing'):raise Invalid('Stripe subscription is not active')
    quantity=max(0,current-included_sites());item_id=store.stripe_overage_item(account)
    kwargs={'allow_live':True} if stripe_live_enabled() else {}
    if quantity==0:
        if item_id:
            delete_subscription_item(item_id,key,**kwargs);store.set_stripe_overage_item(account,None)
        return {'overage_sites':0,'item_id':None}
    if item_id:
        update_subscription_item_quantity(item_id,quantity,key,**kwargs)
    else:
        created=create_subscription_item(subscription_id,overage_price,quantity,key,**kwargs)
        item_id=created['id'];store.set_stripe_overage_item(account,item_id)
    return {'overage_sites':quantity,'item_id':item_id}

def stripe_get(path,key):
    # A plain authenticated GET; stripe_draft.post() only ever POSTs, and this shim needs to
    # read back live subscription state rather than create anything.
    req=urllib.request.Request('https://api.stripe.com/v1/'+path,headers={'Authorization':'Bearer '+key})
    try:
        with urllib.request.urlopen(req,timeout=20) as r:return json.load(r)
    except (urllib.error.URLError,urllib.error.HTTPError,ValueError):raise RuntimeError('Stripe request failed')

_overage_price_cache={}
def overage_price_info(key):
    """Unit amount/currency of STRIPE_OVERAGE_PRICE_ID, for the WordPress contract-check
    screen's 'expected overage charge' line. Cached for an hour (module-level, per-process)
    since the Price object practically never changes and this would otherwise mean one
    extra Stripe call on every test-status check."""
    price_id=os.environ.get('STRIPE_OVERAGE_PRICE_ID','')
    if not price_id:return None
    cached=_overage_price_cache.get(price_id)
    if cached and time.time()-cached[0]<3600:return cached[1]
    try:
        price=stripe_get('prices/'+price_id,key)
        info={'unit_amount':price.get('unit_amount'),'currency':price.get('currency')}
        if type(info['unit_amount']) is not int or not isinstance(info['currency'],str):return None
    except Exception:return None
    _overage_price_cache[price_id]=(time.time(),info)
    return info

def redact_path(path):
    """Drop the query string before it reaches the audit trail.

    /v1/manage/portal carries the management token in its query string, so logging
    self.path verbatim could persist a live credential in audit_log (which the audit
    endpoint then hands back). Only the route is recorded.
    """
    return str(path).split('?')[0]


_RATE_HITS={};_RATE_LOCK=threading.Lock()

def rate_limited(key,limit=5,window=600):
    """Sliding-window limiter shared by every endpoint.

    In-memory and per-process: it resets on restart, which is adequate at pilot scale.
    A multi-instance deployment would need a shared store instead. Every refusal is
    written to the audit log by the caller.
    """
    now=time.time()
    with _RATE_LOCK:
        hits=[t for t in _RATE_HITS.get(key,()) if now-t<window]
        hits.append(now);_RATE_HITS[key]=hits
        if len(_RATE_HITS)>4096:
            for k in list(_RATE_HITS)[:1024]:
                if k!=key:_RATE_HITS.pop(k,None)
        return len(hits)>limit

def client_key(headers,addr):
    """Identify the real caller behind the platform edge.

    The socket peer is the edge proxy, not the client: a 250-request burst from a
    single browser arrived as 250 different peer addresses, so every request landed
    in its own rate-limit bucket and the limiter never fired. Cloudflare fronts this
    host and overwrites CF-Connecting-IP with the true client address, so prefer it;
    X-Real-IP and the RIGHT-most X-Forwarded-For entry are fallbacks, then the socket
    peer. The LEFT-most X-Forwarded-For entry is ignored on purpose: a client can
    prepend an arbitrary value there.
    """
    for h in ('CF-Connecting-IP','X-Real-IP'):
        v=(headers.get(h) or '').strip()
        if v:return v
    parts=[p.strip() for p in (headers.get('X-Forwarded-For') or '').split(',') if p.strip()]
    if parts:return parts[-1]
    return addr


# --- Support chatbot (Claude API, answers only from support-kb.md) -----------------

_SUPPORT_KB_CACHE={'path':None,'mtime':None,'text':''}

def support_kb_text():
    """Load support-kb.md, re-reading only when the file on disk changes.

    Checked next to this script first (the copy actually deployed with central-service),
    then one level up under docs/ (the repo-root copy, for local runs from a full checkout).
    Returns '' if neither exists, so the caller can treat the feature as unconfigured.
    """
    here=os.path.dirname(os.path.abspath(__file__))
    for candidate in (os.path.join(here,'support-kb.md'),os.path.join(here,'..','docs','support-knowledge-base.md')):
        try:mtime=os.path.getmtime(candidate)
        except OSError:continue
        if _SUPPORT_KB_CACHE['path']!=candidate or _SUPPORT_KB_CACHE['mtime']!=mtime:
            with open(candidate,encoding='utf-8') as f:_SUPPORT_KB_CACHE['text']=f.read()
            _SUPPORT_KB_CACHE['path']=candidate;_SUPPORT_KB_CACHE['mtime']=mtime
        return _SUPPORT_KB_CACHE['text']
    return ''

def anthropic_api_key():
    return os.environ.get('ANTHROPIC_API_KEY','')

_SUPPORT_SYSTEM_PROMPT_HEAD=(
    'You are the support assistant for the AutoRepair AI Hosting Beta WordPress plugin. '
    'Answer ONLY using the knowledge base below; never invent behaviour it does not describe. '
    'If the question is not covered by it, or involves a refund/billing dispute, a live-site '
    'restore that already failed, a suspected security incident, or an error code not listed, '
    'do not guess -- set escalate to true instead.\n\n'
    'Respond with ONLY a JSON object of the form {"answer":"...","escalate":true|false} and '
    'nothing else -- no markdown fences, no text outside the object.\n\n'
    '--- KNOWLEDGE BASE ---\n'
)

def ask_support_bot(question,key,timeout=30):
    """Call the Claude Messages API directly over HTTPS.

    Plain urllib, not the anthropic SDK: this service adds no third-party dependencies
    by design (see central-service/README-JA.md), the same reason Stripe is called with
    raw urllib (_stripe_get) instead of the stripe-python package.

    Returns (answer: str, escalate: bool). Any parsing failure escalates rather than
    inventing an answer, matching the knowledge base's own "escalate when in doubt" policy.
    A request/transport failure is left to raise -- the caller's generic exception handler
    already turns that into a 503, which is the right signal here (temporarily unavailable,
    not a wrong answer).
    """
    system=_SUPPORT_SYSTEM_PROMPT_HEAD+support_kb_text()
    payload=json.dumps({
        'model':'claude-sonnet-5','max_tokens':1024,'system':system,
        'messages':[{'role':'user','content':question}],
    }).encode()
    req=urllib.request.Request('https://api.anthropic.com/v1/messages',data=payload,method='POST',
        headers={'Content-Type':'application/json','x-api-key':key,'anthropic-version':'2023-06-01'})
    with urllib.request.urlopen(req,timeout=timeout) as resp:data=json.load(resp)
    text=''.join(b.get('text','') for b in data.get('content',[]) if b.get('type')=='text')
    try:
        parsed=json.loads(text)
        if isinstance(parsed,dict) and isinstance(parsed.get('answer'),str):
            return parsed['answer'],bool(parsed.get('escalate',False))
    except (ValueError,TypeError):pass
    return text or 'Unable to parse a response from the support model.',True


def handler(store):
    class Handler(BaseHTTPRequestHandler):
        def setup(self):
            super().setup();self.connection.settimeout(10)
        def log_message(self,*args):pass # Do not log authorization, payloads or query strings.
        def reply(self,code,data):
            body=json.dumps(data,separators=(',',':')).encode();self.send_response(code)
            self.send_header('Content-Type','application/json');self.send_header('Cache-Control','no-store');self.send_header('Content-Length',str(len(body)));self.end_headers();self.wfile.write(body)
        def dispatch(self):
            if rate_limited('ip:'+client_key(self.headers,self.client_address[0]),240,60):
                store.audit('http','rate_limited',redact_path(self.path))
                return self.reply(429,{'error':'rate_limited'})
            try:
                auth=self.headers.get('Authorization','');token=auth[7:] if auth.startswith('Bearer ') else ''
                if self.command=='GET' and self.path=='/v1/usage': r=with_billing_contract(store.status(token))
                elif self.command=='GET' and urlparse(self.path).path=='/signup':
                    # A minimal purchase screen: it only calls the existing POST
                    # /v1/signup and redirects to the Checkout URL that returns. Same
                    # configuration gate as /v1/signup, so an unfinished deployment doesn't
                    # advertise a half-built signup flow.
                    # It is additionally gated on the mode the button will actually use:
                    # with a live key and STRIPE_LIVE_ENABLED=1 the click starts a real
                    # subscription, so the screen must not promise that no charge occurs
                    # (it used to hard-code the test wording), and it must not be shown at
                    # all when the key mode and the live switch disagree.
                    if not all((os.environ.get('STRIPE_PRICE_ID'),os.environ.get('SIGNUP_SUCCESS_URL'),os.environ.get('SIGNUP_CANCEL_URL'),stripe_secret_key())):return self.reply(404,{'error':'not_found'})
                    if not stripe_signup_available():return self.reply(404,{'error':'not_found'})
                    locale=(parse_qs(urlparse(self.path).query).get('lang') or ['ja'])[0]
                    if locale not in ('ja','en'):locale='ja'
                    body=signup_page_html(locale).encode('utf-8')
                    self.send_response(200);self.send_header('Content-Type','text/html; charset=utf-8');self.send_header('Cache-Control','no-store');self.send_header('Content-Length',str(len(body)));self.end_headers();self.wfile.write(body);return
                elif self.command=='GET' and urlparse(self.path).path=='/signup/complete':
                    # Where SIGNUP_SUCCESS_URL (via signup_success_url()) sends the customer
                    # back after Checkout. This used to have no handler at all, so every
                    # customer landed on a bare {"error":"not_found"} right after paying,
                    # even though the webhook had already provisioned them and sent email.
                    # There is deliberately no configuration gate like /signup's: a customer
                    # who just paid must never see an error page here, even if the server is
                    # otherwise misconfigured -- the confirmation below is best-effort only
                    # and never blocks the success message itself.
                    q=parse_qs(urlparse(self.path).query)
                    session_id=(q.get('session_id') or [''])[0]
                    locale=(q.get('lang') or ['ja'])[0]
                    if locale not in ('ja','en'):locale='ja'
                    confirmed=False
                    if re.fullmatch(r'cs_[A-Za-z0-9_]+',session_id):
                        key=stripe_secret_key()
                        if key:
                            try:
                                session=stripe_get('checkout/sessions/'+session_id,key)
                                meta=session.get('metadata') or {}
                                account=meta.get('account');hub=meta.get('hub')
                                if account and hub and session.get('payment_status') in ('paid','no_payment_required') and store.hub_provisioned(account,hub):
                                    confirmed=True
                            except Exception:pass
                    body=signup_complete_html(locale,confirmed).encode('utf-8')
                    self.send_response(200);self.send_header('Content-Type','text/html; charset=utf-8');self.send_header('Cache-Control','no-store');self.send_header('Content-Length',str(len(body)));self.end_headers();self.wfile.write(body);return
                elif self.command=='GET' and self.path.startswith('/v1/manage/portal'):
                    # A GET (not POST) so this works as a plain link clicked from email.
                    # Bearer-style auth via query param, since there is no login/session
                    # system; the management token itself is the credential (see
                    # handle_stripe_event and Store.issue_management_token).
                    return_url=os.environ.get('PORTAL_RETURN_URL','');key=stripe_secret_key()
                    if not (return_url and key):return self.reply(404,{'error':'not_found'})
                    mtoken=(parse_qs(urlparse(self.path).query).get('token') or [''])[0]
                    with store.db() as c:row=store.auth_management(c,mtoken)
                    session=create_portal_session(row['stripe_customer'],return_url,key,allow_live=stripe_live_enabled())
                    self.send_response(302);self.send_header('Location',session['url']);self.send_header('Content-Length','0');self.end_headers();return
                elif self.command=='GET' and self.path=='/v1/manage/hubs':
                    # Read-only list for the self-service screen: which hubs exist, how many
                    # sites each reports, and which ones have stopped syncing.
                    with store.db() as c:row={'account':store.auth_manage_or_hub(c,token)}
                    r={'account':row['account'],'hubs':store.list_hubs(row['account'])}
                elif self.command=='GET' and self.path.split('?')[0]=='/v1/manage/audit':
                    # Read-only tail of the audit trail (auth refusals, sequence conflicts,
                    # rate-limit hits, Stripe events). The trail is global -- audit_log has no
                    # account column -- so this sits behind the same admin gate as /v1/admin/*:
                    # a per-customer management token must never read other accounts' rows.
                    admin=os.environ.get('ADMIN_TOKEN','')
                    given=self.headers.get('X-Admin-Token','')
                    if not admin or not hmac.compare_digest(given,admin):raise Unauthorized()
                    q=parse_qs(urlparse(self.path).query)
                    try:limit=int((q.get('limit') or ['50'])[0])
                    except (TypeError,ValueError):raise Invalid('invalid limit')
                    if not 1<=limit<=200:raise Invalid('invalid limit')
                    entries=store.audit_tail(limit)
                    r={'count':len(entries),'entries':entries}
                elif self.command=='POST' and self.path=='/v1/manage/hubs/revoke':
                    # Same management-token auth. Revoking is ownership-checked (revoke_owned)
                    # and only stops future counting; already observed peaks are not rewritten.
                    with store.db() as c:row={'account':store.auth_manage_or_hub(c,token)}
                    size=int(self.headers.get('Content-Length','0'))
                    if not 0<size<=1000:raise Invalid('payload size')
                    body=json.loads(self.rfile.read(size))
                    hub=body.get('hub') if isinstance(body,dict) else None
                    if not isinstance(hub,str) or not re.fullmatch(r'[a-z0-9_-]{1,64}',hub):raise Invalid('invalid hub id')
                    store.revoke_owned(row['account'],hub)
                    r={'account':row['account'],'hub':hub,'revoked':True}
                elif self.command=='POST' and self.path=='/v1/manage/hubs':
                    # Same management-token auth as the portal link, via the normal
                    # Authorization header this time since this is a plain JSON API call,
                    # not a link meant to be clicked directly.
                    with store.db() as c:row={'account':store.auth_manage_or_hub(c,token)}
                    hub,hub_token=store.issue_additional_hub(row['account'])
                    r={'hub':hub,'hub_token':hub_token}
                elif self.command=='POST' and self.path=='/v1/manage/spending-cap':
                    # Self-service budget alert: warning-only, never blocks usage (see result()).
                    with store.db() as c:row={'account':store.auth_manage_or_hub(c,token)}
                    size=int(self.headers.get('Content-Length','0'))
                    if not 0<size<=1000:raise Invalid('payload size')
                    body=json.loads(self.rfile.read(size))
                    if not isinstance(body,dict) or type(body.get('spending_cap_yen')) is not int:raise Invalid('expected an integer spending_cap_yen')
                    store.set_spending_cap(row['account'],body['spending_cap_yen'])
                    r={'account':row['account'],'spending_cap_yen':body['spending_cap_yen']}
                elif self.command=='POST' and self.path=='/v1/snapshot':
                    # Authenticate before reading a potentially large request.
                    with store.db() as c:h=store.auth(c,token)
                    size=int(self.headers.get('Content-Length','0'))
                    if not 0<size<=8000000:raise Invalid('payload size')
                    r=store.snapshot(token,json.loads(self.rfile.read(size)))
                    # The $3 overage is billed from Billing Meter events: a metered price
                    # never carries a quantity, so nothing is written to a subscription item.
                    sync_stripe_meter(store,h['account'],r['month'],r['current'],r['sequence'])
                    r=with_billing_contract(r)
                elif self.command=='POST' and self.path=='/v1/registration-check':
                    # Called before the WordPress plugin persists a new site. It makes the
                    # eleventh and later registration conditional on a successful Stripe
                    # subscription-item update instead of merely showing an estimate.
                    with store.db() as c:h=store.auth(c,token)
                    size=int(self.headers.get('Content-Length','0'))
                    if not 0<size<=1000:raise Invalid('payload size')
                    body=json.loads(self.rfile.read(size)
                    )
                    site=body.get('site') if isinstance(body,dict) else None
                    if not isinstance(site,str) or not re.fullmatch('[a-f0-9]{64}',site):raise Invalid('invalid site id')
                    with store.db() as c:
                        already=c.execute('SELECT 1 FROM sites WHERE hub=? AND site=?',(h['id'],site)).fetchone() is not None
                        current=store.count(c,h['account'])+(0 if already else 1)
                        usage=store.result(c,h,utc())
                    # Sites within the included allowance must be admitted without Stripe
                    # state. Requiring a customer or a Meter event here would block the
                    # very first free site before a paid subscription exists. Only the
                    # eleventh and later site is conditional on successful billing.
                    billing=sync_stripe_meter(
                        store,h['account'],usage['month'],current,usage['sequence'],
                        raise_on_error=current > included_sites(),
                    )
                    r={'allowed':True,'current':current,'included_sites':included_sites(),'billing_sync':billing}
                elif self.command=='POST' and self.path=='/v1/support/ask':
                    # Hub-token gated, same credential as /v1/snapshot: this is the
                    # connected customer's support channel, not a public endpoint.
                    # 404s when unconfigured so an unfinished deployment doesn't advertise it.
                    key=anthropic_api_key()
                    if not key:return self.reply(404,{'error':'not_found'})
                    with store.db() as c:h=store.auth(c,token)
                    # Tighter than the global IP limiter: each answer costs real money,
                    # so the cap is per-hub rather than per-IP.
                    if rate_limited('support:'+h['id'],20,3600):
                        store.audit('http','rate_limited',redact_path(self.path));return self.reply(429,{'error':'rate_limited'})
                    size=int(self.headers.get('Content-Length','0'))
                    if not 0<size<=8000:raise Invalid('payload size')
                    body=json.loads(self.rfile.read(size))
                    question=body.get('question') if isinstance(body,dict) else None
                    if not isinstance(question,str) or not (1<=len(question)<=2000):raise Invalid('invalid question')
                    answer,escalate=ask_support_bot(question,key)
                    r={'answer':answer,'escalate':escalate}
                elif self.command=='POST' and self.path=='/v1/stripe/test-checkout':
                    # Compatibility shim for an already-connected hub upgrading itself to a
                    # paid plan from inside its own WordPress admin -- distinct from the
                    # public, anonymous /v1/signup flow above, which is for a brand new
                    # customer who has not connected a hub yet. Checkout still runs through
                    # create_checkout_session()/handle_stripe_event() like /v1/signup does, so
                    # the resulting subscription gets linked via the normal
                    # customer.subscription.created webhook; the hub itself is already
                    # provisioned, so /v1/signup's own provisioning step on
                    # checkout.session.completed just no-ops for it (hub already exists).
                    with store.db() as c:h=store.auth(c,token)
                    key=stripe_secret_key();price_id=os.environ.get('STRIPE_PRICE_ID','')
                    overage_price_id=os.environ.get('STRIPE_OVERAGE_PRICE_ID','')
                    if not (key and price_id and overage_price_id):raise RuntimeError('Stripe test checkout is not configured')
                    size=int(self.headers.get('Content-Length','0'))
                    if not 0<size<=4000:raise Invalid('payload size')
                    body=json.loads(self.rfile.read(size))
                    if not isinstance(body,dict):raise Invalid('expected an object')
                    success_url=body.get('success_url','');cancel_url=body.get('cancel_url','')
                    state=store.stripe_account_state(h['account'])
                    if state['subscription_id']:
                        live=stripe_get('subscriptions/'+state['subscription_id'],key)
                        if live.get('status') in ('active','trialing','past_due','unpaid'):raise Conflict()
                    mode=stripe_mode(key)
                    session=create_checkout_session(h['account'],h['id'],price_id,success_url,cancel_url,key,overage_price_id=overage_price_id,allow_live=stripe_live_enabled())
                    r={'mode':mode,'checkout_url':session['url']}
                elif self.command=='GET' and self.path=='/v1/stripe/test-status':
                    # Same shim family as test-checkout above: status for the hub's own
                    # account, re-verified live against Stripe rather than trusting whatever a
                    # possibly-delayed or out-of-order webhook last recorded locally. Also
                    # backs the WordPress "contract check" screen, so this bundles webhook
                    # receipt and overage figures alongside the subscription status rather
                    # than making that screen call three separate endpoints.
                    with store.db() as c:
                        h=store.auth(c,token)
                        usage=store.result(c,h,utc())
                    key=stripe_secret_key()
                    state=store.stripe_account_state(h['account'])
                    if not (key and state['subscription_id']):
                        r={'mode':stripe_mode(key) if key else 'test','subscription_status':'none','updated':utc(),'cancellation_pending':False,'cancellation_at':0}
                    else:
                        live=stripe_get('subscriptions/'+state['subscription_id'],key)
                        cancel_at=live.get('cancel_at')
                        pending=bool(live.get('cancel_at_period_end')) or (type(cancel_at) is int and cancel_at>0)
                        period=live.get('current_period_end')
                        if type(period) is not int or period<0:period=cancel_at if type(cancel_at) is int and cancel_at>=0 else 0
                        r={'mode':stripe_mode(key),'subscription_status':live.get('status',''),'updated':utc(),
                           'cancellation_pending':pending,'cancellation_at':period if pending else 0}
                    r.update(store.webhook_state(h['account']))
                    r['overage_sites']=usage['overage_sites']
                    price=overage_price_info(key) if key else None
                    if price:
                        r['overage_unit_amount']=price['unit_amount'];r['overage_currency']=price['currency']
                        r['overage_amount']=price['unit_amount']*usage['overage_sites']
                    else:
                        r['overage_unit_amount']=None;r['overage_currency']=None;r['overage_amount']=None
                elif self.command=='POST' and self.path=='/v1/stripe/test-portal':
                    # Same shim family: open a Stripe-hosted portal for the hub's own account's
                    # customer, recorded from the customer.subscription.created webhook (see
                    # handle_stripe_event) rather than the management-token flow above, which
                    # only exists for accounts created through the public /v1/signup path.
                    with store.db() as c:h=store.auth(c,token)
                    key=stripe_secret_key()
                    size=int(self.headers.get('Content-Length','0'))
                    if not 0<size<=4000:raise Invalid('payload size')
                    body=json.loads(self.rfile.read(size))
                    if not isinstance(body,dict):raise Invalid('expected an object')
                    state=store.stripe_account_state(h['account'])
                    if not (key and state['customer_id']):raise Invalid('no Stripe customer on file for this account yet')
                    session=create_portal_session(state['customer_id'],body.get('return_url',''),key,allow_live=stripe_live_enabled())
                    r={'mode':stripe_mode(key),'portal_url':session['url']}
                elif self.command=='POST' and self.path=='/v1/admin/provision':
                    # Disabled unless ADMIN_TOKEN is set; exists only so hub tokens can be
                    # issued on hosts with no shell access (e.g. a free-tier PaaS).
                    admin=os.environ.get('ADMIN_TOKEN','')
                    given=self.headers.get('X-Admin-Token','')
                    if not admin or not hmac.compare_digest(given,admin):raise Unauthorized()
                    size=int(self.headers.get('Content-Length','0'))
                    if not 0<size<=4000:raise Invalid('payload size')
                    body=json.loads(self.rfile.read(size))
                    if not isinstance(body,dict):raise Invalid('expected an object')
                    r={'hub_token':store.provision(body.get('account'),body.get('hub'),int(body.get('base',price_base_usd_cents())),int(body.get('unit',price_unit_usd_cents())),(int(body['anchor_day']) if 'anchor_day' in body else None)),'mode':'pilot'}
                elif self.command=='POST' and self.path=='/v1/admin/revoke':
                    # Same admin gate as provision; the mirror-image operation for ending a hub's access.
                    admin=os.environ.get('ADMIN_TOKEN','')
                    given=self.headers.get('X-Admin-Token','')
                    if not admin or not hmac.compare_digest(given,admin):raise Unauthorized()
                    size=int(self.headers.get('Content-Length','0'))
                    if not 0<size<=4000:raise Invalid('payload size')
                    body=json.loads(self.rfile.read(size))
                    if not isinstance(body,dict) or not isinstance(body.get('hub'),str):raise Invalid('expected a hub id')
                    store.revoke(body['hub']);r={'revoked':body['hub']}
                elif self.command=='POST' and self.path in ('/v1/admin/suspend','/v1/admin/unsuspend'):
                    # Same admin gate; freezes/unfreezes every hub under an account at once (delinquency handling).
                    admin=os.environ.get('ADMIN_TOKEN','')
                    given=self.headers.get('X-Admin-Token','')
                    if not admin or not hmac.compare_digest(given,admin):raise Unauthorized()
                    size=int(self.headers.get('Content-Length','0'))
                    if not 0<size<=4000:raise Invalid('payload size')
                    body=json.loads(self.rfile.read(size))
                    if not isinstance(body,dict) or not isinstance(body.get('account'),str):raise Invalid('expected an account id')
                    if self.path=='/v1/admin/suspend':store.suspend(body['account'])
                    else:store.unsuspend(body['account'])
                    r={'account':body['account'],'suspended':self.path=='/v1/admin/suspend'}
                elif self.command=='POST' and self.path=='/v1/stripe/webhook':
                    # Disabled unless STRIPE_WEBHOOK_SECRET is set.
                    secret=os.environ.get('STRIPE_WEBHOOK_SECRET','')
                    if not secret:raise Unauthorized()
                    size=int(self.headers.get('Content-Length','0'))
                    if not 0<size<=65536:raise Invalid('payload size')
                    body=self.rfile.read(size)
                    try:event=verify_webhook(body,self.headers.get('Stripe-Signature'),secret)
                    except ValueError:raise Unauthorized()
                    is_new=store.record_stripe_event(event)
                    r={'type':event.get('type'),'new':is_new}
                    # Only act the first time an event is seen; Stripe redelivers at-least-once.
                    if is_new:r.update(handle_stripe_event(store,event))
                elif self.command=='POST' and self.path=='/v1/signup':
                    # Public, unauthenticated by design (this is how a new customer starts).
                    # 404s instead of 401 when unconfigured, so an unfinished deployment
                    # doesn't advertise a half-built signup flow.
                    price_id=os.environ.get('STRIPE_PRICE_ID','');overage_price_id=os.environ.get('STRIPE_OVERAGE_PRICE_ID','');success_url=os.environ.get('SIGNUP_SUCCESS_URL','')
                    cancel_url=os.environ.get('SIGNUP_CANCEL_URL','');key=stripe_secret_key()
                    if not (price_id and overage_price_id and success_url and cancel_url and key):return self.reply(404,{'error':'not_found'})
                    if rate_limited(client_key(self.headers,self.client_address[0])):store.audit('http','rate_limited',redact_path(self.path));return self.reply(429,{'error':'rate_limited'})
                    size=int(self.headers.get('Content-Length','0'))
                    if not 0<=size<=4000:raise Invalid('payload size')
                    body=json.loads(self.rfile.read(size)) if size else {}
                    if not isinstance(body,dict):raise Invalid('expected an object')
                    email=body.get('email')
                    if email is not None and (not isinstance(email,str) or not re.fullmatch(r'[^@\s]{1,64}@[^@\s]{1,190}\.[^@\s]{2,24}',email)):raise Invalid('invalid email')
                    locale=body.get('locale','ja')
                    if locale not in ('ja','en'):raise Invalid('invalid locale')
                    # account/hub are never taken from the request: random IDs prevent
                    # guessing or colliding with an existing customer.
                    account='acct-'+secrets.token_hex(8);hub='hub-'+secrets.token_hex(8)
                    base=int(os.environ.get('SIGNUP_BASE',str(price_base_usd_cents())));unit=int(os.environ.get('SIGNUP_UNIT',str(price_unit_usd_cents())))
                    session=create_checkout_session(account,hub,price_id,signup_success_url(success_url),cancel_url,key,customer_email=email,base=base,unit=unit,overage_price_id=overage_price_id,locale=locale,allow_live=stripe_live_enabled())
                    r={'url':session['url']}
                elif self.command=='POST' and self.path=='/v1/signup/free':
                    # Free-tier signup: provisions a hub without going through Stripe
                    # Checkout. Billing itself stays with /v1/registration-check, which
                    # already makes the eleventh and later site conditional on a
                    # successful Stripe sync, so skipping Checkout here cannot skip a
                    # charge. Same rate limit and payload caps as the paid signup above.
                    if not stripe_signup_available():return self.reply(404,{'error':'not_found'})
                    if rate_limited(client_key(self.headers,self.client_address[0])):store.audit('http','rate_limited',redact_path(self.path));return self.reply(429,{'error':'rate_limited'})
                    size=int(self.headers.get('Content-Length','0'))
                    if not 0<=size<=4000:raise Invalid('payload size')
                    body=json.loads(self.rfile.read(size)) if size else {}
                    if not isinstance(body,dict):raise Invalid('expected an object')
                    email=body.get('email')
                    # Email is required on the free path: the token is delivered by mail,
                    # so a request without a valid address must not provision a hub.
                    if not isinstance(email,str) or not re.fullmatch(r'[^@\s]{1,64}@[^@\s]{1,190}\.[^@\s]{2,24}',email):raise Invalid('email required')
                    locale=body.get('locale','ja')
                    if locale not in ('ja','en'):raise Invalid('invalid locale')
                    account='acct-'+secrets.token_hex(8);hub='hub-'+secrets.token_hex(8)
                    token=store.provision(account,hub,price_base_usd_cents(),price_unit_usd_cents())
                    delivered=False
                    if email:
                        try:
                            subject='Your AutoRepair AI Hosting access is ready' if locale=='en' else 'ご利用開始のご案内'
                            mailer.send(email,subject,mailer.hub_token_email_body(account,hub,token,None,locale=locale));delivered=True
                        except Exception as exc:
                            # The hub exists either way; a mail failure must not 500 a
                            # successful provisioning. The token stays on screen.
                            store.audit('http','mail_failed',redact_path(self.path)+' '+str(exc)[:80])
                    r={'hub':hub,'hub_token':token,'included_sites':included_sites(),'email_delivered':delivered}
                else:return self.reply(404,{'error':'not_found'})
                self.reply(200,r)
            except Unauthorized:
                store.audit('http','unauthorized',redact_path(self.path));self.reply(401,{'error':'unauthorized'})
            except Conflict:
                store.audit('http','sequence_conflict',redact_path(self.path));self.reply(409,{'error':'sequence_conflict'})
            except (Invalid,ValueError,UnicodeError) as exc:
                store.audit('http','invalid_request',redact_path(self.path)+' '+str(exc)[:80]);self.reply(400,{'error':'invalid_request'})
            except Exception as exc:
                store.audit('http','unavailable',redact_path(self.path)+' '+str(exc)[:80]);self.reply(503,{'error':'temporarily_unavailable'})
        def do_GET(self):self.dispatch()
        def do_POST(self):self.dispatch()
    return Handler

def alert_loop(store,to_addr,threshold_hours=48,interval_hours=6,sleep=time.sleep):
    """Background webhook-freshness watchdog: emails when an account has not received a
    verified Stripe webhook for threshold_hours hours. Runs inside the web service so it can
    read the same SQLite file (a separate Render Cron Job cannot mount this service's disk).
    Best-effort: every failure is swallowed so monitoring can never take the API down."""
    while True:
        try:
            stale=store.stale_webhook_accounts(threshold_hours)
            if stale:
                body=('中央サーバーのStripe Webhookが%d時間以上受信されていません。\n'
                      '契約・課金の反映が止まっている可能性があります。\n\n'%threshold_hours)
                body+='\n'.join('・%s 最終受信: %s (%s)'%(x['account'],x['last_webhook_at'] or 'なし',x['last_webhook_type'] or '-') for x in stale)+'\n'
                mailer.send(to_addr,'[AutoRepair中央] Webhook未受信の警告',body)
        except Exception:pass
        sleep(max(60.0,float(interval_hours)*3600.0))
def reconcile_loop(store,to_addr,day=5,interval_hours=6,from_stripe=False,sleep=time.sleep,now_fn=None):
    """Monthly billing reconciliation, run inside the web service for the same reason as
    alert_loop: a separate Render Cron Job cannot mount this service's disk. Once per calendar
    month, on or after `day`, compare observed peaks with recorded payments and email the
    result. Writes only when from_stripe is on, and then only through record_payment().
    Best-effort: every failure is swallowed so monitoring can never take the API down."""
    now_fn=now_fn or utc
    while True:
        try:
            now=now_fn();stamp=now[:7]
            done=any(r['mode']=='monthly' and (r['started'] or '').startswith(stamp)
                     for r in store.reconciliation_runs(50))
            if not done and int(now[8:10])>=day:
                month=store.latest_month()
                rows=store.reconcile_month(month) if month else []
                recorded=0;note=''
                if from_stripe:
                    key=os.environ.get('STRIPE_SECRET_KEY','')
                    if not key:note='\n(Stripe照合はスキップ: STRIPE_SECRET_KEY 未設定)\n'
                    else:
                        results=[]
                        for acct in store.account_ids():
                            try:results.append(backfill_account(store,acct,key,apply=True,now=now))
                            except Exception as exc:results.append({'account':acct,'skipped':True,'reason':'error: '+str(exc),'actions':[]})
                        recorded=sum(1 for r in results for x in (r.get('actions') or []) if x.get('action')=='recorded')
                        note='\nStripe照合で記録した件数: %d\n'%recorded
                        rows=store.reconcile_month(month) if month else rows
                bad=[r for r in rows if r['state'] in ('missing_payment','amount_mismatch','unpaid')]
                body='[AutoRepair中央] 月次突合レポート (%s)\n\n'%stamp
                body+='対象月: %s\n'%(month or '観測なし')
                body+=note+'\n'
                body+='\n'.join('・%s 観測peak=%s 請求予定=%s 記録=%s(%s) 判定=%s'%(
                        r['account'],r['peak'],yen_text(r['expected_usd_cents']),yen_text(r['recorded_usd_cents']),r['recorded_status'],r['state']) for r in rows)
                body+='\n\n要確認: %d件\n'%len(bad)
                store.record_reconciliation(now,'monthly',bool(from_stripe),len(rows),recorded,
                                            json.dumps(rows,ensure_ascii=False),now=now)
                mailer.send(to_addr,'[AutoRepair中央] 月次突合レポート (%s)'%stamp,body)
        except Exception:pass
        sleep(max(60.0,float(interval_hours)*3600.0))
if __name__=='__main__':
    p=argparse.ArgumentParser();p.add_argument('--db',default=os.environ.get('AAIHB_DB','usage.sqlite3'));sub=p.add_subparsers(dest='command',required=True)
    s=sub.add_parser('serve')
    # Loopback stays the default; a PaaS container needs 0.0.0.0 to accept the
    # platform's own TLS-terminating edge proxy, so that must be opted into.
    s.add_argument('--host',default=os.environ.get('AAIHB_HOST','127.0.0.1'))
    s.add_argument('--port',type=int,default=int(os.environ.get('PORT',os.environ.get('AAIHB_PORT','8787'))))
    s=sub.add_parser('provision');s.add_argument('account');s.add_argument('hub');s.add_argument('--base',type=int,default=None);s.add_argument('--unit',type=int,default=None);s.add_argument('--anchor-day',type=int,default=None,help='billing day of month (1-28); defaults to the day this account is first provisioned')
    s=sub.add_parser('export');s.add_argument('account');s.add_argument('period',help='billing period start date (YYYY-MM-DD), as shown in observation results');s.add_argument('--force',action='store_true',help='export even if hubs have not reported since the period ended and the 72h grace window has not passed')
    s=sub.add_parser('revoke');s.add_argument('hub',help='hub id to permanently deny further sync/status requests from; its already-recorded peaks are unaffected')
    s=sub.add_parser('suspend');s.add_argument('account',help='freeze every hub under this account (e.g. non-payment); site counts are kept as-is, only new sync/status requests are denied')
    s=sub.add_parser('unsuspend');s.add_argument('account')
    s=sub.add_parser('alert');s.add_argument('--hours',type=int,default=48,help='flag accounts whose last verified webhook is older than this many hours');s.add_argument('--to',default=os.environ.get('ALERT_TO',''),help='recipient address; defaults to ALERT_TO');s.add_argument('--dry-run',action='store_true',help='report only, send no email')
    s=sub.add_parser('reconcile',help='compare observed peaks with recorded payments; --from-stripe reads paid invoices and backfills what a missed webhook dropped')
    s.add_argument('--month',help='billing month to compare (YYYY-MM-DD); defaults to the newest month we have observed')
    s.add_argument('--from-stripe',action='store_true',help="read each account's paid invoices from Stripe and backfill missing payments")
    s.add_argument('--apply',action='store_true',help='with --from-stripe, actually record the missing payments (default: report only, nothing is written)')
    s.add_argument('--account',help='limit the Stripe backfill to one account id')
    s.add_argument('--notify',action='store_true',help='also email this report to RECONCILE_TO (falls back to ALERT_TO)')
    s=sub.add_parser('backup');s.add_argument('target',help='path to write a consistent point-in-time copy to; safe to run against a live server')
    s=sub.add_parser('check',help='run PRAGMA integrity_check and exit non-zero if it finds damage')
    a=p.parse_args();os.umask(0o077);store=Store(a.db)
    if a.command=='provision':print(json.dumps({'hub_token':store.provision(a.account,a.hub,a.base,a.unit,a.anchor_day),'mode':'pilot'}))
    elif a.command=='export':print(json.dumps(store.export(a.account,a.period,force=a.force)))
    elif a.command=='revoke':store.revoke(a.hub);print(json.dumps({'revoked':a.hub}))
    elif a.command=='suspend':store.suspend(a.account);print(json.dumps({'account':a.account,'suspended':True}))
    elif a.command=='unsuspend':store.unsuspend(a.account);print(json.dumps({'account':a.account,'suspended':False}))
    elif a.command=='alert':
        stale=store.stale_webhook_accounts(a.hours)
        payload={'checked_hours':a.hours,'count':len(stale),'stale_accounts':stale}
        if not stale:print(json.dumps(payload))
        elif a.dry_run:print(json.dumps(dict(payload,sent=False,dry_run=True)))
        elif not a.to:print(json.dumps(dict(payload,sent=False,error='ALERT_TO not configured')));sys.exit(2)
        else:
            body=('中央サーバーのStripe Webhookが%d時間以上受信されていません。\n'
                  '契約・課金の反映が止まっている可能性があります。\n\n'%a.hours)
            body+='\n'.join('・%s 最終受信: %s (%s)'%(x['account'],x['last_webhook_at'] or 'なし',x['last_webhook_type'] or '-') for x in stale)+'\n'
            mailer.send(a.to,'[AutoRepair中央] Webhook未受信の警告',body)
            print(json.dumps(dict(payload,sent=True,to=a.to)))
    elif a.command=='reconcile':
        started=utc()
        if a.from_stripe:
            key=os.environ.get('STRIPE_SECRET_KEY','')
            if not key:print(json.dumps({'error':'STRIPE_SECRET_KEY not configured'}));sys.exit(2)
            targets=[a.account] if a.account else store.account_ids()
            results=[]
            for acct in targets:
                try:results.append(backfill_account(store,acct,key,apply=a.apply,now=started))
                except Exception as exc:results.append({'account':acct,'skipped':True,'reason':'error: '+str(exc),'actions':[]})
            recorded=sum(1 for r in results for x in (r.get('actions') or []) if x.get('action')=='recorded')
            store.record_reconciliation(started,'stripe',a.apply,len(targets),recorded,json.dumps(results,ensure_ascii=False))
            print(json.dumps({'mode':'stripe','apply':a.apply,'accounts':len(targets),'recorded':recorded,'results':results},ensure_ascii=False))
        else:
            month=a.month or store.latest_month()
            if not month:print(json.dumps({'error':'no observed month yet; pass --month YYYY-MM-DD'}));sys.exit(2)
            rows=store.reconcile_month(month)
            store.record_reconciliation(started,'local',False,len(rows),0,json.dumps(rows,ensure_ascii=False))
            print(json.dumps({'mode':'local','month':month,'rows':rows},ensure_ascii=False))
            if a.notify:
                to=os.environ.get('RECONCILE_TO') or os.environ.get('ALERT_TO','')
                if not to:print(json.dumps({'error':'RECONCILE_TO/ALERT_TO not configured'}));sys.exit(2)
                bad=[r for r in rows if r['state'] in ('missing_payment','amount_mismatch','unpaid')]
                body='[AutoRepair中央] 月次突合レポート (手動実行)\n\n対象月: %s\n\n'%month
                body+='\n'.join('・%s 観測peak=%s 請求予定=%s 記録=%s(%s) 判定=%s'%(
                        r['account'],r['peak'],yen_text(r['expected_usd_cents']),yen_text(r['recorded_usd_cents']),r['recorded_status'],r['state']) for r in rows)
                body+='\n\n要確認: %d件\n'%len(bad)
                mailer.send(to,'[AutoRepair中央] 月次突合レポート (手動実行)',body)
                print(json.dumps({'notified_to':to,'rows':len(rows),'needs_review':len(bad)},ensure_ascii=False))
    elif a.command=='backup':store.backup(a.target);print(json.dumps({'backed_up_to':a.target}))
    elif a.command=='check':
        result=store.check();print(json.dumps({'integrity_check':result}))
        if result!='ok':sys.exit(1)
    else:
        # Threaded because each request opens its own SQLite connection (see Store.db) and
        # closes it before returning; a single slow client must not stall every other hub.
        if os.environ.get('ALERT_TO'):
            threading.Thread(target=alert_loop,args=(store,os.environ['ALERT_TO'],int(os.environ.get('ALERT_HOURS','48')),float(os.environ.get('ALERT_INTERVAL_HOURS','6'))),daemon=True).start()
        if os.environ.get('RECONCILE_TO') or os.environ.get('ALERT_TO'):
            threading.Thread(target=reconcile_loop,args=(store,os.environ.get('RECONCILE_TO') or os.environ['ALERT_TO'],int(os.environ.get('RECONCILE_DAY','5')),float(os.environ.get('RECONCILE_INTERVAL_HOURS','6')),os.environ.get('RECONCILE_FROM_STRIPE','0')=='1'),daemon=True).start()
        ThreadingHTTPServer((a.host,a.port),handler(store)).serve_forever()
