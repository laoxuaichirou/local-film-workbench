"""Connect the local UI additions to the existing workspace's draft and media handlers."""

MEDIA = frozenset({
    'faultline-hero.png', 'faultline-cool.png', 'faultline-material.png',
    'dieyu-upscale-input.jpg', 'dieyu-upscale-result.png',
    'veyr-hero.png', 'veyr-glass.png', 'nami-source.png', 'nami-edit.png', 'tidal-archive.png', 'tidal-imagegen.png',
    'dieyu-hero.png',
})


REFERENCE_CONTROLS = '''  function referenceSourceControls(slot) {
    const key = workspaceKey(), epoch = requestEpoch, variant = variantKey(), mode = current.mode;
    const stillHere = () => workspaceKey() === key && epoch === requestEpoch && variantKey() === variant && current.mode === mode;
    const upload = async files => {
      const limit = slotLimit(slot);
      const remaining = limit === 1 ? 1 : Math.max(0, limit - slotAssets(slot).length);
      if (files.length > remaining) toast('Only files that fit the available reference slots will be added.');
      for (const file of files.slice(0, remaining)) {
        if (!stillHere()) break;
        await uploadFile(file, slot, stillHere);
      }
    };
    const target = window.WorkbenchExperience.referenceActions({slot, count: slotAssets(slot).length,
      limit: slotLimit(slot), onLibrary: () => openAssets(slot), onUpload: upload});
    target.uploadLocalFiles = upload;
    return target;
  }
'''


def workspace_source(raw, replace):
    text = raw.decode('utf-8')
    edits = [
        ("function mcp(){\n    tabs(body,CLIENTS", "function mcp(){\n    window.WorkbenchExperience.mountMcpConnection(body);\n    tabs(body,CLIENTS"),
        ('参考连接设计 · 本站 MCP 服务未接通。官方地址仅供参考，不代表本站服务；不自动安装或授权。',
         '本机 MCP 与第三方官网连接设置见下方。'),
        ("openSiteReference('API','Reference service integration and our local study capabilities are separate.','https://console.higgsfield.ai')",
         "openSiteReference('API','Local API and tools for the running workbench.','/api/workbench/integrations')"),
        ("const link=el('a','domain-button','Open reference website');link.href=url;",
         "const link=el('a','domain-button',title==='API'?window.WorkbenchExperience.localApiLink(): 'Open reference website');link.href=url;"),
        ("const intro=el('p','','This local study exposes media and draft endpoints. AI generation and customer authentication are not available.');const code=el('pre');code.textContent=JSON.stringify({base:location.origin,read_state:'GET /api/state',read_workspace:'GET /api/workspaces/{id}',save_workspace:'POST /api/workspaces/{id} with expected_revision',media_upload:'POST /api/media-upload',real_ai:false},null,2);dialog.append(intro,code);",
         "window.WorkbenchExperience.mountApiDetails(dialog);"),
        ("    const tool=findTool(id);if(!tool){toast('That tool is not in the captured catalog.');return;}\n    closeSiteSearch();",
         "    if(id==='site-account')id='site-discovery';\n    const tool=findTool(id);if(!tool){toast('That tool is not in the captured catalog.');return;}\n    closeSiteSearch();"),
        ('  function renderInput(slot){', REFERENCE_CONTROLS + '  function renderInput(slot){'),
        ("const selected=slotAssets(slot),asset=selected[0];", "const selected=slotAssets(slot),asset=selected[0];\n    const sources = referenceSourceControls(slot);"),
        ("if(selected.length<slotLimit(slot))list.append(btn('Add reference ('+selected.length+'/'+slotLimit(slot)+')',()=>openAssets(slot),'domain-button'));", ''),
        ("    }else{\n      const add=btn('',()=>openAssets(slot),'domain-upload');add.append(icon((slot.accept||'image').includes('video')?'video':'upload'),el('strong','',slot.placeholder||'Upload '+(slot.accept||'image').replaceAll(',', ' / ')),el('span','',slot.hint||'Upload file or select from your assets'));box.append(add);\n    }",
         '    }\n    box.append(sources);'),
        ("const file=event.dataTransfer.files[0];if(file)uploadFile(file,slot,true);", "const files=Array.from(event.dataTransfer.files);if(files.length)void sources.uploadLocalFiles(files);"),
        ("const plus=btn('+',()=>{if(slots[0])openAssets(slots[0]);else toast('This model uses text input.');},'image-composer-chip image-add');plus.setAttribute('aria-label','Add references');toolbar.append(plus);",
         "if(promptSpec && slots[0]) toolbar.append(referenceSourceControls(slots[0]));"),
        ("const slot=spec.inputs?.[0];if(slot)hero.append(btn(spec.layout==='character-training-upload'?'Prepare character photos':spec.layout==='moodboard-gallery'?'Build your moodboard':'＋ Upload Media',()=>['moodboard-gallery','character-training-upload'].includes(spec.layout)?goTrainingUpload():openAssets(slot),'domain-gallery-upload'));",
         "const slot=spec.inputs?.[0];if(slot){if(['moodboard-gallery','character-training-upload'].includes(spec.layout))hero.append(btn(spec.layout==='character-training-upload'?'Prepare character photos':'Build your moodboard',goTrainingUpload,'domain-gallery-upload'));else hero.append(referenceSourceControls(slot));}"),
        ("urlForAsset:mediaUrl,renderInput,renderField,", "urlForAsset:mediaUrl,renderInput,renderField,referenceSourceControls,"),
        ("    for(const field of spec.fields||[])fields.append(renderField(field));\n    const directions=spec.lightDirection||spec.specialControls?.lightDirection;",
         "    const wbRelight=spec.id==='image-relight';\n    if(wbRelight)fields.append(window.WorkbenchExperience.relightControls(current.fields,dirty));\n    else for(const field of spec.fields||[])fields.append(renderField(field));\n    const directions=!wbRelight&&(spec.lightDirection||spec.specialControls?.lightDirection);"),
        ('const use=async(blob,label,kind)=>{', 'const use=async(blob,label,kind,prompt)=>{'),
        ("slot,()=>!slotAssets(slot).length);", "slot,()=>!slotAssets(slot).length,prompt);"),
        ('async function uploadFile(file,slot,select){', 'async function uploadFile(file,slot,select,examplePrompt){'),
        ("putInput(slot,added);dirty();selectedTab='preview';assetsClose?.();render();",
         "putInput(slot,added);if(examplePrompt && !current.fields.prompt?.trim() && (formSpec().fields||[]).some(field=>field.id==='prompt')) current.fields.prompt=examplePrompt;dirty();selectedTab='preview';assetsClose?.();render();"),
        ("toast('示例已保存到素材库，当前输入已有素材。');", "toast('素材已保存到素材库，创作设置没有被覆盖。');"),
        ("input.placeholder=field.placeholder||'';input.maxLength", "input.placeholder=field.id==='prompt' && active.id==='video-seedance-2-5' ? (current.mode==='extend-video' ? 'Describe what happens next and what should stay consistent.' : 'Describe the subject, action, camera movement, and sound.') : (field.placeholder||'');input.maxLength"),
    ]
    for old, new in edits:
        text = replace(text, old, new)
    text = text.replace('Local files and saved results are separate. AI generation is not connected.', 'Choose media to bring it into your current workspace.')
    text = text.replace('本地素材与生成结果分开显示，真实 AI 生成尚未接入。', '选择素材后带回当前创作区。')
    text = text.replace('Live generation is off · Inputs stay saved locally', 'Choose an engine before submitting.')
    text = text.replace('Local design study · Live generation off', 'Draft saved on this device.')
    return text.encode('utf-8')


def cinema_source(raw, replace):
    text = raw.decode('utf-8')
    text = replace(text, 'renderInput,onChooseAsset,onChange', 'renderInput,referenceSourceControls,onChooseAsset,onChange')
    text = replace(text, "composer.append(b);}}", "if(referenceSourceControls){const group=node('div','wb-cinema-reference');group.append(b,referenceSourceControls(slot));composer.append(group);}else composer.append(b);}}")
    return text.encode('utf-8')
