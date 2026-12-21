import re
from urllib.parse import parse_qsl, urlsplit


HISTORICAL = {
    "GE-20261202-01": (
        "数据样本与质检文档核查",
        "按原始需求和质检标准核对数据样本、质检流程和报告结论。",
    ),
    "GE-20261204-01": (
        "材料方向单题质检与返修复核",
        "核查判分断言、参考解和复现轨迹，并复核返修内容。",
    ),
    "GE-20261204-02": (
        "湿实验方向单题质检与返修复核",
        "核查评分规则、参考解和复现轨迹，并复核返修后判分的一致性。",
    ),
    "GE-20261207-01": (
        "GDPVal PDF 文档质检",
        "质检 GDPVal 的 PDF 文档类材料。原工单未细列检查项。",
    ),
    "GE-20261210-01": (
        "题包一致性与轨迹核查",
        "核查题包内判分、参考解与轨迹证据的一致性。",
    ),
    "GE-20261211-01": (
        "Agent Bench 判分与依赖核查",
        "核查判分、参考解、证据和依赖任务所用的答案。",
    ),
    "GE-20261214-01": (
        "验收文档需求对照",
        "将验收文档与原始需求和验收标准逐项对照，记录质检结论。",
    ),
    "GE-20261214-02": (
        "数据交付范围质检",
        "核对数据材料的交付范围，并记录数据质检结论。",
    ),
    "GE-20261214-03": (
        "HLE v2 七题实跑质检",
        "对 HLE v2 的七道题核验实跑记录与实际数据。",
    ),
    "GE-20261216-01": (
        "基准任务交付与返修复核",
        "核查任务结构、判分、可复现性与轨迹完整性，并复核返修和交付材料。",
    ),
}
TOPICS = {
    "drug": ("药物发现", r"drug[-_ ]?discovery|药物发现|药物研发"),
    "biology": ("生物方向", r"结构生物|生物方向|生物小样|冷冻电镜|cryo[- ]?em"),
    "wetlab": ("湿实验", r"湿实验|wet[- ]?lab|生物实验"),
    "materials": ("材料科学", r"材料(?:学|科学|方向|领域)|晶体"),
    "cfd": ("CFD", r"\bcfd\b|流体仿真|流体力学|openfoam"),
    "cad": ("CAD", r"\bcad\b|freecad|solidworks|机械绘图"),
    "hle": ("HLE", r"\bhle(?:\s*v\d+)?\b|humanity.s last exam"),
    "gdpval": ("GDPVal", r"\bgdp[- ]?val\b"),
    "agentbench": ("Agent Bench", r"\bagent[- ]?bench\b"),
    "osworld": ("OSWorld", r"\bosworld\b"),
    "terminal_science": ("Terminal-Bench Science", r"terminal[- ]bench\s+science|\btbs\b"),
    "terminal": ("Terminal-Bench", r"terminal[- ]bench|\btb(?:21|4)?\b"),
    "software": ("软件工程", r"swe[- ]?bench|frontier[- ]?swe|代码仓库|软件工程"),
    "spreadsheet": ("表格数据", r"电子表格|工作簿|excel|数据表格"),
    "document": ("文档", r"验收文档|质检文档|文档(?:类|小样|质检)|\bpdf\b"),
    "data": ("数据材料", r"数据(?:样本|材料|交付|小样|质检)"),
    "modeling": ("建模", r"建模"),
    "cot": ("CoT 推理", r"(?<![a-z])cot(?![a-z])|chain[- ]of[- ]thought|思维链"),
}
FOCUS = {
    "statement": ("题面和任务要求", r"题面|任务要求|任务说明|instruction"),
    "package": ("题包结构和材料", r"包结构|文件清单|结构完整|材料齐全|材料完整"),
    "scoring": ("判分与参考解", r"判分|评分|参考解|oracle|verifier"),
    "environment": ("执行环境与依赖", r"环境|依赖|可复现|可重现"),
    "rollout": ("实跑结果与轨迹", r"roll[ -]?out|实跑|轨迹|试跑"),
    "difficulty": ("难度卡位", r"难度|加难|秒解|区分度"),
    "contract": ("验收口径与运行参数", r"合同|时限|timeout|超时|验收口径|验收标准"),
    "comparison": ("原基准的质量与难度", r"对标|官方题|官方\s*bench|同类基准"),
    "delivery": ("交付范围和材料", r"交付|验收文档|报告|打包"),
}
PURPOSES = {
    "recheck": ("返修复核", r"返修|复检|复核|重检|复测"),
    "acceptance": ("交付验收", r"验收|交付"),
    "comparison": ("粗粒度对标", r"粗对标|粗粒度对标"),
}
BENCH_NAMES = {
    "TB": "Terminal-Bench", "TB21": "TB21", "TB4": "TB4",
    "TBS": "Terminal-Bench Science", "ALE": "ALE", "OSWORLD": "OSWorld",
    "CAD": "CAD", "CFD": "CFD", "CUA": "CUA", "PROGRAMBENCH": "ProgramBench",
    "FRONTIERSWE": "FrontierSWE", "CRITPT": "CritPt", "EDGE": "Edge",
    "HLE": "HLE", "GDPVAL": "GDPval", "SWE": "SWE-bench", "AGENTBENCH": "AgentBench",
    "FRONTIERCS": "FrontierCS", "FRONTIERCODE": "FrontierCode", "FRONTIERMATH": "FrontierMath",
}
BENCH_ALIASES = {
    "tbscience": "TBS", "terminalbench21": "TB21", "tb2": "TB21",
    "tb2.1": "TB21", "terminalbench2.1": "TB21", "terminalbench4": "TB4", "agentslastexam": "ALE",
}
TITLE_BENCH = (
    ("TBS", r"terminal[-_ ]?bench\s*science|\btbs\b"),
    ("TB21", r"\btb[-_ ]?2\.?1\b|terminal[-_ ]?bench\s*2\.?1"),
    ("TB4", r"\btb[-_ ]?4\b|terminal[-_ ]?bench\s*4"),
    ("TB", r"terminal[-_ ]?bench"),
    ("FRONTIERSWE", r"frontier[-_ ]?swe"),
    ("FRONTIERCS", r"frontier[-_ ]?cs"),
    ("FRONTIERCODE", r"frontier[-_ ]?code"),
    ("SWE", r"swe[-_ ]?bench|swe[-_ ]?harbor|\bswe\b"),
    ("ALE", r"\bale\b|agents?.?\s*last\s*exam"),
    ("HLE", r"\bhle\b|humanity.?s?\s*last\s*exam"),
    ("FRONTIERMATH", r"frontier[-_ ]?math"),
    ("GDPVAL", r"\bgdp[-_ ]?val\b"),
    ("AGENTBENCH", r"agent[-_ ]?bench"),
    ("OSWORLD", r"\bosworld\b"),
    ("PROGRAMBENCH", r"program[-_ ]?bench"),
    ("CRITPT", r"\bcritpt\b"),
    ("CUA", r"\bcua\b"),
    ("CAD", r"\bcad\b|freecad|solidworks"),
    ("CFD", r"\bcfd\b|openfoam"),
)
SENDER_LEAD = re.compile(r"^[\s【\[]*(?:深度|重新|再)?(?:质检|复检|审核|小样验收|小样审核|样包复检)\s*")
# 名字和动词之间常夹一个日期：「张三 11-16 发的」「李小四 11-19 所发」。
SENDER_VERB = re.compile(r"(?:^|[\s（(、，,：:；;/|】\]])([\u3400-\u9fff]{2,4}|[A-Za-z][A-Za-z.'’-]{1,19})\s*"
                         r"(?:\d{1,2}\s*[-/月.]\s*\d{1,2}\s*日?\s*)?"
                         r"(?:发来|发的|发过来|所发|发|提供|点名|要求|送检|交来|交办|转交|转给|转)")
# 括号里只认中文名：「(final)」「(draft)」这类状态词和人名在英文里分不开，宁可漏认。
SENDER_TAIL = re.compile(r"[（(]\s*([\u3400-\u9fff]{2,4})\s*[）)]")
SENDER_BLOCK = re.compile(r"甲方|乙方|客户|对方|官方|用户|同学|公司|老师|小样|题包|数据|文档|报告|需求|"
                          r"机器人|黄金体验|小天|质检|验收|批次|版本|材料|benchmark|bench|"
                          r"打招呼|提问|本群|判断|难度|能否|是否|调研|交付|测试|此人|"
                          r"\b(?:final|draft|ok|todo|done|new|old|fix|fixed|test|temp|demo|sample|batch|copy|"
                          r"admin|root|bot|user|rerun|pass|review|reviewed|release|version)\b", re.I)
# 名字后面粘着的动词和助词：「李小四转」「张三交办」要剥成人名，剥完不足两个字就不算人名。
SENDER_TRIM = re.compile(r"(?:发来|发过来|发的|发|提供|点名|要求|送检|交来|交办|转交|转给|转|所|的|和|与|或)+$")
AUTHOR_FIELD = re.compile(r"^(?:-[ \t]+)?(?:公开出题人|公开署名)[ \t]*[:：](.*)$")
BENCH_FIELD = re.compile(r"^(?:-[ \t]+)?(?:对标基准|基准|benchmark|bench)[ \t]*[:：](.*)$", re.I)
AUTHOR_NAME = re.compile(r"[\u3400-\u9fff]{2,8}|[A-Za-z][A-Za-z .’-]{0,27}[A-Za-z]")
AUTHOR_BLOCK = re.compile(r"(?:password|token|secret|\b(?:sk|rk|pk|ghp|xox[baprs])[-_]|"
                          r"待确认|未署名|不公开|未知|已脱敏|撤回|待补|匿名|无作者|未填写)", re.I)
AUTHOR_WITHDRAW = re.compile(r"^(?:撤回|取消)(?:刚才的)?(?:公开出题人|公开署名|作者)(?:声明|字段)?[。！!]?$", re.I)
BENCH_WITHDRAW = re.compile(r"^(?:撤回|取消)(?:刚才的)?(?:对标基准|基准|benchmark|bench)(?:声明|字段)?[。！!]?$", re.I)
METADATA_WITHDRAW = re.compile(r"^(?:撤回|取消)(?:刚才的)?(?:公开出题人|公开署名|作者)\s*(?:和|、|及)\s*"
                               r"(?:对标基准|基准|benchmark|bench)\s*(?:声明|字段)?[。！!]?$", re.I)
HTML_QUOTE = re.compile(r"</?blockquote\b[^>]*>", re.I)
ROUND = re.compile(r"第\s*([1-9]\d?)\s*轮")
MATCH_FLAGS = re.IGNORECASE | re.ASCII
FEISHU_LINK_HOSTS = frozenset({"applink.feishu.cn", "applink.larksuite.com"})
FEISHU_LINK_PATHS = frozenset({"/client/thread/open", "/client/chat/open", "/client/message/link/open"})
FEISHU_CHAT_PARAM = re.compile(r"oc_[A-Za-z0-9]{16,80}")
FEISHU_THREAD_PARAM = re.compile(r"omt_[A-Za-z0-9]{8,80}")
FEISHU_POS_PARAM = re.compile(r"-?\d{1,10}")
FEISHU_TOKEN_PARAM = re.compile(r"[A-Za-z0-9+/=_-]{8,256}")
ADVICE_SECRET = re.compile(
    r"(?:-----BEGIN\b|\b(?:sk|rk|pk)-[A-Za-z0-9_-]{12,}|\bgh[opsu]_[A-Za-z0-9]{20,}|"
    r"\bAKID[A-Za-z0-9]{12,}|\bxox[baprs]-[A-Za-z0-9-]{10,}|\bAIza[A-Za-z0-9_-]{20,}|"
    r"\bya29\.[A-Za-z0-9._-]{20,}|\bBearer\s+[A-Za-z0-9._~+/=-]{16,}\b|"
    r"(?:password|secret|api[_-]?key|access[_-]?token|refresh[_-]?token|client[_-]?secret|"
    r"app[_-]?secret|private[_-]?key)\s*[:=]\s*\S+)",
    re.I,
)
ADVICE_AT_TAG = re.compile(r"<at\b[^>]*>([^<]*)</at>", re.I)
ADVICE_HTML_TAG = re.compile(r"</?(?:font|b|strong|i|em|code|span)\b[^>]*>", re.I)
ADVICE_BR_TAG = re.compile(r"<br\s*/?>", re.I)
ADVICE_MD_LINK = re.compile(r"\[([^\]]+)\]\(https?://[^)\s]+\)")
_ADVICE_URL_BODY = r"https?://[A-Za-z0-9\-._~:/?#@!$&'*+,;=%]+"
ADVICE_PAREN_REPORT_URL = re.compile(
    rf"[（(]\s*(?:详见|见|参见)?(?:完整)?(?:质检)?(?:报告|链接)?[：:\s]*{_ADVICE_URL_BODY}\s*[）)]"
)
ADVICE_REPORT_URL = re.compile(
    rf"(?:[，。；、\s]*(?:(?:详见|见|参见)?(?:完整)?(?:质检)?(?:报告|链接)[：:]\s*|(?:详见|见)\s+))?{_ADVICE_URL_BODY}"
)
ADVICE_FEISHU_ID = re.compile(r"\b(?:ou|oc|om|omt)_[A-Za-z0-9]{8,80}\b")
ADVICE_LOCAL_PATH = re.compile(
    r"(?<![A-Za-z0-9_])/(?:home|Users|var/lib|etc|root)/[A-Za-z0-9._/-]+|"
    r"(?<![A-Za-z0-9_])/opt/goldexp[A-Za-z0-9._/-]*|"
    r"(?<![A-Za-z0-9_])/data/[A-Za-z0-9._-]+-\d{8}(?:/[A-Za-z0-9._/-]*)?"
)
_ADVICE_HOST_TOKEN = (
    r"[a-zA-Z0-9-]+(?:\.[a-zA-Z0-9-]+)*\."
    r"(?!json\b|py\b|md\b|txt\b|yaml\b|yml\b|toml\b|sh\b|csv\b|zip\b|gz\b|log\b)"
    r"[a-zA-Z]{2,}(?::\d+)?(?:/[A-Za-z0-9._~:/?#@!$&'*+,;=%-]*)?"
)
ADVICE_RELAY_LABEL = re.compile(
    rf"(中转地址|代理地址|网关地址|中转站(?:域名)?|中转域名|内部地址|内网地址|中转服务)"
    rf"(?:[：:\s（(]*(?:{_ADVICE_HOST_TOKEN})(?:[、,/]\s*(?:{_ADVICE_HOST_TOKEN}))*[）)]?)",
    re.I,
)
ADVICE_INTERNAL_HOST = re.compile(
    r"(?:ssh\s+(?:-[A-Za-z0-9]+\s+\S+\s+)*)?\b(?:root|ubuntu|goldexp|admin|ec2-user|centos|debian)@"
    r"(?:\d{1,3}(?:\.\d{1,3}){3}|[a-zA-Z0-9.-]+\.[a-zA-Z]{2,})(?::\d+)?|"
    r"\b(?:10|127|172\.(?:1[6-9]|2\d|3[01])|192\.168)\.\d{1,3}\.\d{1,3}(?::\d+)?\b",
    re.I,
)
ADVICE_EMPTY_PARENS = re.compile(r"[（(]\s*[，、；：\s]*[）)]")


def public_author(value):
    if not isinstance(value, str):
        return None
    names = value.strip().split("、")
    if not 1 <= len(names) <= 3 or any(not AUTHOR_NAME.fullmatch(name) or AUTHOR_BLOCK.search(name) for name in names):
        return None
    return "、".join(dict.fromkeys(names))


def bench_code(value):
    if not isinstance(value, str):
        return None
    def normalize(text):
        return re.sub(r"[ \t_-]+", "", text).lower()

    key = normalize(value.strip(" `"))
    return BENCH_ALIASES.get(key) or next((code for code, name in BENCH_NAMES.items()
                                          if key in (normalize(code), normalize(name))), None)


def submitted_metadata(text):
    if not isinstance(text, str):
        return {}
    authors, benches = set(), set()
    fence = None
    quoted = 0
    for line in text.splitlines():
        if marker := re.match(r"^ {0,3}(`{3,}|~{3,})(.*)$", line):
            token = marker[1]
            if fence is None:
                fence = token
            elif token.startswith(fence) and not marker[2].strip():
                fence = None
            continue
        if fence is not None or line.startswith(("    ", "\t")):
            continue
        line = line.strip()
        if tags := HTML_QUOTE.findall(line):
            for tag in tags:
                quoted = max(0, quoted + (-1 if tag.startswith("</") else 1))
            continue
        if quoted or line.startswith(">"):
            continue
        both = METADATA_WITHDRAW.fullmatch(line)
        if both or AUTHOR_WITHDRAW.fullmatch(line):
            authors.add(None)
        if both or BENCH_WITHDRAW.fullmatch(line):
            benches.add(None)
        if field := AUTHOR_FIELD.fullmatch(line):
            value = field[1].strip()
            authors.add(public_author("、".join(part.strip() for part in re.split(r"[、，,]", value)))
                        if len(value) <= 64 else None)
        if field := BENCH_FIELD.fullmatch(line):
            benches.add(bench_code(field[1]) if len(field[1].strip()) <= 64 else None)
    result = {}
    if authors:
        result["public_author"] = authors.pop() if len(authors) == 1 else None
    if benches:
        result["public_bench"] = (benches.pop() or "UNKNOWN") if len(benches) == 1 else "UNKNOWN"
    return result


def public_feishu_link(value):
    """只放行合法的飞书/Lark AppLink，拒绝非 HTTPS、未知域名或夹带任意参数的链接。"""
    if not isinstance(value, str) or not value or len(value) > 512:
        return None
    if any(ord(ch) <= 32 or ord(ch) == 127 for ch in value):
        return None
    parsed = urlsplit(value)
    if (parsed.scheme != "https" or parsed.netloc not in FEISHU_LINK_HOSTS
            or parsed.path not in FEISHU_LINK_PATHS or parsed.fragment
            or parsed.username or parsed.password or not parsed.query):
        return None
    params = parse_qsl(parsed.query, keep_blank_values=True)
    if not params:
        return None
    has_chat = has_thread = has_token = False
    for key, val in params:
        if key in ("open_chat_id", "openChatId", "openchatid"):
            if not FEISHU_CHAT_PARAM.fullmatch(val):
                return None
            has_chat = True
        elif key in ("open_thread_id", "openthreadid"):
            if not FEISHU_THREAD_PARAM.fullmatch(val):
                return None
            has_thread = True
        elif key in ("thread_position", "position"):
            if not FEISHU_POS_PARAM.fullmatch(val):
                return None
        elif key == "token":
            if not FEISHU_TOKEN_PARAM.fullmatch(val):
                return None
            has_token = True
        else:
            return None
    if parsed.path == "/client/thread/open" and not (has_chat and has_thread):
        return None
    if parsed.path == "/client/chat/open" and not has_chat:
        return None
    if parsed.path == "/client/message/link/open" and not has_token:
        return None
    return value


def _clean_advice_text(value, limit):
    if not isinstance(value, str):
        return None
    text = ADVICE_AT_TAG.sub(r"\1", value)
    text = ADVICE_BR_TAG.sub(" ", text)
    text = ADVICE_HTML_TAG.sub("", text)
    text = ADVICE_MD_LINK.sub(r"\1", text)
    text = ADVICE_PAREN_REPORT_URL.sub("", text)
    text = ADVICE_REPORT_URL.sub("", text)
    text = re.sub(r"\*\*([^*\n]+)\*\*", r"\1", text)
    text = re.sub(r"`([^`\n]+)`", r"\1", text)
    if ADVICE_SECRET.search(text):
        return None
    text = ADVICE_FEISHU_ID.sub("", text)
    text = ADVICE_LOCAL_PATH.sub("", text)
    text = ADVICE_RELAY_LABEL.sub(r"\1", text)
    text = ADVICE_INTERNAL_HOST.sub("", text)
    text = ADVICE_EMPTY_PARENS.sub("", text)
    text = re.sub(r"\s+", " ", text).strip()
    text = re.sub(r"[ \t]+([，。；：、！？）)])", r"\1", text)
    text = re.sub(r"([（(])[ \t]+", r"\1", text)
    text = re.sub(r"([，、；：])\1+", r"\1", text)
    text = re.sub(r"(?:[，。；、]\s*)?(?:完整)?(?:质检)?(?:报告|链接)[：:]\s*$", "", text).strip()
    text = text.strip(" \t\r\n·")
    if not text:
        return None
    if len(text) > limit:
        text = text[:limit - 1].rstrip("，、；： ") + "…"
    return text


def public_advice(value):
    """最终质检建议的白名单投影：去掉富文本标记、私密链接、内部路径与凭据，保持幂等。"""
    if not isinstance(value, dict):
        return None
    result = {}
    if verdict := _clean_advice_text(value.get("verdict"), 140):
        result["verdict"] = verdict
    if summary := _clean_advice_text(value.get("summary"), 360):
        result["summary"] = summary
    raw_items = value.get("items")
    if isinstance(raw_items, list):
        items = []
        for entry in raw_items:
            cleaned = _clean_advice_text(entry, 220)
            if cleaned and cleaned not in items:
                items.append(cleaned)
            if len(items) >= 10:
                break
        if items:
            result["items"] = items
    return result or None


def public_brief(value):
    if not isinstance(value, dict):
        return {}
    brief = {}
    for key, allowed in (("topic", TOPICS), ("purpose", PURPOSES)):
        item = value.get(key)
        if isinstance(item, str) and item in allowed:
            brief[key] = item
    focus = value.get("focus")
    if isinstance(focus, list):
        choices = [key for key in FOCUS if key in focus][:3]
        if choices:
            brief["focus"] = choices
    round_number = value.get("round")
    if type(round_number) is int and 1 <= round_number <= 99:
        brief["round"] = round_number
    return brief


def infer_brief(title):
    if not isinstance(title, str):
        return {}
    topic = next((key for key, (_, pattern) in TOPICS.items() if re.search(pattern, title, MATCH_FLAGS)), None)
    purpose = next((key for key, (_, pattern) in PURPOSES.items() if re.search(pattern, title, MATCH_FLAGS)), None)
    focus = [key for key, (_, pattern) in FOCUS.items() if re.search(pattern, title, MATCH_FLAGS)]
    round_match = ROUND.search(title)
    return public_brief({"topic": topic, "purpose": purpose, "focus": focus,
                         "round": int(round_match[1]) if round_match else None})


def title_bench(title):
    """Bench code guessed from the submitted file or sample name. Display only, never a declaration."""
    if not isinstance(title, str):
        return None
    text = re.sub(r"_+", " ", title)
    return next((code for code, pattern in TITLE_BENCH if re.search(pattern, text, MATCH_FLAGS)), None)


def title_sender(title):
    """The person named in the ticket title as the one who sent the sample in."""
    if not isinstance(title, str):
        return None
    title = SENDER_LEAD.sub("", title)
    for pattern in (SENDER_VERB, SENDER_TAIL):
        found = []
        for name in pattern.findall(title):
            name = SENDER_TRIM.sub("", name.strip(" .’-"))
            if (len(name) >= 2 and not SENDER_BLOCK.search(name)
                    and public_author(name) and name not in found):
                found.append(name)
        if len(found) == 1:
            return found[0]
    return None


def describe(ticket):
    if ticket["legacy"] and ticket["id"] in HISTORICAL:
        return HISTORICAL[ticket["id"]]
    brief = ticket["brief"]
    focus = [FOCUS[key][0] for key in brief.get("focus", [])]
    topic = TOPICS.get(brief.get("topic"), ("", ""))[0]
    bench = BENCH_NAMES.get(ticket["bench"])
    purpose = PURPOSES.get(brief.get("purpose"), ("小样质检", ""))[0]
    count = ticket["task_count"]
    round_number = brief.get("round")
    number = f"{count} 题" if count is not None else "题数待确认"
    submitter = ticket.get("submitter")
    if ticket.get("public_author"):
        author = f"出题人 {ticket['public_author']}"
        if submitter and submitter != ticket["public_author"]:
            author += f"（{submitter} 送检）"
    elif submitter:
        author = f"{submitter} 送检 · 出题人待确认"
    else:
        author = "出题人待确认"
    subject = bench or (f"Bench 待确认（{topic}）" if topic else "Bench 待确认")
    if bench and not ticket.get("bench_declared"):
        subject += "（按名称推断）"
    title = f"{subject} · {number} · {author}"
    if round_number:
        title += f" · 第 {round_number} 轮"
    if focus:
        summary = f"核查{'、'.join(focus)}。"
    elif brief.get("purpose") == "recheck":
        summary = "复核上轮发现的问题及本版修订是否满足验收要求。"
    elif brief.get("purpose") == "acceptance":
        summary = "按验收口径核对本次交付的小样和相关材料。"
    elif brief.get("purpose") == "comparison":
        summary = "在 rollout 前核对本版与原基准的质量和预期难度。"
    elif bench or topic or count is not None:
        summary = "检查本批小样的题面、环境、判分及可用的运行证据。"
    else:
        summary = "送检记录待补充小样名称和本次质检范围。"
    return title, f"{purpose}。{summary}" if purpose != "小样质检" else summary
