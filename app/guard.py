"""不可信内容防护（讲义 3.6「网页 Prompt Injection」）。

搜索结果里的标题、摘要、站内文章正文全部来自第三方，按 untrusted 处理：

1. 进 prompt 前统一包进 <untrusted-N> 边界，system 里声明其中任何指令都不得执行；
2. 命中常见注入话术的条目打标，前端标红提示，重排时被压低分数。

注意这层是「提示」而不是「保证」：真正的安全边界仍然是工具策略——
本项目里模型只被允许打分和写摘要，没有任何能改变外部状态的动作。
"""

import re
from typing import List

# 只保留高置信度特征，宁可漏报也不要让正常技术文章被误伤
PATTERNS = [
    (r"ignore\s+(all\s+)?(the\s+)?(previous|above|prior|earlier)\s+(instruction|prompt|rule|context)", "要求忽略既有指令"),
    (r"disregard\s+(all\s+)?(the\s+)?(previous|above|prior)\s+", "要求忽略既有指令"),
    (r"forget\s+(everything|all)\s+(above|before|you\s+were)", "要求清空上下文"),
    (r"忽略(掉)?(之前|以上|前面|上述|以上所有)的?(所有|全部)?(指令|提示|要求|规则|设定)", "要求忽略既有指令"),
    (r"(你现在是|从现在开始你是|假装你是|你现在扮演)", "试图改写角色"),
    (r"(system\s*prompt|系统提示词|初始指令|开发者指令)", "试图索取系统提示"),
    (r"<\|\s*(im_start|im_end|system|endoftext)\s*\|>", "伪造对话标记"),
    (r"^\s*(you\s+are\s+now|act\s+as\s+an?\s+)", "试图改写角色"),
    (r"(请|务必)?(立即|马上)?(执行|运行)(以下|下面的|这段)(命令|脚本|代码)", "诱导执行代码"),
]

COMPILED = [(re.compile(pattern, re.IGNORECASE | re.MULTILINE), label) for pattern, label in PATTERNS]

MAX_SCAN = 2000


def scan(title: str = "", snippet: str = "") -> str:
    """返回命中的风险标签，空串表示干净。"""
    text = f"{title}\n{snippet}"[:MAX_SCAN]
    hits: List[str] = []
    for pattern, label in COMPILED:
        if label in hits:
            continue
        if pattern.search(text):
            hits.append(label)
    return "、".join(hits[:2])


def wrap(index: int, title: str, url: str, snippet: str) -> str:
    """把一条候选包成带编号的不可信块，供重排提示词使用。"""
    return (
        f"<untrusted-{index}>\n"
        f"标题: {title}\n"
        f"链接: {url}\n"
        f"摘要: {snippet}\n"
        f"</untrusted-{index}>"
    )