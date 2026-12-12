"""Interest-guided GitHub repository search from a local public graph.

Only personal repo basenames and descriptions contribute features. Expand terms
through bilingual concepts, then rank REST matches by lexical evidence. No
embedding service, model calls, or remote reads beyond trending.search_public.

For a query, 64% of the score comes from the strongest supporting profile seed
and 36% from overlap with the query. The seed contribution combines binary
concept cosine (65%) and inverse-document-frequency lexical cosine (35%),
with a bounded 12% boost for owned work. Repeated results keep all provenance
and take the strongest score. Upstream search is truncated by GitHub star rank,
while local relevance never uses a candidate's global star total.
"""

import csv
import math
import re
import unicodedata
from collections import Counter, defaultdict
from pathlib import Path
from urllib.parse import urlencode

try:
    from .trending import search_public
except ImportError:
    from trending import search_public


# family / canonical label / short public search / local aliases
# Only a concept that actually occurs in profile text activates its query.
_TERMS = [
    (
        "智能体",
        "编码助手",
        "coding agent",
        "coding agents?|coding assistants?|code agents?|agentic coding|编程助手|编程智能体|代码智能体",
    ),
    (
        "智能体",
        "多智能体",
        "multi-agent orchestration",
        "multi agents?|multiagent|agent orchestration|orchestrate agents|agent swarm|多智能体|智能体协作|智能体编排",
    ),
    (
        "智能体",
        "长期任务",
        "agent checkpoint",
        "checkpoint(?:ing)?|long horizon|durable task|task recovery|long running agent|long running task|断点|长程任务|长期任务|中断恢复",
    ),
    (
        "智能体",
        "智能体记忆",
        "agent memory",
        "agent memory|long term memory|memory for agents|persistent memory|memory|context management|智能体记忆|长期记忆|上下文管理",
    ),
    (
        "智能体",
        "工具与技能",
        "agent skills",
        "agent skills?|tool calling|skills?|model context protocol|mcp|工具调用|技能|插件协议",
    ),
    (
        "智能体",
        "界面操作",
        "computer use",
        "computer use|browser automation|gui agents?|web agents?|browser agents?|浏览器自动化|桌面自动化|界面智能体",
    ),
    (
        "评测",
        "智能体评估",
        "agent evaluation",
        "evaluat(?:e|es|ion|ions|ing)|evals?|benchmarks?|benchmarking|rubrics?|评测|评估体系|基准测试|验收标准",
    ),
    (
        "评测",
        "可观测性",
        "agent observability",
        "agent tracing|observability|trace analysis|execution trace|agent monitoring|可观测|失败轨迹|调用链|轨迹分析",
    ),
    (
        "协作",
        "工作区隔离",
        "git worktree",
        "worktrees?|git worktree|workspace isolation|工作树|工作区隔离|并行分支",
    ),
    (
        "协作",
        "代码审查",
        "code review",
        "pull requests?|code reviews?|patch review|代码审查|代码评审",
    ),
    (
        "语音",
        "语音识别",
        "speech recognition",
        "asr|speech recognition|speech to text|transcri(?:be|ber|bing|ption|ptions)|dictation|语音识别|语音转写|录音转文字|语音输入|听写",
    ),
    (
        "语音",
        "说话人分离",
        "speaker diarization",
        "speaker diarization|speaker diarisation|speaker aware|diarization|diarisation|说话人分离|说话人识别|声纹",
    ),
    (
        "语音",
        "语音合成",
        "speech synthesis",
        "tts|text to speech|speech synthesis|voice synthesis|语音生成|语音合成|文字转语音",
    ),
    (
        "职业",
        "简历工具",
        "resume builder",
        "resume builder|resume editor|resume generator|résumé|curriculum vitae|cv builder|简历|履历",
    ),
    (
        "职业",
        "岗位搜索",
        "job search",
        "job search|job board|job posting|jobs aggregator|recruitment|hiring|job hunting|招聘|求职|岗位搜索|人岗匹配",
    ),
    (
        "文档",
        "文档排版",
        "markdown pdf",
        "markdown|pdf generation|pdf export|typography|document layout|文档排版|排版|文档转换",
    ),
    (
        "研究",
        "科研自动化",
        "research agent",
        "research agent|scientific research|research assistant|scientific discovery|academic papers?|research papers?|scientific papers?|科研|学术|论文",
    ),
    (
        "研究",
        "数据标注",
        "data annotation",
        "data labeling|data annotation|synthetic data|dataset curation|数据标注|数据合成|合成数据|数据清洗",
    ),
    (
        "模型",
        "模型推理",
        "llm inference",
        "inference|llm serving|quantization|model serving|模型推理|大模型推理|量化推理|推理加速",
    ),
    (
        "模型",
        "后训练",
        "llm post training",
        "reinforcement learning|post training|fine tuning|finetuning|rlhf|reinforcement finetuning|模型微调|强化学习|后训练",
    ),
    (
        "检索",
        "知识检索",
        "retrieval augmented generation",
        "rag|retrieval augmented|knowledge retrieval|semantic search|vector search|检索增强|语义搜索|知识检索",
    ),
    (
        "发现",
        "开源发现",
        "github stars",
        "github stars?|starred repositories|repository discovery|repository recommendation|开源发现|开源推荐|仓库推荐",
    ),
    (
        "设计",
        "产品设计",
        "ui design",
        "design systems?|ui design|frontend design|interaction design|figma|user interface|用户界面|界面设计|设计系统|交互设计",
    ),
    (
        "创作",
        "视频制作",
        "video editor",
        "video editing|video editor|motion graphics|video generation|视频剪辑|视频生成|视频编辑|动效",
    ),
    (
        "创作",
        "图像生成",
        "image generation",
        "image generation|text to image|diffusion models?|图像生成|绘图|文生图",
    ),
    (
        "音频",
        "音乐制作",
        "music production",
        "synthesizers?|music generation|midi|music production|音乐生成|音乐制作|合成器",
    ),
    (
        "桌面",
        "桌面效率",
        "desktop productivity",
        "menu bar|desktop apps?|desktop productivity|clipboard|桌面应用|菜单栏|剪贴板",
    ),
    (
        "运维",
        "容器编排",
        "kubernetes operator",
        "kubernetes|k8s|container orchestration|容器编排",
    ),
    (
        "数据",
        "数据可视化",
        "data visualization",
        "data visualization|visual analytics|dashboards?|数据可视化|数据看板|数据分析",
    ),
    (
        "终端",
        "终端工具",
        "terminal emulator",
        "terminal emulator|terminal multiplexer|terminal ui|terminal user interface|终端模拟器|终端复用",
    ),
    (
        "教育",
        "语言学习",
        "language learning",
        "language learning|flashcards?|spaced repetition|语言学习|记忆卡片|间隔重复",
    ),
    (
        "游戏",
        "游戏引擎",
        "game engine",
        "game engine|game development|游戏开发|游戏引擎",
    ),
    (
        "科学",
        "天文观测",
        "astronomy",
        "astronomy|astrophotography|telescope|天文|望远镜",
    ),
    (
        "地图",
        "地理信息",
        "geospatial",
        "geospatial|geographic information|gis|地理信息|地理空间",
    ),
]
_CONCEPTS = {
    label: (
        family,
        query,
        re.compile(r"(?<![a-z0-9])(?:" + aliases + r")(?![a-z0-9])", re.I),
    )
    for family, label, query, aliases in _TERMS
}
_STOP = set(
    """and with into for from the all using that this open source free best
fast based simple full new your you but project repository projects support
supports built build tool tools local first file files server client platform
system framework library powered data app apps mac macos windows linux
command line cli run running model models coding agent agents llm llms gpt
use used easy one any can code api github com https www org web application
python typescript javascript rust docs demo example work make awesome list
high performance private public personal more new via out official cloud
long short every always before after without local first second third large
small around through into open only about based make does doing when while
than like easy fastest amazing simple best tools use should need fast
real time makes people world released latest release modern online available
features shared built project resources helps powered lets using backend
frontend training friendly files under tool agentic platform services
thing suite common designed over works both user users anyone simple easiest""".split()
)
_TOKEN = re.compile(r"[a-z][a-z0-9]{2,29}|[\u4e00-\u9fff]{2,8}")
_REPO = re.compile(r"[a-zA-Z0-9][a-zA-Z0-9-]{0,38}/[a-zA-Z0-9_.-]{1,100}")
_BASE = "https://github.com/"


def _yes(value):
    return str(value).casefold() in {"1", "true", "yes"}


def _features(text):
    text = unicodedata.normalize("NFKC", text).casefold()
    text = re.sub(r"https?://\S+", " ", text)
    text = re.sub(r"[\s._/-]+", " ", text)
    concepts = {k for k, (_, _, pattern) in _CONCEPTS.items() if pattern.search(text)}
    words = {w for w in _TOKEN.findall(text) if w not in _STOP}
    return concepts, words


def _profile(folder):
    seeds = []
    ids = set()
    names = set()
    owners = set()
    with (Path(folder) / "projects.csv").open(encoding="utf-8-sig", newline="") as f:
        reader = csv.DictReader(f)
        if not {"mine_owned", "mine_starred", "id", "name"}.issubset(
            reader.fieldnames or []
        ):
            raise ValueError(
                "Expected mewstellation projects.csv with personal ownership and Star markers"
            )
        for r in reader:
            owned = _yes(r["mine_owned"])
            starred = _yes(r["mine_starred"])
            if not (owned or starred):
                continue
            rid = str(r["id"])
            name = r["name"]
            if not _REPO.fullmatch(name):
                continue
            if owned:
                owners.add(name.split("/")[0].casefold())
            duplicate = rid in ids or name.casefold() in names
            ids.add(rid)
            names.add(name.casefold())
            if duplicate or _yes(r.get("fork")) or _yes(r.get("archived")):
                continue
            repo = name.split("/")[1]
            desc = r.get("description") or ""
            if not desc and repo.casefold() == name.split("/")[0].casefold():
                continue
            concepts, words = _features(repo + " " + desc)
            if not (concepts or words):
                continue
            seeds.append(
                dict(
                    name=name,
                    owned=owned,
                    starred=starred,
                    concepts=concepts,
                    words=words,
                    desc=desc,
                )
            )
    return seeds, ids, names, owners


def _plans(seeds, queries, cap):
    if isinstance(queries, str):
        queries = [queries]
    schedule = []
    seen = set()
    used = Counter()

    def add(q, label, family, anchor_set, source):
        key = q.casefold()
        if key in seen or len(schedule) >= cap:
            return
        seen.add(key)
        schedule.append(
            dict(
                query=q, concept=label, family=family, source=source, indices=anchor_set
            )
        )
        used[family] += 1

    for raw in queries or []:
        if (
            not isinstance(raw, str)
            or not raw.strip()
            or len(raw) > 220
            or any(ord(c) < 32 for c in raw)
        ):
            raise ValueError(
                "Each extra query must be a single line of 1–220 characters"
            )
        q = raw.strip()
        cats, words = _features(q)
        matching = {
            i for i, s in enumerate(seeds) if s["concepts"] & cats or s["words"] & words
        }
        label = next((k for k in _CONCEPTS if k in cats), "指定查询")
        add(
            q,
            label,
            _CONCEPTS[label][0] if label in _CONCEPTS else label,
            matching,
            "explicit",
        )

    by_concept = defaultdict(set)
    by_word = defaultdict(set)
    for i, s in enumerate(seeds):
        for c in s["concepts"]:
            by_concept[c].add(i)
        for w in s["words"]:
            by_word[w].add(i)

    # Diminishing returns favor distinct directions. Ownership signals first-hand work.
    def support(indices):
        owned = sum(seeds[i]["owned"] for i in indices)
        return 2.5 * math.log2(1 + owned) + math.log2(1 + len(indices))

    candidates = []
    for label, indices in by_concept.items():
        family, q, _ = _CONCEPTS[label]
        candidates.append((support(indices), q, label, family, indices, "concept"))
    # Long-tail fallback uses only short tokens from the public profile, never
    # whole descriptions or untrusted search qualifiers.
    for w, indices in by_word.items():
        if (len(indices) >= 2 and any(not seeds[i]["concepts"] for i in indices)) or (
            not by_concept and len(indices) == 1
        ):
            if (len(w) < 4 and w.isascii()) or w in {
                "not",
                "private",
                "fork",
                "public",
                "repo",
                "archived",
                "user",
            }:
                continue
            candidates.append(
                (0.38 * support(indices), w, w, "关键词", indices, "keyword")
            )
    while candidates and len(schedule) < cap:
        candidates.sort(key=lambda x: (-x[0] / (1 + used[x[3]]) ** 2, x[1]))
        _, q, label, family, indices, source = candidates.pop(0)
        if source == "keyword" and any(
            c[-1] != "keyword" and used[c[3]] == 0 for c in candidates
        ):
            continue
        add(q, label, family, indices, source)
    return schedule


def _similar(a, b, idf):
    shared = a & b
    if not shared:
        return 0.0
    weights = lambda values: sum(idf.get(x, 1.0) for x in sorted(values))
    return weights(shared) / math.sqrt(weights(a) * weights(b))


def _evidence(row, plan, seeds, idf):
    text = row["name"].split("/", 1)[1] + " " + (row.get("description") or "")
    cats, words = _features(text)
    qc, qw = _features(plan["query"])
    target = plan["concept"]
    if target in _CONCEPTS:
        qc.add(target)
    matches = []
    for i in sorted(plan["indices"]):
        sample = seeds[i]
        concepts = cats & sample["concepts"]
        overlap = words & sample["words"]
        sim = 0.65 * _similar(cats, sample["concepts"], {}) + 0.35 * _similar(
            words, sample["words"], idf
        )
        if sample["owned"]:
            sim = min(1.0, sim * 1.12)
        matches.append((sim, sample, concepts, overlap))
    matches.sort(key=lambda m: (-m[0], not m[1]["owned"], m[1]["name"].casefold()))
    refs = []
    for sim, sample, concepts, overlap in matches[:3]:
        refs.append(
            dict(
                name=sample["name"],
                url=_BASE + sample["name"],
                owned=sample["owned"],
                starred=sample["starred"],
                concepts=sorted(concepts),
                terms=sorted(overlap)[:8],
                similarity=round(sim, 5),
            )
        )
    anchor_sim = matches[0][0] if matches else 0
    query_match = (len(cats & qc) + len(words & qw)) / max(1, len(qc) + len(qw))
    score = 100 * (0.64 * anchor_sim + 0.36 * query_match)
    return dict(
        query=plan["query"],
        family=plan["family"],
        concept=target,
        anchors=[x["name"] for x in refs],
        anchor_details=refs,
        source_url=row.get("source_url") or _search_url(plan["query"]),
        source_rank=row.get("rank"),
        fetched_at=row.get("fetched_at"),
        matched_concepts=sorted(cats & qc),
        matched_terms=sorted(words & qw),
        anchor_similarity=round(anchor_sim, 5),
        query_overlap=round(query_match, 5),
        score=round(score, 5),
    )


def _search_url(query):
    return (
        _BASE
        + "search?"
        + urlencode(
            dict(
                type="repositories",
                q="is:public fork:false " + query,
                sort="stars",
                order="desc",
            )
        )
    )


def collect(folder, queries=None, max_queries=8, per_query=30):
    """Search public repositories. All query text is sent to GitHub.

    Extra public queries are attempted first, then automatic interest queries.
    Total requests are bounded by max_queries. A complete result refers only to
    planned top-k calls, not all repositories matching an interest.
    """
    if type(max_queries) is not int or max_queries < 1 or max_queries > 30:
        raise ValueError("max_queries must be 1–30")
    if type(per_query) is not int or not 1 <= per_query <= 100:
        raise ValueError("per_query must be 1–100")
    seeds, ids, names, owners = _profile(folder)
    if isinstance(queries, str):
        queries = [queries]
    elif queries is None:
        queries = []
    else:
        queries = list(queries)
    plans = _plans(seeds, queries, max_queries)
    frequencies = Counter(w for s in seeds for w in s["words"])
    idf = {w: 1 + math.log((len(seeds) + 1) / (n + 1)) for w, n in frequencies.items()}
    coverage = dict(
        method="bilingual concepts + IDF-weighted lexical similarity",
        seed_count=len(seeds),
        owned_seeds=sum(s["owned"] for s in seeds),
        starred_seeds=sum(s["starred"] for s in seeds),
        max_queries=max_queries,
        per_query=per_query,
        planned=len(plans),
        successful=0,
        queries=[],
        explicit_requested=len(queries),
        explicit_planned=sum(p["source"] == "explicit" for p in plans),
    )
    pool = {}
    skipped = Counter()
    stop = False
    for plan in plans:
        q = plan["query"]
        status = {k: v for k, v in plan.items() if k != "indices"}
        status.update(
            url=_search_url(q),
            ok=False,
            returned=0,
            eligible=0,
            anchor_count=len(plan["indices"]),
            anchors=[
                seeds[i]["name"]
                for i in sorted(
                    plan["indices"],
                    key=lambda i: (not seeds[i]["owned"], seeds[i]["name"]),
                )[:5]
            ],
        )
        coverage["queries"].append(status)
        if stop:
            status["error"] = "quota exhausted; not attempted"
            continue
        try:
            candidates = search_public(q, limit=per_query)
        except (RuntimeError, ValueError, OSError) as err:
            stop = bool(re.search("rate limit|quota|HTTP 429", str(err), re.I))
            status["error"] = (
                "search quota exhausted"
                if stop
                else type(err).__name__ + ": public search failed"
            )
            continue
        status.update(ok=True, returned=len(candidates))
        coverage["successful"] += 1
        for raw in candidates:
            name = raw.get("name") or ""
            if not _REPO.fullmatch(name) or not raw.get("id"):
                skipped["invalid"] += 1
                continue
            owner = name.split("/")[0]
            rid = str(raw["id"])
            if rid in ids or name.casefold() in names or owner.casefold() in owners:
                skipped["personal"] += 1
                continue
            if raw.get("private") or raw.get("visibility", "public") != "public":
                skipped["non_public"] += 1
                continue
            if raw.get("fork") is not False or raw.get("archived") is not False:
                skipped["archived_fork_or_unknown"] += 1
                continue
            status["eligible"] += 1
            item = pool.setdefault(
                rid,
                {
                    **raw,
                    "name": name,
                    "id": rid,
                    "owner": owner,
                    "source": "semantic",
                    "url": _BASE + name,
                    "owner_url": _BASE + owner,
                    "evidence": [],
                },
            )
            evidence = _evidence(raw, plan, seeds, idf)
            if not any(e["query"] == q for e in item["evidence"]):
                item["evidence"].append(evidence)
    for row in pool.values():
        row["evidence"].sort(key=lambda e: (-e["score"], e["query"]))
        row["score"] = row["evidence"][0]["score"]
        row["source_url"] = row["evidence"][0]["source_url"]
    rows = sorted(
        pool.values(),
        key=lambda r: (-r["score"], -len(r["evidence"]), r["name"].casefold()),
    )
    for i, row in enumerate(rows, 1):
        row["rank"] = i
    coverage.update(
        skipped=dict(skipped),
        unique=len(rows),
        failed=len(plans) - coverage["successful"],
        zero_lexical_support=sum(row["score"] == 0 for row in rows),
    )
    if not plans:
        coverage["reason"] = "no usable personal signals or explicit queries"
    return dict(
        rows=rows,
        coverage=coverage,
        complete=bool(plans) and coverage["successful"] == len(plans),
    )
