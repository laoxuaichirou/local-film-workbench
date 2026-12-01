export function locale(zh, en) {
  return document.documentElement.lang === 'en' ? en : zh;
}

export function referenceLabel(role, required) {
  const [, kind, rank] = role.match(/^([a-z]+)(\d*)$/);
  const [zh, en] = {image: ['参考图', 'Reference image'], video: ['参考视频', 'Reference video'],
    audio: ['参考音频', 'Reference audio'], mask: ['蒙版', 'Mask']}[kind];
  const suffix = rank ? ' ' + rank : '';
  return locale(zh + suffix + (required ? '' : '（可选）'), en + suffix + (required ? '' : ' (optional)'));
}

const dedicatedVideo = new Set(['video-extend', 'video-genjutsu', 'video-relight', 'video-sdr-to-hdr',
  'video-depth-map', 'video-reframe', 'video-upscale', 'video-fps-boost', 'video-remove-background']);

export function isDedicatedVideo(tool) {
  return typeof tool === 'string' && dedicatedVideo.has(tool.replace(/-direct$/, ''));
}

export function missingRecipeReason(tool) {
  const reasons = {
    'video-genjutsu': ['需要支持动作迁移的专用视频配方。', 'This needs a dedicated motion-transfer recipe.'],
    'video-depth-map': ['需要完成视频深度模型的实跑验证。', 'This needs a verified video depth model.'],
    'video-sdr-to-hdr': ['需要可输出真正 HDR 视频的处理链。', 'This needs a pipeline that outputs verified HDR video.'],
    'video-relight': ['需要支持视频重新布光的配方。', 'This needs a video relighting recipe.'],
    'video-extend': ['需要支持接续原视频的配方。', 'This needs a recipe that can continue the source clip.'],
    'edit-video-form': ['需要支持提示词和原视频的编辑配方。', 'This needs a recipe that edits the source clip using a prompt.'],
  };
  const value = reasons[tool];
  return value ? locale(...value) : '';
}

export function matchesTool(tool, type) {
  if (!tool) return true;
  if (isDedicatedVideo(tool)) return type === tool.replace(/-direct$/, '');
  if (tool === 'cinema-studio' || tool === 'video-create' || tool.includes('draw-to-video')) return type === 'video-create';
  if (tool.includes('motion-control')) return type === 'motion-control' || type === 'video-create';
  if (tool.includes('upscale')) return type === 'image-upscale';
  if (tool.includes('edit-video') || tool === 'video-edit') return type === 'video-edit';
  if (tool.includes('inpaint') || tool.includes('image-edit') || tool.includes('edit-image') || tool.includes('draw-to-edit') || tool.includes('relight') || tool.includes('swap')) return type === 'image-edit';
  if (tool.includes('audio')) return type === 'audio-create';
  if (tool.startsWith('video-')) return type === 'video-create';
  return type === 'image-create';
}

const engines = {
  rh: ['RunningHub AI 站', 'RunningHub AI', '消费级 API · 自有工作流', 'Consumer API · saved workflows'],
  comfy: ['本地 ComfyUI', 'Local ComfyUI', '导入 API 格式工作流', 'Import executable workflow JSON'],
  zz: ['贞贞 API', 'ZhenZhen API', '异步图片和视频生成', 'Asynchronous image and video generation'],
  http: ['第三方 API', 'Custom API', '配置地址、请求和结果字段', 'Configure endpoint, request and response mapping']
};

const examples = {
  comfy: {id: 'comfy-image', engine: 'comfy', label: '本地 ComfyUI 工作流', label_en: 'Local ComfyUI workflow',
    task_type: 'image-create', output_kind: 'image', slots: {}, output_node: '', nodes: [], graph: {}},
  http: {id: 'custom-image', engine: 'http', label: '自定义文生图', label_en: 'Custom text to image', task_type: 'image-create',
    output_kind: 'image', slots: {}, base_url: 'https://api.example.com', requires_key: true,
    submit_path: '/v1/images/generations', body: {model: '${model}', prompt: '${prompt}', n: 1}, model: 'your-model',
    output_path: 'data.0.url', base64_path: 'data.0.b64_json', result_origins: []},
  zz: {id: 'zz-image', engine: 'zz', label: '贞贞图片模型', label_en: 'ZhenZhen image model', task_type: 'image-edit',
    output_kind: 'image', slots: {image: true}, model: 'qwen-image-2.1-turbo'},
  rh: {id: 'rh-image-upscale', engine: 'rh', label: 'RunningHub AI · H3 Image 高清放大',
    label_en: 'RunningHub AI · H3 Image upscale', task_type: 'image-upscale', output_kind: 'image', requires_prompt: false,
    slots: {image: true}, workflow_id: '', output_node: '', nodes: [{node: '', field: 'image', input: 'image'}]}
};

export async function openEngineSettings({request, dialog, button, node, statusLine}) {
  const view = dialog(locale('引擎设置', 'Engine settings'), true);
  view.content.classList.add('wb-engine-settings');
  const status = statusLine(locale('读取生成连接…', 'Loading connections…'));
  view.content.append(status);

  let configuration;
  try { configuration = await request('/api/workbench/settings'); }
  catch (error) { status.textContent = error.message; return; }
  if (!view.open()) return;

  function translated(tag, zh, en, cls) {
    const element = node(tag, locale(zh, en), cls);
    element.dataset.i18nIgnore = '';
    return element;
  }

  function input(label, value, kind = 'text') {
    const wrapper = node('label', label, 'rb-field');
    const field = node('input');
    field.type = kind;
    field.value = value;
    field.autocomplete = 'off';
    field.setAttribute('aria-label', label);
    wrapper.append(field);
    return {wrapper, field};
  }

  async function call(action, target = status) {
    try { return await action(); }
    catch (error) { target.textContent = error.message; return false; }
  }

  function keyRow(target, identity) {
    const credential = input('API Key', '', 'password');
    const badge = translated('span', configuration.keys[identity] ? '密钥已配置' : '需要时填写密钥',
      configuration.keys[identity] ? 'Key configured' : 'Add a key if required', 'wb-engine-status');
    credential.field.placeholder = configuration.keys[identity] ? '••••••••' : '';
    const save = button(locale('保存密钥', 'Save key'), () => saveKey(credential.field.value.trim()));
    save.disabled = true;
    credential.field.addEventListener('input', () => { save.disabled = !credential.field.value.trim(); });
    async function saveKey(value) {
      save.disabled = true;
      const result = await call(() => request('/api/workbench/key', {identity, key: value}));
      if (!result) { save.disabled = !credential.field.value.trim(); return; }
      configuration = result;
      status.textContent = locale('密钥设置已保存。', 'Credential settings saved.');
      render();
    }
    const actions = node('div', undefined, 'rb-actions');
    actions.append(save);
    if (configuration.keys[identity]) {
      actions.append(button(locale('清除密钥', 'Clear key'), () => saveKey('')));
    }
    target.append(badge, credential.wrapper, actions);
  }

  function checkCard(card, engine, id) {
    const result = statusLine('');
    const details = node('details');
    const resultText = node('pre');
    details.append(translated('summary', '连接详情', 'Connection details'), resultText);
    details.hidden = true;
    const test = button(locale('检查连接', 'Check connection'), async () => {
      test.disabled = true;
      result.textContent = locale('正在检查…', 'Checking…');
      const reply = await call(() => request('/api/workbench/check', {engine, profile: id}), result);
      if (reply) {
        result.textContent = locale('连接成功。', 'Connection verified.');
        resultText.textContent = JSON.stringify(reply, null, 2);
        details.hidden = !Object.keys(reply).length;
      }
      test.disabled = false;
    });
    card.append(test, result, details);
  }

  function shell(heading, subtitle) {
    const card = node('section', undefined, 'wb-engine-card');
    const headingNode = node('h3', heading);
    headingNode.dataset.i18nIgnore = '';
    card.append(headingNode, node('p', subtitle));
    return card;
  }

  function editProfile(engine, row) {
    const editor = dialog(locale('模型配置', 'Model profile'), true);
    editor.content.classList.add('wb-profile-editor');
    const contents = node('textarea');
    contents.spellcheck = false;
    contents.setAttribute('aria-label', locale('模型配置 JSON', 'Model profile JSON'));
    contents.value = JSON.stringify(row || examples[engine], null, 2);
    const response = statusLine('');
    const hint = {
      comfy: ['导入 ComfyUI 的 API JSON，然后填写保存节点 output_node 和输入映射 nodes。每条映射包含 node、field，以及 input 或 value。', 'Import executable ComfyUI JSON. Set output_node and map each input using node, field, and either input or value.'],
      rh: ['填写 AI 站工作流或 AI 应用 ID、输入节点字段及唯一保存节点。', 'Set the AI-site workflow or AI-app ID, input fields and one save node.'],
      zz: ['从连接详情复制模型 ID。可按需设置参考图位置、画幅或时长。', 'Copy a model ID from the connection catalogue. Configure reference slots, aspect ratio or duration as needed.'],
      http: ['支持同步文件或 JSON、异步任务查询和结果下载。可在请求里使用 ${prompt}、${model}、${image} 等字段。', 'Supports binary and JSON results, asynchronous polling and downloads. Use placeholders such as ${prompt}, ${model}, and ${image}.']
    }[engine];
    editor.content.append(translated('p', ...hint));
    if (engine === 'comfy') {
      const importer = input(locale('导入 ComfyUI API 工作流', 'Import ComfyUI API workflow'), '', 'file');
      importer.field.accept = '.json,application/json';
      importer.field.addEventListener('change', () => void call(async () => {
        const file = importer.field.files[0];
        if (!file || file.size > 4 * 1024 * 1024) throw Error(locale('请选择小于 4 MB 的 API JSON。', 'Choose an API JSON file under 4 MB.'));
        const next = JSON.parse(contents.value);
        const payload = JSON.parse(await file.text());
        next.graph = payload.prompt || payload;
        const output = Object.entries(next.graph).find(([, item]) => /^(SaveImage|SaveVideo|SaveAudio|VHS_VideoCombine)$/.test(item.class_type));
        if (output) next.output_node = output[0];
        const prompt = Object.entries(next.graph).find(([, item]) => /prompt|正向/i.test(item._meta?.title || '') && typeof item.inputs?.text === 'string');
        if (prompt && !next.nodes.some(item => item.input === 'prompt')) next.nodes.push({node: prompt[0], field: 'text', input: 'prompt'});
        contents.value = JSON.stringify(next, null, 2);
      }, response));
      editor.content.append(importer.wrapper);
    }
    const save = button(locale('保存模型', 'Save model'), async () => {
      save.disabled = true;
      const saved = await call(async () => {
        const next = JSON.parse(contents.value);
        const prior = configuration.profiles.filter(p => p.id !== row?.id);
        const existing = prior.find(p => p.id === next.id);
        if (existing) throw Error(locale('模型 ID 已存在。', 'The model ID already exists.'));
        return request('/api/workbench/settings', {comfy_url: configuration.comfy_url, profiles: [...prior, next]});
      }, response);
      if (saved) {
        configuration = saved;
        editor.close();
        status.textContent = locale('模型已保存。重新打开生成面板即可选用。', 'Model saved. Reopen generation to select it.');
        render();
      }
      save.disabled = false;
    }, true);
    editor.content.append(contents, save, response);
  }

  const cards = node('div', undefined, 'wb-engine-grid');
  view.content.append(cards);
  function render() {
    cards.replaceChildren();
    for (const [engine, [zh, en, desc, descEn]] of Object.entries(engines)) {
      const card = shell(locale(zh, en), locale(desc, descEn));
      const signupUrl = {rh: 'https://www.runninghub.ai?inviteCode=rh-v1394',
                         zz: 'https://api.seedance.nz/?s=TW7X'}[engine];
      if (signupUrl) {
        const signup = node('a', locale('注册或了解服务', 'Sign up or learn more'), 'wb-referral');
        signup.href = signupUrl;
        signup.target = '_blank';
        signup.rel = 'noopener noreferrer sponsored';
        card.append(signup, translated('p', '维护者推广链接。', 'Maintainer referral link.'));
      }
      if (engine === 'rh' || engine === 'zz') keyRow(card, engine);
      if (engine === 'comfy') {
        const address = input(locale('本机地址', 'Local server URL'), configuration.comfy_url, 'url');
        const save = button(locale('保存地址', 'Save address'), async () => {
          const next = await call(() => request('/api/workbench/settings', {comfy_url: address.field.value.trim(), profiles: configuration.profiles}));
          if (next) { configuration = next; status.textContent = locale('ComfyUI 地址已保存。', 'ComfyUI address saved.'); }
        });
        card.append(address.wrapper, save);
      }
      if (engine !== 'http') checkCard(card, engine);
      const rows = configuration.profiles.filter(row => row.engine === engine);
      for (const row of rows) {
        const block = node('div', undefined, 'wb-profile-row');
        block.append(button(locale(row.label, row.label_en), () => editProfile(engine, row)));
        if (engine === 'http') { keyRow(block, row.id); if (row.health_path) checkCard(block, engine, row.id); }
        card.append(block);
      }
      card.append(button(locale('添加模型', 'Add model'), () => editProfile(engine)));
      cards.append(card);
    }
    cards.append(shell(locale('云端镜像', 'Cloud image'), locale('优云智算等镜像做好后接入。', 'Cloud compute images are deferred.')));
  }
  status.textContent = '';
  render();
}
