"""Local study workspaces and media. No remote generation operations."""
import base64
import json
import math
import re
import shutil
import subprocess
import time
import uuid
from pathlib import Path


class DomainStore:
    def __init__(self, store, problem, packed, digest):
        self.store,self.Problem,self.packed,self.digest=store,problem,packed,digest
        with store.lock:
            store.db.execute('CREATE TABLE IF NOT EXISTS tool_drafts(id TEXT PRIMARY KEY, revision INTEGER NOT NULL, data TEXT NOT NULL, updated REAL NOT NULL)')
            store.db.commit()

    def identity(self, value):
        if not isinstance(value,str) or not re.fullmatch(r'[a-z0-9][a-z0-9_-]{0,100}',value):
            raise self.Problem('Invalid tool workspace.')
        return value

    def read(self, identity):
        identity=self.identity(identity)
        with self.store.lock:
            row=self.store.db.execute('SELECT * FROM tool_drafts WHERE id=?',(identity,)).fetchone()
        return dict(id=identity,revision=row['revision'] if row else 0,data=json.loads(row['data']) if row else {},updated=row['updated'] if row else None)

    def save(self, identity, body):
        identity=self.identity(identity)
        data=body.get('data')
        if not isinstance(data,dict) or len(self.packed(data).encode())>256*1024:
            raise self.Problem('This workspace is too large to save.')
        def validate(value,depth=0):
            if depth>12: raise self.Problem('Workspace nesting is too deep.')
            if isinstance(value,dict):
                for key,item in value.items():
                    if not isinstance(key,str) or len(key)>150: raise self.Problem('Invalid workspace field.')
                    validate(item,depth+1)
            elif isinstance(value,list):
                if len(value)>1000: raise self.Problem('Too many workspace items.')
                for item in value: validate(item,depth+1)
            elif isinstance(value,float) and not math.isfinite(value): raise self.Problem('Invalid numeric value.')
            elif value is not None and not isinstance(value,(str,int,float,bool)): raise self.Problem('Invalid workspace value.')
        validate(data)
        if not isinstance(data.get('inputs',{}),dict):raise self.Problem('Invalid media inputs.')
        for identity_value in data.get('inputs',{}).values():
            values=identity_value if isinstance(identity_value,list) else [identity_value]
            if len(values)>50:raise self.Problem('Choose at most 50 references for one slot.')
            for media_identity in values:
                if media_identity:self.store.asset(media_identity)
        with self.store.lock:
            current=self.read(identity)
            if body.get('expected_revision')!=current['revision']:
                raise self.Problem('This tool has newer saved changes. Your input is kept locally; reload or export your setup before replacing it.',409)
            self.store.db.execute('INSERT INTO tool_drafts VALUES(?,?,?,?) ON CONFLICT(id) DO UPDATE SET revision=excluded.revision,data=excluded.data,updated=excluded.updated',
                                  (identity,current['revision']+1,self.packed(data),time.time()))
            self.store.db.commit()
            return self.read(identity)

    def upload(self, body):
        try: raw=base64.b64decode(body['data'],validate=True)
        except Exception: raise self.Problem('File transfer was incomplete. Select the file again.')
        name=str(body.get('name','upload'))[:240]
        kind=body.get('kind','image')
        if kind=='image':
            extra={}
            if body.get('derived_from'):
                self.store.asset(body['derived_from']);extra['derived_from']=body['derived_from']
                extra['operation']=body.get('operation') if body.get('operation') in ['local_cpu_image_edit','mask'] else 'local-editor-save'
                if isinstance(body.get('edit'),dict) and len(self.packed(body['edit']).encode())<100_000:extra['edit']=body['edit']
            return self.store.add_image(raw,name,**extra)
        if kind not in ['video','audio'] or not 0<len(raw)<=100*1024*1024:
            raise self.Problem('Choose a video or audio file under 100 MB.')
        probe=shutil.which('ffprobe')
        if not probe: raise self.Problem('Local video inspection is unavailable.',503)
        extension=Path(name).suffix.lower()
        allowed=['.mp4','.webm','.mov','.m4v'] if kind=='video' else ['.mp3','.wav','.m4a','.ogg','.flac','.aac']
        if extension not in allowed: raise self.Problem('Unsupported media file format.')
        identity=self.digest(raw)
        temporary=self.store.media/f'upload_{uuid.uuid4().hex}{extension}'
        temporary.write_bytes(raw)
        try:
            run=subprocess.run([probe,'-v','error','-show_entries','format=duration:stream=codec_type,width,height','-of','json',str(temporary)],capture_output=True,timeout=20,check=True,creationflags=getattr(subprocess,'CREATE_NO_WINDOW',0))
            info=json.loads(run.stdout)
            duration=float(info['format']['duration'])
            streams=info.get('streams',[])
            video=next((item for item in streams if item.get('codec_type')=='video'),None)
            if not math.isfinite(duration) or duration<=0 or duration>3600 or kind=='video' and not video:
                raise self.Problem('The file has no playable media or exceeds the one-hour local preview limit.')
            if kind=='audio' and not any(item.get('codec_type')=='audio' for item in streams):
                raise self.Problem('This file has no audio track.')
            path=self.store.media/f'{identity}{extension}'
            if not path.exists(): temporary.replace(path)
            asset=dict(id=identity,kind=kind,name=Path(name).name,path=str(path),sha256=identity,duration=duration,
                       width=video.get('width') if video else None,height=video.get('height') if video else None,created=time.time(),fixture=self.store.fixture,source='local-upload')
            with self.store.lock:
                self.store.db.execute('INSERT OR IGNORE INTO assets VALUES(?,?)',(identity,self.packed(asset)))
                self.store.db.commit()
            return self.store.asset(identity)
        except self.Problem: raise
        except Exception: raise self.Problem('The media could not be decoded. Your current inputs are kept.')
        finally:
            if temporary.exists(): temporary.unlink()

    def frame(self, identity, body):
        asset=self.store.asset(identity)
        if asset['kind']!='video': raise self.Problem('Select a video first.')
        try: at=float(body.get('time',0))
        except Exception: raise self.Problem('Invalid frame time.')
        if not math.isfinite(at) or at<0 or at>=asset.get('duration',0): raise self.Problem('Choose a time inside the video.')
        ffmpeg=shutil.which('ffmpeg')
        if not ffmpeg: raise self.Problem('Local frame extraction is unavailable.',503)
        process=subprocess.run([ffmpeg,'-v','error','-ss',str(at),'-i',asset['path'],'-frames:v','1','-f','image2pipe','-vcodec','png','pipe:1'],capture_output=True,timeout=20,check=True,creationflags=getattr(subprocess,'CREATE_NO_WINDOW',0))
        return self.store.add_image(process.stdout,f'Frame_{at:.2f}s.png',derived_from=identity,operation='extract-frame',time=at)
