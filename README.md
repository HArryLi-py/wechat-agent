# WeChat Agent · 本机回复草稿

在 Mac 上按联系人和时段筛选消息，使用规则或可选模型生成回复草稿。

**本机原型 · 公开示例默认暂停并启用预演**

识别界面里的新消息后，先检查联系人范围、安静时段和去重规则。符合条件时生成草稿。公开示例的联系人列表为空，模型调用默认关闭。

## 从哪里开始

- [core.py](core.py) 消息筛选和规则判断。
- [agent.py](agent.py) 轮询、状态和回复流程。
- [config.example.json](config.example.json) 不含真实联系人与密钥的配置模板。

## 运行与验证

在 macOS 上使用 Python，先运行 `python3 -m unittest discover -s tests` 检查规则。本次 33 项测试通过。安装 requirements.txt 中的库后，复制示例到 config.json，仅在获授权的测试会话中预演。

## 当前边界

界面识别可能认错会话。启用发送前应逐条检查。配置外部模型后，消息内容可能发给该服务。仓库不含私人聊天、日志和真实配置。
