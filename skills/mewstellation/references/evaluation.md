# 对照与验证

SCRIPT 表示技能目录下的 scripts 绝对路径。GRAPH 是关系网目录，REPORT 是五路报告目录，通常两者相同。所有时点使用带时区的 ISO 8601。每次冻结另存新文件，日志和盲评仅放在私有工作区。

## 登记预测

先统一账号、观察日、目标 K 和已知项目。推荐质量比较默认以前 20 项、后续 30 天为准。已有完整报告可以复用，核查实际采集时间。普通 Agent 独立搜索时只给个人公开项目和兴趣，不得偷看五路榜单和未来标签。输出 JSON 对象，字段 root、captured_at、rows（按名次排序，每项 id、name、description、created）。模型精选仅可从有效候选中选，沿用 shortlist.py 导出的原文。不要把 Agent 写的推荐理由给盲评人。

```bash
python3 -B SCRIPT/evaluate.py freeze --discovery REPORT --base GRAPH --baseline agent=AGENT.json --baseline curated=PICKS.json --only five,curated,trending,agent --days 30 --k 20 --out SNAP.json
python3 -B SCRIPT/evaluate.py blind SNAP.json --out POOL.csv
```

- five 先保留自动精选顺序再按融合补足。curated 是 Agent 从该池核验后的精选。trending 交替合并 GitHub 日榜与周榜并去重。agent 是独立搜索。缺少某一榜单时，移除对应参数和 --only 中的名称并说明。省略 --only 可同时评测所有存在的分路和融合榜。
- 所有输入默认应在登记前 24 小时内。保留数据来源时间、账号与哈希。禁止把今天跑出的结果回填到历史。内容校验能发现文件改动，无法证明提供方填报的时间或当时是否实际展示。
- 将打乱顺序且隐藏来源和位置的 POOL.csv 交给独立评审。只给公开画像和统一标准。0 无关，1 仅领域相邻，2 可解决具体任务，3 能直接验证当前项目的关键决策。填写 grade 与实际评分时刻 at，保留原表的 ID 与名称。用 --rater self、human 或 model 区分身份。只有完整评分后才出正式相关性指标。

```bash
python3 -B SCRIPT/evaluate.py score SNAP.json --feedback SCORED.csv --rater model --out REVIEW
```

## 后续真实 Star

用户要求复查时，用原快照和同一 OBS 目录运行下列命令。只读目标账号预测后公开数据，按批追加最少必要字段并更新输出。无需重跑整张图。不会点 Star，不会写偏好，也不会设置定时任务。

```bash
python3 -B SCRIPT/check.py SNAP.json --user USER --out OBS
```

已有可信本人 Star 数据时可离线观察。每个 SNAP 单独一份 STORE。ISO 是实际采集时间，不能用今天的日期提高旧缓存的水位。

```bash
python3 -B SCRIPT/evaluate.py observe SNAP.json --stars NEW_GRAPH --observed-at ISO --out STORE
python3 -B SCRIPT/evaluate.py score SNAP.json --stars STORE --observed-at ISO --out RESULT
```

- 只计 (cutoff, end] 内新增本人 Star，剔除本人所有、已知项目和重复，按仓库 ID 优先。尽量多次观察，避免漏掉后来取消或转私有的记录。未观察到的取消收藏不可恢复，Star 不能证明由推荐引起。未成熟、缺少正例或首层记录不全的指标留空。
- 真实 Recall@K 分母为窗口内全部合格新收藏，含从未召回的项目。盲评 Recall 的分母为盲池中得分大于 0 的项目，不能等同真实召回。NDCG@K 对高分项目靠前给更高权重。新颖性以首层记录未出现为准，多样性使用有主题的项目两两不同类的比例，需一并报告可判定数。候选召回上限和最终前 K 命中分别衡量来源、排序。单用户单窗口不推断全站效果。
- 冻结后才发现错误，应记录问题，另起新批次重新登记。不得根据当期标签改榜后再用原标签宣布获胜。

## 缺乏完整历史快照时

```bash
python3 -B SCRIPT/archive_trending.py --observed-at ISO --days 30 --windows 3 --out HISTORY
python3 -B SCRIPT/backtest.py --base GRAPH --history HISTORY --observed-at ISO --days 30 --k 20 --out RETRO
```

ISO 不晚于本人真实 Star 快照（优先 scan.json 的 stars_as_of）。第一步只读第三方 GitHub Trending 归档，按截止时间锁定提交与无语言过滤日榜，查看 _audit/status.json。缺资料时说明并跳过。第二步只用带日期的本人和当前关注者公开记录重建当时可见的 Star 排序、共同兴趣加权排序及历史日榜。禁止使用今天的 Star 总数、后来的事件或描述排序。当前关注名单、取消收藏和改名都会引入偏差。它只用于探索，不能代替当时冻结的五路、独立 Agent 或真实曝光记录。
