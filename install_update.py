"""Patch local SEC source, refusing unknown layouts; preserve .env."""
import ast
import shutil
import sys
from pathlib import Path
from datetime import datetime

MODULES = ('speaker_controller.py','tdm_speaker_commands.py','tdm_command_dispatcher.py','speaker.env.example')

def patch_main(source):
    tree = ast.parse(source)
    if 'TDMCommandDispatcher' in source:
        raise ValueError('Existing dispatcher detected; restore original SEC main.py first.')
    # An active legacy listener is upgraded in its own module instead.
    if 'TDMServoCommandListener' in source:
        if not any(isinstance(n,ast.Attribute) and n.attr=='run_forever' and 'servo' in ast.unparse(n.value).lower() for n in ast.walk(tree)):
            raise ValueError('Unrecognized servo listener startup; manual review required.')
        return source, True
    main = next(n for n in tree.body if isinstance(n,ast.FunctionDef) and n.name=='main')
    anchors = [n for n in main.body if isinstance(n,ast.Assign) and any(isinstance(t,ast.Name) and t.id=='last_temp_sample_time' for t in n.targets)]
    if len(anchors)!=1 or 'stop_event' not in source or 'import threading' not in source:
        raise ValueError('Unknown main.py layout; no files changed.')
    lines=source.splitlines(keepends=True)
    lines.insert(anchors[0].lineno-1, '    from tdm_command_dispatcher import TDMCommandDispatcher\n    dispatcher = TDMCommandDispatcher()\n    threading.Thread(target=dispatcher.run_forever, args=(stop_event,), daemon=True, name="tdm-commands").start()\n\n')
    return ''.join(lines), False

def patch_servo(source):
    tree=ast.parse(source)
    cls=next(n for n in tree.body if isinstance(n,ast.ClassDef) and n.name=='TDMServoCommandListener')
    fn=next(n for n in cls.body if isinstance(n,ast.FunctionDef) and n.name=='run_forever')
    if [a.arg for a in fn.args.args]!=['self','stop_event'] or not any(isinstance(n,ast.Attribute) and n.attr=='get_all_unread_messages' for n in ast.walk(fn)):
        raise ValueError('Unknown legacy listener layout')
    lines=source.splitlines(keepends=True)
    lines[fn.lineno-1:fn.end_lineno]=['    def run_forever(self, stop_event):\n        from tdm_command_dispatcher import TDMCommandDispatcher\n        TDMCommandDispatcher(servo_listener=self).run_forever(stop_event)\n']
    return ''.join(lines)

def install(root):
    root=Path(root).expanduser().resolve()
    src=Path(__file__).resolve().parent
    for name in ('main.py','config.py','tdm_client.py','tdm_servo_commands.py'):
        if not (root/name).is_file(): raise ValueError(f'Missing {name}')
    if any((root/n).exists() for n in MODULES[:3]): raise ValueError('Previous voice update exists; use clean checkout or restore originals first.')
    client=ast.parse((root/'tdm_client.py').read_text())
    methods={n.name for n in ast.walk(client) if isinstance(n,ast.FunctionDef)}
    if not {'_json_headers','confirm_messages','send_text_message'}.issubset(methods): raise ValueError('Incompatible TDMClient')
    new_main, legacy=patch_main((root/'main.py').read_text())
    changes={'main.py':new_main}
    if legacy: changes['tdm_servo_commands.py']=patch_servo((root/'tdm_servo_commands.py').read_text())
    for name, code in changes.items(): compile(code,name,'exec')
    for name in MODULES[:3]: compile((src/name).read_text(),name,'exec')
    backup=root.parent/(root.name+'_voice_backup_'+datetime.now().strftime('%Y%m%d_%H%M%S_%f'))
    backup.mkdir()
    for name in changes: shutil.copy2(root/name,backup/name)
    for name in MODULES:
        if (root/name).exists(): shutil.copy2(root/name,backup/name)
    for name in MODULES: shutil.copy2(src/name,root/name)
    for name,code in changes.items(): (root/name).write_text(code)
    print('Installed. Backup:',backup,'Legacy listener:',legacy)

if __name__=='__main__':
    if len(sys.argv)!=2: sys.exit('Usage: python3 install_update.py /path/to/SEC')
    try: install(sys.argv[1])
    except Exception as e: sys.exit(str(e))
