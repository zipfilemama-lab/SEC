"""Apply a narrow, validated source patch to the existing SEC checkout."""
import ast
import shutil
import sys
from pathlib import Path
from datetime import datetime

root = Path(sys.argv[1] if len(sys.argv) > 1 else '.').resolve()
source = Path(__file__).resolve().parent
main = root / 'main.py'
for name in ('main.py', 'config.py', 'tdm_client.py', 'tdm_servo_commands.py', 'servo_controller.py'):
    if not (root / name).is_file():
        raise SystemExit(f'Не найден {root / name}')
text = main.read_text(encoding='utf-8')
if 'from tdm_command_dispatcher import TDMCommandDispatcher' in text:
    raise SystemExit('Обновление уже установлено; повторное применение отменено.')
tree = ast.parse(text)
fn = next((n for n in tree.body if isinstance(n, ast.FunctionDef) and n.name == 'main'), None)
if fn is None:
    raise SystemExit('Не найдена main()')
blocks = [n for n in fn.body if isinstance(n, ast.If) and isinstance(n.test, ast.Name) and n.test.id == 'SERVO_ENABLED']
if len(blocks) != 1 or 'TDMServoCommandListener' not in ast.unparse(blocks[0]):
    raise SystemExit('Структура main.py отличается от проверенной версии SEC; ничего не изменено.')
block = blocks[0]
lines = text.splitlines(keepends=True)
replacement = '''    if SERVO_ENABLED:
        try:
            servo_controller.open()
            print("[SERVO] PCA9685 initialized")
        except Exception as error:
            print("[SERVO START ERROR]", error)
    else:
        print("[SERVO] Disabled")
    command_dispatcher = TDMCommandDispatcher(servo_controller)
    servo_command_thread = threading.Thread(
        target=command_dispatcher.run_forever,
        args=(stop_event,), daemon=True, name="tdm-command-dispatcher",
    )
    servo_command_thread.start()
'''
lines[block.lineno-1:block.end_lineno] = [replacement]
new = ''.join(lines).replace('from tdm_servo_commands import TDMServoCommandListener', 'from tdm_command_dispatcher import TDMCommandDispatcher', 1)
if new.count('from tdm_command_dispatcher import TDMCommandDispatcher') != 1:
    raise SystemExit('Не найден исходный импорт; ничего не изменено.')
# Only the main shutdown block has this exact indentation in the reference source.
marker = '        stop_event.set()\n'
if new.count(marker) != 1:
    raise SystemExit('Не найден однозначный блок остановки; ничего не изменено.')
new = new.replace(marker, marker + '        command_dispatcher.close()\n', 1)
compile(new, str(main), 'exec')
names = ('speaker_controller.py', 'tdm_speaker_commands.py', 'tdm_command_dispatcher.py')
for name in names:
    compile((source / name).read_text(encoding='utf-8'), name, 'exec')
    if (root / name).exists():
        raise SystemExit(f'{name} уже существует; ничего не изменено.')
backup = root / ('backup_speaker_' + datetime.now().strftime('%Y%m%d_%H%M%S'))
backup.mkdir()
shutil.copy2(main, backup / 'main.py')
for name in names:
    shutil.copy2(source / name, root / name)
main.write_text(new, encoding='utf-8')
print('Обновление установлено. Резервная копия:', backup)
