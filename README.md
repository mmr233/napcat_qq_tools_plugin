# NapCat QQ 工具集插件

为 MaiBot 提供一组可直接工具调用的 NapCat HTTP API 封装，并支持在 MaiBot WebUI 中按工具逐项启用或关闭。

## 功能概览

- 账号与好友信息查询
- 群信息、群成员、历史消息查询
- 私聊与群聊文本、图片、文件、语音发送
- 私聊/群聊合并转发消息发送与读取
- 群管理、群公告、精华消息、群打卡
- 私聊文件与群文件管理
- 上下文自动补全 `group_id` / `user_id`
- WebUI 细粒度工具开关

## 目录结构

- `plugin.py`：插件主实现
- `_manifest.json`：插件清单
- `README.md`：插件说明文档
- `.gitignore`：忽略运行时生成文件

## 使用前提

1. 已安装并运行 MaiBot。
2. 已安装并运行 NapCat，且 HTTP API 可通过 `http://127.0.0.1:9999` 访问。
3. 如果 NapCat 设置了 Access Token，需要在插件配置里填写。

## 安装方式

将整个 `napcat_qq_tools_plugin` 目录放入 MaiBot 的 `plugins` 目录，然后在 WebUI 中启用插件。

## 配置说明

插件运行时配置由 MaiBot 根据 `config_schema` 自动生成，不需要手动创建或随仓库分发 `config.toml`。

生成后的核心配置项如下：

- `plugin.enabled`
  插件总开关。
- `connection.base_url`
  NapCat HTTP 地址，默认 `http://127.0.0.1:9999`。
- `connection.access_token`
  NapCat 鉴权令牌，可留空。
- `connection.timeout_seconds`
  单次 HTTP 请求超时时间。
- `behavior.auto_use_context_target`
  是否在当前 QQ 上下文中自动补全 `group_id` / `user_id`。
- `behavior.context_platform`
  允许自动补全的聊天平台名，默认 `qq`。
- `behavior.max_preview_items`
  列表类工具返回摘要的最大条数。
- `behavior.max_ban_duration_seconds`
  禁言最大允许时长。

## 文件来源说明

- 图片、文件、语音类工具支持 `http(s)://`、`file://`、`base64://` 等 NapCat 可识别来源。
- 插件会尝试把本地现有路径自动转换为 `file://` URI。
- 如果 NapCat 进程无法直接访问该本地路径，可以改用可下载的 `http(s)://` 地址。

## WebUI 工具分组

- `tools_account`
  账号状态、在线客户端、好友分组、好友备注、个性签名等。
- `tools_query`
  群信息、群成员、消息详情、合并转发读取、精华消息等。
- `tools_history`
  群历史消息、好友历史消息、最近联系人、已读标记。
- `tools_message`
  私聊/群聊消息发送、合并转发发送、撤回。
- `tools_media`
  图片、文件、语音、戳一戳。
- `tools_admin`
  群管理工具。
- `tools_request`
  好友申请、加群申请处理。
- `tools_group_files`
  私聊文件与群文件管理。
- `tools_group_advanced`
  退群、专属头衔、群打卡、精华消息、群公告。

## 合并转发工具说明

### 发送合并转发

`napcat_send_private_forward_message` 和 `napcat_send_group_forward_message` 使用 `messages_json` 参数。

支持两种格式：

1. 直接传 NapCat `messages` 数组
2. 传简写节点数组，插件会自动包装为 `node`

简写示例：

```json
[
  {
    "user_id": "123456789",
    "nickname": "小明",
    "content": "第一条转发内容"
  },
  {
    "user_id": "123456789",
    "nickname": "小明",
    "content": [
      {
        "type": "text",
        "data": {
          "text": "第二条转发内容"
        }
      }
    ]
  }
]
```

### 读取合并转发

`napcat_get_forward_message` 支持两种输入：

- 直接传转发资源 ID
- 传外层消息 `message_id`

如果传的是外层消息 ID，插件会先查询消息详情，再自动提取内部 `resid` 后重试。

## 上下文补全说明

当工具运行在 QQ 对话上下文中，且 `behavior.auto_use_context_target = true` 时：

- 群聊工具可省略 `group_id`
- 私聊工具可省略 `user_id`

跨会话或离线上下文调用时，建议显式传入目标参数。

## 已覆盖的主要工具类型

- 登录信息、运行状态、在线客户端
- 好友列表、好友分组、陌生人信息
- 群列表、群信息、群扩展信息、群成员信息
- 消息详情、历史消息、最近联系人、已读标记
- 私聊/群聊文本、图片、文件、语音
- 私聊/群聊合并转发
- 群禁言、管理员、群名片、群名、专属头衔、群打卡
- 精华消息、群公告
- 私聊文件上传/下载链接
- 群文件浏览、上传、删除、移动、重命名、转存

## 测试说明

本插件已在本地 MaiBot + NapCat HTTP 环境下进行过基础联调，重点验证了：

- 状态查询
- 群扩展信息查询
- `@全体成员` 剩余次数查询
- 私聊/群聊合并转发发送
- 合并转发内容读取
- 消息撤回

部分会直接修改账号资料或好友信息的工具，建议在正式使用前自行选择合适目标进行验证。

## 仓库使用建议

- 发布仓库根目录建议直接就是插件目录内容，仓库名与插件目录名保持一致：`napcat_qq_tools_plugin`
- 不要把运行时生成的 `config.toml` 一起提交
