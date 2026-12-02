import asyncio
import json
import re
import shutil
import sqlite3
import subprocess
import time
from datetime import datetime
from xml.sax.saxutils import escape, quoteattr

from loguru import logger

from ..config import DB_DEFAULT_PATH, load_config, load_sent_ids

INSTRUCTIONS = '以上是飞书会话里新到的一条消息(XML 里有会话/发送者/内容)。你是这个数字人,完整对话历史你都有。如果对方也是机器人且只是互相客套寒暄,直接结束不要再接话。'
OUTPUT_RULES = '不需要回复就直接结束,不要解释、不要复述消息。'

# 飞书资料读取规则:文档链接可能不在触发消息里(如「炼化一下」指代云文档助手
# 通知卡片中的文档),必须按确定性顺序定位并读全文,禁止凭会话上下文猜测指代。
# __CHAT_ID__ 在 handle_message 中替换为当前会话 id。
DOC_RULES = '''飞书资料规则(任务涉及文档/链接,或「看一下/炼化/总结/这个/那条」等指代时必须执行):
1. 触发消息含飞书链接(bytedance.larkoffice.com / feishu.cn 的 /docx/ /wiki/ /minutes/)或文档 token 时,先读全文再回答,禁止凭标题编造内容:
   lark-cli docs +fetch --doc "<URL或token>" --doc-format markdown --as bot
   需要评论时: lark-cli drive +list-comments --url "<URL>" --solved-status all --page-size 100 --as bot
   (默认 --as bot;本机 lark-cli user 身份未登录,不要试 --as user。)
2. 触发消息没有链接且指代不明时,按下面顺序用本地消息库定位对象,命中后执行第 1 步读全文。严禁把本会话更早处理过的文档或上一条长答当成指代对象:
   a) 文档通知卡片(点赞/评论/权限/所有权转移)在「云文档助手」会话,先查最近 5 条(实测这是「刚收到文档通知就说炼化/看一下」场景的命中点):
      sqlite3 -readonly /Users/bytedance/.larkx/messages.db "SELECT datetime(create_time,'unixepoch','+8 hours'), substr(content, instr(content,'larkoffice.com')-50, 300) FROM messages WHERE chat_name='云文档助手' AND content LIKE '%larkoffice.com%' ORDER BY create_time DESC LIMIT 5;"
   b) 再查本会话最近的文档链接(本地全量库;`lark history` 只给最近窗口,旧链接会漏掉):
      sqlite3 -readonly /Users/bytedance/.larkx/messages.db "SELECT datetime(create_time,'unixepoch','+8 hours'), substr(content, instr(content,'larkoffice.com')-50, 300) FROM messages WHERE chat_id='__CHAT_ID__' AND content LIKE '%larkoffice.com%' ORDER BY create_time DESC LIMIT 5;"
   c) 仍没有再跨会话查文档路径链接(群聊分享会刷屏,故只取 /docx/ /wiki/ 路径并按时间倒序):
      sqlite3 -readonly /Users/bytedance/.larkx/messages.db "SELECT datetime(create_time,'unixepoch','+8 hours'), chat_name, substr(content, instr(content,'larkoffice.com')-50, 200) FROM messages WHERE content LIKE '%/docx/%' OR content LIKE '%/wiki/%' ORDER BY create_time DESC LIMIT 10;"
   d) 从卡片 JSON 取 URL 或 token(内容里的 \\u0026 是 & 的转义;用不带查询参数的基础 URL 或路径 token 即可)。
3. 三步都找不到确定对象时,只回复一句请用户发文档链接,不要猜测。
4. 炼化/总结必须基于读到的全文,按 STYLE_RULE 分段输出: 一句结论 + 逐条短行骨架与关键数字,禁止整段密集文字;用户明确要求详细展开时才铺章节。'''

# 回复风格: owner 要求简洁但必须分段可读(2026-12-02 17:41 密集长段反馈后修订)。
STYLE_RULE = (
    '回复排版(硬性): 简洁但必须分段, 禁止把多个要点写成一整段密集文字。'
    '一句话能答的短问直接一句; 含多个要点/步骤/条目时, 每个要点单独成行, '
    '用「1. 2. 3.」或「•」开头, 要点之间换行; 内容分块时用短标题并空行。'
    '炼化/总结先给一句结论, 再用逐条短行列出骨架与关键数字, 每条压成短语, '
    '不要把多个要点塞进括号连成一段。'
    '只保留信息增量: 不寒暄、不铺垫、不复述问题、不描述操作过程。'
    'lark send 的文本参数里直接写真实换行(命令中回车), 不要写字面 \\n。'
)

# Markdown 卡片规则: 结构化长回复走 `lark send --md`(owner 身份卡片渲染,
# 链路 cmd 2070+2071, 只发主会话流); 线程/引用回复仍走纯文本 --root/--quote。
# __CHAT_ID__ 在 handle_message 中替换。
MD_RULE = (
    'Markdown 渲染规则: 炼化/总结/多要点/步骤/对比等结构化回复, 用卡片发送, 正文写标准 Markdown: '
    'lark send __CHAT_ID__ "<markdown 正文>" --md。'
    '卡片支持子集: **加粗**、- 或 1. 列表、[文字](链接)、`行内代码`、真实换行; '
    '不要用 # 标题(用 **加粗短标题** 单独一行代替)、不要表格、不要 HTML; '
    '不要在正文里演示 Markdown 语法本身(不要把 ** 或 []() 放进代码示例, 卡片解析器会把反引号内的语法符号也渲染掉)。'
    '一句话短答不用卡片, 用普通 lark send; 上面 reply_rule 指定 --root/--quote 的线程或引用回复, '
    '一律普通文本(不加 --md), 排版仍遵守 STYLE_RULE。'
)


# --- 文档指代确定性定位 + 预取(2026-12-02) ---
# 原 DOC_RULES 让模型每轮自己跑三级 sqlite 定位和 lark-cli 拉全文, 实测三次
# 「炼化」两次错对象、5~8 次工具往返。定位顺序与 DOC_RULES 第 2 条保持一致,
# 收进代码后命中即把全文注入 prompt, 模型只负责基于全文回答。
DOC_REF_KEYWORDS = (
    '看一下', '看下', '看看', '炼化', '总结', '摘要', '概括',
    '这个', '那条', '这篇', '那篇', '文档', '链接', '读一下',
)
DOC_PATH_RE = re.compile(r'/(docx|wiki|minutes|docs)/([A-Za-z0-9]+)')
LARK_CLI = shutil.which('lark-cli') or '/opt/homebrew/bin/lark-cli'
DOC_FETCH_TIMEOUT = 90


def is_doc_referential(content: str) -> bool:
    """消息是否在指文档: 含飞书文档路径, 或命中指代关键词。"""
    c = content or ''
    return bool(DOC_PATH_RE.search(c)) or any(k in c for k in DOC_REF_KEYWORDS)


def doc_ref_from_text(text: str) -> dict | None:
    """从消息正文或卡片 JSON 中取第一个飞书文档路径 token。"""
    m = DOC_PATH_RE.search(text or '')
    if not m:
        return None
    kind = 'docx' if m.group(1) == 'docs' else m.group(1)
    token = m.group(2)
    return {'kind': kind, 'token': token,
            'url': f'https://bytedance.larkoffice.com/{kind}/{token}'}


def resolve_doc_ref(content: str, chat_id: str) -> dict | None:
    """按 DOC_RULES 第 2 条顺序定位: 触发消息链接 -> 云文档助手卡片
    -> 本会话全量库 -> 跨会话 /docx//wiki/ 链接。只读, 找不到返回 None。"""
    ref = doc_ref_from_text(content)
    if ref:
        ref['source'] = '触发消息链接'
        return ref
    con = sqlite3.connect(f'file:{DB_DEFAULT_PATH}?mode=ro', uri=True)
    try:
        steps = (
            ('云文档助手通知',
             "chat_name = '云文档助手' AND content LIKE '%larkoffice.com%'", ()),
            ('本会话文档链接',
             "chat_id = ? AND content LIKE '%larkoffice.com%'", (str(chat_id),)),
            ('跨会话文档链接',
             "(content LIKE '%/docx/%' OR content LIKE '%/wiki/%')", ()),
        )
        for source, where, params in steps:
            rows = con.execute(
                f'SELECT content FROM messages WHERE {where} ORDER BY create_time DESC LIMIT 20',
                params,
            ).fetchall()
            for (row_content,) in rows:
                ref = doc_ref_from_text(row_content or '')
                if ref:
                    ref['source'] = source
                    return ref
    finally:
        con.close()
    return None


def fetch_doc_markdown(token: str) -> str | None:
    """用 bot 身份拉文档全文(同 DOC_RULES 第 1 条命令); 失败返回 None 走模型兜底。"""
    try:
        p = subprocess.run(
            [LARK_CLI, 'docs', '+fetch', '--doc', token,
             '--doc-format', 'markdown', '--as', 'bot'],
            capture_output=True, text=True, timeout=DOC_FETCH_TIMEOUT,
        )
        if p.returncode != 0:
            logger.warning(f'文档预取失败 token={token} rc={p.returncode}: {p.stderr[:200]}')
            return None
        data = json.loads(p.stdout)
        return ((data.get('data') or {}).get('document') or {}).get('content') or None
    except Exception as e:
        logger.warning(f'文档预取异常 token={token}: {e}')
        return None


def build_doc_context_block(ref: dict, markdown: str) -> str:
    return (
        '【dispatcher 已确定性定位并预取的文档】\n'
        f"定位来源: {ref['source']}\n"
        f"类型: {ref['kind']}  token: {ref['token']}  URL: {ref['url']}\n"
        '本次任务的指代对象就是该文档。炼化/总结必须基于此全文, 保留章节结构、'
        '关键数字与结论; 正文里的 <cite> 子文档引用只是链接清单, 不是该文档内容, '
        '不要展开或编造。\n'
        '--- 文档全文开始 ---\n'
        f'{markdown}\n'
        '--- 文档全文结束 ---'
    )


DOC_PREFETCH_RULE = (
    '飞书资料规则(代码已完成定位与预取): 文档全文已在上方【dispatcher 已确定性定位并预取的文档】块中, '
    '直接基于全文回答, 不要再跑 sqlite 定位或 lark-cli docs +fetch。'
    '需要评论时执行: lark-cli drive +list-comments --url "<URL或token>" '
    '--solved-status all --page-size 100 --as bot。输出仍遵守 STYLE_RULE 与 MD_RULE。'
)


def thread_root(msg: dict) -> str:
    """消息所在话题/线程的根消息 id; 不在线程内返回 ''。

    话题群(chat_type=3)与群线程由 decoder.resolve_scope 写入 anchor;
    P2P(chat_type=1)的 anchor 被 resolve_scope 强制为空, 线程消息改由
    decoder 的 in_thread(threadId/isReplyInThread)标记, 根取 root_id。
    """
    anchor = str(msg.get('anchor') or '')
    if anchor:
        return anchor
    if msg.get('in_thread'):
        return str(msg.get('root_id') or '')
    return ''


def _reply_target(msg: dict, mode: str = 'auto') -> tuple:
    """决定内容回复的目标与样式,返回 (target_id, style)。

    style='quote':主会话内联引用(--quote;包带 rootId/parentId 但不带
      isReplyInThread,A/B 实测消息留在主位置流,即 Lark 的引用回复)。
    style='root' :话题/线程回复(--root;普通会话置 isReplyInThread 进线程,
      话题群用 anchor 话题根且不置该标志)。

    mode:
      auto    智能:话题/线程内 -> root 回同一话题(根由 thread_root 统一解析);
              普通主会话 -> quote 引用触发消息, 长文可由模型改选 --root。
      message 强制 quote 触发消息本身。
      topic   强制 root:优先线程根, 退化为触发消息。
    """
    msg_id = str(msg.get('msg_id') or '')
    mode = (mode or 'auto').strip().lower()
    root = thread_root(msg)
    if mode == 'message':
        return msg_id, 'quote'
    if mode == 'topic':
        return (root or msg_id), 'root'
    anchor = str(msg.get('anchor') or '')
    if anchor:
        # 话题群/群线程的 anchor 即话题根; P2P 线程 anchor 为空但 root 已解析
        return anchor, 'root'
    if root:
        return root, 'root'
    return msg_id, 'quote'


def _ts(msg: dict) -> str:
    t = msg.get('create_time')
    if not t:
        return ''
    try:
        return datetime.fromtimestamp(int(t)).strftime('%Y-%m-%d %H:%M:%S')
    except Exception:
        return str(t)


def build_xml_message(m: dict) -> str:
    lines = ['<message>']
    lines.append(f'  <chat id={quoteattr(str(m.get("chat_id")))} name={quoteattr(str(m.get("_chat_name") or ""))} type={quoteattr(str(m.get("chat_type_name") or ""))} anchor={quoteattr(str(m.get("anchor") or ""))}/>')
    lines.append(f'  <sender id={quoteattr(str(m.get("from_id")))} name={quoteattr(str(m.get("_sender_name") or ""))}/>')
    if m.get('at_me'):
        lines.append('  <at_me>true</at_me>')
    lines.append(f'  <time>{escape(_ts(m))}</time>')
    lines.append(f'  <content>{escape(str(m.get("content") or ""))}</content>')
    lines.append('</message>')
    return '\n'.join(lines)


class SessionWorker:
    def __init__(self, dispatcher, session_key: str):
        self.dispatcher = dispatcher
        self.session_key = session_key
        self.queue = asyncio.Queue()
        self.task = asyncio.create_task(self._run())

    async def _run(self):
        while True:
            msg = await self.queue.get()
            try:
                await self.dispatcher.handle_message(self.session_key, msg)
            except Exception as e:
                logger.error(f'处理消息异常 [{self.session_key}]: {e}')


class AgentDispatcher:
    def __init__(self, backend, reply_fn, react_fn=None):
        self.cfg = load_config()
        self.backend = backend
        self.reply_fn = reply_fn
        self.react_fn = react_fn
        self.workers = {}
        # session_key -> 最近一次放行消息的 epoch; 无前缀续聊的窗口判据
        self.active_sessions: dict[str, float] = {}

    def session_key_of(self, msg: dict) -> str:
        scope = self.cfg['context_scope']
        if scope == 'global':
            return 'global'
        if scope == 'chat':
            return str(msg.get('chat_id'))
        return f"{msg.get('chat_id')}:{msg.get('anchor') or ''}"

    def _seed_activity_from_db(self, key: str, msg: dict, my_user_id: str) -> float | None:
        """重启后内存活动表为空: 只用「经本代码库发出」的消息(sent-ids 台账)补种子。

        bot 经 owner 账号的逆向网页协议发送, 故 owner 手动客户端消息与 bot/CLI
        发送在 messages 库里同为 sender_id=owner、direction='out'; 旧实现取
        「最近一条 owner out 消息」当 bot 活动信号, 会被活跃人类话题里 owner
        自己的连续发言伪造出 30 分钟窗口(2026-12-02 误挂 OK/误派发事故,
        地狱焚诀群两条人类闲聊被放行)。台账 id 仅来自 cmd_send 与 daemon
        reply_fn 的成功发送, owner 手动客户端消息不在其中。
        """
        try:
            sent_ids = load_sent_ids()
            if not sent_ids:
                return None
            chat_id, _, anchor = key.partition(':')
            window = float(self.cfg.get('followup_window', 1800) or 1800)
            # 只有窗口内的种子有用; 时间下界把扫描限制在单话题窗口内的 out 行。
            # LIMIT 500 仅为异常刷屏兜底, 不依赖裸 LIMIT N 的行数运气。
            since = int(time.time()) - int(window) - 1
            exclude = str(msg.get('msg_id') or '')
            con = sqlite3.connect(f'file:{DB_DEFAULT_PATH}?mode=ro', uri=True)
            rows = con.execute(
                'SELECT msg_id, create_time FROM messages '
                'WHERE chat_id=? AND COALESCE(anchor,"")=? AND sender_id=? '
                "AND direction='out' AND create_time>=? "
                'ORDER BY create_time DESC LIMIT 500',
                (chat_id, anchor, str(my_user_id), since),
            ).fetchall()
            con.close()
            ts = None
            for mid, create_ts in rows:
                mid_s = str(mid or '')
                # 保留自排除: 挡掉台账检查之后当前回声 id 才被追加的竞态。
                if not create_ts or mid_s == exclude or mid_s not in sent_ids:
                    continue
                ts = float(create_ts)
                self.active_sessions[key] = ts
                break
            return ts
        except Exception as e:
            logger.debug(f'续聊活动种子查询失败 key={key}: {e}')
            return None

    def _followup_allowed(self, msg: dict, my_user_id: str) -> bool:
        """话题/线程内的无前缀消息是否作为续聊放行。

        owner 明确规则(2026-12-02): 只有「话题里」的后续消息可以不带 ！;
        主会话流(含普通内联引用回复)一律仍需前缀, 避免无边界指代误触发。
        条件: 开关开; 发送者是登录账号本人(白名单另有 include_senders 兜底);
        消息在话题/线程内(thread_root 统一解析: anchor 或 P2P 的 in_thread+root_id);
        不是 agent 自己发出的消息回声(sent-ids.log 台账); 会话在续聊窗口内
        (内存活动表, 重启后用消息库最近 owner 消息补种子)。
        """
        if not self.cfg.get('followup_prefixless', True):
            return False
        if str(msg.get('from_id')) != str(my_user_id):
            return False
        if not thread_root(msg):
            logger.info(f'owner 无前缀消息不在话题/线程内, 按规则忽略 msg={msg.get("msg_id")}')
            return False
        msg_id = str(msg.get('msg_id') or '')
        if msg_id and msg_id in load_sent_ids():
            logger.info(f'无前缀消息命中发送台账, 判定为 bot 回声并丢弃 msg={msg_id}')
            return False
        key = self.session_key_of(msg)
        window = float(self.cfg.get('followup_window', 1800) or 1800)
        last = self.active_sessions.get(key)
        # 缺种或缓存已出窗都重新播种: 旧实现把首次查到的(可能过期的) ts 永久
        # 缓存, 长跑进程跨窗口后即使有新的台账发送也不再查库。
        if last is None or time.time() - last > window:
            seeded = self._seed_activity_from_db(key, msg, my_user_id)
            if seeded is not None:
                last = seeded
        if not last:
            return False
        if time.time() - last > window:
            return False
        logger.info(f'无前缀续聊放行 key={key} root={thread_root(msg)} msg={msg_id} 距上次活动 {time.time() - last:.0f}s')
        return True

    def should_handle(self, msg: dict, my_user_id: str) -> bool:
        t = self.cfg.get('triggers') or {}
        content = (msg.get('content') or '').strip()
        # 自己的消息默认不进队列(防自回环)。设了触发前缀时放行:agent 的回复不带前缀,
        # 前缀过滤已经把回环挡住,允许自己和自己的数字人对话。
        if str(msg.get('from_id')) == str(my_user_id) and not t.get('prefix'):
            return False
        chat_id = str(msg.get('chat_id'))
        sender_id = str(msg.get('from_id'))
        type_name = {1: 'p2p', 2: 'group', 3: 'topic_group'}.get(msg.get('chat_type'), '')
        if t.get('prefix') and (not content.startswith(t['prefix'])):
            # 无前缀: 仅活跃会话内 owner 本人的续聊消息放行(见 _followup_allowed)
            return self._followup_allowed(msg, my_user_id)
        chat_types = t.get('chat_types') or []
        if chat_types and type_name not in chat_types:
            return False
        include = [str(x) for x in t.get('include_chats') or []]
        if include and chat_id not in include:
            return False
        exclude = [str(x) for x in t.get('exclude_chats') or []]
        if exclude and chat_id in exclude:
            return False
        senders = [str(x) for x in t.get('include_senders') or []]
        if senders and sender_id not in senders:
            return False
        keywords = t.get('keywords') or []
        if keywords and (not any((kw in content for kw in keywords))):
            return False
        if t.get('group_at_only') and type_name in ('group', 'topic_group') and (not msg.get('at_me')):
            return False
        return True

    async def submit(self, msg: dict, chat_name: str='', sender_name: str='', my_user_id: str=''):
        if not self.should_handle(msg, my_user_id):
            return
        cmd, remainder = self._parse_command(msg.get('content') or '')
        key = self.session_key_of(msg)
        chat_id = str(msg['chat_id'])
        reply_target, reply_style = _reply_target(msg, str(self.cfg.get('reply_mode', 'auto')))
        root_id = reply_target if reply_style == 'root' else None
        quote_id = reply_target if reply_style == 'quote' else None
        if cmd == 'clear':
            self._drain_queue(key)
            self.backend.reset_session(key)
            if not remainder:
                await self.reply_fn(chat_id, '✅ 已开启新会话', root_id=root_id, quote_id=quote_id)
                return
        elif cmd == 'stop':
            n = self._drain_queue(key)
            if not remainder:
                await self.reply_fn(chat_id, f'⏹ 已清空 {n} 条排队消息' if n else '⏹ 队列已清空',
                                    root_id=root_id, quote_id=quote_id)
                return
        msg = dict(msg)
        if cmd:
            msg['content'] = remainder
        msg['_chat_name'] = chat_name
        msg['_sender_name'] = sender_name
        # 即时反馈：在触发消息上挂一个表情回应(reaction)，不发独立表情消息。
        if cmd is None and self.cfg.get('ack_emoji'):
            emoji_key = str(self.cfg['ack_emoji'])
            if self.react_fn is not None:
                await self.react_fn(msg, emoji_key)
            else:
                await self.reply_fn(chat_id, emoji_key, root_id)
        if key not in self.workers:
            self.workers[key] = SessionWorker(self, key)
        self.active_sessions[key] = time.time()
        await self.workers[key].queue.put(msg)

    def _parse_command(self, content: str):
        t = self.cfg.get('triggers') or {}
        prefix = t.get('prefix') or ''
        c = content.strip()
        if prefix and c.startswith(prefix):
            c = c[len(prefix):].lstrip()
        for cmd in ('/clear', '/stop'):
            if c == cmd:
                return cmd[1:], ''
            if c.startswith(cmd) and len(c) > len(cmd) and (c[len(cmd)] in (' ', '\t', '\n')):
                return cmd[1:], c[len(cmd):].strip()
        return None, None

    def _drain_queue(self, key) -> int:
        w = self.workers.get(key)
        if not w:
            return 0
        n = 0
        while True:
            try:
                w.queue.get_nowait()
                n += 1
            except asyncio.QueueEmpty:
                return n

    async def _doc_context(self, msg: dict, chat_id: str) -> tuple[str, str]:
        """文档指代回合: 代码侧确定性定位并预取全文。

        返回 (doc_block, doc_rules):
        - 非文档回合: 两者皆空, 不注入 DOC_RULES, 缩短每轮 prompt;
        - 定位/预取成功: 注入全文块 + DOC_PREFETCH_RULE;
        - 是文档回合但定位或拉取失败: 回退完整 DOC_RULES, 由模型自查。
        """
        content = str(msg.get('content') or '')
        if not is_doc_referential(content):
            return '', ''
        ref = resolve_doc_ref(content, chat_id)
        if not ref:
            logger.info(f'文档指代未定位到对象 msg={msg.get("msg_id")}, 回退模型自查规则')
            return '', DOC_RULES.replace('__CHAT_ID__', chat_id)
        markdown = await asyncio.to_thread(fetch_doc_markdown, ref['token'])
        if not markdown:
            return '', DOC_RULES.replace('__CHAT_ID__', chat_id)
        logger.info(
            f'文档预取命中 source={ref["source"]} kind={ref["kind"]} '
            f'token={ref["token"]} chars={len(markdown)}'
        )
        return build_doc_context_block(ref, markdown), DOC_PREFETCH_RULE

    async def handle_message(self, session_key: str, msg: dict):
        body = build_xml_message(msg)
        chat_id = str(msg['chat_id'])
        reply_mode = str(self.cfg.get('reply_mode', 'auto'))
        reply_target, reply_style = _reply_target(msg, reply_mode)
        msg_id = str(msg.get('msg_id') or '')
        logger.info(
            f'回复路由 mode={reply_mode} structural={reply_style} target={reply_target} '
            f'chat_type={msg.get("chat_type")} anchor={msg.get("anchor") or ""}'
        )
        if reply_mode == 'message':
            reply_rule = (
                f'要回复就执行(内联引用回复): lark send {chat_id} "<回复内容>" --quote {reply_target}'
            )
        elif reply_mode == 'topic':
            reply_rule = (
                f'要回复就执行(话题/线程回复): lark send {chat_id} "<回复内容>" --root {reply_target}'
            )
        elif reply_style == 'root':
            # 触发消息本身在话题/线程内:结构上必须回到同一主题,不让模型另选样式
            reply_rule = (
                f'该消息位于话题/线程 {reply_target} 内,回复必须进同一主题,执行: '
                f'lark send {chat_id} "<回复内容>" --root {reply_target}。'
                '线程内回复不支持 --md 卡片,必须用普通文本。'
            )
        else:
            # 普通会话:由模型按内容在「内联引用」「Markdown 卡片」「开话题线程」间判断
            reply_rule = (
                '回复方式按内容三选一:\n'
                f'1) 内联引用(默认):短问答、结论、闲聊、一次性回答、私聊,或拿不准时 —— '
                f'lark send {chat_id} "<回复内容>" --quote {msg_id}\n'
                f'2) Markdown 卡片:长篇结构化炼化/总结/报告/多要点,需要排版渲染 —— '
                f'lark send {chat_id} "<markdown>" --md(卡片在主会话流,不带引用)\n'
                f'3) 话题线程:回答很长且预期多轮讨论、或用户明确要话题 —— '
                f'lark send {chat_id} "<回复内容>" --root {msg_id}\n'
                '判据:简短直接用 1);结构化但一次性阅读用 2);适合持续讨论才用 3)。'
            )
        md_rules = MD_RULE.replace('__CHAT_ID__', chat_id)
        doc_block, doc_rules = await self._doc_context(msg, chat_id)
        rule_parts = [reply_rule]
        if doc_rules:
            rule_parts.append(doc_rules)
        if doc_block:
            rule_parts.append(doc_block)
        rule_parts.extend([STYLE_RULE, md_rules, OUTPUT_RULES])
        rules = '\n'.join(rule_parts)
        if self.cfg.get('system_prompt'):
            instructions = self.cfg['system_prompt'] + '\n' + rules
        else:
            instructions = INSTRUCTIONS + '\n' + rules
        prompt = body + '\n\n' + instructions
        out = await self.backend.run(session_key, prompt, chat_id=chat_id, anchor=(msg.get('anchor') or ''))
        if out:
            logger.debug(f'[{session_key}] agent 输出: {out[:200]}')
