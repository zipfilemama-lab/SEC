"""Single TDM SSE consumer for the configured SEC group (unencrypted Bot API)."""
import json
import os
import queue
import sqlite3
import threading
import time
from email.utils import parsedate_to_datetime
from pathlib import Path

import requests
import sseclient
from tdm_rate_limiter import limited_request
from config import DATA_DIR, get_env_bool
from tdm_client import TDMClient
from tdm_speaker_commands import TDMSpeakerCommands
from speaker_controller import SpeakerController


class TDMCommandDispatcher:
    def __init__(self, servo_listener=None):
        self.client = TDMClient()
        self.reply_client = TDMClient()
        self.reply_lock = threading.Lock()
        self.pending_lock = threading.Lock()
        self.pending = {'message': 0, 'event': 0}
        self.replies = queue.Queue(maxsize=32)
        self.finished = threading.Event()
        self.ack_client = TDMClient()
        self.servo = servo_listener
        # Servo callbacks and speech callbacks may both send replies.
        if self.servo is not None:
            self.servo.safe_send_text = self.reply
        self.speaker = None
        if get_env_bool('SPEAKER_ENABLED', False):
            try:
                self.speaker = SpeakerController(self.reply)
            except Exception as exc:
                print('[SPEAKER INIT ERROR]', exc)
        self.speech = TDMSpeakerCommands(self.speaker, self.reply)
        self.url = os.getenv('TDM_SSE_BASE', 'https://pusher.tdm.mos.ru').rstrip('/') + '/api/v2/events/bot'
        self.db_path = Path(DATA_DIR) / 'tdm_voice_clean_ids.sqlite3'

    def reply(self, text):
        # Never block SSE reception or the speech worker on an outgoing reply.
        try:
            self.replies.put_nowait(str(text))
            return True
        except queue.Full:
            print('[TDM REPLY] Queue full; reply skipped', flush=True)
            return False

    def _reply_loop(self):
        while not self.finished.is_set():
            try:
                text = self.replies.get(timeout=0.5)
            except queue.Empty:
                continue
            try:
                self.reply_client.send_text_message(text)
            except Exception as exc:
                print('[TDM REPLY ERROR]', exc, flush=True)
            finally:
                self.replies.task_done()

    def _mark_ack(self, kind, value):
        with self.pending_lock:
            self.pending[kind] = max(self.pending[kind], int(value))

    def _flush_acks(self):
        # The API confirms cumulative IDs, so a burst needs only one request
        # per kind for the configured group. Never discard a failed ACK.
        for kind in ('message', 'event'):
            with self.pending_lock:
                value = self.pending[kind]
            if not value:
                continue
            if kind == 'message':
                url = f'{self.ack_client.api_base}/botapi/v1/messages/confirm/{self.ack_client.workspace_id}/{self.ack_client.group_id}'
                body = {'lastMessageId': value}
            else:
                url = f'{self.ack_client.api_base}/botapi/v1/groups/confirmEvents/{self.ack_client.workspace_id}'
                body = {'events': [{'groupId': self.ack_client.group_id, 'lastReceivedEventId': value}]}
            try:
                res = limited_request(self.ack_client.session.post, url,
                    headers=self.ack_client._json_headers(), json=body, timeout=15)
                res.raise_for_status()
            except Exception as exc:
                print('[TDM ACK] Deferred:', kind, exc, flush=True)
                return
            with self.pending_lock:
                if self.pending[kind] == value:
                    self.pending[kind] = 0
            print('[TDM ACK] Confirmed:', kind, value, flush=True)

    def _ack_loop(self):
        while not self.finished.wait(10):
            self._flush_acks()

    def close(self):
        self.finished.set()
        if self.speaker:
            self.speaker.close()

    def _bot_id(self):
        response = limited_request(self.client.session.post, self.client.api_base + '/botapi/v1/groups/getAllUserGroupStates',
                                           headers=self.client._json_headers(), json={}, timeout=15)
        response.raise_for_status()
        for state in response.json():
            if state.get('group', {}).get('type', '').lower() == 'system':
                return int(state['groupId'])
        raise RuntimeError('Не удалось определить ID самого бота')

    @staticmethod
    def _decode(data):
        obj = json.loads(data)
        if 'content' in obj:
            obj = obj['content']
            if isinstance(obj, str):
                obj = json.loads(obj)
        payload = obj.get('payload', {})
        if isinstance(payload, str):
            payload = json.loads(payload)
        return obj, payload

    def _process(self, event, db, bot_id, stop_event):
        kind = event.event.lower()
        if kind == 'ping':
            return
        if kind == 'message':
            print('[SSE DEBUG] Event:', kind, flush=True)
        obj, payload = self._decode(event.data)
        if not isinstance(payload, dict):
            print('[SSE DEBUG] Unexpected payload type:', type(payload).__name__, flush=True)
            return
        if kind == 'message':
            print('[SSE DEBUG] Workspace:', obj.get('workspaceId'), 'Group:', obj.get('groupId'), flush=True)
            for message in payload.get('messages') or []:
                if isinstance(message, dict):
                    print('[SSE DEBUG] Sender ID:', message.get('senderId'), 'Message ID:', message.get('id'), flush=True)
        if (str(obj.get('workspaceId')) != str(self.client.workspace_id) or
                str(obj.get('groupId')) != str(self.client.group_id)):
            print('[SSE DEBUG] Skipped: workspace/group mismatch', flush=True)
            return
        if kind != 'message':
            if event.id and str(event.id).isdigit():
                self._mark_ack('event', int(event.id))
            return
        for msg in sorted(payload.get('messages', []), key=lambda m: int(m['id'])):
            if stop_event.is_set():
                return
            mid = int(msg['id'])
            if mid <= 0:
                continue
            sender = int(msg.get('senderId') or 0)
            # Persist claim BEFORE any side effect: at-most-once after restart.
            cur = db.execute('INSERT OR IGNORE INTO processed VALUES (?, ?, ?)',
                             (self.client.workspace_id, self.client.group_id, mid))
            db.commit()
            if not cur.rowcount:
                print('[SSE DEBUG] Skipped: already processed', mid, flush=True)
            elif sender in (0, -100, bot_id):
                print('[SSE DEBUG] Skipped: bot/system sender', sender, flush=True)
            elif msg.get('deleted'):
                print('[SSE DEBUG] Skipped: deleted message', mid, flush=True)
            else:
                handled = self.speech.handle(msg)
                print('[SSE DEBUG] Voice handler matched:', handled, flush=True)
                if not handled and self.servo is not None:
                    self.servo.handle_message(msg)
            self._mark_ack('message', mid)

    def run_forever(self, stop_event):
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        threading.Thread(target=self._reply_loop, daemon=True, name='tdm-replies').start()
        threading.Thread(target=self._ack_loop, daemon=True, name='tdm-acks').start()
        try:
            with sqlite3.connect(self.db_path) as db:
                db.execute('CREATE TABLE IF NOT EXISTS processed (workspace INTEGER, chat INTEGER, message INTEGER, PRIMARY KEY(workspace, chat, message))')
                db.commit()
                bot_id = None
                delay = 5
                while not stop_event.is_set():
                    connected_at = None
                    retry_after = 0
                    try:
                        if bot_id is None:
                            bot_id = self._bot_id()
                        headers = {'Authorization': self.client.token, 'Accept': 'text/event-stream',
                                   'WorkspaceIds': ','.join(map(str, sorted({-1, self.client.workspace_id})))}
                        with limited_request(requests.get, self.url, headers=headers, stream=True, timeout=(10, 45), stop_event=stop_event) as response:
                            response.raise_for_status()
                            connected_at = time.monotonic()
                            print('[TDM SSE] Connected')
                            for event in sseclient.SSEClient(response).events():
                                if stop_event.is_set():
                                    break
                                self._process(event, db, bot_id, stop_event)
                    except requests.HTTPError as exc:
                        print('[TDM SSE ERROR]', exc)
                        if exc.response is not None and exc.response.status_code == 429:
                            retry_after = 60
                            raw = exc.response.headers.get('Retry-After', '')
                            try:
                                retry_after = max(60, float(raw))
                            except ValueError:
                                try:
                                    retry_after = max(60, parsedate_to_datetime(raw).timestamp() - time.time())
                                except (ValueError, TypeError, OverflowError):
                                    pass
                    except Exception as exc:
                        print('[TDM SSE ERROR]', exc)
                    if connected_at is not None and time.monotonic() - connected_at >= 120:
                        delay = 5
                    wait = max(delay, retry_after)
                    if not stop_event.is_set():
                        print(f'[TDM SSE] Retry in {wait:.0f} seconds')
                        stop_event.wait(wait)
                    delay = min(900, max(delay * 2, retry_after * 2))
        finally:
            self.close()
