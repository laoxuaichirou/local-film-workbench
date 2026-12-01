"""Independent local deployment of the Higgsfield interaction study."""

import argparse
import io
import json
import math
import os
import re
import secrets
import sys
import time
import urllib.error
from pathlib import Path
from types import SimpleNamespace
from urllib.parse import urlsplit


HERE = Path(__file__).resolve().parent
SOURCE = HERE.parent
sys.path.insert(0, str(SOURCE))

import app
import rebuild_server as original
from PIL import Image
from rebuild.data import ManagedStore, VersionedDomains
from rebuild.generation import GenerationJobs, ReservationRevoked, TERMINAL, sha
from rebuild.transports import RemoteRejected

from connectors import ENGINES
from experience_source import MEDIA, cinema_source, workspace_source
from studio_inventory import inventory
from profiles import Catalog, EnginePool, Settings, read_json, write_json
from video_tools import render as render_local_video


VERSION = '0.3.7'
WORKBENCH_MEDIA = {
    'reframe-rain-wide.mp4', 'reframe-rain-vertical.mp4', 'reframe-rain-wide.jpg',
    'reframe-rain-vertical.jpg', 'reframe-rain-track.json',
    'create-coffee.png', 'create-coffee.mp4', 'create-coffee.jpg',
    'edit-conductor-input.mp4', 'edit-conductor-input.jpg', 'edit-conductor-output.mp4', 'edit-conductor-output.jpg',
    'extend-door-input.mp4', 'extend-door-input.jpg', 'extend-door-output.mp4', 'extend-door-output.jpg',
    'upscale-door-input.jpg', 'upscale-door-output.mp4', 'upscale-door-output.jpg',
    'fps-baton-input.mp4', 'fps-baton-input.jpg', 'fps-baton-output.mp4', 'fps-baton-output.jpg',
    'depth-hall-input.mp4', 'depth-hall-input.jpg', 'depth-hall-output.mp4', 'depth-hall-output.jpg',
    'motion-gallery-input.mp4', 'motion-gallery-input.jpg', 'motion-gallery-reference.jpg',
    'motion-gallery-output.mp4', 'motion-gallery-output.jpg',
    'matte-gallery-output.webm', 'matte-gallery-poster.png',
}
RETIRED_REFRAME = {'reframe-wide.mp4','reframe-tall.mp4','reframe-wide.jpg','reframe-tall.jpg'}


def problem(message, status=422):
    return app.Problem(message, status)


def output_name(identity, kind, raw):
    if kind == 'image':
        with Image.open(io.BytesIO(raw)) as image:
            extension = {'PNG': 'png', 'JPEG': 'jpg', 'WEBP': 'webp'}.get(image.format)
    elif kind == 'video':
        extension = 'mp4' if raw[4:8] == b'ftyp' else 'webm' if raw.startswith(b'\x1aE\xdf\xa3') else None
    else:
        extension = 'wav' if raw[:4] == b'RIFF' and raw[8:12] == b'WAVE' else None
    if not extension:
        raise ValueError('The result did not match the configured image, MP4, WebM or WAV output')
    return identity + '.' + extension


class WorkbenchStore(ManagedStore):
    def list_assets(self, trash=False):
        with self.lock:
            assets = super().list_assets(trash)
            jobs = {}
            for row in self.db.execute('SELECT asset_id,job_id FROM asset_jobs ORDER BY rowid'):
                jobs[row['asset_id']] = row['job_id']
        for asset in assets:
            if asset['id'] in jobs:
                asset['source_job_id'] = jobs[asset['id']]
        return assets


class WorkbenchJobs(GenerationJobs):
    def __init__(self, identity, store, domains, pool, catalog):
        self.spool = store.root / 'pending-media' if hasattr(store, 'root') else pool.root / 'pending-media' / identity
        self.spool.mkdir(parents=True, exist_ok=True)
        super().__init__(identity, store, domains, pool, catalog)

    def create(self, body, kind='generation'):
        with self.pool.settings.lock:
            return super().create(body, kind)

    def _snapshot(self, body, kind):
        identifier = body.get('capability_id')
        if kind != 'generation' or not isinstance(identifier, str) or not identifier.startswith('workbench-'):
            return super()._snapshot(body, kind)
        basic = dict(body)
        refs = basic.pop('references', {})
        snapshot = super()._snapshot(basic, kind)
        cap = self.recipes.get(identifier)
        slots = cap['profile']['slots']
        if not isinstance(refs, dict) or set(refs) - set(slots):
            raise problem('参考素材与模型的输入槽不匹配。')
        for role, required in slots.items():
            if required and not refs.get(role):
                raise problem('请选择所需参考素材。')
            if refs.get(role):
                asset = self.store.active_asset(refs[role])
                expected = 'image' if role == 'mask' else role.rstrip('0123456789')
                if asset['kind'] != expected:
                    raise problem('参考素材类型与输入槽不匹配。')
                snapshot['references'][role] = {key: asset[key] for key in ('id', 'sha256', 'name', 'width', 'height') if key in asset}
        if 'mask' in snapshot['references'] and 'image' in snapshot['references']:
            mask, source = (snapshot['references'][role] for role in ('mask', 'image'))
            if any(mask.get(axis) != source.get(axis) for axis in ('width', 'height')):
                raise problem('蒙版和原图必须使用相同尺寸。')
        minimum = cap['profile'].get('min_refs', 0)
        if len(snapshot['references']) < minimum:
            raise problem(f'当前模式至少需要 {minimum} 项参考素材。')
        self.recipes.archive(cap)
        return snapshot

    def job_recipe(self, job):
        if job['snapshot'].get('capability_id', '').startswith('workbench-'):
            return self.recipes.original(job['snapshot'])
        return super().job_recipe(job)

    def _adapter(self, job, cap):
        allocation = job['_private']['allocation']
        self.pool.allow_reconciliation(cap, allocation)
        profile = cap['profile']
        key = self.pool.settings.key(allocation['key_id']) if profile['engine'] != 'comfy' else ''
        return ENGINES[profile['engine']](profile, key, allocation['endpoint'])

    def _prepare_new(self, job, cap):
        identity, snapshot = job['id'], job['snapshot']
        allocation = job['_private']['allocation']
        self.pool.authorize(identity, self.user_id)
        if self.pool.allocation(cap)['grant_fingerprint'] != allocation['grant_fingerprint']:
            raise problem('生成连接已变化，请使用新设置重新确认。', 409)
        if cap['profile']['engine'] == 'cpu':
            return self._run_local(job, cap)
        adapter = self._adapter(job, cap)
        files = {}
        self.change(identity, 'Preparing', message='正在准备本次明确选择的素材。')
        for role, reference in snapshot['references'].items():
            asset = self.store.active_asset(reference['id'])
            path = Path(asset['path'])
            raw = path.read_bytes()
            if sha(raw) != reference['sha256']:
                raise problem('参考文件已变化，生成尚未提交。', 409)
            files[role] = (role + '_' + reference['sha256'][:20] + path.suffix, raw)
        payload = adapter.prepare(snapshot, files, identity)
        if self.pool.allocation(cap)['grant_fingerprint'] != allocation['grant_fingerprint']:
            raise problem('生成连接已变化，生成尚未提交。', 409)
        self.pool.authorize(identity, self.user_id, activate=True)
        planned = adapter.planned_id(identity) if hasattr(adapter, 'planned_id') else None
        self.change(identity, 'Submitting', remote_id=planned, submit_started=True, remote_submissions=1, message='向选定引擎提交生成。')
        remote, raw = adapter.submit(payload, identity)
        if raw is not None:
            self._persist_output(identity, raw)
        self.change(identity, 'Running', remote_id=remote, new_inference=True, message='引擎已接收任务。')
        if raw is not None:
            self._finish(job, cap, raw, None)

    def _persist_output(self, identity, raw):
        temporary = self.spool / (identity + '.part')
        with temporary.open('wb') as stream:
            stream.write(raw)
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(temporary, self.spool / identity)

    def _run_local(self, job, cap):
        identity, snapshot = job['id'], job['snapshot']
        reference = snapshot['references']['video']
        source = Path(self.store.active_asset(reference['id'])['path'])
        if sha(source.read_bytes()) != reference['sha256']:
            raise problem('原视频已变化，请重新选择文件。', 409)
        self.pool.authorize(identity, self.user_id, activate=True)
        self.change(identity, 'Running', message='正在本机处理视频。', submit_started=True, consumeCoins=0,
                    new_inference=cap['profile']['operation'] == 'video-remove-background')
        output = render_local_video(cap['profile'], source, snapshot['parameters'], self.spool)
        self._persist_output(identity, output)
        return self._finish(job, cap, output, 0)

    def _finish(self, job, cap, raw, cost):
        self.change(job['id'], 'Collecting', message='保存结果并校验文件。')
        name = output_name(job['id'], cap['output_kind'], raw)
        try:
            cost = float(cost) if cost is not None else None
        except (ValueError, TypeError):
            cost = None
        if cost is not None and (not math.isfinite(cost) or cost < 0):
            cost = None
        result = self._save_output(job, cap, raw, name, cost)
        profile = cap['profile']
        if profile['engine'] == 'cpu':
            result = self.change(job['id'], new_inference=profile['operation'] == 'video-remove-background',
                                 confirmed_remote_terminal=False)
        (self.spool / job['id']).unlink(missing_ok=True)
        return result

    def reconcile(self, job):
        cap = self.job_recipe(job)
        if 'profile' not in cap:
            return super().reconcile(job)
        identity = job['id']
        saved = self.spool / identity
        if saved.is_file():
            return self._finish(job, cap, saved.read_bytes(), 0 if cap['profile']['engine'] == 'cpu' else None)
        if cap['profile']['engine'] == 'cpu':
            self.pool.mark(identity, 'Failed', 0)
            return self.change(identity, 'Failed', message='先前的本机处理已中断。原片仍在，可重新开始。')
        if not job['remote_id']:
            return super().reconcile(job)
        state, raw, cost = self._adapter(job, cap).poll(job['remote_id'])
        if state == 'Success' and raw is not None:
            return self._finish(job, cap, raw, cost)
        if state in ('Failed', 'Cancelled'):
            self.pool.mark(identity, state)
            return self.change(identity, state, confirmed_remote_terminal=True, message='引擎已返回结束状态。')
        if state in ('Unknown', 'Success'):
            self.pool.mark(identity, 'Unknown')
            return self.change(identity, 'Unknown', next_check=time.time() + 12, message='暂未取得结果，保留原任务编号继续查询。')
        return self.change(identity, state, next_check=time.time() + 5, message='等待实际引擎完成。')

    def tick(self):
        pending = [job for job in reversed(self.list()) if job['status'] not in TERMINAL]
        if not pending:
            return
        if any(job['snapshot']['kind'] == 'video_edit' for job in pending):
            return super().tick()
        chosen = next((job for job in pending if job.get('next_check', 0) <= time.time()
                       and (not job.get('submit_started') or job.get('remote_id') or
                            (self.spool / job['id']).is_file() or job['status'] != 'Unknown')), None)
        if chosen is None:
            return
        if not chosen['snapshot'].get('capability_id', '').startswith('workbench-'):
            return super().tick()
        if not self.active_lock.acquire(blocking=False):
            return
        try:
            job = self.get(chosen['id'], private=True)
            if job['status'] in TERMINAL:
                return
            if job['submit_started']:
                self.reconcile(job)
            else:
                self._prepare_new(job, self.job_recipe(job))
        except Exception as error:
            self._record_failure(chosen['id'], error)
        finally:
            self.active_lock.release()

    def _record_failure(self, identity, error):
        job = self.get(identity, private=True)
        if job['status'] in TERMINAL:
            return
        if isinstance(error, ReservationRevoked):
            return
        if job['snapshot'].get('capability_id', '').startswith('workbench-cpu-video-'):
            attempts = job.get('collection_retries', 0)
            if (self.spool / identity).is_file() and attempts < 2:
                self.change(identity, 'Collecting', remote_id=identity, next_check=time.time() + 5,
                            collection_retries=attempts + 1, message='本机结果已取得，等待重新入库。')
                return
            self.pool.mark(identity, 'Failed', 0)
            self.change(identity, 'Failed', consumeCoins=0,
                        message=str(error) if isinstance(error, app.Problem) else '本机视频处理失败，原片仍在。')
            return
        definitive = isinstance(error, RemoteRejected) and job['status'] == 'Submitting'
        if job['submit_started'] and not definitive:
            self.pool.mark(identity, 'Unknown')
            self.change(identity, 'Unknown', next_check=time.time() + 12,
                        message='提交回执或成稿暂未核对。已保留原编号，系统不会重复提交。')
            return
        self.pool.mark(identity, 'Failed' if definitive else 'AbortedBeforeSubmit')
        message = ('生成服务拒绝了请求。' if definitive else '素材或连接准备失败，生成尚未提交。')
        if isinstance(error, app.Problem):
            message = str(error)
        if isinstance(error, RemoteRejected) and re.fullmatch(r'HTTP \d{3}', str(error)):
            message += ' ' + str(error)
        self.change(identity, 'Failed', message=message, submission_rejected=definitive)

    def cancel(self, identity):
        job = self.get(identity, private=True)
        if not job['snapshot'].get('capability_id', '').startswith('workbench-') or not job['submit_started']:
            return super().cancel(identity)
        if not self.active_lock.acquire(blocking=False):
            raise problem('正在核对执行状态，请稍后。', 409)
        try:
            job = self.get(identity, private=True)
            if job['status'] in TERMINAL:
                return self.get(identity)
            if not job['remote_id'] or not self._adapter(job, self.job_recipe(job)).cancel(job['remote_id']):
                raise problem('引擎当前无法确认取消，原任务仍会保留。', 409)
            self.pool.mark(identity, 'Cancelled')
            return self.change(identity, 'Cancelled', confirmed_remote_terminal=True, message='引擎已确认取消。')
        except RemoteRejected:
            raise problem('引擎暂未接受取消。', 409) from None
        finally:
            self.active_lock.release()


class WorkbenchServer(original.RebuildServer):
    def __init__(self, data, port):
        self.workbench_pool = None
        super().__init__(data, port)
        self.configure_workbench()
        self.for_user(self.local_session['user']['id'])

    def configure_workbench(self):
        if self.workbench_pool is None:
            self.settings = Settings(self.data)
            self.catalog = Catalog(self.settings, read_json(HERE / 'presets.json', []))
            path = self.data / 'local-profile.json'
            profile = read_json(path, None)
            if profile is None:
                with self.accounts.lock:
                    old_owner = self.accounts.db.execute("SELECT id FROM users WHERE role = 'owner' ORDER BY created LIMIT 1").fetchone()
                profile = {'id': old_owner['id'] if old_owner else secrets.token_hex(16)}
                write_json(path, profile)
            user = {'id': profile['id'], 'display_name': '本机工作区', 'role': 'owner'}
            self.local_session = {'user': user, 'csrf': secrets.token_urlsafe(32)}
            self.workbench_pool = EnginePool(self.data / 'engines', self.settings)

    def finish_request(self, request, address):
        WorkbenchHandler(request, address, self)

    def for_user(self, identity):
        if not re.fullmatch(r'[a-f0-9]{32}', identity):
            raise problem('账号标识无效。', 403)
        with self.users_lock:
            self.configure_workbench()
            if identity not in self.users:
                root = self.data / 'users' / identity
                store = WorkbenchStore(root)
                domains = VersionedDomains(store, app.Problem, app.packed, app.digest)
                jobs = WorkbenchJobs(identity, store, domains, self.workbench_pool, self.catalog)
                record = SimpleNamespace(store=store, domains=domains, jobs=jobs, legacy_worker=app.Worker(store, app.Provider()))
                self.users[identity] = record
                if self.start_workers and identity == self.local_session['user']['id']:
                    jobs.start()
            return self.users[identity]

    def server_close(self):
        super().server_close()
        if self.workbench_pool and not any(data.jobs.thread.is_alive() for data in self.users.values()):
            self.workbench_pool.db.close()


def replace_once(text, old, new):
    if text.count(old) != 1:
        raise RuntimeError('The installed workbench source differs from the supported baseline')
    return text.replace(old, new, 1)


def client_source():
    text = (SOURCE / 'rebuild/client.js').read_text('utf-8')
    account_ui = text.index('function showAuth(')
    text = text[:account_ui] + text[text.index('function createSiteLibrary(', account_ui):]
    start = text.index('async function start() {')
    storage = text.index('  storage = accountStorage(session.user.id)', start)
    text = text[:start] + '''async function start() {
  session = await request('/api/workbench/session')
  const requestURL = new URL(location.href)
  if (requestURL.searchParams.get('tool') === 'site-account') {
    requestURL.searchParams.delete('tool')
    requestURL.searchParams.delete('panel')
    history.replaceState(null, '', requestURL)
  }
''' + text[storage:]
    for old, new in [
        ('window.RebuildTranslations = {', 'window.RebuildTranslations = {\n    ...WorkbenchExperience.translations,'),
        ("button('本地作品', openCanvasHandoff)", "button('Local projects', openCanvasHandoff)"),
        ("  activeLibrary = library\n", "  WorkbenchExperience.mountLibrarySamples(library, request)\n  activeLibrary = library\n"),
        ('  await import(\'/app.js\')', '''  if (window.RebuildDemo) {
    const mount = window.RebuildDemo.mount;
    window.RebuildDemo.mount = (host, tool, spec, settings, onUse, fields) => {
      if (!WorkbenchExperience.renderExample(host, tool, spec, onUse, fields)) mount(host, tool, spec, settings, onUse, fields);
    };
  }
  await import('/app.js')'''),
        ('account: createAccount,', "account: ({onClose}) => { queueMicrotask(onClose); return {element: node('div'), destroy() {}} },"),
        ('function recipeMatch(tool, cap) {', "function recipeMatch(tool, cap) {\n  if (cap.task_type || isDedicatedVideo(tool)) return matchesTool(tool, cap.task_type)"),
        ('async function openGeneration(contextAsset = null) {', 'async function openGeneration(contextAsset = null, allRecipes = false) {'),
        ("if (!caps.length) { notice.textContent = '还没有可选配方。'; return }", '''const tool = ctx?.origin_tool;
    const strict = isDedicatedVideo(tool) || tool === 'edit-video-form';
    const choices = !allRecipes && strict ? caps.filter(cap => recipeMatch(tool, cap)) : caps;
    if (!choices.length) {
      notice.textContent = locale('当前工具还没有可执行的配方。', 'No executable recipe is configured for this tool.');
      const reason = missingRecipeReason(tool);
      if (reason) view.content.append(node('p', reason, 'rb-info'));
      view.content.append(button(locale('引擎设置','Engine settings'), () => openEngineSettings({request, dialog, button, node, statusLine})),
        button(locale('浏览全部配方','Browse all recipes'), () => { view.close(); void openGeneration(contextAsset, true); }));
      return;
    }'''),
        ('for (const cap of caps) { const opt', 'for (const cap of choices) { const opt'),
        ('const active = () => caps.find(cap => cap.id === recipe.value)', 'const active = () => choices.find(cap => cap.id === recipe.value)'),
        ("const prompt = field('提示词', 'textarea', ctx?.data?.fields?.prompt || '')",
         "const prompt = field('提示词', 'textarea', ctx?.origin_tool === 'image-relight' ? WorkbenchExperience.lightBrief(ctx.data.fields) : ctx?.data?.fields?.prompt || '')"),
        ("const opt = node('option', cap.label);", "const opt = node('option', locale(cap.label, cap.label_en || cap.label)); opt.setAttribute('data-i18n-ignore', '');"),
        ('const compatible = caps.filter(cap => recipeMatch(ctx?.origin_tool, cap))',
         'const compatible = choices.filter(cap => recipeMatch(ctx?.origin_tool, cap))\n    const usable = compatible.filter(cap => cap.available && cap.task_type)\n    const configured = usable.find(cap => Boolean(cap.slots.image) === Boolean(chosen)) || usable[0]'),
        ('if (preferred) recipe.value = preferred.id', "if (preferred) recipe.value = preferred.id\n    if (configured) recipe.value = configured.id\n    const lastModelKey = 'wb-model:' + (ctx?.origin_tool || 'general')\n    const lastModel = choices.find(cap => cap.id === storage.getItem(lastModelKey) && cap.available)\n    if (lastModel) recipe.value = lastModel.id\n    recipe.addEventListener('change', () => storage.setItem(lastModelKey, recipe.value))"),
        ('const label = node(\'label\', control.label, \'rb-field\')', "const controlLabel = locale(control.label, control.label_en || control.label)\n        const label = node('label', controlLabel, 'rb-field')"),
        ("input.setAttribute('aria-label', control.label)", "input.setAttribute('aria-label', controlLabel)"),
        ("const option = node('option', item.label)", "const option = node('option', locale(item.label, item.label_en || item.label))"),
        ("const fixed = cap.fixed_spec\n      const spec", "submit.textContent = cap.backend === 'workbench_cpu' ? locale('开始本机处理', 'Process locally') : locale('提交生成','Submit generation')\n      const fixed = cap.fixed_spec\n      const spec"),
        ("if (name === 'camera' && requestedMovement && !value)", "if (cap.backend === 'workbench_cpu' && value !== undefined && typeof control.default === 'number') value = Number.parseInt(value, 10)\n        if (name === 'camera' && requestedMovement && !value)"),
        ("const mask = selectAsset('原尺寸蒙版'", "const extra = node('div', undefined, 'rb-fields wb-references')\n    const referenceControls = new Map()\n    const mask = selectAsset('原尺寸蒙版'"),
        ('const cap = active()\n      image.element.hidden', "const cap = active()\n      extra.replaceChildren()\n      const counters = {}\n      for (const [role, required] of Object.entries(cap.slots || {})) {\n        const type = role === 'mask' ? 'image' : role.replace(/[0-9]/g, '')\n        const index = counters[type] = (counters[type] || 0) + 1\n        const assets = library.assets.filter(asset => asset.kind === type)\n        const fromDraft = assets.filter(asset => references.has(asset.id))[index - 1]?.id || ''\n        const primary = role === 'image' ? chosen : role === 'video' ? chosenVideo : role === 'mask' ? mask.input.value : ''\n        const key = cap.id + ':' + role\n        const control = referenceControls.get(key) || selectAsset(referenceLabel(role, required), primary || fromDraft, assets)\n        control.input.required = required\n        referenceControls.set(key, control)\n        extra.append(control.element)\n      }\n      image.element.hidden"),
        ("detail.textContent = backends[cap.backend] + spec + ' · ' + (cap.description || cap.quality || cap.label)",
         "detail.textContent = (cap.provider || backends[cap.backend]) + spec + ' · ' + (locale(cap.description, cap.description_en || cap.description) || cap.quality || cap.label)"),
        ("notice.textContent = cap.available ? '将使用这里显示的实际配方、参考素材和参数。' : cap.unavailable_reason",
         "notice.textContent = cap.available ? locale('将使用这里显示的实际配方、参考素材和参数。', 'The selected engine will use these inputs and parameters.') : locale(cap.unavailable_reason, cap.unavailable_reason_en || cap.unavailable_reason)"),
        ('mask.element, prompt.element, parameters', 'mask.element, extra, prompt.element, parameters'),
        ('view.content.append(form)\n    update()', "view.content.append(button('引擎设置', () => openEngineSettings({request, dialog, button, node, statusLine})), form)\n    update()"),
        ('if (cap.requires_mask) body.mask_id = mask.input.value', "if (cap.requires_mask) body.mask_id = mask.input.value\n        if (cap.slots) body.references = Object.fromEntries(Object.keys(cap.slots).map(role => [role, referenceControls.get(cap.id + ':' + role).input.value]).filter(([, value]) => value))\n        if (cap.min_refs && Object.keys(body.references).length < cap.min_refs) throw Error(locale('至少选择 ' + cap.min_refs + ' 项参考素材。', 'Choose at least ' + cap.min_refs + ' references.'))"),
        ("node(asset.kind === 'video' ? 'video' : 'img')", "node(asset.kind === 'video' ? 'video' : asset.kind === 'audio' ? 'audio' : 'img')"),
        ("if (asset.kind === 'video') { player.controls", "if (asset.kind === 'video' || asset.kind === 'audio') { player.controls"),
        ("button('生成服务', () => openGeneration(), true))", "button('生成服务', () => openGeneration(null, true), true),\n    button('引擎设置', () => openEngineSettings({request, dialog, button, node, statusLine})))\n  document.body.classList.add('wb-shell')"),
        ("el.querySelector('.cs-credit')?.setAttribute('hidden', '')", "for (const quote of el.querySelectorAll('span')) {\n        if (quote.classList.contains('cs-credit') || /^[✧✦]\\s*\\d+/.test(quote.textContent.trim())) quote.hidden = true\n      }"),
        ("'My canvases': '我的画布'", "'Main workbench': '新版工作台', 'Engine settings': '引擎设置', 'Local Creative Workbench': '本地影视工作台', 'My canvases': '我的画布',\n    'Select a recipe': '选择实际配方', 'Aspect ratio': '画幅', 'Duration in seconds': '时长（秒）', 'Long edge': '输出长边',\n    'Describe the visual change you want — e.g., “Make it snow” or “Make it nighttime”. Add reference images or elements': '描述期望的画面变化，比如下雪或转为夜景。也可以添加参考素材。'"),
        ("'Creative jobs': '创作任务'", "'Creative jobs': '创作任务', 'Open My Canvases to see saved local canvases.': '打开「本地作品」查看已保存的画布。',\n    'Set up speech in this workspace.': '在这里设置语音参数。'"),
    ]:
        text = replace_once(text, old, new)
    return ("import { openEngineSettings, locale, referenceLabel, matchesTool, isDedicatedVideo, missingRecipeReason } from '/workbench/settings.js';\n"
            "import * as WorkbenchExperience from '/workbench/experience.js';\n"
            "window.WorkbenchExperience = WorkbenchExperience;\n" + text)


class WorkbenchHandler(original.RebuildHandler):
    def session(self):
        return self.server.local_session, ''

    def bytes(self, raw, mime, name=None):
        route = urlsplit(self.path).path
        if route == '/full_domain.js':
            raw = raw.replace(b'Sign in to view your canvases', b'Open My Canvases to see saved local canvases.')
            raw = workspace_source(raw, replace_once)
        elif route == '/cinema_studio.js':
            raw = cinema_source(raw, replace_once)
        elif route == '/video_workbenches.js':
            raw = raw.replace(b'Sign in to generate speech and see your audio history.', b'Set up speech in this workspace.')
        return super().bytes(raw, mime, name)

    def file(self, path, name=None):
        if path == SOURCE / 'web/index.html':
            html = path.read_text('utf-8')
            html = replace_once(html, '<script type="module" src="/app.js"></script>', '<script type="module" src="/rebuild/client.js"></script>')
            html = html.replace('<body>', '<body class="rb-locked wb-shell">', 1)
            html = html.replace('<title>Video Studio · Create Video</title>', '<title>本地影视工作台</title>')
            html = html.replace('href="/favicon.svg"', 'href="/workbench/mark.svg"')
            html = html.replace('</head>', ''.join(f'<link rel="stylesheet" href="/rebuild/{name}.css">' for name in ('client', 'library', 'editors', 'demo'))
                                + '<link rel="stylesheet" href="/workbench/workbench.css"></head>')
            html = html.replace('<header class="global-header">', '<header class="global-header"><span class="wb-brand">本地影视工作台</span>', 1)
            return self.bytes(html.encode(), 'text/html; charset=utf-8')
        return super().file(path, name)

    def do_GET(self):
        url = urlsplit(self.path)
        path = url.path
        if path.startswith('/demo-media/') and path.removeprefix('/demo-media/') in RETIRED_REFRAME:
            try:
                self.check_host()
                return self.json({'error': '这组示例已经撤下。'}, 404)
            except app.Problem as error:
                return self.json({'error': str(error)}, error.status)
        if path in ('/', '/classic/', '/api/studio/tools') or path.startswith('/studio/'):
            try:
                self.check_host()
                if path in ('/', '/classic/'):
                    return self.file(SOURCE / 'web/index.html')
                if path == '/api/studio/tools':
                    tools = inventory(SOURCE)
                    return self.json(list(tools.values()))
                assets = {'/studio/studio.css': ('studio.css', 'text/css'),
                          '/studio/studio.js': ('studio.js', 'text/javascript'), '/studio/studio-ui.js': ('studio-ui.js', 'text/javascript'),
                          '/studio/studio-create.js': ('studio-create.js', 'text/javascript'),
                          '/studio/studio-assets.js': ('studio-assets.js', 'text/javascript'),
                          '/studio/studio-jobs.js': ('studio-jobs.js', 'text/javascript')}
                if path not in assets:
                    raise problem('找不到工作台文件。', 404)
                name, mime = assets[path]
                return self.bytes((HERE / name).read_bytes(), mime + '; charset=utf-8')
            except app.Problem as error:
                return self.json({'error': str(error)}, error.status)
        if not path.startswith(('/api/auth/', '/api/workbench/', '/workbench/')) and path not in (
                '/rebuild/client.js', '/api/generation/capabilities'):
            return super().do_GET()
        try:
            self.check_host()
            if path.startswith('/api/auth/'):
                raise problem('找不到该操作。', 404)
            if path == '/rebuild/client.js':
                return self.bytes(client_source().encode(), 'text/javascript; charset=utf-8')
            if path.startswith('/workbench/media/'):
                filename = path.removeprefix('/workbench/media/')
                if filename in WORKBENCH_MEDIA:
                    return self.file(HERE / 'sample-media' / filename, filename)
                if filename not in MEDIA:
                    raise problem('没有找到示例素材。', 404)
                return self.file(SOURCE / 'garyart/case-media' / filename, filename)
            if path.startswith('/workbench/'):
                filename = path.rsplit('/', 1)[-1]
                mime = {'settings.js': 'text/javascript; charset=utf-8', 'experience.js': 'text/javascript; charset=utf-8',
                        'workbench.css': 'text/css; charset=utf-8', 'mark.svg': 'image/svg+xml'}.get(filename)
                if not mime or path != '/workbench/' + filename:
                    raise problem('没有找到工作台文件。', 404)
                return self.bytes((HERE / filename).read_bytes(), mime)
            if path == '/api/workbench/info':
                return self.json({'app': 'local-creative-workbench', 'version': VERSION, 'access': 'local-direct', 'cloud_image': 'deferred'})
            if path == '/api/workbench/integrations':
                launch = {'command': sys.executable, 'args': ['-B', '-X', 'utf8', str(HERE / 'mcp_server.py'),
                                                               '--port', str(self.server.server_port)]}
                toml = '[mcp_servers.creative-workbench]\n' + ''.join(f'{key} = {json.dumps(value, ensure_ascii=False)}\n'
                                                                      for key, value in launch.items())
                return self.json({'mcp': {'transport': 'stdio', 'config': {'mcpServers': {'creative-workbench': launch}},
                                          'codex_config': toml},
                                  'api': {'recipes': 'GET /api/generation/capabilities', 'library': 'GET /api/library',
                                          'submit': 'POST /api/generation/jobs', 'job': 'GET /api/generation/jobs/{id}',
                                          'request': 'GET /api/generation/requests/{idempotency_key}',
                                          'session': 'GET /api/workbench/session', 'post_headers': ['Origin', 'X-CSRF-Token']}})
            if path == '/api/workbench/session':
                return self.json(self.server.local_session)
            if path == '/api/generation/capabilities':
                return self.json(self.server.catalog.public(self.server.workbench_pool))
            if path == '/api/workbench/settings':
                return self.json(self.server.settings.public())
            raise problem('找不到该操作。', 404)
        except app.Problem as error:
            self.json({'error': str(error)}, error.status)
        except Exception:
            self.json({'error': '工作台配置暂时无法读取。'}, 500)

    def do_POST(self):
        path = urlsplit(self.path).path
        if not path.startswith(('/api/workbench/', '/api/auth/')):
            return super().do_POST()
        try:
            self.check_host()
            if path.startswith('/api/auth/'):
                raise problem('找不到该操作。', 404)
            if self.headers.get('Origin') != f'http://127.0.0.1:{self.server.server_port}':
                raise problem('请求来源不匹配。', 403)
            if not secrets.compare_digest(self.headers.get('X-CSRF-Token', ''), self.server.local_session['csrf']):
                raise problem('工作台已重启，请刷新页面。', 403)
            body = self.body(5 * 1024 * 1024)
            settings = self.server.settings
            if path == '/api/workbench/settings':
                return self.json(settings.save(body))
            if path == '/api/workbench/key':
                entry = body.get('identity')
                if entry not in {'rh', 'zz', *(p['id'] for p in settings.get()['profiles'] if p['engine'] == 'http')}:
                    raise problem('请先保存对应连接。')
                settings.set_key(entry, body.get('key'))
                return self.json(settings.public())
            if path == '/api/workbench/check':
                engine = body.get('engine')
                profile = next((p for p in settings.get()['profiles'] if p['id'] == body.get('profile') and p['engine'] == 'http'), None)
                return self.json(settings.inspect(engine, profile))
            raise problem('找不到操作。', 404)
        except app.Problem as error:
            self.json({'error': str(error)}, error.status)
        except ValueError as error:
            self.json({'error': str(error)}, 422)
        except (RemoteRejected, urllib.error.URLError, TimeoutError, OSError):
            self.json({'error': '连接检查未通过，请核对地址、凭证和服务状态。'}, 502)
        except (TypeError, KeyError):
            self.json({'error': '连接配置缺少字段或类型不正确。'}, 422)
        except Exception:
            self.json({'error': '引擎未能确认连接，配置已保留。'}, 502)


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument('--port', type=int, default=19466)
    parser.add_argument('--data', type=Path, default=HERE.parent / 'runtime/local-creative-workbench')
    arguments = parser.parse_args()
    client_source()
    original_data = SOURCE / 'runtime/20261107_全站补全与真实生成/data'
    if arguments.data.resolve().is_relative_to(original_data):
        parser.error('Use the separate workbench data directory')
    server = WorkbenchServer(arguments.data, arguments.port)
    print(f'Local Creative Workbench at http://127.0.0.1:{server.server_port}/', flush=True)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        server.server_close()


if __name__ == '__main__':
    main()
