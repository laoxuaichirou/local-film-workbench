import re
from pathlib import Path


def collect_comfy_outputs(history,prompt_id,output_node,kind):
    """Never select an unrelated diagnostic SaveImage merely because it is first."""
    output=history.get(prompt_id,{}).get('outputs',{}).get(str(output_node),{})
    found=[]
    for group in ('images','gifs','videos','audio'):
        for item in output.get(group,[]):
            name=item.get('filename','');folder=item.get('subfolder','')
            if not name or Path(name).name!=name or '/'in name or '\\'in name:
                raise ValueError('Unsafe output filename')
            if folder.startswith(('/','\\'))or '..'in re.split(r'[/\\]',folder)or ':'in folder:
                raise ValueError('Unsafe output subfolder')
            extension=Path(name).suffix.lower()
            actual='video'if extension in {'.mp4','.webm','.mov'}else'image'if extension in{'.png','.jpg','.jpeg','.webp'}else'audio'if extension in{'.wav','.mp3','.flac','.ogg'}else None
            if actual==kind:found.append({'filename':name,'subfolder':folder,'type':item.get('type','output'),'kind':actual})
    return found
