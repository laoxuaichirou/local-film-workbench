"""Local video recipes used by the workbench's normal generation queue."""

import importlib.util
import json
import math
import shutil
import subprocess
import tempfile
import time
from fractions import Fraction
from pathlib import Path

import app


MODEL = Path(__file__).resolve().parent / 'models' / 'rvm_mobilenetv3_fp32.onnx'
MIB = 1024 ** 2
PROCESS_FLAGS = getattr(subprocess, 'CREATE_NO_WINDOW', 0) | getattr(subprocess, 'BELOW_NORMAL_PRIORITY_CLASS', 0)


def options(label, english, default, values):
    return {'label': label, 'label_en': english, 'default': default,
            'options': [{'value': value, 'label': title, 'label_en': en} for value, title, en in values]}


QUALITY = options('输出画质', 'Resolution', 720, [(n, f'{n}p', f'{n}p') for n in (480, 720, 1080, 1440, 2160)])
RATIOS = ('9:16', '16:9', '1:1', '4:3', '3:4', '4:5', '21:9', '3:2', '2:3')


def recipe(operation, label, english, description, description_en, controls):
    controls = {name: {**setting, 'workspace': {'resolution': 'quality'}.get(name, name)} for name, setting in controls.items()}
    return {'id': f'cpu-{operation}', 'engine': 'cpu', 'label': label, 'label_en': english,
            'task_type': operation, 'output_kind': 'video', 'slots': {'video': True}, 'operation': operation,
            'requires_prompt': False, 'description': description, 'description_en': description_en, 'controls': controls}


PRESETS = (
    recipe('video-reframe', '本机 · 重新构图', 'Local · Reframe', '选画幅和居中裁切或补边，保留原声与时长。',
           'Choose an aspect ratio and use a centered crop or letterboxing. Keep sound and duration.', {
               'aspect_ratio': options('画幅', 'Aspect ratio', '9:16', [(v, v, v) for v in RATIOS]),
               'resolution': QUALITY,
               'framing': options('构图方式', 'Framing', 'crop', [('crop', '居中裁切', 'Center crop'), ('fit', '全画面补边', 'Fit with padding')]),
           }),
    recipe('video-upscale', '本机 · 视频缩放', 'Local · Resize video', 'Lanczos 缩放至目标短边。保留画幅、帧率和声音。',
           'Lanczos resize to the target short edge. Preserve the aspect ratio, frame rate and audio.', {'resolution': QUALITY}),
    recipe('video-fps-boost', '本机 · 运动补帧', 'Local · Frame interpolation', '用运动补偿插帧，保持原速。适用于不超过 60 秒、1080p 的视频。',
           'Use motion-compensated interpolation at the original speed. Supports up to 60 seconds at 1080p.', {
               'fps': options('目标帧率', 'Target frame rate', 48, [(n, f'{n} fps', f'{n} fps') for n in (30, 48, 60)]),
           }),
    recipe('video-remove-background', '本机 · 人像抠像', 'Local · Person matting', '人物为主的原片可导出透明 WebM 或灰度蒙版。支持 30 秒、1080p 以内。',
           'Export a transparent WebM or grayscale matte for a person. Supports up to 30 seconds at 1080p.', {
               'output_mode': options('输出格式', 'Output format', 'alpha', [('alpha', '透明视频（WebM）', 'Transparent video (WebM)'),
                                                                                ('mask', '灰度蒙版（MP4）', 'Grayscale matte (MP4)')]),
           }),
)


def check_tools(operation):
    if not all(shutil.which(name) for name in ('ffmpeg', 'ffprobe')):
        raise app.Problem('找不到 FFmpeg 或 FFprobe，请检查本机视频工具。', 503)
    if operation == 'video-remove-background' and (not MODEL.is_file() or any(
            importlib.util.find_spec(name) is None for name in ('numpy', 'onnxruntime'))):
        raise app.Problem('本机抠像模型或 ONNX Runtime 不可用。', 503)


def run(command, timeout=240):
    return subprocess.run(command, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                          check=True, timeout=timeout, creationflags=PROCESS_FLAGS).stdout


def probe(path):
    data = json.loads(run(['ffprobe', '-v', 'error', '-protocol_whitelist', 'file,pipe', '-select_streams', 'V:0',
                           '-show_entries', 'stream=width,height,avg_frame_rate,duration:stream_side_data=rotation:format=duration',
                           '-of', 'json', str(path)], 12))
    if not data.get('streams'):
        raise app.Problem('没有找到可处理的视频轨。', 422)
    video = data['streams'][0]
    duration = float(video.get('duration') or data['format']['duration'])
    raw_rate = video.get('avg_frame_rate')
    rate = Fraction(raw_rate) if raw_rate and raw_rate != '0/0' else Fraction(0)
    if not math.isfinite(duration) or not .1 <= duration <= 600 or not 2 <= video['width'] <= 8192 or not 2 <= video['height'] <= 8192:
        raise app.Problem('请选择 0.1–600 秒以内、尺寸有效的视频。', 422)
    rotation = next((side['rotation'] for side in video.get('side_data_list', []) if 'rotation' in side), 0)
    width, height = video['width'], video['height']
    if rotation % 180:
        width, height = height, width
    return width, height, duration, rate


def input_args(path):
    return ['ffmpeg', '-v', 'error', '-nostdin', '-protocol_whitelist', 'file,pipe', '-i', str(path)]


def reframe(params):
    x, y = map(int, params['aspect_ratio'].split(':'))
    unit = round(params['resolution'] / min(x, y) / 2) * 2
    width, height = x * unit, y * unit
    if params['framing'] == 'fit':
        return f'scale={width}:{height}:force_original_aspect_ratio=decrease:force_divisible_by=2:flags=lanczos,pad={width}:{height}:(ow-iw)/2:(oh-ih)/2'
    return f'scale={width}:{height}:force_original_aspect_ratio=increase:force_divisible_by=2:flags=lanczos,crop={width}:{height}'


def process_mp4(src, target, operation, params, metadata):
    width, height, duration, rate = metadata
    limit = []
    if operation == 'video-reframe':
        vf = reframe(params)
    elif operation == 'video-upscale':
        edge = params['resolution']
        vf = f"scale=w='if(gte(iw,ih),-2,{edge})':h='if(gte(iw,ih),{edge},-2)':flags=lanczos"
    else:
        if duration > 60 or min(width, height) > 1080 or max(width, height) > 1920:
            raise app.Problem('运动补帧支持 60 秒以内且不超过 1080p 的视频。', 422)
        if not 0 < rate < params['fps']:
            raise app.Problem('请选择高于原片帧率的目标帧率。', 422)
        vf = f"tpad=stop_mode=clone:stop_duration=0.25,minterpolate=fps={params['fps']}:mi_mode=mci:mc_mode=aobmc:me_mode=bidir:vsbmc=1"
        limit = ['-t', str(duration)]
    square_pixels = "scale=w='max(2,2*trunc(iw*if(gt(sar,0),sar,1)/2))':h='max(2,2*trunc(ih/2))',setsar=1"
    run([*input_args(src), '-map', '0:V:0', '-map', '0:a:0?', '-vf', square_pixels + ',' + vf + ',setsar=1',
         '-c:v', 'libx264', '-preset', 'veryfast', '-threads', '4', '-filter_threads', '4', '-pix_fmt', 'yuv420p',
         '-c:a', 'aac', *limit, '-movflags', '+faststart', str(target)])


def matte_video(src, target, params, metadata):
    import numpy as np
    import onnxruntime as ort

    width, height, duration, fps = metadata
    if not 1 <= fps <= 60 or duration > 30 or min(width, height) > 1080 or max(width, height) > 1920:
        raise app.Problem('人像抠像支持 30 秒、1080p、60 fps 以内的视频。', 422)
    use_alpha = params['output_mode'] == 'alpha'
    target = target.with_suffix('.webm') if use_alpha else target
    decoder = [*input_args(src),
               '-map', '0:V:0', '-vf', f'fps={fps}', '-t', str(duration), '-f', 'rawvideo', '-pix_fmt', 'rgb24', '-']
    encoder = ['ffmpeg', '-v', 'error', '-nostdin', '-f', 'rawvideo', '-pix_fmt', 'rgba' if use_alpha else 'gray',
               '-video_size', f'{width}x{height}', '-framerate', str(fps), '-i', '-']
    if use_alpha:
        encoder += ['-protocol_whitelist', 'file,pipe', '-i', str(src), '-map', '0:v:0', '-map', '1:a:0?',
                    '-c:v', 'libvpx-vp9', '-pix_fmt', 'yuva420p', '-deadline', 'good', '-cpu-used', '5',
                    '-crf', '24', '-b:v', '0', '-c:a', 'libopus', '-t', str(duration)]
    else:
        encoder += ['-c:v', 'libx264', '-preset', 'veryfast', '-pix_fmt', 'yuv420p', '-movflags', '+faststart']
    encoder += ['-threads', '4', str(target)]
    options_ort = ort.SessionOptions()
    options_ort.intra_op_num_threads = 4
    session = ort.InferenceSession(str(MODEL), sess_options=options_ort, providers=['CPUExecutionProvider'])
    states = [np.zeros((1, 1, 1, 1), dtype=np.float32) for _ in range(4)]
    ratio = np.array([min(1, 288 / min(width, height))], dtype=np.float32)
    frame_size = width * height * 3
    deadline = time.monotonic() + 240
    with subprocess.Popen(decoder, stdout=subprocess.PIPE, creationflags=PROCESS_FLAGS) as reader:
        with subprocess.Popen(encoder, stdin=subprocess.PIPE, creationflags=PROCESS_FLAGS) as writer:
            try:
                while raw := reader.stdout.read(frame_size):
                    if time.monotonic() >= deadline:
                        raise app.Problem('人像抠像超时，请缩短视频片段。', 422)
                    rgb = np.frombuffer(raw, np.uint8).reshape((height, width, 3))
                    inputs = {'src': np.ascontiguousarray(rgb.transpose(2, 0, 1)[None], dtype=np.float32) / 255,
                              'downsample_ratio': ratio, **{f'r{i}i': state for i, state in enumerate(states, 1)}}
                    foreground, alpha, *states = session.run(None, inputs)
                    pixels = np.concatenate([foreground, alpha], 1)[0].transpose(1, 2, 0) if use_alpha else alpha[0, 0]
                    writer.stdin.write(np.ascontiguousarray(np.clip(pixels * 255 + .5, 0, 255), dtype=np.uint8).tobytes())
                writer.stdin.close()
                if reader.wait(12) or writer.wait(45):
                    raise app.Problem('视频解码或透明结果编码未完成。', 422)
            finally:
                if reader.poll() is None:
                    reader.kill()
                if writer.poll() is None:
                    writer.kill()
    return target


def render(profile, source, params, spool):
    operation = profile['operation']
    check_tools(operation)
    with tempfile.TemporaryDirectory(prefix='video-', dir=spool) as directory:
        original = Path(directory) / ('input' + source.suffix)
        target = Path(directory) / 'output.mp4'
        try:
            shutil.copyfile(source, original)
            metadata = probe(original)
            if operation == 'video-remove-background':
                target = matte_video(original, target, params, metadata)
            else:
                process_mp4(original, target, operation, params, metadata)
            if not 0 < target.stat().st_size <= 100 * MIB:
                raise app.Problem('处理结果超过 100 MB，请缩短原片或降低输出分辨率。', 422)
            return target.read_bytes()
        except (subprocess.SubprocessError, OSError, ValueError, KeyError) as error:
            raise app.Problem('本机视频处理失败。请检查原视频能否正常播放，或降低输出分辨率。', 422) from error
