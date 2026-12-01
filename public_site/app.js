import {locale, openEngineSettings, referenceLabel} from '/workbench/settings.js';

const select = id => document.getElementById(id);
const feedback = select('feedback');
const form = select('request-form');
const recipeSelect = select('recipe');
const picker = select('library');
const terminal = new Set(['Success', 'Failed', 'Cancelled']);
const draftKey = 'local-film-workbench:form';
const retryKey = 'local-film-workbench:pending';
const memory = {assets: [], recipes: [], jobs: [], csrf: '', busy: false, preview: '', initializing: true};

function readLocal(key, fallback) {
  try { return JSON.parse(localStorage.getItem(key)) || fallback; } catch { return fallback; }
}

function node(tag, text, className) {
  const element = document.createElement(tag);
  if (text !== undefined) element.textContent = text;
  if (className) element.className = className;
  return element;
}

function button(text, run, primary = false) {
  const element = node('button', text, primary ? 'primary' : '');
  element.type = 'button';
  if (run) element.addEventListener('click', run);
  return element;
}

function statusLine(text) {
  const element = node('p', text, 'status');
  element.setAttribute('role', 'status');
  return element;
}

function notify(text, error = false) {
  feedback.textContent = text;
  feedback.classList.toggle('status-error', error);
}

function dialog(title) {
  const element = node('dialog');
  const header = node('header', undefined, 'dialog-head');
  header.append(node('h2', title), button(locale('关闭', 'Close'), () => element.close()));
  const content = node('div', undefined, 'dialog-body');
  element.append(header, content);
  document.body.append(element);
  element.addEventListener('close', () => element.remove(), {once: true});
  element.showModal();
  return {element, content, open: () => element.open, close: () => element.close()};
}

async function request(path, body) {
  const options = body === undefined ? {} : {method: 'POST', headers: {
    'Content-Type': 'application/json', 'X-CSRF-Token': memory.csrf,
  }, body: JSON.stringify(body)};
  const reply = await fetch(path, options);
  const data = await reply.json();
  if (!reply.ok) throw Object.assign(new Error(data.error || `HTTP ${reply.status}`), {status: reply.status});
  return data;
}

const draft = readLocal(draftKey, {recipe: '', values: {}, refs: {}, prompt: ''});
let pending = readLocal(retryKey, null);
const fieldNodes = new Map();
const refNodes = new Map();
const selectedRecipe = () => memory.recipes.find(row => row.id === recipeSelect.value);
const assetUrl = asset => '/media/' + encodeURIComponent(asset.id);
const assetName = asset => asset.display_name || asset.name;

function persistDraft() {
  localStorage.setItem(draftKey, JSON.stringify(draft));
}

function option(value, label) {
  const item = node('option', label);
  item.value = value;
  return item;
}

function field(label, input) {
  const wrapper = node('label', label, 'rb-field');
  input.setAttribute('aria-label', label);
  wrapper.append(input);
  return wrapper;
}

function updateSubmit() {
  const control = select('submit');
  control.disabled = memory.busy || memory.initializing || (!pending && !selectedRecipe()?.available);
  control.textContent = pending ? locale('核对或重试上次任务', 'Check or retry last request') : locale('提交任务', 'Submit task');
  form.noValidate = Boolean(pending);
}

function renderRecipes() {
  const previous = draft.recipe;
  recipeSelect.replaceChildren(...memory.recipes.map(recipe => option(recipe.id,
    locale(recipe.label, recipe.label_en || recipe.label) + (recipe.available ? '' : locale(' · 待配置', ' · setup needed')))));
  if (memory.recipes.some(recipe => recipe.id === previous)) recipeSelect.value = previous;
  else recipeSelect.value = memory.recipes.find(recipe => recipe.available)?.id || memory.recipes[0]?.id || '';
  renderForm();
}

function renderForm() {
  const recipe = selectedRecipe();
  const refs = select('references');
  const controls = select('controls');
  refs.replaceChildren(); controls.replaceChildren();
  refNodes.clear(); fieldNodes.clear();
  const note = select('recipe-note');
  const prompt = select('prompt');
  prompt.required = Boolean(recipe?.requires_prompt);
  prompt.value = draft.prompt || '';
  select('prompt-field').hidden = !prompt.required;
  updateSubmit();
  if (!recipe) return;
  note.textContent = recipe.available ? locale(recipe.description, recipe.description_en || recipe.description) :
    locale(recipe.unavailable_reason, recipe.unavailable_reason_en || recipe.unavailable_reason);
  for (const [role, required] of Object.entries(recipe.slots || {})) {
    const kind = role === 'mask' ? 'image' : role.replace(/[0-9]/g, '');
    const list = memory.assets.filter(asset => asset.kind === kind);
    const input = node('select');
    input.append(option('', locale('请选择', 'Select media')), ...list.map(asset => option(asset.id, assetName(asset))));
    const key = recipe.id + ':' + role;
    const selected = draft.refs[key];
    input.value = list.some(asset => asset.id === selected) ? selected : '';
    input.required = required;
    input.addEventListener('change', () => {
      draft.refs[key] = input.value;
      persistDraft();
      if (input.value) showPreview(input.value);
    });
    refNodes.set(role, input);
    refs.append(field(referenceLabel(role, required), input));
  }
  for (const [name, settings] of Object.entries(recipe.controls || {})) {
    const input = node('select');
    input.append(...settings.options.map(item => option(item.value, locale(item.label, item.label_en || item.label))));
    const key = recipe.id + ':' + name;
    input.value = settings.options.some(item => String(item.value) === draft.values[key]) ? draft.values[key] : String(settings.default);
    input.addEventListener('change', () => {draft.values[key] = input.value; persistDraft();});
    fieldNodes.set(name, {input, numeric: typeof settings.default === 'number'});
    controls.append(field(locale(settings.label, settings.label_en || settings.label), input));
  }
}

function showPreview(identity) {
  const asset = memory.assets.find(item => item.id === identity);
  const view = select('preview');
  memory.preview = asset?.id || '';
  picker.value = memory.preview;
  view.replaceChildren();
  view.classList.toggle('media', Boolean(asset));
  if (!asset) {
    view.textContent = locale('添加素材或载入测试片。', 'Add media or load the test clip.');
    return;
  }
  const item = node(asset.kind === 'image' ? 'img' : asset.kind);
  item.src = assetUrl(asset);
  if (asset.kind === 'image') item.alt = assetName(asset);
  else { item.controls = true; item.preload = 'metadata'; item.playsInline = true; }
  view.append(item);
}

function renderLibrary() {
  picker.replaceChildren(option('', locale('打开素材库', 'Open media library')),
    ...memory.assets.map(asset => option(asset.id, assetName(asset))));
  picker.setAttribute('aria-label', locale('素材库', 'Media library'));
  if (picker.value !== memory.preview) picker.value = memory.preview;
}

function traceJob(job) {
  const labels = {Queued: ['排队中', 'Queued'], Running: ['处理中', 'Running'], Success: ['已完成', 'Completed'],
    Failed: ['失败', 'Failed'], Cancelled: ['已取消', 'Cancelled'], Unknown: ['回执待核对', 'Confirmation pending']};
  return labels[job.status] ? locale(...labels[job.status]) : job.status;
}

function renderJobs() {
  const box = select('jobs');
  box.replaceChildren();
  for (const job of memory.jobs.slice(0, 12)) {
    const row = node('article', undefined, 'job');
    const text = node('div');
    text.append(node('strong', job.snapshot.actual_engine || locale('本机任务', 'Local task')), node('small', traceJob(job)));
    if (['Failed', 'Unknown'].includes(job.status) && job.message) text.append(node('p', job.message, 'muted'));
    const actions = node('div', undefined, 'job-actions');
    for (const asset of job.artifacts || []) {
      actions.append(button(locale('预览', 'Preview'), () => showPreview(asset.id)));
      const download = node('a', locale('下载', 'Download'), 'button');
      download.href = assetUrl(asset); download.download = asset.name;
      actions.append(download);
    }
    row.append(text, actions); box.append(row);
  }
  if (!memory.jobs.length) box.append(node('p', locale('暂无任务。', 'No tasks yet.'), 'muted'));
}

async function refreshJobs() {
  const jobs = await request('/api/generation/jobs');
  const recent = jobs[0]?.artifacts?.[0];
  const needsAssets = recent && !memory.assets.some(asset => asset.id === recent.id);
  memory.jobs = jobs;
  if (needsAssets) {
    memory.assets = (await request('/api/library')).assets;
    renderLibrary(); renderForm(); showPreview(recent.id);
  }
  renderJobs();
}

async function loadWorkspace() {
  const [recipes, library, jobs] = await Promise.all([request('/api/generation/capabilities'), request('/api/library'), request('/api/generation/jobs')]);
  Object.assign(memory, {recipes, assets: library.assets, jobs, initializing: false});
  renderRecipes(); renderLibrary(); showPreview(memory.preview); renderJobs();
}

function toBytes(blob) {
  return new Promise((resolve, reject) => {
    const reader = new FileReader();
    reader.onload = () => resolve(String(reader.result).split(',')[1]);
    reader.onerror = () => reject(new Error(locale('素材读取失败。', 'Could not read media.')));
    reader.readAsDataURL(blob);
  });
}

async function importFile(file) {
  if (!file || memory.busy) return;
  const kind = file.type.split('/')[0];
  if (!['image', 'video', 'audio'].includes(kind) || file.size > 100 * 1024 ** 2) {
    notify(locale('请选择 100 MB 以内的图片、视频或音频。', 'Choose an image, video or audio file up to 100 MB.'), true);
    return;
  }
  memory.busy = true; updateSubmit();
  notify(locale('正在导入素材…', 'Importing media…'));
  try {
    const reply = await request('/api/media-upload', {name: file.name, kind, data: await toBytes(file)});
    const asset = reply.asset || reply;
    memory.assets = (await request('/api/library')).assets;
    const recipe = selectedRecipe();
    const role = Object.keys(recipe?.slots || {}).find(item => item.replace(/[0-9]/g, '') === kind);
    if (role) { draft.refs[recipe.id + ':' + role] = asset.id; persistDraft(); }
    renderLibrary(); renderForm(); showPreview(asset.id);
    notify(locale('素材已导入。', 'Media imported.'));
  } catch (error) { notify(error.message, true); }
  finally { memory.busy = false; updateSubmit(); }
}

function writePending(value) {
  pending = value;
  if (pending) localStorage.setItem(retryKey, JSON.stringify(pending));
  else localStorage.removeItem(retryKey);
}

form.addEventListener('submit', async event => {
  event.preventDefault();
  if (memory.busy) return;
  memory.busy = true; updateSubmit();
  try {
    if (pending) {
      try {
        await request('/api/generation/requests/' + pending.idempotency_key);
        writePending(null); await refreshJobs();
        notify(locale('已找到原任务。', 'Original task found.'));
        return;
      } catch (error) { if (error.status !== 404) throw error; }
    } else {
      const recipe = selectedRecipe();
      if (!recipe?.available) return;
      const references = Object.fromEntries([...refNodes].filter(([, input]) => input.value).map(([role, input]) => [role, input.value]));
      const parameters = Object.fromEntries([...fieldNodes].map(([name, {input, numeric}]) => [name, numeric ? Number(input.value) : input.value]));
      writePending({capability_id: recipe.id, capability_revision: recipe.recipe_revision, references, parameters,
        prompt: recipe.requires_prompt ? select('prompt').value : '', idempotency_key: crypto.randomUUID(), origin_tool: recipe.task_type});
    }
    await request('/api/generation/jobs', pending);
    writePending(null);
    notify(locale('任务已提交。处理状态和结果会出现在右侧。', 'Task submitted. Look for status and results in the right panel.'));
    await refreshJobs();
  } catch (error) {
    if (error.status >= 400 && error.status < 500) writePending(null);
    notify(pending ? locale('提交回执未确认。再次点击会先核对原任务编号。', 'Submission was not confirmed. Click again to check the original request.') : error.message, true);
  } finally {memory.busy = false; updateSubmit();}
});

select('upload').addEventListener('change', event => {
  const file = event.target.files[0]; event.target.value = ''; void importFile(file);
});
select('sample').addEventListener('click', async () => {
  try {
    const response = await fetch('/sample.mp4');
    if (!response.ok) throw Error(locale('读取测试片失败。', 'Could not read the test clip.'));
    await importFile(new File([await response.blob()], 'diagnostic-clip.mp4', {type: 'video/mp4'}));
  } catch (error) {notify(error.message, true);}
});
picker.addEventListener('change', () => showPreview(picker.value));
recipeSelect.addEventListener('change', () => {draft.recipe = recipeSelect.value; persistDraft(); renderForm();});
select('prompt').addEventListener('input', () => {draft.prompt = select('prompt').value; persistDraft();});
select('refresh').addEventListener('click', () => refreshJobs().catch(error => notify(error.message, true)));
select('engines').addEventListener('click', () => openEngineSettings({request, button, dialog: title => {
  const modal = dialog(title);
  modal.element.addEventListener('close', () => loadWorkspace().catch(error => notify(error.message, true)));
  return modal;
}, node, statusLine}));
select('connections').addEventListener('click', async () => {
  const modal = dialog('MCP / API');
  try {
    const config = await request('/api/workbench/integrations');
    modal.content.append(node('p', locale('本机 MCP 使用 stdio。客户端和工作台在同一台电脑运行。', 'Local MCP uses stdio. Run the client and workbench on the same computer.')));
    const options = node('div', undefined, 'actions');
    const text = node('pre', config.mcp.codex_config);
    for (const [label, content] of [[locale('复制 Codex 配置', 'Copy Codex configuration'), config.mcp.codex_config],
      [locale('复制通用 MCP 配置', 'Copy generic MCP configuration'), JSON.stringify(config.mcp.config, null, 2)]]) {
      options.append(button(label, async () => {
        text.textContent = content;
        try {await navigator.clipboard.writeText(content); copied.textContent = locale('已复制。', 'Copied.');}
        catch {copied.textContent = locale('可直接复制下方配置。', 'Select and copy the configuration below.');}
      }));
    }
    const copied = statusLine('');
    modal.content.append(options, copied, text, node('h3', locale('本机 API', 'Local API')),
      node('pre', JSON.stringify(config.api, null, 2)));
  } catch (error) {modal.content.append(statusLine(error.message));}
});

function setLanguage(en) {
  document.documentElement.lang = en ? 'en' : 'zh-CN';
  document.title = locale('本地影视工作台', 'Local Film Workbench');
  select('language').textContent = en ? '中文' : 'EN';
  for (const element of document.querySelectorAll('[data-zh]')) element.textContent = en ? element.dataset.en : element.dataset.zh;
  renderRecipes(); renderLibrary(); if (!memory.preview) showPreview(''); renderJobs();
}

select('language').addEventListener('click', () => {
  const en = document.documentElement.lang !== 'en';
  localStorage.setItem('local-film-workbench:lang', en ? 'en' : 'zh');
  setLanguage(en);
});

setLanguage(localStorage.getItem('local-film-workbench:lang') === 'en');
request('/api/workbench/session').then(session => {memory.csrf = session.csrf; return loadWorkspace();})
  .catch(error => notify(error.message, true));
let polling = false;
setInterval(async () => {
  if (polling || memory.busy || !memory.jobs.some(job => !terminal.has(job.status))) return;
  polling = true;
  try {await refreshJobs();} catch { /* Keep the last confirmed state. */ } finally {polling = false;}
}, 2200);
