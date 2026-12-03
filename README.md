![:name](https://count.getloli.com/@astrbot_plugin_animewifex?name=astrbot_plugin_animewifex&theme=capoo-2&padding=7&offset=0&align=top&scale=1&pixelated=1&darkmode=auto)

# Aastrbot_plugin_animewifex

原插件：https://github.com/zgojin/astrbot_plugin_AW

在此基础上添加了几个功能，更改了数据目录，支持插件面板配置。

**本插件代码为AI生成，下面图床的也是。**

配套图床：https://github.com/monbed/wife

从GitHub获取：

如果你的BOT能够正常访问GitHub获取图片

图片服务器基础 URL填写：https://raw.githubusercontent.com/monbed/wife/main/

图片列表 URL填写：https://animewife.dpdns.org/list.txt

或者使用可以直连的反代（自行测试网络问题）如：

https://fastly.jsdelivr.net/gh/monbed/wife@main/

https://cdn.jsdmirror.com/gh/monbed/wife@main/

图片列表同上

也可以手动下载图片，放入AstrBot\data\plugin_data\astrbot_plugin_animewifex\img\wife目录。

## 指令 ##
- `老婆帮助` 显示所有命令帮助
- `抽老婆` 每天一次，随机抽一张二次元老婆
- `查老婆` 查看今日老婆 加@可以查看别人老婆（支持不@昵称匹配）
- `群老婆` 查看今天群里所有人的老婆，撞老婆的排在最前
- `老婆图鉴` 查看自己解锁过的老婆和收集进度，加@可以查看别人的；内容多时用 `老婆图鉴 2` 翻页
- `群老婆图鉴` 查看全群合计的收集进度和最近解锁
- `老婆排行` 查看本群图鉴榜、牛王榜、苦主榜；`老婆排行 图鉴`（或 `牛王`、`苦主`）只看一个榜的前十
- `牛老婆` @用户概率牛别人老婆（支持不@昵称匹配）
- `重置牛` 重置牛老婆次数，也可@用户重置别人的次数，失败禁言，AstrBot管理员权限不受限制。
- `切换ntr开关状态` 管理员命令，开启/关闭牛老婆功能
- `换老婆` 重新抽取老婆
- `重置换` 重置换老婆次数，其余同重置牛，与重置牛共享次数
- `交换老婆` @用户和对方交换老婆 
- `同意交换` @用户同意
- `拒绝交换` @用户拒绝
- `查看交换请求` 查看交换老婆请求

## 图鉴与排行 ##
- 图鉴按群分别记录，角色以「作品 + 角色名」为准，同一角色的不同图片只算一位。
- 抽老婆、换老婆、牛老婆成功、交换成功得到的老婆都会记入图鉴，第一次得到时会提示。
- 图鉴从 v2.1.0 开始记录，升级前抽到的老婆不会补录。
- 抽老婆或换老婆时，如果今天已有群友拥有同一个角色，会附带一句撞老婆提示，可在插件配置里关闭。
- 排行榜为累计数据：图鉴榜按收集数，牛王榜按牛成功次数，苦主榜按被牛次数。
- 图鉴数据保存在 AstrBot\data\plugin_data\astrbot_plugin_animewifex\profile 目录，每个群一个文件。
- 图鉴的思路参考了原插件的「老婆图鉴 / 群老婆图鉴」，这里改为文字展示，没有使用原插件的拼图代码。

更新日志见 [CHANGELOG.md](CHANGELOG.md)

## 相关
- [astrbot_plugin_AW](https://github.com/zgojin/astrbot_plugin_AW)
- [Astrbot](https://astrbot.app/)
