"""Per-account assets, reusable elements and immutable workspace revisions."""
from __future__ import annotations
import base64,io,json,math,re,shutil,subprocess,time,uuid
from pathlib import Path
from PIL import Image,ImageEnhance,ImageOps
import app
from full_domain import DomainStore


def bounded_text(value,limit=160):
    if not isinstance(value,str)or not value.strip()or len(value)>limit:raise app.Problem('名称或内容无效。',422)
    return value.strip()


def number(value,lo,hi):
    if isinstance(value,bool)or not isinstance(value,(int,float))or not math.isfinite(value)or not lo<=value<=hi:raise app.Problem('操作参数超出范围。',422)
    return value


class ManagedStore(app.Store):
    def __init__(self,directory):
        self.managed_ready=False
        super().__init__(directory,fixture=False)
        self.db.executescript('''
        CREATE TABLE IF NOT EXISTS asset_metadata(id TEXT PRIMARY KEY,revision INTEGER NOT NULL,data TEXT NOT NULL);
        CREATE TABLE IF NOT EXISTS folders(id TEXT PRIMARY KEY,revision INTEGER NOT NULL,data TEXT NOT NULL);
        CREATE TABLE IF NOT EXISTS elements(id TEXT PRIMARY KEY,revision INTEGER NOT NULL,data TEXT NOT NULL);
        CREATE TABLE IF NOT EXISTS workspace_versions(workspace TEXT NOT NULL,revision INTEGER NOT NULL,
          data TEXT NOT NULL,at REAL NOT NULL,PRIMARY KEY(workspace,revision));
        CREATE TABLE IF NOT EXISTS asset_jobs(asset_id TEXT NOT NULL,job_id TEXT NOT NULL,
          PRIMARY KEY(asset_id,job_id));
        CREATE TABLE IF NOT EXISTS editor_drafts(id TEXT PRIMARY KEY,revision INTEGER NOT NULL,
          data TEXT NOT NULL,updated REAL NOT NULL);
        ''');self.db.commit();self.managed_ready=True

    def metadata(self,identity):
        with self.lock:row=self.db.execute('SELECT * FROM asset_metadata WHERE id=?',(identity,)).fetchone()
        return {'revision':row['revision']if row else 0,'title':None,'folder':None,'favorite':False,'trashed':False,**(json.loads(row['data'])if row else{})}

    def asset(self,identity):
        if not isinstance(identity,str)or not re.fullmatch(r'[a-f0-9]{64}',identity):raise app.Problem('素材不存在。',404)
        asset=super().asset(identity)
        if self.managed_ready:
            asset['metadata']=self.metadata(identity)
        return asset

    def active_asset(self,identity):
        asset=self.asset(identity)
        if asset.get('metadata',{}).get('trashed'):raise app.Problem('请先从回收站恢复该素材。',409)
        return asset

    def list_assets(self,trash=False):
        rows=super().list_assets()
        return [dict(a,metadata=self.metadata(a['id']))for a in rows if self.metadata(a['id'])['trashed']==trash]

    def add_image(self,raw,name='reference.png',**extra):
        asset=super().add_image(raw,name,**extra)
        # Keep original bytes, while recording the dimensions browsers display.
        with Image.open(io.BytesIO(raw))as image:
            orientation=image.getexif().get(274)
            if orientation in(5,6,7,8):
                asset.update(width=image.height,height=image.width,encoded_dimensions=[image.width,image.height])
                with self.lock:self.db.execute('UPDATE assets SET data=? WHERE id=?',(app.packed(asset),asset['id']));self.db.commit()
        return self.asset(asset['id'])

    def patch_asset(self,identity,body):
        self.asset(identity)
        if set(body)-{'expected_revision','title','folder','favorite','trashed'}:raise app.Problem('未知素材操作。',422)
        with self.lock:
            old=self.metadata(identity)
            if type(body.get('expected_revision'))is not int or body['expected_revision']!=old['revision']:raise app.Problem('素材信息已变化，请刷新后再操作。',409)
            new={k:v for k,v in old.items()if k!='revision'}
            if 'title'in body:new['title']=bounded_text(body['title'])
            if 'folder'in body:
                folder=body['folder']or None
                if folder:self.folder(folder)
                new['folder']=folder
            for flag in('favorite','trashed'):
                if flag in body:
                    if type(body[flag])is not bool:raise app.Problem('素材状态无效。',422)
                    new[flag]=body[flag]
            self.db.execute('INSERT INTO asset_metadata VALUES(?,?,?) ON CONFLICT(id) DO UPDATE SET revision=excluded.revision,data=excluded.data',(identity,old['revision']+1,app.packed(new)));self.db.commit()
        return self.asset(identity)

    def folders(self,trash=None):
        with self.lock:rows=[dict(id=r['id'],revision=r['revision'],**json.loads(r['data']))for r in self.db.execute('SELECT * FROM folders')]
        return [r for r in rows if trash is None or bool(r.get('trashed'))==trash]

    def folder(self,identity,allow_trash=False):
        with self.lock:row=self.db.execute('SELECT * FROM folders WHERE id=?',(identity,)).fetchone()
        if not row:raise app.Problem('文件夹不存在。',404)
        value=dict(id=row['id'],revision=row['revision'],**json.loads(row['data']))
        if value.get('trashed')and not allow_trash:raise app.Problem('请先恢复该文件夹。',409)
        return value

    def save_folder(self,body):
        identity=body.get('id')or uuid.uuid4().hex;parent=body.get('parent')or None
        if not re.fullmatch(r'[a-f0-9]{32}',identity):raise app.Problem('文件夹标识无效。',422)
        name=bounded_text(body.get('name'));trashed=body.get('trashed',False)
        if type(trashed)is not bool:raise app.Problem('文件夹状态无效。',422)
        with self.lock:
            row=self.db.execute('SELECT * FROM folders WHERE id=?',(identity,)).fetchone();revision=row['revision']if row else 0
            if type(body.get('expected_revision'))is not int or body['expected_revision']!=revision:raise app.Problem('文件夹已更新，请重新读取。',409)
            visited={identity};cursor=parent
            while cursor:
                if cursor in visited or len(visited)>=8:raise app.Problem('文件夹不能循环嵌套，最多8层。',422)
                visited.add(cursor);cursor=self.folder(cursor).get('parent')
            children={}
            for entry in self.folders(False):children.setdefault(entry.get('parent'),[]).append(entry['id'])
            pending=[(identity,0)];walked=set();height=0
            while pending:
                item,depth=pending.pop()
                if item in walked:raise app.Problem('文件夹层级存在循环，未移动。',409)
                walked.add(item);height=max(height,depth)
                pending.extend((child,depth+1)for child in children.get(item,[]))
            if len(visited)+height>8:raise app.Problem('移动后子文件夹将超过8层，请先调整子项。',422)
            if any(f['id']!=identity and f.get('parent')==parent and f['name'].casefold()==name.casefold()for f in self.folders(False)):raise app.Problem('同一层已有同名文件夹。',409)
            if trashed:raise app.Problem('移入回收站请使用删除文件夹操作。',422)
            self.db.execute('INSERT INTO folders VALUES(?,?,?) ON CONFLICT(id) DO UPDATE SET revision=excluded.revision,data=excluded.data',(identity,revision+1,app.packed({'name':name,'parent':parent,'trashed':False})));self.db.commit()
        return self.folder(identity)

    def delete_folder(self,identity,body):
        with self.lock:
            folder=self.folder(identity)
            if body.get('expected_revision')!=folder['revision']:raise app.Problem('文件夹已更新。',409)
            if any(f.get('parent')==identity for f in self.folders(False))or any(self.metadata(a['id']).get('folder')==identity for a in super().list_assets()):
                raise app.Problem('先移出子文件夹和素材，再删除空文件夹。',409)
            data={k:v for k,v in folder.items()if k not in('id','revision')};data['trashed']=True
            self.db.execute('UPDATE folders SET revision=?,data=? WHERE id=?',(folder['revision']+1,app.packed(data),identity));self.db.commit()
        return dict(self.folder(identity,True),deleted=True,files_deleted=0)

    def elements(self,trash=False):
        with self.lock:rows=self.db.execute('SELECT * FROM elements').fetchall()
        values=[dict(id=r['id'],revision=r['revision'],**json.loads(r['data']))for r in rows]
        return [v for v in values if bool(v.get('trashed'))==trash]

    def element(self,identity):
        with self.lock:row=self.db.execute('SELECT * FROM elements WHERE id=?',(identity,)).fetchone()
        if not row:raise app.Problem('元素不存在。',404)
        return dict(id=row['id'],revision=row['revision'],**json.loads(row['data']))

    def save_element(self,body):
        identity=body.get('id')or uuid.uuid4().hex
        if not re.fullmatch(r'[a-f0-9]{32}',identity):raise app.Problem('元素标识无效。',422)
        with self.lock:
            row=self.db.execute('SELECT * FROM elements WHERE id=?',(identity,)).fetchone();revision=row['revision']if row else 0
            old=json.loads(row['data'])if row else{}
            if type(body.get('expected_revision'))is not int or body['expected_revision']!=revision:raise app.Problem('元素已更新，请重新读取。',409)
            refs=body.get('asset_ids',old.get('asset_ids',[]))
            if not isinstance(refs,list)or not 1<=len(refs)<=20 or any(not isinstance(ref,str)for ref in refs)or len(set(refs))!=len(refs):raise app.Problem('元素需包含1–20个不重复素材。',422)
            for asset in refs:self.asset(asset)
            role=body.get('role',old.get('role','other'))
            if role not in('character','product','style','location','other'):raise app.Problem('元素分类无效。',422)
            description=body.get('description',old.get('description',''))
            if not isinstance(description,str)or len(description)>4000:raise app.Problem('元素说明过长。',422)
            trashed=body.get('trashed',old.get('trashed',False))
            if type(trashed)is not bool:raise app.Problem('元素状态无效。',422)
            data={'name':bounded_text(body.get('name',old.get('name'))),'description':description,'asset_ids':refs,'role':role,'trashed':trashed,'updated':time.time(),'created':old.get('created',time.time()),'training_status':'not_trained'}
            self.db.execute('INSERT INTO elements VALUES(?,?,?) ON CONFLICT(id) DO UPDATE SET revision=excluded.revision,data=excluded.data',(identity,revision+1,app.packed(data)));self.db.commit()
        return self.element(identity)

    def versions(self,workspace):
        with self.lock:return [dict(revision=r['revision'],at=r['at'])for r in self.db.execute('SELECT revision,at FROM workspace_versions WHERE workspace=? ORDER BY revision DESC LIMIT 100',(workspace,))]

    def version(self,workspace,revision):
        with self.lock:row=self.db.execute('SELECT * FROM workspace_versions WHERE workspace=? AND revision=?',(workspace,revision)).fetchone()
        if not row:raise app.Problem('该版本不存在。',404)
        return dict(id=workspace,revision=row['revision'],data=json.loads(row['data']),updated=row['at'])

    def editor_draft(self,identity):
        if not re.fullmatch(r'[a-z0-9][a-z0-9_-]{0,99}',identity):raise app.Problem('编辑稿标识无效。',422)
        with self.lock:row=self.db.execute('SELECT * FROM editor_drafts WHERE id=?',(identity,)).fetchone()
        return {'id':identity,'revision':row['revision']if row else 0,'data':json.loads(row['data'])if row else{},'updated':row['updated']if row else None}

    def save_editor_draft(self,identity,body):
        data=body.get('data')
        try:raw=json.dumps(data,ensure_ascii=False,allow_nan=False)
        except(ValueError,TypeError):raise app.Problem('编辑稿数据无效。',422)
        if not isinstance(data,dict)or len(raw.encode())>8*1024*1024:raise app.Problem('编辑草稿超过8MB，请先保存为图片再继续。',422)
        with self.lock:
            current=self.editor_draft(identity)
            if type(body.get('expected_revision'))is not int or body['expected_revision']!=current['revision']:raise app.Problem('编辑草稿有更新，当前图稿保留，请明确选择版本。',409)
            self.db.execute('INSERT INTO editor_drafts VALUES(?,?,?,?) ON CONFLICT(id) DO UPDATE SET revision=excluded.revision,data=excluded.data,updated=excluded.updated',(identity,current['revision']+1,raw,time.time()));self.db.commit()
        return self.editor_draft(identity)

    def link_result(self,asset,job):
        with self.lock:self.db.execute('INSERT OR IGNORE INTO asset_jobs VALUES(?,?)',(asset,job));self.db.commit()

    def edit_image(self,identity,body):
        asset=self.active_asset(identity)
        if asset['kind']!='image':raise app.Problem('请选择图片。',422)
        operations=body.get('operations',[])
        if not isinstance(operations,list)or not 1<=len(operations)<=20:raise app.Problem('请选择1–20步图片编辑。',422)
        with Image.open(asset['path'])as source:image=ImageOps.exif_transpose(source).convert('RGBA')
        for op in operations:
            if not isinstance(op,dict):raise app.Problem('编辑步骤无效。',422)
            action=op.get('op')
            if action=='crop':
                x,y=int(number(op.get('x'),0,image.width)),int(number(op.get('y'),0,image.height))
                width,height=int(number(op.get('width'),64,image.width)),int(number(op.get('height'),64,image.height))
                if x+width>image.width or y+height>image.height:raise app.Problem('裁剪区域超出图片。',422)
                image=image.crop((x,y,x+width,y+height))
            elif action=='rotate':
                degrees=op.get('degrees')
                if degrees not in(-90,90,180):raise app.Problem('旋转角度须为90、-90或180。',422)
                image=image.rotate(-degrees,expand=True)
            elif action=='flip':
                if op.get('axis')not in('horizontal','vertical'):raise app.Problem('翻转方向无效。',422)
                image=ImageOps.mirror(image)if op['axis']=='horizontal'else ImageOps.flip(image)
            elif action in('brightness','contrast','saturation'):
                enhancer={'brightness':ImageEnhance.Brightness,'contrast':ImageEnhance.Contrast,'saturation':ImageEnhance.Color}[action]
                alpha=image.getchannel('A');image=enhancer(image.convert('RGB')).enhance(number(op.get('value'),0,3)).convert('RGBA');image.putalpha(alpha)
            else:raise app.Problem('该图片编辑尚未提供。',422)
        out=io.BytesIO();image.save(out,format='PNG')
        return self.add_image(out.getvalue(),str(body.get('name')or'编辑_'+asset['name']+'.png')[:200],derived_from=identity,operation='non_destructive_image_edit',edit=operations)

    def edit_video(self,identity,body,domains):
        asset=self.active_asset(identity)
        if asset['kind']!='video':raise app.Problem('请选择视频。',422)
        duration=asset['duration'];start=number(body.get('start',0),0,duration);end=number(body.get('end',duration),0,duration)
        if not .1<=end-start<=600:raise app.Problem('导出片段须为0.1–600秒。',422)
        speed=number(body.get('speed',1),.5,2);mute=body.get('mute',False)
        if type(mute)is not bool:raise app.Problem('静音参数无效。',422)
        executable=shutil.which('ffmpeg')
        if not executable:raise app.Problem('当前环境没有FFmpeg，未修改原片。',503)
        filters=[];crop=body.get('crop')
        if crop:
            if not isinstance(crop,dict):raise app.Problem('裁剪参数无效。',422)
            x,y=int(number(crop.get('x'),0,asset['width'])),int(number(crop.get('y'),0,asset['height']))
            w,h=int(number(crop.get('width'),64,asset['width'])),int(number(crop.get('height'),64,asset['height']))
            if x+w>asset['width']or y+h>asset['height']:raise app.Problem('视频裁剪区域超出原片。',422)
            filters.append(f'crop={w}:{h}:{x}:{y}')
        rotation=body.get('rotate',0)
        if rotation not in(0,90,180,270):raise app.Problem('视频旋转参数无效。',422)
        if rotation in(90,270):filters.append('transpose='+('1'if rotation==90 else'2'))
        elif rotation==180:filters.extend(['hflip','vflip'])
        filters.append(f'setpts=(PTS-STARTPTS)/{speed}')
        filters.append('scale=trunc(iw/2)*2:trunc(ih/2)*2')
        target=self.media/('edit_'+uuid.uuid4().hex+'.mp4')
        command=[executable,'-v','error','-nostdin','-ss',str(start),'-t',str(end-start),'-i',asset['path'],'-map','0:v:0','-map','0:a?','-vf',','.join(filters),'-c:v','libx264','-preset','veryfast','-threads','2','-pix_fmt','yuv420p']
        if mute:command+=['-an']
        else:command+=['-c:a','aac','-af',f'asetpts=PTS-STARTPTS,atempo={speed}']
        command+=['-t',str((end-start)/speed),'-movflags','+faststart',str(target)]
        try:
            subprocess.run(command,capture_output=True,check=True,timeout=240,creationflags=getattr(subprocess,'CREATE_NO_WINDOW',0)|getattr(subprocess,'BELOW_NORMAL_PRIORITY_CLASS',0))
            raw=target.read_bytes()
            if len(raw)>100*1024*1024:raise app.Problem('导出文件超出100MB，本次未替换原片。',422)
            name=Path(str(body.get('name')or'剪辑_'+asset['name'])).stem[:180]+'.mp4'
            result=domains.upload({'kind':'video','name':name,'data':base64.b64encode(raw).decode()})
            result.update(derived_from=identity,operation='non_destructive_video_edit',edit={'start':start,'end':end,'speed':speed,'mute':mute,'rotate':rotation,'crop':crop})
            if result['id']!=identity:
                with self.lock:self.db.execute('UPDATE assets SET data=? WHERE id=?',(app.packed(result),result['id']));self.db.commit()
            return result
        except(subprocess.CalledProcessError,subprocess.TimeoutExpired):raise app.Problem('视频处理未完成，原片和编辑参数仍保留。',422)
        finally:
            if target.exists():target.unlink()


class VersionedDomains(DomainStore):
    def upload(self,body):
        if body.get('kind')=='image'and body.get('operation')=='local_cpu_image_edit'and not body.get('derived_from'):
            try:raw=base64.b64decode(body['data'],validate=True)
            except(ValueError,TypeError,KeyError):raise app.Problem('图片传输未完成，请重新选择。',422)from None
            return self.store.add_image(raw,str(body.get('name')or'绘制.png')[:200],operation='local_cpu_image_edit')
        return super().upload(body)

    def canvases(self):
        with self.store.lock:
            rows=self.store.db.execute("SELECT * FROM tool_drafts WHERE id GLOB 'site-canvas--*' ORDER BY updated DESC").fetchall()
        return [{'id':r['id'].removeprefix('site-canvas--'),'title':json.loads(r['data']).get('canvas',{}).get('title','未命名画布'),
                 'revision':r['revision'],'updated':r['updated']}for r in rows if re.fullmatch(r'site-canvas--[a-f0-9]{32}',r['id'])]

    def create_canvas(self,body):
        title=bounded_text(body.get('title'))
        if not title:raise app.Problem('请填写画布名称。',422)
        identity=uuid.uuid4().hex
        record=self.save('site-canvas--'+identity,{'expected_revision':0,'data':{'tool':'site-canvas','inputs':{},'fields':{},'canvas':{'title':title,'nodes':[],'edges':[]}}})
        return {'id':identity,'title':title,'revision':record['revision'],'updated':record['updated']}

    def save(self,identity,body):
        identity=self.identity(identity);data=body.get('data')
        if not isinstance(data,dict)or len(app.packed(data).encode())>256*1024:raise app.Problem('方案内容过大。',422)
        def valid(value,depth=0):
            if depth>12:raise app.Problem('方案嵌套过深。',422)
            if isinstance(value,dict):
                for key,item in value.items():
                    if not isinstance(key,str)or len(key)>150:raise app.Problem('方案字段无效。',422)
                    valid(item,depth+1)
            elif isinstance(value,list):
                if len(value)>1000:raise app.Problem('方案项目过多。',422)
                for item in value:valid(item,depth+1)
            elif isinstance(value,float)and not math.isfinite(value):raise app.Problem('方案数值无效。',422)
            elif value is not None and not isinstance(value,(str,int,float,bool)):raise app.Problem('方案内容无效。',422)
        valid(data)
        if not isinstance(data.get('inputs',{}),dict):raise app.Problem('素材槽位无效。',422)
        for value in data.get('inputs',{}).values():
            refs=value if isinstance(value,list)else[value]
            if len(refs)>50:raise app.Problem('单槽位最多50个素材。',422)
            for ref in refs:
                if ref:
                    if not isinstance(ref,str):raise app.Problem('素材标识无效。',422)
                    self.store.asset(ref)
        with self.store.lock:
            current=self.read(identity)
            if type(body.get('expected_revision'))is not int or body['expected_revision']!=current['revision']:raise app.Problem('方案已更新，当前输入保留；请读取或明确覆盖。',409)
            revision=current['revision']+1;now=time.time();raw=app.packed(data)
            self.store.db.execute('BEGIN IMMEDIATE')
            try:
                self.store.db.execute('INSERT INTO tool_drafts VALUES(?,?,?,?) ON CONFLICT(id) DO UPDATE SET revision=excluded.revision,data=excluded.data,updated=excluded.updated',(identity,revision,raw,now))
                self.store.db.execute('INSERT INTO workspace_versions VALUES(?,?,?,?)',(identity,revision,raw,now));self.store.db.commit()
            except Exception:self.store.db.rollback();raise
        return self.read(identity)

    def restore(self,identity,body):
        historical=self.store.version(self.identity(identity),body.get('revision'))
        return self.save(identity,{'expected_revision':body.get('expected_revision'),'data':historical['data']})
