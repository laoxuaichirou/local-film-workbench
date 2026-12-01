"""Local, single-user image-to-video pilot. No paid call without a configured key."""
from __future__ import annotations

import argparse
import base64
import hashlib
import io
import json
import mimetypes
import os
import re
import shutil
import sqlite3
import subprocess
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
import uuid
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

from PIL import Image
from full_domain import DomainStore

ROOT = Path(__file__).resolve().parent
MODEL = 'bytedance/seedance-2.0/image-to-video'
TERMINAL = {'Success', 'Failed', 'Cancelled'}
DEFAULT = {'image_id': None, 'prompt': '', 'duration': 8, 'resolution': '720p', 'audio': True}


class Problem(Exception):
    def __init__(self, message, status=400):
        super().__init__(message)
        self.status = status


def digest(data):
    return hashlib.sha256(data).hexdigest()


def packed(value):
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(',', ':'))


class Store:
    def __init__(self, directory, fixture=False):
        self.root = Path(directory).resolve()
        self.root.mkdir(parents=True, exist_ok=True)
        self.media = self.root/'media'
        self.media.mkdir(exist_ok=True)
        self.fixture = fixture
        self.lock = threading.RLock()
        self.db = sqlite3.connect(self.root/'pilot.sqlite3', check_same_thread=False)
        self.db.row_factory = sqlite3.Row
        self.db.executescript('''
        PRAGMA journal_mode=WAL;
        CREATE TABLE IF NOT EXISTS draft(id TEXT PRIMARY KEY, revision INTEGER, data TEXT);
        CREATE TABLE IF NOT EXISTS assets(id TEXT PRIMARY KEY, data TEXT NOT NULL);
        CREATE TABLE IF NOT EXISTS jobs(id TEXT PRIMARY KEY, idem TEXT UNIQUE, fingerprint TEXT,
          status TEXT, snapshot TEXT, data TEXT, created REAL, updated REAL);
        CREATE TABLE IF NOT EXISTS events(seq INTEGER PRIMARY KEY, job_id TEXT, status TEXT, data TEXT, at REAL);
        ''')
        self.db.execute('INSERT OR IGNORE INTO draft VALUES(?,?,?)', ('current', 0, packed(DEFAULT)))
        self.db.commit()
        # A crashed submit with no remote ID is ambiguous. Never turn it back into a fresh POST.
        with self.lock:
            for row in self.db.execute("SELECT * FROM jobs WHERE status='Processing'").fetchall():
                data = json.loads(row['data'])
                if data.get('submit_started') and not data.get('request_id'):
                    data.update(uncertain=True, message='上次提交的响应未确认。保留任务，先核对，未自动重投。')
                    self.db.execute('UPDATE jobs SET data=? WHERE id=?', (packed(data), row['id']))
                elif not self.fixture and not data.get('submit_started') and not data.get('request_id'):
                    data.update(uncertain=False, message='上次准备过程被中断，尚未发送生成请求。原输入已保留，可显式重试。')
                    self.db.execute("UPDATE jobs SET status='Failed',data=?,updated=? WHERE id=?", (packed(data),time.time(),row['id']))
                    self.db.execute('INSERT INTO events(job_id,status,data,at) VALUES(?,?,?,?)',
                                    (row['id'],'Failed',packed({'reason':'preparation_interrupted_before_submit'}),time.time()))
            self.db.commit()

    def draft(self):
        with self.lock:
            row = self.db.execute("SELECT * FROM draft WHERE id='current'").fetchone()
            return dict(id=row['id'], revision=row['revision'], **json.loads(row['data']))

    def save_draft(self, body):
        with self.lock:
            current = self.draft()
            if body.get('expected_revision') != current['revision']:
                raise Problem('草稿已更新，请保留当前输入并重新同步。', 409)
            data = {key: body.get(key, current[key]) for key in DEFAULT}
            self.validate(data, submit=False)
            revision = current['revision']+1
            self.db.execute('UPDATE draft SET revision=?,data=? WHERE id=?', (revision, packed(data), 'current'))
            self.db.commit()
            return self.draft()

    def validate(self, data, submit=True):
        if not isinstance(data.get('prompt'), str) or len(data['prompt']) > 6000:
            raise Problem('提示词须为不超过 6000 字的文字。')
        if type(data.get('duration')) is not int or not 4 <= data['duration'] <= 15:
            raise Problem('视频时长须为 4–15 秒的整数。')
        if data.get('resolution') not in ['480p', '720p', '1080p', '4k']:
            raise Problem('请选择支持的清晰度。')
        if type(data.get('audio')) is not bool:
            raise Problem('音频开关无效。')
        if data.get('image_id'):
            asset = self.asset(data['image_id'])
            if asset['kind'] != 'image':
                raise Problem('本期只接受一张图片；视频可先提取首帧。')
        elif submit:
            raise Problem('先添加一张参考图。')
        if submit and not data['prompt'].strip():
            raise Problem('请描述希望图片怎样动起来。')

    def asset(self, identity):
        with self.lock:
            row = self.db.execute('SELECT data FROM assets WHERE id=?', (identity,)).fetchone()
            if not row:
                raise Problem('素材不存在。', 404)
            return json.loads(row[0])

    def add_image(self, raw, name='reference.png', **extra):
        if not 0 < len(raw) <= 20*1024*1024:
            raise Problem('请选择 20MB 以内的 PNG、JPEG 或 WebP 图片。')
        try:
            with Image.open(io.BytesIO(raw)) as image:
                if image.format not in ['PNG', 'JPEG', 'WEBP']:
                    raise Problem('本期支持 PNG、JPEG 和 WebP。')
                width, height = image.size
                if width*height > 40_000_000 or min(width, height) < 64:
                    raise Problem('图片尺寸须至少 64 像素，总像素不超过 4000 万。')
                extension = {'PNG':'png','JPEG':'jpg','WEBP':'webp'}[image.format]
                image.verify()
        except Problem:
            raise
        except Exception:
            raise Problem('图片内容损坏或与格式不符，请换一张。')
        raw_sha256 = digest(raw)
        identity = digest((raw_sha256+':'+extra['derived_from']).encode()) if extra.get('derived_from') else raw_sha256
        path = self.media/f'{identity}.{extension}'
        if not path.exists():
            path.write_bytes(raw)
        asset = dict(id=identity, kind='image', name=Path(name).name, path=str(path),
                     sha256=raw_sha256, width=width, height=height, created=time.time(), fixture=self.fixture, **extra)
        with self.lock:
            self.db.execute('INSERT OR IGNORE INTO assets VALUES(?,?)', (identity, packed(asset)))
            self.db.commit()
        return self.asset(identity)

    def list_assets(self):
        with self.lock:
            return [json.loads(r[0]) for r in self.db.execute('SELECT data FROM assets').fetchall()]

    def job(self, identity):
        with self.lock:
            row = self.db.execute('SELECT * FROM jobs WHERE id=?', (identity,)).fetchone()
            if not row:
                raise Problem('任务不存在。', 404)
            return dict(id=row['id'], status=row['status'], snapshot=json.loads(row['snapshot']),
                        created=row['created'], updated=row['updated'], **json.loads(row['data']))

    def jobs(self):
        with self.lock:
            ids = [r[0] for r in self.db.execute('SELECT id FROM jobs ORDER BY created DESC')]
            return [self.job(identity) for identity in ids]

    def submit(self, snapshot, idem, parent=None, scenario='success', ready=False):
        if not isinstance(idem, str) or not re.fullmatch(r'[a-zA-Z0-9_-]{16,100}', idem):
            raise Problem('提交身份无效，请刷新同步。')
        fingerprint = digest(packed(snapshot).encode())
        with self.lock:
            old = self.db.execute('SELECT id,fingerprint FROM jobs WHERE idem=?', (idem,)).fetchone()
            if old:
                if old['fingerprint'] != fingerprint:
                    raise Problem('同一提交身份对应不同输入，已阻止重复提交。', 409)
                return self.job(old['id'])
            self.validate(snapshot)
            if not self.fixture and not ready:
                raise Problem('尚未连接真实生成服务。输入已保留，可先完成连接。', 503)
            duplicate = self.db.execute("SELECT id FROM jobs WHERE fingerprint=? AND status NOT IN ('Success','Failed','Cancelled')", (fingerprint,)).fetchone()
            if duplicate:
                return self.job(duplicate['id'])
            if not self.fixture:
                reserved = [job for job in self.jobs() if job.get('submit_started') or job['status'] not in TERMINAL]
                if len(reserved) >= 1:
                    raise Problem('本试点最多一次真实生成，当前额度已预约或已使用。', 409)
            now = time.time()
            identity = uuid.uuid4().hex
            data = dict(fixture=self.fixture, parent_id=parent, scenario=scenario, phase='local_queue',
                        message='等待前一个任务结束', uncertain=False)
            self.db.execute('INSERT INTO jobs VALUES(?,?,?,?,?,?,?,?)',
                            (identity, idem, fingerprint, 'Queued', packed(snapshot), packed(data), now, now))
            self.db.execute('INSERT INTO events(job_id,status,data,at) VALUES(?,?,?,?)', (identity, 'Queued', '{}', now))
            self.db.commit()
            return self.job(identity)

    def change(self, identity, status=None, **changes):
        with self.lock:
            job = self.job(identity)
            next_status = status or job['status']
            transitions = {
                'Queued': {'Queued','Processing','Generating','Success','Failed','Cancelled'},
                'Processing': {'Processing','Queued','Generating','Success','Failed'},
                'Generating': {'Generating','Success','Failed'},
                'Success': {'Success'}, 'Failed': {'Failed'}, 'Cancelled': {'Cancelled'},
            }
            if next_status not in transitions[job['status']]:
                raise Problem('任务状态已变化，请刷新后继续。', 409)
            row = self.db.execute('SELECT data FROM jobs WHERE id=?', (identity,)).fetchone()
            data = json.loads(row[0]); data.update(changes)
            now = time.time()
            self.db.execute('UPDATE jobs SET status=?,data=?,updated=? WHERE id=?', (next_status, packed(data), now, identity))
            if status and status != job['status']:
                self.db.execute('INSERT INTO events(job_id,status,data,at) VALUES(?,?,?,?)', (identity, status, packed(changes), now))
            self.db.commit()
            return self.job(identity)


class Provider:
    api = 'https://api.higgsfield.ai'

    def __init__(self, key='', *, allow_live=False):
        self.key = key
        self.allow_live = bool(allow_live)

    @property
    def ready(self):
        return self.allow_live and bool(self.key)

    def call(self, method, path, body=None):
        if not self.ready:
            raise Problem('Live generation is off in this design workspace. No provider request was sent.', 403)
        request = urllib.request.Request(self.api+path, data=None if body is None else packed(body).encode(),
                                         method=method, headers={'Authorization':'Key '+self.key, 'Content-Type':'application/json'})
        with urllib.request.urlopen(request, timeout=30) as response:
            return json.load(response)

    def upload(self, asset):
        content_type = mimetypes.guess_type(asset['path'])[0]
        signed = self.call('POST', '/files/generate-upload-url', {'content_type':content_type})
        if urllib.parse.urlsplit(signed['upload_url']).scheme != 'https':
            raise Problem('服务返回了无效的上传地址。', 502)
        request = urllib.request.Request(signed['upload_url'], data=Path(asset['path']).read_bytes(),
                                         method='PUT', headers=signed.get('upload_headers', {}))
        # API authorization never travels to the signed storage endpoint.
        with urllib.request.urlopen(request, timeout=60) as response:
            if not 200 <= response.status < 300:
                raise Problem('参考图上传未完成。', 502)
        return signed['public_url']


class Worker:
    def __init__(self, store, provider):
        self.store, self.provider = store, provider
        self.stop = threading.Event()
        self.thread = threading.Thread(target=self.run, daemon=True)

    def run(self):
        while not self.stop.wait(.25):
            try:
                jobs = list(reversed(self.store.jobs()))
                active = next((j for j in jobs if j['status'] not in TERMINAL and j.get('phase') != 'local_queue'), None)
                if active:
                    if not active.get('uncertain'):
                        self.poll(active)
                    continue
                queued = next((j for j in jobs if j['status']=='Queued' and time.time()-j['created']>1), None)
                if queued:
                    self.start(queued)
            except Exception:
                # A worker error must never create a second POST. Each job carries its own recovery record.
                self.stop.wait(1)

    def start(self, job):
        with self.store.lock:
            current = self.store.job(job['id'])
            if current['status'] != 'Queued' or current.get('phase') != 'local_queue':
                return
            self.store.change(job['id'], 'Processing', phase='preparing', message='准备参考图与不可变参数')
        if self.store.fixture:
            self.store.change(job['id'], fixture_started=time.time())
            return
        if not self.provider.ready:
            self.store.change(job['id'], 'Failed', message='生成连接不可用，原输入已保留。')
            return
        try:
            image_url = self.provider.upload(self.store.asset(job['snapshot']['image_id']))
        except Exception:
            self.store.change(job['id'], 'Failed', message='参考图上传失败，尚未提交生成。原输入已保留。')
            return
        snapshot = job['snapshot']
        body = dict(image_url=image_url, prompt=snapshot['prompt'], duration=snapshot['duration'],
                    resolution=snapshot['resolution'], generate_audio=snapshot['audio'])
        self.store.change(job['id'], submit_started=time.time(), credential_fingerprint=digest(self.provider.key.encode()),
                          message='已发送生成请求，等待确认')
        try:
            response = self.provider.call('POST', '/'+MODEL, body)
        except urllib.error.HTTPError as error:
            if 400 <= error.code < 500:
                self.store.change(job['id'], 'Failed', message=f'生成服务拒绝了请求（HTTP {error.code}）。未自动重试。')
            else:
                self.store.change(job['id'], uncertain=True, message='提交响应未确认。请先核对服务端任务，未自动重投。')
            return
        except Exception:
            self.store.change(job['id'], uncertain=True, message='提交响应未确认。请先核对服务端任务，未自动重投。')
            return
        identity = response.get('request_id')
        if not identity:
            self.store.change(job['id'], uncertain=True, message='服务未返回任务 ID，未自动重投。')
            return
        self.store.change(job['id'], 'Queued', request_id=identity, phase='provider_queue', message='服务端排队中')

    def poll(self, job):
        if self.store.fixture:
            elapsed = time.time()-job.get('fixture_started', time.time())
            if job['status']=='Processing' and elapsed>=1:
                self.store.change(job['id'], 'Generating', phase='generating', message='流程测试：制作合成测试片，非 AI 生成')
            elif job['status']=='Generating' and elapsed>=2:
                if job.get('scenario')=='failure':
                    self.store.change(job['id'], 'Failed', message='流程测试：受控失败，原输入已保留。')
                else:
                    try:
                        self.make_fixture(job)
                    except Exception:
                        self.store.change(job['id'], 'Failed', message='合成测试片未能创建，请检查本机 ffmpeg。')
            return
        if not self.provider.ready or not job.get('request_id'):
            return
        if job.get('credential_fingerprint') != digest(self.provider.key.encode()):
            return
        if time.time()-job.get('last_poll',0) < 3:
            return
        self.store.change(job['id'], last_poll=time.time())
        path = '/requests/'+urllib.parse.quote(job['request_id'],safe='')+'/status'
        try:
            result = self.provider.call('GET', path)
        except Exception:
            self.store.change(job['id'], connection_stale=True, message='连接暂时中断，保留任务并继续查询；未重新提交。')
            return
        status = result.get('status')
        if status=='queued':
            if job['status'] in ['Queued','Processing']:
                self.store.change(job['id'], 'Queued', connection_stale=False, message='服务端排队中')
        elif status=='in_progress':
            self.store.change(job['id'], 'Generating', connection_stale=False, phase='generating', message='正在生成，当前阶段不可取消')
        elif status in ['failed','nsfw']:
            self.store.change(job['id'], 'Failed', message='生成服务返回失败。原输入与任务 ID 已保留。')
        elif status in ['canceled','cancelled']:
            if job['status']=='Queued':
                self.store.change(job['id'], 'Cancelled', message='服务已确认取消')
        elif status=='completed':
            try:
                self.download(job, result['video']['url'])
            except Exception:
                self.store.change(job['id'], result_pending=True, message='生成已完成，文件取回未完成。继续取回文件，未重新生成。')

    def record_video(self, job, path):
        probe = shutil.which('ffprobe')
        if not probe:
            raise Problem('缺少 ffprobe，不能确认视频可播放。', 503)
        info = json.loads(subprocess.check_output([probe,'-v','error','-select_streams','v:0','-show_entries',
                           'stream=width,height:format=duration','-of','json',str(path)], timeout=20))
        if not info.get('streams') or float(info['format'].get('duration',0)) <= 0:
            raise Problem('取回的文件没有可用视频轨。', 502)
        stream = info['streams'][0]
        raw = path.read_bytes()
        raw_sha256 = digest(raw)
        identity = digest((job['id']+':'+raw_sha256).encode())
        asset = dict(id=identity, kind='video', path=str(path), sha256=raw_sha256, name=path.name,
                     width=stream['width'], height=stream['height'], duration=float(info['format']['duration']),
                     job_id=job['id'], image_id=job['snapshot']['image_id'], fixture=self.store.fixture, created=time.time())
        with self.store.lock:
            self.store.db.execute('INSERT OR IGNORE INTO assets VALUES(?,?)', (identity, packed(asset)))
            self.store.db.commit()
            self.store.change(job['id'], 'Success', result_id=identity, result_pending=False,
                              message='合成测试片已保存，非 AI 生成' if self.store.fixture else '真实视频已取回并保存')

    def make_fixture(self, job):
        ffmpeg = shutil.which('ffmpeg')
        if not ffmpeg:
            raise Problem('缺少 ffmpeg。', 503)
        source = self.store.asset(job['snapshot']['image_id'])
        path = self.store.media/f'test_{job["id"]}.mp4'
        subprocess.run([ffmpeg,'-v','error','-y','-loop','1','-i',source['path'],'-vf',
                        'scale=480:640:force_original_aspect_ratio=decrease,pad=480:640:(ow-iw)/2:(oh-ih)/2',
                        '-t','2','-r','24','-c:v','libx264','-pix_fmt','yuv420p','-movflags','+faststart',str(path)],
                       check=True,timeout=30,creationflags=getattr(subprocess,'CREATE_NO_WINDOW',0))
        self.record_video(job, path)

    def download(self, job, url):
        if urllib.parse.urlsplit(url).scheme != 'https':
            raise Problem('生成服务返回无效媒体地址。', 502)
        path = self.store.media/f'{job["id"]}.mp4'
        part = path.with_suffix('.part')
        with urllib.request.urlopen(url, timeout=60) as response, part.open('wb') as output:
            total = 0
            while chunk := response.read(1024*1024):
                total += len(chunk)
                if total > 512*1024*1024:
                    raise Problem('视频超出本试点文件上限。', 502)
                output.write(chunk)
        os.replace(part, path)
        self.record_video(job, path)

    def cancel(self, identity):
        with self.store.lock:
            job = self.store.job(identity)
            if job['status'] != 'Queued':
                raise Problem('任务已开始，只能取消排队中的任务。', 409)
            if job.get('phase')=='local_queue':
                return self.store.change(identity, 'Cancelled', message='已从本地队列取消，未提交生成')
        if not job.get('request_id') or not self.provider.ready:
            raise Problem('需恢复原生成连接后核对远端状态。', 409)
        if job.get('credential_fingerprint') != digest(self.provider.key.encode()):
            raise Problem('请恢复发起这个任务的原生成连接，再查询或取消。', 409)
        path = '/requests/'+urllib.parse.quote(job['request_id'],safe='')
        result = self.provider.call('GET',path+'/status')
        if result.get('status') != 'queued':
            if result.get('status')=='in_progress':
                self.store.change(identity, 'Generating', phase='generating', message='任务已开始，无法取消')
            raise Problem('任务已离开队列，未取消。', 409)
        try:
            self.provider.call('POST',path+'/cancel',{})
        except Exception:
            raise Problem('取消尚未得到服务确认，保留任务并继续查询。', 409)
        # Do not equate an accepted cancel request with a confirmed terminal state.
        confirmed = self.provider.call('GET',path+'/status')
        if confirmed.get('status') not in ['canceled','cancelled']:
            raise Problem('取消请求已送达，等待服务确认。', 409)
        return self.store.change(identity,'Cancelled',message='服务已确认取消')


class Handler(BaseHTTPRequestHandler):
    def log_message(self, *_):
        pass  # Do not log prompts, credentials, signed URLs, or account data.

    def json(self, value, code=200):
        data = packed(value).encode()
        self.send_response(code)
        self.send_header('Content-Type','application/json; charset=utf-8')
        self.send_header('Content-Length',str(len(data)))
        self.send_header('Cache-Control','no-store')
        self.end_headers(); self.wfile.write(data)

    def do_GET(self):
        try:
            path = urllib.parse.urlsplit(self.path).path
            if path=='/api/state':
                return self.json(dict(draft=self.server.store.draft(),jobs=self.server.store.jobs(),
                                      assets=self.server.store.list_assets(),fixture=self.server.store.fixture,
                                      provider_ready=self.server.provider.ready,model=MODEL,
                                      project_id='higgsfield-interaction-pilot',
                                      live_generation_allowed=self.server.provider.allow_live))
            if path=='/api/capabilities':
                catalog=json.loads((ROOT/'web/tool_catalog.json').read_text(encoding='utf-8'))
                return self.json(dict(project_id='higgsfield-interaction-pilot',live_generation=False,
                    tools=[dict(id=t['id'],domain=t['domain'],reference_status=t.get('evidence_status','unknown'),
                                local_actions=['save_draft','restore_draft','export_setup','upload_media','preview_media'],
                                ai_output=False,inputs=t.get('inputs',[]),fields=t.get('fields',[])) for t in catalog['tools']]))
            if match:=re.fullmatch(r'/api/workspaces/([a-z0-9_-]+)',path):
                return self.json(self.server.domains.read(match[1]))
            if path.startswith('/media/'):
                asset = self.server.store.asset(path.split('/')[-1])
                return self.file(Path(asset['path']), asset['name'])
            if path in {'/study','/study/'}:
                return self.file(ROOT/'output/full_domain/design_reader/index.html')
            if match:=re.fullmatch(r'/study/evidence/([a-f0-9]{24})\.png',path):
                index=json.loads((ROOT/'output/full_domain/design_reader/bindings.json').read_text(encoding='utf-8'))
                entry=index.get(match[1])
                if not entry:raise Problem('未登记的对照截图。',404)
                source=Path(entry['path']).resolve()
                allowed=(ROOT / 'excluded-reference-fixtures').resolve()
                if not source.is_relative_to(allowed) or source.suffix.lower()!='.png':raise Problem('截图不在本项目对照目录。',404)
                if not source.is_file():raise Problem('对照截图暂不可用。',404)
                with source.open('rb') as probe:actual=hashlib.file_digest(probe,'sha256').hexdigest()
                if actual!=entry['sha256']:
                    raise Problem('对照截图已变化，需刷新研究库索引。',409)
                return self.file(source)
            static = {'/':'index.html','/app.js':'app.js','/style.css':'style.css','/layout.css':'layout.css',
                      '/fonts/inter_variable.ttf':'fonts/inter_variable.ttf',
                      '/fonts/space_grotesk_variable.ttf':'fonts/space_grotesk_variable.ttf',
                      '/sample.png':'sample.png',
                      '/result_details.js':'result_details.js','/result_details.css':'result_details.css',
                      '/history_tools.js':'history_tools.js','/history_tools.css':'history_tools.css',
                      '/workspace_continuation.css':'workspace_continuation.css',
                      '/full_domain.js':'full_domain.js','/full_domain.css':'full_domain.css',
                      '/camera_controls.js':'camera_controls.js','/camera_controls.css':'camera_controls.css',
                      '/color_grading.js':'color_grading.js','/color_grading.css':'color_grading.css',
                      '/cinema_studio.js':'cinema_studio.js','/cinema_studio.css':'cinema_studio.css',
                      '/preset_library.js':'preset_library.js','/preset_library.css':'preset_library.css',
                      '/video_workbenches.js':'video_workbenches.js','/video_workbenches.css':'video_workbenches.css',
                      '/tool_catalog.json':'tool_catalog.json',
                      '/preset_library_catalog.json':'preset_library_catalog.json',
                      '/favicon.svg':'favicon.svg','/favicon.ico':'favicon.svg'}
            if path in static:
                return self.file(ROOT/'web'/static[path])
            raise Problem('找不到这个位置。',404)
        except Problem as error:
            self.json({'error':str(error)},error.status)
        except (BrokenPipeError,ConnectionResetError):
            pass
        except Exception:
            self.json({'error':'读取未完成，请重试。已有输入与任务仍保留。'},500)

    def file(self, path, name=None):
        if not path.is_file():
            raise Problem('文件暂时不可用。',404)
        total = path.stat().st_size
        start,end = 0,total-1
        match = re.fullmatch(r'bytes=(\d+)-(\d*)',self.headers.get('Range',''))
        if match:
            start = int(match[1]); end = min(int(match[2]) if match[2] else end,end)
            if start>end:
                self.send_response(416);self.send_header('Content-Range',f'bytes */{total}');self.end_headers();return
        self.send_response(206 if match else 200)
        content_type=mimetypes.guess_type(str(path))[0] or 'application/octet-stream'
        if path.suffix.lower() in {'.html','.js','.css','.json','.svg','.txt'}:content_type+='; charset=utf-8'
        self.send_header('Content-Type',content_type)
        self.send_header('Accept-Ranges','bytes')
        self.send_header('Content-Length',str(end-start+1))
        if name is None and path.suffix in {'.html','.js','.css'}:
            self.send_header('Cache-Control','no-store')
        if match:self.send_header('Content-Range',f'bytes {start}-{end}/{total}')
        if name and 'download=1' in self.path:
            self.send_header('Content-Disposition',"attachment; filename*=UTF-8''"+urllib.parse.quote(name))
        self.end_headers()
        with path.open('rb') as source:
            source.seek(start);remaining=end-start+1
            while remaining:
                chunk=source.read(min(1024*1024,remaining))
                if not chunk:break
                self.wfile.write(chunk);remaining-=len(chunk)

    def do_POST(self):
        try:
            origin = self.headers.get('Origin')
            expected = f'http://127.0.0.1:{self.server.server_port}'
            if origin and origin != expected:
                raise Problem('请求来源不匹配。',403)
            length = int(self.headers.get('Content-Length','0'))
            if not 0 < length <= 140*1024*1024:
                raise Problem('请求大小无效。',413)
            body = json.loads(self.rfile.read(length))
            path = urllib.parse.urlsplit(self.path).path
            store,worker = self.server.store,self.server.worker
            if match:=re.fullmatch(r'/api/workspaces/([a-z0-9_-]+)',path):
                return self.json(self.server.domains.save(match[1],body))
            if path=='/api/media-upload':
                return self.json(self.server.domains.upload(body))
            if match:=re.fullmatch(r'/api/assets/([a-f0-9]+)/frame',path):
                return self.json(self.server.domains.frame(match[1],body))
            if path=='/api/draft':
                return self.json(store.save_draft(body))
            if path=='/api/upload':
                try:raw=base64.b64decode(body['data'],validate=True)
                except Exception:raise Problem('图片传输不完整，请重选。')
                return self.json(store.add_image(raw,body.get('name','reference.png')))
            if path=='/api/example':
                return self.json(store.add_image((ROOT/'examples'/'night_portrait.png').read_bytes(),'夜景人像样例.png',source='已有本机生成图'))
            if path=='/api/connect':
                if not self.server.provider.allow_live:
                    raise Problem('This design workspace does not accept live credentials. Use the local workflow preview without credits.',403)
                key=body.get('key','').strip()
                if len(key)<10 or '\n' in key or '\r' in key:
                    raise Problem('请原样粘贴完整 API Key。')
                self.server.provider.key=key
                return self.json({'saved':True,'verified':False,'note':'仅本进程保存；保存不代表已验证或已生成。'})
            if path=='/api/jobs':
                if not store.fixture and not self.server.provider.allow_live:
                    raise Problem('Live generation is off for this design study. Your reference and prompt are kept.',403)
                snapshot={k:body.get(k) for k in DEFAULT}
                return self.json(store.submit(snapshot,body.get('idempotency_key'),
                    scenario=body.get('scenario','success') if store.fixture else 'success',ready=self.server.provider.ready))
            if match:=re.fullmatch(r'/api/jobs/([a-f0-9]+)/cancel',path):
                return self.json(worker.cancel(match[1]))
            if match:=re.fullmatch(r'/api/jobs/([a-f0-9]+)/retry',path):
                parent=store.job(match[1])
                if parent['status']!='Failed' or parent.get('uncertain'):
                    raise Problem('只有明确失败的任务可以重试。',409)
                return self.json(store.submit(parent['snapshot'],body.get('idempotency_key'),parent=parent['id'],
                    scenario='success',ready=self.server.provider.ready))
            if match:=re.fullmatch(r'/api/assets/([a-f0-9]+)/first-frame',path):
                asset=store.asset(match[1])
                if asset['kind']!='video':raise Problem('请选择一段已保存的视频。')
                ffmpeg=shutil.which('ffmpeg')
                if not ffmpeg:raise Problem('本机未找到 ffmpeg。',503)
                frame=store.media/(asset['id']+'_first.png')
                subprocess.run([ffmpeg,'-v','error','-y','-i',asset['path'],'-frames:v','1',str(frame)],
                               timeout=20,check=True,creationflags=getattr(subprocess,'CREATE_NO_WINDOW',0))
                return self.json(store.add_image(frame.read_bytes(),'视频首帧.png',derived_from=asset['id']))
            raise Problem('找不到这个操作。',404)
        except Problem as error:
            self.json({'error':str(error)},error.status)
        except (BrokenPipeError,ConnectionResetError):
            pass
        except Exception:
            self.json({'error':'本次操作未完成。已有草稿与任务已保留，请重试该操作。'},500)


def main():
    parser=argparse.ArgumentParser()
    parser.add_argument('--port',type=int,default=19442)
    parser.add_argument('--data',type=Path,default=ROOT/'runtime'/'production')
    parser.add_argument('--qa-fixtures',action='store_true')
    args=parser.parse_args()
    if args.qa_fixtures and args.data.resolve()==(ROOT/'runtime'/'production').resolve():
        parser.error('流程测试必须使用独立 --data 目录，禁止混入正式数据。')
    store=Store(args.data,args.qa_fixtures)
    # This design-only run has no paid budget. Do not inherit credentials from another tool.
    provider=Provider()
    worker=Worker(store,provider)
    # Windows SO_REUSEADDR can steal a live preview port from another owner.
    # Refuse an occupied port; task-specific QA servers must remain isolated.
    class PreviewServer(ThreadingHTTPServer):
        allow_reuse_address=False
        def server_bind(self):
            import socket
            if hasattr(socket,'SO_EXCLUSIVEADDRUSE'):
                self.socket.setsockopt(socket.SOL_SOCKET,socket.SO_EXCLUSIVEADDRUSE,1)
            super().server_bind()
    server=PreviewServer(('127.0.0.1',args.port),Handler)
    server.store,server.provider,server.worker=store,provider,worker
    server.domains=DomainStore(store,Problem,packed,digest)
    worker.thread.start()
    print(packed({'url':f'http://127.0.0.1:{args.port}','data':str(store.root),'fixture':store.fixture,
                  'provider_ready':provider.ready}),flush=True)
    try:server.serve_forever()
    except KeyboardInterrupt:pass
    finally:
        worker.stop.set();worker.thread.join(timeout=5);server.server_close();store.db.close()


if __name__=='__main__':main()
