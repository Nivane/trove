"""Configuration loading and management.

Loads agent.yml (global config with credentials) and
.trove/config.yml (project-level config with whitelisted keys).
Resolves ${ENV_VAR} placeholders at load time.
"""

from __future__ import annotations

import math
import os
import re
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import yaml

from trove.core.errors import ConfigError
from trove.core.logging import get_logger
from trove.core.memory_config import MemoryConfig

logger = get_logger(__name__)

# ── Constants ────────────────────────────────────────────

ENV_VAR_PATTERN = re.compile(r"\$\{(\w+)\}")

# Keys allowed in project-level .trove/config.yml
PROJECT_CONFIG_WHITELIST = {
    "target",
    "default_datasource",
    "project_name",
    "scheduler",
}

# Config file search order
CONFIG_SEARCH_PATHS = [
    "./conf/agent.yml",
    "~/.trove/conf/agent.yml",
]


# ── Config Dataclasses ───────────────────────────────────


@dataclass
class ProviderConfig:
    """LLM Provider configuration."""

    name: str
    litellm_params: dict[str, Any] = field(default_factory=dict)


@dataclass
class TracingConfig:
    """Observability / tracing configuration."""

    # 缺省 True 的含义是**不抑制**,不是「强制开」:真正决定录不录的是 .env 里的
    # LANGFUSE_* 凭证(没人会误配),这个键的职责是**撤回** —— enabled: false 时
    # 即便凭证在也不录(不想把问句文本送出本机时,配置上必须真的拦得住)。
    #
    # 这个缺省必须与全局闸门 observability._suppressed 的缺省一致,否则「配置文件
    # 里没写 observability 段」会变成静默停录 —— 观测系统最坏的失败形态就是不报错
    # 地什么都不记。装了包只用 ~/.trove/conf/agent.yml 的用户正好落在这一档
    # (搜索顺序见 CONFIG_SEARCH_PATHS)。
    enabled: bool = True

    # 请求侧完整记录(``trove/tracing/run_record.py`` → ``RunRecordStore``):
    # 「模型看到什么、系统做了什么」的持久副本。与上面的 enabled 无关 ——
    # Langfuse 关掉时本地记录仍可开(事故复盘不依赖外部观测服务)。
    run_records: bool = True


@dataclass
class RetentionConfig:
    """会话保留策略(配额清理)。0 = 关闭对应机制。"""

    max_sessions_per_user: int = 100  # 每用户会话数配额;0 = 关闭配额清理
    active_grace_min: int = 10  # 最近有更新的会话豁免窗口(分钟)
    max_checkpoints_per_thread: int = 50  # 单线程 checkpoint 深度上限
    sweep_interval_hours: int = 24  # 周期清理间隔;<=0 = 关闭周期清理
    # 请求记录保留天数;0 = 永久保留(证据不因默认值悄悄消失)。
    run_record_retention_days: int = 30
    # run 级工具产物仓({home}/runs/<run>/artifacts)保留天数;0 = 永久保留。
    # 与 run 记录同一时钟、独立旋钮:产物是给 read_tool_output 回读的全文,
    # 体积远大于记录行,按 created_at 清理。挂同一 periodic sweep。
    artifact_retention_days: int = 30


@dataclass
class AuthzConfig:
    """执行前授权门(设计 §7.2)。

    ``table_enforcement``: 表级判定(A3)的档位。

    - ``enforce``(**默认**)—— 命中声明之外的表即拒绝。
    - ``warn`` —— 只记日志/metric,放行。**回退阀**:存量部署若确有声明外
      查询,显式写 ``authz.table_enforcement: warn`` 回到观察档。

    2026-10 从 warn 切到 enforce,依据不是「观察期结束」而是**静态核验**:
    用 A3 同源基准(``rls.declared_tables``)对三份 KB 的全部快径示例 SQL
    (demo 211 / financial 197 / mysql_fin 242,共 650 条)逐条 SQLGlot 比对,
    违规 0 条 —— 设计 §8.2 当初选 warn 是怕存量 grants 只到数据源级、直接
    enforce 会把**正常查询大面积 403**;核验表明按语义模型走的查询本来就
    都在声明内,403 面等于零。观察期数据从未存在(所有日志早于 authorizer
    落地),继续等一个不会到来的信号是纯粹的悬置。**三处默认值同源**
    (此处 dataclass / ``ConfigLoader`` 的 YAML 缺省 / ``_build_authorizer``
    的 getattr 兜底),改一处必须改三处。

    数据源级判定(A2)与「必须有主体」(A1)**不受这个开关影响**,恒为拒绝。
    读错这个开关只是让 A3 变宽,不会关掉鉴权。

    ``require_principal``: 执行路径缺主体时是否拒绝。**默认 true**,且不提供
    「缺主体就放行」的档位 —— 那正是 I2 要防的东西。本开关只影响**是否装配**
    强制点,供不接语义层的嵌入场景显式关掉整层;生产恒为 true。
    """

    table_enforcement: str = "enforce"
    require_principal: bool = True


@dataclass
class MaskingConfig:
    """字段级脱敏的部署配置(设计 §7.2)。

    ``enabled``: 是否装配脱敏节点。**默认 true** —— 与 ``authz.require_principal``
    同一个取向:默认值是「保护开着」。关掉它是嵌入场景的显式选择,不是省事的
    缺省。注意关掉只影响**这一步**,不改变任何声明(模型里的 ``mask`` 照旧
    解析、照旧序列化,重新打开即生效)。

    ``hash_salt_ref``: 部署级 salt 引用(``env:NAME``),模型级
    ``masking.hash_salt_ref`` 优先。两处都解析不出来而确有 ``hash`` 字段要应用
    → 拒绝执行(§10:不得降级为明文)。**这是引用不是值**:salt 走环境变量 /
    secrets,不进 YAML、不进 git 版本。
    """

    enabled: bool = True
    hash_salt_ref: str = ""


@dataclass
class EgressConfig:
    """LLM 数据出境治理(工具回喂 / 供应商白名单)。

    与 ``MaskingConfig`` 的分工:masking 管**交付给用户**的结果,egress 管
    **发给模型**的观测。两个接收方各有自己的开关 —— 关掉 masking 不等于
    允许把已声明 ``mask`` 的字段原文发给模型,因此 egress 脱敏**不读**
    ``masking.enabled``(只复用同一份 ``mask`` 声明与同一套掩码实现)。

    ``enabled``: 整层开关。默认 true,但**只作用于语义模型已声明 ``mask``
    的字段** —— 没有任何 ``mask`` 声明的部署在工具回喂口逐字节不变。

    ``redact_tool_results``: 是否在工具结果回喂模型前脱敏。默认 true。

    ``allow_providers``: 模型/provider 白名单。空 = 全部允许。匹配规则:
    含 ``/`` 的条目 = 精确模型名;不含 ``/`` 的条目 = provider 前缀;``*``
    全允许。约束的是 litellm **模型/provider 名**;``providers[].api_base``
    自定义端点仍是管理端的信任决定,不在此列。

    ``audit``: 每轮汇总写一条 ``llm.egress`` 审计(details 只含计数与
    字段名,不含值)。
    """

    enabled: bool = True
    redact_tool_results: bool = True
    allow_providers: list[str] = field(default_factory=list)
    audit: bool = True


@dataclass
class OidcConfig:
    """OIDC 授权码登录(SSO)的部署配置。

    **默认整体关闭** —— 未配置时无新路由、无登录按钮、无任何网络调用,
    本地密码登录逐字节不变。只有显式写 ``enabled: true`` 且配齐 issuer /
    client_id 的部署才会启用。

    ``client_secret_ref``: 只接受 ``env:NAME``(与 ``MaskingConfig.hash_salt_ref``
    同一条引用纪律)。**这是引用不是值** —— 客户端密钥走环境变量 / secrets,
    不进 YAML、不进 git、不进管理端可回显的配置面(因此本组**不**进
    ``SETTINGS_SCHEMA``)。

    ``redirect_uri``: 留空时按请求 base URL 推导 ``/v1/auth/oidc/callback``;
    显式配置时必须是 https(localhost / 127.0.0.1 例外)。

    ``role_map``: IdP group → 本地角色(``admin|analyst|user``)。多个命中取
    **最高权限**;无命中 → ``default_role``。映射只在登录时重算,不碰 grants。

    ``auto_provision``: 首次登录时自动建号(零 grants);关闭时未绑定身份一律
    拒绝(``not_provisioned``)。
    """

    enabled: bool = False
    issuer: str = ""
    client_id: str = ""
    client_secret_ref: str = ""
    redirect_uri: str = ""
    post_login_redirect: str = "/"
    scopes: str = "openid email profile"
    groups_claim: str = "groups"
    role_map: dict[str, str] = field(default_factory=dict)
    default_role: str = "user"
    auto_provision: bool = True


@dataclass
class BudgetConfig:
    """执行画像的成本轨(设计 §6.3 / §5.2)。

    与 ``explain_row_guard`` / ``explain_max_rows`` / ``explain_hard_max_rows``
    的关系:那三个键**已被本组取代**(留痕不删,见 ``load_config`` 的兼容读取),
    数值原封不动搬过来 —— 设计 §9.2 明说「现有软/硬上限的数值」不修改。

    取代的理由是那套键名把「守卫在做什么」写成了「用哪个手段做」:三档处置一直
    都在,只是第 1 档(EXPLAIN)有时拿不到依据,而拿不到时旧实现在放行。现在
    手段是可替换的(§5.2 降级链),配置该描述的是**阈值与方向**。

    ``on_unestimable``: 估算不可得时的方向。``degrade``(默认)—— 加 LIMIT
    降级执行 + 留痕;``reject`` —— 直接拒绝。设计 §8.3 C 选 degrade 的理由:
    过严的护栏会被绕过(用户去直连库),那连观测都没有了。
    """

    timeout_ms: int = 30_000
    soft_scan_rows: int = 50_000_000
    hard_scan_rows: int = 1_000_000_000
    #: 估算不可得时的保守预算(设计 §11 R2:默认 20GB 可能过松,上线后按
    #: estimated/scanned 的差值校准,逐步收紧)
    assume_max_scan_bytes: int = 20 * 1024**3
    on_unestimable: str = "degrade"


@dataclass
class EvalConfig:
    """离线评测回归门(**默认开**,与其余能力的默认关相反)。

    ``gate_enabled``: 唯一的开关。置 false 才跳过;本地手动跑
    scripts/eval_gate.py 不受它约束(除非显式 --ci)。

    **为什么默认值是 True**:本门跑在 CI/离线,零 LLM 零网络零数据库,
    误判的代价只是 CI 变红重跑一次。零成本的门没有理由默认关 —— 默认关
    的门等于没有门。留 False 的话,任何一处配置缺失(整段 ``eval:`` 被删、
    换机器、嵌进别的项目)都会让门**静默退回关闭**而没有任何信号;要关它
    就该是一次显式动作。

    ``questions_path`` / ``baseline_path``: 可复现基线产物(固定问题集 +
    基线结果)。由 scripts/build_eval_baseline.py 从 BIRD dev.json 重建,
    或(没有数据集时)复用已有问题集、只迁移结果。
    ``min_n``: 当前结果样本量下限(低于则数据不足,不判回归)。
    ``tolerances``: 单指标容差覆盖(同 eval_gate --tol)。
    """

    gate_enabled: bool = True
    questions_path: str = "eval/baseline/questions.jsonl"
    baseline_path: str = "eval/baseline/results.jsonl"
    min_n: int = 0
    tolerances: dict[str, str] = field(default_factory=dict)


@dataclass
class AttributionConfig:
    """Business-level attribution / root-cause analysis settings.

    ``enabled``: attribution intent must fire for any cost to be incurred;
    ordinary retrieval never touches the attribution node.
    ``max_hops``: drill-down depth cap (1 = dimension breakdown only,
    2 = drill into the top contributor for one more level).
    ``max_dimensions``: candidate-dimension cap in the attribution plan.
    ``probe_dimensions``: data-driven dimension pre-selection — probe each
        candidate dim (≥2) with both-period GROUP BY and pick the one with
        the largest Σ|delta| as the primary breakdown (LLM order no longer
        trusted blindly). Extra cost = (n_dims − 1) × 2 cheap queries.
    ``ratio_decomposition``: for ratio/rate metrics (AVG, A/B, SAFE_DIVIDE),
        decompose the overall change into within-group (rate) effect +
        composition (mix/structure) effect + interaction (shift-share), and
        attribute each group accordingly — instead of the wrong "additive"
        contribution math. Degrades to share attribution when either period
        has no data.
    """

    enabled: bool = True
    max_hops: int = 2
    max_dimensions: int = 3
    probe_dimensions: bool = True
    ratio_decomposition: bool = True


@dataclass
class AnalysisConfig:
    """分析服务(``trove/services/analysis/``)的扩展预算。

    attribution 老配置原样保留(零迁移);这里是**新增阶段**的开关与
    预算,只影响驱动器树,不改变老路径行为:
    ``driver_tree``: 指标表达式树的组件分解(Add/Sub 恒等式链上拆组件,
      乘除链只标 decomposable=False 不硬拆);关掉 = 只出维度分解表。
    ``max_components``: 树里可执行组件数上限(超出截断,degraded 记账)。
    ``max_queries``: 驱动器树阶段的双期查询预算上限(每期一条多度量
      SQL;超预算 → 树只留骨架 + degraded 记账,老跳不受影响)。
    ``series_grain``: 块序列(噪声带)的块粒度 day/week/month;留空(默认)
      = 序列阶段整体关闭,老路径逐字节不变 —— 与全仓「默认关」纪律一致。
    ``block_lookback``: 块序列回看的历史块数上限(分布样本量);不足
      ``stats.MIN_BLOCKS`` 时带退化为 degraded,渲染面如实标注。
    """

    driver_tree: bool = True
    max_components: int = 4
    max_queries: int = 12
    series_grain: str = ""
    block_lookback: int = 12


@dataclass
class AssetsConfig:
    """可信查询资产的台账配置(设计稿 §9.2 的 ``agent.assets.*``)。

    只管**统计**那一侧(``runs`` / ``p50_ms`` 落在独立库里)。治理字段
    (``owner`` / ``approved_by`` / ``status``)是资产属性、随 ``examples.yml``
    走 git,没有可配项;排序降权的阈值属于治理策略,不在这里。

    ``usage_enabled``: 落账总开关。默认**开** —— 统计是纯增量的旁路,
    失败也不进主链路(I2),关掉它就等于放弃了「哪些资产从没被用过」这个
    唯一能回答"该淘汰谁"的数据。

    ``events_retention_days``: 明细表保留期(天),``<=0`` = 不清理。分位数
    只能从明细算,但只增不减的表最后没人敢动。清理后 ``p50_ms`` 是**保留窗口
    内**的 p50,``runs`` 是终身计数、不随之回退。
    """

    usage_enabled: bool = True
    events_retention_days: int = 90


@dataclass
class DecisionConfig:
    """决策层配置(P2 —— 规则判定与判定历史 ``agent.decision.*``)。

    ``verdict_retention_days``: 判定历史(verdict store)的保留期,``<=0``
    = 不清理(**默认**)。与 ``memory.retention_days`` 同纪律 —— 判定记录是
    不可编辑的审计行,一条按时间自动消失的审计线,恰好会在有人来查它的
    时候不在。清理挂在既有 periodic sweep 上(``retention.sweep_interval_
    hours`` 关掉时它也不会跑,这是有意的:一个部署只会有一个清理节拍)。
    """

    verdict_retention_days: int = 0


@dataclass
class ScanConfig:
    """主动扫描配置(B6 —— ``agent.scan.*``)。

    ``hypotheses`` **默认 False**:定时扫描的成本面(每轮 = 规格里每个
    metric×dim 一次只读查询 + 可选一轮 LLM 假设),要让任务显式打开
    (``Job.scan_spec.hypotheses=true``);``interactive_hypotheses`` 默认
    True —— 交互侧(归因节点)本来就只在一次分析尾部花一到数次调用,
    默认开着才让「为什么」有下文;两个开关分开,是因为两种场景的成本
    与在场的读者都不同。

    其余字段是扫描的确定性预算:``max_queries``(单次扫描的查询上限,
    超出的单元记 ``unverifiable`` 而不是静默丢弃)、``top_k``(交付的
    超带发现上限,|z| 降序)、``lookback``/``k``(历史块数与噪声带宽)。
    """

    hypotheses: bool = False
    interactive_hypotheses: bool = True
    max_hypotheses: int = 3
    max_queries: int = 12
    top_k: int = 5
    lookback: int = 12
    k: float = 3.5


@dataclass
class ActionChannel:
    """外送通道(P3):命名通道 → URL/密钥。

    模板只写通道**名**(``target.channel``),URL 与密钥住在部署配置里 ——
    一份组织模板因此可以在不携带任何凭证的前提下被评审,而"这条模板发到
    哪里"是一个配置问题,不是内容问题。``secret`` 支持 ``${ENV_VAR}``
    (加载器对全配置递归解析),非空时以 ``Authorization: Bearer`` 外送。

    ``kind``:接收端的信封形态(``generic`` / ``slack`` / ``feishu`` /
    ``dingtalk`` / ``wecom``,见 ``services.im.shape.CHANNEL_KINDS``)。
    缺省 ``generic`` = payload 原样外送 —— 与没有塑形器时逐字节一致;
    未知 kind 在 dispatch 时是一条**失败的投递**(配置错,不重试)。
    """

    url: str = ""
    secret: str = ""
    kind: str = "generic"


@dataclass
class ActionConfig:
    """行动层配置(P3 —— 提案/审批/外送 ``agent.action.*``)。

    ``enabled`` **默认 False** —— 最保守的读法:关着的时候 propose 与
    dispatch 两个"往外走"的方向都被拒,审批/驳回/过期/回执与模板管理照常
    可用(可以先备好模板、清掉积压,再决定开不开外送)。

    ``approval_ttl_hours``:提案的审批时限,过期由 serve 的周期任务清收。
    ``max_payload_bytes``:渲染后 payload 的上限(创建模板时也会按它试渲染)。
    ``max_attempts``:同一条提案允许的外送尝试次数(失败后只能显式 retry)。

    **护栏(B5,默认全关 —— 老路径逐字节不变)**:

    - ``max_risk``:允许外送的提案风险上限(``low`` / ``medium`` / ``high``,
      默认 ``high`` = 不设限)。超限的 dispatch 在入口被拒,写 failed + 原因。
    - ``rate_limit``:同一通道每分钟的外送尝试上限(``0`` = 不设限)。
    - ``retry_backoff_base_s``:失败自动重试的首个等待秒数(``0`` = 不自动
      重试,默认)。``retry_backoff_factor`` / ``retry_backoff_max_s`` 是
      指数退避的倍增与上限;重试时点由 ``(attempts, 上次投递时刻)`` 纯派生,
      不落库、零新列。

    **闭环验收(B7,默认关 —— 老路径逐字节不变)**:

    - ``outcome_after_days``:提案外送满 N 天后做效果测量(``0`` = 不测,
      默认)。这是**延迟下限**,不是测量窗口本身 —— 测量窗口永远是规则
      自己的那个期间,由 verifier 在测量时按规则的时钟重算;这个旋钮只
      决定「什么时候开始看」。刻度是天,所以测量腿挂在小时级的周期
      sweep 上,不占 30 秒的 job tick。
    """

    enabled: bool = False
    channels: dict[str, ActionChannel] = field(default_factory=dict)
    approval_ttl_hours: int = 72
    max_payload_bytes: int = 8192
    max_attempts: int = 3
    max_risk: str = "high"
    rate_limit: int = 0
    retry_backoff_base_s: int = 0
    retry_backoff_factor: float = 2.0
    retry_backoff_max_s: int = 3600
    outcome_after_days: int = 0


@dataclass
class ExtensionsConfig:
    """扩展面治理开关(``agent.extensions.*`` —— 管理端可配,默认全开)。

    ``org_extensions_enabled`` 是**单个总开关**,只停「组织扩展」这一层:

    - org skills(``.trove/skills/``)的注入与 ``load_skill`` 广告;
    - validator 断言(``validators_for`` —— 结果域断言在 validate 节点运行);
    - 决策规则的**执行**(``DecisionService`` 评估入口;规则文件与编辑面照常)。

    **code skills(``trove/prompts/skills/``)/ KB / few-shots 一律不动** ——
    它们是随代码发布的产品默认,不是组织资产;一个停组织扩展的开关顺手
    把内置方法论也停了,「停用」与「功能破坏」就分不清了。

    停用的是**消费面**而不是写入面:停用期间管理员照常起草/确认/编辑,
    重新打开后下一问即生效(消费点每问现读,无缓存)。

    ``DecisionService`` 侧有额外一条响度纪律:停用中定时决策任务**报错**
    (「已停用」),绝不静默按零规则通过 —— 一个安静跑着的健康态与一个
    被关掉的判定,从运行记录上看必须不一样。
    """

    org_extensions_enabled: bool = True


@dataclass
class SubagentConfig:
    """受控子代理委派(``agent.subagent.*``,默认**关闭**)。

    ``enabled`` 缺省 False:打开后 gen_sql 的 agentic 注册表在
    standard/complex 档挂上闭集 ``task`` 工具,主代理可把只读调研
    (schema_explore / value_probe / sql_debug / plan_check)委派给独立
    上下文的子代理。委派会放大 LLM 调用量(一次 ``task`` = 一次完整
    子循环),所以必须显式打开;未打开时注册表逐字节保持旧样。

    预算护栏(轮数/墙钟/token)走 ``SubagentBudget`` 的模块缺省,
    不在这里重复配置——先只开放「开/关」一个旋钮,避免配置面先于
    真实需求膨胀。
    """

    enabled: bool = False


@dataclass
class ChangesConfig:
    """语义变更评审配置（``agent.semantic_changes.*``，设计 §5.1/§8.4）。

    ``sandbox_by_origin``：**开单即预跑沙箱验证**的来源集合。生效面只覆盖
    **经 ``open()`` 落快照**的变更（今天唯一入口是 ``origin="manual"``）——
    ``verify`` 需要 ``base/after`` 快照，而快照只在 ``open()`` 里写。包装
    路径（``draft_confirm`` / ``auto_apply``）直接构造记录、从不经
    ``open()``、也**不落快照**（设计 §5.2：唯一写盘点在 merge），因此在
    构造上无法被沙箱验证——把它们列进来是死配置（永远不会触发），
    唯一后果是让配置读起来像「开着验证」。默认空 = 不自动预跑（§8.4 的
    「手工开单默认不跑」）；要开单即预跑就显式设 ``["manual"]``。

    ``retain_staging_days``：``.staging/`` 快照保留天数，``<= 0`` = 不清理
    （与 assets/events_retention_days 同款语义；清理在 ``open()`` 时顺带做，
    不依赖调度器）。
    """

    sandbox_by_origin: list[str] = field(default_factory=list)
    retain_staging_days: int = 30


@dataclass
class AgentConfig:
    """Top-level agent configuration."""

    def __post_init__(self) -> None:
        # home 在此归一化为绝对路径。下游有多个消费者直接拿 Path(config.home)
        # 用(JobStore / MemoryService / 检索 indexer / trace store),而字面量
        # "~" 在 POSIX 里只是普通目录名 —— Path("~/.trove") 是**相对**路径,
        # 会相对 cwd 解析,于是从仓库根跑一次就在项目下建出 ./~/.trove/,
        # trace 与 run 日志静默写进那里(真家目录的 traces.jsonl 停在原地)。
        # 收在配置这一处,所有现有与未来的消费者同时免疫,不必逐个补 expanduser。
        self.home = str(Path(self.home).expanduser())

    home: str = "~/.trove"
    target: str = ""  # default model e.g. "openai/gpt-4o"
    model_fast: str = ""  # 快速档模型: simple/standard 复杂度走此模型(未配置 = 不分档,全走 target)
    # 起草档模型(A3):「起草/判定类」调用的统一便宜档 —— KB 建档注解与合成示例、
    # 拒绝扩展草稿、会话偏好抽取、意图判别/追问改写、图表判定这些**结构化短输出**
    # 调用走此模型(推理模型在这里是浪费,长思维链还会挤占 max_tokens)。空 = 关闭,
    # 全部调用逐字节回落今天行为(兼容安全带 = 与 model_for_node 逐格相同的表驱动
    # 断言)。node_models 仍最高优先 —— 降级不静默改变已按节点配置的部署。
    model_draft: str = ""
    # 每节点模型覆盖(按节点名,如 query_sketch/gen_sql/reflect/insights):优先于复杂度
    # 分档选模——query_sketch 用便宜模型、reflect 用强模型的典型配置。空 = 不覆盖。
    node_models: dict[str, str] = field(default_factory=dict)
    language: str = "zh"  # 交互语言: zh / en(不按问题语言自动检测)
    semantic_layer_path: str = ""  # OSSIE 语义层目录(相对项目根),空 = 关闭
    # KB 语义文件 git 版本管理(语义即代码):KB YAML 写操作(init/learn/草稿
    # 确认·驳回·自动应用/lesson 确认/删除)后自动 commit,git log 即审计历史。
    # best-effort:KB 不在 git 工作树内/无变更/失败 → 静默跳过,绝不影响写入。
    git_kb: bool = True
    date_parser: bool = True  # 时间解析节点:确定性规则解析相对时间(zh/en),未命中静默透传
    fast_path: bool = True  # 确定性模板快径:命中即跳过 query_sketch/生成/裁决
    reflect_skip: str = "simple"  # 规则全过后跳 LLM 裁决档位: simple / standard / all / off
    explain_semantics: bool = False  # 生成 SQL 后 LLM 说明语义(执行前展示给用户)
    hitl: bool = False  # 执行前人工确认(LangGraph interrupt; 需 checkpointer)
    insights: bool = False  # 执行后 LLM 基于结果生成洞察
    conclusion: bool = False  # 执行后 LLM 用一句话生成结论摘要(置于回答开头)
    # 结论数字核对(P7):结论生成后把其中的数字声明与查询结果做确定性核对
    # (零 LLM 零 I/O),报告落 state.conclusion_grounding。默认关:关闭时
    # 结论节点返回与旧形状完全一致。
    numeric_grounding: bool = False
    # token 流式输出(P6):结论节点改用 chat_stream 增量生成并经 run 级通道
    # 发布分片(供会话层转 answer_delta SSE);空流/失败降级 chat() 一次。
    # 默认关:关闭时旧 chat() 路径与事件序列逐字节不变。
    token_streaming: bool = False
    chart_llm: bool = False  # 图表 LLM 判定:是否画图 + 类型 + 维度/度量列(失败回退确定性推断)
    result_cache: bool = False  # 精确问题结果缓存(进程内存;命中直接返回已验证答案,跳过 HITL 确认)
    # 答案级置信度披露(设计 2026-09-30 §6.2):默认开。零成本(纯函数,不调模型、
    # 不查库),与 answer_source 一致 —— 那个没有开关。留开关是为了万一「数字
    # 诱导过度信任」被观测到时有急停手段;关掉 = **完整回退**到枚举披露形态
    # (不是「什么都不显示」),见 confidence.render_line 的分流。
    confidence_score: bool = True
    decompose_llm_judge: bool = True  # 多任务拆解 LLM 判断层:规则未命中但疑似多步时花一次 LLM 判断;false = 纯正则门控
    # 结果限制(管理台可配):答案表格单次展示行数 / 查询结果行数上限
    result_display_rows: int = 50
    result_max_rows: int = 1000
    # API 速率限制(进程内令牌桶,按 user):每分钟请求数 / 每日请求配额。
    # 0 = 关闭。防单用户耗尽 LLM 成本(见 trove/services/ratelimit.py)。
    api_rate_per_minute: int = 30
    api_daily_quota: int = 300
    # EXPLAIN 行数估算守卫(默认开):每次最终执行前 EXPLAIN 估算最重算子
    # 行数,按三档处置——
    #   est ≤ explain_max_rows:放行;
    #   explain_max_rows < est ≤ explain_hard_max_rows:打回 gen_sql 加
    #     LIMIT/收窄后重生成;
    #   est > explain_hard_max_rows:直接拒绝(不烧 LLM 重生成循环)。
    # fail-open(无法解析方言/EXPLAIN 失败 → 放行):本守卫是纵深防御的
    # 体验层,不是安全边界(真正的边界在数据库侧只读角色 + LIMIT/LEAST)。
    # 见 trove/services/sql/row_guard.py。
    explain_row_guard: bool = True
    explain_max_rows: int = 50_000_000
    explain_hard_max_rows: int = 1_000_000_000
    # Prompt caching:对支持显式断点的 provider(anthropic)在 system / 稳定前缀
    # / 工具定义上打 cache_control 断点;OpenAI 系自动缓存无需断点,其他
    # provider 由 gateway 剥掉断点(行为等价,只是没有缓存收益)。默认开——
    # 纯收益开关,provider 不支持时自动 no-op。
    prompt_caching: bool = True
    # 生成 agent 循环的**软**轮预算(绝对轮号,0/负 = 关):到达该轮后每轮
    # 追加一条"收尾"提示引导模型尽快 finish。软提示**不置 guard_hit** ——
    # 模型看提示后自己结束 = 模型结束的,不该被降级分支误判;硬护栏
    # (max_rounds/time/token)原样。本仓 conf/agent.yml 写 5(max_rounds=8)。
    gen_sql_soft_rounds: int = 0
    # 上下文预算覆盖(可空 = 用内置默认):gen prompt 可选块(few-shot/术语/
    # 教训/计划/历史)与 schema 段的 token 上限,按复杂度分档 simple/standard/
    # complex。配置时整体覆盖对应档位,未配置项回落内置默认。示例:
    #   context_budget_tokens: {simple: 1500, standard: 2500, complex: 8000}
    #   schema_budget_tokens:   {simple: 900,  standard: 1800, complex: 6000}
    # 200k/1m 窗口下可按模型窗口比例放大,而不是写死固定档位。
    context_budget_tokens: dict[str, int] = field(default_factory=dict)
    schema_budget_tokens: dict[str, int] = field(default_factory=dict)
    # 模型上下文窗口元数据覆盖(P3 窗口感知预算):模型 id(或裸名) → 窗口 token 数。
    # 内置常见模型表在 trove/workflow/window_budget.py;此处只覆盖内置表里没有
    # 或与部署实际不符的模型(自有网关/本地部署/量化版)。空 = 全走内置表+保守默认。
    model_context_lengths: dict[str, int] = field(default_factory=dict)
    # 记忆子系统配置(统一 memory facade):情景记忆/自动示例/偏好提取/
    # 自动晋升/画像注入等渐进开关。见 trove.core.memory_config.MemoryConfig。
    memory: MemoryConfig = field(default_factory=MemoryConfig)
    # 业务级归因/根因分析:为什么类问题的多跳下钻 + 贡献率 + 瀑布图。
    attribution: AttributionConfig = field(default_factory=AttributionConfig)
    # 分析服务扩展预算(驱动器树等;老 attribution 配置不动)。
    analysis: AnalysisConfig = field(default_factory=AnalysisConfig)
    # 决策层:判定历史保留期等。见 DecisionConfig(默认不清理)。
    decision: DecisionConfig = field(default_factory=DecisionConfig)
    # 主动扫描(B6):定时扫描的假设开关(默认关)+ 交互侧假设(默认开)+
    # 预算。见 ScanConfig。
    scan: ScanConfig = field(default_factory=ScanConfig)
    semantic_changes: ChangesConfig = field(default_factory=ChangesConfig)
    # 行动层:提案/审批/外送(默认关闭)。见 ActionConfig。
    action: ActionConfig = field(default_factory=ActionConfig)
    # 扩展面治理:组织扩展(org skills / validator / 决策规则执行)总开关,
    # 默认开。见 ExtensionsConfig。
    extensions: ExtensionsConfig = field(default_factory=ExtensionsConfig)
    # 受控子代理委派:默认关闭。见 SubagentConfig。
    subagent: SubagentConfig = field(default_factory=SubagentConfig)
    # 离线评测回归门配置(opt-in;默认不进 CI)。见 EvalConfig。
    eval: EvalConfig = field(default_factory=EvalConfig)
    # 执行前授权门:表级判定的档位 + 是否要求主体。见 AuthzConfig(默认 warn)。
    authz: AuthzConfig = field(default_factory=AuthzConfig)
    # 字段级脱敏:开关 + 部署级 salt 引用。见 MaskingConfig(默认开)。
    masking: MaskingConfig = field(default_factory=MaskingConfig)
    # LLM 数据出境治理:工具回喂脱敏 + provider 白名单。见 EgressConfig。
    egress: EgressConfig = field(default_factory=EgressConfig)
    # OIDC SSO(默认关闭;部署级安全配置,不进管理端可热改的 SETTINGS_SCHEMA)。
    oidc: OidcConfig = field(default_factory=OidcConfig)
    # 执行画像的成本轨:阈值 + 估算不可得时的方向。见 BudgetConfig。
    budget: BudgetConfig = field(default_factory=BudgetConfig)
    # 可信查询资产的**统计**侧(台账库的位置与保留期)。见 AssetsConfig。
    # 治理字段本身没有可配项 —— 它们是资产属性,随 examples.yml 走 git。
    assets: AssetsConfig = field(default_factory=AssetsConfig)
    providers: list[ProviderConfig] = field(default_factory=list)
    tracing: TracingConfig = field(default_factory=TracingConfig)
    retention: RetentionConfig = field(default_factory=RetentionConfig)
    # 定时任务调度 tick 轮询间隔(秒);serve 内置后台 tick 用。<=0 = 关闭内置调度。
    scheduler_poll_seconds: int = 30
    raw: dict[str, Any] = field(default_factory=dict)

    def model_for(self, complexity: str) -> str:
        """复杂度分档选模: simple/standard → model_fast(未配置 → target);complex 及未知 → target。

        复杂度分级(grade_complexity)驱动的降本开关:简单查询不需要推理模型。
        """
        if self.model_fast and complexity in ("simple", "standard"):
            return self.model_fast
        return self.target or "openai/gpt-4o"

    def model_for_node(self, node: str, complexity: str) -> str:
        """每节点模型覆盖(优先) → 复杂度分档选模。

        ``node_models`` 里给某节点(query_sketch/gen_sql/reflect/insights/...)配了
        模型就用它——query_sketch 便宜、reflect 强模型的典型配置;没配则回落
        ``model_for`` 的复杂度分档。
        """
        if node:
            pinned = self.node_models.get(node) or self.node_models.get(node.lower())
            if pinned:
                return pinned
        return self.model_for(complexity)

    def model_for_draft(self, node: str, complexity: str) -> str:
        """起草档选模: ``node_models[node]`` → ``model_draft`` → 复杂度分档。

        「起草/判定类」调用(结构化短输出的辅助 LLM)的统一入口。回落链与
        ``model_for_node`` 同形,只在中间多插一档 ``model_draft``——因此
        ``model_draft=""``(默认)时本函数与 ``model_for_node`` **逐格相同**,
        未配置部署行为逐字节不变(表驱动测试钉死这一等价)。
        """
        if node:
            pinned = self.node_models.get(node) or self.node_models.get(node.lower())
            if pinned:
                return pinned
        return self.model_draft or self.model_for(complexity)


@dataclass
class ProjectConfig:
    """Project-level configuration (whitelisted keys only)."""

    target: str = ""
    default_datasource: str = ""
    project_name: str = ""
    scheduler: str = ""


# ── ConfigLoader ─────────────────────────────────────────


class ConfigLoader:
    """Loads and resolves agent config from file hierarchy."""

    @staticmethod
    def resolve_env_vars(value: str) -> str:
        """Replace ${ENV_VAR} patterns with environment variable values.

        Args:
            value: String potentially containing ${VAR} placeholders.

        Returns:
            String with placeholders replaced by env var values.
        """
        def _replace(match: re.Match) -> str:
            var_name = match.group(1)
            return os.environ.get(var_name, "")

        return ENV_VAR_PATTERN.sub(_replace, value)

    @staticmethod
    def resolve_env_vars_in_dict(data: dict[str, Any]) -> dict[str, Any]:
        """Recursively resolve ${ENV_VAR} in all string values of a dict."""
        resolved = {}
        for key, value in data.items():
            if isinstance(value, str):
                resolved[key] = ConfigLoader.resolve_env_vars(value)
            elif isinstance(value, dict):
                resolved[key] = ConfigLoader.resolve_env_vars_in_dict(value)
            elif isinstance(value, list):
                resolved[key] = [
                    ConfigLoader.resolve_env_vars_in_dict(v) if isinstance(v, dict)
                    else ConfigLoader.resolve_env_vars(v) if isinstance(v, str)
                    else v
                    for v in value
                ]
            else:
                resolved[key] = value
        return resolved

    @classmethod
    def find_config_file(cls, explicit_path: str | None = None) -> Path | None:
        """Find agent.yml using the config search order.

        Args:
            explicit_path: If provided, only look at this path.

        Returns:
            Path to the config file, or None if not found.
        """
        if explicit_path:
            p = Path(explicit_path).expanduser().resolve()
            return p if p.exists() else None

        for search_path in CONFIG_SEARCH_PATHS:
            p = Path(search_path).expanduser().resolve()
            if p.exists():
                return p

        return None

    @classmethod
    def load_agent_config(
        cls,
        config_path: str | None = None,
    ) -> AgentConfig:
        """Load agent.yml and return a resolved AgentConfig.

        Args:
            config_path: Explicit path to agent.yml. If None, search order applies.

        Returns:
            Resolved AgentConfig with env vars substituted.

        Raises:
            ConfigError: If no config file is found or parsing fails.
        """
        path = cls.find_config_file(config_path)
        if path is None:
            logger.warning("No agent.yml found; using empty config")
            return AgentConfig()

        try:
            raw_text = path.read_text(encoding="utf-8")
            raw_data = yaml.safe_load(raw_text) or {}
        except (yaml.YAMLError, OSError) as e:
            raise ConfigError(
                message=f"Failed to parse {path}: {e}",
                details={"path": str(path)},
            ) from e

        # Resolve ${ENV_VAR} throughout
        resolved = cls.resolve_env_vars_in_dict(raw_data)

        agent_section = resolved.get("agent", resolved)

        # Parse providers
        providers = []
        for p in agent_section.get("providers", []):
            providers.append(ProviderConfig(
                name=p.get("name", ""),
                litellm_params=p.get("litellm_params", {}),
            ))

        # Parse tracing
        # 缺省 True = 不抑制,与 TracingConfig.enabled 的字段缺省、与全局闸门
        # observability._suppressed 的缺省三处一致。写成 False 的话,少写一个
        # observability 段的配置会在凭证齐全时静默停录 —— 观测系统最坏的失败
        # 形态就是不报错地什么都不记。
        obs = agent_section.get("observability", {})
        tracing_raw = obs.get("tracing", {})
        tracing = TracingConfig(
            enabled=tracing_raw.get("enabled", True),
            run_records=tracing_raw.get("run_records", True),
        )

        # Parse retention
        retention_raw = agent_section.get("retention", {})
        retention = RetentionConfig(
            max_sessions_per_user=int(retention_raw.get("max_sessions_per_user", 100)),
            active_grace_min=int(retention_raw.get("active_grace_min", 10)),
            max_checkpoints_per_thread=int(retention_raw.get("max_checkpoints_per_thread", 50)),
            sweep_interval_hours=int(retention_raw.get("sweep_interval_hours", 24)),
            run_record_retention_days=max(
                0, int(retention_raw.get("run_record_retention_days", 30))),
            artifact_retention_days=max(
                0, int(retention_raw.get("artifact_retention_days", 30))),
        )

        # Parse memory subsystem
        mem_raw = agent_section.get("memory", {}) or {}
        mem_retention_raw = mem_raw.get("retention_days", {}) or {}
        retention_days: dict[str, int | None] = {}
        for k in ("episodes", "preferences", "facts", "retrieval_log"):
            if k in mem_retention_raw and mem_retention_raw[k] is not None:
                try:
                    retention_days[k] = int(mem_retention_raw[k])
                except (TypeError, ValueError):
                    retention_days[k] = None
        memory = MemoryConfig(
            enabled=mem_raw.get("enabled", True),
            episodes=mem_raw.get("episodes", True),
            auto_examples=mem_raw.get("auto_examples", True),
            auto_preferences=mem_raw.get("auto_preferences", True),
            promotion=mem_raw.get("promotion", False),
            promotion_threshold=float(mem_raw.get("promotion_threshold", 0.8)),
            profile_boost=mem_raw.get("profile_boost", False),
            schema_drift_check=mem_raw.get("schema_drift_check", True),
            retention_days=retention_days,
        )

        # Parse attribution (business-level root-cause analysis)
        attr_raw = agent_section.get("attribution", {}) or {}
        attribution = AttributionConfig(
            enabled=bool(attr_raw.get("enabled", True)),
            max_hops=max(1, int(attr_raw.get("max_hops", 2))),
            max_dimensions=max(1, int(attr_raw.get("max_dimensions", 3))),
            probe_dimensions=bool(attr_raw.get("probe_dimensions", True)),
            ratio_decomposition=bool(attr_raw.get("ratio_decomposition", True)),
        )

        # Parse analysis (driver tree budgets; nested under agent: like attribution)
        analysis_raw = agent_section.get("analysis", {}) or {}
        series_grain = str(analysis_raw.get("series_grain", "") or "").strip().lower()
        if series_grain not in ("", "day", "week", "month"):
            # 未知粒度不静默接受:引擎侧只会得到 no_blocks 降级,不如在这里
            # 就归空(= 关闭序列阶段)——一个错拼的粒度不该假装序列开着。
            series_grain = ""
        analysis_conf = AnalysisConfig(
            driver_tree=bool(analysis_raw.get("driver_tree", True)),
            max_components=max(1, int(analysis_raw.get("max_components", 4))),
            max_queries=max(1, int(analysis_raw.get("max_queries", 12))),
            series_grain=series_grain,
            block_lookback=max(0, int(analysis_raw.get("block_lookback", 12))),
        )

        # Parse decision layer (verdict history retention; agent.decision.*).
        # 与 assets/authz 同写法:顶层与 ``agent:`` 内嵌两种都认 —— 加了字段
        # 却不在加载器里读 YAML,配置就永远不生效(恒取默认)。
        decision_raw = resolved.get("decision", {}) or agent_section.get("decision", {}) or {}
        decision_conf = DecisionConfig(
            verdict_retention_days=max(
                0, int(decision_raw.get("verdict_retention_days", 0))),
        )

        # Parse scan layer (B6; agent.scan.* — same top-level-or-nested
        # reading as decision/action: a field the loader does not read is a
        # config that silently never applies).
        scan_raw = resolved.get("scan", {}) or agent_section.get("scan", {}) or {}
        try:
            scan_k = float(scan_raw.get("k", 3.5))
        except (TypeError, ValueError):
            scan_k = 3.5
        if not math.isfinite(scan_k) or scan_k <= 0:
            scan_k = 3.5
        scan_conf = ScanConfig(
            hypotheses=bool(scan_raw.get("hypotheses", False)),
            interactive_hypotheses=bool(
                scan_raw.get("interactive_hypotheses", True)),
            max_hypotheses=max(1, int(scan_raw.get("max_hypotheses", 3))),
            max_queries=max(1, int(scan_raw.get("max_queries", 12))),
            top_k=max(1, int(scan_raw.get("top_k", 5))),
            lookback=max(1, int(scan_raw.get("lookback", 12))),
            k=scan_k,
        )

        # 语义变更评审（设计 §5.1）。与 extensions/authz/assets 同款纪律:
        # 加了字段却不在加载器里读 YAML,配置就永远不生效(恒取默认)。
        changes_raw = (resolved.get("semantic_changes", {})
                       or agent_section.get("semantic_changes", {}) or {})
        # ``sandbox_by_origin`` 容忍 YAML 标量（``sandbox_by_origin: manual``）:
        # 逐字遍历字符串会把它按**字符**展开 —— 来源集合静默变成一个谁也
        # 匹配不上的值,沙箱于是永不对任何来源触发,而配置看起来是对的。
        # 缺省与字段默认同字（``[]``）—— 加载器里再写一份别的默认值会让
        # 「没写配置」读起来像「开了自动预跑」（旧默认 ``[draft_confirm,
        # auto_apply]`` 正是这种死配置：那两条路径不经 ``open()``,永不触发）。
        sandbox_raw = changes_raw.get("sandbox_by_origin")
        if isinstance(sandbox_raw, str):
            sandbox_raw = [sandbox_raw]
        changes_conf = ChangesConfig(
            sandbox_by_origin=[str(o) for o in (sandbox_raw or [])],
            retain_staging_days=max(0, int(changes_raw.get("retain_staging_days", 30))),
        )

        # Parse action layer (P3; agent.action.* — same top-level-or-nested
        # reading as decision/attribution: a field the loader does not read is
        # a config that silently never applies).
        action_raw = resolved.get("action", {}) or agent_section.get("action", {}) or {}
        channels_raw = action_raw.get("channels")
        channels: dict[str, ActionChannel] = {}
        if isinstance(channels_raw, dict):
            for ch_name, ch_spec in channels_raw.items():
                spec = ch_spec if isinstance(ch_spec, dict) else {}
                channels[str(ch_name)] = ActionChannel(
                    url=str(spec.get("url", "") or ""),
                    secret=str(spec.get("secret", "") or ""),
                    kind=str(spec.get("kind", "generic") or "generic"),
                )
        action_conf = ActionConfig(
            # 缺省 False,与 dataclass 同口径:整段 action: 缺失时行动层是
            # **关**的。开它必须是显式写 true —— 一条能往外发消息的链路,
            # 不能靠"配置不在"顺手打开。
            enabled=bool(action_raw.get("enabled", False)),
            channels=channels,
            approval_ttl_hours=max(
                1, int(action_raw.get("approval_ttl_hours", 72))),
            max_payload_bytes=max(
                0, int(action_raw.get("max_payload_bytes", 8192))),
            max_attempts=max(1, int(action_raw.get("max_attempts", 3))),
            # 护栏(B5)。默认值的读法是"没有这道护栏":high 是上限的顶格,
            # 0 是"不设限/不自动重试"—— 缺省部署因此与 B5 之前逐字节一致。
            max_risk=str(action_raw.get("max_risk", "high") or "high").strip().lower(),
            rate_limit=max(0, int(action_raw.get("rate_limit", 0))),
            retry_backoff_base_s=max(
                0, int(action_raw.get("retry_backoff_base_s", 0))),
            retry_backoff_factor=float(
                action_raw.get("retry_backoff_factor", 2.0)),
            retry_backoff_max_s=max(
                0, int(action_raw.get("retry_backoff_max_s", 3600))),
            # 闭环验收(B7)。0 = 不测 —— 缺省部署与 B7 之前逐字节一致;
            # 负数归 0(与护栏同款:负数不是"提前测"这类没意义的值)。
            outcome_after_days=max(
                0, int(action_raw.get("outcome_after_days", 0))),
        )

        # Parse eval gate (top-level section, not under agent:)
        eval_raw = resolved.get("eval", {}) or {}
        budget_raw = agent_section.get("budget", {}) or {}
        eval_conf = EvalConfig(
            # 缺省 True —— 与 EvalConfig 的默认值同口径。整段 eval: 缺失时
            # 门仍开着:关它必须是显式写 false,不能靠"配置不在"顺手关掉。
            gate_enabled=bool(eval_raw.get("gate_enabled", True)),
            questions_path=str(eval_raw.get("questions_path", "eval/baseline/questions.jsonl")),
            baseline_path=str(eval_raw.get("baseline_path", "eval/baseline/results.jsonl")),
            min_n=max(0, int(eval_raw.get("min_n", 0))),
            tolerances={
                str(k): str(v)
                for k, v in (eval_raw.get("tolerances", {}) or {}).items()
            },
        )

        budget_conf = BudgetConfig(
            timeout_ms=max(1000, int(budget_raw.get("timeout_ms", agent_section.get(
                # 超时只有一个来源:budget.timeout_ms 缺席时沿用顶层的
                # agent.timeout_ms —— 执行画像把「查询超时」收进了预算,
                # 但存量配置写在顶层,搬过来而不是留两处
                "timeout_ms", 30_000)))),
            soft_scan_rows=max(1000, int(budget_raw.get(
                "soft_scan_rows",
                # 兼容读取:agent.explain_max_rows 已被 agent.budget.* 取代
                # (留痕不删,数值原封不动)。两个键都在时以 budget 为准 ——
                # 阈值只能有一个来源,两处各存一份迟早漂移。
                agent_section.get("explain_max_rows", 50_000_000)))),
            hard_scan_rows=max(1000, int(budget_raw.get(
                "hard_scan_rows",
                agent_section.get("explain_hard_max_rows", 1_000_000_000)))),
            assume_max_scan_bytes=max(0, int(
                budget_raw.get("assume_max_scan_bytes", 20 * 1024**3))),
            on_unestimable=str(
                budget_raw.get("on_unestimable", "degrade")).strip().lower(),
        )

        # 执行前授权门 + 字段级脱敏(设计 §7.2)。
        # 两段都取自**顶层**(与 eval 同款,设计 §7.2 的示例就是顶层键),同时
        # 兼容仓库主流的 ``agent:`` 内嵌写法 —— 两种写法读到的都是同一份意图,
        # 只认一种会让另一种静默失效,而"配置写了不生效"是排障最贵的一类。
        #
        # ⚠️ authz 这一段是**补 P3 的漏**:``AuthzConfig`` 当时加了字段与默认值,
        # 却没有在加载器里读 YAML,于是 ``agent.yml`` 里写的 table_enforcement
        # 永远不生效(恒取默认 warn)。masking 接进来时顺手补上 —— 它比 masking
        # 更危险:一个写了 ``enforce`` 的部署以为自己开着表级判定,其实没有。
        # YAML 缺省的 table_enforcement 必须与 AuthzConfig 的 dataclass 默认
        # **逐字一致**:有 authz 段但没写这个键的部署,与完全没有 authz 段的
        # 部署,必须落到同一个档位 —— 两处默认值不一致时,「写不写 authz 段」
        # 会静默改变闸门宽度,而配置面看起来什么都没发生。
        authz_raw = resolved.get("authz", {}) or agent_section.get("authz", {}) or {}
        authz_conf = AuthzConfig(
            table_enforcement=str(
                authz_raw.get("table_enforcement", "enforce")).strip().lower(),
            require_principal=bool(authz_raw.get("require_principal", True)),
        )
        # 扩展面治理(org skills / validator / 决策规则执行的总开关)。
        # 与 authz/masking/assets 同款:顶层与 ``agent:`` 内嵌两种写法都认 ——
        # 只认一种会让另一种静默失效。默认 True(与 ExtensionsConfig 逐字一致)。
        ext_raw = resolved.get("extensions", {}) or agent_section.get("extensions", {}) or {}
        extensions_conf = ExtensionsConfig(
            org_extensions_enabled=bool(
                ext_raw.get("org_extensions_enabled", True)),
        )
        # 受控子代理委派。顶层与 ``agent:`` 内嵌两种写法都认。缺省 False,
        # 与 dataclass 同口径:整段 subagent: 缺失时委派是**关**的 ——
        # 一条会放大 LLM 调用量的链路,不能靠"配置不在"顺手打开。
        subagent_raw = (
            resolved.get("subagent", {})
            or agent_section.get("subagent", {})
            or {}
        )
        subagent_conf = SubagentConfig(
            enabled=bool(subagent_raw.get("enabled", False)),
        )
        masking_raw = resolved.get("masking", {}) or agent_section.get("masking", {}) or {}
        masking_conf = MaskingConfig(
            enabled=bool(masking_raw.get("enabled", True)),
            hash_salt_ref=str(masking_raw.get("hash_salt_ref", "") or "").strip(),
        )
        # LLM 数据出境治理。与 authz/masking 同款:顶层与 ``agent:`` 内嵌两种
        # 写法都认。三处默认值同源(dataclass / 这里 / AdminSettings 兜底)。
        # ``allow_providers`` 接受 list 或逗号分隔字符串(手写 YAML 两种都常见);
        # 条目小写去空白,空条目丢弃。
        egress_raw = resolved.get("egress", {}) or agent_section.get("egress", {}) or {}
        _allow_raw = egress_raw.get("allow_providers", [])
        if isinstance(_allow_raw, str):
            _allow_raw = _allow_raw.split(",")
        egress_conf = EgressConfig(
            enabled=bool(egress_raw.get("enabled", True)),
            redact_tool_results=bool(egress_raw.get("redact_tool_results", True)),
            allow_providers=[
                str(p).strip().lower() for p in (_allow_raw or [])
                if str(p).strip()
            ],
            audit=bool(egress_raw.get("audit", True)),
        )
        # OIDC SSO。顶层与 ``agent:`` 内嵌两种写法都认。默认关闭时读到的
        # 是全默认值 —— 与「没有 oidc 段」逐字段一致(兼容安全带)。issuer
        # 末尾斜杠归一化:discovery 拼路径与 iss 声明比对必须是同一个串。
        oidc_raw = resolved.get("oidc", {}) or agent_section.get("oidc", {}) or {}
        _role_map_raw = oidc_raw.get("role_map", {}) or {}
        oidc_conf = OidcConfig(
            enabled=bool(oidc_raw.get("enabled", False)),
            issuer=str(oidc_raw.get("issuer", "") or "").strip().rstrip("/"),
            client_id=str(oidc_raw.get("client_id", "") or "").strip(),
            client_secret_ref=str(
                oidc_raw.get("client_secret_ref", "") or "").strip(),
            redirect_uri=str(oidc_raw.get("redirect_uri", "") or "").strip(),
            post_login_redirect=str(
                oidc_raw.get("post_login_redirect", "/") or "/").strip() or "/",
            scopes=str(oidc_raw.get(
                "scopes", "openid email profile") or "openid email profile").strip(),
            groups_claim=str(
                oidc_raw.get("groups_claim", "groups") or "groups").strip(),
            role_map={
                str(k).strip(): str(v).strip().lower()
                for k, v in (
                    _role_map_raw.items()
                    if isinstance(_role_map_raw, dict) else [])
                if str(k).strip() and str(v).strip()
            },
            default_role=str(
                oidc_raw.get("default_role", "user") or "user").strip().lower(),
            auto_provision=bool(oidc_raw.get("auto_provision", True)),
        )
        # 可信查询资产的台账(设计 §9.2)。同样**顶层与 ``agent:`` 内嵌两种写法
        # 都认**。这一段的写法是照着上面 authz 的教训来的:加了字段与默认值却
        # 不在加载器里读 YAML,配置就永远不生效(恒取默认),而那是排障最贵的
        # 一类问题。``<=0`` = 不清理明细,与 AssetsConfig 的语义一致。
        assets_raw = resolved.get("assets", {}) or agent_section.get("assets", {}) or {}
        assets_conf = AssetsConfig(
            usage_enabled=bool(assets_raw.get("usage_enabled", True)),
            events_retention_days=max(
                0, int(assets_raw.get("events_retention_days", 90))),
        )

        return AgentConfig(
            home=agent_section.get("home", "~/.trove"),
            target=agent_section.get("target", ""),
            model_fast=agent_section.get("model_fast", ""),
            model_draft=agent_section.get("model_draft", ""),
            node_models={
                str(k).lower(): str(v)
                for k, v in (agent_section.get("node_models", {}) or {}).items()
                if str(k) and str(v)
            },
            language=agent_section.get("language", "zh"),
            semantic_layer_path=agent_section.get("semantic_layer_path", ""),
            git_kb=agent_section.get("git_kb", True),
            date_parser=agent_section.get("date_parser", True),
            fast_path=agent_section.get("fast_path", True),
            reflect_skip=agent_section.get("reflect_skip", "simple"),
            explain_semantics=agent_section.get("explain_semantics", False),
            hitl=agent_section.get("hitl", False),
            insights=agent_section.get("insights", False),
            conclusion=agent_section.get("conclusion", False),
            token_streaming=bool(agent_section.get("token_streaming", False)),
            numeric_grounding=bool(agent_section.get("numeric_grounding", False)),
            chart_llm=agent_section.get("chart_llm", False),
            result_cache=agent_section.get("result_cache", False),
            confidence_score=bool(agent_section.get("confidence_score", True)),
            decompose_llm_judge=agent_section.get("decompose_llm_judge", True),
            result_display_rows=max(1, min(500, int(agent_section.get("result_display_rows", 50)))),
            result_max_rows=max(1, min(50000, int(agent_section.get("result_max_rows", 1000)))),
            api_rate_per_minute=max(0, int(agent_section.get("api_rate_per_minute", 30))),
            api_daily_quota=max(0, int(agent_section.get("api_daily_quota", 300))),
            explain_row_guard=bool(agent_section.get("explain_row_guard", True)),
            explain_max_rows=max(
                1000, int(agent_section.get("explain_max_rows", 50_000_000))),
            explain_hard_max_rows=max(
                1000, int(agent_section.get("explain_hard_max_rows", 1_000_000_000))),
            prompt_caching=agent_section.get("prompt_caching", True),
            gen_sql_soft_rounds=max(
                0, int(agent_section.get("gen_sql_soft_rounds", 0))),
            context_budget_tokens={
                str(k): max(0, int(v))
                for k, v in (agent_section.get("context_budget_tokens", {}) or {}).items()
            },
            schema_budget_tokens={
                str(k): max(0, int(v))
                for k, v in (agent_section.get("schema_budget_tokens", {}) or {}).items()
            },
            model_context_lengths={
                str(k): max(0, int(v))
                for k, v in (agent_section.get("model_context_lengths", {}) or {}).items()
            },
            memory=memory,
            attribution=attribution,
            analysis=analysis_conf,
            decision=decision_conf,
            scan=scan_conf,
            semantic_changes=changes_conf,
            action=action_conf,
            extensions=extensions_conf,
            subagent=subagent_conf,
            eval=eval_conf,
            budget=budget_conf,
            authz=authz_conf,
            masking=masking_conf,
            egress=egress_conf,
            oidc=oidc_conf,
            assets=assets_conf,
            providers=providers,
            tracing=tracing,
            retention=retention,
            scheduler_poll_seconds=max(
                0, int(agent_section.get("scheduler_poll_seconds", 30))),
            raw=resolved,
        )

    @classmethod
    def load_project_config(cls, project_root: str | Path = ".") -> ProjectConfig:
        """Load .trove/config.yml with whitelist enforcement.

        Only whitelisted keys (PROJECT_CONFIG_WHITELIST) are read.
        Any non-whitelisted keys are silently dropped.

        Args:
            project_root: Path to the project directory.

        Returns:
            ProjectConfig with only whitelisted keys populated.
        """
        config_file = Path(project_root) / ".trove" / "config.yml"
        if not config_file.exists():
            return ProjectConfig()

        try:
            raw = yaml.safe_load(config_file.read_text(encoding="utf-8")) or {}
        except (yaml.YAMLError, OSError) as e:
            logger.warning("Failed to read %s: %s", config_file, e)
            return ProjectConfig()

        # Only accept whitelisted keys
        filtered = {k: v for k, v in raw.items() if k in PROJECT_CONFIG_WHITELIST}
        return ProjectConfig(
            target=str(filtered.get("target", "")),
            default_datasource=str(filtered.get("default_datasource", "")),
            project_name=str(filtered.get("project_name", "")),
            scheduler=str(filtered.get("scheduler", "")),
        )
