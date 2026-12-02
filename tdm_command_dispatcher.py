"""Single TDM SSE consumer for the configured SEC group (unencrypted Bot API)."""
import json
import os
import sqlite3
import threading
from pathlib import Path

import requests
import sseclient
from config import SERVO_ENABLED, DATA_DIR, get_env_bool
from tdm_client import TDMClient
from tdm_servo_commands import TDMServoCommandListener
from tdm_speaker_commands import TDMSpeakerCommands
from speaker_controller import SpeakerController


class TDMCommandDispatcher:
    def __init__(self, servo_controller):
        self.client = TDMClient()
        self.reply_client = TDMClient()
        self.reply_lock = threading.Lock()
        self.servo = TDMServoCommandListener(self.reply_client, servo_controller)
        # Servo callbacks and speech callbacks may both send replies.
        self.servo.safe_send_text = self.reply
        self.speaker = None
        if get_env_bool('SPEAKER_ENABLED', False):
            try:
                self.speaker = SpeakerController()
            except Exception as exc:
                print('[SPEAKER INIT ERROR]', exc)
        self.speech = TDMSpeakerCommands(self.speaker, self.reply)
        self.url = os.getenv('TDM_SSE_BASE', 'https://pusher.tdm.mos.ru').rstrip('/') + '/api/v2/events/bot'
        self.db_path = Path(DATA_DIR) / 'tdm_command_ids.sqlite3'

    def reply(self, text):
        with self.reply_lock:
            return self.reply_client.send_text_message(text)

    def close(self):
        if self.speaker:
            self.speaker.close()

    def _bot_id(self):
        response = self.client.session.post(self.client.api_base + '/botapi/v1/groups/getAllUserGroupStates',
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
        obj, payload = self._decode(event.data)
        if (str(obj.get('workspaceId')) != str(self.client.workspace_id) or
                str(obj.get('groupId')) != str(self.client.group_id)):
            return
        if kind != 'message':
            if event.id and str(event.id).isdigit():
                url = f'{self.client.api_base}/botapi/v1/groups/confirmEvents/{self.client.workspace_id}'
                res = self.client.session.post(url, headers=self.client._json_headers(), timeout=15,
                    json={'events': [{'groupId': self.client.group_id, 'lastReceivedEventId': int(event.id)}]})
                res.raise_for_status()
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
            if cur.rowcount and sender not in (0, -100, bot_id) and not msg.get('deleted'):
                if not self.speech.handle(msg) and SERVO_ENABLED:
                    self.servo.handle_message(msg)
            if not self.client.confirm_messages(mid):
                raise RuntimeError('TDM не подтвердил сообщение; переподключение SSE')

    def run_forever(self, stop_event):
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        try:
            with sqlite3.connect(self.db_path) as db:
                db.execute('CREATE TABLE IF NOT EXISTS processed (workspace INTEGER, chat INTEGER, message INTEGER, PRIMARY KEY(workspace, chat, message))')
                db.commit()
                while not stop_event.is_set():
                    try:
                        bot_id = self._bot_id()
                        headers = {'Authorization': self.client.token, 'Accept': 'text/event-stream',
                                   'WorkspaceIds': ','.join(map(str, sorted({-1, self.client.workspace_id})))}
                        with requests.get(self.url, headers=headers, stream=True, timeout=(10, 45)) as response:
                            response.raise_for_status()
                            print('[TDM SSE] Connected')
                            for event in sseclient.SSEClient(response).events():
                                if stop_event.is_set():
                                    break
                                self._process(event, db, bot_id, stop_event)
                    except Exception as exc:
                        print('[TDM SSE ERROR]', exc)
                    stop_event.wait(5)
        finally:
            self.close()
