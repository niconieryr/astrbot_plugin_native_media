# Native Media · 原生音视频

让当前 Gemini 主模型带着本轮的人设、历史和问题直接看视频、听音频。插件复用 AstrBot 的聊天请求，不调用独立分析模型，不取字幕，不发送群消息，也不主动唤醒机器人。

## 安装与兼容性

在 AstrBot 插件管理中用本仓库地址安装。验证环境为 AstrBot 4.30.5、Python 3.12、原生 Google GenAI 聊天供应商和 OneBot v11。需要系统路径中有 ffmpeg 和 ffprobe，编码器需包含 libx264、AAC 和 libmp3lame。使用 AstrBot 已有的 google-genai 和 aiohttp。中转服务需要支持带 inlineData 的原生 Gemini 请求，包含工具调用后的多模态用户消息。

通过 [AstrBot 插件接口](https://docs.astrbot.app/dev/star/plugin-new.html) 接入请求和工具。4.30.5 的通用消息类型不能直接表达视频，因此插件会临时包装所用 Gemini 实例的 _prepare_conversation、_query 和 _query_stream。退出时恢复自身安装的包装，不改核心文件。若接口签名不匹配，将跳过该供应商。升级 AstrBot 或使用同样包装这些方法的插件后请先测试。

## 使用

- 发送 QQ 视频或引用一条视频消息，按原来的唤醒方式问「前半段发生了什么」。可从合并转发中取第一条可读取的媒体。引用和转发依赖网关提供有效的消息段、消息查询权限和可下载的 QQ 链接。单次自动接收一个附件。普通 QQ 语音沿用 AstrBot 的语音输入。
- 追问「再看一下 12 到 16 秒，慢一点看清手里的东西」。主模型可用 native_media_review 指定编号、时间段和帧率。该工具只向模型提供内容。时间、语音和细节判断可能有误。
- 可选搭配 [Bili Relay 1.2.0+](https://github.com/niconieryr/astrbot_plugin_bili_relay)。用「分析视频 BV号 问题」「分析音频 BV号」或要求机器人搜索后观看。保留原点播和链接解析规则。
- 合作插件可用 context.get_registered_star("astrbot_plugin_native_media").star_cls 获取实例。模型工具内 await plugin.watch(event, path) 并原样返回凭条。命令在主模型被唤醒前用 await plugin.queue(event, loader) 注册异步加载器，loader 应调用 watch 并返回凭条。只传入插件自己管理的可信媒体文件，不向模型开放路径参数。一次工具响应批次只装入第一段。

## 配置、容量和隐私

WebUI 中 enabled 控制增强功能，groups 限定群，默认留空。qq_input 控制自动处理 QQ 附件。history 控制近期索引与重看，save_notes 控制媒体摘要。媒体未能读取时应重新发送，不能把摘要当作亲眼看到的细节。

1.1.0 起，配合 [安安酒馆](https://github.com/niconieryr/astrbot_plugin_tavern) 1.24.0 或更高版本的结构化回复时，插件复用最终工具摘要。每段实际载入的媒体按本轮顺序编号，只将对应标记内的描述写入当前会话的媒体索引。缺少有效标记时保留原记录，重看局部片段也会保留已有摘要。该功能不额外请求模型。独立运行或关闭结构化回复时沿用非流式回复末尾的摘要，显示前剥离。

初次自动加载默认最多 10 分钟，更长时先取前 8 分钟。小型兼容视频透传，首次观看由供应商决定采样。转码和重看默认 5 FPS，可调整 default_fps 和 max_fps。重看默认 180 秒，单次不超过 360 秒、1800 帧、24 FPS。FFmpeg 转码可能损失细节。单文件上限 200 MiB，每次内联默认 16 MiB（input_mb）。视频会占用上下文并产生模型费用，框架的文本预算无法精确计入附加媒体。

已接收的原媒体与索引保存在插件数据目录下，按机器人、会话来源和会话 ID 隔离。群共享会话内的群成员可请求重看。只把最近三条索引和已保存的摘要提供给同一会话，媒体上传至当前模型服务。归档默认上限 2048 MiB（cache_mb），超限优先清理较早的条目。关闭重看不会删除文件。需清空时停用插件并清理该插件数据目录。只处理有权使用的媒体。

## 测试

在与 AstrBot 匹配的隔离环境中设置独立 ASTRBOT_ROOT，运行 python -m unittest discover -s tests -v。测试使用 FFmpeg 合成内容及本地模拟 HTTP 接口，不连接 QQ 或真实模型。
