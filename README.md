# 山东大学（威海）课堂回放音频批量下载器

通过学校统一认证登录，在命令行选课并批量保存已获准下载的课堂回放音频。每节默认生成一份 M4A，保留原始 AAC 音轨，也可以选择 MP3。

首次使用请先[安装依赖](#安装)。平台接口和测试范围详见[平台分析](docs/平台分析.md)和[实测与限制](docs/实测与限制.md)。

## 启动引导

Windows 用户可双击 **音频下载.cmd**。macOS 和 Windows 均可在项目目录激活虚拟环境后运行以下命令。

1. **账户登录**：使用已保存的登录，或重新打开学校统一认证；未登录/已过期时自动打开浏览器，由你手动完成。
2. **选择课程**：输入一门或多门课的序号，如 `1,3`、`1-3`；`a` 选择全部可见课程。
3. **选择回放范围**：全部、按序号选部分、按日期范围、每门课最近几节。
4. **保存设置**：M4A 或 MP3；回车采用默认保存目录。
5. **开始下载**：查看本次课程/回放数量后开始，显示进度；已完成的音频自动跳过。失败可直接重试，结束后可继续选其他课程。

选择部分回放时会先显示视频标题和日期，例如输入 `2,4-6` 只保存第 2、4、5、6 节的音频。输入 `q` 可退出序号选择。

也可以在终端运行：

```bash
python main.py
# 等同于：
python main.py wizard
```

以前的 `python main.py select` 现在也进入完整引导。详细操作例子见 [CLI 全流程](docs/CLI全流程.md)。

## 安装

从旧版升级时请先在虚拟环境中运行 `python -m pip install -r requirements.txt`。Windows 新增 `pywin32` 用于校验目录权限。请保留已有配置文件。

需要 Python 3.11+、FFmpeg（同时包含 `ffprobe`）、Chrome 或 Playwright Chromium。

macOS 安装示例：

```bash
brew install python ffmpeg
python3 -m venv .venv
source .venv/bin/activate
python -m pip install -r requirements.txt
cp config.example.toml config.toml
python main.py doctor
python main.py login
python main.py select
```

Windows 安装示例：

```powershell
python -m venv .venv
.\.venv\Scripts\python.exe -m pip install -r requirements.txt
Copy-Item config.example.toml config.toml
.\.venv\Scripts\python.exe main.py doctor
.\.venv\Scripts\python.exe main.py login
.\.venv\Scripts\python.exe main.py select
```

Windows 需自行安装 FFmpeg 并加入 PATH，或在 `config.toml` 中设置 `ffmpeg`、`ffprobe` 的绝对路径。源码包不附带本机虚拟环境、浏览器会话和 FFmpeg。

没有 Chrome 时：

```bash
python -m playwright install chromium
python main.py login --channel chromium
```

同时将 `config.toml` 的 `channel` 设为 `chromium`，便于以后重新认证。Windows 可使用 `--channel msedge`。

## 常用命令

命令中的 `TERM_ID`、`CLASS_ID`、`OTHER_ID`、`REPLAY_ID` 是占位符，请替换为当前账号列表返回的对应编号。

以下 `python` 指已经激活虚拟环境后的 Python；Windows 也可直接使用 `.\.venv\Scripts\python.exe`。

```bash
python main.py login                         # 手动 CAS 登录
python main.py logout                        # 仅清除本机登录状态
python main.py terms                         # 学期ID
python main.py courses                       # 账号在平台可见的课程目录
python main.py courses --term TERM_ID              # 指定学期
python main.py wizard                        # 登录、选课、选择全部/部分回放、保存音频
python main.py select                        # 兼容入口，同上
python main.py select --format mp3
python main.py videos --course-id CLASS_ID

python main.py download --video-id REPLAY_ID      # 一节课、一份音频
python main.py download --course-id CLASS_ID      # 一门课全部音频
python main.py download --course-id CLASS_ID --course-id OTHER_ID
python main.py download --all --term TERM_ID        # 可见目录中指定学期全部课程，逐节核验权限
python main.py download --course-id CLASS_ID --format mp3
python main.py download --course-id CLASS_ID --concurrency 2 --retries 3
python main.py status
```

详情页 `#/video-detail?id=CLASS_ID` 的 `id` 是**教学班 ID**。单节回放另有 `courseId`，例如：

```bash
python main.py download --url 'https://kdzdb.wh.sdu.edu.cn/jy-application-vod-he-ui/#/video-detail?id=CLASS_ID&courseId=REPLAY_ID'
```

只含 `id` 的 URL 会提示使用课程下载命令，避免把教学班误当成某一节。工具只分页读取服务端实际返回的目录和回放，不穷举 ID。

默认并发 1，允许 1–4。日期参数为 `YYYY-MM-DD`，含首尾当天。`--force` 重新处理指定输出格式；正常再次运行会通过文件长度和 SHA-256 检查后跳过已完成文件。失败后重跑原命令即可恢复，`--retries` 控制每个任务的自动重试次数。

## 输出、音质与流量

```text
downloads/
  课程名称__CLASS_ID/
    YYYY-MM-DD_课程名称__FIRST_ID.m4a
    YYYY-MM-DD_课程名称__REPLAY_ID.m4a
    metadata_FIRST_ID.audio.json
    metadata_REPLAY_ID.audio.json
```

文件名含真实日期、平台课程名和回放 ID，避免同日多节课重名。课程目录也附教学班 ID，避免同名课程覆盖。新写入的元数据以其所在目录为基准记录相对文件名。元数据仍含课程名、时间、编号和文件哈希，旧版还可能含绝对路径，请勿公开分享。

M4A 默认复制原始 AAC/ALAC 压缩音频，不提高或降低原录音的采样品质。MP3 需要转码，不能改善源音质。

目前没有观察到平台独立音频接口。工具读取真实 MP4 的索引和音轨分块，重建只含音频的容器，并用 FFmpeg 封装、修正源文件少量重复时间戳。远程提取不在磁盘保存完整视频。由于 MP4 音视频交错存储，为减少海量小请求会合并邻近读取，**网络流量仍可能较大**。已有本工具下载的本地原文件或 M4A 时会尽量复用。

遇到没有声音的画面会检查该节课其他获准访问的画面，最终每节只保存一份音频。指定 --view N 时，输出文件名会附加 _viewN，以免覆盖默认音源。

## 会话、诊断与恢复

- 登录通过平台自己发起的 `pass.sdu.edu.cn` CAS 流程，由你在独立浏览器中手动完成。无需把账号密码发给工具作者。
- 默认数据目录在 Windows 的 `%LOCALAPPDATA%\sdu-vod`、macOS 的 `~/Library/Application Support/sdu-vod` 或 Linux 的 `~/.local/state/sdu-vod`。不要将其放入共享、同步或版本控制目录。设置 `--home`、`SDU_VOD_HOME` 或 `config.toml` 中的 `home` 会改变数据目录，优先级从高到低。请用专用目录，已有目录权限过宽时会拒绝使用。
- `.sdu-vod-auth/` 内含专用浏览器配置和**明文登录凭据**。工具仅额外保存适用于点播请求的 Cookie 和必要认证头。Windows 核验所有者和访问控制列表，macOS/Linux 要求目录仅本人可访问。不要分享会话文件、浏览器配置、缓存、任务数据库、原始 HAR 或整个数据目录。
- 关闭专用浏览器后执行 `python main.py logout` 可清理本机登录凭据、专用浏览器配置和该配置的临时文件。使用过自定义目录时传入同一 `--home`。这会保留音频、缓存、诊断和下载记录，也不会注销学校服务器或日常浏览器中的会话。
- 旧版升级后需重新登录。若原配置仍有 `home = ".sdu-vod"`，任务数据库继续留在原处，新凭据放入系统默认数据目录。旧版会话不会自动导入或删除。在项目目录运行 `python main.py logout --legacy` 可单独清理旧版 `.sdu-vod/session.json` 和专用 `browser/`。其他自定义旧目录需要单独检查。旧诊断、旧元数据也不会自动改写。
- 课程目录展示并不等于可保存全部资源。下载前逐节核验 `verify` / `vodEnable`；401 要求重新登录，403 停止。发现 DRM/加密标记也停止。
- 失败和中断保留 `.part` / `.resume.json`。分块续传核验源 ETag/Last-Modified、MP4 索引哈希和已写入长度；来源改变时重新开始该音频。
- 正常 Ctrl+C 会保留检查点并释放队列锁。若进程被强制结束，确认没有下载进程后，可删除数据目录下的 `download.lock` 再运行原命令。

当平台改版或需要定位问题：

```bash
python main.py doctor
python main.py scout
python main.py diagnose --seconds 180
```

运行 `diagnose` 后打开课程目录和回放页面。新版 `diagnostics/network.redacted.json`（version 2）仅保留请求方法、已知路由、已知参数名、HTTP 状态和响应结构。未知路径、动态键、实际查询值、响应值和时间戳均不导出。普通登录不再自动导出诊断。分享前请确认版本并手动检查文件，`scout` 获取的原始公开资源也不应直接上传。

如果浏览器自动化受限，可在浏览器开发者工具 Network 勾选 Preserve log，重做上述流程并将 HAR 仅保存在自己电脑。HAR 即使标为 sanitized，也可能包含查询 Token、JSON 内认证字段和签名媒体地址；优先使用本项目的诊断结果，不直接分享原始 HAR。

## 测试和状态

```bash
python -m unittest discover -s tests -v
python -m pip check
```

先安装项目依赖（包括 `rich`）。测试使用标准库 unittest。`tests/fixtures/` 仅含人工构造的合成数据，接口结构参考实际观察。测试不会访问学校系统。

目前在 Windows 环境测试。macOS 尚未实机验证。音频引擎适配非分片、未加密的 MP4，尚不支持 HLS、DASH、分片 MP4 或 DRM。安装 FFmpeg 和 ffprobe 后，测试还会在临时目录生成短媒体，验证提取、并发、切换目录和 MP3 转码。测试无需学校账号或外网。


## 许可

项目自有代码采用 [MIT License](LICENSE)。本许可不涵盖课堂录音、视频、课件、平台素材、真实接口响应或其他第三方内容。请仅保存你有权访问并获准保存的资源。
