"""Durable real-generation jobs. Resource permission is an operator-side input.

The browser cannot supply endpoints, credentials, arbitrary nodes or a resource
approval. An unknown submission is reconciled with its original identity.
"""
from __future__ import annotations
import base64,copy,hashlib,json,math,re,secrets,sqlite3,sys,threading,time,uuid
from datetime import datetime
from pathlib import Path
from PIL import Image,ImageChops,ImageOps
import shutil,subprocess
import app
from integration.execution import collect_comfy_outputs
from .transports import ComfyClient,RunningHubClient,RemoteRejected,TransportUnknown
AI_CREDENTIAL = Path(__file__).resolve().parent / 'disabled-legacy-credential'
AI_SHARED = AI_CREDENTIAL
AI_ORIGIN = 'https://www.runninghub.ai'

ROOT=Path(__file__).resolve().parents[1]
TERMINAL={'Success','Failed','Cancelled','Interrupted'}
canonical=lambda value:json.dumps(value,ensure_ascii=False,sort_keys=True,separators=(',',':'),allow_nan=False)
sha=lambda raw:hashlib.sha256(raw).hexdigest()

class ReservationRevoked(app.Problem):
    def __init__(self,state):
        self.resource_state=state
        super().__init__('原资源预留已取消、结束或冲突，本任务未重新提交。',409)


class ResourcePool:
    def __init__(self,directory,policy=None):
        self.root=Path(directory);self.root.mkdir(parents=True,exist_ok=True)
        self.policy_path=Path(policy).resolve()if policy else None
        self.lock=threading.RLock();self.db=sqlite3.connect(self.root/'resource_ledger.sqlite3',check_same_thread=False)
        self.db.row_factory=sqlite3.Row
        self.db.execute('''CREATE TABLE IF NOT EXISTS reservations(job TEXT PRIMARY KEY,user_id TEXT,
         grant TEXT,backend TEXT,estimate REAL,actual REAL,state TEXT,at REAL)''');self.db.commit()
        columns={r[1]for r in self.db.execute('PRAGMA table_info(reservations)')}
        if'intent'not in columns:self.db.execute('ALTER TABLE reservations ADD COLUMN intent TEXT');self.db.commit()

    def allocation(self,cap):
        if not self.policy_path or not self.policy_path.is_file():
            reason='AI 站配方已核验，正在等共享账号的串行使用确认。'if cap.get('region')=='ai'else'生成资源尚未分配，当前输入已保留。'
            raise app.Problem(reason,409)
        raw=self.policy_path.read_bytes();policy=json.loads(raw.decode('utf-8-sig'))
        if policy.get('project')!='higgsfield-interaction-pilot'or policy.get('coordination_verified')is not True:
            raise app.Problem('尚未确认资源使用范围。',409)
        evidence=Path(policy.get('coordination_evidence',''))
        if not evidence.is_file()or sha(evidence.read_bytes())!=policy.get('coordination_evidence_sha256'):
            raise app.Problem('资源确认记录发生变化，请管理员核对。',409)
        grant=policy.get('allocations',{}).get(cap['backend'])
        if not grant or not grant.get('enabled')or float(grant.get('expires',0))<=time.time():raise app.Problem('当前引擎未获使用时间，输入已保留。',409)
        if cap['id']not in grant.get('capability_ids',[]):raise app.Problem('这条配方不在本次资源分配范围内。',403)
        if grant.get('allow_model_downloads')is not False:raise app.Problem('需要明确禁止隐式模型下载。',409)
        if not 1<=int(grant.get('max_jobs',0))<=100 or int(grant.get('max_active',0))!=1:raise app.Problem('资源分配需要有限任务数和单任务并发。',409)
        if cap['backend']=='local_comfyui':
            ComfyClient(grant['endpoint'])
            model_root=Path(grant.get('model_root',''))
            for model in cap.get('required_models',[]):
                name=Path(model['name'])
                if name.is_absolute()or '..'in name.parts:raise app.Problem('模型相对路径无效。',409)
                candidates=[model_root/folder/name for folder in model['folders']]
                if not any(p.is_file()and p.stat().st_size>0 for p in candidates):raise app.Problem('当前配方需要的本地权重未找到，未启动下载。',409)
            if cap.get('implicit_download_risk'):
                required=grant.get('verified_implicit_model_files',{}).get(cap['id'],[])
                if not required or not all(Path(p).is_file()and Path(p).stat().st_size>0 for p in required):raise app.Problem('该节点可能下载权重，须先核已有完整文件。',409)
        if cap['backend']=='runninghub':
            origin=grant.get('origin','https://www.runninghub.cn')
            pinned=cap['rh_definition'].get('origin')
            if pinned and origin!=pinned:raise app.Problem('该自有工作流需要对应站点的凭证，不能跨站提交。',409)
            amount=grant.get('per_capability_estimate',{}).get(cap['id'])
            budget=float(grant.get('max_coins',0))
            if type(amount)not in(int,float)or not math.isfinite(amount)or not math.isfinite(budget)or amount<=0 or budget<amount:raise app.Problem('RH需要已记录的小样预算和本配方费用预留。',409)
            if not Path(grant.get('credential_file','')).is_file():raise app.Problem('RH连接凭证尚未配置。',409)
            if origin==AI_ORIGIN:
                confirmed=json.loads(evidence.read_bytes())
                if (confirmed.get('request_id')!='higgsfield-ai-shared-20261107-02' or
                    confirmed.get('allowed_execution')is not True or confirmed.get('shared_queue')is not True or
                    confirmed.get('mode')not in ('shared_queue','exclusive_window') or
                    Path(grant['credential_file']).resolve()!=AI_CREDENTIAL.resolve() or not AI_SHARED.is_file()):
                    raise app.Problem('AI 站尚未确认共用队列或独占时段。',409)
                until=datetime.fromisoformat(confirmed['valid_until'])
                if until.utcoffset() is None or min(until.timestamp(),float(grant['expires']))<=time.time():
                    raise app.Problem('AI 站串行使用确认已到期。',409)
                grant={**grant,'expires':min(until.timestamp(),float(grant['expires']))}
        identity=sha(canonical({'project':policy['project'],'evidence':policy['coordination_evidence_sha256'],'allocation_id':grant.get('allocation_id',cap['backend']),'backend':cap['backend']}).encode())
        fingerprint=sha(canonical({'allocation':grant,'evidence':policy['coordination_evidence_sha256'],'project':policy['project']}).encode())
        return {**grant,'grant_id':identity,'grant_fingerprint':fingerprint,'policy_path':str(self.policy_path)}

    def allow_reconciliation(self,cap,original):
        # Opening a copy without the operator's policy can never resume network
        # activity. A renewed window must still use the original destination.
        current=self.allocation(cap)
        fields=('endpoint',)if cap['backend']=='local_comfyui'else('origin','credential_file')
        if any(current.get(k)!=original.get(k)for k in fields):
            raise app.Problem('原任务的服务连接未获当前窗口授权。',409)
        return current

    def reserve(self,job,user,cap,intent=None):
        grant=self.allocation(cap);estimate=float(grant.get('per_capability_estimate',{}).get(cap['id'],0))
        fingerprint=grant['grant_id']
        with self.lock:
            # An edited/replaced policy cannot release an old running/unknown
            # reservation on this resource. Reconcile that original job first.
            busy=self.db.execute("SELECT 1 FROM reservations WHERE backend=? AND state IN ('Reserved','Active','Unknown') LIMIT 1",(cap['backend'],)).fetchone()
            if busy:raise app.Problem('该资源仍有未结束或未确认的原任务，请先核对原编号。',409)
            rows=self.db.execute("SELECT * FROM reservations WHERE grant=? AND backend=? AND state NOT IN ('AbortedBeforeSubmit','CancelledBeforeSubmit')",(fingerprint,cap['backend'])).fetchall()
            if len(rows)>=int(grant['max_jobs']):raise app.Problem('本次有限生成任务数已用完，未再提交。',409)
            if any(r['state']in('Reserved','Active','Unknown')for r in rows):raise app.Problem('这份资源已有任务占用，请等待原任务结束。',409)
            cost=sum(r['actual']if r['actual']is not None else r['estimate']for r in rows)
            if cap['backend']=='runninghub'and cost+estimate>float(grant['max_coins']):raise app.Problem('本次RH预算不足以再预留这个任务。',409)
            journal={**intent,'allocation':grant}if intent else None
            self.db.execute('INSERT INTO reservations(job,user_id,grant,backend,estimate,actual,state,at,intent) VALUES(?,?,?,?,?,?,?,?,?)',(job,user,fingerprint,cap['backend'],estimate,None,'Reserved',time.time(),canonical(journal)if journal else None));self.db.commit()
        return grant

    def recover_intents(self,user):
        # Only Reserved is known to precede a remote submission. Active/Unknown
        # rows with a missing tenant record stay held for explicit reconciliation.
        with self.lock:rows=self.db.execute("SELECT intent FROM reservations WHERE user_id=? AND state='Reserved' AND intent IS NOT NULL",(user,)).fetchall()
        return [json.loads(row['intent'])for row in rows]

    def reservation(self,job):
        with self.lock:row=self.db.execute('SELECT * FROM reservations WHERE job=?',(job,)).fetchone()
        return dict(row)if row else None

    def authorize(self,job,user,activate=False):
        with self.lock:
            self.db.execute('BEGIN IMMEDIATE')
            try:
                row=self.db.execute('SELECT * FROM reservations WHERE job=?',(job,)).fetchone()
                if not row or row['user_id']!=user or row['state']not in('Reserved','Active'):raise ReservationRevoked(row['state']if row else'Missing')
                other=self.db.execute("SELECT 1 FROM reservations WHERE backend=? AND job!=? AND state IN ('Reserved','Active','Unknown')",(row['backend'],job)).fetchone()
                if other:raise ReservationRevoked('Conflict')
                if activate:self.db.execute("UPDATE reservations SET state='Active' WHERE job=?",(job,))
                self.db.commit()
            except Exception:self.db.rollback();raise

    def mark(self,job,state,actual=None):
        with self.lock:
            self.db.execute('UPDATE reservations SET state=?,actual=COALESCE(?,actual) WHERE job=?',(state,actual,job));self.db.commit()


class Recipes:
    def __init__(self,path=None,extra_path=None):
        self.path=Path(path or ROOT/'rebuild/recipes.json')
        self.packet=json.loads(self.path.read_text('utf-8'))
        self.items={c['id']:c for c in self.packet['capabilities']}
        self.retired_runninghub=set()
        additional=[ROOT/'rebuild/runninghub_recipes.json']if not path else[]
        if extra_path:additional.append(Path(extra_path))
        for candidate in additional:
            packet=json.loads(candidate.read_text('utf-8-sig'))
            self.retired_runninghub.update(packet.get('retired_capabilities',[]))
            for cap in packet['capabilities']:
                self.add_runninghub(cap)

    def add_runninghub(self,cap):
        identity=cap['id'];definition=cap['rh_definition'];bindings=definition['bindings']
        if cap['backend']!='runninghub'or not re.fullmatch(r'rh-[a-z0-9-]{1,75}',identity)or identity in self.items:
            raise ValueError('Invalid or duplicate RunningHub recipe identity')
        if cap['output_kind']not in('image','video','audio')or not str(cap['output_node']).isdigit():
            raise ValueError('RunningHub output kind and exact result node required')
        if definition.get('mode')not in('workflow','ai-app')or not str(definition.get('id','')).isdigit():
            raise ValueError('RunningHub requires a confirmed workflow or AI-app identifier')
        if 'origin' in definition and definition['origin'] not in ('https://www.runninghub.cn','https://www.runninghub.ai'):
            raise ValueError('Unsupported RunningHub site')
        roles=[binding['role']for binding in bindings]
        params=cap.get('controls',{})
        for binding in bindings:
            if binding['role']=='parameter' and binding.get('parameter') not in params:
                raise ValueError('Undeclared RunningHub parameter')
        fields=[(str(binding['nodeId']),binding['fieldName'])for binding in bindings]
        if len(fields)!=len(set(fields))or any(role not in('image','mask','video','prompt','seed','fixed','parameter')for role in roles):
            raise ValueError('RunningHub bindings require unique node fields and supported roles')
        if any(not str(binding['nodeId']).isdigit()or not re.fullmatch(r'[a-zA-Z0-9_]{1,100}',binding['fieldName'])for binding in bindings):
            raise ValueError('RunningHub binding fields are invalid')
        if('mask'in roles)!=bool(cap.get('requires_mask'))or('mask'in roles and'image'not in roles):
            raise ValueError('RunningHub mask contract is inconsistent')
        if any(b.get('receipt_field','fileName')not in('fileName','download_url')for b in bindings):
            raise ValueError('Unknown RunningHub upload receipt field')
        cap={**cap,'bindings':{role:{}for role in roles},'parameter_names':(['seed']if'seed'in roles else[])+list(params)}
        cap['recipe_revision']=sha(canonical(cap).encode())
        self.items[identity]=cap

    def get(self,identity):
        if not isinstance(identity,str)or identity not in self.items:raise app.Problem('请选择当前服务端登记的配方。',422)
        return self.items[identity]

    def public(self,pool):
        out=[]
        for cap in self.items.values():
            if cap['id'] in self.retired_runninghub:continue
            row={k:copy.deepcopy(cap[k])for k in('id','label','label_en','backend','output_kind','description','quality','recipe_revision','parameter_names','owner','region','source_url','controls','purpose','unsupported')if k in cap}
            row.update(requires_video='video'in cap.get('bindings',{}),requires_image='image'in cap.get('bindings',{}),requires_mask=cap.get('requires_mask',False),requires_prompt='prompt'in cap.get('bindings',{}),fixed_spec=cap.get('fixed_spec'))
            try:pool.allocation(cap);row.update(available=True,availability='ready')
            except Exception as error:row.update(available=False,availability='waiting',unavailable_reason=str(error)if isinstance(error,app.Problem)else'管理员需要核对生成配置。')
            out.append(row)
        return out

    def graph(self,cap):
        path=(ROOT/cap['workflow_path']).resolve()
        if not path.is_relative_to(ROOT):raise app.Problem('工作流不在本工程内。',409)
        raw=path.read_bytes()
        if sha(raw)!=cap['workflow_sha256']:raise app.Problem('工作流指纹变化，请重新核对配方。',409)
        graph=json.loads(raw.decode('utf-8-sig'))
        for binding in cap.get('bindings',{}).values():
            node=graph.get(binding['node'])
            if not node or node['class_type']!=binding['class']or binding['field']not in node['inputs']:raise app.Problem('工作流字段合同变化。',409)
        return graph

    @staticmethod
    def runninghub_fields(cap,snapshot,uploads):
        fields=[]
        for binding in cap['rh_definition']['bindings']:
            role=binding['role']
            if role in('image','mask','video'):
                receipt_field=binding.get('receipt_field','fileName')
                value=uploads.get(role,{}).get(receipt_field)
                if not value:raise app.Problem('RH上传回执缺少本配方的素材引用，尚未提交生成。',422)
            elif role=='prompt':value=snapshot.get('effective_prompt',snapshot['prompt'])
            elif role=='fixed':value=binding['value']
            elif role=='parameter':
                value=snapshot['parameters'][binding['parameter']]
                if 'values'in binding:value=binding['values'][str(value)]
            else:value=snapshot['parameters'][role]
            fields.append({'nodeId':str(binding['nodeId']),'fieldName':binding['fieldName'],'fieldValue':value})
        return fields


class GenerationJobs:
    def __init__(self,user_id,store,domains,pool,recipes):
        self.user_id,self.store,self.domains,self.pool,self.recipes=user_id,store,domains,pool,recipes
        self.stop=threading.Event();self.active_lock=threading.Lock()
        with store.lock:
            store.db.execute('''CREATE TABLE IF NOT EXISTS generation_jobs(id TEXT PRIMARY KEY,idem TEXT UNIQUE,
              fingerprint TEXT NOT NULL,status TEXT NOT NULL,snapshot TEXT NOT NULL,data TEXT NOT NULL,
              private TEXT NOT NULL,created REAL NOT NULL,updated REAL NOT NULL)''');store.db.commit()
            for intent in pool.recover_intents(user_id):
                present=store.db.execute('SELECT 1 FROM generation_jobs WHERE id=?',(intent['id'],)).fetchone()
                if not present:
                    store.db.execute('INSERT INTO generation_jobs VALUES(?,?,?,?,?,?,?,?,?)',(intent['id'],intent['idem'],intent['fingerprint'],'Queued',canonical(intent['snapshot']),canonical(intent['data']),canonical({'allocation':intent['allocation']}),intent['created'],time.time()))
            store.db.commit()
            for row in store.db.execute('SELECT id,status,data FROM generation_jobs').fetchall():
                data=json.loads(row['data']);reservation=pool.reservation(row['id'])
                if not reservation:continue
                state=reservation['state']
                if row['status']in TERMINAL:
                    if state in('Reserved','Active','Unknown'):
                        target='Complete'if row['status']=='Success'else'Cancelled'if row['status']=='Cancelled'else'AbortedBeforeSubmit'if not data.get('submit_started')else'Failed'
                        pool.mark(row['id'],target,data.get('consumeCoins'))
                elif state in('CancelledBeforeSubmit','Cancelled'):
                    self.change(row['id'],'Cancelled',message='服务重开后恢复原取消意图，没有重新提交')
                elif state in('AbortedBeforeSubmit','Failed'):
                    self.change(row['id'],'Failed',message='服务重开后恢复原失败记录，没有重新提交')
                elif state=='Active'and not data.get('submit_started'):
                    # Activation precedes the tenant submit checkpoint. Without
                    # that checkpoint, this protocol has not sent a POST.
                    pool.mark(row['id'],'Reserved')
            for row in store.db.execute("SELECT id,status,snapshot,data FROM generation_jobs WHERE status NOT IN ('Success','Failed','Cancelled','Interrupted')").fetchall():
                snapshot=json.loads(row['snapshot']);data=json.loads(row['data'])
                if snapshot['kind']=='video_edit':
                    self.change(row['id'],'Interrupted',message='上次本地剪辑被中断；原片和参数保留，未自动重做。')
                elif data.get('submit_started'):
                    self.change(row['id'],'Unknown',message='服务重开，正在按原任务编号核对；未重新提交。')
                elif row['status']!='Queued':
                    self.change(row['id'],'Failed',message='准备阶段被中断，未发出生成请求。');pool.mark(row['id'],'AbortedBeforeSubmit',0)
        self.thread=threading.Thread(target=self.run,daemon=True,name='higgsfield-generation-'+user_id[:8])

    def start(self):self.thread.start()

    def close(self):
        self.stop.set()
        if self.thread.is_alive():self.thread.join(timeout=3)

    def get(self,identity=None,idem=None,private=False):
        with self.store.lock:
            row=self.store.db.execute('SELECT * FROM generation_jobs WHERE '+('id=?'if identity else'idem=?'),(identity or idem,)).fetchone()
        if not row:raise app.Problem('任务不存在。',404)
        data=json.loads(row['data'])
        result={'id':row['id'],'status':row['status'],'snapshot':json.loads(row['snapshot']),'created':row['created'],'updated':row['updated'],**data}
        if private:result['_private']=json.loads(row['private'])
        return result

    def list(self,workspace=None):
        with self.store.lock:ids=[r[0]for r in self.store.db.execute('SELECT id FROM generation_jobs ORDER BY created DESC')]
        jobs=[self.get(i)for i in ids]
        return [j for j in jobs if not workspace or j['snapshot'].get('workspace_id')==workspace or j['snapshot'].get('origin_tool')==workspace]

    def change(self,identity,status=None,private=None,**changes):
        with self.store.lock:
            old=self.get(identity,private=True);old_status=old['status'];current_private=old.pop('_private')
            if old_status in TERMINAL and status and status!=old_status:raise app.Problem('任务已结束，不会被迟到响应改写。',409)
            stored={k:v for k,v in old.items()if k not in('id','status','snapshot','created','updated')};stored.update(changes)
            if private:current_private.update(private)
            self.store.db.execute('UPDATE generation_jobs SET status=?,data=?,private=?,updated=? WHERE id=?',(status or old_status,canonical(stored),canonical(current_private),time.time(),identity));self.store.db.commit()
        return self.get(identity)

    def _snapshot(self,body,kind):
        if kind=='video_edit':
            asset=self.store.active_asset(body.get('asset_id'))
            if asset['kind']!='video':raise app.Problem('请选择当前账号的视频。',422)
            allowed={'asset_id','start','end','speed','mute','rotate','crop','name','idempotency_key','origin_tool'}
            if set(body)-allowed:raise app.Problem('未知视频编辑参数。',422)
            return {'kind':kind,'asset_id':asset['id'],'asset_sha256':asset['sha256'],'parameters':{k:v for k,v in body.items()if k not in('idempotency_key','asset_id','origin_tool')},'origin_tool':str(body.get('origin_tool','video-editor'))[:100]}
        allowed={'capability_id','capability_revision','prompt','image_id','mask_id','video_id','parameters','workspace_id','workspace_revision','origin_tool','idempotency_key'}
        if set(body)-allowed:raise app.Problem('未知生成字段，未静默忽略。',422)
        cap=self.recipes.get(body.get('capability_id'))
        if cap['id'] in self.recipes.retired_runninghub:raise app.Problem('历史 RunningHub 配方仅用于查询原任务，请选择当前自有工作流。',409)
        if body.get('image_id') and 'image' not in cap.get('bindings',{}):raise app.Problem('本配方不使用参考图，请选择参考图配方。',422)
        if body.get('capability_revision')!=cap['recipe_revision']:raise app.Problem('配方版本已变化，请重新查看后提交。',409)
        prompt=body.get('prompt','');params=copy.deepcopy(body.get('parameters',{}))
        if not isinstance(prompt,str)or len(prompt)>6000:raise app.Problem('提示词须在6000字以内。',422)
        if 'prompt'in cap.get('bindings',{})and not prompt.strip():raise app.Problem('请填写生成意图。',422)
        if not isinstance(params,dict)or set(params)-set(cap.get('parameter_names',[])):raise app.Problem('该配方不支持这些参数。',422)
        if 'seed'in cap.get('parameter_names',[]):
            params.setdefault('seed',secrets.randbelow(2**53))
            if type(params['seed'])is not int or not 0<=params['seed']<2**53:raise app.Problem('种子须为安全范围非负整数。',422)
        for name,control in cap.get('controls',{}).items():
            value=params.setdefault(name,control['default'])
            if type(value)is not type(control['default'])or value not in [choice['value']for choice in control['options']]:
                raise app.Problem('当前配方不支持该参数值：'+control['label'],422)
        effective=prompt
        movement=params.get('camera')
        if movement and movement!='prompt':
            camera=next(option for option in cap['controls']['camera']['options']if option['value']==movement)
            effective+= '\n镜头指令：'+camera['instruction']
        refs={}
        for role in('image','mask','video'):
            value=body.get(role+'_id')
            if value:
                asset=self.store.active_asset(value)
                if asset['kind']!=('video'if role=='video'else'image'):raise app.Problem('素材类型与配方不匹配。',422)
                if role=='video':
                    if 'video'not in cap['bindings']:raise app.Problem('当前配方不使用参考视频。',422)
                    if not 3<=float(asset.get('duration')or 0)<=8:raise app.Problem('H3 小样的动作参考视频须为 3–8 秒。',422)
                refs[role]={k:asset[k]for k in('id','sha256','name','width','height')}
        if 'image'in cap.get('bindings',{})and'image'not in refs:raise app.Problem('请先选择参考图。',422)
        if 'video'in cap['bindings']and'video'not in refs:raise app.Problem('请先选择动作参考视频。',422)
        if cap.get('requires_mask'):
            if 'mask'not in refs:raise app.Problem('这条配方还需要蒙版。',422)
            if any(refs['image'][k]!=refs['mask'][k]for k in('width','height')):raise app.Problem('蒙版需与参考图尺寸完全一致。',422)
        elif'mask'in refs:raise app.Problem('这条配方不应用蒙版，请选局部重绘配方。',422)
        source=None
        if body.get('workspace_id'):
            source=self.domains.read(body['workspace_id'])
            if body.get('workspace_revision')!=source['revision']:raise app.Problem('方案已变化，请保存并重新查看当前版本。',409)
        self.recipes.graph(cap)if cap['backend']=='local_comfyui'else None
        snapshot={'kind':'generation','capability_id':cap['id'],'capability_revision':cap['recipe_revision'],'prompt':prompt,'parameters':params,'references':refs,'workspace_id':body.get('workspace_id'),'source_workspace':source,'origin_tool':str(body.get('origin_tool',''))[:100],'actual_engine':cap['label'],'fixed_spec':cap.get('fixed_spec')}
        if effective!=prompt:snapshot['effective_prompt']=effective
        return snapshot

    def create(self,body,kind='generation'):
        idem=body.get('idempotency_key')
        if not isinstance(idem,str)or not re.fullmatch(r'[A-Za-z0-9_-]{16,100}',idem):raise app.Problem('请保留稳定的请求编号。',422)
        fingerprint=sha(canonical({k:v for k,v in body.items()if k!='idempotency_key'}).encode())
        with self.store.lock:
            existing=self.store.db.execute('SELECT id,fingerprint FROM generation_jobs WHERE idem=?',(idem,)).fetchone()
            if existing:
                if existing['fingerprint']!=fingerprint:raise app.Problem('原请求编号已有不同输入，未重复执行。',409)
                return self.get(existing['id'])
            snapshot=self._snapshot(body,kind);identity=uuid.uuid4().hex;allocation={}
            now=time.time();data={'message':'等待执行','artifacts':[],'remote_id':None,'submit_started':False,'new_inference':False,'consumeCoins':None if kind=='generation'else 0,'remote_submissions':0,'resource_state':'reserved'if kind=='generation'else'ordinary_cpu'}
            if kind=='generation':allocation=self.pool.reserve(identity,self.user_id,self.recipes.get(snapshot['capability_id']),{'id':identity,'idem':idem,'fingerprint':fingerprint,'snapshot':snapshot,'data':data,'created':now})
            try:
                self.store.db.execute('INSERT INTO generation_jobs VALUES(?,?,?,?,?,?,?,?,?)',(identity,idem,fingerprint,'Queued',canonical(snapshot),canonical(data),canonical({'allocation':allocation}),now,now));self.store.db.commit()
            except Exception:
                if kind=='generation':self.pool.mark(identity,'AbortedBeforeSubmit',0)
                raise
        return self.get(identity)

    def _client(self,job):
        cap=self.job_recipe(job);allocation=job['_private']['allocation']
        if job.get('submit_started'):self.pool.allow_reconciliation(cap,allocation)
        if cap['backend']=='local_comfyui':return ComfyClient(allocation['endpoint'])
        key_path=Path(allocation['credential_file']);raw=key_path.read_bytes()
        # Operator supplies a private plain-key file; no mixed config is dumped.
        key=raw.decode('utf-8-sig').strip();fingerprint=sha(key.encode())
        old=job['_private'].get('credential_fingerprint')
        if old and old!=fingerprint:raise app.Problem('请恢复发起原任务时的生成连接，未换账号查询。',409)
        if not old:self.change(job['id'],private={'credential_fingerprint':fingerprint})
        return RunningHubClient(key,allocation.get('origin','https://www.runninghub.cn'))

    def job_recipe(self,job):
        snapshot=job['snapshot']
        cap=self.recipes.get(snapshot['capability_id'])
        if cap['recipe_revision']!=snapshot['capability_revision']:raise app.Problem('原任务配方已变化，须恢复对应版本后核对。',409)
        return cap

    def _prepare(self,job):
        snapshot=job['snapshot'];cap=self.job_recipe(job);identity=job['id']
        self.pool.authorize(identity,self.user_id)
        current=self.pool.allocation(cap)
        if current['grant_fingerprint']!=job['_private']['allocation']['grant_fingerprint']:raise app.Problem('资源安排已变化，本次尚未提交。',409)
        client=self._client(job);uploads={}
        self.change(identity,'Preparing',message='上传本次明确选择的素材')
        for role,ref in snapshot['references'].items():
            asset=self.store.active_asset(ref['id']);raw=Path(asset['path']).read_bytes()
            if sha(raw)!=ref['sha256']:raise app.Problem('参考素材字节变化，未提交。',409)
            filename=role+'_'+ref['sha256'][:20]+Path(asset['path']).suffix
            uploads[role]=client.upload(filename,raw,'higgsfield_rebuild/'+self.user_id+'/'+identity)if cap['backend']=='local_comfyui'else client.upload(filename,raw)
        # Recheck the current allocation immediately before the billable POST.
        if self.pool.allocation(cap)['grant_fingerprint']!=current['grant_fingerprint']:raise app.Problem('资源安排变化，未提交生成。',409)
        self.pool.authorize(identity,self.user_id,activate=True)
        if cap['backend']=='local_comfyui':
            graph=self.recipes.graph(cap)
            for role,binding in cap['bindings'].items():
                value=uploads[role]if role in uploads else snapshot['prompt']if role=='prompt'else snapshot['parameters'].get(role)
                if value is not None:graph[binding['node']]['inputs'][binding['field']]=value
            for node_id,node in graph.items():
                if'filename_prefix'in node['inputs']:node['inputs']['filename_prefix']='Higgsfield_rebuild/'+identity+'/'+node_id
            remote_id=str(uuid.UUID(identity))
            # The installed target server supports caller-provided UUIDs. Persist
            # it before POST, so a lost response can be queried without resubmit.
            self.change(identity,'Submitting',remote_id=remote_id,submit_started=True,remote_submissions=1,message='提交真实ComfyUI任务；编号已保存')
            self.pool.mark(identity,'Active')
            client.submit(graph,remote_id,'higgsfield-'+self.user_id,cap['output_node'])
        else:
            definition=cap['rh_definition'];fields=self.recipes.runninghub_fields(cap,snapshot,uploads)
            applied=[{**item,'fieldValue':snapshot['references'][binding['role']]['sha256']}if binding['role']in snapshot['references']else item
                     for item,binding in zip(fields,definition['bindings'])]
            if client.base==AI_ORIGIN:
                return self._run_shared_ai(job,current,definition,fields,applied)
            self.change(identity,'Submitting',submit_started=True,remote_submissions=1,applied_nodes=applied,message='提交真实RH任务，等待服务编号')
            self.pool.mark(identity,'Active');receipt=client.submit(definition,fields);remote_id=receipt['remote_id']
            self.change(identity,remote_id=remote_id)
        return self.change(identity,'Running',new_inference=True,message='引擎已接受任务，正在按原编号查询')

    def _shared_receipt(self,identity):
        return self.pool.root/'rh-ai-receipts'/(identity+'.json')

    def _run_shared_ai(self,job,allocation,definition,fields,applied):
        identity=job['id'];cap=self.job_recipe(job)
        receipt=self._shared_receipt(identity);receipt.parent.mkdir(exist_ok=True)
        if receipt.exists():raise app.Problem('已有 AI 站原任务回执，未重新提交。',409)
        request={'definition':definition,'fields':fields,'output_node':str(cap['output_node']),
                 'credential_fingerprint':self.get(identity,private=True)['_private']['credential_fingerprint'],
                 'expires':allocation['expires']}
        cmd=[sys.executable,'-B','-X','utf8',str(AI_SHARED),'run','--owner','Codex-Higgsfield','--job',identity,
             '--receipt',str(receipt.resolve()),'--lock-timeout','90','--platform-wait','180','--worker-timeout','780',
             '--remote-wait','30','--',sys.executable,'-B','-X','utf8','-m','rebuild.rh_ai_worker',str(receipt.resolve())]
        self.change(identity,'Submitting',submit_started=True,shared_ai=True,applied_nodes=applied,
                    message='正在等待共享 AI 队列；已有请求不会自动重投')
        with subprocess.Popen(cmd,cwd=ROOT,stdin=subprocess.PIPE,stdout=subprocess.PIPE,stderr=subprocess.DEVNULL,
                              creationflags=getattr(subprocess,'CREATE_NO_WINDOW',0)) as process:
            data=canonical(request).encode('utf-8')
            while True:
                try:
                    stdout,_=process.communicate(input=data,timeout=3)
                    break
                except subprocess.TimeoutExpired:
                    data=None
                    if receipt.is_file():
                        saved=json.loads(receipt.read_bytes())
                        self.change(identity,'Running',remote_id=saved['taskId'],remote_submissions=1,
                                    new_inference=True,message='共享 AI 队列正在执行原任务')
        states=[json.loads(line)for line in stdout.splitlines()if line.startswith(b'{')]
        if not receipt.exists()and states and states[-1].get('state')=='REFUSED':
            self.pool.mark(identity,'AbortedBeforeSubmit',0)
            return self.change(identity,'Failed',message='共享 AI 队列未放行，未提交生成。',resource_state='not_submitted')
        return self._finish_shared_ai(self.get(identity,private=True))

    def _finish_shared_ai(self,job):
        identity=job['id'];receipt=self._shared_receipt(identity)
        if not receipt.is_file():
            self.pool.mark(identity,'Unknown')
            return self.change(identity,'Unknown',message='共享 AI 队列还未返回编号；保留原请求，不会重投。')
        saved=json.loads(receipt.read_bytes());remote=saved['taskId']
        if saved['state']=='executed':
            cap=self.job_recipe(job)
            raw=receipt.with_suffix('.media').read_bytes()
            if sha(raw)!=saved['sha256']:raise app.Problem('共享队列产物校验失败，保留原任务。',409)
            kind=cap['output_kind'];name=identity+('.png'if kind=='image'else'.mp4'if kind=='video'else'.wav')
            self.change(identity,'Collecting',remote_id=remote,remote_submissions=1,new_inference=True,message='正在保存共享 AI 队列的原始文件')
            return self._save_output(job,cap,raw,name,self._coins(saved.get('coins')))
        if saved['state']in('failed','cancelled'):
            status=saved['state'].capitalize();self.pool.mark(identity,status)
            return self.change(identity,status,remote_id=remote,remote_submissions=1,confirmed_remote_terminal=True,
                               message='AI 服务确认原任务已结束；结果和费用按原编号核对。')
        self.pool.mark(identity,'Unknown')
        return self.change(identity,'Unknown',remote_id=remote,remote_submissions=1,
                           message='共享 AI 队列正在保存或等待原结果，未重复提交。')

    @staticmethod
    def _coins(value):
        try:value=float(value)
        except (ValueError,TypeError):return None
        return value if math.isfinite(value)and value>=0 else None

    def _collect(self,job,result,client):
        cap=self.job_recipe(job);identity=job['id'];kind=cap['output_kind']
        self.change(identity,'Collecting',message='正在检查并保存实际结果文件')
        if cap['backend']=='local_comfyui':
            outputs=collect_comfy_outputs(result['history'],job['remote_id'],cap['output_node'],kind)
            if len(outputs)!=1:raise app.Problem('结果节点未返回唯一的约定产物；未拿诊断图代替。',502)
            raw=client.download(outputs[0]);name=outputs[0]['filename'];cost=0
        else:
            outputs=client.outputs(job['remote_id'])
            if outputs is None:return self.change(identity,'Running',message='服务完成状态已见，产物仍在准备，保留原编号')
            matching=[item for item in outputs if str(item.get('nodeId',''))==str(cap['output_node'])]
            if not matching and len(outputs)==1 and outputs[0].get('nodeId')in(None,'')and cap.get('rh_definition',{}).get('output_policy')=='single-output-without-node-id':matching=outputs
            if len(matching)!=1 or not matching[0].get('fileUrl'):raise app.Problem('RH未返回唯一的指定结果，保留任务供核对。',502)
            item=matching[0];raw=client.download(item['fileUrl']);name=identity+('.png'if kind=='image'else'.mp4'if kind=='video'else'.wav')
            costs=[item.get('consumeCoins')for item in outputs if item.get('consumeCoins')is not None]
            try:cost=float(costs[0])if costs else None
            except(ValueError,TypeError):cost=None
            if cost is not None and(not math.isfinite(cost)or cost<0):cost=None
        return self._save_output(job,cap,raw,name,cost)

    def _save_output(self,job,cap,raw,name,cost):
        identity=job['id'];kind=cap['output_kind']
        if kind=='image':asset=self.store.add_image(raw,'生成_'+name,source='actual_'+cap['backend'],source_job_id=identity,actual_model=cap['label'])
        else:asset=self.domains.upload({'kind':kind,'name':'生成_'+name,'data':base64.b64encode(raw).decode()})
        self.store.link_result(asset['id'],identity)
        verification=self.verify_output(job,cap,asset)
        if not verification['passed']:
            failed=self.change(identity,'Failed',artifacts=[asset],consumeCoins=cost,new_inference=True,output_validation=verification,confirmed_remote_terminal=True,resource_state='completed_with_output_mismatch',message='引擎返回了文件，但规格未符合本配方；文件保留供检查。')
            self.pool.mark(identity,'Failed',cost)
            return failed
        complete=self.change(identity,'Success',artifacts=[asset],consumeCoins=cost,new_inference=True,output_validation=verification,confirmed_remote_terminal=True,resource_state='completed',message='实际结果已保存，可预览、下载和继续创作')
        self.pool.mark(identity,'Complete',cost)
        return complete

    def verify_output(self,job,cap,asset):
        errors=[];measured={'width':asset.get('width'),'height':asset.get('height'),'duration':asset.get('duration'),'sha256':asset['sha256']}
        fixed=cap.get('fixed_spec')or{}
        for name in('width','height'):
            if name in fixed and asset.get(name)!=fixed[name]:errors.append(name+'不符合固定规格')
        ratio=job['snapshot']['parameters'].get('ratio')
        if ratio and asset.get('width')and asset.get('height'):
            w,h=map(int,ratio.split(':'))
            if abs(asset['width']/asset['height']/(w/h)-1)>.08:errors.append('结果画幅与所选比例不符')
        if asset['kind']=='video'and fixed:
            probe=shutil.which('ffprobe')
            if not probe:errors.append('无法核对视频帧数与音轨')
            else:
                process=subprocess.run([probe,'-v','error','-count_frames','-show_entries','format=duration:stream=codec_type,width,height,avg_frame_rate,nb_read_frames,nb_frames','-of','json',asset['path']],capture_output=True,timeout=60,check=True,creationflags=getattr(subprocess,'CREATE_NO_WINDOW',0))
                info=json.loads(process.stdout);streams=info.get('streams',[]);video=next((s for s in streams if s.get('codec_type')=='video'),{})
                rate=video.get('avg_frame_rate','0/1').split('/')
                fps=float(rate[0])/float(rate[1])if len(rate)==2 and float(rate[1])else 0
                frames=next((int(v)for v in(video.get('nb_read_frames'),video.get('nb_frames'))if str(v).isdigit()),0)
                measured.update(fps=fps,frames=frames,audio=any(s.get('codec_type')=='audio'for s in streams))
                if'fps'in fixed and abs(fps-fixed['fps'])>.01:errors.append('帧率不符合固定规格')
                if'frames'in fixed and frames!=fixed['frames']:errors.append('帧数不符合固定规格')
                if'seconds'in fixed and abs(float(info['format']['duration'])-fixed['seconds'])>max(.05,1/fixed.get('fps',24)):errors.append('时长不符合固定规格')
                if fixed.get('native_audio')and not measured['audio']:errors.append('缺少约定的原生音轨')
        if cap.get('requires_mask')and asset['kind']=='image':
            reference=self.store.asset(job['snapshot']['references']['image']['id']);mask_asset=self.store.asset(job['snapshot']['references']['mask']['id'])
            if any(asset[k]!=reference[k]for k in('width','height')):errors.append('硬蒙版合成尺寸与原图不符')
            else:
                with Image.open(reference['path'])as image:original=ImageOps.exif_transpose(image).convert('RGB')
                with Image.open(asset['path'])as image:output=ImageOps.exif_transpose(image).convert('RGB')
                with Image.open(mask_asset['path'])as image:mask=ImageOps.exif_transpose(image).convert('RGB').getchannel('R')
                difference=ImageChops.difference(original,output);r,g,b=difference.split();maximum=ImageChops.lighter(ImageChops.lighter(r,g),b)
                outside=mask.point(lambda p:255 if p==0 else 0);changed=ImageChops.multiply(maximum.point(lambda p:255 if p else 0),outside)
                measured.update(outside_rgb_pixels=outside.histogram()[255],outside_rgb_changed=changed.histogram()[255])
                if measured['outside_rgb_changed']:errors.append('蒙版外RGB发生了变化')
        return {'passed':not errors,'errors':errors,'measured':measured,'quality_acceptance':'not_user_reviewed'}

    def reconcile(self,job):
        if job.get('shared_ai'):return self._finish_shared_ai(job)
        if not job.get('remote_id'):
            if job['status']=='Unknown':return self.get(job['id'])
            self.pool.mark(job['id'],'Unknown')
            return self.change(job['id'],'Unknown',message='提交回执未知且无服务编号；请管理员核对，不会自动重投。')
        client=self._client(job);result=client.status(job['remote_id']);state=result['state']
        if state=='Success':return self._collect(job,result,client)
        if state in('Failed','Cancelled'):
            terminal=self.change(job['id'],state,confirmed_remote_terminal=True,message='原服务确认任务'+('已取消'if state=='Cancelled'else'失败')+'；输入与编号保留')
            self.pool.mark(job['id'],state,0 if self.recipes.get(job['snapshot']['capability_id'])['backend']=='local_comfyui'else None)
            return terminal
        if state=='Unknown':self.pool.mark(job['id'],'Unknown')
        return self.change(job['id'],state,new_inference=job['new_inference'] or state in('Queued','Running'),message=result.get('message')or('服务端排队中'if state=='Queued'else'实际任务正在运行'))

    def check(self,identity):
        if not self.active_lock.acquire(blocking=False):raise app.Problem('正在核对任务，请稍后刷新。',409)
        try:
            job=self.get(identity,private=True)
            if job['status']in TERMINAL or not job.get('submit_started')or not job.get('remote_id'):return self.get(identity)
            try:return self.reconcile(job)
            except app.Problem:raise
            except Exception:raise app.Problem('原编号暂未核实，任务没有重新提交。',409)from None
        finally:self.active_lock.release()

    def tick(self):
        if not self.active_lock.acquire(blocking=False):return
        try:
            pending=[j for j in reversed(self.list())if j['status']not in TERMINAL]
            if not pending:return
            # A remote receipt needing manual reconciliation must not block
            # ordinary local editing. Neither path repeats a paid submission.
            chosen=next((j for j in pending if j['snapshot']['kind']=='video_edit'),pending[0])
            job=self.get(chosen['id'],private=True);identity=job['id']
            if job['snapshot']['kind']=='video_edit':
                self.change(identity,'Running',message='正在用CPU导出视频，原片不变')
                asset=self.store.edit_video(job['snapshot']['asset_id'],job['snapshot']['parameters'],self.domains);self.store.link_result(asset['id'],identity)
                self.change(identity,'Success',artifacts=[asset],message='剪辑结果已保存，可下载和继续');return
            try:
                if not job['submit_started']:self._prepare(job)
                else:self.reconcile(job)
            except RemoteRejected:
                current=self.get(identity,private=True)
                if current['submit_started']and current['status']not in('Submitting',):
                    self.change(identity,'Unknown',message='原连接或查询被拒，请管理员恢复原连接核对；未重投');self.pool.mark(identity,'Unknown')
                else:self.change(identity,'Failed',submission_rejected=True,message='服务明确拒绝本次请求；输入保留');self.pool.mark(identity,'Failed')
            except ReservationRevoked as error:
                cancelled=error.resource_state in('Cancelled','CancelledBeforeSubmit')
                self.change(identity,'Cancelled'if cancelled else'Failed',message=str(error))
                if error.resource_state not in('Cancelled','CancelledBeforeSubmit','Complete','Failed','AbortedBeforeSubmit'):self.pool.mark(identity,'AbortedBeforeSubmit',0)
            except Exception as error:
                current=self.get(identity,private=True)
                if current['submit_started']:
                    self.change(identity,'Unknown',message='生成回执或文件尚未核实；保留原编号继续查询，不自动重做');self.pool.mark(identity,'Unknown')
                else:
                    self.change(identity,'Failed',message=str(error)if isinstance(error,app.Problem)else'素材准备未完成，尚未提交生成；输入保留');self.pool.mark(identity,'AbortedBeforeSubmit',0)
        except Exception:
            # CPU editing has no remote ambiguity, but its failure must not leave
            # an endlessly-running task or silently recreate it.
            if'identity'in locals()and job['snapshot']['kind']=='video_edit':
                try:self.change(identity,'Failed',message='本地处理未完成，原素材和参数保留')
                except Exception:pass
        finally:self.active_lock.release()

    def run(self):
        while not self.stop.wait(2.5):self.tick()

    def cancel(self,identity):
        if not self.active_lock.acquire(blocking=False):raise app.Problem('当前正在确认任务状态，请稍后按原编号取消。',409)
        try:
            job=self.get(identity,private=True)
            if job['status']in TERMINAL:return self.get(identity)
            if not job['submit_started']:
                self.pool.mark(identity,'CancelledBeforeSubmit',0)
                return self.change(identity,'Cancelled',message='已取消尚未提交的任务，未扣生成费用')
            if job.get('shared_ai'):raise app.Problem('共享队列中的已提交任务按原编号收回。',409)
            if not job['remote_id']:raise app.Problem('原提交回执未知，先核对服务编号；未取消其它任务。',409)
            client=self._client(job);cap=self.recipes.get(job['snapshot']['capability_id'])
            confirmed=client.cancel_queued(job['remote_id'])if cap['backend']=='local_comfyui'else client.cancel(job['remote_id'])
            if not confirmed:raise app.Problem('取消尚未确认，任务和费用预留继续保留。',409)
            result=self.change(identity,'Cancelled',confirmed_remote_terminal=True,message='服务确认已取消；费用以原任务账单为准')
            self.pool.mark(identity,'Cancelled',0 if cap['backend']=='local_comfyui'else None)
            return result
        finally:self.active_lock.release()
