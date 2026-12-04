import os
import time

class TDMSpeakerCommands:
    def __init__(self, speaker, reply):
        self.speaker = speaker
        self.reply = reply
        self.allowed = {int(x.strip()) for x in os.getenv('SPEAKER_ALLOWED_USER_IDS','').split(',') if x.strip()}
        self.max_age = int(os.getenv('SPEAKER_MAX_MESSAGE_AGE','120'))

    def handle(self, msg):
        text = str(msg.get('message') or '')
        # TDM may prepend an actual mention entity in a group.
        for ent in sorted(msg.get('entities') or [], key=lambda e: e.get('mention',{}).get('offset',-1), reverse=True):
            mention = ent.get('mention')
            if mention and mention.get('offset') == 0:
                # UTF-16 offsets are used by many messenger clients.
                raw = text.encode('utf-16-le')
                text = raw[2*int(mention['length']):].decode('utf-16-le',errors='replace').strip()
        parts = text.strip().split(maxsplit=1)
        if not parts or parts[0].lower() not in ('/say','/speaker','/volume'):
            return False
        command = parts[0].lower()
        arg = parts[1].strip() if len(parts)>1 else ''
        sender = int(msg.get('senderId') or 0)
        print('[SEC VOICE] command senderId:', sender)
        if sender not in self.allowed:
            self.reply('Нет доступа к голосовому модулю.')
            return True
        stamp = float(msg.get('date') or 0)/1000
        if not stamp or not -30 <= time.time()-stamp <= self.max_age:
            self.reply('Устаревшая команда пропущена.')
            return True
        if self.speaker is None:
            self.reply('Голосовой модуль отключён.')
            return True
        try:
            if command == '/say':
                result = self.speaker.submit(arg, stamp+self.max_age)
            elif command == '/volume':
                volume = int(arg)
                if not 0 <= volume <= 100:
                    raise ValueError('volume')
                self.speaker.volume = volume
                result = f'Громкость следующих сообщений: {volume}%.'
            elif arg.lower() == 'status':
                result = self.speaker.status()
            elif arg.lower() == 'test':
                result = self.speaker.submit('Проверка системы голосового оповещения.', stamp+self.max_age)
            else:
                result = '/say Текст | /speaker status | /speaker test | /volume 50'
        except ValueError:
            result = 'Укажите громкость от 0 до 100.'
        except Exception as exc:
            print('[SEC VOICE ERROR]', exc)
            result = 'Аудиовыход или модель недоступны. Проверьте журнал SEC.'
        self.reply(result)
        return True
