import asyncio
import os
import sqlite3
import threading
import time
from urllib.parse import urlencode
import requests
import websockets
from loguru import logger
from .auth import LarkAuth
from .proto import builders, decoders, proto_pb2 as P
from .proto.ids import generate_access_key, generate_long_request_id, generate_request_id


class LarkClient:
    def __init__(self, auth: LarkAuth):
        self.auth = auth
        self.auth.require_valid()
        if not self.auth.app_key or not self.auth.user_id:
            self.auth.validate(fetch_profile=True)
            self.auth.save()
        self.loop = asyncio.new_event_loop()
        self._loop_started = False
        self._thread_chats = {}

    def build_ws_url(self) -> str:
        device_id = self.auth.device_id
        access_key = generate_access_key(f'2{self.auth.app_key}{device_id}f8a69f1719916z')
        ticket = self.auth.get_ticket()
        params = {
            'accept_encoding': 'gzip',
            'sdk_version': '7.72.8',
            'version_code': '7.72.8',
            'type': 'sdk_main',
            'platform': '',
            'terminal_type': '2',
            'device_model': '',
            'lark_version': '7.72.0',
            'net_status': '5',
            'lark_env': 'online',
            'request_id': generate_request_id(),
            'aid': '1',
            'fpid': '2',
            'device_id': device_id,
            'access_key': access_key,
            'ticket': ticket,
        }
        return f'{self.auth.region.ws_url}?{urlencode(params)}'

    @staticmethod
    def _wrap_frame(packet: P.Packet) -> bytes:
        frame = P.Frame()
        seconds = int(time.time())
        frame.seqid = seconds
        frame.logid = seconds
        frame.service = 1
        frame.method = 1
        entry = P.ExtendedEntry()
        entry.key = 'x-request-time'
        entry.value = str(int(time.time() * 1000))
        frame.headers.append(entry)
        frame.payloadType = 'pb'
        frame.payload = packet.SerializeToString()
        return frame.SerializeToString()

    async def send_ack(self, ws, sid: str):
        pkt = P.Packet()
        pkt.cmd = 1
        pkt.payloadType = 1
        pkt.sid = sid
        pkt.payload = b'\x08\x00'
        await ws.send(self._wrap_frame(pkt))

    async def send_heartbeat(self, ws):
        pkt = P.Packet()
        pkt.cmd = 4
        pkt.payloadType = 1
        await ws.send(self._wrap_frame(pkt))

    async def heartbeat_loop(self, ws, interval=30):
        try:
            while True:
                await asyncio.sleep(interval)
                await self.send_heartbeat(ws)
        except Exception as e:
            logger.warning(f'心跳停止: {e}')

    def _ensure_loop(self):
        if not self._loop_started:
            def run_loop(loop):
                asyncio.set_event_loop(loop)
                loop.run_forever()
            threading.Thread(target=run_loop, args=(self.loop,), daemon=True).start()
            self._loop_started = True

    async def connect_websocket(self, on_message):
        self._ensure_loop()
        url = self.build_ws_url()
        async with websockets.connect(url) as ws:
            logger.info('WS 已连接')
            heartbeat_task = asyncio.create_task(self.heartbeat_loop(ws))
            try:
                async for raw in ws:
                    try:
                        _, packet = decoders.parse_ws_frame(raw)
                        sid, cmd = (packet.get('sid'), packet.get('cmd'))
                        if sid is not None:
                            await self.send_ack(ws, sid)
                        if cmd != 6:
                            continue
                        for msg in decoders.decode_push_messages(raw):
                            if not msg.get('from_id'):
                                continue
                            asyncio.run_coroutine_threadsafe(self._dispatch(msg, on_message), self.loop)
                    except Exception as e:
                        logger.debug(f'跳过异常帧: {e}')
                        continue
            finally:
                heartbeat_task.cancel()

    async def _dispatch(self, msg, on_message):
        try:
            # 推送里没有会话模式,话题群的根消息要查过 chatMode 才能归到它自己的话题
            if msg['scope'] == 'chat' and msg.get('chat_type') == 2 and await asyncio.to_thread(self.is_thread_chat, msg['chat_id']):
                msg['scope'], msg['anchor'] = decoders.resolve_scope(msg['msg_id'], msg['msg_type'], 2, '', '', thread_chat=True)
            await on_message(msg)
        except Exception as e:
            logger.error(f'消息回调异常: {e}')

    def _gateway_post(self, packet: P.Packet) -> bytes:
        headers = {
            'content-type': 'application/x-protobuf',
            'accept': '*/*',
            'origin': self.auth.region.web_origin,
            'referer': self.auth.region.web_origin + '/',
            'user-agent': 'Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/150.0.0.0 Safari/537.36',
            'x-appid': self.auth.gateway_app_id,
            'x-command': str(packet.cmd),
            'x-command-version': '5.7.0',
            'x-lgw-os-type': '1',
            'x-lgw-terminal-type': '2',
            'x-source': 'web',
            'x-web-version': '3.9.32',
            'x-request-id': generate_long_request_id(),
        }
        resp = requests.post(self.auth.region.gateway_url, headers=headers, cookies=self.auth.cookies, data=packet.SerializeToString(), timeout=15)
        resp.raise_for_status()
        return resp.content

    def send_msg(self, text: str, chat_id: str, root_id: str=None, quote_to: str=None):
        """返回服务端分配的消息 id;未能确认发送成功(请求失败,或响应里拿不到 id)时返回 None。
        root_id: 话题/线程根(话题群或显式线程回复);quote_to: 主会话内联引用的目标消息 id。"""
        if quote_to:
            pkt = builders.build_send_message_packet(
                text, str(chat_id), generate_long_request_id(), root_id=str(quote_to), quote=True)
        else:
            thread_chat = bool(root_id) and self.is_thread_chat(chat_id)
            pkt = builders.build_send_message_packet(text, str(chat_id), generate_long_request_id(), root_id=root_id, thread_chat=thread_chat)
        try:
            content = self._gateway_post(pkt)
        except Exception as e:
            logger.error(f'发送消息失败: {e}')
            return None
        try:
            msg_id = builders.decode_put_message_response(content)
        except Exception as e:
            logger.error(f'服务端已接受发送请求,但响应解析失败,无法确认是否发出: {e}')
            return None
        if not msg_id:
            logger.error('服务端已接受发送请求,但响应里没有消息 id,无法确认是否发出')
            return None
        return msg_id

    # 卡片链路复用本机 lark-cli 的飞书 app(cli_a9f074df7179dbd2, 卡片页脚显示
    # 其应用名); clientId 必须是真实 appId, 乱填返回 1001。可用环境变量覆盖。
    CARD_APP_ID = os.environ.get('LARKX_CARD_APP_ID', 'cli_a9f074df7179dbd2')

    def send_markdown_card(self, markdown: str, chat_id: str) -> tuple:
        """以 owner 身份发飞书卡片渲染 Markdown。

        实测链路(2026-12-02): cmd=2070 card_utils.CardJsonToPB 把
        {"card": <卡片JSON>} 转成 CardContent 并返回 cardKey;
        cmd=2071 card_utils.SendPreviewCard 按 cardKey 发到 chatId,
        落库消息 type=14、sender=owner(消息 id 7714650598494309561 验证)。
        2071 响应不回消息 id, 用只读库等 WSS 回显回查。
        返回 (ok, msg_id): ok=False 表示链路失败; ok=True 时 msg_id 可能为 None。
        已知天花板: 2071 请求无 root/quote 字段, 卡片只进主会话流, 不能进话题线程。
        """
        envelope = builders.build_markdown_card_envelope(markdown)
        try:
            conv = self.api('card_utils.CardJsonToPBRequest',
                            {'jsonStr': envelope, 'clientId': self.CARD_APP_ID})
        except Exception as e:
            logger.error(f'卡片 JSON 转换失败: {e}')
            return (False, None)
        card_key = ((conv or {}).get('i18nCard') or {}).get('cardKey')
        if not card_key:
            logger.error(f'卡片转换未返回 cardKey: {conv}')
            return (False, None)
        try:
            sent = self.api('card_utils.SendPreviewCardRequest',
                            {'cardKey': card_key, 'chatId': int(chat_id),
                             'appId': self.CARD_APP_ID})
        except Exception as e:
            logger.error(f'卡片发送失败: {e}')
            return (False, None)
        if sent and sent.get('status') not in (0, None):
            logger.error(f'卡片发送业务错误: {sent}')
            return (False, None)
        return (True, self._latest_out_card_id(chat_id))

    def _latest_out_card_id(self, chat_id: str, wait: float = 6.0):
        """等 WSS 回显落库后, 从只读消息库取本会话最新 outgoing 卡片 id。"""
        from .config import DB_DEFAULT_PATH
        deadline = time.time() + wait
        since = int(time.time()) - 60
        while time.time() < deadline:
            try:
                con = sqlite3.connect(f'file:{DB_DEFAULT_PATH}?mode=ro', uri=True)
                row = con.execute(
                    "SELECT msg_id FROM messages WHERE chat_id=? AND msg_type=14 "
                    "AND direction='out' AND create_time>=? ORDER BY create_time DESC LIMIT 1",
                    (str(chat_id), since)).fetchone()
                con.close()
                if row:
                    return str(row[0])
            except Exception as e:
                logger.debug(f'回查卡片 msg_id 失败: {e}')
            time.sleep(1)
        return None

    def add_reaction(self, chat_id: str, message_id: str, emoji_key: str = 'OK') -> bool:
        """在指定消息上添加表情回应(reaction)。emoji_key 为飞书 reactionKey,
        如 OK(👌)、THUMBSUP(👍)、LOVE(❤️);可用 reactions.PullUsedReactionsRequest 查键表。"""
        try:
            resp = self.api('reactions.PutReactionRequest', {
                'messageId': str(message_id),
                'reactionType': str(emoji_key),
            })
            logger.info(f'表情回应已添加 key={emoji_key} msg={message_id} resp={resp}')
            return True
        except Exception as e:
            logger.error(f'添加表情回应失败 msg={message_id} key={emoji_key}: {e}')
            return False

    def search(self, query: str):
        pkt = builders.build_search_packet(query, generate_long_request_id(), self.auth.region.locale)
        return builders.decode_search_response(self._gateway_post(pkt))

    def create_chat(self, user_id: str):
        pkt = builders.build_create_chat_packet(str(user_id), generate_long_request_id())
        return builders.decode_put_chat_response(self._gateway_post(pkt))

    def get_user_name(self, user_id: str, chat_id: str):
        try:
            pkt = builders.build_user_info_packet(str(user_id), str(chat_id), generate_long_request_id())
            return builders.decode_user_info_response(self._gateway_post(pkt), self.auth.region.locale)
        except Exception:
            return None

    def mark_read(self, chat_id: str, max_position: int, message_ids=None) -> bool:
        data = {'chatId': str(chat_id), 'maxPosition': int(max_position)}
        if message_ids:
            data['messageIds'] = [str(m) for m in message_ids]
        try:
            self.api('messages.PutReadMessagesRequest', data)
            return True
        except Exception as e:
            logger.debug(f'标记已读失败: {e}')
            return False

    def get_group_name(self, chat_id: str):
        try:
            pkt = builders.build_group_info_packet(str(chat_id), generate_long_request_id())
            return builders.decode_group_info_response(self._gateway_post(pkt))
        except Exception:
            return None

    def api(self, type_or_cmd, data: dict=None, raw: bytes=None):
        from .proto import gateway
        cmd, req_cls, resp_cls = gateway.resolve_cmd(type_or_cmd)
        req_msg = None
        if req_cls is not None:
            req_msg = gateway.request_from_dict(req_cls, data or {})
        pkt = gateway.build_packet(cmd, generate_long_request_id(), req_msg=req_msg, req_bytes=raw if req_msg is None else None)
        content = self._gateway_post(pkt)
        resp_pkt = P.Packet()
        resp_pkt.ParseFromString(content)
        if resp_cls is not None and resp_pkt.payload:
            return gateway.response_to_dict(resp_cls, resp_pkt.payload)
        from protobuf_to_dict import protobuf_to_dict
        return protobuf_to_dict(resp_pkt)

    def get_chat_info(self, chat_id: str):
        resp = self.api('chats.PullChatsByIdsRequest', {'chatIds': [str(chat_id)]})
        chats = (resp or {}).get('chats') or {}
        for _, chat in chats.items():
            return chat
        return None

    def is_thread_chat(self, chat_id: str) -> bool:
        chat_id = str(chat_id)
        if chat_id not in self._thread_chats:
            try:
                info = self.get_chat_info(chat_id)
            except Exception as e:
                logger.debug(f'查询会话模式失败,按普通会话处理: {e}')
                return False
            if info is None:
                return False
            self._thread_chats[chat_id] = decoders.is_thread_chat(info)
        return self._thread_chats[chat_id]

    def pull_history(self, chat_id: str, positions, save_storage=None):
        resp = self.api('messages.PullMessagesByPositionsRequest', {'chatId': str(chat_id), 'positions': [int(p) for p in positions]})
        messages = (resp or {}).get('messages') or {}
        thread_chat = self.is_thread_chat(chat_id)
        out = []
        for pos_key, v in sorted(messages.items(), key=lambda kv: int(kv[0])):
            message_type = decoders.enum_to_int(v.get('type', 0))
            chat_type = decoders.enum_to_int(v.get('chatType', 0))
            summary, data = decoders.decode_message_content(message_type, v.get('content', b''))
            root_id = v.get('rootId') or ''
            scope, anchor = decoders.resolve_scope(v.get('id'), message_type, chat_type, root_id, v.get('threadId') or '', thread_chat)
            _tid = str(v.get('threadId') or '')
            _mid = str(v.get('id') or '')
            msg = {'msg_id': v.get('id'), 'msg_type': message_type, 'msg_type_name': decoders.MSG_TYPE_NAMES.get(message_type, str(message_type)), 'from_id': v.get('fromId'), 'chat_id': v.get('chatId') or v.get('channelId') or str(chat_id), 'chat_type': chat_type, 'chat_type_name': decoders.CHAT_TYPE_NAMES.get(chat_type, str(chat_type)), 'scope': scope, 'anchor': anchor, 'in_thread': bool(_tid) and _tid != _mid, 'at_me': False, 'root_id': root_id, 'parent_id': v.get('parentId') or '', 'cid': v.get('cid') or '', 'position': v.get('position') or int(pos_key), 'create_time': v.get('createTime'), 'content': summary, 'content_data': data}
            out.append(msg)
            if save_storage is not None:
                try:
                    save_storage.save_message(msg)
                except Exception:
                    pass
        return out
