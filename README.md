# 本地影视工作台 · 公开测试版

**0.3.7-beta.1 · Windows**。在 Windows 本机处理视频，支持人物抠像、改画幅和补帧，也可以连接自己的图像与视频生成引擎。

[下载 Windows 测试版 ZIP](https://github.com/laoxuaichirou/local-film-workbench/releases/download/v0.3.7-beta.1/local-film-workbench-0.3.7-beta.1.zip) · [提交试用反馈](https://github.com/laoxuaichirou/local-film-workbench/issues/new/choose)

## 操作界面

在左侧导入素材、选择配方和输出格式，在右侧预览素材、查看任务状态和下载成品。

![工作台实机界面，左侧导入素材和设置任务，右侧预览视频与下载结果](docs/screenshots/workbench-rooftop.png)

| 引擎设置 | 本机 MCP / API |
| :---: | :---: |
| <img src="docs/screenshots/engine-settings.png" alt="引擎设置实机界面，可配置 RunningHub AI、本地 ComfyUI 和贞贞 API" width="335"> | <img src="docs/screenshots/mcp-local-api.png" alt="本机 MCP / API 实机界面，含配置复制按钮和接口列表" width="335"> |
| 配置生成服务、检查连接和添加模型 | 复制 MCP 客户端配置，查看本机接口 |

## 快速试用

1. 解压后双击 **Start Workbench.cmd**。首次启动需要 [Python 3.11 或更新版本](https://www.python.org/downloads/windows/)及安装依赖所需的网络。依赖安装在当前文件夹的 `.venv`，工作台默认打开在 `http://127.0.0.1:19467/`。
2. 视频导入和本机处理需要 `ffmpeg.exe` 与 `ffprobe.exe` 可在 PATH 中找到。可从 [FFmpeg 下载页列出的 Windows 构建](https://ffmpeg.org/download.html#build-windows)安装，安装后重开启动窗口。
3. 点「载入测试片」，保留默认「本机 · 重新构图」，点「提交任务」。任务完成后可预览和下载。也可直接添加本机素材。

| 功能 | 使用条件 |
| --- | --- |
| 重新构图、普通缩放、运动补帧 | 本机 FFmpeg。重新构图支持居中裁切和全画面补边。 |
| 人物抠像、透明 WebM、灰度蒙版 | 可选模型与依赖，参见下方。 |
| 生成 | 在「引擎设置」配置自己的 RunningHub AI、贞贞 API、ComfyUI 或第三方 API。可选配方状态由服务连接和配置决定。 |
| 本机 MCP / API | 页面提供本机 stdio 配置、配方、素材和任务接口。客户端与工作台在同一台电脑运行。 |

## 引擎与邀请链接

- [RunningHub AI 站邀请链接](https://www.runninghub.ai?inviteCode=rh-v1394)
- [贞贞 API 邀请链接](https://api.seedance.nz/?s=TW7X)

上面两条是维护者的推广链接。已有账号可直接在引擎设置填写自己的 API Key。本机处理功能无需账户、邀请码或 API Key。调用云生成前请确认服务方价格和自己的额度。主动提交云任务时，该次选中的素材和提示词会由配置的引擎处理。

## 本机 MCP 与 API

从顶部「MCP / API」复制客户端配置，查看本机配方、素材和任务接口。

MCP 截图中的安装路径为示例。

## 效果案例

<details>
<summary>展开雨夜球场的抠像与竖屏裁切对照</summary>

| 16:9 原片 | 人物抠像 | 9:16 裁切 |
| :---: | :---: | :---: |
| <img src="docs/examples/rooftop-original.jpg" alt="雨夜球场的 16:9 原片帧" width="320"> | <img src="docs/examples/rooftop-foreground.jpg" alt="同一帧的人物抠像透明前景" width="320"> | <img src="docs/examples/rooftop-vertical.jpg" alt="同一帧居中裁切后的 9:16 输出" width="102"> |

三张图取自同一测试片的同一时刻。中间是可选 RVM 模型导出的透明 WebM，灰格标示透明区域。右侧是本机裁出的 720 × 1280 视频。测试片由 ImageGen 原创静帧制成。

</details>

## 可选人物抠像

启动一次后，在项目目录运行 `.venv\Scripts\python.exe -m pip install -r requirements-matting.txt`，再从 [RVM 官方 v1.0.0 发布页](https://github.com/PeterL1n/RobustVideoMatting/releases/tag/v1.0.0)获取 `rvm_mobilenetv3_fp32.onnx`，放入 `higgsfield-workbench/models/`。文件 SHA-256 为 `88d4531297118f595bf2fd60f6f566aec2e559393802d1f436c380f0cbbd2828`。以模型来源提供的授权条件为准。

## 报告问题

请在 GitHub Issues 中附上工作台版本、Windows 版本、复现步骤和实际结果。涉及引擎时注明引擎类型。可以用内置测试片复现，避免分享私人素材、密钥或运行数据。

本测试版涵盖上表的实际流程。生成服务需自行配置。模块和第三方依赖的许可记录见 [分发边界](DISTRIBUTION.md)。
