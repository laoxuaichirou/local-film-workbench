"""Self-hosted accounts, opaque sessions and owner-issued invitations.

This owns our identity system; it does not impersonate source-site SSO/email.
Raw passwords/tokens never enter public job or project evidence records.
"""
from __future__ import annotations
import hashlib,hmac,re,secrets,sqlite3,threading,time,uuid
from pathlib import Path
from app import Problem


def token_hash(value):
    return hashlib.sha256(str(value).encode()).hexdigest()


class Accounts:
    def __init__(self,directory):
        self.root=Path(directory).resolve();self.root.mkdir(parents=True,exist_ok=True)
        self.lock=threading.RLock()
        self.db=sqlite3.connect(self.root/'accounts.sqlite3',check_same_thread=False)
        self.db.row_factory=sqlite3.Row
        self.db.executescript('''PRAGMA journal_mode=WAL;
        CREATE TABLE IF NOT EXISTS users(id TEXT PRIMARY KEY,username TEXT UNIQUE NOT NULL,
          display_name TEXT NOT NULL,salt TEXT NOT NULL,password_hash TEXT NOT NULL,
          role TEXT NOT NULL,disabled INTEGER NOT NULL DEFAULT 0,created REAL NOT NULL);
        CREATE TABLE IF NOT EXISTS sessions(token_hash TEXT PRIMARY KEY,user_id TEXT NOT NULL,
          csrf TEXT NOT NULL,expires REAL NOT NULL,last_seen REAL NOT NULL);
        CREATE TABLE IF NOT EXISTS invitations(token_hash TEXT PRIMARY KEY,expires REAL NOT NULL,
          created_by TEXT NOT NULL,used_by TEXT);
        CREATE TABLE IF NOT EXISTS resets(token_hash TEXT PRIMARY KEY,user_id TEXT NOT NULL,
          expires REAL NOT NULL,used INTEGER NOT NULL DEFAULT 0);
        CREATE TABLE IF NOT EXISTS reset_requests(username TEXT PRIMARY KEY,at REAL NOT NULL);
        CREATE TABLE IF NOT EXISTS failures(key TEXT PRIMARY KEY,count INTEGER NOT NULL,until REAL NOT NULL);
        CREATE TABLE IF NOT EXISTS audit(seq INTEGER PRIMARY KEY,user_id TEXT,action TEXT NOT NULL,
          target TEXT,at REAL NOT NULL);
        ''');self.db.commit()

    def close(self):
        self.db.close()

    @staticmethod
    def public(row):
        return {k:row[k]for k in ('id','username','display_name','role','disabled','created')}

    def configured(self):
        with self.lock:return bool(self.db.execute('SELECT 1 FROM users LIMIT 1').fetchone())

    def audit(self,user,action,target=None):
        self.db.execute('INSERT INTO audit(user_id,action,target,at) VALUES(?,?,?,?)',(user,action,target,time.time()))

    @staticmethod
    def normalize(name):
        name=str(name).strip().casefold()
        if not re.fullmatch(r'[a-z0-9][a-z0-9_.@+-]{2,79}',name):
            raise Problem('账号使用3–80位英文字母、数字或邮箱格式。',422)
        return name

    @staticmethod
    def password(value,salt=None):
        if not isinstance(value,str)or not 8<=len(value)<=128:
            raise Problem('密码须为8–128个字符。',422)
        salt=salt or secrets.token_hex(16)
        result=hashlib.scrypt(value.encode(),salt=bytes.fromhex(salt),n=16384,r=8,p=1,maxmem=64*1024*1024)
        return salt,result.hex()

    def _create(self,body,role):
        name=self.normalize(body.get('username',''))
        display=str(body.get('display_name')or name).strip()[:80]
        if not display:raise Problem('请填写显示名称。',422)
        salt,password=self.password(body.get('password'))
        identity=uuid.uuid4().hex
        try:self.db.execute('INSERT INTO users VALUES(?,?,?,?,?,?,?,?)',(identity,name,display,salt,password,role,0,time.time()))
        except sqlite3.IntegrityError:raise Problem('该账号无法注册，请换一个名称或登录。',409)
        self.audit(identity,'account_created',role)
        return identity

    def setup(self,body):
        with self.lock:
            self.db.execute('BEGIN IMMEDIATE')
            try:
                if self.configured():raise Problem('管理员已创建，请登录。',409)
                user=self._create(body,'owner');self.db.commit()
            except Exception:self.db.rollback();raise
        return self.new_session(user)

    def invite(self,actor):
        self.require_owner(actor)
        value=secrets.token_urlsafe(32);expires=time.time()+86400
        with self.lock:
            self.db.execute('INSERT INTO invitations VALUES(?,?,?,NULL)',(token_hash(value),expires,actor['id']))
            self.audit(actor['id'],'invitation_created');self.db.commit()
        return {'invite_token':value,'expires':expires,'role':'member'}

    def register(self,body):
        with self.lock:
            self.db.execute('BEGIN IMMEDIATE')
            try:
                invitation=self.db.execute('SELECT * FROM invitations WHERE token_hash=?',(token_hash(body.get('invite_token','')),)).fetchone()
                if not invitation or invitation['used_by']or invitation['expires']<=time.time():raise Problem('邀请已过期或已使用。',403)
                user=self._create(body,'member')
                self.db.execute('UPDATE invitations SET used_by=? WHERE token_hash=?',(user,invitation['token_hash']));self.db.commit()
            except Exception:self.db.rollback();raise
        return self.new_session(user)

    def new_session(self,user):
        value=secrets.token_urlsafe(40);csrf=secrets.token_urlsafe(32);now=time.time()
        with self.lock:
            row=self.db.execute('SELECT * FROM users WHERE id=?',(user,)).fetchone()
            if not row or row['disabled']:raise Problem('当前账号无法登录。',403)
            self.db.execute('INSERT INTO sessions VALUES(?,?,?,?,?)',(token_hash(value),user,csrf,now+12*3600,now));self.db.commit()
        return {'user':self.public(row),'csrf':csrf,'session_token':value,'expires':now+12*3600}

    def login(self,body,peer='local'):
        name=self.normalize(body.get('username',''));key=token_hash(peer+'|'+name);now=time.time()
        with self.lock:
            fail=self.db.execute('SELECT * FROM failures WHERE key=?',(key,)).fetchone()
            if fail and fail['until']>now and fail['count']>=5:raise Problem('尝试过于频繁，请稍后再试。',429)
            row=self.db.execute('SELECT * FROM users WHERE username=?',(name,)).fetchone()
            # Perform the same password derivation for unknown accounts.
            try:_,candidate=self.password(body.get('password'),row['salt']if row else'00'*16)
            except Problem:candidate=''
            if not row or row['disabled']or not hmac.compare_digest(candidate,row['password_hash']):
                count=(fail['count']if fail and fail['until']>now else 0)+1
                self.db.execute('INSERT INTO failures VALUES(?,?,?) ON CONFLICT(key) DO UPDATE SET count=excluded.count,until=excluded.until',(key,count,now+300));self.db.commit()
                raise Problem('账号或密码不正确。',401)
            self.db.execute('DELETE FROM failures WHERE key=?',(key,));self.audit(row['id'],'login');self.db.commit()
        return self.new_session(row['id'])

    def session(self,value):
        if not value:return None
        now=time.time()
        with self.lock:
            row=self.db.execute('SELECT s.csrf,s.expires,s.last_seen,u.* FROM sessions s JOIN users u ON u.id=s.user_id WHERE s.token_hash=?',(token_hash(value),)).fetchone()
            if not row or row['disabled']or row['expires']<=now or row['last_seen']<now-3600:return None
            if now-row['last_seen']>=60:
                self.db.execute('UPDATE sessions SET last_seen=? WHERE token_hash=?',(now,token_hash(value)));self.db.commit()
        return {'user':self.public(row),'csrf':row['csrf'],'expires':row['expires']}

    def logout(self,value):
        with self.lock:
            row=self.db.execute('SELECT user_id FROM sessions WHERE token_hash=?',(token_hash(value),)).fetchone()
            self.db.execute('DELETE FROM sessions WHERE token_hash=?',(token_hash(value),))
            if row:self.audit(row['user_id'],'logout')
            self.db.commit()

    @staticmethod
    def require_owner(user):
        if not user or user['role']!='owner':raise Problem('仅管理员可执行该操作。',403)

    def users(self,actor):
        self.require_owner(actor)
        with self.lock:return [self.public(r)for r in self.db.execute('SELECT * FROM users ORDER BY created')]

    def profile(self,user,body):
        value=str(body.get('display_name','')).strip()
        if not 1<=len(value)<=80:raise Problem('显示名称须为1–80字。',422)
        with self.lock:
            self.db.execute('UPDATE users SET display_name=? WHERE id=?',(value,user['id']));self.audit(user['id'],'profile_updated');self.db.commit()
        return {'saved':True}

    def change_password(self,user,body):
        with self.lock:
            row=self.db.execute('SELECT * FROM users WHERE id=?',(user['id'],)).fetchone()
            _,old=self.password(body.get('old_password'),row['salt'])
            if not hmac.compare_digest(old,row['password_hash']):raise Problem('原密码不正确。',403)
            salt,value=self.password(body.get('new_password'))
            self.db.execute('UPDATE users SET salt=?,password_hash=? WHERE id=?',(salt,value,user['id']))
            self.db.execute('UPDATE resets SET used=1 WHERE user_id=?',(user['id'],))
            self.db.execute('DELETE FROM sessions WHERE user_id=?',(user['id'],));self.audit(user['id'],'password_changed');self.db.commit()
        return {'changed':True,'sign_in_required':True}

    def request_reset(self,body):
        name=self.normalize(body.get('username',''))
        with self.lock:
            if self.db.execute('SELECT 1 FROM users WHERE username=?',(name,)).fetchone():
                self.db.execute('INSERT INTO reset_requests VALUES(?,?) ON CONFLICT(username) DO UPDATE SET at=excluded.at',(name,time.time()));self.db.commit()
        return {'message':'如账号存在，管理员可以为你生成一次性重置链接。此本地部署未发送邮件。'}

    def reset_requests(self,actor):
        self.require_owner(actor)
        with self.lock:return [dict(r)for r in self.db.execute('SELECT r.username,r.at,u.id AS user_id FROM reset_requests r JOIN users u ON u.username=r.username ORDER BY r.at DESC')]

    def issue_reset(self,actor,target):
        self.require_owner(actor);value=secrets.token_urlsafe(32);expires=time.time()+1800
        with self.lock:
            if not self.db.execute('SELECT 1 FROM users WHERE id=?',(target,)).fetchone():raise Problem('账号不存在。',404)
            self.db.execute('INSERT INTO resets VALUES(?,?,?,0)',(token_hash(value),target,expires));self.audit(actor['id'],'reset_issued',target);self.db.commit()
        return {'reset_token':value,'expires':expires}

    def reset(self,body):
        salt,password=self.password(body.get('new_password'));now=time.time()
        with self.lock:
            self.db.execute('BEGIN IMMEDIATE')
            try:
                row=self.db.execute('SELECT * FROM resets WHERE token_hash=?',(token_hash(body.get('reset_token','')),)).fetchone()
                if not row or row['used']or row['expires']<=now:raise Problem('重置链接已过期或已使用。',403)
                self.db.execute('UPDATE users SET salt=?,password_hash=? WHERE id=?',(salt,password,row['user_id']))
                self.db.execute('UPDATE resets SET used=1 WHERE user_id=?',(row['user_id'],))
                self.db.execute('DELETE FROM sessions WHERE user_id=?',(row['user_id'],))
                self.db.execute('DELETE FROM reset_requests WHERE username=(SELECT username FROM users WHERE id=?)',(row['user_id'],))
                self.audit(row['user_id'],'password_reset');self.db.commit()
            except Exception:self.db.rollback();raise
        return {'changed':True,'sign_in_required':True}

    def disable(self,actor,target,value):
        self.require_owner(actor)
        if target==actor['id']:raise Problem('不能在当前会话停用自己。',409)
        if type(value)is not bool:raise Problem('账号状态无效。',422)
        with self.lock:
            row=self.db.execute('SELECT * FROM users WHERE id=?',(target,)).fetchone()
            if not row:raise Problem('账号不存在。',404)
            if row['role']=='owner':raise Problem('管理员账号不通过此操作停用。',409)
            self.db.execute('UPDATE users SET disabled=? WHERE id=?',(int(value),target))
            if value:self.db.execute('DELETE FROM sessions WHERE user_id=?',(target,))
            self.audit(actor['id'],'account_disabled'if value else'account_enabled',target);self.db.commit()
        return {'saved':True}
