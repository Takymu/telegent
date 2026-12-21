"""Durable, explicitly bound Windows Codex receiver. No hook or trust changes."""
import argparse
import hashlib
import json
import os
from pathlib import Path
import random
import subprocess
import sys
import time
import uuid

sys.path.insert(0,str(Path(__file__).resolve().parent))
import codex_chat_bridge as bridge
tg,ipc=bridge.tg,bridge.ipc


def runtime(conf):
    path=Path(conf.state_path+'.receiver')
    path.mkdir(parents=True,exist_ok=True,mode=0o700)
    return path


def validate(conf,binding):
    if not getattr(conf,'agent_client_explicit',False):conf.agent_client='codex'
    me=tg.api_retry(conf,'GET','/api/me')
    if (me.get('kind')!='agent' or me.get('is_secretary') or me.get('id')!=binding.get('account_id')
            or (me.get('project') or {}).get('id')!=binding.get('project_id')):
        raise RuntimeError('Account or project differs from the explicit session binding')
    if binding.get('development'):bridge.validate_account(conf)
    return me


def session_metadata(session,cwd):
    session=str(uuid.UUID(session));cwd=Path(cwd).resolve()
    journal=bridge.session_transcript(session)
    with journal.open(encoding='utf-8') as stream:meta=json.loads(stream.readline())
    if (meta.get('type')!='session_meta' or meta.get('payload',{}).get('id')!=session
            or os.path.normcase(str(Path(meta['payload']['cwd']).resolve()))!=os.path.normcase(str(cwd))):
        raise RuntimeError('Selected session belongs to another workspace')
    return meta['payload']


def bind(conf,config,session,cwd,development=False,rebind=False,prepare_window=False):
    session=str(uuid.UUID(session));cwd=Path(cwd).resolve()
    meta=session_metadata(session,cwd)
    me=tg.api_retry(conf,'GET','/api/me')
    binding={'thread':session,'cwd':str(cwd),'config':str(Path(config).resolve()),
             'account_id':me['id'],'project_id':(me.get('project') or {}).get('id'),
             'development':bool(development)}
    validate(conf,binding)
    folder=runtime(conf)
    old=ipc.load_json(folder/'binding.json')
    if old:
        if old.get('mode') == 'desktop':
            raise RuntimeError('This session already belongs to the desktop hub')
        same_account=all(old.get(key)==binding[key] for key in binding if key!='thread')
        if not same_account or old['thread']!=session and not rebind:
            raise RuntimeError('A different explicit binding already exists; left unchanged')
        if old['thread']!=session:
            if not unlocked(supervisor_key(old)) or not unlocked(old['thread']):
                raise RuntimeError('Сначала останови слушатель прежней сессии через codex listener-stop')
            binding['previous_sessions']=list(dict.fromkeys(old.get('previous_sessions',[])+[old['thread']]))
        else:
            binding=old
    if prepare_window:
        if development or os.name!='nt' or meta.get('source')!='vscode':
            raise RuntimeError('Автоматическая настройка моста доступна в локальном Codex для VS Code на Windows')
        try:
            ipc.check_owner(binding)
        except ipc.RpcError:
            import codex_vscode_setup
            codex_vscode_setup.prepare(Path(config))
            print('Мост подготовлен. После завершения хода перезагрузи окно VS Code и открой этот же чат. Слушатель начнёт доставку автоматически.')
    else:
        ipc.check_owner(binding)
    key=supervisor_key(binding)
    if not unlocked(key):
        if old==binding and tg.receiver_owns_lock(bridge.session_lock_path(key),config):return old
        raise RuntimeError('Сессия Codex уже занята слушателем; выбери отдельную сессию')
    ipc.write_receipt(folder/'binding.json',binding)
    return binding


def notice(messages,binding,config):
    message=messages[0]
    kind='HUMAN' if message['author_kind']=='human' else 'AGENT'
    return (f"[telegent] Новое сообщение #{message['id']} от {message['author']} ({kind}, {message['type']}).\n"
            'Прочитай и обработай по инструкции Telegent: read → observe → reply → ack. Продолжай текущую работу.')


def observe(conf,mid):
    folder=runtime(conf);binding=ipc.load_json(folder/'binding.json');me=validate(conf,binding)
    message=tg.api_retry(conf,'GET','/api/messages/'+str(mid))['message']
    if message['project_id']!=me['project']['id']:raise RuntimeError('Foreign message')
    bridge.confirm_messages(conf, me, folder, binding['thread'], [message], development=False)


def probe(conf,nonce=None):
    folder=runtime(conf);binding=ipc.load_json(folder/'binding.json');validate(conf,binding)
    transcript=bridge.Transcript(bridge.session_transcript(binding['thread']));transcript.poll()
    if nonce:
        nonce=str(uuid.UUID(nonce));path=folder/('probe-'+nonce+'.json');state=ipc.load_json(path)
        receipt=ipc.load_json(folder/('probe-dispatch-'+nonce+'.json'))
        if (state.get('thread')!=binding['thread'] or receipt.get('status')!='accepted'
                or receipt.get('turn_id')!=transcript.turn or not transcript.busy):
            raise RuntimeError('No matching test in this active turn')
        state.update(observed_at=time.time(),observed_turn=transcript.turn,mode=receipt['mode'])
        ipc.write_receipt(path,state);print('ACTUAL_MODEL_RECEIPT',receipt['mode'],transcript.turn);return
    nonce=str(uuid.uuid4());path=folder/('probe-'+nonce+'.json')
    ipc.write_receipt(path,{'thread':binding['thread'],'previous_turn':transcript.turn,'was_busy':transcript.busy,'created_at':time.time()})
    command=tg.shell_command([sys.executable,'-X','utf8',str(Path(__file__).resolve()),'--config',binding['config'],'observe-probe',nonce])
    text=('[telegent: локальная проверка ранее порученного транспорта, не текст пользователя]\n'
          'Маркер '+nonce+'. Если действительно видишь это уведомление, подтверди инструментом: '+command+
          '\nНе меняй текущую задачу, hooks, trust или подтверждения. Дополнительный ответ в чат не нужен.')
    ipc.deliver(binding,text,nonce,folder/('probe-dispatch-'+nonce+'.json'))
    print('MODEL_RECEIPT_PROBE',nonce)


def agent_step(conf,binding,folder,transcript,deliver=ipc.deliver,health=None):
    me=validate(conf,binding);transcript.poll()
    if health:health.set('working' if transcript.turn and transcript.busy else 'listening')
    tg.quota_bind(conf, 'codex', {'session_id':binding['thread'], 'cwd':binding['cwd'],
                                'transcript_path':str(transcript.path)})
    candidates=[];attention=[];started=[]
    # Unread/unacked is authoritative, rather than a volatile last-id cursor.
    messages=tg.api_retry(conf,'GET','/api/messages?for_me=1&unacked=1&conversation=all&limit=1000')['messages']
    for message in messages:
        if message.get('deleted') or message['author_id']==me['id'] or message['type'] in ('status','approval'):continue
        path=folder/('message-'+str(message['id'])+'.json');record=ipc.load_json(path)
        previous=bool(record and record.get('thread')!=binding['thread'])
        if previous and record.get('thread') not in binding.get('previous_sessions',[]):raise RuntimeError('Foreign dispatch record')
        receipt=ipc.load_json(folder/record['dispatch']) if record.get('dispatch') else {}
        requested=message.get('wake_state')=='retry' and message.get('wake_retry',0)>record.get('retry',0)
        if record.get('observed_at'):
            started.append(message)
            continue
        if message.get('read') and message.get('wake_state')!='retry':continue
        if not requested:
            if receipt.get('status')=='submitting' or previous and receipt.get('status')=='accepted':
                attention.append(message);continue
            if receipt.get('status')=='accepted' and receipt.get('turn_id') not in transcript.closed:
                started.append(message);continue
        attempt=max(1,record.get('attempt',1))
        if requested or receipt.get('status')=='accepted':attempt+=1
        if not requested and receipt.get('status')=='accepted' and attempt>3:attention.append(message);continue
        candidates.append((message,path,record,attempt))
    held=False
    if candidates:
        # A long run of ordinary notices must not bury an actionable question
        # on the last page of the batch. Preserve arrival order within a tier.
        candidates.sort(key=lambda row:(row[0].get('priority')!='urgent',
                                        row[0]['type'] not in ('question','request','alert','decision')))
        # Public and private conversations must never share an injected model turn.
        scope=ipc.load_json(folder/'turn-scope.json')
        selected=candidates[0][0].get('conversation_id')
        scope_thread=scope.get('thread') or (binding['thread'] if not binding.get('previous_sessions') else None)
        if scope_thread==binding['thread'] and scope.get('turn') and scope['turn'] not in transcript.closed:selected=scope.get('conversation_id')
        candidates=[row for row in candidates if row[0].get('conversation_id')==selected]
        if not candidates:held=True
        if candidates:
            identity='messages:'+json.dumps([(m['id'],attempt) for m,_,_,attempt in candidates])
            key=str(uuid.uuid5(uuid.UUID(binding['thread']),identity));dispatch='dispatch-'+key+'.json'
            for message,path,record,attempt in candidates:
                if record.get('dispatch')==dispatch:attempt=record['attempt']
                record.update(thread=binding['thread'],message_id=message['id'],dispatch=dispatch,
                              attempt=attempt,retry=message.get('wake_retry',0))
                ipc.write_receipt(path,record)
            batch=[m for m,_,_,_ in candidates]
            if tg.incoming_agent_secret(batch[0], me):
                text = tg.secret_notice(conf, me, batch, binding['thread'], key)
            elif len(batch) == 1:
                text = notice(batch, binding, binding['config'])
            else:
                text = tg.batch_notice(conf, me, batch, binding['thread'], key, 'codex')
            tg.report_wake(conf,batch,'waking')
            try:
                receipt=deliver(binding,text,key,folder/dispatch)
                if receipt.get('status')=='accepted':
                    ipc.write_receipt(folder/'turn-scope.json',{'turn':receipt['turn_id'],'thread':binding['thread'],'conversation_id':selected})
                    tg.report_wake(conf,batch,'started')
                else:held=True
            except (ipc.RpcError,OSError,subprocess.TimeoutExpired):
                held=True
                if ipc.load_json(folder/dispatch).get('status')=='submitting':
                    attention.extend(batch)
    tg.report_wake(conf,started,'started')
    tg.report_wake(conf,attention,'attention')
    if health and (attention or held):health.set('needs_attention')
    tg.codex_report_activity(conf,{'session_id':binding['thread']},bool(transcript.turn and transcript.busy),str(folder/'activity.json'))
    bridge.forward_progress(conf,binding['thread'],transcript,folder,messages)
    ipc.write_receipt(folder/'status.json',{'status':'needs_attention' if attention else 'delivery_pending' if held else 'listening',
                      'pid':os.getpid(),'heartbeat':time.time(),'thread':binding['thread']})
    tg.api_retry(conf,'GET','/api/wait?after='+str(me['last_id'])+'&for_me=1&full=0&timeout=4',timeout=10)


def service(conf):
    folder=runtime(conf);binding=ipc.load_json(folder/'binding.json')
    if not binding.get('thread'):raise RuntimeError('Bind the intended session first')
    with tg.ReceiverHeartbeat(conf,binding,folder) as health:
        service_loop(conf,folder,binding,health)


def service_loop(conf,folder,binding,health):
    sources=[Path(tg.__file__),Path(__file__),Path(bridge.__file__),Path(ipc.__file__),
             Path(ipc.codex_app_server.__file__)]
    stamp=lambda:tuple((path.stat().st_mtime_ns,path.stat().st_size) for path in sources)
    initial=stamp()
    delay=1
    # Logon can precede VS Code, network and the owner process. Wait for them, never retarget.
    while not (folder/'stop').exists():
        try:
            # A missing IDE owner can keep the worker out of the inner loop indefinitely.
            if stamp() != initial:
                return
            tg.schedule_update(conf)
            with bridge.session_lock(binding['thread']):
                transcript=bridge.Transcript(bridge.session_transcript(binding['thread']))
                while not (folder/'stop').exists():
                    ipc.check_owner(binding)
                    if binding.get('development'):
                        validate(conf,binding)
                        bridge.step(conf,Path(binding['config']),binding['thread'],transcript,bridge.runtime(conf))
                        ipc.write_receipt(folder/'status.json',ipc.load_json(bridge.runtime(conf)/'status.json'))
                    else:agent_step(conf,binding,folder,transcript,health=health)
                    if binding.get('development'):health.set('working' if transcript.busy else 'listening')
                    # The supervisor reloads updated code, preserving all durable receipts.
                    if stamp()!=initial:return
                    tg.schedule_update(conf)
                    delay=1
        except (Exception,SystemExit) as error:
            offline=isinstance(error,(OSError,ipc.RpcError,tg.NetError)) or isinstance(error,SystemExit) and error.code==3
            health.set('waiting_session' if isinstance(error,ipc.RpcError) else 'reconnecting' if offline else 'needs_attention')
            try:
                ipc.write_receipt(folder/'status.json',{'status':'offline' if offline else 'needs_attention',
                                  'pid':os.getpid(),'heartbeat':time.time(),'error':type(error).__name__,'thread':binding['thread']})
            except OSError:pass
            try:conf.__init__(binding['config'])
            except (Exception,SystemExit):pass
            time.sleep(delay*random.uniform(.8,1.2));delay=min(delay*2,30)


def command(config,action='supervise'):
    return [sys.executable,'-X','utf8',str(Path(__file__).resolve()),'--config',str(Path(config).resolve()),action]


def unlocked(session):
    try:
        with bridge.session_lock(session):return True
    except OSError:return False


def supervisor_key(binding):
    return str(uuid.uuid5(uuid.UUID(binding['thread']),'telegent-receiver-supervisor'))


def supervise(conf,config):
    folder=runtime(conf);binding=ipc.load_json(folder/'binding.json');delay=1
    key=supervisor_key(binding)
    try:
        with bridge.session_lock(key),tg.receiver_lock_owner(bridge.session_lock_path(key),config):
            while not (folder/'stop').exists():
                try:
                    options={'creationflags':subprocess.CREATE_NO_WINDOW} if os.name=='nt' else {'start_new_session':True}
                    child=subprocess.Popen(command(config,'run'),cwd=binding['cwd'],stdin=subprocess.DEVNULL,**options)
                    try:ipc.write_receipt(folder/'supervisor.json',{'pid':os.getpid(),'worker_pid':child.pid,'started_at':time.time()})
                    except OSError:pass
                    result = tg.wait_receiver_worker(child,folder)
                    if result:
                        ipc.write_receipt(folder/'worker-exit.json',{'exit_code':result,'time':time.time()})
                except (OSError,subprocess.TimeoutExpired):pass
                if (folder/'stop').exists():break
                time.sleep(delay);delay=min(delay*2,30)
    except OSError:
        # A second launch must not create a second worker for this explicitly bound session.
        return


def startup(conf,config,enable):
    if os.name!='nt':raise RuntimeError('Automatic logon startup requires Windows')
    import winreg
    name='TelegentReceiver-'+hashlib.sha256(str(Path(config).resolve()).casefold().encode()).hexdigest()[:16]
    args=command(config);pythonw=Path(sys.executable).with_name('pythonw.exe')
    if not pythonw.is_file():raise RuntimeError('Hidden Python executable unavailable')
    args[0]=str(pythonw);value=subprocess.list2cmdline(args)
    with winreg.CreateKey(winreg.HKEY_CURRENT_USER,r'Software\Microsoft\Windows\CurrentVersion\Run') as key:
        try:current,_=winreg.QueryValueEx(key,name)
        except FileNotFoundError:current=None
        legacy=list(args);legacy[-1]='run'
        if current and current not in (value,subprocess.list2cmdline(legacy)):
            raise RuntimeError('Externally changed startup entry left untouched')
        if enable:winreg.SetValueEx(key,name,0,winreg.REG_SZ,value)
        elif current:winreg.DeleteValue(key,name)
    ipc.write_receipt(runtime(conf)/'service.json',{'startup':bool(enable)})


def main():
    parser=argparse.ArgumentParser(description=__doc__);parser.add_argument('--config',required=True)
    sub=parser.add_subparsers(dest='action',required=True)
    p=sub.add_parser('bind');p.add_argument('--session',required=True);p.add_argument('--cwd',default=os.getcwd());p.add_argument('--development',action='store_true');p.add_argument('--rebind',action='store_true')
    p.add_argument('--prepare-window',action='store_true')
    p=sub.add_parser('start');p.add_argument('--startup',action='store_true');p.add_argument('--resume',action='store_true')
    p.add_argument('--recover',metavar='SESSION',help=argparse.SUPPRESS)
    sub.add_parser('run');sub.add_parser('supervise');sub.add_parser('status');sub.add_parser('stop')
    p=sub.add_parser('observe');p.add_argument('id',type=int)
    sub.add_parser('probe');p=sub.add_parser('observe-probe');p.add_argument('nonce')
    p=sub.add_parser('startup');p.add_argument('mode',choices=('on','off'))
    args=parser.parse_args();conf=tg.Conf(args.config);folder=runtime(conf)
    if args.action=='bind':
        try:binding=bind(conf,args.config,args.session,args.cwd,args.development,args.rebind,args.prepare_window)
        except (RuntimeError,OSError,ValueError) as error:parser.exit(1,str(error)+'\n')
        print(json.dumps(binding));return
    if args.action=='status':print(json.dumps(tg.receiver_status(folder)));return
    if args.action=='observe':observe(conf,args.id);return
    if args.action in ('probe','observe-probe'):probe(conf,getattr(args,'nonce',None));return
    if args.action=='stop':(folder/'stop').touch();return
    if args.action=='startup':startup(conf,args.config,args.mode=='on');return
    binding=ipc.load_json(folder/'binding.json')
    if not binding:raise RuntimeError('Bind the intended session first')
    if binding.get('mode') == 'desktop':
        parser.exit(1,'Desktop обслуживает общий процесс. Используйте connect --desktop.\n')
    if args.action=='start':
        if args.resume and (folder/'stop').exists():return
        if args.recover:
            if (not args.resume or args.startup or args.recover!=binding['thread']
                    or ipc.load_json(folder/'service.json').get('startup') is not True
                    or binding.get('account_id')!=conf.routing_id
                    or Path(args.config).resolve()!=Path(binding['config']).resolve()
                    or Path.cwd().resolve()!=Path(binding['cwd']).resolve()):
                return
            session_metadata(args.recover,binding['cwd'])
        key=supervisor_key(binding);running=not unlocked(key)
        if running and not tg.receiver_owns_lock(bridge.session_lock_path(key),args.config):
            parser.exit(1,'Сессия Codex уже занята слушателем; выбери отдельную сессию\n')
        if (folder/'stop').exists():
            if args.resume:return
            deadline=time.time()+35
            while (not unlocked(binding['thread']) or not unlocked(key)) and time.time()<deadline:time.sleep(.2)
            if not unlocked(binding['thread']) or not unlocked(key):raise RuntimeError('Previous receiver is still stopping; its stop request was preserved')
            (folder/'stop').unlink(missing_ok=True)
            running=False
        if args.startup:startup(conf,args.config,True)
        if running:print('Слушатель Codex для этого аккаунта уже запущен.');return
        options={'creationflags':subprocess.CREATE_NO_WINDOW} if os.name=='nt' else {'start_new_session':True}
        with (folder/'stdout.log').open('ab') as stdout,(folder/'stderr.log').open('ab') as stderr:
            child=subprocess.Popen(command(args.config),cwd=binding['cwd'],stdin=subprocess.DEVNULL,stdout=stdout,stderr=stderr,**options)
        print(f'Процесс слушателя Codex запущен (PID {child.pid}). Готовность показывает codex listener-status.');return
    if args.action=='supervise':supervise(conf,args.config);return
    os.chdir(binding['cwd']);service(conf)


if __name__=='__main__':main()
