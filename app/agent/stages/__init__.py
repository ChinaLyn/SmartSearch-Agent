"""编排各阶段：把 Agent Loop 拆成 ②~⑥ 五步，按执行顺序排列。

    retrieve → fuse → refine（自评补检）→ rerank → summarize

阶段之间通过 SearchState 传递中间结果，由 orchestrator.py 串联。
"""
