"""Local Piper speech, bounded FIFO, explicit HDMI output."""
import os
import queue
import subprocess
import tempfile
import threading
import time
from pathlib import Path

class SpeakerController:
    def __init__(self, reply):
        self.reply = reply
        self.bin = Path(os.getenv('PIPER_BIN', '~/piper_tts/.venv/bin/piper')).expanduser()
        self.model = Path(os.getenv('PIPER_MODEL', '~/piper_tts/ru_RU-dmitri-medium.onnx')).expanduser()
        self.sink = os.getenv('SPEAKER_SINK', 'alsa_output.platform-107c706400.hdmi.hdmi-stereo')
        self.volume = int(os.getenv('SPEAKER_VOLUME', '50'))
        if not 0 <= self.volume <= 100:
            raise ValueError('SPEAKER_VOLUME must be 0–100')
        self.jobs = queue.Queue(maxsize=8)
        self.closed = threading.Event()
        self.worker = threading.Thread(target=self._run, daemon=True, name='sec-speech')
        self.worker.start()

    def _check(self):
        for path in (self.bin, self.model, Path(str(self.model)+'.json')):
            if not path.is_file():
                raise FileNotFoundError(path)
        sinks = subprocess.check_output(['pactl','list','short','sinks'], text=True, timeout=5)
        if self.sink not in [line.split()[1] for line in sinks.splitlines() if len(line.split()) > 1]:
            raise RuntimeError('HDMI audio sink not available')

    def status(self):
        self._check()
        return f'HDMI доступен. Piper: {self.model.stem}. Очередь: {self.jobs.qsize()}.'

    def submit(self, text, deadline):
        if not text.strip() or len(text) > 500:
            return 'Укажите текст от 1 до 500 символов.'
        try:
            self.jobs.put_nowait((text, deadline))
            return 'Сообщение принято в очередь.'
        except queue.Full:
            return 'Очередь заполнена. Повторите позже.'

    def _run(self):
        while not self.closed.is_set():
            try:
                text, deadline = self.jobs.get(timeout=.5)
            except queue.Empty:
                continue
            try:
                if time.time() > deadline:
                    self.reply('Сообщение устарело, озвучивание пропущено.')
                    continue
                self._check()
                with tempfile.TemporaryDirectory(prefix='sec-voice-') as directory:
                    wav = str(Path(directory)/'speech.wav')
                    subprocess.run([str(self.bin),'--model',str(self.model),'--output_file',wav], input=text+'\n', text=True, check=True, timeout=60)
                    if self.closed.is_set() or time.time() > deadline:
                        continue

                    subprocess.run(
                        [
                            'paplay',
                            '--device=bluez_output.FC_58_FA_2B_5E_93.1',
                            '--volume=' + str(round(65536 * self.volume / 100)),
                            wav
                        ],
                        check=True,
                        timeout=120
                    )

                


                
                self.reply('Аудио воспроизведено через HDMI.')
            except Exception as exc:
                print('[SPEAKER ERROR]', exc)
                self.reply('Ошибка синтеза или воспроизведения. Проверьте журнал SEC.')
            finally:
                self.jobs.task_done()

    def close(self):
        self.closed.set()
