"""Release routes and the control inventory of the existing local tool catalogue."""

import json
from functools import lru_cache


CORE = {
    'site-discovery': 'home', 'site-asset-library': 'assets', 'studio-jobs': 'jobs',
    'studio-projects': 'projects', 'studio-cases': 'cases', 'studio-tools': 'tools',
    'studio-engines': 'engines', 'video-create': 'video', 'video-seedance-2-5': 'video',
    'image-create': 'image', 'image-upscale': 'upscale', 'image-nano-banana-pro-inpaint': 'edit',
    'video-edit': 'trim', 'video-extend': 'extend', 'motion-control': 'motion',
}

OFFICIAL = {
    'image': 'https://higgsfield.ai/creator-hub/help-center/getting-started/how-do-i-create-my-first-generation',
    'video': 'https://higgsfield.ai/creator-hub/help-center/getting-started/how-do-i-create-my-first-generation',
    'assets': 'https://higgsfield.ai/creator-hub/help-center/getting-started/whats-in-my-higgsfield-account',
    'upscale': 'https://higgsfield.ai/creator-hub/help-center/tools/how-do-i-use-upscale',
    'edit': 'https://higgsfield.ai/ai-video-editor',
    'extend': 'https://higgsfield.ai/ai-video-editor',
    'motion': 'https://higgsfield.ai/ai-video',
    'jobs': 'https://higgsfield.ai/creator-hub/help-center/troubleshooting/generation-is-stuck-or-failed',
    'projects': 'https://higgsfield.ai/creator-hub/help-center/tools/how-do-i-use-canvas',
}


def controls(tool):
    result = {}
    variants = [('', tool), *((item.get('label') or item.get('id'), item) for key in ('modes', 'models')
                             for item in tool.get(key, []) if isinstance(item, dict))]
    for variant, item in variants:
        for property_name in ('inputs', 'fields', 'complex_controls', 'directory', 'actions'):
            for field in item.get(property_name, []) or []:
                if not isinstance(field, dict) or not (field.get('id') or field.get('label')):
                    continue
                key = str(field.get('id') or field['label'])
                label = str(field.get('label') or field.get('title') or key)
                lane = field.get('type') or property_name
                entry = result.setdefault((key, label, lane), {'id': key, 'label': label, 'type': lane, 'variants': []})
                if variant and variant not in entry['variants']:
                    entry['variants'].append(variant)
    return list(result.values())


@lru_cache(maxsize=4)
def inventory(source):
    path = source / 'web/tool_catalog.json'
    catalog = json.loads(path.read_text('utf-8-sig'))
    registry = json.loads((source / 'design/site_workspace_registry.json').read_text('utf-8-sig'))
    tools = {}
    for tool in [*catalog['tools'], *registry.get('tools', [])]:
        if not isinstance(tool, dict) or not tool.get('id'):
            continue
        identity = tool['id']
        group = CORE.get(identity)
        data = controls(tool)
        row = {'id': identity, 'label': tool.get('label', identity), 'domain': tool.get('domain', 'site'),
               'layout': tool.get('layout'), 'description': tool.get('description', ''),
               'status': 'studio' if group else 'deferred' if identity == 'site-account' else 'classic',
               'control_count': len(data), 'controls': data, 'evidence': tool.get('evidence_status'),
               'official': OFFICIAL.get(group) or tool.get('source_url'),
               'workspace_id': tool.get('workspaceToolId') or identity,
               'default_model': tool.get('defaultModel'),
               'models': [m['id'] for m in tool.get('models', []) if isinstance(m, dict) and 'id' in m]}
        if identity not in tools or tools[identity]['control_count'] < row['control_count']:
            tools[identity] = row
    return tools
