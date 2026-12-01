"""Validated engine profiles and a per-Windows-user credential store."""

import ctypes
import json
import os
import re
import tempfile
import threading
import time
from pathlib import Path

import app
from rebuild.generation import Recipes, ResourcePool, canonical, sha
from rebuild.transports import ComfyClient, RemoteRejected, TransportUnknown

from connectors import ENGINES, RH, ZZ, exchange, http_url, service_url
from video_tools import PRESETS as CPU_PRESETS, check_tools


PROFILE_ID = re.compile(r'[a-z][a-z0-9-]{1,60}')
SLOT = re.compile(r'(image|video|audio)[0-9]?[0-9]?|mask')
FIELD = re.compile(r'[A-Za-z0-9_][A-Za-z0-9_.-]{0,100}')
HEADER = re.compile(r'[A-Za-z0-9_-]{1,100}')
TITLES = {'rh': 'RunningHub AI', 'comfy': 'ComfyUI', 'zz': 'ZhenZhen API', 'http': 'Custom API', 'cpu': 'FFmpeg / CPU'}
ENV_KEYS = {'rh': 'LOCAL_WORKBENCH_RH_KEY', 'zz': 'LOCAL_WORKBENCH_ZZ_KEY'}
KINDS = {'image', 'video', 'audio'}
TASK_TYPES = {'image-create', 'image-edit', 'image-upscale', 'video-create', 'video-edit', 'video-extend', 'motion-control', 'audio-create',
              'video-genjutsu', 'video-relight', 'video-depth-map', 'video-sdr-to-hdr', *(p['task_type'] for p in CPU_PRESETS)}


def read_json(path, fallback):
    return json.loads(path.read_text('utf-8-sig')) if path.is_file() else fallback


def write_json(path, data):
    content = canonical(data).encode('utf-8') + b'\n'
    with tempfile.NamedTemporaryFile(dir=path.parent, delete=False) as stream:
        temporary = Path(stream.name)
        stream.write(content)
        stream.flush()
        os.fsync(stream.fileno())
    try:
        os.replace(temporary, path)
    finally:
        temporary.unlink(missing_ok=True)


class Blob(ctypes.Structure):
    _fields_ = [('size', ctypes.c_uint32), ('data', ctypes.c_void_p)]


def windows_secret(raw, *, decrypt=False):
    if os.name != 'nt':
        raise ValueError('Set a key through an environment variable on this platform')
    buffer = ctypes.create_string_buffer(raw)
    initial = Blob(len(raw), ctypes.addressof(buffer))
    output = Blob()
    crypt = ctypes.windll.crypt32
    function = crypt.CryptUnprotectData if decrypt else crypt.CryptProtectData
    success = function(ctypes.byref(initial), None, None, None, None, 1, ctypes.byref(output))
    if not success:
        raise ValueError('Windows could not access this user’s encrypted credential')
    try:
        return ctypes.string_at(output.data, output.size)
    finally:
        ctypes.windll.kernel32.LocalFree(ctypes.c_void_p(output.data))


def validate_profile(row):
    identity, engine = row['id'], row['engine']
    if not PROFILE_ID.fullmatch(identity) or engine not in ENGINES:
        raise ValueError('Invalid profile ID or engine type')
    if row.get('output_kind') not in KINDS or row.get('task_type') not in TASK_TYPES:
        raise ValueError('Unknown task or output type')
    if not all(isinstance(row.get(k), str) and 0 < len(row[k]) <= 120 for k in ('label', 'label_en')):
        raise ValueError('Provide the Chinese and English model labels')
    slots = row['slots'] = row.get('slots', {})
    if not isinstance(slots, dict) or len(slots) > 16:
        raise ValueError('Configure up to 16 reference slots')
    if any(not SLOT.fullmatch(role) or type(required) is not bool for role, required in slots.items()):
        raise ValueError('Each reference slot needs a type and a required flag')
    controls = row.get('controls', {})
    if not isinstance(controls, dict) or len(controls) > 20:
        raise ValueError('Invalid model parameter fields')
    for name, field in controls.items():
        if not re.fullmatch(r'[a-z][a-z0-9_]*', name) or name in {'seed', 'model', 'prompt', 'request_id', *slots}:
            raise ValueError('Invalid or reserved parameter name')
        if not isinstance(field['label'], str) or not field['options'] or not any(
                option['value'] == field['default'] and type(option['value']) is type(field['default']) for option in field['options']):
            raise ValueError('Each control needs a label and a matching default option')
        if type(field['default']) not in (str, int, float) or any(type(option['value']) is not type(field['default']) or not isinstance(option['label'], str) for option in field['options']):
            raise ValueError('Control values must share a string or numeric type')
    if engine in ('rh', 'comfy'):
        if engine == 'rh' and row.get('blocked_reason') and not row.get('workflow_id'):
            return row
        output = row['output_node'] = str(row['output_node'])
        if not output.isdigit():
            raise ValueError('An exact output node is required')
        if engine == 'rh' and (not str(row['workflow_id']).isdigit() or row.get('mode', 'workflow') not in ('workflow', 'ai-app')):
            raise ValueError('Provide the RunningHub AI workflow or AI app ID')
        graph = row.get('graph')
        if engine == 'comfy' and (not isinstance(graph, dict) or output not in graph or not all(
                isinstance(node, dict) and isinstance(node.get('class_type'), str) and isinstance(node.get('inputs'), dict)
                for node in graph.values())):
            raise ValueError('Import executable ComfyUI API JSON and select its save node')
        used, fields = set(), set()
        for route in row.get('nodes', []):
            node, field = str(route['node']), route['field']
            if not node.isdigit() or not FIELD.fullmatch(field) or (node, field) in fields:
                raise ValueError('Each node field binding must be valid and unique')
            if engine == 'comfy' and (node not in graph or field not in graph[node]['inputs']):
                raise ValueError('A configured field is missing from the ComfyUI graph')
            source = route.get('input')
            if 'scale_dimension' in route and (engine != 'rh' or slots.get('image') is not True or source not in controls or
                    route['scale_dimension'] not in ('width', 'height') or type(controls[source]['default']) is not int):
                raise ValueError('Resolution mapping needs a required image and a numeric target size')
            if source is not None:
                if source not in {*slots, *controls, 'prompt', 'seed'}:
                    raise ValueError('Unknown node field input')
                used.add(source)
            elif 'value' not in route:
                raise ValueError('A node field needs an input or a fixed value')
            fields.add((node, field))
        if not set(slots) <= used or row.get('requires_prompt', True) and 'prompt' not in used:
            raise ValueError('Bind each declared reference and prompt to a workflow field')
        row['seed'] = 'seed' in used
    if engine == 'zz':
        multimodal = row['output_kind'] == 'video' and row['model'].endswith('-multi')
        allowed_slots = ('image', 'video', 'audio') if multimodal else ('image',)
        if (not re.fullmatch(r'[A-Za-z0-9_.:/-]{1,120}', row['model']) or row['output_kind'] not in {'image', 'video'} or
                any(not slot.startswith(allowed_slots) for slot in slots)):
            raise ValueError('Provide a supported ZhenZhen image or video model and reference type')
    if engine == 'http':
        base = http_url(row['base_url'])
        if base.query or not isinstance(row['body'], (dict, list)):
            raise ValueError('Provide an API base URL and a JSON request body')
        for name in ('submit_path', 'poll_path', 'download_path', 'health_path'):
            if name in row:
                service_url(row['base_url'], row[name].replace('{id}', 'sample'))
        if 'submit_path' not in row or not HEADER.fullmatch(row.get('key_header', 'Authorization')):
            raise ValueError('A submit path and valid API key header are required')
        if row.get('submit_method', 'POST') not in {'POST', 'PUT', 'PATCH'} or row.get('request_encoding', 'json') not in {'json', 'multipart'}:
            raise ValueError('Use a supported submission method and encoding')
        if row.get('request_encoding') == 'multipart' and (not isinstance(row['body'], dict) or any(not FIELD.fullmatch(key) for key in row['body']) or
                any(role not in slots or not re.fullmatch(r'[A-Za-z0-9_.\[\]-]{1,100}', field) for role, field in row.get('multipart_files', {}).items())):
            raise ValueError('Map multipart files to declared reference slots and ordinary form fields')
        if any(not HEADER.fullmatch(key) or key.lower() in {'authorization', 'x-api-key', 'cookie', 'host', 'proxy-authorization', 'content-length', 'transfer-encoding', 'connection'} or not isinstance(value, str) or '\r' in value or '\n' in value
               for key, value in row.get('headers', {}).items()):
            raise ValueError('Use the separate key field and ordinary static request headers')
        if any(c in row.get('key_prefix', '') for c in '\r\n'):
            raise ValueError('Invalid key prefix')
        if row.get('statuses', {}).keys() and set(row['statuses'].values()) - {'Queued', 'Running', 'Success', 'Failed', 'Cancelled', 'Unknown'}:
            raise ValueError('Unknown normalized task status')
        if len(row.get('result_origins', [])) > 20:
            raise ValueError('Too many download origins')
        for item in row.get('result_origins', []):
            parsed = http_url(item)
            if parsed.path not in ('', '/') or parsed.query:
                raise ValueError('Result domains must be origins without paths')
    return row


class Settings:
    def __init__(self, root):
        self.root = root
        self.path = root / 'engines.json'
        self.vault = root / 'credentials.json'
        self.lock = threading.RLock()
        self.comfy_probe = None

    def get(self):
        with self.lock:
            return read_json(self.path, {'comfy_url': 'http://127.0.0.1:8188', 'profiles': []})

    def key(self, entry):
        env_name = ENV_KEYS.get(entry, 'LOCAL_WORKBENCH_KEY_' + entry.upper().replace('-', '_'))
        if value := os.environ.get(env_name, '').strip():
            return value
        with self.lock:
            encrypted = read_json(self.vault, {}).get(entry)
        return windows_secret(bytes.fromhex(encrypted), decrypt=True).decode() if encrypted else ''

    def set_key(self, identity, value):
        if not isinstance(value, str) or len(value) > 2048 or any(ord(char) < 33 or ord(char) > 126 for char in value):
            raise ValueError('Enter a valid API key')
        with self.lock:
            values = read_json(self.vault, {})
            if value:
                values[identity] = windows_secret(value.encode()).hex()
            else:
                values.pop(identity, None)
            write_json(self.vault, values)

    def public(self):
        data = self.get()
        data['keys'] = {entry: bool(self.key(entry)) for entry in ('rh', 'zz', *(p['id'] for p in data['profiles'] if p['engine'] == 'http'))}
        return data

    def save(self, body):
        if not isinstance(body, dict) or not isinstance(body.get('profiles'), list) or len(body['profiles']) > 40:
            raise ValueError('Configure up to 40 custom profiles')
        ComfyClient(body['comfy_url'])
        rows = [validate_profile(row) for row in body['profiles']]
        reserved = {'rh', 'zz', *(p['id'] for p in CPU_PRESETS)}
        if len(rows) != len({row['id'] for row in rows}) or any(row['id'] in reserved for row in rows):
            raise ValueError('Profile IDs must be unique')
        with self.lock:
            write_json(self.path, {'comfy_url': body['comfy_url'].rstrip('/'), 'profiles': rows})
            self.comfy_probe = None
        return self.public()

    def inspect(self, engine, profile=None):
        if engine == 'comfy':
            base = self.get()['comfy_url']
            result = json.loads(exchange(base + '/system_stats', timeout=7))
            if not isinstance(result.get('system'), dict):
                raise ValueError('The server did not return ComfyUI system information')
            return {'version': result['system'].get('comfyui_version'), 'device_count': len(result.get('devices', []))}
        if engine == 'rh':
            key = self.key('rh')
            if not key:
                raise ValueError('Configure the RunningHub AI consumer key first')
            result = json.loads(exchange(RH + '/uc/openapi/accountStatus', {'apikey': key}, headers={'Authorization': 'Bearer ' + key}))
            if str(result.get('code')) != '0':
                raise ValueError('RunningHub did not confirm this key')
            return {'coins': result.get('data', {}).get('remainCoins')}
        if engine == 'zz':
            key = self.key('zz')
            if not key:
                raise ValueError('Configure the ZhenZhen key first')
            result = json.loads(exchange(ZZ + '/v1/models', headers={'Authorization': 'Bearer ' + key, 'User-Agent': 'Mozilla/5.0'}))
            items = result.get('data')
            if not isinstance(items, list):
                raise ValueError('ZhenZhen did not return a model catalogue')
            return {'models': [row['id'] for row in items if isinstance(row, dict) and isinstance(row.get('id'), str)][:500]}
        if engine == 'http' and profile and profile.get('health_path'):
            adapter = ENGINES[engine](profile, self.key(profile['id']))
            exchange(service_url(adapter.base, profile['health_path']), headers=adapter.headers, timeout=12)
            return {}
        raise ValueError('The custom API has no GET health endpoint configured')

    def check_comfy(self, endpoint):
        with self.lock:
            cached = self.comfy_probe
            if not cached or cached[0] != endpoint or time.monotonic() >= cached[1]:
                try:
                    result = json.loads(exchange(endpoint + '/system_stats', timeout=2))
                    reachable = isinstance(result, dict) and isinstance(result.get('system'), dict)
                except (ValueError, OSError, RemoteRejected, TransportUnknown):
                    reachable = False
                cached = self.comfy_probe = (endpoint, time.monotonic() + 5, reachable)
        if not cached[2]:
            raise app.Problem('当前 ComfyUI 地址无法连接。请检查服务是否已启动。', 503)


def make_cap(profile):
    identity = 'workbench-' + profile['id']
    result = {'id': identity, 'backend': 'workbench_' + profile['engine'], 'label': profile['label'],
              'label_en': profile['label_en'], 'output_kind': profile['output_kind'], 'profile': profile,
              'bindings': {'prompt': {}} if profile.get('requires_prompt', True) else {},
              'controls': profile.get('controls', {}), 'description': profile.get('description', ''),
              'parameter_names': (['seed'] if profile.get('seed') else []) + list(profile.get('controls', {})),
              'recipe_revision': sha(canonical(profile).encode())}
    if profile['engine'] == 'rh':
        result.update(owner='Gary' if profile.get('owned') else '', region='ai')
    return result


class Catalog(Recipes):
    def __init__(self, settings, presets):
        super().__init__()
        self.settings = settings
        self.presets = [*[validate_profile(item) for item in presets], *CPU_PRESETS]
        self.archives = settings.root / 'profile-versions'
        self.archives.mkdir(exist_ok=True)

    def available_profiles(self):
        profiles = {p['id']: p for p in self.presets}
        profiles.update((p['id'], p) for p in self.settings.get()['profiles'])
        return profiles

    def get(self, identity):
        if isinstance(identity, str) and identity.startswith('workbench-'):
            row = self.available_profiles().get(identity.removeprefix('workbench-'))
            if row:
                return make_cap(row)
        return super().get(identity)

    def archive(self, cap):
        path = self.archives / (cap['recipe_revision'] + '.json')
        if not path.exists():
            write_json(path, cap['profile'])

    def original(self, snapshot):
        revision = snapshot['capability_revision']
        if not re.fullmatch(r'[a-f0-9]{64}', revision):
            raise app.Problem('Invalid original workflow revision', 409)
        row = read_json(self.archives / (revision + '.json'), None)
        if row:
            cap = make_cap(row)
            if cap['id'] == snapshot['capability_id'] and cap['recipe_revision'] == revision:
                return cap
        raise app.Problem('原任务的配方版本尚未找到。', 409)

    def public(self, pool, *, owner=True):
        rows = super().public(pool)
        for profile in self.available_profiles().values():
            cap = make_cap(profile)
            row = {item: value for item, value in cap.items() if item not in ('profile', 'bindings')}
            row.update(task_type=profile['task_type'], slots=profile['slots'], min_refs=profile.get('min_refs', 0), requires_prompt='prompt' in cap['bindings'],
                       description_en=profile.get('description_en', ''), provider=TITLES[profile['engine']])
            try:
                if not owner:
                    raise app.Problem('只有本地管理员可使用已配置的生成账号。', 403)
                pool.allocation(cap)
                row.update(available=True, availability='ready')
            except app.Problem as error:
                row.update(available=False, availability='waiting', unavailable_reason=str(error),
                           unavailable_reason_en=profile.get('blocked_reason_en', 'Complete the engine setup as a local owner.'))
            rows.append(row)
        return rows


class EnginePool(ResourcePool):
    def __init__(self, root, settings, policy=None):
        super().__init__(root, policy)
        self.settings = settings

    def allocation(self, cap):
        if 'profile' not in cap:
            return super().allocation(cap)
        row = cap['profile']
        engine = row['engine']
        if row.get('blocked_reason'):
            raise app.Problem(row['blocked_reason'], 409)
        endpoint = self.settings.get()['comfy_url'] if engine == 'comfy' else row.get('base_url')
        if engine == 'comfy':
            self.settings.check_comfy(endpoint)
        if engine == 'cpu':
            check_tools(row['operation'])
        key_id = row['id'] if engine == 'http' else engine
        key = self.settings.key(key_id) if engine not in ('comfy', 'cpu') else ''
        if not key and (engine in ('rh', 'zz') or row.get('requires_key')):
            raise app.Problem('请在引擎设置中填入该服务的 API Key。', 409)
        connection = {'endpoint': endpoint, 'key_id': key_id, 'key_fingerprint': sha(key.encode()), 'profile_revision': cap['recipe_revision']}
        return {**connection, 'grant_id': sha(canonical(connection).encode()), 'grant_fingerprint': sha(canonical(connection).encode()),
                'max_jobs': 1_000_000_000}

    def allow_reconciliation(self, cap, original):
        if 'profile' not in cap:
            return super().allow_reconciliation(cap, original)
        if cap['profile']['engine'] not in ('comfy', 'cpu') and sha(self.settings.key(original['key_id']).encode()) != original['key_fingerprint']:
            raise app.Problem('请恢复原任务使用的 API Key，服务编号和素材已保留。', 409)
        return original
