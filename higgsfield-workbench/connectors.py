"""Generation transports for the four local-workbench engine types."""

import base64
import json
import os
import re
import urllib.error
import urllib.parse
import urllib.request
import uuid
from pathlib import Path

from rebuild.transports import ComfyClient, NoRedirect, RemoteRejected, RunningHubClient, TransportUnknown, multipart


RH = 'https://www.runninghub.ai'
ZZ = 'https://api.seedance.nz'
MAX_MEDIA = 100 * 1024 * 1024
TASK_ID = re.compile(r'[A-Za-z0-9_-]{1,128}')
PLACEHOLDER = re.compile(r'\$\{([a-z][a-z0-9_]*)\}')


def http_url(value, *, local=True):
    if not isinstance(value, str) or any(ord(char) <= 32 for char in value) or '\\' in value:
        raise ValueError('Invalid URL')
    url = urllib.parse.urlsplit(value)
    if (not url.hostname or url.username or url.password or url.fragment or
            (url.scheme != 'https' and not (local and url.scheme == 'http' and url.hostname == '127.0.0.1' and url.port))):
        raise ValueError('Use HTTPS or an explicit loopback HTTP address')
    return url


def origin(value):
    url = http_url(value)
    return url.scheme, url.hostname, url.port or (443 if url.scheme == 'https' else 80)


def service_url(base, path):
    if not isinstance(path, str) or not path.startswith('/') or path.startswith('//'):
        raise ValueError('Endpoint paths must start with a single slash')
    result = base.rstrip('/') + path
    if origin(result) != origin(base):
        raise ValueError('Endpoint origin mismatch')
    return result


def exchange(url, body=None, *, method=None, headers=None, limit=12 * 1024 * 1024, timeout=45):
    http_url(url)
    payload = body if body is None or isinstance(body, bytes) else json.dumps(body, ensure_ascii=False, allow_nan=False).encode()
    request = urllib.request.Request(url, data=payload, method=method,
                                     headers={'Content-Type': 'application/json', **(headers or {})})
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}), NoRedirect())
    try:
        with opener.open(request, timeout=timeout) as response:
            raw = response.read(limit + 1)
    except urllib.error.HTTPError as error:
        error.close()
        if error.code in (400, 401, 402, 403, 404, 405, 413, 415, 422, 429):
            raise RemoteRejected(f'HTTP {error.code}') from None
        raise TransportUnknown(f'HTTP {error.code}') from None
    if len(raw) > limit:
        raise ValueError('Provider response exceeds the size limit')
    return raw


def get_field(value, path):
    for segment in path.split('.') if path else []:
        if isinstance(value, list) and segment.isdigit() and int(segment) < len(value):
            value = value[int(segment)]
        elif isinstance(value, dict):
            value = value.get(segment)
        else:
            return None
    return value


def interpolate(value, fields):
    if isinstance(value, dict):
        return {key: interpolate(item, fields) for key, item in value.items()}
    if isinstance(value, list):
        return [interpolate(item, fields) for item in value]
    if isinstance(value, str):
        match = PLACEHOLDER.fullmatch(value)
        if match:
            return fields[match[1]]
        return PLACEHOLDER.sub(lambda token: str(fields[token[1]]), value)
    return value


def media_data(name, raw):
    mime = {'.png': 'image/png', '.jpg': 'image/jpeg', '.jpeg': 'image/jpeg', '.webp': 'image/webp',
            '.mp4': 'video/mp4', '.wav': 'audio/wav', '.mp3': 'audio/mpeg'}.get(Path(name).suffix.lower())
    if not mime:
        raise ValueError('Unsupported reference format')
    return f'data:{mime};base64,' + base64.b64encode(raw).decode('ascii')


def multipart_request(fields, files):
    boundary = 'LocalWorkbench' + uuid.uuid4().hex
    parts = []
    for field, value in fields.items():
        if value is None:
            continue
        encoded = value if isinstance(value, str) else json.dumps(value, ensure_ascii=False)
        parts.append(f'--{boundary}\r\nContent-Disposition: form-data; name="{field}"\r\n\r\n{encoded}\r\n'.encode())
    for field, (filename, raw) in files:
        mime = {'.png': 'image/png', '.jpg': 'image/jpeg', '.jpeg': 'image/jpeg', '.webp': 'image/webp',
                '.mp4': 'video/mp4', '.wav': 'audio/wav', '.mp3': 'audio/mpeg'}.get(Path(filename).suffix.lower(), 'application/octet-stream')
        parts.extend([f'--{boundary}\r\nContent-Disposition: form-data; name="{field}"; filename="{filename}"\r\nContent-Type: {mime}\r\n\r\n'.encode(), raw, b'\r\n'])
    parts.append(f'--{boundary}--\r\n'.encode())
    return b''.join(parts), 'multipart/form-data; boundary=' + boundary


def output_bytes(value, roots):
    if not isinstance(value, str) or not value:
        raise ValueError('Provider did not return a media file')
    if value.startswith(('https://', 'http://')):
        if origin(value) not in roots:
            raise ValueError('Add the result host to the connection profile')
        return exchange(value, limit=MAX_MEDIA, timeout=100)
    encoded = value.split(',', 1)[1] if value.startswith('data:') else value
    if len(encoded) > (MAX_MEDIA + 2) // 3 * 4:
        raise ValueError('Media is too large')
    return base64.b64decode(encoded, validate=True)


def state_of(value):
    value = str(value).lower()
    if value in ('success', 'succeeded', 'completed', 'complete', 'finished', 'done'):
        return 'Success'
    if value in ('failed', 'failure', 'error', 'expired'):
        return 'Failed'
    if value in ('cancelled', 'canceled'):
        return 'Cancelled'
    if value in ('queued', 'pending', 'not_start', 'submitted', 'waiting', 'created'):
        return 'Queued'
    if value in ('in_progress', 'running', 'processing', 'ongoing', 'generating'):
        return 'Running'
    return 'Unknown'


class RunningHub:
    def __init__(self, profile, key, endpoint=None):
        self.profile = profile
        self.client = RunningHubClient(key, RH)

    def prepare(self, snapshot, files, identity):
        uploads = {role: self.client.upload(*file) for role, file in files.items()}
        values = {**snapshot['parameters'], 'prompt': snapshot.get('effective_prompt', snapshot['prompt'])}
        fields = []
        for binding in self.profile['nodes']:
            source = binding.get('input')
            if source in self.profile['slots']:
                if source not in uploads:
                    if 'fallback' not in binding:
                        continue
                    value = binding['fallback']
                else:
                    value = uploads[source][binding.get('upload', 'fileName')]
            elif source:
                value = values[source]
                if 'values' in binding:
                    value = binding['values'][str(value)]
                if 'scale_dimension' in binding:
                    reference = snapshot['references']['image']
                    longest = max(reference['width'], reference['height'])
                    exact = reference[binding['scale_dimension']] * value / longest
                    value = max(64, round(exact / 32) * 32)
            else:
                value = binding['value']
            fields.append({'nodeId': str(binding['node']), 'fieldName': binding['field'], 'fieldValue': value})
        return fields

    def submit(self, payload, identity):
        definition = {'id': self.profile['workflow_id'], 'mode': self.profile.get('mode', 'workflow')}
        if 'instance_type' in self.profile:
            definition['instanceType'] = self.profile['instance_type']
        return self.client.submit(definition, payload)['remote_id'], None

    def poll(self, task):
        state = self.client.status(task)['state']
        if state == 'Success':
            outputs = self.client.outputs(task)
            if outputs is None:
                return 'Running', None, None
            match = [item for item in outputs if str(item.get('nodeId')) == self.profile['output_node']]
            if len(match) != 1 or not match[0].get('fileUrl'):
                raise TransportUnknown('The configured RunningHub output was not returned')
            cost = next((item['consumeCoins'] for item in outputs if item.get('consumeCoins') is not None), None)
            return state, self.client.download(match[0]['fileUrl']), cost
        return state, None, None

    def cancel(self, task):
        return self.client.cancel(task)


class Comfy:
    def __init__(self, profile, key, endpoint):
        self.profile = profile
        self.client = ComfyClient(endpoint)

    def prepare(self, snapshot, files, identity):
        graph = json.loads(json.dumps(self.profile['graph']))
        values = {**snapshot['parameters'], 'prompt': snapshot.get('effective_prompt', snapshot['prompt'])}
        for binding in self.profile['nodes']:
            source = binding.get('input')
            if source in self.profile['slots']:
                if source not in files:
                    continue
                value = self.client.upload(*files[source], 'local_workbench/' + identity)
            else:
                value = values[source] if source else binding['value']
            graph[str(binding['node'])]['inputs'][binding['field']] = value
        for node, definition in graph.items():
            if 'filename_prefix' in definition['inputs']:
                definition['inputs']['filename_prefix'] = 'LocalWorkbench/' + identity + '/' + node
        return graph

    def planned_id(self, identity):
        return str(uuid.UUID(identity))

    def submit(self, payload, identity):
        task = self.planned_id(identity)
        # Older ComfyUI releases allocate their own ID. The server ID is authoritative.
        url = self.client.base + '/prompt'
        result = json.loads(exchange(url, {'prompt': payload, 'prompt_id': task, 'client_id': identity,
            'partial_execution_targets': [self.profile['output_node']], 'extra_data': {'local_workbench_job': identity}}))
        if result.get('error') or result.get('node_errors'):
            raise RemoteRejected('ComfyUI rejected the prompt')
        remote = result.get('prompt_id')
        if not isinstance(remote, str) or not TASK_ID.fullmatch(remote):
            raise TransportUnknown('ComfyUI did not return a task ID')
        return remote, None

    def poll(self, task):
        result = self.client.status(task)
        if result['state'] != 'Success':
            return result['state'], None, None
        node = result['history'][task]['outputs'].get(self.profile['output_node'], {})
        suffixes = {'image': ('.png', '.jpg', '.jpeg', '.webp'), 'video': ('.mp4', '.mov', '.webm'),
                    'audio': ('.wav', '.mp3', '.flac')}[self.profile['output_kind']]
        files = {(v['filename'], v['subfolder'], v['type']): v for records in node.values()
                 if isinstance(records, list) for v in records if isinstance(v, dict)
                 and {'filename', 'subfolder', 'type'} <= set(v) and v['type'] == 'output'
                 and v['filename'].lower().endswith(suffixes)}
        if len(files) != 1:
            raise TransportUnknown('Choose a ComfyUI output node that saves one requested file')
        return 'Success', self.client.download(next(iter(files.values()))), 0

    def cancel(self, task):
        return self.client.cancel_queued(task)


class ZhenZhen:
    def __init__(self, profile, key, endpoint=None):
        self.profile = profile
        self.headers = {'Authorization': 'Bearer ' + key, 'User-Agent': 'Mozilla/5.0'}
        self.route = '/v1/image/generations' if profile['output_kind'] == 'image' else '/v1/videos'

    def prepare(self, snapshot, files, identity):
        uploads = {role: self.upload(*file) for role, file in files.items()}
        images = [url for role, url in uploads.items() if role.startswith('image')]
        params = snapshot['parameters']
        body = {'model': self.profile['model'], 'prompt': snapshot['prompt']}
        if self.profile['output_kind'] == 'image':
            body.update(size=params.get('aspect_ratio', '1:1'), n=1)
        else:
            body.update(seconds=str(params.get('duration', 5)), metadata={'ratio': params.get('aspect_ratio', '16:9')})
        if self.profile['output_kind'] == 'video' and self.profile['model'].endswith('-multi'):
            for_media = {role: role.rstrip('0123456789') + '_url' for role in uploads}
            body['metadata']['content'] = [{'type': for_media[role], for_media[role]: {'url': url}} for role, url in uploads.items()]
        elif images:
            body['images'] = images
        return body

    def upload(self, name, raw):
        data, mime = multipart({}, name, raw)
        reply = json.loads(exchange(ZZ + '/v1/files/upload', data, method='POST',
                                    headers={**self.headers, 'Content-Type': mime}, timeout=90))
        url = get_field(reply, 'data.url') or reply.get('url')
        http_url(url, local=False)
        return url

    def submit(self, payload, identity):
        reply = json.loads(exchange(ZZ + self.route, payload, headers=self.headers))
        task = reply.get('task_id') or get_field(reply, 'data.task_id') or reply.get('id')
        if not isinstance(task, str) or not TASK_ID.fullmatch(task):
            raise TransportUnknown('ZhenZhen did not return a task ID')
        return task, None

    def poll(self, task):
        url = ZZ + self.route + '/' + task
        reply = json.loads(exchange(url, headers=self.headers))
        result = reply.get('data') if isinstance(reply.get('data'), dict) else reply
        state = state_of(result.get('status') or reply.get('status'))
        if state != 'Success':
            return state, None, None
        value = (result.get('result_url') or get_field(result, 'metadata.url') or get_field(result, 'data.content.image_url') or
                 get_field(result, 'output.0.url') or get_field(result, 'data.0.url'))
        if not value and self.profile['output_kind'] == 'video':
            return state, exchange(url + '/content', headers=self.headers, limit=MAX_MEDIA, timeout=100), None
        allowed = re.compile(r'(?:api2?\.seedance\.nz|(?:[a-z0-9-]+\.)+(?:zzai\.app|seedance\.nz)|[a-z0-9-]+\.tos-[a-z0-9-]+\.volces\.com|[a-z0-9-]+\.r2\.dev|(?:[a-z0-9-]+\.)+myqcloud\.com)')
        roots = {origin(value)} if isinstance(value, str) and value.startswith('https://') and allowed.fullmatch(http_url(value).hostname) else set()
        return state, output_bytes(value, roots), None

    def cancel(self, task):
        return False


class CustomAPI:
    def __init__(self, profile, key, endpoint=None):
        self.profile = profile
        self.base = profile['base_url']
        self.headers = dict(profile.get('headers', {}))
        if key:
            self.headers[profile.get('key_header', 'Authorization')] = profile.get('key_prefix', 'Bearer ') + key
        self.roots = {origin(url) for url in [self.base, *profile.get('result_origins', [])]}

    def prepare(self, snapshot, files, identity):
        file_bindings = self.profile.get('multipart_files', {})
        fields = {role: media_data(*files[role]) if role in files and role not in file_bindings else None for role in self.profile['slots']}
        fields.update(snapshot['parameters'], prompt=snapshot['prompt'], model=self.profile.get('model', ''), request_id=identity)
        payload = interpolate(self.profile['body'], fields)
        if self.profile.get('request_encoding') == 'multipart':
            return multipart_request(payload, [(field, files[role]) for role, field in file_bindings.items() if role in files])
        return payload, 'application/json'

    def result(self, reply):
        value = get_field(reply, self.profile.get('output_path', 'data.0.url'))
        if value is None and self.profile.get('base64_path'):
            value = get_field(reply, self.profile['base64_path'])
        return None if value is None else output_bytes(value, self.roots)

    def submit(self, payload, identity):
        url = service_url(self.base, self.profile['submit_path'])
        body, kind = payload
        response = exchange(url, body, method=self.profile.get('submit_method', 'POST'), headers={**self.headers, 'Content-Type': kind},
                            limit=MAX_MEDIA if self.profile.get('raw_result') else 48 * 1024 * 1024)
        if self.profile.get('raw_result'):
            return None, response
        reply = json.loads(response)
        task = get_field(reply, self.profile.get('task_path', 'id')) if self.profile.get('poll_path') else None
        if task is not None and TASK_ID.fullmatch(str(task)):
            return str(task), None
        result = self.result(reply)
        if result is None:
            raise TransportUnknown('The response has neither the configured output nor a task ID')
        return None, result

    def poll(self, task):
        path = self.profile['poll_path'].replace('{id}', urllib.parse.quote(task, safe=''))
        body = interpolate(self.profile['poll_body'], {'task_id': task}) if 'poll_body' in self.profile else None
        reply = json.loads(exchange(service_url(self.base, path), body, headers=self.headers, limit=48 * 1024 * 1024))
        value = get_field(reply, self.profile.get('status_path', 'status'))
        mappings = self.profile.get('statuses', {})
        state = mappings.get(str(value), state_of(value))
        if state == 'Success' and self.profile.get('download_path'):
            path = self.profile['download_path'].replace('{id}', urllib.parse.quote(task, safe=''))
            return state, exchange(service_url(self.base, path), headers=self.headers, limit=MAX_MEDIA, timeout=100), None
        return state, self.result(reply) if state == 'Success' else None, None

    def cancel(self, task):
        return False


ENGINES = {'rh': RunningHub, 'comfy': Comfy, 'zz': ZhenZhen, 'http': CustomAPI}
