"""Local speech synthesis and explicit HDMI or Bluetooth audio routing (PipeWire)."""
import os
import queue
import re
import subprocess
import tempfile
import threading
import time
from pathlib import Path


class SpeakerController:
    def __init__(self):
        self.mode = os.environ.get('SPEAKER_MODE', 'hdmi').lower().strip()
        self.sink_name = os.environ.get('SPEAKER_SINK', 'alsa_output.platform-107c706400.hdmi.hdmi-stereo').strip()
        if self.mode not in ('hdmi', 'bluetooth'):
            raise ValueError('SPEAKER_MODE: hdmi или bluetooth')
        self.mac = os.environ.get('SPEAKER_MAC', '').upper().strip()
        if self.mode == 'bluetooth' and not re.fullmatch(r'(?:[0-9A-F]{2}:){5}[0-9A-F]{2}', self.mac):
            raise ValueError('Укажите SPEAKER_MAC в .env')
        self.engine = os.environ.get('SPEAKER_ENGINE', 'piper').strip().lower()
        self.model = str(Path(os.environ.get('PIPER_MODEL', '~/piper_tts/ru_RU-dmitri-medium.onnx')).expanduser())
        self.piper = os.path.expanduser(os.environ.get('PIPER_BIN', '~/piper_tts/.venv/bin/piper'))
        self.volume = int(os.environ.get('SPEAKER_VOLUME', '50'))
        if not 0 <= self.volume <= 100:
            raise ValueError('SPEAKER_VOLUME: 0–100')
        if self.engine not in ('espeak', 'piper'):
            raise ValueError('SPEAKER_ENGINE: espeak или piper')
        self.jobs = queue.Queue(maxsize=8)
        self.lock = threading.RLock()
        self.closed = threading.Event()
        self.generation = 0
        self.process = None
        self.muted = False
        self.worker = threading.Thread(target=self._work, daemon=True, name='speaker-audio')
        self.worker.start()

    @staticmethod
    def _run(args, timeout=15):
        return subprocess.run(args, check=True, capture_output=True, text=True, timeout=timeout).stdout

    def _sink(self):
        # Stable Pulse-compatible sink name; never fall back to another speaker.
        if self.mode == 'hdmi':
            sinks = self._run(['pactl', 'list', 'short', 'sinks'])
            names = [line.split()[1] for line in sinks.splitlines() if len(line.split()) >= 2]
            if self.sink_name in names and 'hdmi' in self.sink_name.lower():
                return self.sink_name
            if self.sink_name == 'auto':
                hdmi = [name for name in names if 'hdmi' in name.lower()]
                if len(hdmi) == 1:
                    return hdmi[0]
            raise RuntimeError('HDMI-аудиовыход не найден или неоднозначен; проверьте SPEAKER_SINK')
        prefix = 'bluez_output.' + self.mac.replace(':', '_')
        sinks = self._run(['pactl', 'list', 'short', 'sinks'])
        for line in sinks.splitlines():
            fields = line.split()
            if len(fields) >= 2 and (fields[1] == prefix or fields[1].startswith(prefix + '.')):
                return fields[1]
        raise RuntimeError('Bluetooth-аудиовыход не найден')

    def connect(self):
        if self.mode == 'hdmi':
            return self._sink()
        self._run(['bluetoothctl', 'connect', self.mac], timeout=20)
        for _ in range(15):
            try:
                return self._sink()
            except RuntimeError:
                time.sleep(0.3)
        raise RuntimeError('Колонка подключена, но аудиовыход недоступен')

    def _output(self):
        try:
            return self._sink()
        except RuntimeError:
            return self.connect()

    def _apply_volume(self, sink):
        with self.lock:
            self._run(['pactl', 'set-sink-volume', sink, f'{self.volume}%'])
            self._run(['pactl', 'set-sink-mute', sink, '1' if self.muted else '0'])

    def set_volume(self, value):
        if not 0 <= value <= 100:
            raise ValueError('Громкость должна быть от 0 до 100')
        with self.lock:
            self.volume = value
            self._apply_volume(self._sink())

    def set_mute(self, muted):
        with self.lock:
            self.muted = muted
            self._apply_volume(self._sink())

    def status(self):
        if self.mode == 'bluetooth':
            info = self._run(['bluetoothctl', 'info', self.mac])
            connected = bool(re.search(r'Connected:\s*yes', info))
        else:
            connected = False
        try:
            sink = self._sink()
        except RuntimeError:
            sink = 'нет'
        if self.mode == 'hdmi':
            connected = sink != 'нет'
        return (f'{self.mode.upper()}: {"аудиовыход доступен" if connected else "аудиовыход недоступен"}\n'
                f'Синтезатор: {self.engine}\n'
                f'Модель: {Path(self.model).stem if self.engine == "piper" else "ru"}\n'
                f'Аудиовыход: {sink}\nГромкость (настройка SEC): {self.volume}%\n'
                f'Звук: {"выключен" if self.muted else "включён"}\nОчередь: {self.jobs.qsize()}')

    def say(self, text, callback):
        text = text.strip()
        if not text or len(text) > 500:
            raise ValueError('Текст должен содержать 1–500 символов')
        with self.lock:
            if self.closed.is_set():
                raise RuntimeError('Аудиомодуль остановлен')
            if self.muted:
                raise RuntimeError('Звук выключен')
            try:
                self.jobs.put_nowait((self.generation, text, callback, time.monotonic()))
            except queue.Full:
                raise RuntimeError('Очередь голосовых сообщений заполнена') from None

    def _stage(self, args, generation, timeout, input_text=None):
        with self.lock:
            if generation != self.generation or self.closed.is_set():
                raise RuntimeError('Воспроизведение отменено')
            proc = subprocess.Popen(args, stdin=subprocess.PIPE if input_text is not None else subprocess.DEVNULL,
                                    stdout=subprocess.DEVNULL, stderr=subprocess.PIPE, text=True)
            self.process = proc
        try:
            _, err = proc.communicate(input=input_text, timeout=timeout)
            if proc.returncode:
                raise RuntimeError(f'Ошибка {Path(args[0]).name}: {err.strip()[:200]}')
        except subprocess.TimeoutExpired:
            proc.kill()
            proc.communicate()
            raise RuntimeError('Превышено время выполнения аудиооперации') from None
        finally:
            with self.lock:
                if self.process is proc:
                    self.process = None

    def _work(self):
        while not self.closed.is_set():
            try:
                generation, text, callback, queued_at = self.jobs.get(timeout=0.5)
            except queue.Empty:
                continue
            try:
                if time.monotonic() - queued_at > 120:
                    raise RuntimeError('Сообщение устарело в очереди')
                with self.lock:
                    if generation != self.generation or self.muted:
                        raise RuntimeError('Воспроизведение отменено')
                sink = self._output()
                self._apply_volume(sink)
                with tempfile.TemporaryDirectory(prefix='sec-speech-') as tmp:
                    wav = str(Path(tmp) / 'speech.wav')
                    if self.engine == 'piper':
                        if not Path(self.model).is_file():
                            raise RuntimeError('Не найден файл модели PIPER_MODEL')
                        if not Path(self.model + '.json').is_file():
                            raise RuntimeError('Не найден конфигурационный файл модели .onnx.json')
                        self._stage([self.piper, '--model', self.model, '--output_file', wav], generation, 60, text+'\n')
                    else:
                        self._stage(['espeak-ng', '-v', 'ru', '-s', '150', '-w', wav, '--stdin'], generation, 30, text+'\n')
                    self._stage(['paplay', '--device='+sink, wav], generation, 120)
                result = '✅ Аудио воспроизведено (проигрыватель завершился успешно).'
            except Exception as exc:
                result = f'⚠️ Озвучивание не выполнено: {exc}'
            finally:
                self.jobs.task_done()
            try:
                callback(result)
            except Exception as exc:
                print('[SPEAKER REPLY ERROR]', exc)

    def stop(self):
        with self.lock:
            self.generation += 1
            if self.process is not None and self.process.poll() is None:
                try:
                    self.process.kill()
                except ProcessLookupError:
                    pass
            while True:
                try:
                    self.jobs.get_nowait()
                    self.jobs.task_done()
                except queue.Empty:
                    break

    def close(self):
        self.closed.set()
        self.stop()
        self.worker.join(timeout=2)
