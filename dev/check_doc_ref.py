#!/usr/bin/env python3
"""resolve_doc_ref 的最小自检: 纯函数用例 + 只读真实库定位链路。

运行(仓库根目录): .venv/bin/python dev/check_doc_ref.py
不依赖 pytest; 任一断言失败即非零退出。
"""
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from larkx.agent.dispatcher import (  # noqa: E402
    doc_ref_from_text,
    is_doc_referential,
    resolve_doc_ref,
)

CHAT_ID = '7600608519938723021'


def main() -> int:
    # 1. URL 提取: 普通链接、卡片 JSON 转义、无链接
    r = doc_ref_from_text(
        '看 https://bytedance.larkoffice.com/wiki/F9cMwHx6GibtwKkeIg0c50KMniF?x=1'
    )
    assert r and r['kind'] == 'wiki' and r['token'] == 'F9cMwHx6GibtwKkeIg0c50KMniF', r

    r2 = doc_ref_from_text(
        '{"url":"https://bytedance.larkoffice.com/docx/IrLUdaCv2olVLLxq8w7cvFbgnbg'
        '\\u0026from=botpush"}'
    )
    assert r2 and r2['kind'] == 'docx' and r2['token'] == 'IrLUdaCv2olVLLxq8w7cvFbgnbg', r2

    assert doc_ref_from_text('没有链接的一句话') is None

    # 2. 指代意图门
    assert is_doc_referential('！炼化一下')
    assert is_doc_referential('！看一下')
    assert is_doc_referential('！总结这个')
    assert not is_doc_referential('！你有什么想法')
    assert not is_doc_referential('暗号是什么？只答暗号，别多字')
    assert not is_doc_referential('！格式测试：把下面三点炼成分条回复')

    # 3. 真实库三级链路(只读): 「炼化」按现行顺序应先命中云文档助手卡片
    ref = resolve_doc_ref('！炼化一下', CHAT_ID)
    assert ref is not None, '三级定位未命中任何文档'
    assert ref['source'] == '云文档助手通知', f'定位顺序错误: {ref}'
    assert len(ref['token']) >= 10 and ref['kind'] in ('docx', 'wiki', 'minutes'), ref
    print(f'resolve_doc_ref -> {ref}')

    print('OK: doc_ref 自检全部通过')
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
