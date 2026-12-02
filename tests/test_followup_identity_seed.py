#!/usr/bin/env python3
"""无前缀续聊闸门的身份种子回归测试(2026-12-02 误挂 OK 事故)。

事故: _seed_activity_from_db 旧实现取「该话题最近一条 owner out 消息」,
但 bot 以 owner 账号发送, owner 在人类话题里的手动发言与 bot 回复同形,
活跃人类话题中 owner 两条间隔 <30min 的闲聊会伪造 bot 会话窗口, 导致
普通群消息被放行 -> 挂 OK 表情 + 派发 agent(地狱焚诀群 19:19/19:20)。

修复: 种子只认 sent-ids.log 台账中的 msg_id(bot/CLI 发送)。

运行(仓库根): .venv/bin/python tests/test_followup_identity_seed.py
不依赖 pytest; 任一断言失败即非零退出。
"""
import sqlite3
import sys
import tempfile
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from larkx.agent import dispatcher as D  # noqa: E402

OWNER = '6817593887960334337'
CHAT = '7613678490398772155'
TOPIC_HUMAN = '7714661383664635125'   # 事故话题 1
TOPIC_BOT = '7714664640671697923'     # 事故话题 2(用于合法对照)


def make_db(rows):
    """rows: list of (msg_id, anchor, create_time) 均为 owner out。"""
    tmp = tempfile.NamedTemporaryFile(suffix='.db', delete=False)
    tmp.close()
    con = sqlite3.connect(tmp.name)
    con.execute(
        'CREATE TABLE messages (msg_id TEXT, chat_id TEXT, anchor TEXT, '
        'sender_id TEXT, direction TEXT, create_time INTEGER)'
    )
    now = int(time.time())
    for mid, anchor, ts in rows:
        con.execute(
            'INSERT INTO messages VALUES (?,?,?,?,?,?)',
            (mid, CHAT, anchor, OWNER, 'out', now - ts),
        )
    con.commit()
    con.close()
    return tmp.name


def make_dispatcher(db_path, ledger):
    D.DB_DEFAULT_PATH = db_path
    D.load_sent_ids = lambda: set(ledger)  # type: ignore[assignment]
    return D.AgentDispatcher(backend=object(), reply_fn=None)


def followup_msg(msg_id, anchor, content='我也是 不过刷新就好了'):
    return {
        'msg_id': msg_id,
        'chat_id': CHAT,
        'chat_type': 2,
        'from_id': OWNER,
        'content': content,
        'anchor': anchor,
        'root_id': anchor,
        'in_thread': True,
    }


def main() -> int:
    now = int(time.time())

    # 用例 1(事故复现): 人类话题里只有 owner 手动消息(不在台账),
    # 即使 42s 前刚发过, 种子必须为 None, 无前缀消息必须被拒。
    db1 = make_db([
        ('human-old', TOPIC_HUMAN, 200),
        ('human-recent', TOPIC_HUMAN, 42),   # 事故种子: 19:19:04 手动消息
    ])
    d1 = make_dispatcher(db1, ledger=set())
    seed = d1._seed_activity_from_db(
        f'{CHAT}:{TOPIC_HUMAN}', {'msg_id': 'new-human-msg'}, OWNER)
    assert seed is None, f'人类手动消息不应成为种子, got {seed}'
    assert d1._followup_allowed(
        followup_msg('new-human-msg', TOPIC_HUMAN), OWNER) is False, \
        '人类话题的无前缀闲聊必须被闸门拒绝'
    print('OK 1: 人类话题 owner 手动消息不伪造续聊窗口')

    # 用例 2(合法续聊): 话题内有台账记录的 bot 回复(20s 前), 种子命中, 放行。
    db2 = make_db([
        ('bot-reply-1', TOPIC_BOT, 20),
        ('human-msg', TOPIC_BOT, 10),  # owner 手动消息, 不在台账, 应被跳过
    ])
    d2 = make_dispatcher(db2, ledger={'bot-reply-1'})
    seed = d2._seed_activity_from_db(
        f'{CHAT}:{TOPIC_BOT}', {'msg_id': 'new-followup'}, OWNER)
    assert seed is not None and abs(seed - (now - 20)) < 5, f'应取台账 bot 回复时间, got {seed}'
    assert d2._followup_allowed(
        followup_msg('new-followup', TOPIC_BOT), OWNER) is True, \
        'bot 活跃话题内的无前缀续聊必须放行'
    print('OK 2: 台账 bot 发送为种子, 合法话题续聊放行')

    # 用例 3(hunk2): 内存缓存的种子已过期, 但库里有新的台账 bot 发送 -> 重新播种放行。
    db3 = make_db([('bot-reply-fresh', TOPIC_BOT, 10)])
    d3 = make_dispatcher(db3, ledger={'bot-reply-fresh'})
    d3.active_sessions[f'{CHAT}:{TOPIC_BOT}'] = time.time() - 4000  # 陈旧缓存
    assert d3._followup_allowed(
        followup_msg('new-followup-2', TOPIC_BOT), OWNER) is True, \
        '过期缓存应触发重新播种'
    print('OK 3: 陈旧活动缓存按台账重新播种')

    # 用例 4: 台账 bot 发送也已超出窗口 -> 拒绝(fail-closed)。
    db4 = make_db([('bot-reply-old', TOPIC_BOT, 4000)])
    d4 = make_dispatcher(db4, ledger={'bot-reply-old'})
    assert d4._followup_allowed(
        followup_msg('new-followup-3', TOPIC_BOT), OWNER) is False, \
        '超出 followup_window 的种子必须拒绝'
    print('OK 4: 超窗台账活动 fail-closed')

    # 用例 5: bot 自己的回声 id 命中台账 -> 直接丢弃(防自回环)。
    db5 = make_db([('bot-echo', TOPIC_BOT, 5)])
    d5 = make_dispatcher(db5, ledger={'bot-echo'})
    assert d5._followup_allowed(
        followup_msg('bot-echo', TOPIC_BOT), OWNER) is False
    print('OK 5: 台账回声消息被丢弃')

    print('\n全部 5 个用例通过')
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
