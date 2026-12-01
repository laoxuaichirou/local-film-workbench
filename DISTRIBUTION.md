# 分发边界

## 源码许可

本工作台的自有源码以 **GNU AGPL-3.0-only** 发布，完整文本见 `LICENSE`。分发本软件或其修改版应按许可证提供对应源码并保留版权和许可声明。修改后通过网络提供给用户使用的版本，应向这些用户提供对应源码。许可证允许符合条件的商业使用和再分发。 [AGPL-3.0 说明](https://choosealicense.com/licenses/agpl-3.0/)

## 发布清单

发布包收录独立工作台代码、引擎适配代码、启动文件、文档和程序生成的短诊断片。诊断片供测试构图、帧率和声音。

运行数据库、草稿、任务、日志、用户上传、API Key、本机配置、内部对标记录、原站截图与旧项目图像均在发布清单之外。未核对分发权的模型文件和素材由相应权利人提供授权。用自己的账号或自行部署引擎时，服务商条款适用于所调用的服务。

## 第三方依赖

| 依赖 | 来源和交付方式 |
| --- | --- |
| Python | 用户安装，详见 [Python 软件基金会许可](https://docs.python.org/3/license.html)。 |
| Pillow | 由 pip 安装，详见 [项目许可](https://github.com/python-pillow/Pillow/blob/main/LICENSE)。 |
| FFmpeg | 使用用户本机可执行文件，具体构建条件见 [FFmpeg 法律说明](https://ffmpeg.org/legal.html)。 |
| NumPy、ONNX Runtime | 可选抠像依赖，由 pip 安装。 [NumPy](https://github.com/numpy/numpy/blob/main/LICENSE.txt) · [ONNX Runtime](https://github.com/microsoft/onnxruntime/blob/main/LICENSE) |
| RVM | 第三方模型从作者发布页单独获取。 [RVM 上游许可](https://github.com/PeterL1n/RobustVideoMatting/blob/master/LICENSE) |

服务商名称用于标识兼容的接口。推广链接的存在不代表服务商参与维护此项目。
