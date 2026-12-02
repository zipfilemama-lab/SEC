"""Route explicit TDM speech commands; fail closed if no operator is configured."""
import os
import re
import time


class TDMSpeakerCommands:
    def __init__(self, speaker, reply):
        self.speaker = speaker
        self.reply = reply
        self.allowed = {int(x.strip()) for x in os.environ.get('SPEAKER_ALLOWED_USER_IDS', '').split(',') if x.strip()}
        self.max_age = int(os.environ.get('SPEAKER_MAX_MESSAGE_AGE', '120'))

    def handle(self, message):
        text = message.get('message') or ''
        match = re.fullmatch(r'\s*/(say|volume|speaker)(?:@[^\s]+)?(?:\s+([\s\S]*))?\s*', text, re.IGNORECASE)
        if not match:
            return False
        command, arg = match.group(1).lower(), (match.group(2) or '').strip()
        if int(message.get('senderId') or 0) not in self.allowed:
            print('[SPEAKER] Denied sender:', message.get('senderId'))
            return True
        try:
            age = time.time() - int(message.get('date') or 0) / 1000
            if age > self.max_age or age < -30:
                self.reply('⚠️ Команда устарела или время устройства неверно.')
                return True
            if command == 'speaker' and arg.lower() in ('help', ''):
                self.reply('/say Текст — озвучить\n/volume 70 — громкость\n/speaker status | connect | test | stop | mute | unmute | help')
            elif self.speaker is None:
                self.reply('⚠️ Аудиомодуль выключен или не настроен.')
            elif command == 'say':
                self.speaker.say(arg, self.reply)
                self.reply('Сообщение принято в очередь озвучивания.')
            elif command == 'volume':
                self.speaker.set_volume(int(arg))
                self.reply(f'Громкость: {int(arg)}%')
            elif arg.lower() == 'status':
                self.reply(self.speaker.status())
            elif arg.lower() == 'connect':
                self.speaker.connect()
                self.reply('Аудиовыход доступен.')
            elif arg.lower() == 'test':
                self.speaker.say('Проверка системы голосового оповещения.', self.reply)
                self.reply('Тест поставлен в очередь.')
            elif arg.lower() == 'stop':
                self.speaker.stop()
                self.reply('Озвучивание остановлено. Очередь очищена.')
            elif arg.lower() in ('mute', 'unmute'):
                self.speaker.set_mute(arg.lower() == 'mute')
                if arg.lower() == 'mute':
                    self.speaker.stop()
                self.reply('Звук выключен.' if arg.lower() == 'mute' else 'Звук включён.')
            else:
                self.reply('Неизвестная команда. /speaker help')
        except Exception as exc:
            self.reply(f'⚠️ Ошибка аудиокоманды: {exc}')
        return True
