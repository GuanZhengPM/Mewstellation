<p align="center">
  <img src="assets/banner.svg" width="100%" alt="Mewstellation 喵星座，戴着橙色围巾的奶牛猫用望远镜看五颗星。">
</p>

<p align="center">
  <strong>发现那些你还不知道该怎么搜的开源项目。</strong>
</p>

<p align="center">
  <a href="README.md">English</a> · 简体中文 · <a href="#安装">安装</a> · <a href="#一次真实的发现">真实案例</a> · <a href="LICENSE">MIT</a>
</p>

**Mewstellation · 喵星座** 是给编程 Agent 用的 GitHub 发现技能。它会沿着你和关注的人点过的 Star，找到这些仓库的所有者，看看他们最近又发布或收藏了什么。每项推荐都说清楚发现路径、它与你手头工作的关系，以及一个可以动手验证的想法。

## 安装

需要 **Python 3.9+**、Git 和已登录 github.com 的 [GitHub CLI](https://cli.github.com/)。采集脚本只用 Python 标准库。用 `gh auth status` 查看当前账号，尚未登录时先运行 `gh auth login`。

```sh
gh repo clone GuanZhengPM/Mewstellation && python3 -B Mewstellation/tools/install.py
```

新开一个 Codex 会话，直接说下面这句话。

> $mewstellation 帮我找 6 个还没收藏的开源项目，讲讲你是怎么发现它们的。留两个位置给我平时接触不到的方向。

默认安装到 `$CODEX_HOME/skills` 或 `~/.codex/skills`。已下载源码的用户也可以在仓库根目录运行 `python3 -B tools/install.py --skills-dir PATH`，指定其他 Agent 的技能目录。已有不同版本时，安装器默认停止。在支持目录交换的 macOS 和 Linux 文件系统上，传入 `--upgrade` 可先保留备份再升级。

## 一次真实的发现

**从一个 JavaScript Promise 库出发，能找到什么多 Agent 协作工具？**

一次扫描中，关注列表里有人给 [es6-promise](https://github.com/stefanpenner/es6-promise) 点过 Star。顺着仓库所有者 [stefanpenner](https://github.com/stefanpenner) 这条线索，喵星座找到了他刚创建的 [git-mq](https://github.com/stefanpenner/git-mq)。它当时只有 92 颗 Star，在那轮扫描中仅通过这条路径进入候选。

对于负责验收多个 Agent 补丁的 [agent-merge](https://github.com/GuanZhengPM/agent-merge)，值得借鉴的是批量合并失败后的二分定位。可以在 8 个补丁里放入一个有问题的补丁，分别用逐个测试、整批失败后对半拆分两种策略，看看各自需要跑几次测试才能找出它。

发现路径来自公开记录。这个小实验是建议，收藏也不等于背书。

## 五颗星，五种找项目的方式

| 来源 | 能找到什么 |
| --- | --- |
| 关注的人 | 他们近期新建和收藏的项目，结合你自己的仓库与收藏判断兴趣 |
| 仓库所有者 | 你和关注的人收藏过哪些仓库，这些仓库的所有者最近又做了什么 |
| 共同收藏者 | 公开收藏与你有交集的人，以及他们最近发现的项目 |
| 项目内容 | 从公开的项目名和描述提炼中英文检索词，寻找解决相似问题的工具 |
| 圈外热门 | GitHub Trending 日榜、周榜，以及近 7 天和 30 天新建仓库中累计 Star 较多的项目 |

脚本合并重复仓库，过滤本人名下和已经收藏的项目。Agent 结合你正在做的事，阅读候选项目的公开说明并精选。每项都可以追溯到具体的收藏、作者动态、搜索词或榜单。

## 还可以这样问

- “我收藏过的项目里，哪些作者这周又发布了小而有用的工具？”
- “跳出关注圈，找一个能帮我验收长任务 Agent 的项目。”
- “第二个先跳过一周，第一个方向多给我推荐几个。”

反馈保存在本机，可以撤销。技能不会替你点 Star 或关注别人。

<details>
<summary>直接运行采集脚本</summary>

在仓库根目录运行以下命令，输出到新的私有目录。省略用户名时使用当前 GitHub 账号。

```sh
python3 -B skills/mewstellation/scripts/discover.py --daily --out "$HOME/.cache/mewstellation-reports/first"
```

`discovery.md` 是自动初筛结果，`evidence.jsonl` 保留逐仓依据。脚本负责收集和排序，Agent 负责阅读与复核。采集进度使用英文，部分报告和命令帮助使用中文。

首次扫描大型关系网可能耗时较长。进度写入标准错误流，完成的账号逐个保存。再次运行 `--daily` 会复用符合条件的缓存，关系网默认有效 24 小时，相同条件下的补充检索最多复用 6 小时。需要全量刷新时使用 `--force-refresh`。`--daily` 不创建定时任务。

退出码 3 表示部分来源缺失，可以先查看已有结果。退出码 2 表示参数、登录或必要数据存在问题。请勿对同一账号并发启动多轮采集。

</details>

<details>
<summary>数据范围、限制与开发</summary>

脚本请求 GitHub，保留公开记录。基于公开项目资料提炼的搜索词会发送给 GitHub。你使用的 Agent 可以读取报告。报告及本地缓存（`$XDG_CACHE_HOME/mewstellation` 或 `~/.cache/mewstellation`）可能含有完整的个人关系图和私有反馈，请勿提交到版本库。

仓库所有者可能是组织，公开收藏可能被取消，创建日期也无法证明仓库第一次公开的时间。共同兴趣与热度只提供发现线索。使用前请自行核实源代码与许可证。

运行 `python3 -B -m unittest discover -s tests` 执行离线测试。采集、反馈与评测的具体口径见 [技能说明](skills/mewstellation/SKILL.md)、[关系网说明](skills/mewstellation/references/graph.md) 和 [评测流程](skills/mewstellation/references/evaluation.md)。

</details>
