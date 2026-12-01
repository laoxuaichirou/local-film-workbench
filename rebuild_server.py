"""Unified isolated candidate: real accounts, assets, revisions and execution.

The old19442/19443/19452 instances and their files/data remain intact.
"""
from __future__ import annotations
import argparse,contextvars,http.cookies,json,logging,os,re,secrets,threading,urllib.parse
from pathlib import Path
from http.server import ThreadingHTTPServer
import app
from rebuild.accounts import Accounts
from rebuild.data import ManagedStore,VersionedDomains
from rebuild.generation import GenerationJobs,Recipes,ResourcePool

ACTOR=contextvars.ContextVar('higgsfield_actor',default=None)
ROOT=Path(__file__).resolve().parent


def public(value):
    if isinstance(value,list):return[public(x)for x in value]
    if isinstance(value,dict):
        result={}
        for key,item in value.items():
            if key.startswith('_')or key in('password_hash','salt','session_token','credential_fingerprint'):continue
            if key=='path'and isinstance(item,str)and(re.match(r'^[A-Za-z]:[/\\]',item)or item.startswith('/')):continue
            result[key]=public(item)
        return result
    return value


class UserData:
    def __init__(self,identity,directory,pool,recipes,start_workers):
        self.store=ManagedStore(directory)
        self.domains=VersionedDomains(self.store,app.Problem,app.packed,app.digest)
        self.jobs=GenerationJobs(identity,self.store,self.domains,pool,recipes)
        self.legacy_worker=app.Worker(self.store,app.Provider())
        if start_workers:self.jobs.start()


class RebuildServer(ThreadingHTTPServer):
    daemon_threads=True
    def __init__(self,directory,port,policy=None,start_workers=True,recipe_file=None):
        self.data=Path(directory).resolve()
        protected=[ROOT/'runtime/production',ROOT/'runtime/execution_validation_20261107/data']
        if self.data in protected:raise ValueError('Use a separate candidate data directory')
        self.data.mkdir(parents=True,exist_ok=True)
        self.instance_lock=open(self.data/'instance.lock','a+b')
        if os.name=='nt':
            import msvcrt
            self.instance_lock.seek(0)
            try:msvcrt.locking(self.instance_lock.fileno(),msvcrt.LK_NBLCK,1)
            except OSError:
                self.instance_lock.close()
                raise ValueError('Candidate data is already open by another server')from None
        else:
            import fcntl
            fcntl.flock(self.instance_lock,fcntl.LOCK_EX|fcntl.LOCK_NB)
        self.accounts=Accounts(self.data/'identity');self.pool=ResourcePool(self.data/'execution',policy);self.recipes=Recipes(extra_path=recipe_file)
        self.users={};self.users_lock=threading.RLock();self.start_workers=start_workers
        self.provider=app.Provider()
        super().__init__(('127.0.0.1',port),RebuildHandler)
        self.cookie_name=f'hf_rebuild_{self.server_port}'
        # Reconcile already accepted tasks by their original IDs after restart.
        with self.accounts.lock:identities=[r[0]for r in self.accounts.db.execute('SELECT id FROM users')]
        for identity in identities:self.for_user(identity)

    def for_user(self,identity):
        if not re.fullmatch(r'[a-f0-9]{32}',identity):raise app.Problem('账号标识无效。',403)
        with self.users_lock:
            if identity not in self.users:self.users[identity]=UserData(identity,self.data/'users'/identity,self.pool,self.recipes,self.start_workers)
            return self.users[identity]

    @property
    def current(self):
        actor=ACTOR.get()
        if not actor:raise app.Problem('请先登录。',401)
        return self.for_user(actor['id'])

    @property
    def store(self):return self.current.store
    @property
    def domains(self):return self.current.domains
    @property
    def worker(self):return self.current.legacy_worker

    def server_close(self):
        super().server_close()
        for data in self.users.values():
            data.jobs.close()
            if not data.jobs.thread.is_alive():data.store.db.close()
        self.accounts.close()
        if not any(data.jobs.thread.is_alive()for data in self.users.values()):
            self.pool.db.close();self.instance_lock.close()


class RebuildHandler(app.Handler):
    def end_headers(self):
        self.send_header('X-Content-Type-Options','nosniff')
        self.send_header('Referrer-Policy','same-origin')
        self.send_header('X-Frame-Options','DENY')
        self.send_header('Content-Security-Policy',"default-src 'self'; script-src 'self' 'unsafe-inline'; style-src 'self' 'unsafe-inline'; img-src 'self' data: blob:; media-src 'self' blob:; connect-src 'self'; font-src 'self'; frame-src 'self' blob:; object-src 'none'; base-uri 'self'; frame-ancestors 'none'")
        super().end_headers()

    def json(self,value,code=200,cookie=None):
        raw=json.dumps(public(value),ensure_ascii=False,separators=(',',':'),allow_nan=False).encode()
        self.send_response(code);self.send_header('Content-Type','application/json; charset=utf-8');self.send_header('Content-Length',str(len(raw)));self.send_header('Cache-Control','no-store')
        if cookie:self.send_header('Set-Cookie',cookie)
        try:self.end_headers();self.wfile.write(raw)
        except ConnectionError:pass

    def bytes(self,raw,mime,name=None):
        self.send_response(200);self.send_header('Content-Type',mime);self.send_header('Content-Length',str(len(raw)));self.send_header('Cache-Control','no-store')
        if name:self.send_header('Content-Disposition',"attachment; filename*=UTF-8''"+urllib.parse.quote(name))
        try:self.end_headers();self.wfile.write(raw)
        except ConnectionError:pass

    def file(self,path,name=None):
        if path==ROOT/'web/index.html':
            html=path.read_text('utf-8')
            marker='<script type="module" src="/app.js"></script>';assert html.count(marker)==1
            html=html.replace(marker,'<script type="module" src="/rebuild/client.js"></script>')
            html=html.replace('<body>','<body class="rb-locked">',1)
            html=html.replace('</head>','<link rel="stylesheet" href="/rebuild/client.css"><link rel="stylesheet" href="/rebuild/library.css"><link rel="stylesheet" href="/rebuild/editors.css"><link rel="stylesheet" href="/rebuild/demo.css"></head>')
            html=html.replace('content="0.5.0"','content="0.6.0"')
            return self.bytes(html.encode(),'text/html; charset=utf-8')
        if path.parent==ROOT/'web'and path.suffix=='.js':
            source=path.read_text('utf-8')
            # A per-account facade prevents browser draft caches crossing logins.
            source='const localStorage=window.RebuildStorage; const fetch=window.RebuildFetch;\n'+source
            if path.name=='app.js':
                source=source.replace('pairs=D.pairs||{},','pairs={...(D.pairs||{}),...window.RebuildTranslations},',1)
                source=source.replace('.image-model-header,.pl-title-row\');const button=languageButton()', '.image-model-header,.pl-title-row,.rx-editor-header,.rb-dialog-head\');const button=languageButton()',1)
            if path.name=='video_workbenches.js':
                source=source.replace("if (isVideo) row.append(button('Create blank', () => open('draw-gate')));","if (isVideo) row.append(button('Create blank', () => { d.close(); window.RebuildModules.draw(); }));",1)
                source=source.replace("button('↑ Upload media', () => open('draw-gate'), 'video-workbench-primary')","button('↑ Upload media', () => { d.close(); window.RebuildModules.drawSource(isVideo); }, 'video-workbench-primary')",1)
                source=source.replace("The source requires sign-in before the editor. Private drawing controls have not been observed.","在本地绘制并保存 PNG，可继续用作参考图。",1)
            if path.name=='result_details.js':
                source=source.replace("more.append(copyLink);","more.append(copyLink,act('Open editor',()=>{more.hidePopover();dialog.close();window.RebuildModules.edit(asset);}));",1)
            if path.name=='preset_library.js':
                old="const art=image('pl-card-art',p), caption=el('div','pl-card-caption');"
                new="const preview=window.RebuildDemo?.presetPreview(p.id,b);const art=preview?el('div','pl-card-art'):image('pl-card-art',p), caption=el('div','pl-card-caption');if(preview)art.append(preview);"
                assert source.count(old)==1
                source=source.replace(old,new)
                for old in ("grid.replaceChildren();","observer?.disconnect(); element.remove();"):
                    assert source.count(old)==1
                    target='grid' if old.startswith('grid') else 'element'
                    source=source.replace(old,'window.RebuildDemo?.pausePreviews('+target+'); '+old)
            if path.name=='camera_controls.js':
                old="graphic.append(glyph(same(option.value,'Auto')?'auto':group.kind))"
                new="graphic.append(window.RebuildDemo?.gear(group,option)||glyph(same(option.value,'Auto')?'auto':group.kind))"
                assert source.count(old)==1
                source=source.replace(old,new)
            if path.name=='video_workbenches.js':
                old="function ownGallery(count, cls, click) {"
                new="function ownGallery(count, cls, click) {const localSamples=window.RebuildDemo?.gallery(tool.id,cls);if(localSamples)return localSamples;"
                assert source.count(old)==1
                source=source.replace(old,new)
                old="const cards = node('div', 'video-workbench-katana-grid');"
                new="const samples=window.RebuildDemo?.gallery(tool.id,'video-workbench-katana-grid',category);const cards=samples||node('div','video-workbench-katana-grid');"
                assert source.count(old)==1
                source=source.replace(old,new)
                old="i < Math.max(6, videos.length);"
                new="i < (samples?0:Math.max(6,videos.length));"
                assert source.count(old)==1
                source=source.replace(old,new)
                old="right.append(node('div', 'video-workbench-product-bottle'), note('Independent product illustration'));"
                new="right.append(window.RebuildDemo?.productPreview(tool.id)||node('div','video-workbench-product-bottle'));"
                assert source.count(old)==1
                source=source.replace(old,new)
                old="} else right.append(note('Sign in to generate speech and see your audio history.'), note('This local study saves settings; it has no generated speech history.'));"
                new="} else {right.append(note('Sign in to generate speech and see your audio history.'), note('This local study saves settings; it has no generated speech history.'));window.RebuildDemo?.mount(right,tool,tool);}"
                assert source.count(old)==1
                source=source.replace(old,new)
            if path.name=='cinema_studio.js':
                old="image.alt='Independent scene illustration';"
                assert source.count(old)==1
                source=source.replace(old,old+"window.RebuildDemo?.image(image,window.RebuildDemo.groupSlot(tool,tool,index,'film'));")
                old="b.append(photo('',i),node('span','cs-choice-title',label));if(movement)"
                new="b.append((movement&&window.RebuildDemo?.movePreview(label,b))||photo('',i),node('span','cs-choice-title',label));if(movement)"
                assert source.count(old)==1
                source=source.replace(old,new)
                old="function dismiss(dialog){if(!dialog)return;portals.delete(dialog);"
                new="function dismiss(dialog){if(!dialog)return;window.RebuildDemo?.pausePreviews(dialog);portals.delete(dialog);"
                assert source.count(old)==1
                source=source.replace(old,new)
                old="const set=(id,val)=>{settings[id]=val;changed();};"
                new="const set=(id,val)=>{settings[id]=val;changed();for(const portal of portals){const demo=portal.querySelector('.cs-optical-demo');if(demo)window.RebuildDemo?.cinemaOptics(demo,settings);}};"
                assert source.count(old)==1
                source=source.replace(old,new)
                old="if(tab==='Setup')wheels(content,p.fields||[]);else{content.append"
                new="if(tab==='Setup'){wheels(content,p.fields||[]);if(window.RebuildDemo){const demo=node('section','cs-optical-demo');window.RebuildDemo.cinemaOptics(demo,settings);content.append(demo);}}else{content.append"
                assert source.count(old)==1
                source=source.replace(old,new)
                old="const n=photo('',(index+off+options.length)%options.length);n.classList.add"
                new="const option=(index+off+options.length)%options.length;const n=window.RebuildDemo?.parameterPreview(key,options[option],off===0)||photo('',option);n.classList.add"
                assert source.count(old)==1
                source=source.replace(old,new)
            if path.name=='full_domain.js':
                def replace(old,new):
                    nonlocal source
                    assert source.count(old)==1,old
                    source=source.replace(old,new)
                replace("  const workspaceKey=()=>","  let canvasId=null;\n  const workspaceKey=()=>active.id==='site-canvas'&&canvasId?'site-canvas--'+canvasId:")
                replace('shell=null,carryMedia=[]}={})','shell=null,carryMedia=[],canvasId:nextCanvas=null}={})')
                replace("    active=tool;contextShell=", "    canvasId=tool.id==='site-canvas'&&/^[a-f0-9]{32}$/.test(nextCanvas||'')?nextCanvas:null;\n    if(canvasId)routeParams={...routeParams,canvas:canvasId};\n    active=tool;contextShell=")
                replace("shell:q.get('shell')}),epoch","shell:q.get('shell'),canvasId:q.get('canvas')}),epoch")
                replace("shell:initial.get('shell')});","shell:initial.get('shell'),canvasId:initial.get('canvas')});")
                replace("    if(selectedTab==='history'){", "    if(selectedTab==='history'&&window.RebuildModules?.history){window.RebuildModules.history(target,{workspaceId:workspaceKey()});return;}\n    if(selectedTab==='history'){")
                replace('  function openImageEditor(asset,slot){','''  function openImageEditor(asset,slot){
    if(window.RebuildModules?.mask){const key=workspaceKey(),epoch=requestEpoch;
      return window.RebuildModules.mask({asset,mask:current.mask?.source_id===asset.id?assetBy(current.mask.id):null,onSaved:async saved=>{
        if(epoch!==requestEpoch||key!==workspaceKey()||!slotAssets(slot).some(a=>a.id===asset.id))throw Error('蒙版已保存到素材库，当前参考图已变化。');
        state=await api('/api/state');
        if(epoch!==requestEpoch||key!==workspaceKey()||!slotAssets(slot).some(a=>a.id===asset.id))throw Error('蒙版已保存到素材库，当前参考图已变化。');
        current.mask={id:saved.id,source_id:asset.id,slot:slot.id,strokes:[],history_simplified:false};
        dirty();if(!await save())throw Error('蒙版已保存到素材库，工作区需要解决保存冲突。');render();
      }});
    }''')
                replace("btn('Inpaint / mask',()=>openImageEditor(asset,slot))","btn('编辑蒙版',()=>openImageEditor(asset,slot))")
                replace("const stateLabel=el('span','domain-save-status','Local inputs only · Training is off');",
                    """if(chosen.length)actions.append(btn(character?'保存为角色素材':'保存为灵感素材',()=>window.RebuildModules.element(chosen,character?'character':'style')));
                    const stateLabel=el('span','domain-save-status','Local inputs only · Training is off');""")
                replace("  function render(){\n    renderSerial++;",
                        """  function mountLocalDemo(spec,epoch,ticket,target=host){
    if(ticket!==renderSerial||epoch!==requestEpoch||!target.isConnected||target.querySelector('.domain-loading'))return;
    const emptySlot=kind=>(spec.inputs||[]).find(slot=>(slot.accept||'image').split(',').includes(kind)&&!slotAssets(slot).length);
    const use=async(blob,label,kind)=>{
      const slot=emptySlot(kind);
      if(!slot||epoch!==requestEpoch||ticket!==renderSerial)throw Error('素材槽已变化，请重新打开示例。');
      const suffix={'video/mp4':'.mp4','image/jpeg':'.jpg','image/webp':'.webp','image/png':'.png'}[blob.type];
      if(!suffix)throw Error('无法识别本地示例格式。');
      return uploadFile(new File([blob],'本地示例_'+label+suffix,{type:blob.type}),slot,()=>!slotAssets(slot).length);
    };
    use.canUse=kind=>Boolean(emptySlot(kind));
    window.RebuildDemo?.mount(target,active,spec,current.cameraSettings?.[spec.cameraControl?.id],use,current.fields);
  }
  function render(){
    renderSerial++;""")
                replace("host.replaceChildren();host.dataset.layout=spec.layout||'form';","window.RebuildDemo?.pausePreviews(host);host.replaceChildren();host.dataset.layout=spec.layout||'form';")
                replace("host.dataset.tool=active.id;\n    if(spec.layout==='site-library')",
                        """host.dataset.tool=active.id;
    const demoTicket=renderSerial,demoEpoch=requestEpoch;
    queueMicrotask(()=>mountLocalDemo(spec,demoEpoch,demoTicket));
    if(spec.layout==='site-library')""")
                replace("host.append(dock);\n    }catch(error){if(epoch===requestEpoch){",
                        "host.append(dock);mountLocalDemo(spec,epoch,ticket);\n    }catch(error){if(epoch===requestEpoch){")
                replace("activeComponent=component;host.replaceChildren(component.element);\n    }catch(error){if(epoch===requestEpoch&&ticket===renderSerial)",
                        "activeComponent=component;host.replaceChildren(component.element);mountLocalDemo(spec,epoch,ticket);\n    }catch(error){if(epoch===requestEpoch&&ticket===renderSerial)")
                replace("target.replaceChildren();for(const tab of host.querySelectorAll('[data-view]'))",
                        """window.RebuildDemo?.pausePreviews(target);target.replaceChildren();
    if(['help','library','explore'].includes(selectedTab)){
      const tab=selectedTab,epoch=requestEpoch,ticket=renderSerial;
      queueMicrotask(()=>{if(selectedTab===tab)mountLocalDemo(formSpec(),epoch,ticket,target);});
    }
    for(const tab of host.querySelectorAll('[data-view]'))""")
                replace("if(select&&added){putInput(slot,added);",
                        "if(select&&added){if(typeof select==='function'&&!select()){toast('示例已保存到素材库，当前输入已有素材。');return;}putInput(slot,added);")
                replace("image.alt='Independent reference photo';fan.append(image);","image.alt='Independent reference photo';window.RebuildDemo?.image(image,window.RebuildDemo.groupSlot(active,formSpec(),i,className==='cinema-film-fan'?'film':null));fan.append(image);")
                replace("image.alt='Independent image for the '+name+' interface';card.append","image.alt='Independent image for the '+name+' interface';window.RebuildDemo?.image(image,['edit-relight','edit-inpaint','edit-layers','edit-text','edit-effects'][modes.indexOf(name)]);card.append")
                replace("choice.setAttribute('aria-label',item.label);choice.append(el('strong','',item.label),el('small','',item.description||''));",
                        "choice.setAttribute('aria-label',item.label);const icon=window.RebuildDemo?.modelIcon(item);if(icon)choice.append(icon);choice.append(el('strong','',item.label),el('small','',item.description||''));")
                replace("button.title=Object.values(selected).join(' · ');","button.title=Object.values(selected).join(' · ');window.RebuildDemo?.cameraSummary(button,control,value,selected);")
                replace("updateCameraSummary(anchor,control,value);dirty();","updateCameraSummary(anchor,control,value);window.RebuildDemo?.cameraSettings(host,control,value);dirty();")
                marker='return{navigate,save,openTools,openSiteSearch,get active(){return active?.id||null;},catalog};'
                replace(marker,'''return{navigate,save,openTools,openSiteSearch,get active(){return active?.id||null;},catalog,
                  context(){return active&&current?{workspace_id:workspaceKey(),workspace_revision:revision,origin_tool:active.id,model:modelId,canvas_id:canvasId,data:structuredClone(current)}:null;}};''')
                source+='''\nSiteLibraryModule.createSiteLibrary=ctx=>window.RebuildModules.library(ctx);
SiteAccountModule.createSiteAccount=ctx=>window.RebuildModules.account(ctx);
'''
            return self.bytes(source.encode(),'text/javascript; charset=utf-8')
        return super().file(path,name)

    def check_host(self):
        if self.headers.get('Host')!=f'127.0.0.1:{self.server.server_port}':raise app.Problem('请求地址不匹配。',403)

    def session(self):
        try:
            cookie=http.cookies.SimpleCookie(self.headers.get('Cookie',''));value=cookie.get(self.server.cookie_name)
            token=value.value if value else''
        except http.cookies.CookieError:token=''
        return self.server.accounts.session(token),token

    def protected(self,session):
        if not session:raise app.Problem('请先登录，当前输入不会发送给生成服务。',401)
        return session['user']

    def body(self,limit=140*1024*1024):
        if self.headers.get_content_type()!='application/json':raise app.Problem('请求需要JSON。',415)
        try:length=int(self.headers.get('Content-Length','0'))
        except ValueError:raise app.Problem('请求大小无效。',413)
        if not 0<length<=limit:raise app.Problem('请求大小超出范围。',413)
        try:value=json.loads(self.rfile.read(length),parse_constant=lambda x:(_ for _ in()).throw(ValueError()))
        except(ValueError,RecursionError):raise app.Problem('请求内容无效。',422)
        if not isinstance(value,dict):raise app.Problem('请求应为对象。',422)
        return value

    def cookie(self,value):return self.server.cookie_name+'='+value+'; HttpOnly; SameSite=Strict; Path=/; Max-Age='+('43200'if value else'0')

    def do_GET(self):
        context=None
        try:
            self.check_host();url=urllib.parse.urlsplit(self.path);path=url.path;query=urllib.parse.parse_qs(url.query)
            protected=path.startswith(('/api/','/media/','/study'))
            session=self.session()[0]if protected else None
            if path=='/api/auth/session':return self.json({'configured':self.server.accounts.configured(),'user':session['user']if session else None,'csrf':session['csrf']if session else None,'expires':session['expires']if session else None})
            if protected:
                actor=self.protected(session);context=ACTOR.set(actor)
                if path.startswith('/study'):self.server.accounts.require_owner(actor)
            if match:=re.fullmatch(r'/demo-media/([a-z0-9][a-z0-9-]{0,62}\.(?:png|jpg|webp|mp4|json))',path):
                directory=(ROOT/'rebuild/demo_media').resolve()
                file=(directory/match[1]).resolve()
                if not file.is_relative_to(directory):raise app.Problem('示例文件不在本地素材目录。',404)
                return self.file(file)
            if path in('/rebuild/client.js','/rebuild/client.css','/rebuild/library.js','/rebuild/library.css','/rebuild/editors.js','/rebuild/editors.css','/rebuild/demo.js','/rebuild/demo.css'):
                file=ROOT/'rebuild'/path.split('/')[-1]
                if not file.is_file():raise app.Problem('候选组件尚未就绪。',503)
                return self.bytes(file.read_bytes(),'text/javascript; charset=utf-8'if file.suffix=='.js'else'text/css; charset=utf-8')
            if path=='/api/rebuild/info':return self.json({'project':'higgsfield-interaction-pilot','version':'0.6.0-candidate','accounts':'self_hosted_invitation','tenant':'separate_account_databases','real_execution':'operator_allocation_required','strict_original_private_parity':False})
            if path=='/api/auth/users':return self.json(self.server.accounts.users(session['user']))
            if path=='/api/auth/reset-requests':return self.json(self.server.accounts.reset_requests(session['user']))
            if path=='/api/library':return self.json({'assets':self.server.store.list_assets(query.get('trash',['0'])[0]=='1'),'folders':self.server.store.folders(),'elements':self.server.store.elements(query.get('trash',['0'])[0]=='1')})
            if path=='/api/folders':return self.json(self.server.store.folders())
            if path=='/api/elements':return self.json(self.server.store.elements(query.get('trash',['0'])[0]=='1'))
            if path=='/api/canvases':return self.json(self.server.domains.canvases())
            if match:=re.fullmatch(r'/api/assets/([a-f0-9]{64})/metadata',path):return self.json(self.server.store.asset(match[1]))
            if match:=re.fullmatch(r'/api/folders/([a-f0-9]{32})',path):return self.json(self.server.store.folder(match[1],True))
            if match:=re.fullmatch(r'/api/elements/([a-f0-9]{32})',path):return self.json(self.server.store.element(match[1]))
            if match:=re.fullmatch(r'/api/editor-drafts/([a-z0-9_-]{1,100})',path):return self.json(self.server.store.editor_draft(match[1]))
            if match:=re.fullmatch(r'/api/workspaces/([a-z0-9_-]+)/versions(?:/(\d+))?',path):
                return self.json(self.server.store.version(match[1],int(match[2]))if match[2]else self.server.store.versions(match[1]))
            if path=='/api/generation/capabilities':return self.json(self.server.recipes.public(self.server.pool))
            if path=='/api/generation/jobs':return self.json(self.server.current.jobs.list(query.get('workspace',[None])[0]))
            if match:=re.fullmatch(r'/api/generation/jobs/([a-f0-9]{32})(/export)?',path):
                job=self.server.current.jobs.get(match[1])
                if match[2]:return self.bytes((json.dumps(public(job),ensure_ascii=False,indent=2)+'\n').encode(),'application/json; charset=utf-8','任务_'+job['id']+'.json')
                return self.json(job)
            if match:=re.fullmatch(r'/api/generation/requests/([A-Za-z0-9_-]{16,100})',path):return self.json(self.server.current.jobs.get(idem=match[1]))
            return super().do_GET()
        except app.Problem as error:self.json({'error':str(error)},error.status)
        except(BrokenPipeError,ConnectionResetError):pass
        except Exception:
            logging.error('Rebuild GET failed (%s)',path if 'path'in locals()else'unknown route',exc_info=True)
            self.json({'error':'读取未完成，已有素材、任务和草稿保留。'},500)
        finally:
            if context is not None:ACTOR.reset(context)

    def do_POST(self):
        context=None
        try:
            self.check_host()
            if self.headers.get('Origin')!=f'http://127.0.0.1:{self.server.server_port}':raise app.Problem('请求来源不匹配。',403)
            path=urllib.parse.urlsplit(self.path).path;session,token=self.session();accounts=self.server.accounts
            if path in('/api/auth/setup','/api/auth/login','/api/auth/register','/api/auth/reset-request','/api/auth/reset'):
                body=self.body(32768)
                if path=='/api/auth/reset-request':return self.json(accounts.request_reset(body))
                if path=='/api/auth/reset':return self.json(accounts.reset(body))
                result=accounts.setup(body)if path.endswith('/setup')else accounts.register(body)if path.endswith('/register')else accounts.login(body,self.client_address[0])
                return self.json(result,cookie=self.cookie(result['session_token']))
            actor=self.protected(session);context=ACTOR.set(actor)
            if not secrets.compare_digest(self.headers.get('X-CSRF-Token',''),session['csrf']):raise app.Problem('会话校验已变化，请重新载入当前页面。',403)
            own=path.startswith(('/api/auth/','/api/generation/','/api/editor-drafts/'))or path in('/api/folders','/api/elements','/api/canvases')or bool(re.fullmatch(r'/api/(?:assets/[a-f0-9]{64}/(?:metadata|edit-image|edit-video)|folders/[a-f0-9]{32}/delete|workspaces/[a-z0-9_-]+/restore)',path))
            if not own:return super().do_POST()
            body=self.body(9*1024*1024 if path.startswith('/api/editor-drafts/')else 128*1024)
            if path=='/api/auth/logout':accounts.logout(token);return self.json({'logged_out':True},cookie=self.cookie(''))
            if path=='/api/auth/invite':return self.json(accounts.invite(actor))
            if path=='/api/auth/profile':return self.json(accounts.profile(actor,body))
            if path=='/api/auth/password':return self.json(accounts.change_password(actor,body),cookie=self.cookie(''))
            if path=='/api/auth/reset-issue':return self.json(accounts.issue_reset(actor,body.get('user_id')))
            if path=='/api/auth/disable':return self.json(accounts.disable(actor,body.get('user_id'),body.get('disabled')))
            if path=='/api/folders':return self.json(self.server.store.save_folder(body))
            if match:=re.fullmatch(r'/api/folders/([a-f0-9]{32})/delete',path):return self.json(self.server.store.delete_folder(match[1],body))
            if path=='/api/elements':return self.json(self.server.store.save_element(body))
            if path=='/api/canvases':return self.json(self.server.domains.create_canvas(body))
            if match:=re.fullmatch(r'/api/assets/([a-f0-9]{64})/metadata',path):return self.json(self.server.store.patch_asset(match[1],body))
            if match:=re.fullmatch(r'/api/assets/([a-f0-9]{64})/edit-image',path):return self.json(self.server.store.edit_image(match[1],body))
            if match:=re.fullmatch(r'/api/assets/([a-f0-9]{64})/edit-video',path):return self.json(self.server.current.jobs.create({**body,'asset_id':match[1]},'video_edit'))
            if match:=re.fullmatch(r'/api/editor-drafts/([a-z0-9_-]{1,100})',path):return self.json(self.server.store.save_editor_draft(match[1],body))
            if match:=re.fullmatch(r'/api/workspaces/([a-z0-9_-]+)/restore',path):return self.json(self.server.domains.restore(match[1],body))
            if path=='/api/generation/jobs':return self.json(self.server.current.jobs.create(body))
            if match:=re.fullmatch(r'/api/generation/jobs/([a-f0-9]{32})/cancel',path):return self.json(self.server.current.jobs.cancel(match[1]))
            if match:=re.fullmatch(r'/api/generation/jobs/([a-f0-9]{32})/check',path):
                return self.json(self.server.current.jobs.check(match[1]))
            raise app.Problem('找不到该操作。',404)
        except app.Problem as error:self.json({'error':str(error)},error.status)
        except(BrokenPipeError,ConnectionResetError):pass
        except Exception:
            logging.error('Rebuild POST failed (%s)',path if 'path'in locals()else'unknown route',exc_info=True)
            self.json({'error':'操作未完成，输入保留；生成响应不明时请按原编号查询。'},500)
        finally:
            if context is not None:ACTOR.reset(context)


def main():
    parser=argparse.ArgumentParser();parser.add_argument('--port',type=int,default=19462);parser.add_argument('--data',type=Path,required=True);parser.add_argument('--resource-policy',type=Path);parser.add_argument('--recipes',type=Path)
    args=parser.parse_args();server=RebuildServer(args.data,args.port,args.resource_policy,recipe_file=args.recipes)
    print(json.dumps({'project':'higgsfield-interaction-pilot','version':'0.6.0-candidate','port':args.port,'data':str(args.data.resolve()),'resource_policy_present':bool(args.resource_policy),'old_instances_restarted':False}),flush=True)
    try:server.serve_forever()
    except KeyboardInterrupt:pass
    finally:server.server_close()


if __name__=='__main__':main()
