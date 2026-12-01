"""MCP stdio process for a client running on the same computer as the workbench."""

import argparse
import json
import re
import sys
import urllib.error
import urllib.request


VERSIONS = ('2025-11-25', '2025-06-18', '2025-03-26', '2024-11-05')
NAME = 'local-creative-workbench'
ASSET = re.compile(r'[a-f0-9]{64}')
JOB = re.compile(r'[a-f0-9]{32}')
REQUEST_ID = re.compile(r'[A-Za-z0-9_-]{16,100}')


def tool(name, description, properties=None, required=(), readonly=True):
    annotations = {'readOnlyHint': readonly, 'destructiveHint': False, 'idempotentHint': True,
                   'openWorldHint': not readonly}
    return {'name': name, 'description': description, 'annotations': annotations,
            'inputSchema': {'type': 'object', 'properties': properties or {}, 'required': list(required),
                            'additionalProperties': False}}


TOOLS = [
    tool('list_recipes', 'List workbench processing and generation recipes, with live availability and accepted parameters.',
         {'task_type': {'type': 'string', 'maxLength': 80}}),
    tool('list_assets', 'List metadata and IDs of existing workbench library assets. Returns up to 50 matching assets.',
         {'kind': {'type': 'string', 'enum': ['image', 'video', 'audio']}, 'query': {'type': 'string', 'maxLength': 120}}),
    tool('submit_recipe', 'Submit one explicit recipe to the workbench queue. Remote recipes may use provider credits and send selected references to that engine. Reuse the same request_id if retrying a lost response.', {
        'recipe_id': {'type': 'string', 'maxLength': 90},
        'request_id': {'type': 'string', 'pattern': '^[A-Za-z0-9_-]{16,100}$'},
        'references': {'type': 'object', 'maxProperties': 16, 'additionalProperties': {'type': 'string', 'pattern': '^[a-f0-9]{64}$'}},
        'parameters': {'type': 'object', 'maxProperties': 24},
        'prompt': {'type': 'string', 'maxLength': 6000},
    }, ('recipe_id', 'request_id'), False),
    tool('job_status', 'Check one task and return its saved result assets and workbench media URLs.',
         {'job_id': {'type': 'string', 'pattern': '^[a-f0-9]{32}$'}}, ('job_id',)),
]
TOOL_SCHEMAS = {entry['name']: entry['inputSchema'] for entry in TOOLS}


class Workbench:
    def __init__(self, port):
        self.base = f'http://127.0.0.1:{port}'
        self.http = urllib.request.build_opener(urllib.request.ProxyHandler({}))

    def request(self, path, data=None):
        headers = {}
        if data is not None:
            csrf = self.request('/api/workbench/session')['csrf']
            headers = {'Origin': self.base, 'X-CSRF-Token': csrf, 'Content-Type': 'application/json'}
            data = json.dumps(data).encode('utf-8')
        try:
            with self.http.open(urllib.request.Request(self.base + path, data=data, headers=headers), timeout=12) as response:
                return json.load(response)
        except urllib.error.HTTPError as error:
            try:
                message = json.loads(error.read(65536)).get('error')
            except ValueError:
                message = None
            raise ValueError(message or f'Workbench request returned HTTP {error.code}.') from None
        except (urllib.error.URLError, TimeoutError):
            raise ValueError(f'Cannot reach {self.base}. Start the local workbench and retry.') from None

    def recipes(self):
        return [row for row in self.request('/api/generation/capabilities') if row.get('id', '').startswith('workbench-')]

    def job(self, raw):
        result = {key: raw.get(key) for key in ('id', 'status', 'message', 'consumeCoins')}
        result['recipe_id'] = raw.get('snapshot', {}).get('capability_id')
        result['artifacts'] = []
        for artifact in raw.get('artifacts', []):
            asset = artifact.get('asset_id') or artifact.get('id', '')
            if isinstance(asset, str) and ASSET.fullmatch(asset):
                result['artifacts'].append({'asset_id': asset, 'url': self.base + '/media/' + asset,
                                            'kind': artifact.get('kind'), 'name': artifact.get('name')})
        return result

    def call(self, name, args):
        schema = TOOL_SCHEMAS.get(name)
        if not schema or not isinstance(args, dict) or set(args) - set(schema['properties']) or set(schema['required']) - set(args):
            raise ValueError('Unknown tool or invalid tool arguments.')
        if name == 'list_recipes':
            desired = args.get('task_type', '')
            if not isinstance(desired, str) or len(desired) > 80:
                raise ValueError('Invalid task_type.')
            keys = ('id', 'label', 'provider', 'available', 'unavailable_reason', 'task_type', 'output_kind', 'slots',
                    'requires_prompt', 'controls', 'parameter_names', 'min_refs')
            return [{key: row.get(key) for key in keys}
                    for row in self.recipes() if not desired or row['task_type'] == desired]
        if name == 'list_assets':
            kind, query = args.get('kind'), args.get('query', '')
            if kind not in (None, 'image', 'video', 'audio') or not isinstance(query, str) or len(query) > 120:
                raise ValueError('Invalid library filter.')
            keys = ('id', 'name', 'display_name', 'kind', 'width', 'height', 'duration')
            return [{key: item.get(key) for key in keys} for item in self.request('/api/library')['assets']
                    if (not kind or item['kind'] == kind) and query.casefold() in (item.get('display_name') or item['name']).casefold()][:50]
        if name == 'job_status':
            identity = args['job_id']
            if not isinstance(identity, str) or not JOB.fullmatch(identity):
                raise ValueError('Invalid job_id.')
            return self.job(self.request('/api/generation/jobs/' + identity))
        return self.submit(args)

    def submit(self, args):
        recipe_id, request_id = args['recipe_id'], args['request_id']
        refs, params, prompt = args.get('references', {}), args.get('parameters', {}), args.get('prompt', '')
        if not isinstance(recipe_id, str) or len(recipe_id) > 90 or not isinstance(request_id, str) or not REQUEST_ID.fullmatch(request_id):
            raise ValueError('Specify a valid recipe_id and stable request_id.')
        if not isinstance(refs, dict) or not all(isinstance(item, str) and ASSET.fullmatch(item) for item in refs.values()):
            raise ValueError('References must be existing workbench asset IDs.')
        if not isinstance(params, dict) or len(params) > 24 or not isinstance(prompt, str) or len(prompt) > 6000:
            raise ValueError('Invalid recipe parameters or prompt.')
        recipe = next((row for row in self.recipes() if row['id'] == recipe_id), None)
        if recipe is None:
            raise ValueError('Recipe not found.')
        return self.job(self.request('/api/generation/jobs', {
            'capability_id': recipe_id, 'capability_revision': recipe['recipe_revision'], 'prompt': prompt,
            'references': refs, 'parameters': params, 'idempotency_key': request_id, 'origin_tool': recipe['task_type'],
        }))


class ProtocolError(Exception):
    def __init__(self, code, message):
        self.code, self.message = code, message


def dispatch(workbench, method, params):
    if method == 'initialize':
        requested = params.get('protocolVersion')
        return {'protocolVersion': requested if requested in VERSIONS else VERSIONS[0], 'capabilities': {'tools': {}},
                'serverInfo': {'name': NAME, 'version': '1.0.0'},
                'instructions': 'List recipes before submitting. Submit one explicit task, then check job_status.'}
    if method == 'ping':
        return {}
    if method == 'tools/list':
        return {'tools': TOOLS}
    if method == 'tools/call':
        name = params.get('name')
        if not isinstance(name, str) or name not in TOOL_SCHEMAS:
            raise ProtocolError(-32602, 'Unknown tool')
        try:
            result = workbench.call(name, params.get('arguments', {}))
            return {'content': [{'type': 'text', 'text': json.dumps(result, ensure_ascii=False)}]}
        except ValueError as error:
            return {'content': [{'type': 'text', 'text': str(error)}], 'isError': True}
    raise ProtocolError(-32601, 'Method not found')


def serve(workbench):
    sys.stdout.reconfigure(encoding='utf-8', newline='\n')
    while line := sys.stdin.buffer.readline(262145):
        if len(line) > 262144:
            return
        identity = None
        try:
            try:
                message = json.loads(line)
            except (ValueError, UnicodeError):
                raise ProtocolError(-32700, 'Parse error') from None
            if not isinstance(message, dict) or message.get('jsonrpc') != '2.0' or not isinstance(message.get('method'), str):
                raise ProtocolError(-32600, 'Invalid request')
            if 'id' not in message:
                continue
            identity = message['id']
            params = message.get('params', {})
            if not isinstance(params, dict) or type(identity) not in (str, int):
                raise ProtocolError(-32602, 'Invalid params')
            reply = {'result': dispatch(workbench, message['method'], params)}
        except ProtocolError as error:
            reply = {'error': {'code': error.code, 'message': error.message}}
        except (OSError, TypeError, KeyError, ValueError):
            reply = {'error': {'code': -32603, 'message': 'Workbench returned an unexpected response.'}}
        print(json.dumps({'jsonrpc': '2.0', 'id': identity, **reply}, ensure_ascii=False), flush=True)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--port', type=int, default=19466)
    args = parser.parse_args()
    if not 0 < args.port < 65536:
        parser.error('Port must be between 1 and 65535.')
    serve(Workbench(args.port))


if __name__ == '__main__':
    main()
