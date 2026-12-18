"""BonoRepro V4.1 | gestión por lote, aprobaciones y avisos corporativos.
El diario es la única fuente de verdad. No se modifica ni borra el historial.
"""
from __future__ import annotations
import calendar, datetime as dt, hashlib, hmac, json, re, secrets, sqlite3, threading, unicodedata, uuid, time, logging
from zoneinfo import ZoneInfo
from pathlib import Path
from contextlib import closing

TZ=ZoneInfo('America/Lima')
FARMS=('Chilco I','Chilco II','Chilco III','Chilco IV')
TYPES=('Levante','Producción · Primera etapa','Producción · Segunda etapa')
ROLES={'admin':'Administrador','asistente_prod':'Asistente de Producción','asistente_cg':'Asistente de Control de Gestión','supervisor':'Supervisor de Producción','gh':'Gestión Humana','jefe_prod':'Jefe de Producción','coordinador_cg':'Coordinador de Control de Gestión','gg':'Gerencia General'}
STEPS=(
 (13,'Confirmar cierre de lotes','asistente_prod','Constancia de cierre o corte de evaluación.'),
 (14,'Enviar lotes para bonos','asistente_cg','Referencia de lotes habilitados y comunicación.'),
 (15,'Registrar participantes y % de participación','supervisor','Descargar, completar y confirmar participantes desde la planilla mensual.'),
 (17,'Registrar asistencia del personal','gh','Descargar la asistencia precargada, verificar faltas y confirmar.'),
 (18,'Cálculo del bono','asistente_cg','Calcula el bono desde sus indicadores y registra el sustento de revisión.'),
 (18,'Validar bono','jefe_prod','Verifica la herramienta de cálculo y registra tu conformidad u observación.'),
 (19,'Dar conformidad al bono','coordinador_cg','Revisa los importes y criterios económicos del bono validado por Producción y registra la conformidad de Planeamiento Estratégico.'),
 (20,'Aprobar pago del incentivo','gg','Aprueba la propuesta conciliada y las validaciones precedentes.'),
 (21,'Gestionar pago del bono','gh','Referencia de confirmación de pago fuera de BonoRepro.'),
)
HEADER=['event_id','entity_id','event_type','revision','actor','role','farm','timestamp','payload_json']
CAT_HEADER=['granja','galpon']
CATALOG=[[farm,f'G-{i:02}'] for farm in FARMS for i in range(1,13)]
SHEETS={'RT1_Granjas':CAT_HEADER,'RT1_Registro':HEADER}
ITERATIONS=600_000
class RuleError(ValueError): pass
class StorageError(RuntimeError): pass

VERSION144='4.1'
EVENTS_TTL=12  # segundos que se reutiliza la lectura de Google Sheets entre usuarios y reruns

def diagnostic144(exc):
    import traceback
    chain=[];seen=set();current=exc
    while current is not None and id(current) not in seen and len(chain)<4:
        seen.add(id(current));frames=traceback.extract_tb(current.__traceback__)
        own=[f'{f.name}:{f.lineno}' for f in frames if Path(f.filename).name=='app.py']
        info={'type':type(current).__name__,'frames':' > '.join(own[-6:]) or 'externo'}
        code=getattr(getattr(current,'response',None),'status_code',None)
        if isinstance(code,int):info['http']=code
        chain.append(info);current=current.__cause__ or current.__context__
    return ' | '.join(x['type']+' · '+x['frames']+(f" · HTTP {x['http']}" if 'http' in x else '') for x in chain)

def now(): return dt.datetime.now(TZ)
def greeting26(moment=None):
    local=now() if moment is None else moment.astimezone(TZ)
    return 'Buenos días' if local.hour<12 else 'Buenas tardes' if local.hour<19 else 'Buenas noches'
def refresh_greeting26(value, salute=None):
    # Solo sustituye el saludo convencional inicial; conserva el resto del texto.
    return re.sub(r'^(\s*)(?:Buenos d[ií]as|Buenas tardes|Buenas noches)(?=[,.:!\s]|$)',lambda m:m.group(1)+(salute or greeting26()),str(value or ''),count=1,flags=re.IGNORECASE)
def date_today(): return now().date()
def stamp(): return now().isoformat(timespec='seconds')
def text(v): return str(v or '').strip()
def clean(v,label,maxlen=250):
    v=text(v)
    if not v or len(v)>maxlen or any(ord(c)<32 for c in v): raise RuleError(f'{label}: completa un texto válido (máx. {maxlen} caracteres).')
    return v

def normalize_lot(v):
    v=unicodedata.normalize('NFKC',clean(v,'Código de lote',60)).upper()
    if not re.fullmatch(r'[A-Z0-9][A-Z0-9._ /-]{0,59}',v): raise RuleError('Código de lote inválido. Usa letras, números, espacio, punto, guion o barra.')
    return re.sub(r' +',' ',v)

def period_ok(v):
    if not re.fullmatch(r'20\d\d-(0[1-9]|1[0-2])',text(v)): raise RuleError('Periodo inválido. Usa AAAA-MM.')
    return v

def due(period,step):
    y,m=map(int,period_ok(period).split('-')); return dt.date(y,m,STEPS[step][0])

def hash_password(password):
    salt=secrets.token_bytes(16); return salt.hex()+':'+hashlib.pbkdf2_hmac('sha256',password.encode(),salt,ITERATIONS).hex()
def verify_password(password,encoded):
    if not isinstance(password,str) or len(password)>1024: return False
    try:
        salt,digest=encoded.split(':'); return hmac.compare_digest(hashlib.pbkdf2_hmac('sha256',password.encode(),bytes.fromhex(salt),ITERATIONS),bytes.fromhex(digest))
    except (ValueError,TypeError,AttributeError): return False

def load_users(config):
    users={}
    for key,raw in config.items():
        login=text(key).lower(); role=raw.get('role'); farm=raw.get('farm'); name=text(raw.get('name')); ph=text(raw.get('password_hash'))
        if not re.fullmatch(r'[a-z0-9._@-]{1,100}',login) or login in users or role not in ROLES or farm not in ('Todas',*FARMS) or not name or len(name)>150 or not re.fullmatch('[0-9a-f]{32}:[0-9a-f]{64}',ph): raise RuleError('Usuario mal configurado en Secrets.')
        if role=='admin' and farm!='Todas': raise RuleError('El administrador debe tener acceso a todas las granjas.')
        if raw.get('active',True) is True: users[login]={'login':login,'role':role,'farm':farm,'name':name,'password_hash':ph}
    if not any(u['role']=='admin' for u in users.values()): raise RuleError('Configura un administrador activo.')
    return users

def fingerprint(u): return hashlib.sha256(json.dumps(u,sort_keys=True).encode()).hexdigest()
def scope(u,farm): return u['farm'] in ('Todas',farm)
def can_act(u,farm,*roles):
    # Administración tiene acceso operativo transversal, sin cambiar su identidad.
    return scope(u,farm) and (u['role']=='admin' or u['role'] in roles)

def allow(u,farm,*roles):
    if not can_act(u,farm,*roles): raise RuleError('No tienes permiso para esta actividad o granja.')

def event(kind,entity,rev,u,farm,payload,eid=None):
    return dict(zip(HEADER,[eid or uuid.uuid4().hex,entity,kind,rev,u['login'],u['role'],farm,stamp(),json.dumps(payload,ensure_ascii=False,separators=(',',':'),sort_keys=True)]))

def row_of(e): return [e[k] for k in HEADER]
def read_rows(rows):
    if not rows or rows[0]!=HEADER: raise StorageError('Encabezados RT1_Registro incompatibles. No se modificó el libro.')
    result=[]
    for r in rows[1:]:
        if not any(r): continue
        if len(r)!=len(HEADER): raise StorageError('Fila incompleta en el diario. Se bloquean escrituras.')
        d=dict(zip(HEADER,r));
        try: d['revision']=int(d['revision'])
        except (ValueError,TypeError): raise StorageError('Revisión inválida en diario.')
        result.append(d)
    return result

def replay(events):
    state={'lots':{},'processes':{},'events':[]}; seen={}
    for e in events:
        eid=e['event_id']
        if eid in seen:
            if seen[eid]!=e: raise StorageError('ID de evento repetido con contenido distinto. Diario bloqueado.')
            continue
        seen[eid]=e
        try: apply(state,e)
        except (RuleError,KeyError,TypeError,ValueError,IndexError) as exc: raise StorageError(f'Conflicto de integridad en diario ({eid[:8]}). Escritura bloqueada.') from exc
        state['events'].append(e)
    return state

def apply(s,e):
    p=json.loads(e['payload_json']); kind=e['event_type']; key=e['entity_id']; farm=e['farm']; rev=e['revision']; role=e['role']
    if farm not in FARMS or role not in ROLES or not e['actor']: raise RuleError('Evento inválido.')
    when=dt.datetime.fromisoformat(e['timestamp']);
    if when.tzinfo is None: raise RuleError('Fecha sin zona horaria.')
    if kind=='LOT_CREATE':
        if key in s['lots'] or rev!=1 or role not in ('admin','asistente_prod','asistente_cg'): raise RuleError('Alta de lote inválida.')
        code=normalize_lot(p['code']); gs=p['galpones']; genetic=p['genetic']
        if len(gs)!=len(set(gs)) or any(g not in [r[1] for r in CATALOG if r[0]==farm] for g in gs): raise RuleError('Selecciona galpones válidos y sin duplicados.')
        if genetic not in ('ROSS','COBB','Por confirmar'): raise RuleError('Genética inválida.')
        if any(l['farm']==farm and l['code']==code for l in s['lots'].values()): raise RuleError('El lote ya existe en esta granja.')
        s['lots'][key]={'id':key,'farm':farm,'code':code,'galpones':gs,'genetic':genetic,'created':e['timestamp'],'actor':e['actor'],'revision':rev}; return
    if kind=='PROCESS_CREATE':
        if key in s['processes'] or rev!=1 or role not in ('asistente_prod','asistente_cg','admin'): raise RuleError('Alta de expediente inválida.')
        period=period_ok(p['period']); typ=p['type']; lots=p['lots'];
        if typ not in TYPES or not lots or len(lots)!=len(set(lots)) or any(l not in s['lots'] or s['lots'][l]['farm']!=farm for l in lots): raise RuleError('Selecciona lotes válidos de la misma granja.')
        if any(pr['type']==typ and pr['status']!='Cancelado' and set(pr['lots'])&set(lots) for pr in s['processes'].values()): raise RuleError('Uno de los lotes ya tiene un expediente vigente de ese tipo, incluso en otro periodo.')
        s['processes'][key]={'id':key,'farm':farm,'period':period,'type':typ,'lots':lots,'revision':rev,'created':e['timestamp'],'done':[],'observation':None,'status':'En gestión','note':text(p.get('note'))}; return
    pr=s['processes'].get(key)
    if not pr or pr['farm']!=farm or rev!=pr['revision']+1 or pr['status'] in ('Pagado registrado','Cancelado','No aplica'): raise RuleError('Expediente cerrado o versión desactualizada.')
    i=len(pr['done']); evidence=clean(p.get('evidence'),'Referencia / sustento',500)
    if kind in ('COMPLETE','OBSERVE'):
        if i>=len(STEPS) or p['step']!=i or role not in ('admin',STEPS[i][2]): raise RuleError('Actividad fuera de secuencia o responsable incorrecto.')
        if kind=='COMPLETE':
            pr['done'].append({'step':i,'actor':e['actor'],'role':role,'at':e['timestamp'],'evidence':evidence}); pr['observation']=None
            if len(pr['done'])==len(STEPS): pr['status']='Pagado registrado'
        else: pr['observation']={'step':i,'actor':e['actor'],'role':role,'at':e['timestamp'],'evidence':evidence}
    elif kind=='REOPEN':
        if (role not in ('admin','coordinador_cg') and not (p.get('return36') is True and 1<=i<=7 and p['step']==i-1 and role==STEPS[i][2])) or not isinstance(p['step'],int) or not 0<=p['step']<i: raise RuleError('Solo Coordinación o Administración puede devolver una actividad ya realizada.')
        pr['done']=pr['done'][:p['step']]; pr['observation']={'step':p['step'],'actor':e['actor'],'role':role,'at':e['timestamp'],'evidence':evidence}
    elif kind in ('CANCEL','NOT_APPLICABLE'):
        if role not in ('admin','coordinador_cg') or i>=8: raise RuleError('Solo Coordinación o Administración puede cerrar sin pago antes de la aprobación registrada.')
        pr['status']='Cancelado' if kind=='CANCEL' else 'No aplica'; pr['closure']={'actor':e['actor'],'role':role,'at':e['timestamp'],'evidence':evidence}
    else: raise RuleError('Evento desconocido.')
    pr['revision']=rev

class SQLiteStore:
    def __init__(self,path): self.path=str(path)
    def _connect(self):
        c=sqlite3.connect(self.path,timeout=15); c.execute('CREATE TABLE IF NOT EXISTS events (seq INTEGER PRIMARY KEY AUTOINCREMENT, id TEXT UNIQUE NOT NULL, body TEXT NOT NULL)'); return c
    def events(self):
        with closing(self._connect()) as c: return [json.loads(r[0]) for r in c.execute('SELECT body FROM events ORDER BY seq')]
    def commit(self,builder):
        with closing(self._connect()) as c, c:
            c.execute('BEGIN IMMEDIATE'); ev=[json.loads(r[0]) for r in c.execute('SELECT body FROM events ORDER BY seq')]; s=replay(ev); built=builder(s); batch=built if isinstance(built,list) else [built]
            for e in batch:apply(s,e)
            c.executemany('INSERT INTO events(id,body) VALUES (?,?)',[(e['event_id'],json.dumps(e,ensure_ascii=False)) for e in batch]); return batch[-1]

class SheetsStore:
    """Solo RT1_*. Un proceso escritor. Sheets no ofrece compare-and-swap."""
    def __init__(self,book,lock): self.book=book; self.lock=lock
    def sheets(self): return {w.title:w for w in self.book.worksheets()}
    def initialized(self):
        found=set(self.sheets())&set(SHEETS)
        if found and found!=set(SHEETS): raise StorageError('Instalación RT1 parcial: revisión administrativa requerida.')
        return bool(found)
    @staticmethod
    def cells(row): return {'values':[{'userEnteredValue':{'stringValue':str(v)}} for v in row]}
    def initialize(self):
        with self.lock:
            if self.initialized(): self.events(); return
            existing={w.id for w in self.sheets().values()}; req=[]
            for name,header in SHEETS.items():
                sid=secrets.randbelow(2_000_000_000)+1
                while sid in existing: sid=secrets.randbelow(2_000_000_000)+1
                existing.add(sid); rows=[header]+(CATALOG if name=='RT1_Granjas' else [])
                req.extend([{'addSheet':{'properties':{'sheetId':sid,'title':name,'gridProperties':{'rowCount':max(100,len(rows)+1),'columnCount':len(header),'frozenRowCount':1}}}}, {'updateCells':{'start':{'sheetId':sid,'rowIndex':0,'columnIndex':0},'rows':[self.cells(r) for r in rows],'fields':'userEnteredValue'}}])
            self.book.batch_update({'requests':req}); self.events()
    @staticmethod
    def _read_retry(fn):
        for i in range(3):
            try: return fn()
            except (RuleError,StorageError): raise
            except Exception as exc:
                response=getattr(exc,'response',None)
                status=getattr(response,'status_code',None) or getattr(exc,'code',None)
                transient=status in (408,429,500,502,503,504) or isinstance(exc,(TimeoutError,ConnectionError)) or type(exc).__name__ in ('ReadTimeout','ConnectTimeout','ConnectionError','Timeout')
                if transient and i<2: time.sleep(.6*(2**i));continue
                suffix=f' (HTTP {status})' if isinstance(status,int) else ''
                if status in (401,403):raise StorageError('Google no autorizó la lectura. Revisa los permisos de la cuenta de servicio'+suffix+'.') from exc
                if status==429:raise StorageError('Google alcanzó el límite temporal de consultas. Actualiza la vista más tarde; no se repitió ninguna escritura.') from exc
                raise StorageError('No se pudo leer o verificar el registro en Google'+suffix+'. Actualiza la vista antes de repetir.') from exc
    _cache={'t':0.0,'rows':None}
    def events(self,fresh=False):
        c=SheetsStore._cache
        if not fresh and c['rows'] is not None and time.monotonic()-c['t']<EVENTS_TTL: return c['rows']
        rows=self._read_events(); c['t']=time.monotonic(); c['rows']=rows; return rows
    def _read_events(self):
        # A single values request reads both RT1 sheets. The catalogue and journal
        # headers are validated on every read; no metadata request is needed here.
        result=self._read_retry(lambda:self.book.values_batch_get(["'RT1_Granjas'","'RT1_Registro'"],params={'valueRenderOption':'UNFORMATTED_VALUE'})).get('valueRanges',[])
        if len(result)!=2: raise StorageError('Lectura incompleta de Sheets.')
        if result[0].get('values',[])!=[CAT_HEADER]+CATALOG: raise StorageError('Catálogo RT1 modificado. No se permiten escrituras.')
        return read_rows(result[1].get('values',[]))
    def commit(self,builder):
        with self.lock:
            s=replay(self.events(True)); built=builder(s); batch=built if isinstance(built,list) else [built]
            for e in batch:apply(s,e)
            e=batch[-1];ref=e['event_id'][:8]
            meta=self._read_retry(self.sheets)
            if 'RT1_Registro' not in meta:raise StorageError('No se encontró RT1_Registro. No se realizó la escritura.')
            sid=meta['RT1_Registro'].id
            try:
                self.book.batch_update({'requests':[{'appendCells':{'sheetId':sid,'rows':[self.cells(row_of(x)) for x in batch],'fields':'userEnteredValue'}}]})
            except Exception as exc:
                # Never repeat an append automatically, including when the API timed out.
                try:
                    events=self.events(True); replay(events)
                    if all(any(x==b for x in events) for b in batch): return e
                except Exception: pass
                status=getattr(getattr(exc,'response',None),'status_code',None) or getattr(exc,'code',None)
                if status in (401,403): msg='Google rechazó la escritura. Revisa los permisos de edición de la cuenta de servicio.'
                elif status==429: msg='Google limitó temporalmente la escritura. Actualiza el registro antes de intentar de nuevo.'
                elif status==400: msg='Google rechazó el formato de escritura o el límite de la hoja. Consulta el diagnóstico de almacenamiento.'
                else: msg='No se confirmó el guardado. Actualiza el registro antes de intentar de nuevo.'
                raise StorageError(f'{msg} Referencia {ref}. No se reenvió automáticamente.') from exc
            try:
                confirmed=self.events(True); replay(confirmed)
                if all(any(x==b for x in confirmed) for b in batch): return e
            except StorageError as exc:
                raise StorageError(f'Google respondió al guardado, pero no se pudo verificar el registro. Actualiza la vista. Referencia {ref}.') from exc
            raise StorageError(f'No aparece el cambio en el diario. Actualiza la vista. Referencia {ref}.')

class Service:
    def __init__(self,store,user): self.store=store; self.user=user
    def state(self): return replay(self.store.events())
    def create_lot(self,farm,code,galpones,genetic):
        allow(self.user,farm,'admin','asistente_prod','asistente_cg'); code=normalize_lot(code)
        return self.store.commit(lambda s:event('LOT_CREATE','LOT-'+uuid.uuid4().hex[:16],1,self.user,farm,{'code':code,'galpones':sorted(galpones),'genetic':genetic}))
    def create_process(self,farm,period,typ,lots,note=''):
        allow(self.user,farm,'admin','asistente_prod','asistente_cg'); period_ok(period)
        return self.store.commit(lambda s:event('PROCESS_CREATE','BON-'+uuid.uuid4().hex[:16],1,self.user,farm,{'period':period,'type':typ,'lots':lots,'note':text(note)[:500]}))
    def change(self,pid,expected,kind,evidence,step=None):
        def build(s):
            pr=s['processes'].get(pid)
            if not pr or pr['revision']!=expected: raise RuleError('El expediente cambió. Actualiza antes de continuar.')
            i=len(pr['done']); role=STEPS[i][2] if kind in ('COMPLETE','OBSERVE') and i<len(STEPS) else 'coordinador_cg'
            allow(self.user,pr['farm'],role)
            return event(kind,pid,expected+1,self.user,pr['farm'],{'step':i if kind in ('COMPLETE','OBSERVE') else step,'evidence':clean(evidence,'Referencia / sustento',500)})
        return self.store.commit(build)

def display_status(pr,today=None):
    if pr['status']!='En gestión': return pr['status']
    if pr['observation']: return 'Observado'
    return 'Vencido' if (today or date_today())>due(pr['period'],len(pr['done'])) else 'En gestión'


# ---------- V1.2: personal, plantillas, asistencia y cálculo de bonos ----------
import io, math, zipfile
from decimal import Decimal, InvalidOperation
from collections import Counter

PERSONAL_ROLES=('admin','gh','coordinador_cg')
BONUS_ROLES=('GALPONERO','AYUDANTE GALPONERO','VOLANTE DESCANSERO','VOLANTE ALIMENTO','BIOSEGURIDAD','GUARDIANES','CAPORAL','SUPERVISOR','MANTENIMIENTO','GRADING','VACUNADORES')
# Solo equivalencias inequívocas; los demás cargos requieren selección expresa.
ROLE_SUGGEST={'GALPONERO':'GALPONERO','VACUNADOR':'VACUNADORES','CAPORAL':'CAPORAL','SUPERVISOR DE PRODUCCION':'SUPERVISOR'}

def norm(v):
    return re.sub(r'\s+',' ',''.join(c for c in unicodedata.normalize('NFKD',str(v or '')) if not unicodedata.combining(c)).strip().upper())

def dni(v,number_format='',known=()):
    if isinstance(v,bool) or v is None: raise RuleError('DNI vacío o inválido.')
    if isinstance(v,(int,float)):
        if not math.isfinite(v) or int(v)!=v or v<0:raise RuleError('DNI numérico inválido.')
        s=str(int(v))
        if number_format=='00000000' and len(s)<=8:s=s.zfill(8)
        elif len(s)<8 and s.zfill(8) in known:s=s.zfill(8)
    else:s=str(v).strip()
    if not re.fullmatch(r'[0-9]{8}',s) or s=='00000000':raise RuleError('DNI debe tener 8 dígitos. No se completan ceros sin evidencia.')
    return s

def numeric(v,label,maximum,integer=False):
    if isinstance(v,bool) or v is None or str(v).strip()=='':raise RuleError(label+' obligatorio.')
    try:x=Decimal(str(v).strip())
    except InvalidOperation:raise RuleError(label+' no numérico.')
    if not x.is_finite() or not 0<=x<=maximum or (integer and x!=x.to_integral_value()):raise RuleError(label+' fuera de rango o no entero.')
    if integer:return int(x)
    if x!=x.quantize(Decimal('.0001')):raise RuleError(label+' admite hasta cuatro decimales.')
    return float(x)

def date_field(v,required=False):
    if v is None or v=='':
        if required:raise RuleError('Fecha obligatoria.')
        return ''
    if isinstance(v,dt.datetime):return v.date().isoformat()
    if isinstance(v,dt.date):return v.isoformat()
    for fmt in ('%Y-%m-%d','%d/%m/%Y'):
        try:return dt.datetime.strptime(str(v).strip(),fmt).date().isoformat()
        except ValueError:pass
    raise RuleError('Fecha inválida; use fecha Excel o dd/mm/aaaa.')

def month_field(v):
    if isinstance(v,(dt.date,dt.datetime)):return period_ok(v.strftime('%Y-%m'))
    s=str(v or '').strip()
    if re.fullmatch(r'20\d\d-\d\d',s):return period_ok(s)
    return period_ok(date_field(v,True)[:7])

def open_xlsx(blob):
    from openpyxl import load_workbook
    if len(blob)>20_000_000:raise RuleError('Archivo supera 20 MB.')
    try:
        with zipfile.ZipFile(io.BytesIO(blob)) as z:
            if sum(x.file_size for x in z.infolist())>120_000_000:raise RuleError('Excel descomprimido demasiado grande.')
            if any('vbaProject' in x.filename for x in z.infolist()):raise RuleError('No se admiten macros.')
        return load_workbook(io.BytesIO(blob),read_only=True,data_only=True,keep_links=False)
    except RuleError:raise
    except Exception as ex:raise RuleError('Excel .xlsx inválido o ilegible.') from ex

def parse_payroll(blob, reference_period=None):
    reference_period=period_ok(reference_period or date_today().strftime("%Y-%m"))
    undated=0
    w=open_xlsx(blob); issues=[]; rows=[]; periods=set(); all_codes=Counter(); total=0
    try:
        if 'BD' not in w.sheetnames:raise RuleError('La planilla debe contener la pestaña BD.')
        sh=w['BD']; it=sh.iter_rows(); head=next(it,()); names=[norm(c.value) for c in head]
        aliases={'dni':('DNI','CODIGO TRABAJADOR'),'name':('NOMBRE TRABAJADOR','NOMBRE_TRABAJADOR'),'area':('AREA',),'section':('SECCION',),'role':('CARGO',),'site':('SEDE',),'start':('FECHA_INGRESO_EMPRESA','FECHA INGRESO EMPRESA'),'end':('FECHA_CESE','FECHA CESE'),'absences':('_DIAS FALTAS','DIAS FALTAS'),'period':('MESANO','MES ANO')}
        idx={}
        for k,choices in aliases.items():
            found=[i for i,n in enumerate(names) if n in choices]
            if not found and k in ('period','absences'):continue
            if len(found)!=1:raise RuleError('Columna ausente o ambigua: '+choices[0])
            idx[k]=found[0]
        for n,cells in enumerate(it,2):
            if n>50000:raise RuleError('La hoja excede 50 mil filas.')
            if not any(c.value is not None for c in cells):continue
            total+=1
            val=lambda k:cells[idx[k]].value if k in idx else None
            cell=cells[idx['dni']]; candidate='REPRODUCTOR' in norm(val('area')) or 'REPRODUCTOR' in norm(val('section'))
            try:code=dni(cell.value,getattr(cell,'number_format',''))
            except RuleError as ex:
                if candidate:issues.append(f'Fila {n}: {ex}')
                continue
            all_codes[code]+=1
            if not candidate:continue
            try:
                try:period=month_field(val('period'));periods.add(period)
                except RuleError:period=None;undated+=1
                start=date_field(val('start'));end=date_field(val('end'))
                if start and end and end<start:raise RuleError('Cese anterior al ingreso.')
                a=val('absences'); a=None if period is None or a is None or a=='' else numeric(a,'Faltas planilla',31)
                rows.append({'dni':code,'name':clean(val('name'),'Nombre',150),'role':clean(val('role'),'Cargo',100),'area':clean(val('area'),'Área',100),'section':text(val('section'))[:100],'site':clean(val('site'),'Sede',100),'start':start,'end':end,'absences':a})
            except RuleError as ex:issues.append(f'Fila {n}: {ex}')
        duplicated={r['dni'] for r in rows if all_codes[r['dni']]>1}
        if duplicated:issues.append(f'{len(duplicated)} códigos de candidatos aparecen repetidos en la planilla. Corregir origen antes de importar.')
        if len(periods)>1:issues.append('La planilla contiene varios meses identificados. Separa los meses para evitar mezclar asistencia.')
        if undated and periods and reference_period not in periods:issues.append('Hay filas sin mes y filas con mes identificado. Selecciona como referencia el mes identificado.')
        if not rows:issues.append('No se encontraron registros de Reproductoras por área o sección.')
        return {'period':next(iter(periods)) if len(periods)==1 else reference_period, 'undated':undated, 'rows':sorted(rows,key=lambda r:r['dni']),'issues':issues,'total':total,'digest':hashlib.sha256(blob).hexdigest()}
    finally:w.close()

def payroll_digest(rows):return hashlib.sha256(json.dumps(rows,sort_keys=True,ensure_ascii=False,separators=(',',':')).encode()).hexdigest()

def master_latest(s,period):
    versions=s.get('payrolls',{}).get(period,[])
    if not versions:raise RuleError('No existe planilla importada para el periodo seleccionado.')
    return versions[-1]

def master_index(s,period):return {r['dni']:r for r in master_latest(s,period)['rows']}

def month_range(start,end):
    period_ok(start);period_ok(end)
    y,m=map(int,start.split('-'));stop=tuple(map(int,end.split('-')));out=[]
    while (y,m)<=stop:
        out.append(f'{y:04}-{m:02}');m+=1
        if m==13:y+=1;m=1
        if len(out)>24:raise RuleError('Máximo 24 meses por evaluación.')
    if not out:raise RuleError('Periodo inicial posterior al final.')
    return out

def suggested_absences(s,code,start,end):
    total=Decimal(0); refs={}
    for period in month_range(start,end):
        try:v=master_latest(s,period)
        except RuleError:return None,{}
        row=next((r for r in v['rows'] if r['dni']==code),None)
        if not row or row['absences'] is None:return None,{}
        total+=Decimal(str(row['absences']));refs[period]=v['revision']
    return (int(total),refs) if total==total.to_integral_value() else (None,refs)

def validate_participants(s,pr,rows,period):
    if not rows or len(rows)>2500:raise RuleError('Registra entre 1 y 2500 participaciones.')
    master=master_index(s,period); seen=set();out=[];errors=[]
    for i,r in enumerate(rows,2):
        try:
            code=dni(r.get('dni'),known=master);person=master.get(code)
            if not person:raise RuleError('DNI no encontrado en el maestro seleccionado.')
            lot=r.get('lot');galpon=r.get('galpon') or '';role=r.get('role')
            if lot not in pr['lots'] or (galpon and galpon not in s['lots'][lot]['galpones']):raise RuleError('Lote o galpón no pertenece al expediente.')
            if role not in BONUS_ROLES:raise RuleError('Cargo de bono no reconocido; selecciona uno oficial.')
            if pr['type']!='Levante' and role in ('GRADING','VACUNADORES'):raise RuleError('Cargo sin criterio de producción confirmado.')
            pct=numeric(r.get('pct'),'Participación %',100)
            key=(code,lot,galpon)
            if key in seen:raise RuleError('Asignación DNI / lote / galpón duplicada.')
            seen.add(key)
            out.append({'dni':code,'name':person['name'],'payroll_role':person['role'],'role':role,'lot':lot,'galpon':galpon,'pct':pct})
        except (RuleError,TypeError) as ex:errors.append(f'Fila {i}: {ex}')
    # El factor se aplica por lote; no permitir que varias asignaciones sumen >100% del mismo DNI/lote.
    totals={};roles={}
    for r in out:
        k=(r['dni'],r['lot']);totals[k]=totals.get(k,Decimal(0))+Decimal(str(r['pct']));roles.setdefault(k,set()).add(r['role'])
    if {(d,l) for d,l,g in seen if not g} & {(d,l) for d,l,g in seen if g}:errors.append('No mezcles participación por lote con registros por galpón del mismo DNI/lote.')
    if any(x>100 for x in totals.values()):errors.append('La participación acumulada de un DNI en un mismo lote supera 100%.')
    if any(len(x)>1 for x in roles.values()):errors.append('Un DNI tiene distintos cargos de bono en el mismo lote; revisar.')
    if errors:raise RuleError('\n'.join(errors[:20])+(' …' if len(errors)>20 else ''))
    return out

def validate_attendance(s,pr,rows,start,end):
    month_range(start,end)
    source=pr.get('participants')
    if not source:raise RuleError('No hay participantes V1.2. Coordinación debe devolver la etapa de participantes.')
    expected={(r['dni'],r['lot']) for r in source['rows']};allowed={(d,l) for d,_ in expected for l in pr['lots']};seen=set();out=[]
    for i,r in enumerate(rows,2):
        code=dni(r.get('dni'),known={k[0] for k in expected});key=(code,r.get('lot'))
        if key not in allowed or key in seen:raise RuleError(f'Fila {i}: DNI/lote ajeno o duplicado.')
        seen.add(key); raw_f=r.get('faltas'); f=numeric(0 if raw_f is None or (isinstance(raw_f,str) and not raw_f.strip()) else raw_f,'Faltas computables',744,True);suggest,refs=suggested_absences(s,code,start,end);note=text(r.get('note'))
        if len(note)>250:raise RuleError('Sustento máximo 250 caracteres.')
        if (suggest is None or f!=suggest) and not note:note='Faltas verificadas por Gestión Humana en matriz de asistencia.'
        out.append({'dni':code,'lot':key[1],'faltas':f,'note':note,'suggested':suggest,'payroll_revisions':refs})
    if not expected.issubset(seen):raise RuleError('Faltan participantes del expediente. No se aceptan registros parciales.')
    return out


ABSENCE_FACTORS={0:1.00,1:0.90,2:0.80,3:0.70,4:0.60,5:0.50}
BONUS_FACTORS={
    'Levante':{
        'ROSS':{'GALPONERO':1.0,'AYUDANTE GALPONERO':0.125,'VOLANTE DESCANSERO':0.125,'VOLANTE ALIMENTO':0.125,'BIOSEGURIDAD':0.0625,'GUARDIANES':0.0625,'CAPORAL':0.125,'SUPERVISOR':1.0,'GRADING':0.08,'VACUNADORES':0.07},
        'COBB':{'GALPONERO':1.0,'AYUDANTE GALPONERO':0.125,'VOLANTE DESCANSERO':0.125,'VOLANTE ALIMENTO':0.125,'BIOSEGURIDAD':0.0625,'GUARDIANES':0.0625,'CAPORAL':0.125,'SUPERVISOR':1.0,'GRADING':0.16,'VACUNADORES':0.14},
    },
    'Producción':{
        'ROSS':{'GALPONERO':1.0,'AYUDANTE GALPONERO':0.125,'VOLANTE DESCANSERO':0.125,'VOLANTE ALIMENTO':0.125,'BIOSEGURIDAD':0.0625,'GUARDIANES':0.0625,'CAPORAL':0.125,'SUPERVISOR':1.0},
        'COBB':{'GALPONERO':1.0,'AYUDANTE GALPONERO':0.25,'VOLANTE DESCANSERO':0.25,'VOLANTE ALIMENTO':0.25,'BIOSEGURIDAD':0.125,'GUARDIANES':0.125,'CAPORAL':0.25,'SUPERVISOR':1.0},
    }
}
CALC_VERSION='RT12'

def clamp(v,lo=0.0,hi=100.0):
    return max(lo,min(hi,float(v)))

def absence_factor(f):
    return 0.0 if int(f)>=6 else ABSENCE_FACTORS.get(int(f),0.0)

def factor_table(process_type):
    return 'Producción' if process_type.startswith('Producción') else 'Levante'

def role_factor(process_type,genetic,role):
    family=factor_table(process_type)
    g=text(genetic).upper()
    if g not in ('ROSS','COBB'): raise RuleError('La genética debe definirse como ROSS o COBB para calcular el bono.')
    try:
        return BONUS_FACTORS[family][g][text(role).upper()]
    except KeyError as exc:
        raise RuleError(f'No existe factor económico configurado para el cargo {role}.') from exc

def levante_amount(metric):
    female_age=numeric(metric.get('female_age'),'Edad hembra (semanas)',99)
    female_uniformity=numeric(metric.get('female_uniformity'),'Uniformidad hembra %',100)
    female_delivery=numeric(metric.get('female_delivery'),'Cumplimiento hembras %',200)
    female_weight=numeric(metric.get('female_weight'),'Cumplimiento peso hembra %',200)
    male_uniformity=numeric(metric.get('male_uniformity'),'Uniformidad macho %',100)
    male_delivery=numeric(metric.get('male_delivery'),'Cumplimiento machos %',200)
    male_weight=numeric(metric.get('male_weight'),'Cumplimiento peso macho %',200)
    f_gate=1.0 if female_age>=21 and female_uniformity>=81 else 0.0
    m_gate=1.0 if male_uniformity>=81 else 0.0
    f_score=((clamp(female_delivery)+clamp(female_weight))/2)/100
    m_score=((clamp(male_delivery)+clamp(male_weight))/2)/100
    female_amount=round(600*f_gate*f_score,2)
    male_amount=round(400*m_gate*m_score,2)
    total=round(female_amount+male_amount,2)
    return {'version':CALC_VERSION,'max_total':1000.0,'female_amount':female_amount,'male_amount':male_amount,'base_total':total,'gates':{'female_age_ok':female_age>=21,'female_uniformity_ok':female_uniformity>=81,'male_uniformity_ok':male_uniformity>=81},'inputs':{'female_age':female_age,'female_uniformity':female_uniformity,'female_delivery':female_delivery,'female_weight':female_weight,'male_uniformity':male_uniformity,'male_delivery':male_delivery,'male_weight':male_weight}}

def production_amount(metric,stage):
    target_week=41 if stage==1 else 55
    eggs_real=numeric(metric.get('eggs_real'),'Huevos por ave real',300)
    eggs_std=numeric(metric.get('eggs_std'),'Huevos por ave estándar',300)
    bombs=numeric(metric.get('bomb_pct'),'Huevos bomba %',100)
    age=numeric(metric.get('age_week'),'Edad evaluada (semanas)',120)
    if eggs_std<=0: raise RuleError('El estándar de huevos debe ser mayor que cero.')
    compliance=round((eggs_real/eggs_std)*100,2)
    age_factor=min(age/target_week,1.0)
    productividad=round(840*(clamp(compliance)*age_factor/100),2)
    if bombs<=2: sanidad_factor=1.0
    elif bombs>=6: sanidad_factor=0.0
    else: sanidad_factor=(6-float(bombs))/4
    sanidad=round(160*sanidad_factor,2)
    total=round(productividad+sanidad,2)
    return {'version':CALC_VERSION,'target_week':target_week,'compliance_pct':compliance,'productivity_amount':productividad,'health_amount':sanidad,'base_total':total,'inputs':{'age_week':age,'eggs_real':eggs_real,'eggs_std':eggs_std,'bomb_pct':bombs}}

def calculate_process_bonus(s,pr,raw_metrics):
    if not pr.get('participants'): raise RuleError('Primero confirma los participantes.')
    if not pr.get('attendance'): raise RuleError('Primero confirma la asistencia.')
    if not isinstance(raw_metrics,list) or not raw_metrics: raise RuleError('Completa las variables productivas de cada lote.')
    provided={text(r.get('lot')) for r in raw_metrics}
    expected=set(pr['lots'])
    if provided!=expected: raise RuleError('Debes registrar exactamente un cálculo por cada lote del expediente.')
    lot_results=[]; worker_rows=[]
    attendance={(r['dni'],r['lot']):r for r in pr['attendance']['rows']}
    ptype=pr['type']
    for r in raw_metrics:
        lot_id=text(r.get('lot'))
        lot=s['lots'].get(lot_id)
        if not lot or lot['farm']!=pr['farm']: raise RuleError('Lote inválido en el cálculo.')
        genetic=lot['genetic'] if lot['genetic'] in ('ROSS','COBB') else text(r.get('genetic')).upper()
        if ptype=='Levante': base=levante_amount({**r,'genetic':genetic})
        elif ptype=='Producción · Primera etapa': base=production_amount({**r,'genetic':genetic},1)
        else: base=production_amount({**r,'genetic':genetic},2)
        lot_results.append({'lot':lot_id,'lot_code':lot['code'],'genetic':genetic,'base_total':base['base_total'],'detail':base})
        for part in [x for x in pr['participants']['rows'] if x['lot']==lot_id]:
            att=attendance.get((part['dni'],lot_id))
            if not att: raise RuleError(f'No existe asistencia para {part["dni"]} en el lote {lot["code"]}.')
            factor=role_factor(ptype,genetic,part['role'])
            af=absence_factor(att['faltas'])
            bruto=round(base['base_total']*factor*(float(part['pct'])/100),2)
            final=round(bruto*af,2)
            worker_rows.append({'dni':part['dni'],'name':part['name'],'lot':lot_id,'lot_code':lot['code'],'role':part['role'],'payroll_role':part['payroll_role'],'participation_pct':part['pct'],'factor':factor,'absence_days':att['faltas'],'absence_factor':af,'gross_bonus':bruto,'final_bonus':final})
    totals={}
    for r in worker_rows:
        acc=totals.setdefault(r['dni'],{'dni':r['dni'],'name':r['name'],'lots':set(),'gross_bonus':0.0,'final_bonus':0.0})
        acc['lots'].add(r['lot_code'])
        acc['gross_bonus']=round(acc['gross_bonus']+r['gross_bonus'],2)
        acc['final_bonus']=round(acc['final_bonus']+r['final_bonus'],2)
    totals_rows=[{'dni':v['dni'],'name':v['name'],'lots':', '.join(sorted(v['lots'])),'gross_bonus':v['gross_bonus'],'final_bonus':v['final_bonus']} for v in sorted(totals.values(),key=lambda x:(-x['final_bonus'],x['name']))]
    summary={'lot_count':len(lot_results),'assignment_count':len(worker_rows),'person_count':len(totals_rows),'base_total':round(sum(x['base_total'] for x in lot_results),2),'gross_total':round(sum(x['gross_bonus'] for x in worker_rows),2),'final_total':round(sum(x['final_bonus'] for x in worker_rows),2)}
    return {'version':CALC_VERSION,'process_type':ptype,'lots':lot_results,'workers':worker_rows,'totals':totals_rows,'summary':summary}

# El mismo diario de V1.0 conserva compatibilidad. Datos nuevos con versiones inmutables.
_apply_v10=apply

def apply(s,e):
    p=json.loads(e['payload_json']);kind=e['event_type'];s.setdefault('payrolls',{})
    if kind=='PAYROLL_IMPORT':
        period=period_ok(p['period']);versions=s['payrolls'].setdefault(period,[]);rows=p['rows']
        if dt.datetime.fromisoformat(e['timestamp']).tzinfo is None:raise RuleError('Fecha de importación sin zona horaria.')
        if e['farm']!='Todas' or e['role'] not in PERSONAL_ROLES or e['entity_id']!='PLAN-'+period or e['revision']!=len(versions)+1 or not e['actor']:raise RuleError('Importación sin permiso o revisión incorrecta.')
        if not rows or len(rows)>1000 or len({dni(r['dni']) for r in rows})!=len(rows):raise RuleError('Maestro vacío o duplicado.')
        if any(v['digest']==p['digest'] or v['content']==payroll_digest(rows) for v in versions):raise RuleError('Esta planilla ya fue importada.')
        versions.append({'revision':e['revision'],'rows':rows,'digest':p['digest'],'content':payroll_digest(rows),'at':e['timestamp'],'actor':e['actor']});return
    pr=s['processes'].get(e['entity_id']);step=p.get('step');data=p.get('data')
    if kind=='COMPLETE' and data is not None:
        if not pr or step not in (2,3,4):raise RuleError('Datos fuera de etapa.')
        if step==2:
            period=data['period'];version=master_latest(s,period)
            if data['master_revision']!=version['revision']:raise RuleError('La planilla cambió; actualiza participantes.')
            if validate_participants(s,pr,data['rows'],period)!=data['rows']:raise RuleError('Participantes inconsistentes.')
        elif step==3:
            if data['participant_revision']!=pr.get('participants',{}).get('revision'):raise RuleError('Participantes cambiaron.')
            if validate_attendance(s,pr,data['rows'],data['start'],data['end'])!=data['rows']:raise RuleError('Asistencia inconsistente.')
        else:
            calc=calculate_process_bonus(s,pr,data['input_rows'])
            if calc['summary']!=data['summary'] or calc['totals']!=data['totals'] or calc['lots']!=data['lots'] or calc['workers']!=data['workers']:
                raise RuleError('Cálculo inconsistente. Vuelve a generar la propuesta.')
    _apply_v10(s,e)
    if pr and kind=='COMPLETE' and data is not None:
        if step==2: pr['participants']={**data,'revision':e['revision']}
        elif step==3: pr['attendance']={**data,'revision':e['revision']}
        elif step==4: pr['calculation']={**data,'revision':e['revision']}
    if pr and kind=='REOPEN':
        if step<=2:pr.pop('participants',None)
        if step<=3:pr.pop('attendance',None)
        if step<=4:pr.pop('calculation',None)

_ServiceV10=Service
class Service(_ServiceV10):
    def import_payroll(self,parsed,expected,replace=False):
        if self.user['role'] not in PERSONAL_ROLES or self.user['farm']!='Todas':raise RuleError('Solo Gestión Humana, Coordinación o administración global pueden importar.')
        if parsed['issues']:raise RuleError('Corrige las observaciones de la planilla.')
        def build(s):
            vs=s.get('payrolls',{}).get(parsed['period'],[])
            if len(vs)!=expected or (vs and not replace):raise RuleError('Confirma la nueva versión y actualiza la vista.')
            if vs and vs[-1].get('digest')==parsed['digest']:raise RuleError('Esta planilla ya está guardada. No se creó una nueva versión.')
            return checked_event('PAYROLL_IMPORT','PLAN-'+parsed['period'],expected+1,self.user,'Todas',{k:parsed[k] for k in ('period','rows','digest')})
        return self.store.commit(build)
    def change(self,pid,expected,kind,evidence,step=None):
        if kind=='COMPLETE':
            # Check inside the commit, avoiding a race and preventing manual bypass.
            def build(s):
                pr=s['processes'].get(pid)
                if not pr or pr['revision']!=expected:raise RuleError('Expediente desactualizado.')
                i=len(pr['done'])
                if i in (2,3):raise RuleError('Completa la etapa estructurada en BonoRepro.')
                if i==4:raise RuleError('Registra la constancia de la herramienta externa validada.')
                if i>=5 and pr.get('calculation'):raise RuleError('El cálculo histórico RT12 no está conciliado. Coordinación debe devolver la actividad de cálculo y registrar la herramienta externa validada.')
                if i>=9:raise RuleError('Expediente cerrado.')
                allow(self.user,pr['farm'],STEPS[i][2]);return event(kind,pid,expected+1,self.user,pr['farm'],{'step':i,'evidence':clean(evidence,'Sustento',500)})
            return self.store.commit(build)
        return super().change(pid,expected,kind,evidence,step)
    def submit_participants(self,pid,expected,period,master_revision,rows):
        def build(s):
            pr=checked_process(s,pid,expected,2,self.user);version=master_latest(s,period)
            if version['revision']!=master_revision:raise RuleError('La planilla cambió; descarga un formato actualizado.')
            data={'period':period,'master_revision':master_revision,'rows':validate_participants145(s,pr,rows,period)}
            return checked_event('COMPLETE',pid,expected+1,self.user,pr['farm'],{'step':2,'evidence':'Participantes registrados y validados en ReproTrack V1.2.','data':data})
        return self.store.commit(build)
    def submit_attendance(self,pid,expected,start,end,rows):
        def build(s):
            pr=checked_process(s,pid,expected,3,self.user); out=validate_attendance(s,pr,rows,start,end)
            data={'start':start,'end':end,'participant_revision':pr['participants']['revision'],'rows':out}
            return checked_event('COMPLETE',pid,expected+1,self.user,pr['farm'],{'step':3,'evidence':'Asistencia confirmada por Gestión Humana en ReproTrack V1.2.','data':data})
        return self.store.commit(build)
    def submit_calculation(self,pid,expected,input_rows):
        raise RuleError('El motor RT12 es una simulación no conciliada. No puede registrar importes para pago.')
    def submit_external_tool(self,pid,expected,evidence):
        def build(s):
            pr=checked_process(s,pid,expected,4,self.user)
            if not pr.get('participants') or not pr.get('attendance'):raise RuleError('Confirma participantes y asistencia antes de registrar la herramienta.')
            return checked_event('COMPLETE',pid,expected+1,self.user,pr['farm'],{'step':4,'evidence':'Herramienta externa verificada: '+clean(evidence,'Referencia verificable',440)})
        return self.store.commit(build)

def checked_event(*args):
    e=event(*args)
    if len(e['payload_json'].encode('utf-16-le'))//2>45000:raise RuleError('Registro supera el límite seguro de una celda de Sheets. Solicita una ampliación del almacenamiento; no se guardaron datos parciales.')
    return e

def checked_process(s,pid,expected,step,user):
    pr=s['processes'].get(pid)
    if not pr or pr['revision']!=expected or pr['status']!='En gestión' or len(pr['done'])!=step:raise RuleError('Expediente cambió o actividad no habilitada.')
    if type(step) is not int or not 0<=step<len(STEPS):raise RuleError('Actividad inválida.')
    allow(user,pr['farm'],STEPS[step][2]);return pr

P_HEADERS=['DNI','NOMBRE','CARGO PLANILLA','CARGO BONO','LOTE','GALPON','PARTICIPACION %']
A_HEADERS=['DNI','NOMBRE','LOTE','FALTAS SUGERIDAS','FALTAS COMPUTABLES','SUSTENTO','CARGO BONO','PARTICIPACIÓN %']

def xlsx_template(kind,pr,s,period='',start='',end='',filled=False):
    # Generación en tiempo de ejecución; no se distribuye la planilla original.
    from openpyxl import Workbook
    from openpyxl.styles import Font, PatternFill, Alignment
    from openpyxl.worksheet.datavalidation import DataValidation
    from openpyxl.utils import get_column_letter
    w=Workbook();sh=w.active;sh.title=kind; meta=w.create_sheet('Control');ref=w.create_sheet('Referencias')
    version=(pr['participants']['master_revision'] if filled else master_latest(s,period)['revision']) if kind=='Participantes' else pr.get('participants',{}).get('revision',0)
    meta.append(['Expediente',pr['id']]);meta.append(['Revision',pr['revision']]);meta.append(['Tipo',kind]);meta.append(['Periodo maestro',period]);meta.append(['Version fuente',version]);meta.append(['Inicio',start]);meta.append(['Fin',end]);meta.append(['Formato','RT11'])
    sh.append(P_HEADERS if kind=='Participantes' else A_HEADERS)
    ref.append(['LOTE','GALPON','CARGO BONO'])
    pairs=[(s['lots'][l]['code'],g) for l in pr['lots'] for g in s['lots'][l]['galpones']]
    for i in range(max(len(pairs),len(BONUS_ROLES))):ref.append([*(pairs[i] if i<len(pairs) else ('','')),BONUS_ROLES[i] if i<len(BONUS_ROLES) else ''])
    if kind=='Participantes':
        if not filled:
            people=w.create_sheet('Personal disponible');people.append(['DNI','NOMBRE','CARGO PLANILLA','CARGO SUGERIDO'])
            for r in master_latest(s,period)['rows']:people.append([r['dni'],r['name'],r['role'],ROLE_SUGGEST.get(norm(r['role']),'')])
        if filled:
            for r in pr['participants']['rows']:sh.append([r['dni'],r['name'],r['payroll_role'],r['role'],s['lots'][r['lot']]['code'],r['galpon'],r['pct']])
        else:
            # Prefill lot/galpón only if unambiguous; do not assume participants or percentages.
            for _ in range(30):sh.append(['','','','',pairs[0][0] if len(pairs)==1 else '',pairs[0][1] if len(pairs)==1 else '',None])
        dv=DataValidation(type='decimal',operator='between',formula1=0,formula2=100);dv.allow_blank=True;dv.showErrorMessage=True;sh.add_data_validation(dv);dv.add('G2:G501')
        available_roles=[r for r in BONUS_ROLES if pr['type']=='Levante' or r not in ('GRADING','VACUNADORES')]
        for col,choices in [('D',available_roles),('F',sorted({g for _,g in pairs}))]:
            dv=DataValidation(type='list',formula1='"'+','.join(choices)+'"',allow_blank=True);dv.showErrorMessage=True;dv.error='Selecciona una opción de la lista.';sh.add_data_validation(dv);dv.add(f'{col}2:{col}501')
        from openpyxl.workbook.defined_name import DefinedName
        dn=DefinedName('LotesExpediente',attr_text=f"'Referencias'!$A$2:$A${len(pairs)+1}")
        if hasattr(w.defined_names,'add'):w.defined_names.add(dn)
        else:w.defined_names.append(dn)
        dv=DataValidation(type='list',formula1='LotesExpediente',allow_blank=True);dv.showErrorMessage=True;sh.add_data_validation(dv);dv.add('E2:E501')
        for row in sh.iter_rows(min_row=2,min_col=7,max_col=7):row[0].number_format='0.00##'
    else:
        names={(r['dni'],r['lot']):r['name'] for r in pr['participants']['rows']}
        details={}
        for r in pr['participants']['rows']:
            k=(r['dni'],r['lot']); d=details.setdefault(k,{'role':r['role'],'pct':0});d['pct']+=float(r['pct'])
        saved={(r['dni'],r['lot']):r for r in pr.get('attendance',{}).get('rows',[])} if filled else {}
        for (code,lot),name in sorted(names.items()):
            suggestion,_=suggested_absences(s,code,start,end);r=saved.get((code,lot),{});sh.append([code,name,s['lots'][lot]['code'],r.get('suggested',suggestion),r.get('faltas',suggestion),r.get('note',''),details[(code,lot)]['role'],details[(code,lot)]['pct']])
        dv=DataValidation(type='whole',operator='between',formula1=0,formula2=744);dv.showErrorMessage=True;sh.add_data_validation(dv);dv.add(f'E2:E{max(2,sh.max_row)}')
    for sheet in w:
        sheet.freeze_panes='B2'
        if sheet.title!='Control':sheet.auto_filter.ref=sheet.dimensions
        for c in sheet[1]:c.fill=PatternFill('solid',fgColor='094780');c.font=Font(color='FFFFFF',bold=True);c.alignment=Alignment(wrap_text=True)
        for j in range(1,sheet.max_column+1):sheet.column_dimensions[get_column_letter(j)].width= min(48,max(18,len(str(sheet.cell(1,j).value or ''))+4,36 if j==2 else 0))
        for row in sheet.iter_rows(min_row=2):
            for c in row:
                if isinstance(c.value,str):c.data_type='s' # prevent formula injection from imported names
                if c.column==1 or (sheet.title=='Participantes' and c.column==5) or (sheet.title=='Asistencia' and c.column==3):c.number_format='@'
                if c.row%2==0:c.fill=PatternFill('solid',fgColor='F1F6FA')
    buf=io.BytesIO();w.save(buf);return buf.getvalue()

def parse_template(blob,kind,pr,s,period='',start='',end=''):
    w=open_xlsx(blob)
    try:
        if kind not in w.sheetnames or 'Control' not in w.sheetnames:raise RuleError('Descarga el formato desde este expediente.')
        meta={r[0]:r[1] for r in w['Control'].iter_rows(max_col=2,values_only=True) if r[0] is not None}
        version=master_latest(s,period)['revision'] if kind=='Participantes' else pr.get('participants',{}).get('revision',0)
        if meta!={'Expediente':pr['id'],'Revision':pr['revision'],'Tipo':kind,'Periodo maestro':period or None,'Version fuente':version,'Inicio':start or None,'Fin':end or None,'Formato':'RT11'}:raise RuleError('Formato de otro expediente, periodo o revisión. Descarga nuevamente.')
        it=w[kind].iter_rows();head=[c.value for c in next(it,())]
        if not ispart and '% Participación' in head:head=[c.value for c in next(it,())];expected=P_HEADERS if kind=='Participantes' else A_HEADERS
        if head!=expected and not (kind=='Asistencia' and head==A_HEADERS[:6]):raise RuleError('Encabezados modificados.')
        lookup={s['lots'][k]['code']:k for k in pr['lots']};out=[];known=master_index(s,period) if kind=='Participantes' else {r['dni'] for r in pr['participants']['rows']}
        for i,cells in enumerate(it,2):
            if i>2501:raise RuleError('Formato demasiado extenso.')
            v=[c.value for c in cells]
            if not any(x is not None and x!='' for x in v):continue
            if kind=='Participantes' and not any(v[j] not in (None,'') for j in (0,1,2,3,6)):continue
            code=dni(v[0],getattr(cells[0],'number_format',''),known)
            if kind=='Participantes':out.append({'dni':code,'role':norm(v[3]),'lot':lookup.get(normalize_lot(v[4])),'galpon':norm(v[5]),'pct':v[6]*100 if isinstance(v[6],(float,int)) and '%' in getattr(cells[6],'number_format','') else v[6]})
            else:out.append({'dni':code,'lot':lookup.get(normalize_lot(v[2])),'faltas':v[4],'note':text(v[5])})
        return out
    finally:w.close()


# ---------- Generador de usuarios (consola local) ----------
import sys
from getpass import getpass


def operational_report(processes,lots,today=None):
    """Build an XLSX report from the already role-scoped selection. No payroll data."""
    from openpyxl import Workbook
    from openpyxl.styles import Font, PatternFill, Alignment
    from openpyxl.utils import get_column_letter
    today=today or date_today()
    w=Workbook(); summary=w.active;summary.title='Resumen'; detail=w.create_sheet('Expedientes'); steps=w.create_sheet('Actividades')
    summary.append(['Granja','Expedientes','En gestión','Vencidos','Pagos registrados','Actividades realizadas','Avance promedio %'])
    detail.append(['Expediente','Periodo','Granja','Tipo de bono','Lotes','Estado','Actividades realizadas','Avance %','Siguiente actividad','Responsable','Fecha prevista'])
    steps.append(['Expediente','Granja','Periodo','Actividad','Responsable previsto','Fecha prevista','Estado','Fecha realizada','Usuario que registró','Perfil real'])
    for farm in FARMS:
        local=[p for p in processes if p['farm']==farm]
        if not local:continue
        n=len(local);done=sum(len(p['done']) for p in local)
        summary.append([farm,n,sum(p['status']=='En gestión' for p in local),sum(p['status']=='En gestión' and today>due(p['period'],len(p['done'])) for p in local),sum(p['status']=='Pagado registrado' for p in local),done,round(done/(9*n)*100,2)])
    for p in processes:
        n=len(p['done']);active=p['status']=='En gestión' and n<9
        detail.append([p['id'],p['period'],p['farm'],p['type'],', '.join(lots[k]['code'] for k in p['lots']),display_status(p,today),n,round(n/9*100,2),STEPS[n][1] if active else '',ROLES[STEPS[n][2]] if active else '',due(p['period'],n).isoformat() if active else ''])
        for i,(_,name,role,_) in enumerate(STEPS):
            status='Realizado' if i<n else 'Cerrado' if not active else 'Pendiente' if i>n else 'Observado' if p['observation'] else 'Vencido' if today>due(p['period'],i) else 'Por realizar'
            steps.append([p['id'],p['farm'],p['period'],name,ROLES[role],due(p['period'],i).isoformat(),status,p['done'][i]['at'] if i<n else '',p['done'][i]['actor'] if i<n else '',ROLES.get(p['done'][i].get('role'),'') if i<n else ''])
    for sh in w:
        sh.freeze_panes='A2';sh.auto_filter.ref=sh.dimensions
        for row in sh:
            for c in row:
                if isinstance(c.value,str):c.data_type='s'
                if c.row==1:c.fill=PatternFill('solid',fgColor='094780');c.font=Font(color='FFFFFF',bold=True);c.alignment=Alignment(vertical='center',wrap_text=True)
                elif c.row%2==0:c.fill=PatternFill('solid',fgColor='F0F5FA')
        sh.row_dimensions[1].height=30
        for col in sh.columns:
            sh.column_dimensions[get_column_letter(col[0].column)].width=min(48,max(15,max(len(str(c.value or '')) for c in col)+3))
    out=io.BytesIO();w.save(out);w.close();return out.getvalue()

def crear_usuario_cli():
    login=input('Usuario (ej. usuario@donpollo.pe): ').strip().lower()
    if not re.fullmatch(r'[a-z0-9._@-]{1,100}',login):raise SystemExit('Usuario inválido.')
    name=input('Nombre completo: ').strip()
    if not name or len(name)>150:raise SystemExit('Nombre inválido.')
    roles=list(ROLES)
    for i,r in enumerate(roles,1):print(f'{i}. {ROLES[r]}')
    idx=int(input('Perfil (número): '));
    if not 1<=idx<=len(roles):raise SystemExit('Perfil inválido.')
    role=roles[idx-1];farms=['Todas',*FARMS]
    if role=='admin':farm='Todas'
    else:
        for i,f in enumerate(farms,1):print(f'{i}. {f}')
        n=int(input('Ámbito (número): '));
        if not 1<=n<=len(farms):raise SystemExit('Ámbito inválido.')
        farm=farms[n-1]
    p=getpass('Contraseña nueva (mín. 12 caracteres): ')
    if len(p)<12 or p!=getpass('Repetir contraseña: '):raise SystemExit('Contraseña corta o no coincide.')
    print('\nCopia SOLO este bloque a Streamlit Secrets:\n')
    print(f'[reprotrack_auth.users.{json.dumps(login)}]')
    for k,v in [('name',name),('role',role),('farm',farm),('password_hash',hash_password(p))]:print(f'{k} = {json.dumps(v,ensure_ascii=False)}')
    print('active = true')


# ---------- V1.3: modelo por lote y conciliación con el Excel operativo ----------
# Se conserva RT12 exclusivamente para reconstruir registros antiguos.
from decimal import ROUND_HALF_UP
import base64, zlib

RT13='RT13-EXCEL-OPERATIVO-1'

def dec13(value,label='Dato'):
    if isinstance(value,bool) or value is None or str(value).strip()=='':raise RuleError(label+': falta un valor numérico.')
    try:d=Decimal(str(value))
    except (InvalidOperation,ValueError):raise RuleError(label+': dato no numérico.')
    if not d.is_finite():raise RuleError(label+': valor no finito.')
    return d

def nonneg13(v,label):
    d=dec13(v,label)
    if d<0:raise RuleError(label+': valor negativo.')
    return d

def ratio13(a,b,label):
    a=nonneg13(a,label);b=nonneg13(b,label)
    if b==0:raise RuleError(label+': denominador cero.')
    return a/b

def lookup13(v,table):
    matches=[Decimal(str(y)) for x,y in table if v>=Decimal(str(x))]
    return matches[-1] if matches else Decimal(0)

def cents13(v):return float(Decimal(str(v)).quantize(Decimal('.01'),rounding=ROUND_HALF_UP))

UNIF13=[('0',0),('81',60),('83.0001',80),('85.0001',100)]
WEIGHT13=[('-.030001',0),('-.03',60),('-.0250001',80),('-.020001',100),('0',100),('.0200001',80),('.0250001',60),('.0300000001',0)]
HEALTH13=[('0',160),('.20001',136),('.40001',112),('.60001',104),('.80001',0)]

def levante13(x,params):
    # Filas 9, 17, 20, 28, 31:35, 37 y 42. Tramos exactos del VLOOKUP aproximado.
    age=nonneg13(x['13'],'Edad hembra');uh=nonneg13(x['14'],'Uniformidad hembra');um=nonneg13(x['23'],'Uniformidad macho')
    if uh>100 or um>100:raise RuleError('Uniformidad fuera de 0 a 100.')
    deliver=ratio13(x['15'],x['16'],'Aves hembras entregadas / población inicial')
    dh=ratio13(x['18'],x['19'],'Peso hembra')-1;dm=ratio13(x['26'],x['27'],'Peso macho')-1
    gate=age>=21 and uh>=dec13(params['K3']) and um>=dec13(params['L3'])
    parts=[lookup13(uh,UNIF13)*3,lookup13(deliver,[('0',0),('.96',180)]),lookup13(dh,WEIGHT13)*Decimal('1.2'),lookup13(um,UNIF13)*2,lookup13(dm,WEIGHT13)*2] if gate else [Decimal(0)]*5
    total=sum(parts);paid=nonneg13(x['39'],'Bono recibido');balance=total-paid
    return {'9':int(gate),'17':float(deliver),'20':float(dh),'28':float(dm),**{str(i):float(v) for i,v in zip(range(31,36),parts)},'37':float(total),'42':float(balance),'base':float(balance)}

def prod13(x,p,stage):
    # Replica la hoja operativa, NO la descripción de criterios de 60 semanas.
    gen=x['21'];
    if gen not in ('ROSS','COBB'):raise RuleError('Genética no reconocida.')
    s1=nonneg13(p['K5' if gen=='COBB' else 'L5'],'STD primera etapa')
    a1=nonneg13(x['24'],'Edad primera etapa');pop1=nonneg13(x['27'],'Población inicial 1');std1=s1*pop1
    r1=ratio13(x['26'],std1,'Cumplimiento primera etapa');hb1=nonneg13(x['31'],'Huevos bomba primera etapa')
    if hb1>100:raise RuleError('Huevos bomba fuera de rango.')
    g1=r1>=dec13(p['N5']) and a1>=41
    max1=nonneg13(p['M5'],'Máximo productividad 1');a44=min(r1*max1,max1) if g1 else Decimal(0);a45=lookup13(hb1,HEALTH13) if g1 else Decimal(0)
    a46=Decimal(0) if norm(x['56'])=='NO APLICA' else a44+a45
    out={'16':'APLICA BONO' if g1 else 'NO APLICA','28':float(ratio13(x['26'],pop1,'Huevos/AA 1')),'29':float(std1),'30':float(r1),'44':float(a44),'45':float(a45),'46':float(a46),'base':float(a46)}
    if stage==1:return out
    s2=nonneg13(p['K6' if gen=='COBB' else 'L6'],'STD segunda etapa');a2=nonneg13(x['33'],'Edad segunda etapa');pop2=nonneg13(x['36'],'Población inicial 2');std2=s2*pop2
    r2=ratio13(x['35'],std2,'Cumplimiento segunda etapa');hb2=nonneg13(x['40'],'Huevos bomba segunda etapa')
    if hb2>100:raise RuleError('Huevos bomba fuera de rango.')
    g2=r2>=dec13(p['N6']) and (norm(x['20'])=='CERRADO' or a2<=60)
    max2=nonneg13(p['M6'],'Máximo productividad 2')
    # Fila 47 referencia la elegibilidad de primera etapa (fila 16), incluso si la segunda no aplica.
    a47=min(r2*max2,max2) if g1 and r2>=dec13(p['N6']) else Decimal(0)
    a48=lookup13(hb2,HEALTH13) if g2 else Decimal(0)
    a49=Decimal(0) if norm(x['58'])=='NO APLICA' else a47+a48
    prev=nonneg13(x['51'],'Base de primera etapa registrada (fila 51)');bal=a46+a49-prev
    out.update({'18':'APLICA BONO' if g2 else 'NO APLICA','37':float(ratio13(x['35'],pop2,'Huevos/AA 2')),'38':float(std2),'39':float(r2),'47':float(a47),'48':float(a48),'49':float(a49),'53':float(bal),'54':float(prev+bal),'base':float(bal),'conflict':bool(g1!=g2 and r2>=dec13(p['N6']))})
    return out

LEV_ROWS=(5,6,8,9,10,11,12,13,14,15,16,17,18,19,20,22,23,24,25,26,27,28,31,32,33,34,35,37,39,42,44)
PROD_ROWS=(10,11,12,13,15,16,18,20,21,24,25,26,27,28,29,30,31,33,34,35,36,37,38,39,40,41,44,45,46,47,48,49,51,53,54,56,58)
PROD_PARAMS=('J5','K5','L5','M5','N5','J6','K6','L6','M6','N6')

# Diccionario de campos de las hojas operativas (H de Levante, I de Producción).
LEV_FIELDS144={5:'Inicio de levante',6:'Fin de levante',8:'Código de lote',9:'Elegibilidad (0/1)',10:'Validación',11:'Fecha fin levante',12:'Genética',13:'Hembras · edad al entregar a producción',14:'Hembras · uniformidad',15:'Hembras · aves entregadas a producción',16:'Hembras · población inicial',17:'Hembras · % cumplimiento aves entregadas',18:'Hembras · peso real',19:'Hembras · peso STD',20:'Hembras · % desviación peso',22:'Machos · edad al entregar a producción',23:'Machos · uniformidad',24:'Machos · aves entregadas a producción',25:'Machos · población inicial',26:'Machos · peso real',27:'Machos · peso STD',28:'Machos · % desviación peso',31:'S/ uniformidad hembras',32:'S/ cumplimiento aves entregadas',33:'S/ cumplimiento peso hembras',34:'S/ uniformidad machos',35:'S/ cumplimiento peso machos',37:'Total productividad levante',39:'Bonos recibidos',42:'Bono a pagar',44:'Estado de pago'}
PROD_FIELDS144={10:'Inicio producción',11:'Inicio evaluación',12:'Fin / corte evaluación',13:'Cierre',15:'Código de lote',16:'Pago primer bono · aplica',18:'Pago segundo bono · aplica',20:'Estado lote',21:'Genética',24:'Primera etapa · edad evaluada',25:'Primera etapa · validación',26:'Primera etapa · huevos producidos',27:'Primera etapa · población inicial',28:'Primera etapa · huevos producidos / AA',29:'Primera etapa · huevos según STD',30:'Primera etapa · % cumplimiento Hprod / STD',31:'Primera etapa · % huevos bomba',33:'Segunda etapa · edad evaluada',34:'Segunda etapa · validación',35:'Segunda etapa · huevos producidos',36:'Segunda etapa · población inicial',37:'Segunda etapa · huevos producidos / AA',38:'Segunda etapa · huevos según STD',39:'Segunda etapa · % cumplimiento Hprod / STD',40:'Segunda etapa · % huevos bomba',41:'Edad cierre (semana)',44:'Primera etapa · S/ productividad',45:'Primera etapa · S/ sanidad',46:'Total primer bono',47:'Segunda etapa · S/ productividad',48:'Segunda etapa · S/ sanidad',49:'Total segundo bono',51:'Bonos pagados',53:'Total bono producción (saldo)',54:'Total acumulado (fila 54)',56:'Estado de pago primer bono',58:'Estado de pago segundo bono'}
PARAM_FIELDS144={'K3':'Uniformidad mínima hembras','L3':'Uniformidad mínima machos','J5':'Edad objetivo primera etapa','K5':'STD COBB primera etapa','L5':'STD ROSS primera etapa','M5':'Máximo productividad primera etapa','N5':'Cumplimiento mínimo primera etapa','J6':'Edad objetivo segunda etapa','K6':'STD COBB segunda etapa','L6':'STD ROSS segunda etapa','M6':'Máximo productividad segunda etapa','N6':'Cumplimiento mínimo segunda etapa'}

def fields144(typ):return LEV_FIELDS144 if typ==TYPES[0] else PROD_FIELDS144

def field_rows144(typ,record,calc=None):
    calc=calc or {};labels=fields144(typ);formulas=record.get('formulas',{});values=record['values'];column=record.get('column','')
    return [{'Campo':label,'Celda':column+str(r),'Valor Excel':values.get(str(r)),'Recalculado':calc.get(str(r)),'Fórmula original (texto)':formulas.get(str(r),'')} for r,label in labels.items()]

def scalar13(v):
    if isinstance(v,(dt.datetime,dt.date,dt.time)):return v.isoformat()
    if v is None:return None
    if isinstance(v,(str,int,float,bool)):return v
    return str(v)

def source13(blob,typ,codes):
    # Leer exclusivamente las hojas/celdas necesarias, sin ejecutar enlaces ni macros.
    from openpyxl import load_workbook
    from openpyxl.utils import get_column_letter
    if len(blob)>30_000_000:raise RuleError('Archivo supera 30 MB.')
    try:
        with zipfile.ZipFile(io.BytesIO(blob)) as z:
            if sum(i.file_size for i in z.infolist())>250_000_000 or any('vbaproject' in i.filename.lower() for i in z.infolist()):raise RuleError('Libro demasiado grande o con macros.')
        w=load_workbook(io.BytesIO(blob),read_only=True,data_only=True,keep_links=False)
    except RuleError:raise
    except Exception as ex:raise RuleError('No se pudo leer el libro original.') from ex
    try:
        lev=typ==TYPES[0]; sheet='1_CALCULO DE BONOS_LEVANTE' if lev else '1_CALCULO DE BONOS_PROD.'
        if sheet not in w.sheetnames:raise RuleError('El libro no contiene '+sheet)
        sh=w[sheet]; rs=LEV_ROWS if lev else PROD_ROWS; maxrow=max(rs);limit=min(sh.max_column or 500,500)
        grid=list(sh.iter_rows(min_row=1,max_row=maxrow,max_col=limit,values_only=True))
        from openpyxl.utils.cell import coordinate_from_string,column_index_from_string
        def get(a):
            col,row=coordinate_from_string(a);return scalar13(grid[row-1][column_index_from_string(col)-1])
        params={a:get(a) for a in (('K3','L3') if lev else PROD_PARAMS)}
        if lev and tuple(dec13(params[a]) for a in ('K3','L3'))!=(Decimal(81),Decimal(81)):raise RuleError('Umbrales de levante distintos del perfil conciliado.')
        if not lev:
            expected=[41,85.9,85.9,840,1,55,146.4,149.8,840,1]
            if any(abs(dec13(params[a])-Decimal(str(b)))>Decimal('.00000001') for a,b in zip(PROD_PARAMS,expected)):raise RuleError('Parámetros distintos del perfil operativo revisado. Requiere una nueva versión de reglas.')
        # Verificar tablas de criterios y factores, no solo las edades y estándares.
        crit=w['CRITERIOS DE PAGO HEMBRA Y MACH']; cg=list(crit.iter_rows(min_row=1,max_row=90,max_col=15,values_only=True))
        def cv(r,c):return dec13(cg[r-1][c-1])
        def eq(v,e):return abs(dec13(v)-Decimal(str(e)))<=Decimal('0.00000001')
        tables=[(23,9,10,[(x,Decimal(str(y))*3) for x,y in UNIF13]),(23,12,13,[(x,Decimal(str(y))*2) for x,y in UNIF13]),(28,9,10,[(0,0),(.96,180)]),(31,12,13,[(x,Decimal(str(y))*Decimal('1.2')) for x,y in WEIGHT13]),(31,14,15,[(x,Decimal(str(y))*2) for x,y in WEIGHT13]),(70,3,4,HEALTH13),(86,3,4,HEALTH13)]
        for rr,cc,dd,table in tables:
            for j,(x,y) in enumerate(table):
                if not eq(cv(rr+j,cc),x) or not eq(cv(rr+j,dd),y):raise RuleError('Tabla de criterios modificada. Requiere versionar reglas antes de conciliar.')
        ds=list(w['2_Datos'].iter_rows(min_row=1,max_row=14,max_col=41,values_only=True))
        for j in range(7):
            if not eq(ds[3+j][39],j) or not eq(ds[3+j][40],absence_factor(j)):raise RuleError('Tabla de faltas distinta del perfil conciliado.')
        for rr in range(4,15):
            role=norm(ds[rr-1][16]);
            for family,gen,col in [('Producción','ROSS',17),('Producción','COBB',18),('Levante','ROSS',21),('Levante','COBB',22)]:
                known=BONUS_FACTORS[family][gen].get(role)
                if known is not None and not eq(ds[rr-1][col],known):raise RuleError('Factor de cargo distinto del perfil conciliado: '+role)
        result={str(c):[] for c in codes}; code_row=8 if lev else 15
        for i,v in enumerate(grid[code_row-1]):
            if v is None:continue
            try:code=normalize_lot(v if not isinstance(v,float) or not v.is_integer() else int(v))
            except RuleError:continue
            if code not in result:continue
            x={str(r):scalar13(grid[r-1][i]) for r in rs};col=get_column_letter(i+1)
            result[code].append({'column':col,'values':x})
        # Source formula strings are audit metadata only, never evaluated or written as formulas.
        selected_cols={c['column']:c for candidates in result.values() for c in candidates}
        if selected_cols:
            fw=load_workbook(io.BytesIO(blob),read_only=True,data_only=False,keep_links=False)
            try:
                fgrid=list(fw[sheet].iter_rows(min_row=1,max_row=maxrow,max_col=limit))
                for column,candidate in selected_cols.items():
                    index=column_index_from_string(column)-1
                    candidate['formulas']={str(r):str(fgrid[r-1][index].value) for r in rs if fgrid[r-1][index].data_type=='f' and isinstance(fgrid[r-1][index].value,str)}
            finally:fw.close()
        pay=w['4_Pago Levante' if lev else '4_Pago Produccion'];pg=list(pay.iter_rows(min_row=1,max_row=9,max_col=min(pay.max_column or 1500,2500),values_only=True));paycols={c:[] for c in result}
        for i,v in enumerate(pg[3]):
            if v is None:continue
            try:code=normalize_lot(v if not isinstance(v,float) or not v.is_integer() else int(v))
            except RuleError:continue
            if code not in paycols or norm(pg[4][i]) not in ('ROSS','COBB'):continue
            paycols[code].append({'column':get_column_letter(i+1),'genetic':norm(pg[4][i]),'base':scalar13(pg[5][i]),'first':scalar13(pg[6][i]),'second':scalar13(pg[7][i]) if not lev else None,'total_excel':scalar13(pg[7 if lev else 8][i])})
        return {'params':params,'candidates':result,'payments':paycols,'digest':hashlib.sha256(blob).hexdigest(),'sheet':sheet}
    finally:w.close()

RT17='BR-MOTOR-PRODUCTIVO-1'
def params17(typ):
    return {'K3':81,'L3':81} if typ==TYPES[0] else dict(zip(PROD_PARAMS,[41,85.9,85.9,840,1,55,146.4,149.8,840,1]))

def input_fields17(typ):
    # Only source variables, never the amounts / ratios that BonoRepro calculates.
    if typ==TYPES[0]:return (8,12,13,14,15,16,18,19,23,26,27,39,44)
    if typ==TYPES[1]:return (15,21,24,26,27,31,56)
    return (15,21,24,26,27,31,56,20,33,35,36,40,51,58)

def label17(typ,r):
    labels={24:'Primera etapa · edad en semanas (corte de 41)',31:'Primera etapa · huevos bomba (%) — ej. 0.20',33:'Segunda etapa · edad en semanas (máx. 60)',35:'Segunda etapa · huevos acumulados al corte operativo de 55 semanas',40:'Segunda etapa · huevos bomba (%) — ej. 0.20',51:'Base primera etapa ya pagada (S/ por lote, no total de personas)',39:'Bonos previos recibidos (S/ base levante)',56:'Estado del primer bono',58:'Estado del segundo bono',44:'Estado del bono'}
    if typ==TYPES[0]:return labels[39] if r==39 else labels[44] if r==44 else LEV_FIELDS144[r]
    return labels.get(r,PROD_FIELDS144[r])

def native17(typ,x,p):
    if p!=params17(typ):raise RuleError('Perfil de criterios no reconocido. No se permiten cambios automáticos.')
    for r in input_fields17(typ):
        if x.get(str(r)) is None or str(x[str(r)]).strip()=='':raise RuleError('Completa '+label17(typ,r)+'. Si corresponde cero, ingresa 0.')
    x=dict(x)
    if typ==TYPES[0]:
        return levante13(x,p)
    # Las fórmulas fuente limitan la edad de evaluación a 41 y 60 semanas.
    x['24']=min(nonneg13(x['24'],'Edad primera etapa'),Decimal(str(p['J5'])))
    if typ==TYPES[2]:
        x['33']=min(nonneg13(x['33'],'Edad segunda etapa'),Decimal(60))
        if norm(x['20']) not in ('CERRADO','ABIERTO','ACTIVO','ACTIVOS','EN PRODUCCION'):raise RuleError('Estado de lote: indica CERRADO o ACTIVO.')
        if norm(x['56']) in ('NO APLICA','NO APLICA PAGO') and nonneg13(x['51'],'Base pagada')!=0:raise RuleError('Primera etapa no aplicable: la base pagada debe ser 0.')
        if norm(x['56'])=='NO APLICA PAGO':x['56']='NO APLICA'
    return prod13(x,p,1 if typ==TYPES[1] else 2)

def prior_inputs17(pr,state,lot):
    """Only reuse a completed first stage from the same lot; never assume past payments."""
    if pr['type']!=TYPES[2]:return {}
    candidates=[old for old in state.get('processes',{}).values() if old.get('type')==TYPES[1] and old.get('status')=='Pagado registrado' and lot in old.get('lots',[]) and old.get('calc13')]
    if len(candidates)!=1:return {}
    old=candidates[0]
    records=[r for r in old['calc13']['records'] if r['lot']==lot]
    if len(records)!=1:return {}
    r=records[0];x=r['values']
    # Base by lot, not net aggregate across the employees. It remains editable
    # because the actual payroll payment is confirmed outside the application.
    try:
        c=prod13(x,r['params'],1)
        if c['base']<0:return {}
    except (RuleError,KeyError,TypeError,ValueError):return {}
    return {**{str(k):x.get(str(k)) for k in (24,26,27,31)},'51':c['base'],'56':'PAGADO'}

def productive_template17(pr,state):
    from openpyxl import Workbook
    from openpyxl.styles import Font,PatternFill,Alignment
    from openpyxl.utils import get_column_letter
    from openpyxl.worksheet.datavalidation import DataValidation
    w=Workbook();sh=w.active;sh.title='Herramienta productiva';meta=w.create_sheet('Control');guide=w.create_sheet('Instrucciones')
    typ=pr['type'];lev=typ==TYPES[0];codes=[state['lots'][l]['code'] for l in pr['lots']]
    for k,v in [('Formato',RT17),('Expediente',pr['id']),('Revision',pr['revision']),('Tipo',typ),*params17(typ).items()]:meta.append([k,v])
    sh.append(['Indicador a completar','Ref. HC',*codes])
    for r in input_fields17(typ):
        vals=[]
        for l in pr['lots']:
            lot=state['lots'][l]
            vals.append(lot['code'] if r==(8 if lev else 15) else lot['genetic'] if r==(12 if lev else 21) and lot['genetic'] in ('ROSS','COBB') else prior_inputs17(pr,state,l).get(str(r)))
        sh.append([label17(typ,r),str(r),*vals])
        choices='ROSS,COBB' if r==(12 if lev else 21) else 'CERRADO,ACTIVO' if not lev and r==20 else 'PENDIENTE,PAGADO,NO APLICA' if r in ((44,) if lev else (56,58)) else None
        if choices:
            dv=DataValidation(type='list',formula1='"'+choices+'"',allow_blank=False);dv.showErrorMessage=True;sh.add_data_validation(dv);dv.add(f'C{sh.max_row}:{get_column_letter(sh.max_column)}{sh.max_row}')
    for line in ['Completa únicamente las celdas de entrada. BonoRepro calcula los ratios, criterios, montos y distribución.','Las celdas vacías son datos pendientes, no ceros. Escribe 0 si realmente corresponde.','Uniformidad y huevos bomba en escala original HC: 85 significa 85%; 0.20 significa 0.20%. No uses formato porcentual.','Estados de pago: PENDIENTE para el bono actual. En segunda etapa confirma PAGADO o NO APLICA para el primer bono e ingresa la base previa real.','Producción: estándar operativo de 41/55 semanas; la fórmula de elegibilidad usa tope de edad de 60. No cambiar criterios sin aprobación.','Participantes, cargos, porcentajes y faltas se recuperan del expediente. No se vuelven a cargar en esta plantilla.','Segunda etapa: si existe un primer bono guardado como pagado para el mismo lote, sus indicadores y base se precargan como referencia editable. Confirma con el pago real.']:
        guide.append([line])
    sh.freeze_panes='C2';sh.column_dimensions['A'].width=76;sh.column_dimensions['B'].width=13;guide.column_dimensions['A'].width=115
    for c in range(3,sh.max_column+1):sh.column_dimensions[get_column_letter(c)].width=20
    for c in sh[1]:c.fill=PatternFill('solid',fgColor='094780');c.font=Font(color='FFFFFF',bold=True)
    for row in sh.iter_rows(min_row=2,min_col=3):
        for c in row:c.fill=PatternFill('solid',fgColor='FFF1E3' if c.value is None else 'EAF2F8')
    b=io.BytesIO();w.save(b);w.close();return b.getvalue()

def read_productive17(blob,pr,state):
    from openpyxl import load_workbook
    from openpyxl.utils import get_column_letter
    if len(blob)>30_000_000:raise RuleError('Archivo supera 30 MB.')
    with zipfile.ZipFile(io.BytesIO(blob)) as z:
        if sum(i.file_size for i in z.infolist())>250_000_000 or any('vbaproject' in i.filename.lower() for i in z.infolist()):raise RuleError('Libro demasiado grande o con macros.')
    w=load_workbook(io.BytesIO(blob),read_only=True,data_only=False,keep_links=False)
    try:
        if 'Herramienta productiva' not in w.sheetnames:return None
        meta=dict(w['Control'].iter_rows(min_col=1,max_col=2,values_only=True))
        if meta.get('Formato')=='BR-PROD-1':return read_productive_template(blob,pr,state)
        typ=pr['type'];params=params17(typ)
        if (meta.get('Formato'),meta.get('Expediente'),meta.get('Revision'),meta.get('Tipo'))!=(RT17,pr['id'],pr['revision'],typ):raise RuleError('Plantilla de otro expediente, etapa o revisión. Descarga nuevamente.')
        if any(dec13(meta.get(k))!=Decimal(str(v)) for k,v in params.items()):raise RuleError('Parámetros modificados.')
        sh=w['Herramienta productiva'];codes=[state['lots'][l]['code'] for l in pr['lots']]
        keys=[str(r) for r in input_fields17(typ)]
        rows=list(sh.iter_rows(max_row=len(keys)+1,max_col=len(codes)+2))
        if [c.value for c in rows[0][2:]]!=codes or [str(r[1].value) for r in rows[1:]]!=keys:raise RuleError('Lotes o estructura modificados.')
        candidates={}
        for j,code in enumerate(codes,2):
            x={}
            for key,row in zip(keys,rows[1:]):
                c=row[j]
                if c.data_type in ('f','e'):raise RuleError('Lote '+code+': ingresa valores, no fórmulas, en '+label17(typ,int(key)))
                if int(key) in ((14,23) if typ==TYPES[0] else (31,40)) and '%' in getattr(c,'number_format',''):raise RuleError('Lote '+code+': usa número en escala 0 a 100, sin formato porcentual.')
                x[key]=scalar13(c.value)
            candidates[code]=[{'column':get_column_letter(j+1),'values':x,'formulas':{}}]
        return {'params':params,'candidates':candidates,'payments':{},'digest':hashlib.sha256(blob).hexdigest(),'sheet':'Herramienta productiva BonoRepro'}
    finally:w.close()

# ---------- V1.8 · Levante: matriz HC y origen de cada indicador ----------
RT18='BR-LEVANTE-MATRIZ-1'
LEV18_INPUT=(5,6,11,12,13,14,15,16,18,19,22,23,24,25,26,27,39,44)
LEV18_REQUIRED=(12,13,14,15,16,18,19,22,23,24,25,26,27,39,44)
LEV18_CALC=(9,10,17,20,28,31,32,33,34,35,37,42)
LEV18_PIVOT={12:2,13:3,14:34,15:24,16:4,18:28,22:3,23:35,24:26,25:5,26:30}
LEV18_ROWS=[
 (5,'General','Inicio'),(6,'General','Fin'),(9,'General','Elegibilidad'),(10,'General','Validación'),
 (11,'General','Fecha fin Levante'),(12,'General','Genética'),
 (13,'Hembras','Edad ave al entregar a Prod.'),(14,'Hembras','UNIFORMIDAD HEMBRAS (%)'),
 (15,'Hembras','Nro aves entregadas a Prod.'),(16,'Hembras','Población inicial'),
 (17,'Hembras','% CUMP. AVES ENTREGADAS'),(18,'Hembras','Peso ave al entregar a Prod. (kg)'),
 (19,'Hembras','Peso ave STD (kg)'),(20,'Hembras','% CUMP. PESO'),
 (22,'Machos','Edad ave al entregar a Prod.'),(23,'Machos','UNIFORMIDAD MACHOS (%)'),
 (24,'Machos','Nro aves entregadas a Prod.'),(25,'Machos','Población inicial'),
 (26,'Machos','Peso ave al entregar a Prod. (kg)'),(27,'Machos','Peso ave STD (kg)'),
 (28,'Machos','% CUMP. PESO'),
 (31,'Criterios · Hembras','S/ por uniformidad hembras'),(32,'Criterios · Hembras','S/ por aves entregadas'),
 (33,'Criterios · Hembras','S/ por cumplimiento del peso'),(34,'Criterios · Machos','S/ por uniformidad machos'),
 (35,'Criterios · Machos','S/ por cumplimiento del peso'),(37,'Resultado','TOTAL PRODUCTIVIDAD LEVANTE'),
 (39,'Resultado','BONOS RECIBIDOS (S/)'),(42,'Resultado','BONO A PAGAR (S/)'),(44,'Resultado','ESTADO DE PAGO')]
LEV18_LABEL={r:group+' · '+label for r,group,label in LEV18_ROWS}
LEV18_MONEY=(31,32,33,34,35,37,39,42)
LEV18_PCT=(17,20,28)
LEV18_TABLES=(
 ('Uniformidad hembras',23,9,10,[(x,float(Decimal(str(y))*3)) for x,y in UNIF13]),
 ('Uniformidad machos',23,12,13,[(x,float(Decimal(str(y))*2)) for x,y in UNIF13]),
 ('Aves entregadas',28,9,10,[(0,0),(.96,180)]),
 ('Peso hembras',31,12,13,[(x,float(Decimal(str(y))*Decimal('1.2'))) for x,y in WEIGHT13]),
 ('Peso machos',31,14,15,[(x,float(Decimal(str(y))*2)) for x,y in WEIGHT13]))
def blank18(v):return v is None or (isinstance(v,str) and not v.strip())
def date18(v):
    if blank18(v):return None
    if isinstance(v,(dt.datetime,dt.date)):return v.isoformat()[:10]
    try:return dt.date.fromisoformat(str(v)[:10]).isoformat()
    except ValueError:
        try:return dt.datetime.strptime(str(v),'%d/%m/%Y').date().isoformat()
        except ValueError:raise RuleError('Fecha inválida. Usa AAAA-MM-DD o DD/MM/AAAA.')
def num18(v,label):
    if blank18(v):return None
    if isinstance(v,str):
        v=v.strip()
        if ',' in v and '.' not in v:v=v.replace(',','.')
    return float(dec13(v,label))
def code18(v):
    if isinstance(v,float) and v.is_integer():v=int(v)
    try:return normalize_lot(v)
    except RuleError:return None
def display_input18(r,v):
    if blank18(v):return ''
    if r in (13,15,16,22,24,25):
        try:
            d=dec13(v)
            if abs(d-d.to_integral_value())<=Decimal('.000001'):return str(int(d))
        except RuleError:pass
    if r in (14,18,19,23,26,27,39):
        try:return format(dec13(v),'.10f').rstrip('0').rstrip('.') or '0'
        except RuleError:pass
    return str(v)

def normalize_input18(r,v):
    if blank18(v):return None
    if r in (5,6,11):return date18(v)
    if r in (12,44):return norm(v)
    return num18(v,LEV18_LABEL[r])
def default_record18(s,pr,l):
    lot=s['lots'][l];g=lot['genetic']
    return {'lot':l,'model':RT18,'column':'','values':{'8':lot['code'],'12':g if g in ('ROSS','COBB') else None,'19':2.53,'27':2.955},'params':params17(TYPES[0]),'source':'Ingreso manual','digest':'','source_cells':{'19':'Estándar operativo HC','27':'Estándar operativo HC'},'payment':None}
def levante18(x,p):
    if p!=params17(TYPES[0]):raise RuleError('Criterios de Levante no reconocidos.')
    missing=[LEV18_LABEL[r] for r in LEV18_REQUIRED if blank18(x.get(str(r)))]
    if missing:raise RuleError('Completa: '+', '.join(missing))
    if norm(x['12']) not in ('ROSS','COBB'):raise RuleError('Genética inválida. Usa ROSS o COBB.')
    for r in (13,15,16,22,24,25):
        val=nonneg13(x[str(r)],LEV18_LABEL[r])
        # Pivot devuelve cantidades con ruido de punto flotante; no se altera la cifra fuente.
        if abs(val-val.to_integral_value())>Decimal('.000001'):raise RuleError(LEV18_LABEL[r]+': debe ser un entero.')
    for r in (13,18,19,22,26,27):
        if nonneg13(x[str(r)],LEV18_LABEL[r])<=0:raise RuleError(LEV18_LABEL[r]+': debe ser mayor que cero.')
    if nonneg13(x['25'],'Población inicial machos')<=0:raise RuleError('Población inicial machos: debe ser mayor que cero.')
    if norm(x['44']) not in ('PENDIENTE','PAGADO','NO APLICA','NO APLICA PAGO','NO EVALUADO'):raise RuleError('Estado de pago no reconocido.')
    c=levante13(x,p)
    reasons=[]
    if dec13(x['13'])<21:reasons.append('Edad hembra menor de 21 semanas')
    if dec13(x['14'])<dec13(p['K3']):reasons.append('Uniformidad hembra menor de 81%')
    if dec13(x['23'])<dec13(p['L3']):reasons.append('Uniformidad macho menor de 81%')
    c['10']='Cumple los criterios de edad y uniformidad' if c['9'] else 'No aplica: '+ '; '.join(reasons)
    return c

def preview_levante18(x,p):
    pending_paid=blank18(x.get('39'));pending_status=blank18(x.get('44'))
    prepared=dict(x)
    if pending_paid:prepared['39']=0
    if pending_status:prepared['44']='PENDIENTE'
    c=levante18(prepared,p)
    if pending_paid or pending_status:c.pop('42',None);c.pop('base',None)
    return c

def verify_criteria18(w):
    # Validar únicamente Levante, sin condicionar la carga a las tablas de Producción.
    has='CRITERIOS DE PAGO HEMBRA Y MACH' in w.sheetnames
    if has:
        sh=w['CRITERIOS DE PAGO HEMBRA Y MACH'];g=list(sh.iter_rows(max_row=38,max_col=15,values_only=True))
        def value(r,c):return g[r-1][c-1]
        for label,rr,cc,dd,table in LEV18_TABLES:
            for j,(x,y) in enumerate(table):
                if dec13(value(rr+j,cc))!=dec13(x) or dec13(value(rr+j,dd))!=dec13(y):raise RuleError('Criterio modificado: '+label+'. No se aplican cambios económicos sin aprobación.')
        for r,c,expected in ((4,4,1000),(4,5,81),(4,6,81),(10,5,300),(10,7,200),(11,5,180),(12,5,120),(12,7,200)):
            if dec13(value(r,c))!=dec13(expected):raise RuleError('Resumen de criterios Levante distinto del perfil aprobado.')
        for i in range(7):
            if dec13(value(6+i,9))!=i or dec13(value(6+i,10))!=dec13(absence_factor(i)):raise RuleError('Descuento por faltas distinto del perfil Levante.')
    if '2_Datos' in w.sheetnames:
        g=list(w['2_Datos'].iter_rows(max_row=14,max_col=41,values_only=True))
        seen=set()
        for row in g[3:14]:
            role=norm(row[16])
            if role not in BONUS_FACTORS['Levante']['ROSS']:continue
            if role in seen:raise RuleError('Cargo duplicado en 2_Datos: '+role)
            seen.add(role)
            for gen,j in [('ROSS',21),('COBB',22)]:
                if dec13(row[j])!=dec13(BONUS_FACTORS['Levante'][gen][role]):raise RuleError('Factor Levante modificado: '+role+' '+gen)
        if seen!=set(BONUS_FACTORS['Levante']['ROSS']):raise RuleError('Tabla de cargos Levante incompleta en 2_Datos.')
        for i in range(7):
            if dec13(g[3+i][39])!=i or dec13(g[3+i][40])!=dec13(absence_factor(i)):raise RuleError('Tabla de faltas modificada en 2_Datos.')
    return has

def open18(blob,formula=False):
    from openpyxl import load_workbook
    if len(blob)>30_000_000:raise RuleError('Archivo supera 30 MB.')
    with zipfile.ZipFile(io.BytesIO(blob)) as z:
        if sum(i.file_size for i in z.infolist())>250_000_000 or any('vbaproject' in i.filename.lower() for i in z.infolist()):raise RuleError('Libro demasiado grande o con macros.')
    return load_workbook(io.BytesIO(blob),read_only=True,data_only=not formula,keep_links=False)

def source18(blob,pr,s,filename):
    from openpyxl.utils import get_column_letter
    codes={s['lots'][l]['code']:l for l in pr['lots']}
    records={code:default_record18(s,pr,l) for code,l in codes.items()}
    digest=hashlib.sha256(blob).hexdigest();notes=[];w=open18(blob)
    def grid(sh,maxr,maxc=1000):
        return list(sh.iter_rows(min_row=1,max_row=maxr,max_col=min(sh.max_column or maxc,maxc),values_only=True))
    def bycol(g,row,start):
        out={}
        for i,v in enumerate(g[row-1][start:],start):
            code=code18(v)
            if code in codes:out.setdefault(code,[]).append(i)
        return out
    def unique(a,label,code):
        if len(a)>1:raise RuleError('Lote '+code+' duplicado en '+label+'. Corrige la fuente; no se elige una columna al azar.')
        return a[0] if a else None
    try:
        if 'Levante' in w.sheetnames and 'Control' in w.sheetnames:
            meta=dict(w['Control'].iter_rows(min_col=1,max_col=2,values_only=True))
            if meta.get('Formato')==RT18:
                # Las fórmulas de la plantilla son vistas previas; se leen solo entradas.
                if (meta.get('Expediente'),meta.get('Revision'),meta.get('Tipo'))!=(pr['id'],pr['revision'],TYPES[0]):raise RuleError('Plantilla de otro expediente o revisión. Descarga nuevamente.')
                if any(dec13(meta.get(k))!=dec13(v) for k,v in params17(TYPES[0]).items()):raise RuleError('Parámetros modificados.')
                fw=open18(blob,True)
                try:
                    sh=fw['Levante'];rows=list(sh.iter_rows(max_row=44,max_col=2+len(codes)))
                    if [c.value for c in rows[7][2:]]!=list(codes):raise RuleError('Lotes de plantilla modificados.')
                    for j,(code,r) in enumerate(records.items(),2):
                        for i in LEV18_INPUT:
                            c=rows[i-1][j]
                            if c.data_type in ('f','e'):raise RuleError('Lote '+code+': ingresa valores, no fórmulas, en '+LEV18_LABEL[i])
                            if i in (14,23) and '%' in getattr(c,'number_format',''):raise RuleError('Uniformidad: utiliza 0 a 100 sin formato porcentual.')
                            r['values'][str(i)]=normalize_input18(i,c.value);r['source_cells'][str(i)]='Levante!'+get_column_letter(j+1)+str(i)
                        r.update(column=get_column_letter(j+1),source=filename[:150],digest=digest)
                        prior=next((old for old in (pr.get('levante_draft18') or {}).get('records',[]) if old['lot']==r['lot']),None)
                        if prior:
                            for k in ('source_status','status_conflict','payment','original_values','pivot_column','pivot_cutoff'):
                                if k in prior:r[k]=prior[k]
                            for i in LEV18_INPUT:
                                k=str(i)
                                if r['values'].get(k)==prior['values'].get(k) and k in prior.get('source_cells',{}):r['source_cells'][k]=prior['source_cells'][k]
                    return list(records.values()),['Plantilla BonoRepro. Los resultados se recalculan desde las entradas.']
                finally:fw.close()
        # Compatibilidad con la plantilla anterior de BonoRepro.
        if 'Herramienta productiva' in w.sheetnames:
            src=read_productive17(blob,pr,s)
            if not src:raise RuleError('Formato de herramienta no reconocido.')
            for code,r in records.items():
                a=src['candidates'][code][0]
                for i in LEV18_INPUT:
                    if str(i) in a['values'] and not blank18(a['values'][str(i)]):r['values'][str(i)]=normalize_input18(i,a['values'][str(i)])
                r.update(column=a['column'],source=filename[:150],digest=digest)
            return list(records.values()),['Plantilla anterior. Completa los indicadores adicionales de machos y confirma el pago.']
        calcname='1_CALCULO DE BONOS_LEVANTE';pivname='0_LEV_DIN'
        if calcname not in w.sheetnames and pivname not in w.sheetnames:raise RuleError('No se encontró la hoja 0_LEV_DIN ni la herramienta HC de Levante.')
        hascriteria=verify_criteria18(w)
        notes.append('Criterios de Levante comprobados contra el HC.' if hascriteria else 'El archivo no contiene criterios. Se usa el perfil HC de Levante incorporado en BonoRepro.')
        hc=grid(w[calcname],44) if calcname in w.sheetnames else None
        hcols=bycol(hc,8,8) if hc else {}
        if hc and (dec13(hc[2][10])!=81 or dec13(hc[2][11])!=81):raise RuleError('Umbrales de uniformidad del HC modificados.')
        piv=grid(w[pivname],58) if pivname in w.sheetnames else None
        pcols=bycol(piv,16,2) if piv else {}
        if piv:
            labels={2:'GENETICA',3:'EDADANTESVENTA',4:'POB. INICIAL HEMBRA',5:'ENCASETADOMXLOTETOTAL',24:'HEMBRAS VIVAS',26:'MACHOSVIVOS',28:'PESO REAL HEMBRA',30:'PESO REAL MACHO',34:'UNIFORMIDAD REAL HEMBRA',35:'UNIFORMIDAD REAL MACHO'}
            for idx,label in labels.items():
                if piv[15+idx-1][0]!=idx or label not in norm(piv[15+idx-1][1]):raise RuleError('Estructura de 0_LEV_DIN modificada: índice '+str(idx))
            notes.append('Indicadores leídos de toda la tabla 0_LEV_DIN por código de lote. No se usa el límite fijo BB del nombre definido ni se ejecutan conexiones externas.')
        else:notes.append('No se encontró 0_LEV_DIN; se usan los indicadores guardados de la hoja de cálculo HC, cuando están disponibles.')
        # El estado oficial del HC se obtiene de la tabla tb_resultadospagos de 2_Datos.
        statuses={}
        if '2_Datos' in w.sheetnames:
            ds=grid(w['2_Datos'],min(w['2_Datos'].max_row or 2000,2000),9)
            head=next((i for i,row in enumerate(ds[:40]) if norm(row[1])=='LOTE' and norm(row[2])=='LEVANTE'),None)
            if head is not None:
                for row in ds[head+1:]:
                    code=code18(row[1])
                    if code in codes:statuses.setdefault(code,[]).append(scalar13(row[2]))
        pay=grid(w['4_Pago Levante'],8) if '4_Pago Levante' in w.sheetnames else None
        paycols=bycol(pay,4,4) if pay else {}
        dates={}
        if 'Fechas de lotes' in w.sheetnames:
            for row in w['Fechas de lotes'].iter_rows(min_row=6,max_row=min(w['Fechas de lotes'].max_row or 2000,2000),min_col=2,max_col=4,values_only=True):
                code=code18(row[0])
                if code in codes:dates.setdefault(code,[]).append((row[1],row[2]))
        for code,r in records.items():
            r.update(source=filename[:150],digest=digest)
            h=unique(hcols.get(code,[]),calcname,code);pc=unique(pcols.get(code,[]),pivname,code)
            x=r['values'];orig={};sources=r['source_cells']
            if h is not None:
                col=get_column_letter(h+1);r['column']=col
                orig={str(i):scalar13(hc[i-1][h]) for i in LEV_ROWS};r['original_values']=orig
                for i in LEV18_INPUT:
                    v=orig.get(str(i))
                    if not blank18(v) and (not piv or i not in LEV18_PIVOT):
                        try:x[str(i)]=normalize_input18(i,v);sources[str(i)]=calcname+'!'+col+str(i)
                        except RuleError:pass # deja el dato pendiente en la revisión
            if pc is not None:
                col=get_column_letter(pc+1);r['pivot_column']=col
                for i,idx in LEV18_PIVOT.items():
                    val=piv[15+idx-1][pc]
                    try:x[str(i)]=normalize_input18(i,val)
                    except RuleError:x[str(i)]=None
                    sources[str(i)]=pivname+'!'+col+str(15+idx)
                r['pivot_cutoff']=scalar13(piv[52][pc])
            elif piv:
                notes.append('Lote '+code+': no está en 0_LEV_DIN. Completa indicadores faltantes con sustento; no se usan ceros de BUSCARH.')
            if len(dates.get(code,[]))==1:
                for i,v in zip((5,6),dates[code][0]):
                    if blank18(x.get(str(i))) and not blank18(v):
                        try:x[str(i)]=date18(v);sources[str(i)]='Fechas de lotes'
                        except RuleError:pass
            ss=statuses.get(code,[])
            if len(ss)>1:raise RuleError('Lote '+code+' duplicado en 2_Datos.')
            if ss and not blank18(ss[0]):
                status=norm(ss[0]);r['source_status']=status
                if not blank18(x.get('44')) and norm(x['44'])!=status:r['status_conflict']=True
                x['44']=status;sources['44']='2_Datos · tb_resultadospagos'
            elif not blank18(x.get('44')):r['source_status']=norm(x['44'])
            # 4_Pago tiene grupos repetidos: la columna de monto lleva genética.
            ps=[i for i in paycols.get(code,[]) if norm(pay[4][i]) in ('ROSS','COBB')]
            j=unique(ps,'4_Pago Levante (grupo de pago)',code)
            if j is not None:r['payment']={'column':get_column_letter(j+1),'genetic':norm(pay[4][j]),'base':scalar13(pay[5][j]),'first':scalar13(pay[6][j]),'second':None,'total_excel':scalar13(pay[7][j])}
            if h is None and pc is None:notes.append('Lote '+code+': no encontrado. Ingresa indicadores manualmente o carga otra fuente.')
        return list(records.values()),notes
    finally:w.close()

def draft_snapshot18(pr,s,records):
    import copy
    if len(records)!=len(pr['lots']) or {r['lot'] for r in records}!=set(pr['lots']):raise RuleError('Faltan lotes del expediente.')
    out=copy.deepcopy(records)
    for r in out:
        if r.get('model')!=RT18 or r.get('params')!=params17(TYPES[0]) or code18(r['values'].get('8'))!=s['lots'][r['lot']]['code']:raise RuleError('Borrador Levante inválido.')
        r.pop('calculated',None);r.pop('preview_calculated',None)
        try:r['calculated']=levante18(r['values'],r['params'])
        except RuleError:
            try:r['preview_calculated']=preview_levante18(r['values'],r['params'])
            except RuleError:pass
    return out

def format_value18(row,value):
    if blank18(value):return '—'
    if row in LEV18_MONEY:return f'S/ {float(value):,.2f}'
    if row in LEV18_PCT:return f'{float(value):.2%}'
    if row in (14,23):return f'{float(value):.2f}'
    if row in (18,19,26,27):return f'{float(value):.3f}'
    if row in (9,13,15,16,22,24,25):return f'{float(value):,.0f}'
    if row in (5,6,11):return str(value)[:10]
    return str(value)

def matrix_html18(records):
    from html import escape
    def safe(v):return escape(str(v),quote=True)
    results=[]
    for r in records:
        try:c=r.get('calc') or r.get('calculated') or (preview_levante18(r['values'],r['params']) if r.get('model')==RT18 else {})
        except (RuleError,KeyError,TypeError):c={}
        results.append(c)
    h=['<div class="br18-wrap"><table class="br18-matrix"><thead><tr><th>Indicador / código de lote</th>']
    for r in records:h.append('<th>'+safe(r['values'].get('8',''))+'</th>')
    h.append('</tr></thead><tbody>');last=None
    for i,group,label in LEV18_ROWS:
        if group!=last:
            h.append('<tr class="br18-section"><th>'+safe(group)+'</th>'+('<td></td>'*len(records))+'</tr>');last=group
        cl='key' if i in (14,20,23,28) else 'metric' if i in (17,19,27,12) else 'total' if i in (37,42) else ''
        h.append(f'<tr class="{cl}"><th>{safe(label)}</th>')
        for r,c in zip(records,results):
            value=c.get(str(i)) if i in LEV18_CALC else r['values'].get(str(i))
            if i==10 and blank18(value) and c.get('9') is not None:value='Cumple edad y uniformidad' if c['9'] else 'No cumple edad o uniformidad'
            css='missing' if blank18(value) and i in LEV18_REQUIRED else ''
            if i in (31,32,33,34,35) and not blank18(value):css='yes' if float(value)>0 else 'no'
            if i==10 and not blank18(value):css='yes' if c.get('9') else 'no'
            if i==44 and norm(value) not in ('PENDIENTE',''):css='no'
            try:v=format_value18(i,value)
            except (ValueError,TypeError):v=str(value)
            h.append(f'<td class="{css}">{safe(v)}</td>')
        h.append('</tr>')
    h.append('</tbody></table></div>')
    return """<style>
.br18-wrap{overflow:auto;max-height:760px;border:1px solid #b8c8d4;border-radius:8px;background:white}
.br18-matrix{border-collapse:separate;border-spacing:0;width:100%;font-size:13px;color:#172f43}
.br18-matrix td,.br18-matrix th{padding:5px 10px;border-right:1px solid #d3dce2;border-bottom:1px solid #d3dce2;min-width:116px;text-align:right;font-variant-numeric:tabular-nums;white-space:nowrap}
.br18-matrix th:first-child{position:sticky;left:0;background:#fff;z-index:2;text-align:left;min-width:235px;max-width:270px;white-space:normal;font-weight:600}
.br18-matrix thead th{position:sticky;top:0;background:#70a94a;color:#fff;text-align:center;font-weight:750;z-index:3}
.br18-matrix thead th:first-child{background:#44782b;z-index:4}
.br18-matrix .br18-section th,.br18-matrix .br18-section td{background:#e5edf5;color:#094780;font-weight:750;text-align:left}
.br18-matrix .key td,.br18-matrix .key th{background:#ffe292;font-weight:650}
.br18-matrix .metric td,.br18-matrix .metric th{background:#e4e6e7}
.br18-matrix .total td,.br18-matrix .total th{background:#dbeed4;font-weight:750;border-top:1px solid #70925d}
.br18-matrix td.yes{background:#d7ebc8;color:#285a20;font-weight:650;white-space:normal;min-width:142px}
.br18-matrix td.no{background:#fce2df;color:#972c27;font-weight:650;white-space:normal;min-width:142px}
.br18-matrix td.missing{background:#fff3df;color:#8b520b}
</style>"""+''.join(h)

def criteria_book18(w):
    sh=w.create_sheet('Criterios Levante')
    sh.append(['CRITERIOS DE PAGO · LEVANTE','Límite / factor','Monto S/'])
    sh.append(['Uniformidad mínima hembras',81]);sh.append(['Uniformidad mínima machos',81]);sh.append(['Edad mínima hembras (sem)',21])
    refs={}
    for label,rr,cc,dd,table in LEV18_TABLES:
        sh.append([label,'Desde (inclusive)','Monto S/']);start=sh.max_row+1
        for x,y in table:
            sh.append([label,float(x),y])
            sh.cell(sh.max_row,2).number_format='0.00000000%' if label in ('Aves entregadas','Peso hembras','Peso machos') else '0.0000'
            sh.cell(sh.max_row,3).number_format='"S/ "#,##0.00'
        refs[label]=f"'Criterios Levante'!$B${start}:$C${sh.max_row}"
    sh.append(['CARGO','FACTOR ROSS','FACTOR COBB'])
    for role,factor in BONUS_FACTORS['Levante']['ROSS'].items():
        sh.append([role,factor,BONUS_FACTORS['Levante']['COBB'][role]])
        sh.cell(sh.max_row,2).number_format='0.00%';sh.cell(sh.max_row,3).number_format='0.00%'
    sh.append(['Faltas injustificadas','Factor descuento'])
    for n in range(7):
        sh.append([n,absence_factor(n)]);sh.cell(sh.max_row,2).number_format='0%'
    from openpyxl.styles import Font,PatternFill
    sh.column_dimensions['A'].width=34;sh.column_dimensions['B'].width=24;sh.column_dimensions['C'].width=24
    for row in sh:
        if row[1].value in ('Desde (inclusive)','FACTOR ROSS','Factor descuento','Límite / factor'):
            for c in row:c.fill=PatternFill('solid',fgColor='094780');c.font=Font(color='FFFFFF',bold=True)
    return refs

def matrix_sheet18(w,records,template=False):
    from openpyxl.styles import Font, PatternFill, Alignment, Border, Side, Protection
    from openpyxl.utils import get_column_letter
    from openpyxl.worksheet.datavalidation import DataValidation
    from openpyxl.formatting.rule import CellIsRule
    sh=w.create_sheet('Levante',0);sh.sheet_view.showGridLines=False
    sh['A4']='LEVANTE';sh['A4'].font=Font(name='Calibri',size=14,bold=True,color='094780')
    sh['A7']='Grupo';sh['B7']='Indicador';sh['B8']='Código lotes'
    sh.column_dimensions['A'].width=22;sh.column_dimensions['B'].width=45
    sh.freeze_panes='C9';sh.sheet_properties.pageSetUpPr.fitToPage=True
    sh.page_setup.orientation='landscape';sh.page_setup.fitToWidth=1;sh.page_setup.fitToHeight=1;sh.print_title_rows='7:8'
    refs=criteria_book18(w)
    for j,r in enumerate(records,3):
        col=get_column_letter(j);sh.column_dimensions[col].width=21;sh.cell(8,j,r['values']['8']).data_type='s'
        c=r.get('calc') or r.get('calculated') or {}
        if not c and not template:
            try:c=levante18(r['values'],r['params'])
            except RuleError:c={}
        for i,group,label in LEV18_ROWS:
            if j==3:sh.cell(i,1,group);sh.cell(i,2,label)
            val=c.get(str(i)) if i in LEV18_CALC else r['values'].get(str(i))
            if i==10 and blank18(val) and c.get('9') is not None:val='Cumple edad y uniformidad' if c['9'] else 'No cumple edad o uniformidad'
            cell=sh.cell(i,j)
            if val is not None:
                if i in (5,6,11):
                    try:val=dt.date.fromisoformat(str(val)[:10])
                    except ValueError:pass
                cell.value=val
                if isinstance(val,str):cell.data_type='s'
            cell.number_format='0.00%' if i in LEV18_PCT else '"S/ "#,##0.00' if i in LEV18_MONEY else '0.000' if i in (18,19,26,27) else '0.00' if i in (14,23) else '#,##0' if i in (9,13,15,16,22,24,25) else 'dd/mm/yyyy' if i in (5,6,11) else 'General'
            if template and i in LEV18_INPUT:cell.protection=Protection(locked=False)
        if template:
            def f(row,formula):sh.cell(row,j,formula)
            # Todos los criterios apuntan a la hoja de reglas de este mismo libro.
            gate=f'OR(COUNT({col}13,{col}14,{col}23)<3,{col}12="")'
            f(9,f'=IF({gate},"",IF(AND({col}13>=\'Criterios Levante\'!$B$4,{col}14>=\'Criterios Levante\'!$B$2,{col}23>=\'Criterios Levante\'!$B$3),1,0))')
            f(10,f'=IF({col}9="","Pendiente",IF({col}9=1,"Cumple edad y uniformidad","No cumple edad o uniformidad"))')
            for out,a,b,offset in [(17,15,16,''),(20,18,19,'-1'),(28,26,27,'-1')]:
                f(out,f'=IF(OR(COUNT({col}{a},{col}{b})<2,{col}{b}<=0),"",{col}{a}/{col}{b}{offset})')
            for row,driver,label in [(31,14,'Uniformidad hembras'),(32,17,'Aves entregadas'),(33,20,'Peso hembras'),(34,23,'Uniformidad machos'),(35,28,'Peso machos')]:
                lower=refs[label].split(":")[0]
                f(row,f'=IF(OR({col}9="",{col}{driver}=""),"",IF(OR({col}9=0,{col}{driver}<{lower}),0,VLOOKUP({col}{driver},{refs[label]},2,TRUE)))')
            f(37,f'=IF(COUNT({col}31:{col}35)<5,"",SUM({col}31:{col}35))')
            f(42,f'=IF(COUNT({col}37,{col}39)<2,"",{col}37-{col}39)')
            for row,choices in ((12,'ROSS,COBB'),(44,'PENDIENTE,PAGADO,NO APLICA')):
                dv=DataValidation(type='list',formula1='"'+choices+'"',allow_blank=False);dv.showErrorMessage=True;sh.add_data_validation(dv);dv.add(sh.cell(row,j))
    for i in [7,8]+[r for r,_,_ in LEV18_ROWS]:
        sh.row_dimensions[i].height=44 if i==10 else 20
        for j in range(1,3+len(records)):
            cell=sh.cell(i,j)
            fill='70A94A' if i in (7,8) else 'FFE292' if i in (14,20,23,28) else 'D9D9D9' if i in (12,17,19,27) else 'DDEED3' if i in (37,42) else 'FFF1D5' if template and i in LEV18_INPUT and j>=3 else 'FFFFFF'
            cell.fill=PatternFill('solid',fgColor=fill);cell.font=Font(name='Calibri',size=11,bold=i in (7,8,14,20,23,28,37,42) or j<=2,color='FFFFFF' if i in (7,8) else '203548')
            cell.alignment=Alignment(horizontal='left' if j<=2 else 'center' if i in (7,8,10,12,44) else 'right',vertical='center',wrap_text=i==10 or j<=2)
            side=Side(style='thin',color='C7D0D6');cell.border=Border(bottom=side,right=side)
    last=get_column_letter(2+len(records))
    for row in range(31,36):
        rg=f'C{row}:{last}{row}'
        sh.conditional_formatting.add(rg,CellIsRule(operator='greaterThan',formula=['0'],fill=PatternFill('solid',fgColor='C6E0B4')))
        # Zero inputs are real values, blank results must not appear as rejected payments.
        from openpyxl.formatting.rule import FormulaRule
        sh.conditional_formatting.add(rg,FormulaRule(formula=[f'AND(C{row}<>"",C{row}=0)'],fill=PatternFill('solid',fgColor='FCE1DD')))
    if template:sh.protection.sheet=True
    sh.print_area=f'A4:{last}44'
    return sh

def template18(pr,s,records=None):
    from openpyxl import Workbook
    w=Workbook();w.remove(w.active);records=records or [default_record18(s,pr,l) for l in pr['lots']]
    matrix_sheet18(w,records,template=True)
    m=w.create_sheet('Control')
    for k,v in [('Formato',RT18),('Expediente',pr['id']),('Revision',pr['revision']),('Tipo',TYPES[0]),*params17(TYPES[0]).items()]:m.append([k,v])
    guide=w.create_sheet('Instrucciones');guide.column_dimensions['A'].width=110
    for msg in ['Completa entradas desbloqueadas. Las fórmulas son una vista previa; BonoRepro recalcula al importar.','Uniformidad: número de 0 a 100 (ejemplo 91.5). Peso: kg. Fechas opcionales.','El estándar HC es 2.53 kg hembras, 2.955 kg machos. Confirma si corresponde al lote.','No dejes en blanco bonos recibidos: ingresa 0 solo si no hubo abonos.','No cambies el código de lote ni los criterios. Confirma estado de pago.']:guide.append([msg])
    b=io.BytesIO();w.save(b);w.close();return b.getvalue()

def add_pay_matrix18(w,calc):
    from openpyxl.styles import Font,PatternFill,Alignment
    from openpyxl.utils import get_column_letter
    sh=w.create_sheet('4_Pago Levante',1)
    codes=[r['code'] for r in calc['lots']];by={(r['dni'],r['code']):r for r in calc['workers']};n=len(codes)
    sh.append(['','','',*codes,*codes,*codes,'TOTAL S/'])
    sh.append(['','','',*[r['genetic'] for r in calc['lots']],*['']*(2*n)])
    sh.append(['','','Base por lote',*[r['base'] for r in calc['lots']]])
    for a,b,label in [(4,3+n,'Participación'),(4+n,3+2*n,'Faltas'),(4+2*n,3+3*n,'Bono por lote (S/)')]:
        if a<b:sh.merge_cells(start_row=4,start_column=a,end_row=4,end_column=b)
        sh.cell(4,a,label)
    sh.append(['DNI','NOMBRE','CARGO BONO',*codes,*codes,*codes,'TOTAL S/'])
    for t in calc['totals']:
        dni=t['dni'];roles=sorted({r['role'] for r in calc['workers'] if r['dni']==dni});row=[dni,t['name'],', '.join(roles)]
        for k in ('pct','faltas','net'):
            for code in codes:
                r=by.get((dni,code));row.append(None if r is None else r[k]/100 if k=='pct' else r[k])
        row.append(t['net']);sh.append(row)
        for j in range(4,4+n):sh.cell(sh.max_row,j).number_format='0.00%'
        for j in range(4+2*n,5+3*n):sh.cell(sh.max_row,j).number_format='"S/ "#,##0.00'
    for r in (1,4,5):
        for c in sh[r]:
            c.fill=PatternFill('solid',fgColor='70A94A' if r==1 else '094780');c.font=Font(color='FFFFFF',bold=True);c.alignment=Alignment(horizontal='center')
    for j in range(1,5+3*n):sh.column_dimensions[get_column_letter(j)].width=36 if j==2 else 20 if j==3 else 15
    for row in sh.iter_rows():
        for cell in row:
            if isinstance(cell.value,str):cell.data_type='s'
    sh.freeze_panes='D6';sh.auto_filter.ref=f'A5:{get_column_letter(4+3*n)}{sh.max_row}';sh.sheet_view.showGridLines=False


def productive_template(pr, state):
    from openpyxl import Workbook
    from openpyxl.styles import Font, PatternFill, Alignment
    from openpyxl.utils import get_column_letter
    w=Workbook(); sh=w.active; sh.title='Herramienta productiva'; meta=w.create_sheet('Control'); guide=w.create_sheet('Instrucciones')
    lev=pr['type']==TYPES[0]; stage=1 if pr['type']==TYPES[1] else 2
    params={'K3':81,'L3':81} if lev else dict(zip(PROD_PARAMS,[41,85.9,85.9,840,1,55,146.4,149.8,840,1]))
    for k,v in [('Formato','BR-PROD-1'),('Expediente',pr['id']),('Revision',pr['revision']),('Tipo',pr['type']),*params.items()]:meta.append([k,v])
    sh.append(['Campo','Referencia HC',*[state['lots'][l]['code'] for l in pr['lots']]])
    codekey=8 if lev else 15; genkey=12 if lev else 21
    for r,label in fields144(pr['type']).items():
        sh.append([label,str(r),*[state['lots'][l]['code'] if r==codekey else state['lots'][l]['genetic'] if r==genkey else None for l in pr['lots']]])
    for k,label in [('pay_base','Base de hoja 4_Pago'),('pay_first','Estado primer pago / levante'),('pay_second','Estado segundo pago'),('pay_total','Total original hoja 4_Pago')]:sh.append([label,k])
    guide.append(['Completar con valores verificados del Excel HC original. No es un libro HC con fórmulas.'])
    guide.append(['Copiar resultados de referencia de forma independiente; no usar resultados de BonoRepro como referencia.'])
    guide.append(['Uniformidad y huevos bomba: escala original HC (ej. 85, no 0.85). Ratios y desviaciones: decimal (ej. 0.96).'])
    guide.append(['No asumir pagos previos cero. Confirmar estados y criterios vigentes.'])
    guide.append(['Los datos de participantes y asistencia ya se encuentran en el expediente.'])
    sh.freeze_panes='C2'; sh.column_dimensions['A'].width=55; sh.column_dimensions['B'].width=20
    for c in range(3,sh.max_column+1):sh.column_dimensions[get_column_letter(c)].width=20
    for cell in sh[1]:cell.fill=PatternFill('solid',fgColor='094780');cell.font=Font(color='FFFFFF',bold=True)
    for row in sh.iter_rows(min_row=2,min_col=3):
        for cell in row:cell.fill=PatternFill('solid',fgColor='FFF1E3' if cell.value is None else 'EAF2F8')
    guide.column_dimensions['A'].width=115
    b=io.BytesIO();w.save(b);return b.getvalue()

def read_productive_template(blob,pr,state):
    from openpyxl import load_workbook
    if len(blob)>30_000_000:raise RuleError('Archivo supera 30 MB.')
    with zipfile.ZipFile(io.BytesIO(blob)) as z:
        if sum(i.file_size for i in z.infolist())>250_000_000:raise RuleError('Libro demasiado grande.')
    w=load_workbook(io.BytesIO(blob),read_only=True,data_only=True,keep_links=False)
    try:
        if 'Herramienta productiva' not in w.sheetnames:return None
        meta=dict(w['Control'].iter_rows(min_col=1,max_col=2,values_only=True))
        if (meta.get('Formato'),meta.get('Expediente'),meta.get('Revision'),meta.get('Tipo'))!=('BR-PROD-1',pr['id'],pr['revision'],pr['type']):raise RuleError('Formato de otro expediente o revisión. Descarga nuevamente.')
        lev=pr['type']==TYPES[0];params={'K3':81,'L3':81} if lev else dict(zip(PROD_PARAMS,[41,85.9,85.9,840,1,55,146.4,149.8,840,1]))
        if any(dec13(meta.get(k))!=Decimal(str(v)) for k,v in params.items()):raise RuleError('Parámetros modificados.')
        sh=w['Herramienta productiva']; rows=list(sh.iter_rows(max_row=len(fields144(pr['type']))+5,max_col=len(pr['lots'])+2,values_only=True)); codes=[state['lots'][l]['code'] for l in pr['lots']]
        if list(rows[0][2:])!=codes:raise RuleError('Lotes modificados.')
        keys=[str(r) for r in fields144(pr['type'])]+['pay_base','pay_first','pay_second','pay_total']
        if [str(r[1]) for r in rows[1:]]!=keys:raise RuleError('Filas de la plantilla modificadas.')
        candidates={};payments={}
        from openpyxl.utils import get_column_letter
        for j,code in enumerate(codes,2):
            x={str(r[1]):scalar13(r[j]) for r in rows[1:]}; col=get_column_letter(j+1)
            candidates[code]=[{'column':col,'values':{str(r):x[str(r)] for r in fields144(pr['type'])},'formulas':{}}]
            payments[code]=[{'column':col,'genetic':x['12' if lev else '21'],'base':x['pay_base'],'first':x['pay_first'],'second':x['pay_second'],'total_excel':x['pay_total']}]
        return {'params':params,'candidates':candidates,'payments':payments,'digest':hashlib.sha256(blob).hexdigest(),'sheet':'Herramienta productiva · referencias manuales HC'}
    finally:w.close()

def compare13(typ,x,params):
    # No sustituir faltantes por cero: fila 39 debe contener 0 explícito o el valor pagado.
    lev=typ==TYPES[0];stage=1 if typ==TYPES[1] else 2
    calc=levante13(x,params) if lev else prod13(x,params,stage)
    keys=('9','17','20','28','31','32','33','34','35','37','42') if lev else (('16','28','29','30','44','45','46') if stage==1 else ('16','18','28','29','30','37','38','39','44','45','46','47','48','49','53'))
    diffs=[]
    for k in keys:
        actual=x.get(k);expect=calc[k]
        try:equal=(norm(actual)==norm(expect)) if isinstance(expect,str) else abs(dec13(actual)-Decimal(str(expect)))<=Decimal('0.00001')
        except RuleError:equal=False
        if not equal:diffs.append(k)
    return calc,diffs

def calculate13(s,pr,records):
    if not pr.get('participants') or not pr.get('attendance'):raise RuleError('Confirma participantes y asistencia.')
    if len(records)!=len(pr['lots']) or {r['lot'] for r in records}!=set(pr['lots']):raise RuleError('Se requiere exactamente un registro por lote.')
    lookup={};lotrows=[]
    for r in records:
        lot=s['lots'][r['lot']];x=r['values'];typ=pr['type'];lev=typ==TYPES[0];gen=x['12' if lev else '21']
        if gen not in ('ROSS','COBB') or (lot['genetic']!='Por confirmar' and lot['genetic']!=gen):raise RuleError('Genética inconsistente en lote '+lot['code'])
        if normalize_lot(x['8' if lev else '15'])!=lot['code']:raise RuleError('Código de lote no coincide.')
        native=r.get('model') in (RT17,RT18,RT20)
        if native:
            try:
                if r.get('model')==RT18 and typ!=TYPES[0]:raise RuleError('El modelo de Levante no corresponde al tipo de bono.')
                calc=levante18(x,r['params']) if r.get('model')==RT18 else prod20(x,r['params'],1 if typ==TYPES[1] else 2) if r.get('model')==RT20 and typ in TYPES[1:] else native17(typ,x,r['params'])
                if r.get('model') in (RT18,RT20) and 'calculated' in r and r['calculated']!=calc:raise RuleError('El cálculo guardado no coincide con sus entradas.')
            except (RuleError,KeyError) as ex:raise RuleError('Lote '+lot['code']+': '+str(ex)) from ex
            diffs=[]
        else:calc,diffs=compare13(typ,x,r['params'])
        status=norm(x['44' if lev else ('56' if typ==TYPES[1] else '58')]);base=calc['base']
        if r.get('model')==RT18 and (r.get('status_conflict') or (r.get('source_status') and norm(r['source_status'])!=status)):diffs.append('Estado de pago inconsistente con la fuente. Corrige el HC o sustenta en una fuente actualizada.')
        if r.get('model')==RT20:diffs.extend(prod20_observations(r,typ))
        if base<0:diffs.append('Saldo negativo')
        if status not in ('PENDIENTE',):diffs.append('Estado de pago: '+status)
        if calc.get('conflict') and not native:diffs.append('Fila 47: dependencia de primera etapa')
        payment=r.get('payment')
        if native:
            # Los montos históricos no son objetivos; solo se controla el estado si se importó un HC.
            if payment and (norm(payment['genetic'])!=gen or norm(payment['first' if typ!=TYPES[2] else 'second'])!='PENDIENTE'):diffs.append('Estado o genética de hoja 4_Pago requiere revisión')
            if payment and typ==TYPES[2] and norm(payment['first']) not in ('PAGADO','NO APLICA','NO APLICA PAGO'):diffs.append('Primera etapa no cerrada en hoja 4_Pago')
        elif not payment:diffs.append('Sin columna de pago contrastada')
        else:
            try:
                if payment['genetic']!=gen or abs(dec13(payment['base'])-Decimal(str(base)))>Decimal('.00001'):diffs.append('Monto o genética de hoja 4_Pago no coincide')
            except RuleError:diffs.append('Monto de hoja 4_Pago inválido')
            if norm(payment['first' if typ!=TYPES[2] else 'second'])!='PENDIENTE':diffs.append('Estado en hoja 4_Pago no pendiente')
            if typ==TYPES[2] and norm(payment['first']) not in ('PAGADO','NO APLICA','NO APLICA PAGO'):diffs.append('Primera etapa no cerrada en hoja 4_Pago')
        # Una segunda etapa requiere evidencia explícita del pago anterior, no inferirlo de fila 51.
        if typ==TYPES[2] and norm(x['56']) not in ('PAGADO','NO APLICA','NO APLICA PAGO'):diffs.append('Primera etapa sin cierre acreditado')
        lookup[r['lot']]=(gen,base);lotrows.append({'lot':r['lot'],'code':lot['code'],'genetic':gen,'column':r['column'],'base':base,'status':status,'diffs':diffs,'values':x,'calc':calc,'payment':payment,'source':r.get('source',''),'digest':r.get('digest',''),'formulas':r.get('formulas',{}),'params':r['params'],'model':r.get('model') if native else RT13,'source_cells':r.get('source_cells',{}),'pivot_column':r.get('pivot_column',''),'pivot_cutoff':r.get('pivot_cutoff'),'original_values':r.get('original_values',{}),'prior20':r.get('prior20'),'payment20':r.get('payment20',[]),'source_status20':r.get('source_status20',{})})
    # Una persona por lote: sumar participaciones antiguas por galpón ANTES de aplicar factor.
    parts={}
    for row in pr['participants']['rows']:
        k=(row['dni'],row['lot']);old=parts.setdefault(k,{**row,'pct':Decimal(0)})
        if old['role']!=row['role']:raise RuleError('Cargo inconsistente en una asignación.')
        old['pct']+=dec13(row['pct'])
    att={(r['dni'],r['lot']):r['faltas'] for r in pr['attendance']['rows']}
    if not set(parts).issubset(att):raise RuleError('La asistencia no coincide con los participantes.')
    if set(k[1] for k in parts)!=set(pr['lots']):raise RuleError('Hay lotes sin participantes confirmados.')
    workers=[];total_by={}
    for k,row in sorted(parts.items()):
        gen,base=lookup[k[1]];pct=row['pct'];factor=dec13(role_factor(pr['type'],gen,row['role']));faltas=att[k];af=dec13(absence_factor(faltas))
        if not 0<=pct<=100:raise RuleError('Participación inválida por lote.')
        gross=Decimal(str(base))*factor*pct/100;net=gross*af
        # Excel mantiene precisión interna; presentación a dos decimales por DNI al consolidar.
        w={'dni':k[0],'name':row['name'],'lot':k[1],'code':s['lots'][k[1]]['code'],'role':row['role'],'pct':float(pct),'factor':float(factor),'faltas':faltas,'af':float(af),'base':base,'gross':float(gross),'net':float(net)};workers.append(w)
        t=total_by.setdefault(k[0],{'dni':k[0],'name':row['name'],'gross':Decimal(0),'net':Decimal(0)});t['gross']+=gross;t['net']+=net
    totals=[{'dni':r['dni'],'name':r['name'],'gross':cents13(r['gross']),'net':cents13(r['net'])} for r in total_by.values()]
    return {'lots':lotrows,'workers':workers,'totals':totals,'gross':cents13(sum(Decimal(str(t['gross'])) for t in totals)),'net':cents13(sum(Decimal(str(t['net'])) for t in totals)),'blocked':any(r['diffs'] for r in lotrows)}

# Nuevo diario: almacenar entradas y referencia, no duplicar todos los resultados.
_apply13_prev=apply

def apply(s,e):
    p=json.loads(e['payload_json'])
    if 'packed13' in p:
        try:
            dec=zlib.decompressobj();raw=dec.decompress(base64.b64decode(p['packed13'],validate=True),2_000_001)
            if len(raw)>2_000_000 or not dec.eof or dec.unused_data:raise ValueError('payload')
            unpacked=json.loads(raw)
            if any(k in p and p[k]!=unpacked.get(k) for k in ('step','evidence','mail146')):raise ValueError('metadata')
            p=unpacked;e={**e,'payload_json':json.dumps(p,ensure_ascii=False,sort_keys=True,separators=(',',':'))}
        except Exception as ex:raise RuleError('Registro comprimido inválido.') from ex
    if e['event_type']=='COMPLETE' and p.get('step')==4 and (p.get('data') or {}).get('version')==RT13:
        pr=s['processes'].get(e['entity_id']);data=p['data']
        if not pr or data['participant_revision']!=pr.get('participants',{}).get('revision') or data['attendance_revision']!=pr.get('attendance',{}).get('revision'):raise RuleError('Fuentes de cálculo cambiaron.')
        calc=calculate13(s,pr,data['records'])
        if calc['blocked'] or not data.get('reference') or calc['net']!=data['net']:raise RuleError('Conciliación incompleta.')
        _apply13_prev(s,{**e,'payload_json':json.dumps({'step':4,'evidence':p['evidence']},ensure_ascii=False)})
        pr['calc13']={**data,'revision':e['revision']};return
    _apply13_prev(s,e)
    if e['event_type']=='REOPEN' and p['step']<=4:s['processes'][e['entity_id']].pop('calc13',None)

_checked13_prev=checked_event

def checked_event(*args):
    e=event(*args);raw=e['payload_json'].encode('utf-8')
    if len(e['payload_json'].encode('utf-16-le'))//2>45000:
        if len(raw)>2_000_000:raise RuleError('Registro demasiado grande.')
        payload=json.loads(e['payload_json']);envelope={'packed13':base64.b64encode(zlib.compress(raw,9)).decode('ascii')}
        if 'evidence' in payload:envelope['evidence']=payload['evidence']
        if 'step' in payload:envelope['step']=payload['step']
        if 'mail146' in payload:envelope['mail146']=payload['mail146']
        e['payload_json']=json.dumps(envelope,ensure_ascii=False,separators=(',',':'))
    if len(e['payload_json'].encode('utf-16-le'))//2>45000:raise RuleError('Registro supera capacidad segura de Sheets. Divide los expedientes sin duplicar lotes.')
    return e

_Service13_prev=Service
class Service(_Service13_prev):
    def submit_calc13(self,pid,expected,records,reference):
        def build(s):
            pr=checked_process(s,pid,expected,4,self.user)
            saved_records=draft_snapshot18(pr,s,records) if pr['type']==TYPES[0] and all(r.get('model')==RT18 for r in records) else records
            calc=calculate13(s,pr,saved_records)
            if calc['blocked']:raise RuleError('Existen datos o estados de pago observados; no se registra la propuesta.')
            ref=clean(reference,'Referencia de revisión de criterios y pagos previos',400)
            data={'version':RT13,'motor':RT18 if all(r.get('model')==RT18 for r in saved_records) else RT17 if all(r.get('model')==RT17 for r in saved_records) else RT13,'records':saved_records,'net':calc['net'],'reference':ref,'participant_revision':pr['participants']['revision'],'attendance_revision':pr['attendance']['revision']}
            return checked_event('COMPLETE',pid,expected+1,self.user,pr['farm'],{'step':4,'evidence':'Cálculo validado con criterios operativos: '+ref,'data':data})
        return self.store.commit(build)

# Formatos matriciales: cada columna es un lote, nunca un galpón.
_xlsx12=xlsx_template
_parse12=parse_template

def matrix13(kind,pr,s,period='',start='',end='',filled=False,blank=False,draft_rows=None):
    from openpyxl import Workbook
    from openpyxl.styles import Font,PatternFill,Alignment
    from openpyxl.utils import get_column_letter
    from openpyxl.worksheet.datavalidation import DataValidation
    w=Workbook();sh=w.active;sh.title=kind;meta=w.create_sheet('Control')
    ispart=kind=='Participantes';codes=[s['lots'][k]['code'] for k in pr['lots']]
    version=(pr['participants']['master_revision'] if filled else master_latest(s,period)['revision']) if ispart else pr['participants']['revision']
    for a,b in [('Expediente',pr['id']),('Revision',pr['revision']),('Tipo',kind),('Periodo maestro',period),('Version fuente',version),('Inicio',start),('Fin',end),('Formato','BR13')]:meta.append([a,b])
    if ispart:
        sh.append(['DNI','NOMBRE','CARGO PLANILLA','CARGO BONO',*[f'% Lote {c}' for c in codes]])
        if draft_rows is not None:
            for r in draft_rows:
                sh.append([r['DNI'],r['Nombre'],r['Cargo planilla'],r['Cargo bono'],*[None if r.get(f'% Lote {c}') is None else float(r[f'% Lote {c}'])/100 for c in codes]])
        elif filled:
            persons={}
            for r in pr['participants']['rows']:
                # Permite conservar cambios de cargo por lote en registros anteriores.
                k=(r['dni'],r['role']);v=persons.setdefault(k,[r['dni'],r['name'],r['payroll_role'],r['role'],*[0]*len(codes)])
                j=pr['lots'].index(r['lot'])+4;v[j]+=r['pct']/100
            for v in persons.values():sh.append(v)
        elif blank:
            for _ in range(200):sh.append(['','','','',*[None]*len(codes)])
        else:
            for r in master_latest(s,period)['rows']:sh.append([r['dni'],r['name'],r['role'],ROLE_SUGGEST.get(norm(r['role']),''),*[None]*len(codes)])
        dv=DataValidation(type='decimal',operator='between',formula1=0,formula2=1,allow_blank=True);dv.showErrorMessage=True;sh.add_data_validation(dv);dv.add(f'E2:{get_column_letter(4+len(codes))}{max(2,sh.max_row)}')
        allowed=[r for r in BONUS_ROLES if r!='MANTENIMIENTO' and (pr['type']==TYPES[0] or r not in ('GRADING','VACUNADORES'))];dv=DataValidation(type='list',formula1='"'+','.join(allowed)+'"',allow_blank=True);dv.showErrorMessage=True;sh.add_data_validation(dv);dv.add(f'D2:D{max(2,sh.max_row)}')
    else:
        n=len(codes)
        sh.append(['DNI','NOMBRE',*[f'% Lote {c}' for c in codes],*[f'Faltas injustificadas {c}' for c in codes]])
        persons={};saved={(r['dni'],r['lot']):r for r in (pr.get('attendance') or {}).get('rows',[])} if filled else {}
        for r in pr['participants']['rows']:
            v=persons.setdefault(r['dni'],[r['dni'],r['name'],*[0]*n,*[None]*n]);j=pr['lots'].index(r['lot']);v[2+j]+=r['pct']/100
            sr=saved.get((r['dni'],r['lot']),{});v[2+n+j]=sr.get('faltas')
        for d,v in persons.items():
            for j,l in enumerate(pr['lots']):
                if (d,l) in saved:v[2+n+j]=saved[(d,l)]['faltas']
            sh.append(v)
        dv=DataValidation(type='whole',operator='between',formula1=0,formula2=744,allow_blank=True);dv.showErrorMessage=True;sh.add_data_validation(dv);dv.add(f'{get_column_letter(3+n)}2:{get_column_letter(2+2*n)}{max(2,sh.max_row)}')
    sh.freeze_panes='E2' if ispart else 'C2';sh.auto_filter.ref=sh.dimensions
    for sheet in w:
        for c in sheet[1]:c.fill=PatternFill('solid',fgColor='094780');c.font=Font(bold=True,color='FFFFFF');c.alignment=Alignment(wrap_text=True)
        sheet.row_dimensions[1].height=32
        for j in range(1,sheet.max_column+1):sheet.column_dimensions[get_column_letter(j)].width=34 if j==2 else 21
        for row in sheet.iter_rows(min_row=2):
            for c in row:
                if isinstance(c.value,str):c.data_type='s'
                if c.column==1:c.number_format='@'
                if sheet==sh and ((ispart and c.column>=5) or (not ispart and 3<=c.column<=2+len(codes))):c.number_format='0.00%'
                if c.row%2==0:c.fill=PatternFill('solid',fgColor='F1F6FA')
                if sheet==sh and ((ispart and c.column>=4) or (not ispart and c.column>2+len(codes))):
                    c.fill=PatternFill('solid',fgColor='FFF3E8')
    info=w.create_sheet('Instrucciones')
    info.append(['BonoRepro | Cómo completar '+kind])
    info.column_dimensions['A'].width=105
    instructions=(
        ['1. Ingresa solo los DNI de quienes participaron. Nombre y cargo planilla son opcionales; la app los recupera del maestro. No cambies encabezados ni Control.' if blank else '1. Revisa los trabajadores de la planilla seleccionada. No cambies los DNI, nombres, columnas ni la hoja Control.',
         '2. Completa CARGO BONO (columna naranja) con el cargo que corresponde a la evaluación.',
         '3. Escribe la participación como porcentaje de Excel, por ejemplo 75%. Deja en blanco o cero los lotes donde no participó.',
         '4. Guarda el archivo .xlsx y súbelo al mismo expediente.'] if ispart else
        ['1. Revisa los trabajadores y el periodo de evaluación. No cambies los DNI, lotes, encabezados ni la hoja Control.',
         '2. Completa las faltas injustificadas verificadas en las celdas naranjas. Las celdas vacías se interpretan como 0 faltas.',
         '3. Los porcentajes son de referencia. Verifica la asistencia antes de confirmar; las celdas vacías equivalen a cero faltas.',
         '4. Guarda el archivo .xlsx y súbelo al mismo expediente.'])
    for line in instructions:
        info.append([line]);info.cell(info.max_row,1).alignment=Alignment(wrap_text=True);info.row_dimensions[info.max_row].height=32
    info['A1'].fill=PatternFill('solid',fgColor='094780');info['A1'].font=Font(color='FFFFFF',bold=True)
    if not ispart:
        sh.insert_rows(1);n=len(codes)
        for first,last,label in [(3,2+n,'% Participación'),(3+n,2+2*n,'Faltas injustificadas')]:
            sh.merge_cells(start_row=1,start_column=first,end_row=1,end_column=last);c=sh.cell(1,first,label);c.fill=PatternFill('solid',fgColor='DCE8F4');c.font=Font(bold=True,color='094780');c.alignment=Alignment(horizontal='center')
        sh.freeze_panes='C3';sh.auto_filter.ref=f'A2:{get_column_letter(2+2*n)}{sh.max_row}'
        dv.sqref=f'{get_column_letter(3+n)}3:{get_column_letter(2+2*n)}{max(3,sh.max_row)}'
    meta.sheet_state='hidden'
    buf=io.BytesIO();w.save(buf);return buf.getvalue()

def parse_matrix13(blob,kind,pr,s,period='',start='',end=''):
    w=open_xlsx(blob)
    try:
        if 'Control' not in w.sheetnames:raise RuleError('Descarga el formato desde el expediente.')
        meta={r[0]:r[1] for r in w['Control'].iter_rows(max_col=2,values_only=True) if r[0] is not None}
        if meta.get('Formato')=='RT11':return _parse12(blob,kind,pr,s,period,start,end)
        ispart=kind=='Participantes';version=master_latest(s,period)['revision'] if ispart else pr['participants']['revision']
        if not ispart and meta.get('Formato')=='BR30':
            if meta.get('Expediente')!=pr['id'] or meta.get('Version fuente')!=version or meta.get('Tipo')!='Asistencia':raise RuleError('Formato de participantes desactualizado o de otro expediente.')
            meta={'Expediente':pr['id'],'Revision':pr['revision'],'Tipo':kind,'Periodo maestro':period or None,'Version fuente':version,'Inicio':start or None,'Fin':end or None,'Formato':'BR13'}
        if meta!={'Expediente':pr['id'],'Revision':pr['revision'],'Tipo':kind,'Periodo maestro':period or None,'Version fuente':version,'Inicio':start or None,'Fin':end or None,'Formato':'BR13'}:raise RuleError('Formato desactualizado o de otro expediente.')
        codes=[s['lots'][k]['code'] for k in pr['lots']];headers=['DNI','NOMBRE','CARGO PLANILLA','CARGO BONO',*[f'% Lote {c}' for c in codes]] if ispart else ['DNI','NOMBRE',*[f'% Lote {c}' for c in codes],*[f'Faltas injustificadas {c}' for c in codes]]
        it=w[kind].iter_rows();head=[c.value for c in next(it,())]
        if not ispart and '% Participación' in head:head=[c.value for c in next(it,())]
        extra_cargo=not ispart and head==headers+['CARGO BONO']
        if head!=headers and not extra_cargo:raise RuleError('Encabezados modificados.')
        known=master_index(s,period) if ispart else {r['dni'] for r in pr['participants']['rows']};out=[];seen=set();expected={(r['dni'],r['lot']) for r in pr.get('participants',{}).get('rows',[])}
        for i,c in enumerate(it,2):
            if i>1001:raise RuleError('Formato demasiado extenso.')
            vals=[a.value for a in c]
            if not any(v not in (None,'') for v in vals):continue
            if ispart and not any(v not in (None,'') for v in vals[:4]):continue
            d=dni(vals[0],getattr(c[0],'number_format',''),known)
            for j,l in enumerate(pr['lots']):
                if ispart:
                    v=vals[j+4]
                    if v in (None,''):continue
                    if v==0 and any(x not in (None,'',0) for x in vals[4:]):continue
                    pct=dec13(v,'Participación')*100 # Excel porcentaje real: 100% = 1
                    if not 0<=pct<=100:raise RuleError(f'Fila {i}: escribe un porcentaje de 0 a 100% (ej. 75%).')
                    if (d,l) in seen:raise RuleError(f'Fila {i}: DNI/lote duplicado.')
                    role=norm(vals[3]);family=factor_table(pr['type'])
                    if role not in BONUS_FACTORS[family]['ROSS'] or role not in BONUS_FACTORS[family]['COBB']:raise RuleError(f'Fila {i}: cargo sin factor económico definido para este tipo de bono.')
                    seen.add((d,l));out.append({'dni':d,'role':role,'lot':l,'galpon':'','pct':float(pct)})
                else:
                    v=vals[2+len(codes)+j];note='';active=(d,l) in expected
                    if v is None or (isinstance(v,str) and not v.strip()):v=0
                    if d not in known:raise RuleError(f'Fila {i}: DNI ajeno al expediente.')
                    if (d,l) in seen:raise RuleError('DNI/lote duplicado en asistencia.')
                    seen.add((d,l));out.append({'dni':d,'lot':l,'faltas':v,'note':note})
        return out
    finally:w.close()

# Se conserva la lectura de formatos anteriores; los nuevos usan matriz.
xlsx_template=matrix13
parse_template=parse_matrix13

def export_calc13(pr,calc):
    from openpyxl import Workbook
    from openpyxl.styles import Font,PatternFill
    from openpyxl.utils import get_column_letter
    w=Workbook();a=w.active;a.title='Consolidado revisión';lev=pr['type']==TYPES[0];snapshot=lev or any(r.get('model')==RT20 for r in calc['lots']);a.append(['DNI','NOMBRE','BRUTO S/','NETO S/'])
    for r in calc['totals']:a.append([r['dni'],r['name'],r['gross'],r['net']])
    d=w.create_sheet('Distribución');d.append(['DNI','NOMBRE','LOTE','CARGO','BASE','PARTICIPACION','FACTOR CARGO','FALTAS','FACTOR FALTAS','BRUTO','NETO'])
    for r in calc['workers']:
        n=d.max_row+1;d.append([r['dni'],r['name'],r['code'],r['role'],r['base'],r['pct']/100,r['factor'],r['faltas'],r['af'],r['gross'] if snapshot else f'=E{n}*F{n}*G{n}',r['net'] if snapshot else f'=J{n}*I{n}'])
        for j in (6,7,9):d.cell(n,j).number_format='0.00%'
    l=w.create_sheet('Conciliación por lote');l.append(['LOTE','GENETICA','COLUMNA ORIGEN','BASE','ESTADO','OBSERVACIONES','ARCHIVO','SHA256','COLUMNA PAGO'])
    v=w.create_sheet('Variables originales');v.append(['LOTE','FILA EXCEL','VALOR ORIGINAL','RECALCULADO','CAMPO','CELDA','FORMULA ORIGINAL (TEXTO)'])
    par=w.create_sheet('Parámetros y pago');par.append(['LOTE','CELDA / REFERENCIA','CAMPO','VALOR ORIGINAL'])
    for r in calc['lots']:
        l.append([r['code'],r['genetic'],r['column'],r['base'],r['status'],', '.join(r['diffs']),r['source'],r['digest'],(r['payment'] or {}).get('column','')]);
        for field in field_rows144(pr['type'],r,r['calc']):
            v.append([r['code'],field['Celda'][len(r['column']):],field['Valor Excel'],field['Recalculado'],field['Campo'],field['Celda'],field['Fórmula original (texto)']])
        for k,x in r.get('params',{}).items():par.append([r['code'],k,PARAM_FIELDS144.get(k,k),x])
        for k,label in [('column','Columna pago'),('genetic','Genética pago'),('base','Monto base hoja de pago'),('first','Estado pago / primera etapa'),('second','Estado pago segunda etapa'),('total_excel','TOTAL hoja de pago (original)')]:
            par.append([r['code'],'4_Pago',label,(r.get('payment') or {}).get(k)])
    m=w.create_sheet('Matriz por lote');codes=[r['code'] for r in calc['lots']];m.append(['DNI','NOMBRE',*[f'S/ Lote {c}' for c in codes],'TOTAL S/'])
    for r in calc['totals']:
        n=m.max_row+1;cells=[]
        for code in codes:
            refs=[str(j) for j,x in enumerate(calc['workers'],2) if x['dni']==r['dni'] and x['code']==code]
            cells.append(sum(x['net'] for x in calc['workers'] if x['dni']==r['dni'] and x['code']==code) if snapshot else ('='+ '+'.join(f"'Distribución'!K{j}" for j in refs) if refs else 0))
        m.append([r['dni'],r['name'],*cells,r['net'] if snapshot else f'=ROUND(SUM(C{n}:{get_column_letter(2+len(codes))}{n}),2)'])
        for j in range(3,m.max_column+1):m.cell(n,j).number_format='#,##0.00'
    criteria=w.create_sheet('Criterios operativos');criteria.append(['CRITERIO','TRAMO / CARGO','GENÉTICA','VALOR / FACTOR','REFERENCIA'])
    for x,y in (UNIF13 if lev or not snapshot else []):
        criteria.append(['Uniformidad hembras',x,'Todas',float(Decimal(str(y))*3),'CRITERIOS · I23:J26']);criteria.append(['Uniformidad machos',x,'Todas',float(Decimal(str(y))*2),'CRITERIOS · L23:M26'])
    for x,y in ([(0,0),(.96,180)] if lev or not snapshot else []):criteria.append(['Aves entregadas hembras',x,'Todas',y,'CRITERIOS · I28:J29'])
    for x,y in (WEIGHT13 if lev or not snapshot else []):
        criteria.append(['Desviación peso hembras',x,'Todas',float(Decimal(str(y))*Decimal('1.2')),'CRITERIOS · L31:M38']);criteria.append(['Desviación peso machos',x,'Todas',float(Decimal(str(y))*2),'CRITERIOS · N31:O38'])
    for x,y in ([] if lev else HEALTH13):
        criteria.append(['Sanidad producción · etapa 1',x,'Todas',y,'CRITERIOS · C70:D74']);criteria.append(['Sanidad producción · etapa 2',x,'Todas',y,'CRITERIOS · C86:D90'])
    for family,genetics in BONUS_FACTORS.items():
        if lev and family!='Levante' or not lev and snapshot and family!='Producción':continue
        for gen,roles in genetics.items():
            for role,factor in roles.items():criteria.append(['Factor por cargo · '+family,role,gen,factor,'2_Datos'])
    for n in range(7):criteria.append(['Factor faltas',str(n) if n<6 else '6 o más','Todas',absence_factor(n),'2_Datos · AN4:AO10'])
    c=w.create_sheet('Control');c.append(['Expediente',pr['id']]);c.append(['Modelo',calc['lots'][0].get('model',RT13) if calc['lots'] else RT13]);c.append(['Uso','Propuesta de revisión, no autorización de pago']);c.append(['Redondeo','Se mantienen decimales por lote; total por DNI a centavos. Confirmar criterio de planilla.'])
    for sh in w:
        sh.freeze_panes='C2';sh.auto_filter.ref=sh.dimensions
        for cell in sh[1]:cell.fill=PatternFill('solid',fgColor='094780');cell.font=Font(color='FFFFFF',bold=True)
        for j in range(1,sh.max_column+1):sh.column_dimensions[get_column_letter(j)].width=36 if j==2 else 21
        for row in sh.iter_rows(min_row=2):
            for cell in row:
                if isinstance(cell.value,str) and not ((sh==d and cell.column in (10,11)) or (sh==m and cell.column>=3)):cell.data_type='s'
                if sh in (a,d,m) and cell.column==1:cell.number_format='@'
                if (sh==a and cell.column>=3) or (sh==d and cell.column in (5,10,11)):cell.number_format='#,##0.00'
    v.column_dimensions['E'].width=48;v.column_dimensions['G'].width=85;par.column_dimensions['C'].width=45;criteria.column_dimensions['A'].width=40;criteria.column_dimensions['B'].width=31;criteria.column_dimensions['E'].width=32
    if lev:
        matrix_sheet18(w,calc['lots']);add_pay_matrix18(w,calc)
        o=w.create_sheet('Origen Levante');o.append(['LOTE','INDICADOR','FUENTE','VALOR UTILIZADO','VALOR HC GUARDADO'])
        for r in calc['lots']:
            for i,origin in r.get('source_cells',{}).items():o.append([r['code'],LEV18_LABEL.get(int(i),i),origin,r['values'].get(i),r.get('original_values',{}).get(i)])
            if r.get('pivot_cutoff'):o.append([r['code'],'Fecha máxima registrada en tabla dinámica','0_LEV_DIN · fila 53',r['pivot_cutoff'],None])
        for col,width in [('A',18),('B',48),('C',46),('D',25),('E',25)]:o.column_dimensions[col].width=width
        for cell in o[1]:cell.fill=PatternFill('solid',fgColor='094780');cell.font=Font(color='FFFFFF',bold=True)
        for row in o.iter_rows(min_row=2):
            for cell in row:
                if isinstance(cell.value,str):cell.data_type='s'
        o.freeze_panes='C2';w.active=0
    if not lev and any(r.get('model')==RT20 for r in calc['lots']):export_prod20(w,pr,calc)
    extra=[('Resumen del bono',['CONCEPTO','VALOR'],[['Granja',pr['farm']],['Periodo',pr['period']],['Tipo',pr['type']],['Lotes',len(calc['lots'])],['Trabajadores',len(calc['totals'])],['Bruto S/',calc['gross']],['Neto S/',calc['net']]]),
           ('Participación',['DNI','NOMBRE','LOTE','CARGO','PARTICIPACIÓN %'],[[r['dni'],r['name'],r['code'],r['role'],r['pct']/100] for r in calc['workers']]),
           ('Asistencia',['DNI','NOMBRE','LOTE','FALTAS'],[[r['dni'],r['name'],r['code'],r['faltas']] for r in calc['workers']]),
           ('Rectificaciones',['REVISIÓN','DNI','NOMBRE','FECHA','USUARIO','MOTIVO','BONO ANTERIOR','BONO CORREGIDO','DETALLE ANTERIOR','DETALLE CORREGIDO'],[[a['revision'],a['dni'],a['name'],a['at'],a['actor'],a['evidence'],a['worker_before'],a['worker_after'],json.dumps({'participantes':a['participants_before'],'asistencia':a['attendance_before']},ensure_ascii=False),json.dumps({'participantes':a['participants_after'],'asistencia':a['attendance_after']},ensure_ascii=False)] for a in pr.get('rectifications19',[])])]
    for name,headers,rows in extra:
        sh=w.create_sheet(name);sh.append(headers)
        for row in rows:sh.append(row)
        for cell in sh[1]:cell.fill=PatternFill('solid',fgColor='094780');cell.font=Font(color='FFFFFF',bold=True)
        for row in sh.iter_rows(min_row=2):
            for cell in row:
                if isinstance(cell.value,str):cell.data_type='s'
            if name=='Participación':row[4].number_format='0.00%'
        for j in range(1,sh.max_column+1):sh.column_dimensions[get_column_letter(j)].width=36 if j==2 else 24
        sh.freeze_panes='C2';sh.auto_filter.ref=sh.dimensions
    buf=io.BytesIO();w.save(buf);return buf.getvalue()


# ---------- V1.4: administración, aprobaciones y bandeja de correos ----------
import smtplib, ssl, html as _html
from email.message import EmailMessage
from urllib.parse import urlencode, quote, urlsplit
from urllib.request import Request, urlopen

_event13=event

def event(kind,entity,rev,u,farm,payload,eid=None):
    # Only new operations generate notices; replay of V1.3 never floods mail.
    if kind in ('PROCESS_CREATE','COMPLETE','OBSERVE','REOPEN','CANCEL','NOT_APPLICABLE','APPROVAL14','PROCESS_ARCHIVE14'):
        payload={**payload,'notify14':True,'mail146':True}
    if kind=='LOT_BATCH15' and payload.get('process'):payload={**payload,'mail146':True}
    return _event13(kind,entity,rev,u,farm,payload,eid)

_apply14_prev=apply

def calc_identity14(pr):
    calc=pr.get('calc13')
    if not calc or calc.get('version')!=RT13:raise RuleError('Se requiere un cálculo RT13 conciliado. Coordinación debe devolver la etapa de cálculo.')
    return hashlib.sha256(json.dumps(calc,sort_keys=True,ensure_ascii=False,separators=(',',':')).encode()).hexdigest()

def approval_ready14(s,pr,step):
    if pr['status']!='En gestión' or len(pr['done'])!=step or step not in (5,6,7,8):raise RuleError('Actividad fuera de secuencia.')
    identity=calc_identity14(pr);calc=calculate13(s,pr,pr['calc13']['records'])
    if calc['blocked'] or calc['net']!=pr['calc13']['net']:raise RuleError('El cálculo no está conciliado.')
    for i in range(5,step):
        a=pr.get('approvals14',{}).get(str(i),{})
        if a.get('digest')!=identity or a.get('revision') is None:raise RuleError('Falta una aprobación digital vigente. Coordinación debe devolver la actividad de validación correspondiente.')
    return identity,calc['net']

def notice14(s,e,p):
    kind=e['event_type'];pr=s['processes'].get(e['entity_id']) or s.get('archived_processes14',{}).get(e['entity_id'])
    if not pr:return
    if kind in ('OBSERVE','CANCEL','NOT_APPLICABLE','PROCESS_ARCHIVE14'):role='coordinador_cg'
    elif pr['status']=='En gestión':role=STEPS[len(pr['done'])][2]
    else:role='coordinador_cg'
    action={'PROCESS_CREATE':'Expediente creado','COMPLETE':'Actividad completada','APPROVAL14':'Actividad validada','OBSERVE':'Actividad observada','REOPEN':'Actividad devuelta','CANCEL':'Expediente cancelado','NOT_APPLICABLE':'Bono no aplicable','PROCESS_ARCHIVE14':'Expediente retirado'}[kind]
    step=p.get('step');activity=STEPS[step][1] if isinstance(step,int) and 0<=step<9 else ''
    if kind=='APPROVAL14' and step==8:action='Pago registrado'
    nid=e['event_id'];s['notices14'][nid]={'id':nid,'pid':pr['id'],'farm':pr['farm'],'period':pr['period'],'type':pr['type'],'role':role,'action':action,'activity':activity,'next':STEPS[len(pr['done'])][1] if pr['status']=='En gestión' else 'Proceso cerrado','due':due(pr['period'],len(pr['done'])).isoformat() if pr['status']=='En gestión' else '', 'lots':[s['lots'].get(l,s.get('archived_lots14',{}).get(l,{})).get('code','') for l in pr['lots']], 'created':e['timestamp'],'state':'Pendiente','revision':0,'attempts':0,'actor':e['actor']}

def apply(s,e):
    s.setdefault('archived_lots14',{});s.setdefault('archived_processes14',{});s.setdefault('notices14',{})
    p=json.loads(e['payload_json']);kind=e['event_type'];key=e['entity_id'];farm=e['farm'];role=e['role'];rev=e['revision']
    if kind in ('LOT_ARCHIVE14','PROCESS_ARCHIVE14'):
        if role!='admin' or not e['actor'] or farm not in FARMS:raise RuleError('Solo administración puede retirar registros.')
        target=s['lots'] if kind=='LOT_ARCHIVE14' else s['processes'];obj=target.get(key)
        if not obj or obj['farm']!=farm or rev!=obj['revision']+1:raise RuleError('Registro desactualizado.')
        why=clean(p.get('evidence'),'Motivo',500)
        if kind=='LOT_ARCHIVE14' and any(key in pr['lots'] for pr in s['processes'].values()):raise RuleError('El lote tiene expedientes asociados. Retira primero los expedientes de prueba que correspondan.')
        if kind=='PROCESS_ARCHIVE14' and (obj['status'] in ('Pagado registrado','No aplica') or len(obj['done'])>=8 or any(d['step']>=7 for d in obj['done']) or any(x['entity_id']==key and x['event_type'] in ('COMPLETE','APPROVAL14') and json.loads(x['payload_json']).get('step',-1)>=7 for x in s['events'])):raise RuleError('No se permite retirar un expediente aprobado, pagado o cerrado sin aplicación.')
        obj={**obj,'revision':rev,'archived14':{'actor':e['actor'],'at':e['timestamp'],'evidence':why}}
        if kind=='PROCESS_ARCHIVE14':obj['status']='Retirado';s['archived_processes14'][key]=obj
        else:s['archived_lots14'][key]=obj
        del target[key]
        # Pending obsolete notices must not be dispatched after archival.
        for n in s['notices14'].values():
            if kind=='PROCESS_ARCHIVE14' and n['pid']==key and n['state']=='Pendiente':n['state']='Cancelado';n['revision']+=1
    elif kind=='APPROVAL14':
        pr=s['processes'].get(key);step=p['step']
        if not pr or pr['farm']!=farm or rev!=pr['revision']+1 or type(step) is not int or step not in (5,6,7,8) or role not in ('admin',STEPS[step][2]):raise RuleError('Aprobación fuera de ámbito o revisión.')
        digest,net=approval_ready14(s,pr,step)
        if digest!=p['digest'] or net!=p['net']:raise RuleError('La propuesta cambió.')
        _apply14_prev(s,{**e,'event_type':'COMPLETE','payload_json':json.dumps({'step':step,'evidence':p['evidence']},ensure_ascii=False)})
        pr.setdefault('approvals14',{})[str(step)]={'actor':e['actor'],'at':e['timestamp'],'revision':rev,'digest':digest,'net':net,'evidence':p['evidence'],'role':role,'responsible_role':STEPS[step][2]}
    elif kind in ('MAIL_CLAIM14','MAIL_RESULT14','MAIL_RETRY14'):
        n=s['notices14'].get(key)
        if not n or n['farm']!=farm or rev!=n['revision']+1 or not e['actor'] or role not in ROLES:raise RuleError('Notificación desactualizada.')
        if kind=='MAIL_CLAIM14':
            if n['state']!='Pendiente':raise RuleError('El aviso ya fue gestionado.')
            if not p.get('recipients') or any(not email14_valid(x) for x in p['recipients']):raise RuleError('Destinatarios inválidos.')
            n.update(state='En envío',attempts=n['attempts']+1,claim=e['event_id'],recipients=p['recipients'],claimed_at=e['timestamp'])
        elif kind=='MAIL_RESULT14':
            if n['state']!='En envío' or p.get('claim')!=n.get('claim') or p.get('result') not in ('Aceptado','Rechazado','Incierto'):raise RuleError('Resultado de correo inválido.')
            n.update(state=p['result'],detail=clean(p['evidence'],'Resultado',250),finished_at=e['timestamp'])
        else:
            if role!='admin' or n['state'] not in ('Rechazado','Incierto','En envío'):raise RuleError('Solo administración puede reabrir un envío fallido.')
            # An in-flight send cannot be reopened while the SMTP call may be running.
            if n['state']=='En envío' and (dt.datetime.fromisoformat(e['timestamp'])-dt.datetime.fromisoformat(n['claimed_at'])).total_seconds()<600:raise RuleError('Espera 10 minutos y verifica el envío antes de reintentar.')
            n.update(state='Pendiente',detail=clean(p['evidence'],'Sustento',250))
        n['revision']=rev;return
    else:
        _apply14_prev(s,e)
        if kind=='REOPEN':
            pr=s['processes'][key];pr['approvals14']={k:a for k,a in pr.get('approvals14',{}).items() if int(k)<p['step']}
        # Supersede pending notices for an earlier activity when a new transition occurs.
        if kind in ('REOPEN','CANCEL','NOT_APPLICABLE'):
            for n in s['notices14'].values():
                if n['pid']==key and n['state']=='Pendiente':n['state']='Cancelado';n['revision']+=1
    if p.get('notify14') or ('packed13' in p and kind=='COMPLETE'):
        # For compressed payloads inspect marker, not legacy compressed events.
        if 'packed13' in p:
            dec=zlib.decompressobj();raw=dec.decompress(base64.b64decode(p['packed13'],validate=True),2_000_001);p=json.loads(raw)
        if p.get('notify14'):notice14(s,e,p)

_Service14_prev=Service
class Service(_Service14_prev):
    def archive14(self,key,expected,kind,why):
        if self.user['role']!='admin' or kind not in ('LOT_ARCHIVE14','PROCESS_ARCHIVE14'):raise RuleError('Solo administración puede retirar registros.')
        why=clean(why,'Motivo',500)
        live='lots' if kind=='LOT_ARCHIVE14' else 'processes'
        archived='archived_lots14' if kind=='LOT_ARCHIVE14' else 'archived_processes14'
        def build(s):
            obj=s[live].get(key)
            if not obj:
                if key in s.get(archived,{}):raise RuleError('Este registro ya fue retirado. Actualiza la vista; su auditoría se conserva.')
                raise RuleError('No se encontró el registro. Actualiza la vista.')
            if obj['revision']!=expected:raise RuleError('El registro cambió. Actualiza la vista antes de retirarlo.')
            allow(self.user,obj['farm'],'admin')
            return event(kind,key,expected+1,self.user,obj['farm'],{'evidence':why})
        try:return self.store.commit(build)
        except RuleError:raise
        except Exception:
            # A confirmed retirement can be recovered from the existing journal,
            # not by appending it again. Match actor, revision and reason.
            try:
                state=self.state();obj=state.get(archived,{}).get(key)
                if obj and key not in state[live] and obj['revision']==expected+1:
                    allow(self.user,obj['farm'],'admin')
                    for e in reversed(state['events']):
                        if e['entity_id']==key and e['event_type']==kind and e['revision']==expected+1 and e['actor']==self.user['login'] and json.loads(e['payload_json']).get('evidence')==why:return e
            except Exception:pass
            raise
    def approve14(self,pid,expected,step,why,pay_date=None,pay_amount=None):
        def build(s):
            pr=checked_process(s,pid,expected,step,self.user);identity,net=approval_ready14(s,pr,step)
            if step==8:
                if not isinstance(pay_date,dt.date) or pay_date>now().date():raise RuleError('Indica una fecha efectiva de pago válida.')
                if pay_amount is None or Decimal(str(pay_amount)).quantize(Decimal('.01'))!=Decimal(str(net)).quantize(Decimal('.01')):raise RuleError('El pago parcial no permite cerrar el expediente.')
                why40=f'Fecha efectiva: {pay_date.isoformat()} | '+str(why or 'Pago íntegro confirmado por Gestión Humana.')
            else:why40=why
            return event('APPROVAL14',pid,expected+1,self.user,pr['farm'],{'step':step,'evidence':clean(why40,'Constancia / sustento',500),'digest':identity,'net':net})
        return self.store.commit(build)
    def change(self,pid,expected,kind,evidence,step=None):
        if kind=='COMPLETE':raise RuleError('Confirma la actividad mediante su formulario específico.')
        if kind not in ('OBSERVE','REOPEN','CANCEL','NOT_APPLICABLE'):raise RuleError('Acción inválida.')
        return super().change(pid,expected,kind,evidence,step)
    def submit_external_tool(self,*args,**kwargs):raise RuleError('Para nuevas aprobaciones se requiere el cálculo conciliado dentro de BonoRepro.')
    def mail_event14(self,nid,expected,kind,payload,admin_only=False):
        def build(s):
            n=s['notices14'].get(nid)
            if not n or n['revision']!=expected:raise RuleError('Aviso desactualizado.')
            if admin_only or kind=='MAIL_RETRY14':allow(self.user,n['farm'],'admin')
            elif not scope(self.user,n['farm']):raise RuleError('Aviso fuera de ámbito.')
            return event(kind,nid,expected+1,self.user,n['farm'],payload)
        return self.store.commit(build)

def email14_valid(v):return isinstance(v,str) and bool(re.fullmatch(r'[A-Za-z0-9.!#$%&\'*+/=?^_`{|}~-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}',v)) and len(v)<=254

TEST_EMAIL146='humbertoatoche@donpollo.pe'
OFFICIAL_BASE146=(TEST_EMAIL146,'galapi@donpollo.pe','gustavodulanto@donpollo.pe','oswaldoferre@donpollo.pe','manuelhonorio@donpollo.pe','dianaflores@donpollo.pe')
MAIL_MODES146={'prueba':'Prueba','oficial':'Oficial'}

def policy_values146(mode,extras):
    if mode not in MAIL_MODES146:raise RuleError('Selecciona un modo de correo válido.')
    if isinstance(extras,str):extras=[v for v in re.split(r'[,;\s]+',extras.strip()) if v]
    if not isinstance(extras,(list,tuple)):raise RuleError('Lista de correos inválida.')
    if len(extras)>100:raise RuleError('Máximo 100 destinatarios adicionales.')
    out=[]
    for v in extras:
        if not isinstance(v,str):raise RuleError('Correo inválido.')
        v=v.strip().lower()
        if not email14_valid(v) or v.rsplit('@',1)[1]!='donpollo.pe':raise RuleError('Ingresa correos corporativos válidos (@donpollo.pe).')
        if v not in OFFICIAL_BASE146 and v not in out:out.append(v)
    return {'mode':mode,'extras':out}

def mail_policy146(s):
    return s.get('mail_settings146',{'mode':'prueba','extras':[],'revision':0})

def snapshot_delivery146(policy):
    values=policy_values146(policy['mode'],policy['extras'])
    return {'mode':values['mode'],'recipients':[TEST_EMAIL146] if values['mode']=='prueba' else [*OFFICIAL_BASE146,*values['extras']], 'config_revision':policy.get('revision',0)}

def notice_delivery146(n):
    # Older pending notices can only be sent as a test. No retroactive official recipients.
    return n.get('delivery146') or snapshot_delivery146({'mode':'prueba','extras':[]})

def route14(cfg,n):
    d=notice_delivery146(n)
    recipients=d['recipients']
    if not recipients or any(not email14_valid(v) for v in recipients):raise RuleError('Destinatarios inválidos.')
    return list(recipients)

def mail_date146(v,include_hour=False):
    if not v:return '—'
    try:
        d=dt.datetime.fromisoformat(v)
        if d.tzinfo:d=d.astimezone(TZ)
        return d.strftime('%d/%m/%Y %H:%M' if include_hour else '%d/%m/%Y')
    except (ValueError,TypeError):return '—'

def mail_period146(v):
    months=('enero','febrero','marzo','abril','mayo','junio','julio','agosto','setiembre','octubre','noviembre','diciembre')
    try:
        y,m=map(int,period_ok(v).split('-'));return months[m-1].capitalize()+' '+str(y)
    except (RuleError,ValueError,IndexError):return str(v)

def friendly_filename(p,label):
    y,m=p['period'].split('-'); month=('Ene','Feb','Mar','Abr','May','Jun','Jul','Ago','Sep','Oct','Nov','Dic')[int(m)-1]
    safe=lambda v:re.sub(r'[^A-Za-z0-9]+','_',norm(v)).strip('_')
    return f"{label}_{safe(p['farm'])}_{safe(p['type'])}_{month}{y}.xlsx"

def edited_recipients(raw,mode):
    addresses=list(dict.fromkeys(x.lower() for x in re.split(r'[,;\s]+',raw.strip()) if x))
    if not addresses or len(addresses)>100 or any(not email14_valid(x) or not x.endswith('@donpollo.pe') for x in addresses):raise RuleError('Ingresa destinatarios corporativos válidos.')
    return addresses

def edited_cc(raw,recipients):
    if not raw.strip():return []
    return [a for a in edited_recipients(raw,'oficial') if a not in recipients]

def executive_intro195(n, codes=None):
    stage='cierre de Levante' if n['type']==TYPES[0] else str(n['type'])
    lot_names=', '.join(str(c) for c in (codes if codes is not None else n.get('lots',[])))
    return f'{greeting26()},\n\nSolicitamos la aprobación del bono correspondiente al {stage}, lotes {lot_names}, con validación de Producción y conformidad de Control de Gestión. El importe y los beneficiarios se detallan a continuación para su aprobación.'

def closure_notice23(n):
    return n.get('activity')==STEPS[0][1] and n.get('action') in ('Actividad completada','Actividad validada')

def closure_intro23(n):
    return f"{greeting26()},\n\nConfirmamos el cierre de los lotes correspondientes a {n['type']} de la granja {n['farm']}, dando inicio al proceso de gestión del bono de reproductoras."

def closure_subject23(n):
    stage={TYPES[1]:'Producción I',TYPES[2]:'Producción II'}.get(n['type'],n['type'])
    return f"Cierre de lotes confirmado | {n['farm']} | {stage} | {mail_period146(n['period'])}"

def enabled_notice28(n):
    return n.get('activity')==STEPS[1][1] and n.get('action') in ('Actividad completada','Actividad validada')

def enabled_intro28(n):
    return f"{greeting26()},\n\nHemos habilitado los lotes correspondientes a {n['type']} de la granja {n['farm']} para continuar con el proceso de gestión del bono de reproductoras."

def enabled_subject28(n):
    stage={TYPES[1]:'Producción I',TYPES[2]:'Producción II'}.get(n['type'],n['type'])
    return f"Lotes habilitados para bonos | {n['farm']} | {stage} | {mail_period146(n['period'])}"

def participants_notice30(n):
    return n.get('activity')==STEPS[2][1] and n.get('action') in ('Actividad completada','Actividad validada','Rectificación registrada')

def participants_subject30(n):
    return f"Participantes confirmados | {n['farm']} | {n['type']} | {mail_period146(n['period'])}"

def participants_intro30(n):
    return f"{greeting26()},\n\nHemos concluido el registro de participantes y sus porcentajes de participación por lote de {n['farm']}. Adjuntamos la relación consolidada del personal para continuar con la validación de asistencia."

def participants_package30(state,n,user):
    from openpyxl import load_workbook
    from openpyxl.styles import Protection, Font, PatternFill
    pr=state['processes'].get(n['pid'])
    if not pr or not can_act(user,pr['farm'],STEPS[2][2]):raise RuleError('Sin permiso para adjuntar participantes.')
    if len(pr['done'])!=2 or (pr.get('pending_close') or {}).get('notice')!=n['id']:raise RuleError('El aviso no corresponde a los participantes vigentes.')
    source=pr.get('participants')
    if not source:raise RuleError('Confirma los participantes primero.')
    rows=source['rows'];codes=[state['lots'][k]['code'] for k in pr['lots']]
    w=load_workbook(io.BytesIO(matrix13('Asistencia',pr,state)))
    sh=w['Asistencia'];meta=w['Control'];roles={}
    for r in rows:roles.setdefault(r['dni'],set()).add(r['role'])
    for row in meta:
        if row[0].value=='Formato':row[1].value='BR30'
    j=sh.max_column+1;sh.cell(2,j,'CARGO BONO');sh.cell(2,j).font=Font(bold=True,color='FFFFFF');sh.cell(2,j).fill=PatternFill('solid',fgColor='094780')
    from openpyxl.utils import get_column_letter
    sh.column_dimensions[get_column_letter(j)].width=35
    for i in range(3,sh.max_row+1):
        sh.cell(i,j,', '.join(sorted(roles.get(sh.cell(i,1).value,set())))).data_type='s'
        for col in range(3+len(codes),3+2*len(codes)):sh.cell(i,col).protection=Protection(locked=False)
    sh.protection.sheet=True;sh.protection.autoFilter=False
    w['Instrucciones'].append(['Selecciona el periodo de evaluación correcto en BonoRepro antes de importar. Este archivo conserva la versión de participantes confirmada.'])
    buf=io.BytesIO();w.save(buf);w.close();blob=buf.getvalue()
    if len(blob)>2_000_000:raise RuleError('El Excel supera el límite de 2 MB.')
    summary={'count':len(roles),'by_lot':[(c,len({r['dni'] for r in rows if r['lot']==k and r['pct']>0})) for k,c in zip(pr['lots'],codes)]}
    return [(friendly_filename(pr,'Participantes_Asistencia'),blob)],summary

def attendance_notice32(n):
    return n.get('activity')==STEPS[3][1] and n.get('action') in ('Actividad completada','Actividad validada','Rectificación registrada')

def attendance_subject32(n):
    return f"Asistencia confirmada | {n['farm']} | {n['type']} | {mail_period146(n['period'])}"

def attendance_intro32(n):
    return f"{greeting26()},\n\nHemos concluido la validación de asistencia del personal participante en el bono de reproductoras de {n['farm']}. Adjuntamos el consolidado de asistencia y faltas injustificadas para continuar con el cálculo del bono."

def attendance_package32(state,n,user):
    from openpyxl import load_workbook
    from openpyxl.styles import Font, PatternFill, Alignment
    from openpyxl.utils import get_column_letter
    pr=state['processes'].get(n['pid'])
    if not pr or not can_act(user,pr['farm'],STEPS[3][2]):raise RuleError('Sin permiso para adjuntar asistencia.')
    if len(pr['done'])!=3 or (pr.get('pending_close') or {}).get('notice')!=n['id']:raise RuleError('El aviso no corresponde a la asistencia vigente.')
    a=pr.get('attendance'); participants=pr.get('participants')
    if not a or not participants:raise RuleError('Confirma la asistencia primero.')
    rows=participants['rows']; saved={(r['dni'],r['lot']):r['faltas'] for r in a['rows']}
    if any((r['dni'],r['lot']) not in saved for r in rows):raise RuleError('Asistencia incompleta.')
    people={r['dni'] for r in rows}; active={(r['dni'],r['lot']) for r in rows if r['pct']>0}
    affected={d for d,l in active if saved[d,l]>0}; by=[]
    for k in pr['lots']:
        ds={d for d,l in active if l==k};by.append((state['lots'][k]['code'],len(ds),sum(saved[d,k]>0 for d in ds),sum(saved[d,k] for d in ds)))
    x={'count':len(people),'with':len(affected),'without':len(people-affected),'total':sum(r[3] for r in by),'by_lot':by,'start':a['start'],'end':a['end']}
    w=load_workbook(io.BytesIO(matrix13('Asistencia',pr,state,start=a['start'],end=a['end'],filled=True)))
    sh=w['Asistencia'];sh.title='Detalle de asistencia';j=sh.max_column+1;sh.cell(2,j,'CARGO BONO');roles={}
    for r in rows:roles.setdefault(r['dni'],set()).add(r['role'])
    for i in range(3,sh.max_row+1):
        sh.cell(i,j,', '.join(sorted(roles.get(sh.cell(i,1).value,set())))).data_type='s'
        for col in range(3+len(by),3+2*len(by)):
            c=sh.cell(i,col)
            if c.value is None:c.value=0
            if c.value>0:c.fill=PatternFill('solid',fgColor='FFF0DF');c.font=Font(bold=True,color='A65A16')
    sh.column_dimensions[get_column_letter(j)].width=35;sh.auto_filter.ref=f'A2:{get_column_letter(j)}{sh.max_row}'
    sh.cell(2,j).fill=PatternFill('solid',fgColor='094780');sh.cell(2,j).font=Font(bold=True,color='FFFFFF')
    for name in list(w.sheetnames):
        if name!=sh.title:del w[name]
    sm=w.create_sheet('Resumen de asistencia',0);sm.append(['Indicador','Resultado']);
    for r in [('Trabajadores únicos',x['count']),('Sin faltas en lotes con participación',x['without']),('Con faltas',x['with']),('Faltas por lote',x['total']),('Lotes',len(by)),('Inicio',a['start']),('Fin',a['end'])]:sm.append(r)
    sm.append([]);sm.append(['Lote','Participantes','Con faltas','Faltas']);
    for r in by:sm.append(r)
    for i in (1,10):
        for c in sm[i]:c.fill=PatternFill('solid',fgColor='094780');c.font=Font(bold=True,color='FFFFFF')
    sm.column_dimensions['A'].width=45
    for c in 'BCD':sm.column_dimensions[c].width=20
    sm.freeze_panes='B2';buf=io.BytesIO();w.save(buf);w.close();blob=buf.getvalue()
    if len(blob)>2_000_000:raise RuleError('El Excel supera el límite de 2 MB.')
    return [(friendly_filename(pr,'Asistencia_Validada'),blob)],x

def uniform_mail34(markup):
    """Inline typography for data tables; leave nested presentation bars intact."""
    from html.parser import HTMLParser
    class Tables(HTMLParser):
        def __init__(self):
            super().__init__(convert_charrefs=False)
            self.stack=[];self.tables=[];self.cells=[]
            self.offsets=[0]
            for line in markup.splitlines(keepends=True):self.offsets.append(self.offsets[-1]+len(line))
        def handle_starttag(self,tag,attrs):
            line,col=self.getpos();start=self.offsets[line-1]+col
            raw=self.get_starttag_text()
            if tag=='table':
                table={'data':False};self.tables.append(table);self.stack.append(table)
            elif tag in ('td','th') and self.stack:
                table=self.stack[-1]
                if tag=='th':table['data']=True
                self.cells.append((start,raw,table,tag))
        def handle_endtag(self,tag):
            if tag=='table' and self.stack:self.stack.pop()
    parser=Tables();parser.feed(markup)
    for start,raw,table,tag in reversed(parser.cells):
        if not table['data']:continue
        def style(match):
            quote,old=match.group(1),match.group(2)
            old=re.sub(r'(?:^|;)\s*(?:font-size|font-family|line-height|padding)\s*:[^;]*','',old,flags=re.I).strip('; ')
            return 'style='+quote+old+(';' if old else '')+rules+quote
        rules='font-family:Arial,Helvetica,sans-serif;font-size:13px;line-height:18px;padding:8px 7px'
        pattern=r"style\s*=\s*([\"'])(.*?)\1"
        new,n=re.subn(pattern,style,raw,count=1,flags=re.I|re.S)
        if not n:new=raw[:-1]+' style="'+rules+'">'
        markup=markup[:start]+new+markup[start+len(raw):]
    return markup

def uniform_mail40(markup):
    from html.parser import HTMLParser
    class Typography(HTMLParser):
        def __init__(self):
            super().__init__(convert_charrefs=False);self.edits=[];self.offsets=[0]
            for line in markup.splitlines(keepends=True):self.offsets.append(self.offsets[-1]+len(line))
        def handle_starttag(self,tag,attrs):
            if tag not in ('body','td','th','p','div','span','small','h1','h2','h3','h4','a','b','strong'):return
            d=dict(attrs);old=d.get('style') or '';raw=self.get_starttag_text();line,col=self.getpos();start=self.offsets[line-1]+col
            m=re.search(r'font-size\s*:\s*(\d+(?:\.\d+)?)px',old,re.I)
            size=float(m.group(1)) if m else None
            if size is not None and size<=4:return
            if tag=='td' and d.get('height') and str(d['height']).isdigit() and int(d['height'])<=12:return
            if tag in ('b','strong','span','a','div') and size is None:return
            target=22 if tag in ('h1','h2') or (size is not None and size>=20) else 16 if tag in ('h3','h4') or (size is not None and size>=16) else 12 if tag=='small' or (size is not None and size<=12 and tag not in ('td','th')) else 14
            if 'mso-line-height-rule:exactly' in old:return
            if tag in ('td','th') and size is None and tag=='td':return
            old=re.sub(r'(?:^|;)\s*(?:font-size|font-family|line-height)\s*:[^;]*','',old,flags=re.I).strip('; ')
            rules=f'font-family:Arial,Helvetica,sans-serif;font-size:{target}px;line-height:{target+5}px'
            style=old+(';' if old else '')+rules
            new,n=re.subn(r"style\s*=\s*([\"'])(.*?)\1",lambda m:'style='+m.group(1)+style+m.group(1),raw,count=1,flags=re.I|re.S)
            if not n:new=raw[:-1]+' style="'+style+'">'
            self.edits.append((start,raw,new))
    parser=Typography();parser.feed(markup)
    for start,raw,new in reversed(parser.edits):markup=markup[:start]+new+markup[start+len(raw):]
    return markup

def message14(cfg,n,recipients):
    footer27='<tr><td bgcolor="#ED701B" height="3" style="padding:0;height:3px;font-size:1px;line-height:3px;mso-line-height-rule:exactly">&nbsp;</td></tr><tr><td align="center" bgcolor="#EAF1F7" style="background-color:#EAF1F7;padding:0;font-family:Arial,Helvetica,sans-serif;text-align:center"><table role="presentation" width="100%" cellpadding="0" cellspacing="0" border="0"><tr><td align="center" style="padding:10px 12px 0;font-family:Arial,Helvetica,sans-serif;font-size:14px;font-weight:bold;color:#094780;line-height:18px;mso-line-height-rule:exactly">BonoRepro · Grupo Don Pollo</td></tr><tr><td align="center" style="padding:0 12px;font-family:Arial,Helvetica,sans-serif;font-size:11px;color:#52677A;line-height:15px;mso-line-height-rule:exactly">Una solución digital de la Gerencia de Planeamiento Estratégico</td></tr><tr><td align="center" style="padding:0 12px 10px;font-family:Arial,Helvetica,sans-serif;font-size:11px;color:#52677A;line-height:15px;mso-line-height-rule:exactly">Automatización · Gestión · Trazabilidad</td></tr></table></td></tr>'
    sender=cfg.get('sender','');url='https://bonorepro-4s7fylywqbewknuzyzpbgt.streamlit.app/#linea-de-tiempo-de-bonos'
    if not email14_valid(sender):raise RuleError('Remitente inválido.')
    if list(recipients)!=route14(cfg,n):raise RuleError('La lista de destinatarios no coincide con el modo guardado.')
    if url and (urlsplit(url).scheme!='https' or not urlsplit(url).netloc or urlsplit(url).username):raise RuleError('app_url debe ser HTTPS.')
    h=lambda x:_html.escape(str(x or '—'),quote=True)
    mode=notice_delivery146(n)['mode'];is_test=mode=='prueba';is_sample=n.get('sample146',False)
    prefix='[PRUEBA] ' if is_test else ''
    subject=prefix+(n.get('custom_subject') or f"BonoRepro | {n['action']} | {n['farm']} | {n['period']}")
    period=mail_period146(n['period']);completed=n.get('completed146')
    progress=f'{completed}/9' if isinstance(completed,int) and 0<=completed<=9 else '—'
    pct=f'{round(completed/9*100)}%' if isinstance(completed,int) and 0<=completed<=9 else '—'
    actual=n.get('activity') or n['action'];closed=n.get('next')=='Proceso cerrado'
    # Signature follows the completed activity, not the next recipient.
    areas=('Gerencia de Producción','Gerencia de Planeamiento Estratégico','Gerencia de Producción','Gerencia de Gestión Humana','Gerencia de Planeamiento Estratégico','Gerencia de Producción','Gerencia de Planeamiento Estratégico','Gerencia General','Gerencia de Gestión Humana')
    signature=next((areas[i] for i,step in enumerate(STEPS) if step[1]==actual),'Gerencia de Planeamiento Estratégico')
    subarea='Área de Reproductoras' if actual in (STEPS[0][1],STEPS[5][1]) else ''
    signature_html=h(signature)+('<br>'+h(subarea) if subarea else '')
    signature_text=signature+('\n'+subarea if subarea else '')
    status=n.get('process_status146') or ('Cerrado' if closed else 'En gestión')
    next_name='Sin actividades pendientes' if closed else n['next']
    responsible='—' if closed else ROLES[n['role']]
    # Observations/reopens are addressed to the next operational owner in the transition snapshot.
    if not closed and n.get('next_role146') in ROLES:responsible=ROLES[n['next_role146']]
    when=mail_date146(n['created'],True);planned=mail_date146(n.get('due'))
    if n.get('action')=='Actividad observada':status='Observado'
    mail_moment=now()
    salute=greeting26(mail_moment)
    intro='Se registró una actividad del proceso de bonos de reproductoras. A continuación, el estado del expediente y el siguiente paso.'
    if is_sample:intro='Este mensaje utiliza datos ficticios para validar el formato y el envío de BonoRepro. No corresponde a una aprobación ni a un pago real.'
    elif is_test:intro='Este aviso de prueba corresponde a una actividad registrada en BonoRepro. No constituye una notificación oficial.'
    elif closed:intro='Se registró el cierre de un expediente de bonos de reproductoras. A continuación, el estado registrado en la plataforma.'
    if calculation_notice191(n) and n.get('attachments'):intro+=' Se adjunta el Excel completo del cálculo del bono para su revisión y validación.'
    if actual==STEPS[5][1] and n.get('action') in ('Actividad observada','Actividad devuelta'):intro='Hemos registrado observaciones al cálculo del bono. El expediente requiere revisión antes de continuar; no existe validación favorable ni autorización de pago.'
    if n.get('custom_note'):intro+=' '+n['custom_note']
    fields=[('Granja',n['farm']),('Periodo',period),('Tipo de bono',n['type']),('Lotes',', '.join(n['lots'])),('Actividad registrada',actual),('Registrado por',n.get('actor','—')),('Fecha de registro',when),('Expediente',n['pid'])]
    rows=[]
    for i,(label,value) in enumerate(fields):
        bg='#FFFFFF' if i%2==0 else '#F7FAFD'
        rows.append(f'<tr><td width="32%" valign="top" bgcolor="{bg}" style="padding:9px 12px;border-bottom:1px solid #E6EDF5;font-size:13px;color:#19385E;font-weight:700;text-align:left">{h(label)}</td><td width="68%" valign="top" bgcolor="{bg}" style="padding:9px 12px;border-bottom:1px solid #E6EDF5;font-size:13px;color:#263B52;text-align:left;word-break:break-word;overflow-wrap:anywhere">{h(value)}</td></tr>')
    def card(title,value,note,tint='#094780'):
        return (f'<td width="33%" valign="top" bgcolor="#F7FAFD" style="border:1px solid #DFE8F2;background-color:#F7FAFD;padding:12px 10px;text-align:left">'
                f'<div style="font-size:11px;font-weight:700;color:#688099">{h(title)}</div>'
                f'<div style="font-size:22px;line-height:28px;font-weight:800;color:{tint};margin:7px 0">{h(value)}</div>'
                f'<div style="font-size:11px;line-height:15px;color:#738A9E">{h(note)}</div></td>')
    cards=card('Actividades realizadas',progress,'Secuencia de 9 actividades')+card('Avance',pct,'Del expediente','#12846B')+card('Lotes',str(len(n['lots'])),'Incluidos en el bono')
    banner=("<tr><td bgcolor='#FFF2E2' style='background-color:#FFF2E2;padding:10px 12px;color:#96531B;font-weight:700;font-size:13px;text-align:left'>ENVÍO DE PRUEBA · Destinatarios de prueba seleccionados"+(" · Datos ficticios" if is_sample else "")+"</td></tr>" if is_test else "")
    next_block=(f'<b>Estado:</b> {h(status)}.<br><b>Siguiente actividad:</b> {h(next_name)}' + (f'<br><b>Responsable:</b> {h(responsible)} &nbsp;·&nbsp; <b>Fecha prevista:</b> {h(planned)}' if not closed else ''))
    link=f'<table role="presentation" align="center" cellpadding="0" cellspacing="0" style="margin:20px auto"><tr><td bgcolor="#094780" style="background-color:#094780;padding:12px 18px;text-align:center"><a href="{h(url)}" style="font-size:13px;font-weight:700;color:#FFFFFF;text-decoration:none">Acceder a BonoRepro</a></td></tr></table>'
    operational28=actual in tuple(step[1] for step in STEPS[:6]) and not executive_notice193(n) and not payment_notice198(n)
    if not operational28:link=''

    def tracking24():
        count=completed if isinstance(completed,int) and 0<=completed<=9 else None
        percent=round(count/9*100) if count is not None else 0
        steps_html=''.join(f'<td align="center" style="font-size:18px;color:{"#12846B" if count is not None and i<count else "#ED701B" if count is not None and i==count and not closed else "#AAB8C5"}">{"✓" if count is not None and i<count else "◉" if count is not None and i==count and not closed else "○"}<br><span style="font-size:11px;color:#526B80">{i+1}</span></td>' for i in range(9))
        try: late=dt.date.fromisoformat((n.get('due') or '')[:10])<now().date()
        except (ValueError,TypeError): late=False
        alert='<p style="color:#A65A16;font-size:12px;margin-bottom:0">⚠ Actividad fuera del plazo programado</p>' if late and not closed else ''
        next_title='Habilitar lotes para el cálculo del bono' if next_name==STEPS[1][1] else next_name
        owner=next((areas[i] for i,step in enumerate(STEPS) if step[1]==next_name),responsible)
        if count is None:
            bar='<h3 style="color:#094780;font-size:16px">Avance del proceso</h3><p>Avance no disponible en este registro.</p>'
        else:
            bar=f'''<h3 style="color:#094780;font-size:16px;margin:24px 0 8px">Avance del proceso</h3><table width="100%"><tr><td>{count} de 9 actividades completadas</td><td align="right" style="font-weight:bold;color:#094780">{percent}%</td></tr></table><table role="presentation" width="100%" cellspacing="0" cellpadding="0"><tr><td width="{percent}%" bgcolor="#094780" height="8" style="font-size:1px">&nbsp;</td><td bgcolor="#E2E8F0" height="8" style="font-size:1px">&nbsp;</td></tr></table><table role="presentation" width="100%" cellpadding="5"> <tr>{steps_html}</tr></table>'''
        if closed:
            return bar+'<h3 style="color:#094780;font-size:16px">Proceso finalizado</h3><p style="color:#12846B">Sin actividades pendientes.</p>'
        tasks={
            STEPS[1][1]: [('Revisar y habilitar lotes','Confirmar los lotes que continuarán en el proceso del bono.')],
            STEPS[2][1]: [('Registrar participantes','Identificar al personal que intervino en los lotes habilitados.'),('Asignar porcentajes de participación','Confirmar el cargo y la participación de cada trabajador por lote.')],
            STEPS[3][1]: [('Revisar asistencia','Verificar la asistencia del personal y registrar las faltas injustificadas.')],
            STEPS[4][1]: [('Registrar indicadores','Completar los indicadores productivos.'),('Calcular el bono','Generar y revisar los importes del bono.')],
            STEPS[5][1]: [('Validar resultados','Revisar la herramienta de cálculo y los importes del bono.')],
            STEPS[6][1]: [('Dar conformidad','Revisar el consolidado validado y los criterios económicos del bono.'),('Gestionar la aprobación gerencial','Preparar la solicitud de aprobación para Gerencia General.')],
        }.get(next_name,[(next_title,'Revisar el expediente y completar la actividad correspondiente.')])
        action_rows=''.join(f'<tr><td style="padding:8px 10px;border-bottom:1px solid #DFE8F2"><b style="color:#094780">{h(title)}</b><br><span style="color:#526B80">{h(desc)}</span></td></tr>' for title,desc in tasks)
        return f'''<h3 style="color:#094780;font-size:16px;margin:24px 0 8px">Acciones requeridas</h3><table role="presentation" width="100%" cellspacing="0" cellpadding="0">{action_rows}</table><table role="presentation" width="100%" cellpadding="10" cellspacing="0" bgcolor="#F1F5F9" style="margin-top:10px"><tr><td style="font-size:13px;color:#526B80">Responsable: <b style="color:#094780">{h(owner)}</b><br>Fecha programada: <b style="color:#094780">{h(planned)}</b>{alert}</td></tr></table>'''+bar

    show_tracking24=actual not in (STEPS[6][1],STEPS[7][1],'Consolidar herramientas') and not executive_notice193(n) and not payment_notice198(n)
    tracking_html24=tracking24() if show_tracking24 else ''
    # Same portable table/inline-CSS structure, palette and spacing as the supplied SST email.
    rich=("<!DOCTYPE html><html lang='es'><head><meta charset='utf-8'><meta name='viewport' content='width=device-width, initial-scale=1'></head>"
          "<body style='margin:0;padding:0;background-color:#F1F5F9;font-family:Arial,Helvetica,sans-serif'>"
          "<table role='presentation' width='100%' cellpadding='0' cellspacing='0' bgcolor='#F1F5F9' style='background-color:#F1F5F9;border-collapse:collapse'><tr><td align='center' style='padding:22px 9px'>"
          "<table role='presentation' width='800' cellpadding='0' cellspacing='0' bgcolor='#FFFFFF' style='width:100%;max-width:800px;background-color:#FFFFFF;border-collapse:collapse'>"
          "<tr><td bgcolor='#193C61' style='background-color:#193C61;padding:25px 28px;color:#FFFFFF;text-align:left'>"
          "<table role='presentation' width='100%' cellpadding='0' cellspacing='0' style='border-collapse:collapse'>"
          f"<tr><td style='font-family:Arial,Helvetica,sans-serif;font-size:11px;line-height:16px;letter-spacing:.6px;color:#D0DFEE;font-weight:700;text-align:left'>GRUPO DON POLLO | {h(signature.upper())}</td></tr>"
          "<tr><td style='padding-top:10px;font-size:24px;line-height:32px;font-weight:800;color:#FFFFFF;text-align:left'>Bonos de reproductoras</td></tr>"
          f"<tr><td style='padding-top:6px;font-size:18px;line-height:25px;font-weight:700;color:#FFFFFF;text-align:left'>{h(n['action'])}</td></tr>"
          f"<tr><td style='padding-top:8px;font-size:13px;line-height:19px;color:#DCE8F4;text-align:left'>{h(n['farm'])} &nbsp;·&nbsp; {h(period)} &nbsp;·&nbsp; {h(n['type'])}</td></tr>"
          "</table></td></tr><tr><td bgcolor='#ED701B' height='4' style='background-color:#ED701B;height:4px;line-height:4px;font-size:1px'>&nbsp;</td></tr>"+banner+
          "<tr><td style='padding:23px 24px 27px;color:#263B52;text-align:left'>"
          f"<p style='font-size:14px;line-height:1.6;margin:0 0 18px'>{h(salute)},<br><br>{h(intro)}</p>"
          +tracking_html24+
          "<p style='font-size:16px;font-weight:800;color:#193C61;margin:22px 0 10px'>Detalle del registro</p>"
          "<table width='100%' cellpadding='0' cellspacing='0' style='border-collapse:collapse;table-layout:fixed;font-family:Arial,Helvetica,sans-serif'><thead><tr><th width='32%' bgcolor='#19385E' style='background-color:#19385E;color:#FFFFFF;padding:10px 12px;font-size:12px;text-align:left'>Concepto</th><th width='68%' bgcolor='#19385E' style='background-color:#19385E;color:#FFFFFF;padding:10px 12px;font-size:12px;text-align:left'>Detalle</th></tr></thead><tbody>"+''.join(rows)+"</tbody></table>"+link+
          f"<p style='font-size:13px;line-height:1.6;color:#263B52;margin:22px 0 0'>Saludos cordiales,<br><b>{signature_html}</b></p>"
          "</td></tr>{footer27}</table></td></tr></table></body></html>")
    body=(('PRUEBA · '+('Datos ficticios. ' if is_sample else '')+'No constituye una notificación oficial.\n\n') if is_test else '')+salute+',\n\n'+intro+'\n\n'+(f'Avance: {progress} ({pct})\nEstado: {status}\nAcciones requeridas: {next_name}\nResponsable: {responsible}\nFecha prevista: {planned}\n\n' if show_tracking24 else '')+'\n'.join(f'{k}: {v}' for k,v in fields)+(f'\n\nAcceder a BonoRepro: {url}' if operational28 else '')+'\n\nSaludos cordiales,\n'+signature_text+'\nGrupo Don Pollo'
    if n.get('executive193') and not payment_notice198(n):
        x=n['executive193'];money=lambda v:f'S/ {v:,.2f}'
        subject=prefix+(n.get('custom_subject') or f"Solicitud de aprobación de bono | {n['farm']} | {period}")
        warning='<p style="color:#A65A16"><b>PRUEBA — No constituye solicitud oficial.</b></p>' if is_test else ''
        lots=x['lot_summary'];lot_names=', '.join(str(r['code']) for r in lots)
        stage='Cierre de Levante' if n['type']==TYPES[0] else str(n['type'])
        share=lambda v:f"{v/x['net']*100:.1f}%" if x['net'] else '0.0%'
        def cell(v,align='left'):return f'<td align="{align}" style="padding:8px;border-bottom:1px solid #DFE8F2">{h(v)}</td>'
        def head(labels):return '<tr>'+''.join(f'<th bgcolor="#094780" style="color:white;padding:9px;text-align:left">{h(k)}</th>' for k in labels)+'</tr>'
        lr=''.join('<tr>'+cell(str(r['genetic'])+' '+str(r['code']))+cell(money(r['base']),'right')+cell(money(r['net']),'right')+cell(share(r['net']),'right')+'</tr>' for r in lots)
        lr+='<tr bgcolor="#EAF3FC">'+cell('TOTAL')+cell('—')+cell(money(x['net']),'right')+cell(share(x['net']),'right')+'</tr>'
        gr=''.join('<tr>'+cell(k)+cell(money(v),'right')+cell(share(v),'right')+'</tr>' for k,v in sorted(x['groups'].items(),key=lambda kv:-kv[1]))
        executive_text=n.get('custom_note') if n.get('edited147') and 'custom_note' in n else executive_intro195(n,[r['code'] for r in lots])
        executive_text=refresh_greeting26(executive_text,salute)
        executive_html=_html.escape(executive_text,quote=True).replace('\r\n','\n').replace('\r','\n').replace('\n','<br>')
        rich=f'<html><body style="font-family:Arial;color:#263B52;background:#F1F5F9"><table width="100%" cellpadding="18" cellspacing="0" bgcolor="#FFFFFF" style="max-width:800px;margin:auto"><tr><td bgcolor="#094780" style="color:white"><small>GRUPO DON POLLO | GERENCIA DE PLANEAMIENTO ESTRATÉGICO</small><h2>Solicitud de aprobación de bono</h2>{h(stage)} · {h(n["farm"])} · {h(period)}</td></tr><tr><td bgcolor="#ED701B" height="4" style="padding:0;font-size:1px">&nbsp;</td></tr><tr><td>{warning}<p style="line-height:1.6">{executive_html}</p><table width="100%" cellpadding="14" bgcolor="#F1F5F9"><tr><td>IMPORTE NETO PROPUESTO<h1 style="color:#094780">{money(x["net"])}</h1>{x["count"]} beneficiarios con pago · {x["lots"]} lotes</td></tr></table><h3 style="color:#094780">Distribución económica por lote</h3><table width="100%" cellspacing="0">{head(["Lote","Bono base","Importe a pagar","% del total"])}{lr}</table><h3 style="color:#094780">Distribución económica por cargo</h3><table width="100%" cellspacing="0">{head(["Cargo","Importe a pagar","% del total"])}{gr}</table><p style="margin-top:24px;line-height:1.6">Se adjunta el resumen ejecutivo y el detalle de pago para su aprobación.</p><p>Saludos cordiales,<br><b>Gerencia de Planeamiento Estratégico</b></p></td></tr>{footer27}</table></body></html>'
        body=('PRUEBA — No constituye solicitud oficial.\n' if is_test else '')+executive_text+'\n\n'+f'Solicitud de aprobación de bono | {stage} | {n["farm"]} | {period}\nLotes: {lot_names}\nImporte neto propuesto: {money(x["net"])}\nBeneficiarios con pago: {x["count"]}\nDistribución por lote:\n'+'\n'.join(f'{r["genetic"]} {r["code"]}: {money(r["net"])} ({share(r["net"])})' for r in lots)+'\nDistribución por cargo:\n'+'\n'.join(f'{k}: {money(v)}' for k,v in sorted(x['groups'].items()))+'\n\nSe adjunta el resumen ejecutivo y el detalle de pago para su aprobación.\n\nSaludos cordiales,\nGerencia de Planeamiento Estratégico'
    if payment_notice198(n) and n.get('executive193'):
        x=n['executive193']; money=lambda v:f'S/ {v:,.2f}'
        note=refresh_greeting26(n.get('custom_note',payment_intro198(n)),salute)
        note_html=_html.escape(note,quote=True).replace('\r\n','\n').replace('\n','<br>')
        warning='<p style="color:#A65A16"><b>PRUEBA — No autoriza ningún pago.</b></p>' if is_test else ''
        heading='Autorización de pago del bono'
        stage='Cierre de Levante' if n['type']==TYPES[0] else str(n['type'])
        subject=prefix+(n.get('custom_subject') or f"Autorización de pago de bono | {n['farm']} | {n['type']} | {period}")
        lot_names=' · '.join(map(str,n['lots']))
        filename=next((name for name,blob in n.get('attachments',[])), 'Relación de pago.xlsx')
        amount_label='IMPORTE DE REFERENCIA' if is_test else 'IMPORTE AUTORIZADO PARA PAGO'
        details=[('Granja',n['farm']),('Concepto','Bono de '+str(n['type'])),('Periodo',period),('Lotes',lot_names)]
        detail_rows=''.join(f'<tr><td width="32%" style="padding:6px 9px;border-bottom:1px solid #DFE8F2;color:#526B80">{h(k)}</td><td style="padding:6px 9px;border-bottom:1px solid #DFE8F2">{h(v)}</td></tr>' for k,v in details)
        rich=f'''<!DOCTYPE html><html lang="es"><head><meta charset="utf-8"></head><body style="margin:0;background:#F1F5F9;font-family:Arial,Helvetica,sans-serif;color:#263B52"><table role="presentation" width="100%" cellspacing="0" cellpadding="0" bgcolor="#F1F5F9"><tr><td align="center" style="padding:20px 8px"><table role="presentation" width="760" cellspacing="0" cellpadding="0" bgcolor="#FFFFFF" style="width:100%;max-width:760px"><tr><td bgcolor="#094780" style="padding:26px;color:#FFFFFF"><div style="font-size:11px;font-weight:bold">GRUPO DON POLLO · GERENCIA GENERAL</div><div style="font-size:22px;font-weight:bold;margin-top:10px">{heading}</div><div style="font-size:16px;margin-top:6px">Bono de reproductoras</div><div style="font-size:13px;color:#DCE8F4;margin-top:8px">{h(n['farm'])} | {h(stage)} | {h(period)}</div></td></tr><tr><td bgcolor="#ED701B" height="4" style="font-size:1px;line-height:4px">&nbsp;</td></tr><tr><td style="padding:24px;font-size:14px;line-height:1.6">{warning}<p style="margin:0 0 20px">{note_html}</p><table role="presentation" width="100%" cellspacing="0" cellpadding="10" bgcolor="#F1F5F9"><tr><td colspan="3" style="font-size:13px;font-weight:bold;color:{'#A65A16' if is_test else '#16836B'};border-bottom:1px solid #DCE5ED">{'Vista de referencia' if is_test else '✓ Pago autorizado'}</td></tr><tr><td width="46%" style="color:#526B80;font-size:12px">{amount_label}<div style="font-size:22px;color:#094780;font-weight:bold;line-height:1.3">{money(x['net'])}</div></td><td width="27%" style="color:#526B80;font-size:12px">Beneficiarios<div style="font-size:22px;font-weight:bold;color:#094780">{x['count']}</div></td><td width="27%" style="color:#526B80;font-size:12px">Lotes evaluados<div style="font-size:22px;font-weight:bold;color:#094780">{x['lots']}</div></td></tr></table><h3 style="color:#094780;font-size:16px;margin:24px 0 8px">Información del pago</h3><table width="100%" cellspacing="0" cellpadding="0">{detail_rows}</table><h3 style="color:#094780;font-size:16px;margin:18px 0 6px">Acción requerida</h3><p style="margin:0 0 8px"><b>Gestionar el pago del bono</b><br>{'Ejemplo de instrucción; no ejecutar pagos.' if is_test else 'Proceder con el pago conforme a la relación adjunta y comunicar su ejecución una vez finalizado.'}</p><div style="background:#F1F5F9;padding:8px;font-size:13px">Responsable: <b>Gerencia de Gestión Humana</b></div><table role="presentation" width="100%" cellspacing="0" cellpadding="12" style="margin-top:14px;border:1px solid #DCE5ED"><tr><td><b style="color:#094780">Relación de pago {'de referencia' if is_test else 'autorizada'}</b><br><span style="font-size:12px;color:#526B80">{x['count']} beneficiarios · Archivo Excel adjunto</span><br><span style="font-size:12px;color:#094780">{h(filename)}</span></td></tr></table><p style="margin-top:16px">Saludos cordiales,<br><b>Gerencia General</b></p></td></tr>{footer27}</table></td></tr></table></body></html>'''
        body=('PRUEBA — No autoriza ningún pago.\n\n' if is_test else '')+note+f'\n\n{heading} | {n["farm"]} | {stage} | {period}\n{amount_label}: {money(x["net"])}\nBeneficiarios: {x["count"]}\nLotes evaluados: {x["lots"]}\nLotes: {lot_names}\nExcel adjunto: {filename}\nResponsable: Gerencia de Gestión Humana\n{('Ejemplo de instrucción; no ejecutar pagos.' if is_test else 'Gestionar el pago conforme a la relación adjunta y comunicar su ejecución.')}\n\nSaludos cordiales,\nGerencia General'
    if paid_notice1911(n) and n.get('executive193'):
        x=n['executive193']; money=lambda v:f'S/ {v:,.2f}'
        note=refresh_greeting26(n.get('custom_note',paid_intro1911(n)),salute)
        note_html=_html.escape(note,quote=True).replace('\r\n','\n').replace('\n','<br>')
        warning='<p style="color:#A65A16"><b>PRUEBA — No acredita la ejecución de ningún pago.</b></p>' if is_test else ''
        paid_progress40='' if is_test else '<h3 style="color:#094780">Avance del proceso</h3><p>9 de 9 actividades · 100% del pago registrado. Cierre administrativo pendiente de notificación.</p><table width="100%" cellspacing="0" cellpadding="0"><tr><td bgcolor="#16836B" height="8" style="font-size:1px;line-height:8px">&nbsp;</td></tr></table>'
        heading='Confirmación de pago (prueba)' if is_test else 'Pago del bono realizado'
        stage='Cierre de Levante' if n['type']==TYPES[0] else str(n['type'])
        subject=prefix+(n.get('custom_subject') or f"Bono pagado | {n['farm']} | {n['type']} | {period}")
        lot_names=' · '.join(map(str,n['lots']))
        filename=next((name for name,blob in n.get('attachments',[])), 'Resumen de cierre.xlsx')
        amount_label='IMPORTE DE REFERENCIA' if is_test else 'IMPORTE PAGADO'
        details=[('Granja',n['farm']),('Concepto','Bono de '+str(n['type'])),('Periodo',period),('Lotes',lot_names),('Fecha efectiva del pago',x.get('effective40','No registrada')),('Fecha de registro del pago',x['registered']),('Estado','Simulación' if is_test else 'Pagado')]
        detail_rows=''.join(f'<tr><td width="32%" style="padding:9px;border-bottom:1px solid #DFE8F2;color:#526B80">{h(k)}</td><td style="padding:9px;border-bottom:1px solid #DFE8F2">{h(v)}</td></tr>' for k,v in details)
        rich=f'''<!DOCTYPE html><html lang="es"><head><meta charset="utf-8"></head><body style="margin:0;background:#F1F5F9;font-family:Arial,Helvetica,sans-serif;color:#263B52"><table role="presentation" width="100%" cellspacing="0" cellpadding="0" bgcolor="#F1F5F9"><tr><td align="center" style="padding:20px 8px"><table role="presentation" width="760" cellspacing="0" cellpadding="0" bgcolor="#FFFFFF" style="width:100%;max-width:760px"><tr><td bgcolor="#094780" style="padding:26px;color:#FFFFFF"><div style="font-size:11px;font-weight:bold">GRUPO DON POLLO · GESTIÓN HUMANA</div><div style="font-size:22px;font-weight:bold;margin-top:10px">{heading}</div><div style="font-size:16px;margin-top:6px">Bono de reproductoras</div><div style="font-size:13px;color:#DCE8F4;margin-top:8px">{h(n['farm'])} | {h(stage)} | {h(period)}</div></td></tr><tr><td bgcolor="#ED701B" height="4" style="font-size:1px;line-height:4px">&nbsp;</td></tr><tr><td style="padding:24px;font-size:14px;line-height:1.6">{warning}<p style="color:#12846B;font-weight:bold">{ "" if is_test else "Pago realizado · Cierre de gestión" }</p><p style="margin:0 0 20px">{note_html}</p><table role="presentation" width="100%" cellspacing="0" cellpadding="10" bgcolor="#F1F5F9"><tr><td width="40%">{amount_label}<div style="font-size:22px;color:#094780;font-weight:bold">{money(x['net'])}</div></td><td width="30%">{'Beneficiarios de referencia' if is_test else 'Trabajadores pagados'}<div style="font-size:22px;color:#094780;font-weight:bold">{x['count']}</div></td><td width="30%">Lotes comprendidos<div style="font-size:22px;color:#094780;font-weight:bold">{x['lots']}</div></td></tr></table><h3 style="color:#094780;font-size:16px;margin:24px 0 8px">Detalle del cierre</h3><table width="100%" cellspacing="0" cellpadding="0">{detail_rows}</table>{paid_progress40}<table role="presentation" width="100%" cellspacing="0" cellpadding="12" style="margin-top:20px;border:1px solid #DCE5ED"><tr><td><b style="color:#094780">Relación de pago registrado</b><br><span style="font-size:12px;color:#526B80">{x['count']} beneficiarios · Archivo Excel adjunto</span><br><span style="font-size:12px;color:#094780">{h(filename)}</span></td></tr></table><p style="margin-top:24px">Saludos cordiales,<br><b>Gerencia de Gestión Humana</b></p></td></tr>{footer27}</table></td></tr></table></body></html>'''
        body=('PRUEBA — No acredita la ejecución de ningún pago.\n\n' if is_test else '')+note+f'\n\n{heading} | {n["farm"]} | {stage} | {period}\n{amount_label}: {money(x["net"])}\nBeneficiarios autorizados: {x["count"]}\nLotes comprendidos: {x["lots"]}\nLotes: {lot_names}\nExcel adjunto: {filename}\n\nSaludos cordiales,\nGerencia de Gestión Humana'
    if closure_notice23(n) or enabled_notice28(n):
        enabled=enabled_notice28(n)
        subject=prefix+(n.get('custom_subject') or (enabled_subject28(n) if enabled else closure_subject23(n)))
        note=refresh_greeting26(n.get('custom_note',enabled_intro28(n) if enabled else closure_intro23(n)),salute)
        note_html=_html.escape(note).replace('\n','<br>')
        warning='<p style="color:#A65A16;font-weight:bold">PRUEBA — No constituye una notificación oficial.</p>' if is_test else ''
        count=completed if isinstance(completed,int) and 0<=completed<=9 else (2 if enabled else 1)
        percent=round(count/9*100)
        codes=list(n['lots']); lot_rows=[]
        for start in range(0,len(codes),3):
            cells=''.join(f'<td width="33%" align="center" bgcolor="#FFFFFF" style="border:1px solid #DFE8F2;padding:6px 8px;line-height:22px"><span style="color:#12846B;font-size:15px">✓</span>&nbsp; <b style="font-size:17px;color:#094780">{h(code)}</b></td>' for code in codes[start:start+3])
            lot_rows.append('<tr>'+cells+'<td></td>'*(3-len(codes[start:start+3]))+'</tr>')
        steps_html=''.join(f'<td align="center" style="font-size:18px;color:{"#12846B" if i<count else "#ED701B" if i==count else "#AAB8C5"}">{"✓" if i<count else "◉" if i==count else "○"}<br><span style="font-size:11px;color:#526B80">{i+1}</span></td>' for i in range(9))
        try: late=dt.date.fromisoformat(n.get('due','')[:10])<now().date()
        except (ValueError,TypeError): late=False
        alert='<p style="color:#A65A16;font-size:12px;margin-bottom:0">⚠ Actividad fuera del plazo programado</p>' if late and not closed else ''
        next_title='Habilitar lotes para el cálculo del bono' if next_name==STEPS[1][1] else next_name
        owner='Gerencia de Planeamiento Estratégico' if next_name==STEPS[1][1] else responsible
        heading='Lotes habilitados para bonos' if enabled else 'Cierre de lotes confirmado'
        lot_heading='LOTES HABILITADOS' if enabled else 'LOTES CONFIRMADOS'

        rich=f'''<!DOCTYPE html><html lang="es"><head><meta charset="utf-8"></head><body style="margin:0;background:#F1F5F9;font-family:Arial,Helvetica,sans-serif;color:#263B52"><table role="presentation" width="100%" cellpadding="0" cellspacing="0" bgcolor="#F1F5F9"><tr><td align="center" style="padding:20px 8px"><table role="presentation" width="760" cellpadding="0" cellspacing="0" bgcolor="#FFFFFF" style="width:100%;max-width:760px"><tr><td bgcolor="#094780" style="padding:26px;color:#FFFFFF"><div style="font-size:11px;font-weight:bold">GRUPO DON POLLO · {h(signature.upper())}</div><div style="font-size:22px;font-weight:bold;margin-top:10px">{h(heading)}</div><div style="font-size:16px;margin-top:6px">Bono de reproductoras</div><div style="font-size:13px;color:#DCE8F4;margin-top:8px">{h(n['farm'])} | {h(n['type'])} | {h(period)}</div></td></tr><tr><td bgcolor="#ED701B" height="4" style="font-size:1px;line-height:4px">&nbsp;</td></tr><tr><td style="padding:24px;font-size:14px;line-height:1.6">{warning}<p style="margin:0 0 20px">{note_html}</p><table role="presentation" width="100%" cellpadding="8" cellspacing="0" bgcolor="#F1F5F9"><tr><td><table role="presentation" width="100%" cellpadding="0" cellspacing="0"><tr><td style="font-size:12px;font-weight:bold;color:#526B80;padding:0 4px">{lot_heading}</td><td align="right" style="font-size:17px;font-weight:bold;color:#094780;padding:0 4px">{len(codes)} {"lote" if len(codes)==1 else "lotes"}</td></tr></table><table role="presentation" width="100%" cellspacing="4" cellpadding="0">{''.join(lot_rows)}</table></td></tr></table>{tracking_html24}{link}<p style="margin-top:24px">Saludos cordiales,<br><b>{signature_html}</b></p></td></tr>{footer27}</table></td></tr></table></body></html>'''
        body=('PRUEBA — No constituye una notificación oficial.\n\n' if is_test else '')+note+f'\n\nLotes confirmados: {", ".join(codes)}\nAvance: {count}/9 ({percent}%)\nAcciones requeridas: {next_title}\nResponsable: {owner}\nFecha programada: {planned}'+('\nActividad fuera del plazo programado' if late and not closed else '')+'\n\nFavor continuar con la siguiente actividad del proceso, conforme a la programación establecida.\n\nSaludos cordiales,\nGerencia de Producción\nÁrea de Reproductoras'
        if enabled:
            body=body.replace('Lotes confirmados:', 'Lotes habilitados:').replace('Gerencia de Producción\nÁrea de Reproductoras',signature_text)

        body=body.replace('\n\nSaludos cordiales,',f'\n\nAcceder a BonoRepro: {url}\n\nSaludos cordiales,',1)
    if participants_notice30(n) and n.get('participants30'):
        x=n['participants30'];subject=prefix+(n.get('custom_subject') or participants_subject30(n));note=refresh_greeting26(n.get('custom_note',participants_intro30(n)),salute)
        filename=n['attachments'][0][0];warning='<p style="color:#A65A16;font-weight:bold">PRUEBA — No constituye una notificación oficial.</p>' if is_test else ''
        lot_rows=[];codes=list(n['lots'])
        for i in range(0,len(codes),3):
            lot_rows.append('<tr>'+''.join(f'<td align="center" width="33%" bgcolor="#FFFFFF" style="padding:6px;border:1px solid #DFE8F2;color:#094780;font-weight:bold"><span style="color:#12846B">✓</span> {h(c)}</td>' for c in codes[i:i+3])+'<td></td>'*(3-len(codes[i:i+3]))+'</tr>')
        bars=''.join(f'<tr><td width="80" style="padding:6px">Lote {h(c)}</td><td><table width="100%" cellspacing="0" cellpadding="0"><tr><td width="{round(v/max(1,x["count"])*100)}%" bgcolor="#094780" height="9" style="font-size:1px">&nbsp;</td><td bgcolor="#E2E8F0" height="9" style="font-size:1px">&nbsp;</td></tr></table></td><td align="right" width="40">{v}</td></tr>' for c,v in x['by_lot'])
        rich=f'''<html><body style="margin:0;background:#F1F5F9;font-family:Arial;color:#263B52"><table width="100%" cellpadding="0" cellspacing="0"><tr><td align="center"><table width="100%" style="max-width:850px;background:white" cellspacing="0" cellpadding="0"><tr><td bgcolor="#094780" style="padding:24px;color:white"><div style="font-size:11px">GRUPO DON POLLO · GERENCIA DE PRODUCCIÓN</div><div style="font-size:24px;font-weight:bold">Participantes confirmados</div><div>Bono de reproductoras</div><div style="font-size:13px;color:#DCE8F4">{h(n['farm'])} | {h(n['type'])} | {h(period)}</div></td></tr><tr><td bgcolor="#ED701B" height="3"></td></tr><tr><td style="padding:24px;font-size:14px;line-height:1.5">{warning}<p>{_html.escape(note).replace(chr(10),'<br>')}</p><table width="100%" bgcolor="#F1F5F9" cellpadding="10"><tr><td>Participantes registrados<br><b style="font-size:22px;color:#094780">{x['count']}</b></td><td>Lotes comprendidos<br><b style="font-size:22px;color:#094780">{len(codes)}</b></td></tr><tr><td colspan="2"><table width="100%" cellspacing="4">{''.join(lot_rows)}</table></td></tr></table><h3 style="color:#094780;font-size:16px">Distribución de participantes por lote</h3><table width="100%">{bars}</table><p style="font-size:12px;color:#52677A">Un trabajador puede participar en más de un lote. Se cuentan participaciones mayores a cero por lote.</p><table width="100%" cellpadding="12" style="border:1px solid #DFE8F2"><tr><td><b style="color:#094780">Relación de participantes</b><br>{x['count']} trabajadores · {len(codes)} lotes · Excel adjunto<br>{h(filename)}</td></tr></table>{tracking_html24}{link}<p>Saludos cordiales,<br><b>Gerencia de Producción</b><br>Área de Reproductoras</p></td></tr>{footer27}</table></td></tr></table></body></html>'''
        body=('PRUEBA — No constituye una notificación oficial.\n\n' if is_test else '')+note+f'\n\nParticipantes registrados: {x["count"]}\nLotes: {", ".join(codes)}\n'+ '\n'.join(f'Lote {c}: {v}' for c,v in x['by_lot'])+f'\nExcel adjunto: {filename}\nAvance: {progress} ({pct})\nAcciones requeridas: Revisar asistencia y registrar faltas injustificadas.\nResponsable: Gerencia de Gestión Humana\nFecha programada: {planned}\nAcceder a BonoRepro: {url}\n\nSaludos cordiales,\nGerencia de Producción\nÁrea de Reproductoras'
    if attendance_notice32(n) and n.get('attendance32'):
        x=n['attendance32'];subject=prefix+(n.get('custom_subject') or attendance_subject32(n));note=refresh_greeting26(n.get('custom_note',attendance_intro32(n)),salute);filename=n['attachments'][0][0]
        warning='<p style="color:#A65A16;font-weight:bold">PRUEBA — No constituye una notificación oficial.</p>' if is_test else ''
        percent=round(100*x['without']/x['count'],1) if x['count'] else 0
        metrics=''.join(f'<td align="center" style="padding:7px 4px;font-size:11px;color:#52677A">{h(label)}<br><b style="font-size:19px;color:{color}">{value}</b></td>' for label,value,color in [('Trabajadores',x['count'],'#094780'),('Lotes',len(x['by_lot']),'#094780'),('Sin faltas',x['without'],'#12846B'),('Con faltas',x['with'],'#ED701B'),('Faltas por lote',x['total'],'#094780')])
        data=''.join('<tr>'+''.join(f'<td style="padding:7px;border-bottom:1px solid #DFE8F2">{h(v)}</td>' for v in r)+'</tr>' for r in x['by_lot'])
        rich=f'''<html><body style="margin:0;background:#F1F5F9;font-family:Arial;color:#263B52"><table width="100%"><tr><td align="center"><table width="100%" style="max-width:850px;background:white" cellspacing="0" cellpadding="0"><tr><td bgcolor="#094780" style="padding:24px;color:white"><div style="font-size:11px">GRUPO DON POLLO · GERENCIA DE GESTIÓN HUMANA</div><div style="font-size:24px;font-weight:bold">Asistencia confirmada</div><div>Bono de reproductoras</div><div style="font-size:13px;color:#DCE8F4">{h(n['farm'])} | {h(n['type'])} | {h(period)}</div></td></tr><tr><td bgcolor="#ED701B" height="3"></td></tr><tr><td style="padding:24px;font-size:14px;line-height:1.5">{warning}<p>{_html.escape(note).replace(chr(10),'<br>')}</p><table width="100%" bgcolor="#F1F5F9" cellspacing="0"><tr>{metrics}</tr></table><h3 style="color:#094780;font-size:16px">Distribución de asistencia</h3><p>Personal sin faltas injustificadas: <b>{percent}%</b></p><table width="100%" cellspacing="0" cellpadding="0"><tr><td bgcolor="#12846B" width="{percent}%" height="10"></td><td bgcolor="#ED701B" width="{100-percent}%" height="10"></td></tr></table><p style="font-size:12px">{x['without']} sin faltas · {x['with']} con faltas</p><h3 style="color:#094780;font-size:16px">Resultados por lote</h3><table width="100%" cellspacing="0"><tr bgcolor="#094780" style="color:white"><th>Lote</th><th>Participantes</th><th>Con faltas</th><th>Faltas</th></tr>{data}</table><p style="font-size:12px;color:#52677A">Se consideran faltas en lotes con participación positiva. Un trabajador puede participar en varios lotes.</p><table width="100%" cellpadding="10" style="border:1px solid #DFE8F2"><tr><td><b style="color:#094780">Consolidado de asistencia validada</b><br>{h(filename)}</td></tr></table>{tracking_html24}{link}<p>Saludos cordiales,<br><b>Gerencia de Gestión Humana</b></p></td></tr>{footer27}</table></td></tr></table></body></html>'''
        body=('PRUEBA — No constituye una notificación oficial.\n\n' if is_test else '')+note+f"\n\nTrabajadores: {x['count']} | Sin faltas: {x['without']} | Con faltas: {x['with']} | Faltas por lote: {x['total']}\nExcel: {filename}\nAvance: {progress} ({pct})\nResponsable: Gerencia de Planeamiento Estratégico\nFecha programada: {planned}\nAcceder a BonoRepro: {url}\n\nSaludos cordiales,\nGerencia de Gestión Humana"
    if calculation_notice191(n) and n.get('calculation33'):
        x=n['calculation33'];subject=prefix+(n.get('custom_subject') or calculation_subject33(n))
        note=refresh_greeting26(n.get('custom_note',calculation_intro33(n)),salute);filename=n['attachments'][0][0]
        validated=validation_notice35(n)
        heading='Bono validado' if validated else 'Cálculo del bono rectificado' if n.get('action')=='Rectificación registrada' else 'Cálculo del bono finalizado'
        if n.get('subsanation37'):heading='Observaciones subsanadas'
        warning='<p style="color:#A65A16;font-weight:bold">PRUEBA — No autoriza ningún pago.</p>' if is_test else ''
        money=lambda v:f'S/ {v:,.2f}'
        def fmt33(v,f):
            if f=='money':return money(v)
            if f=='num':return f'{float(v):,.2f}%'
            if f=='pct':return f'{float(v)*100:,.2f}%'
            return str(v)
        def section33(title):return f'<h3 style="color:#094780;font-size:16px;margin:23px 0 9px">{h(title)}</h3>'
        def heads33(labels):return '<tr bgcolor="#094780" style="color:white">'+''.join(f'<th align="left" style="font-size:11px;line-height:15px;padding:8px 5px">{h(label)}</th>' for label in labels)+'</tr>'
        prod_rows=''.join('<tr>'+''.join(f'<td style="font-size:11px;padding:8px 5px;border-bottom:1px solid #DFE8F2;color:{("#12846B" if str(v) in ("Cumple","APLICA BONO") else "#A65A16" if str(v) in ("No cumple","NO APLICA") else "#263B52")}">{h(fmt33(v,f))}</td>' for v,f in zip(row,x['productive_formats']))+'</tr>' for row in x['productive_rows'])
        lot_chart=''
        for code,count,value in x['by_lot']:
            share=round(100*value/x['net'],1) if x['net'] else 0
            bar=f'<table role="presentation" width="100%" cellspacing="0" cellpadding="0"><tr>'+ (f'<td width="{share}%" bgcolor="#094780" height="8" style="font-size:1px">&nbsp;</td>' if share else '')+(f'<td width="{100-share}%" bgcolor="#E2E8F0" height="8" style="font-size:1px">&nbsp;</td>' if share<100 else '')+'</tr></table>'
            lot_chart+=f'<tr><td style="padding:8px;border-bottom:1px solid #DFE8F2;font-weight:bold">Lote {h(code)}</td><td style="padding:8px;border-bottom:1px solid #DFE8F2">{count}</td><td width="25%" style="padding:8px;border-bottom:1px solid #DFE8F2">{bar}</td><td align="right" style="padding:8px;border-bottom:1px solid #DFE8F2">{share:.1f}%</td><td align="right" style="padding:8px;border-bottom:1px solid #DFE8F2;font-weight:bold">{money(value)}</td></tr>'
        total_row=f'<tr bgcolor="#F1F5F9"><td style="padding:9px"><b>TOTAL</b></td><td>{x["count"]}</td><td></td><td align="right">{100 if x["net"] else 0}%</td><td align="right" style="padding:9px;color:#094780"><b>{money(x["net"])}</b></td></tr>'
        role_rows=''.join(f'<tr><td style="padding:7px;border-bottom:1px solid #DFE8F2">{h(role)}</td><td align="right" style="padding:7px;border-bottom:1px solid #DFE8F2">{count}</td><td align="right" style="padding:7px;border-bottom:1px solid #DFE8F2">{money(value)}</td></tr>' for role,count,value in x['by_role'])
        role_total=f'<tr bgcolor="#F1F5F9"><td style="padding:9px"><b>TOTAL</b></td><td align="right">{x["count"]}</td><td align="right" style="padding:9px;color:#094780"><b>{money(x["net"])}</b></td></tr>'
        metrics=''.join(f'<td align="center" style="padding:9px 6px;font-size:12px;color:#52677A">{h(label)}<br><b style="font-size:22px;line-height:30px;color:{color}">{h(str(value))}</b></td>' for label,value,color in [('Neto calculado',money(x['net']),'#094780'),('Beneficiarios',x['count'],'#12846B'),('Lotes',x['lots'],'#094780')])
        details='<p style="font-size:12px;color:#52677A;margin:7px 0">Importes netos calculados, no autorizados para pago. Los beneficiarios con importe positivo se cuentan una sola vez en el total y pueden aparecer en más de un lote o cargo.</p>'
        rich=f'''<html lang="es"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width, initial-scale=1"></head><body style="margin:0;background:#F1F5F9;font-family:Arial,Helvetica,sans-serif;color:#263B52"><table role="presentation" width="100%" cellspacing="0" cellpadding="0"><tr><td align="center" style="padding:12px 6px"><table role="presentation" width="850" style="width:100%;max-width:850px;background:#FFFFFF" cellspacing="0" cellpadding="0"><tr><td bgcolor="#094780" style="padding:20px 24px;color:white"><div style="font-size:11px;font-weight:bold">GRUPO DON POLLO · GERENCIA DE PLANEAMIENTO ESTRATÉGICO</div><div style="font-size:24px;font-weight:bold;margin-top:6px">{h(heading)}</div><div style="font-size:13px;color:#DCE8F4;margin-top:5px">{h(n['farm'])} | {h(n['type'])} | {h(period)}</div></td></tr><tr><td bgcolor="#ED701B" height="3" style="font-size:1px">&nbsp;</td></tr><tr><td style="padding:20px 22px;font-size:14px;line-height:1.5">{warning}<p style="margin:0 0 18px">{_html.escape(note).replace(chr(10),'<br>')}</p><table role="presentation" width="100%" bgcolor="#F1F5F9" cellspacing="0" cellpadding="0"><tr>{metrics}</tr></table>{section33('Resultados productivos por lote')}<table width="100%" cellspacing="0" cellpadding="0">{heads33(x['productive_labels'])}{prod_rows}</table>{section33('Distribución del bono por lote')}<table width="100%" cellspacing="0" cellpadding="0">{heads33(['Lote','Beneficiarios','Distribución','%','Neto S/'])}{lot_chart}{total_row}</table>{section33('Distribución por cargo del bono')}<table width="100%" cellspacing="0" cellpadding="0">{heads33(['Cargo','Beneficiarios','Neto S/'])}{role_rows}{role_total}</table>{details}<table width="100%" cellpadding="10" cellspacing="0" style="border:1px solid #DFE8F2;margin-top:17px"><tr><td><b style="color:#094780">Excel completo del cálculo del bono</b><br><span style="font-size:12px;color:#52677A">Resultados, criterios, participación, asistencia, importes por trabajador y trazabilidad.</span><br><span style="font-size:12px">{h(filename)}</span></td></tr></table>{tracking_html24}{link}<p style="margin-top:20px">Saludos cordiales,<br><b>{signature_html}</b></p></td></tr>{{footer27}}</table></td></tr></table></body></html>'''
        if validated:
            product_block=section33('Resultados productivos por lote')+f'<table width="100%" cellspacing="0" cellpadding="0">{heads33(x["productive_labels"])}{prod_rows}</table>'
            checks=section33('Resultados de la validación')+'<p style="color:#12846B">✓ Revisión y validación del cálculo registrada por Producción.</p>'
            evidence=x.get('validation',{}).get('evidence')
            if evidence:checks+=f'<p><b>Observaciones:</b> {h(evidence)}</p>'
            rich=rich.replace(product_block,checks).replace('GERENCIA DE PLANEAMIENTO ESTRATÉGICO','GERENCIA DE PRODUCCIÓN').replace('Neto calculado','Importe validado').replace('Importes netos calculados','Importes netos validados').replace('Excel completo del cálculo del bono','Consolidado del bono validado').replace('Distribución del bono por lote','Distribución del bono validado por lote')
        lines=[' | '.join(x['productive_labels']),*[' | '.join(fmt33(v,f) for v,f in zip(row,x['productive_formats'])) for row in x['productive_rows']]]
        body=('PRUEBA — No autoriza ningún pago.\n\n' if is_test else '')+note+f"\n\n{heading}\nNeto calculado: {money(x['net'])}\nBeneficiarios: {x['count']} | Lotes: {x['lots']}\n\nResultados productivos:\n"+'\n'.join(lines)+'\n\nDistribución por lote:\n'+'\n'.join(f'{c}: {money(v)} ({q} beneficiarios)' for c,q,v in x['by_lot'])+'\n\nDistribución por cargo:\n'+'\n'.join(f'{r}: {money(v)} ({q} beneficiarios)' for r,q,v in x['by_role'])+f"\n\nTotal: {money(x['net'])}. No autoriza pago. Los conteos por grupo pueden repetirse.\nExcel adjunto: {filename}\nAvance: {progress} ({pct})\nSiguiente actividad: {next_name}\nResponsable: {responsible}\nFecha programada: {planned}\nAcceder a BonoRepro: {url}\n\nSaludos cordiales,\n{signature_text}"
        if validated:
            body=body.replace('Neto calculado:', 'Importe validado:').replace('\n\nResultados productivos:\n'+'\n'.join(lines),'\n\nValidación registrada por Producción.')
            if x.get('validation',{}).get('evidence'):body+='\nObservaciones: '+str(x['validation']['evidence'])
    if n.get('subsanation37'):
        r=n['subsanation37'];route='Conservar validación de Producción: datos y resultados sin cambio. Continúa Coordinación.' if r['direct'] else 'Los datos o resultados cambiaron: requiere nueva validación de Producción.'
        detail=f'<h3 style="color:#094780">Resumen de subsanación</h3><p><b>Observaciones:</b> {h(r["reason"])}<br><b>Corrección:</b> {h(r["correction"])}</p><table width="100%" cellpadding="8" bgcolor="#F1F5F9"><tr><td>Anterior<br><b>S/ {r["net_before"]:,.2f}</b></td><td>Actual<br><b>S/ {r["net_after"]:,.2f}</b></td><td>Variación<br><b>S/ {r["net_after"]-r["net_before"]:+,.2f}</b></td></tr></table><p>{h(route)}</p>'
        rich=rich.replace('<h3 style="color:#094780;font-size:16px;margin:23px 0 9px">Resultados productivos por lote',detail+'<h3 style="color:#094780;font-size:16px;margin:23px 0 9px">Resultados productivos por lote',1)
        body+=f'\n\nObservaciones: {r["reason"]}\nCorrección: {r["correction"]}\nAnterior: S/ {r["net_before"]:,.2f} | Actual: S/ {r["net_after"]:,.2f} | Variación: S/ {r["net_after"]-r["net_before"]:+,.2f}\n{route}'
    if n.get('return36'):
        heading='Bono observado' if actual==STEPS[5][1] else 'Actividad devuelta para corrección'
        subject=prefix+(n.get('custom_subject') or f"{heading} | {n['farm']} | {n['type']} | {period}")
        reason=n['reason36'];intro='Hemos revisado la información e identificado observaciones que requieren atención antes de continuar. El expediente no autoriza ningún pago.'
        warning='<p style="color:#A65A16"><b>PRUEBA — No constituye una notificación oficial.</b></p>' if is_test else ''
        rich=f'''<html><body style="font-family:Arial;color:#263B52;font-size:14px"><table width="100%" cellpadding="16" cellspacing="0"><tr><td bgcolor="#094780" style="color:white"><b>GRUPO DON POLLO · {h(signature.upper())}</b><h2>{h(heading)}</h2>{h(n['farm'])} · {h(n['type'])} · {h(period)}</td></tr><tr><td>{warning}<p>{h(salute)},</p><p>{h(intro)}</p><p><b>Lotes:</b> {h(', '.join(n['lots']))}</p><h3 style="color:#094780">Observaciones</h3><p style="background:#FFF4E5;padding:12px">{h(reason)}</p><h3 style="color:#094780">Acciones requeridas</h3><p>Revisar las observaciones, corregir la información y remitir nuevamente para revisión.</p><p><b>Actividad devuelta:</b> {h(next_name)}<br><b>Responsable anterior:</b> {h(n['previous36'])}</p>{tracking24()}{link or f'<p><a href="{h(url)}">Acceder a BonoRepro</a></p>'}<p>Saludos cordiales,<br><b>{signature_html}</b></p></td></tr>{footer27}</table></body></html>'''
        body=warning.replace('<p style="color:#A65A16"><b>','').replace('</b></p>','')+'\n'+salute+',\n\n'+intro+'\nObservaciones: '+reason+'\nActividad devuelta: '+next_name+'\nResponsable anterior: '+n['previous36']+'\nAvance: '+progress+'\n'+url+'\nSaludos cordiales,\n'+signature_text
    if n.get('gg38'):
        heading='Solicitud de revisión del bono'; subject=prefix+(n.get('custom_subject') or f'{heading} | {n["farm"]} | {period}')
        note=refresh_greeting26(n.get('custom_note') or f'{salute},\n\nHe revisado la propuesta del bono de reproductoras y solicito atender las siguientes observaciones antes de proceder con su aprobación.',salute)
        warning='<p><b>PRUEBA — No autoriza ningún pago.</b></p>' if is_test else ''
        rich=f'''<html><body style="font-family:Arial;color:#263B52"><table width="100%" cellspacing="0" cellpadding="0"><tr><td bgcolor="#094780" style="padding:18px;color:white"><b>GRUPO DON POLLO · GERENCIA GENERAL</b><h2>{heading}</h2>{h(n['farm'])} | {h(n['type'])} | {h(period)}</td></tr><tr><td style="padding:18px;font-size:14px">{warning}<p>{_html.escape(note).replace(chr(10),'<br>')}</p><p><b>Importe en revisión:</b> S/ {n['review_net38']:,.2f}</p><h3 style="color:#094780">Observaciones</h3><p>{h(n['reason36'])}</p><p><b>Responsable:</b> Coordinadora de Control de Gestión</p><p>Atender las observaciones y remitir nuevamente la propuesta para aprobación.</p><p>Saludos cordiales,<br><b>Gerencia General</b></p></td></tr>{footer27}</table></body></html>'''
        body=('PRUEBA — No autoriza ningún pago.\n\n' if is_test else '')+note+'\n\nObservaciones: '+n['reason36']+'\nResponsable: Coordinadora de Control de Gestión\n\nSaludos cordiales,\nGerencia General'
    if n.get('return37'):
        heading='Bono observado · Control de Gestión';subject=prefix+(n.get('custom_subject') or review_subject37(n))
        note=refresh_greeting26(n.get('custom_note') or review_intro37(n),salute)
        names=[name for name,_ in n.get('attachments',[])]
        warning='<p style="color:#A65A16"><b>PRUEBA — No autoriza ningún pago.</b></p>' if is_test else ''
        rich=f'''<html><body style="font-family:Arial,Helvetica,sans-serif;color:#263B52;background:#F1F5F9"><table width="100%" cellpadding="18" cellspacing="0" bgcolor="#FFFFFF" style="max-width:800px;margin:auto"><tr><td bgcolor="#094780" style="color:white"><small>GRUPO DON POLLO · GERENCIA DE PLANEAMIENTO ESTRATÉGICO</small><h2>{h(heading)}</h2>{h(n['farm'])} · {h(n['type'])} · {h(period)}</td></tr><tr><td bgcolor="#ED701B" height="3" style="padding:0"></td></tr><tr><td style="font-size:14px;line-height:1.6">{warning}<p>{_html.escape(note).replace(chr(10),'<br>')}</p><p><b>Lotes:</b> {h(', '.join(n['lots']))}<br><b>Importe en revisión:</b> S/ {n['review_net37']:,.2f}</p><h3 style="color:#094780">Observaciones registradas</h3><p style="background:#FFF4E5;padding:12px">{h(n['reason36'])}</p><h3 style="color:#094780">Documentos de revisión</h3><p>{'<br>'.join(h(name) for name in names)}</p>{tracking24()}{link or f'<p><a href="{h(url)}">Acceder a BonoRepro</a></p>'}<p>Saludos cordiales,<br><b>Gerencia de Planeamiento Estratégico</b></p></td></tr>{footer27}</table></body></html>'''
        body=('PRUEBA — No autoriza ningún pago.\n\n' if is_test else '')+note+f"\n\nLotes: {', '.join(n['lots'])}\nImporte en revisión: S/ {n['review_net37']:,.2f}\nObservaciones: {n['reason36']}\nAdjuntos: {', '.join(names)}\nAcceder a BonoRepro: {url}\n\nSaludos cordiales,\nGerencia de Planeamiento Estratégico"
    rich=uniform_mail40(uniform_mail34(rich.replace('{footer27}',footer27)))
    body=body.rstrip()+'\n\nBonoRepro · Grupo Don Pollo\nUna solución digital de la Gerencia de Planeamiento Estratégico\nAutomatización · Gestión · Trazabilidad'
    from email.utils import format_datetime
    msg=EmailMessage();msg['Date']=format_datetime(mail_moment);msg['Subject']=subject;msg['From']=sender;msg['To']=', '.join(recipients);msg['Message-ID']=f'<bonorepro-{n["id"]}@{sender.split("@")[1]}>';msg.set_content(body,cte='quoted-printable');msg.add_alternative(rich,subtype='html',cte='quoted-printable')
    cc=edited_cc(';'.join(n.get('cc',[])),recipients)
    if cc:msg['Cc']=', '.join(cc)
    for filename,blob in n.get('attachments',[]):msg.add_attachment(blob,maintype='application',subtype='vnd.openxmlformats-officedocument.spreadsheetml.sheet',filename=filename)
    return msg,rich

def send14(cfg,n,recipients):
    msg,rich=message14(cfg,n,recipients);mode=cfg.get('transport','smtp')
    if mode=='graph':
        tenant=cfg.get('tenant_id','');client=cfg.get('client_id','');secret=cfg.get('client_secret','')
        if not re.fullmatch(r'[a-zA-Z0-9.-]+',tenant) or not client or not secret:raise RuleError('Faltan credenciales OAuth de Microsoft Graph.')
        data=urlencode({'client_id':client,'client_secret':secret,'scope':'https://graph.microsoft.com/.default','grant_type':'client_credentials'}).encode()
        with urlopen(Request(f'https://login.microsoftonline.com/{tenant}/oauth2/v2.0/token',data=data),timeout=20) as r:token=json.load(r)['access_token']
        payload={'message':{'subject':str(msg['Subject']),'body':{'contentType':'HTML','content':rich},'toRecipients':[{'emailAddress':{'address':a}} for a in recipients]},'saveToSentItems':True}
        if n.get('cc'):payload['message']['ccRecipients']=[{'emailAddress':{'address':a}} for a in edited_cc(';'.join(n['cc']),recipients)]
        if n.get('attachments'):payload['message']['attachments']=[{'@odata.type':'#microsoft.graph.fileAttachment','name':name,'contentType':'application/vnd.openxmlformats-officedocument.spreadsheetml.sheet','contentBytes':base64.b64encode(blob).decode()} for name,blob in n['attachments']]
        with urlopen(Request('https://graph.microsoft.com/v1.0/users/'+quote(cfg['sender'],safe='')+'/sendMail',data=json.dumps(payload).encode(),headers={'Authorization':'Bearer '+token,'Content-Type':'application/json'},method='POST'),timeout=20) as r:
            if r.status!=202:raise RuntimeError('Respuesta Graph no confirmada')
    elif mode=='smtp':
        if cfg.get('smtp_host')!='smtp.office365.com' or int(cfg.get('smtp_port',587))!=587 or cfg.get('use_tls',True) is not True or not cfg.get('password') or cfg.get('username')!=cfg.get('sender'):raise RuleError('SMTP requiere Office 365, puerto 587, TLS y credenciales del remitente.')
        with smtplib.SMTP('smtp.office365.com',587,timeout=20) as smtp:
            smtp.ehlo();smtp.starttls(context=ssl.create_default_context());smtp.ehlo();smtp.login(cfg['username'],cfg['password'])
            code,reply=smtp.mail(cfg['sender'])
            if code!=250:raise smtplib.SMTPSenderRefused(code,reply,cfg['sender'])
            for address in [*recipients,*edited_cc(';'.join(n.get('cc',[])),recipients)]:
                code,reply=smtp.rcpt(address)
                if code not in (250,251):
                    try:smtp.rset()
                    except Exception:pass
                    raise smtplib.SMTPRecipientsRefused({address:(code,reply)})
            from email import policy
            code,reply=smtp.data(msg.as_bytes(policy=policy.SMTP))
            if code!=250:raise smtplib.SMTPDataError(code,reply)
    else:raise RuleError('Transporte de correo no reconocido.')

def validation_notice35(n):
    return n.get('activity')==STEPS[5][1] and n.get('action')=='Actividad validada'

def calculation_notice191(n):
    if validation_notice35(n):return True
    return n.get('activity') in ('Cálculo del bono','Enviar herramienta') and n.get('action') in ('Actividad completada','Rectificación registrada')

def calculation_subject33(n):
    if n.get('subsanation37'):return f"Observaciones subsanadas | {n['farm']} | {n['type']} | {mail_period146(n['period'])}"
    if validation_notice35(n):return f"Bono validado | {n['farm']} | {n['type']} | {mail_period146(n['period'])}"
    label='Cálculo del bono rectificado' if n.get('action')=='Rectificación registrada' else 'Cálculo del bono finalizado'
    return f"{label} | {n['farm']} | {n['type']} | {mail_period146(n['period'])}"

def calculation_intro33(n):
    if n.get('subsanation37'):
        target='Coordinación de Control de Gestión para su conformidad' if n['subsanation37']['direct'] else 'Producción para una nueva validación de los resultados'
        return f"{greeting26()},\n\nHemos atendido las observaciones registradas por Coordinación y actualizado el cálculo del bono de reproductoras de {n['farm']}. Adjuntamos el Excel completo corregido para la revisión de {target}."
    if validation_notice35(n):return f"{greeting26()},\n\nHemos concluido la revisión y validación del cálculo del bono de reproductoras, correspondiente a {n['type']} de la granja {n['farm']}.\n\nAdjuntamos el consolidado validado para continuar con el proceso de conformidad y posterior aprobación por Gerencia General."
    action='Hemos actualizado el cálculo' if n.get('action')=='Rectificación registrada' else 'Hemos concluido el cálculo'
    return f"{greeting26()},\n\n{action} del bono de reproductoras correspondiente a {n['farm']}, lotes {', '.join(map(str,n['lots']))}. Adjuntamos el Excel completo con los resultados productivos, participación, asistencia y distribución individual. Favor revisar los resultados y registrar la validación de Producción."

def calculation_summary33(pr,calc):
    """Reparto de centavos solo para presentar el resumen; no altera el cálculo guardado."""
    codes=[r['code'] for r in calc['lots']]
    if len(codes)!=len(set(codes)):raise RuleError('Códigos de lote duplicados.')
    raw={};keys_by_dni={}
    for r in calc['workers']:
        k=(r['dni'],r['code'],r['role'])
        if k not in raw:keys_by_dni.setdefault(k[0],[]).append(k)
        raw[k]=raw.get(k,Decimal(0))+Decimal(str(r['net']))*100
    bylot={c:0 for c in codes};byrole={};role_people={};lot_people={c:set() for c in codes}
    for r in calc['totals']:
        dni=r['dni'];target=int(Decimal(str(r['net']))*100)
        keys=keys_by_dni.get(dni,[]);alloc={k:int(raw[k]) for k in keys}
        residual=target-sum(alloc.values())
        if not 0<=residual<=len(keys):raise RuleError('No se pudo conciliar el redondeo por trabajador.')
        for k in sorted(keys,key=lambda k:(-(raw[k]-alloc[k]),str(k[1]),k[2]))[:residual]:alloc[k]+=1
        for (_,code,role),value in alloc.items():
            bylot[code]+=value;byrole[role]=byrole.get(role,0)+value
            if value>0:lot_people[code].add(dni);role_people.setdefault(role,set()).add(dni)
    target=int(Decimal(str(calc['net']))*100)
    if calc['blocked'] or sum(bylot.values())!=target or sum(byrole.values())!=target:raise RuleError('El resumen del correo no concilia con el cálculo registrado.')
    lev=pr['type']==TYPES[0];second=pr['type']==TYPES[2]
    if lev:
        labels=['Lote','Genética','Unif. H (%)','Unif. M (%)','Aves H entregadas (%)','Desv. peso H (%)','Desv. peso M (%)','Criterio','Base S/']
        formats=['text','text','num','num','pct','pct','pct','text','money']
    else:
        labels=['Lote','Genética','Cumplimiento huevos (%)','Huevos bomba (%)','Criterio de etapa']
        formats=['text','text','pct','num','text']
        if second:labels+=['Base previa S/'];formats+=['money']
        labels+=['Saldo S/' if second else 'Base S/'];formats+=['money']
    productive=[]
    for r in calc['lots']:
        v,c=r['values'],r['calc']
        if lev:row=[r['code'],r['genetic'],v['14'],v['23'],c['17'],c['20'],c['28'],'Cumple' if c['9'] else 'No cumple',r['base']]
        else:
            row=[r['code'],r['genetic'],c['39' if second else '30'],v['40' if second else '31'],c['18' if second else '16']]
            if second:row.append(v['51'])
            row.append(r['base'])
        productive.append(row)
    return {'net':calc['net'],'count':sum(r['net']>0 for r in calc['totals']),'lots':len(codes),
            'productive_labels':labels,'productive_formats':formats,'productive_rows':productive,
            'by_lot':[(c,len(lot_people[c]),bylot[c]/100) for c in codes],
            'by_role':[(r,len(role_people.get(r,set())),a/100) for r,a in sorted(byrole.items(),key=lambda item:(-item[1],item[0]))]}

def calculation_package33(state,n,user):
    if not calculation_notice191(n):raise RuleError('El aviso no corresponde al cálculo.')
    pr=state['processes'].get(n['pid'])
    validated=validation_notice35(n)
    if not pr or not scope(user,pr['farm']) or user['role'] not in (('admin','jefe_prod') if validated else ('admin','asistente_cg','coordinador_cg')):
        raise RuleError('No autorizado para adjuntar el cálculo del bono.')
    if (pr.get('pending_close') or {}).get('notice')!=n['id'] or len(pr['done'])!=(5 if validated else 4):
        raise RuleError('El aviso no corresponde al cálculo vigente. Usa el expediente activo.')
    saved=pr.get('calc13')
    if not saved:raise RuleError('Guarda el cálculo antes de enviar el correo.')
    calc=calculate13(state,pr,saved['records'])
    if calc['blocked'] or calc['net']!=saved['net']:raise RuleError('El cálculo vigente no está conciliado.')
    summary=calculation_summary33(pr,calc)
    if validated:
        approval=pr.get('approvals14',{}).get('5',{})
        if approval.get('digest')!=calc_identity14(pr) or approval.get('net')!=calc['net']:raise RuleError('Falta validación vigente de Producción.')
        summary['validation']=approval
    from openpyxl import load_workbook
    from openpyxl.styles import Font,PatternFill
    from openpyxl.utils import get_column_letter
    w=load_workbook(io.BytesIO(export_calc13(pr,calc)))
    sh=w.create_sheet('Resumen para validación',0)
    headers=[]
    def heading(row):
        sh.append(row);headers.append(sh.max_row)
    heading(['Concepto','Resultado'])
    for row in [('Granja',pr['farm']),('Etapa',pr['type']),('Periodo',pr['period']),('Neto calculado S/',summary['net']),('Beneficiarios (neto positivo)',summary['count']),('Lotes',summary['lots']),('Estado','Pendiente de validación de Producción. No autoriza pago.')]:sh.append(row)
    sh['B5'].number_format='#,##0.00'
    sh.append([]);heading(summary['productive_labels'])
    for row in summary['productive_rows']:
        sh.append(row)
        for i,fmt in enumerate(summary['productive_formats'],1):
            sh.cell(sh.max_row,i).number_format={'money':'#,##0.00','num':'0.00','pct':'0.00%'}.get(fmt,'General')
    sh.append([]);heading(['Lote','Beneficiarios','Neto calculado S/'])
    for code,count,net in summary['by_lot']:
        sh.append([code,count,net]);sh.cell(sh.max_row,3).number_format='#,##0.00'
    sh.append(['TOTAL (DNI únicos)',summary['count'],summary['net']]);sh.cell(sh.max_row,3).number_format='#,##0.00'
    sh.append([]);heading(['Cargo del bono','Beneficiarios','Neto calculado S/'])
    for role,count,net in summary['by_role']:
        sh.append([role,count,net]);sh.cell(sh.max_row,3).number_format='#,##0.00'
    sh.append(['TOTAL (DNI únicos)',summary['count'],summary['net']]);sh.cell(sh.max_row,3).number_format='#,##0.00'
    sh.append(['Nota','Un DNI puede aparecer en varios lotes o cargos. Solo se distribuye el redondeo del total por DNI; no se modifican los importes del motor.'])
    for row in sh:
        for cell in row:
            if isinstance(cell.value,str):cell.data_type='s'
            if cell.row in headers:cell.fill=PatternFill('solid',fgColor='094780');cell.font=Font(bold=True,color='FFFFFF')
    for i in range(1,sh.max_column+1):sh.column_dimensions[get_column_letter(i)].width=38 if i==1 else 43 if i==2 else 22
    if validated:
        sh['B8']='Validado por Producción. Pendiente de aprobación gerencial.'
        control=w.create_sheet('Control de validación',0)
        for row in [('Concepto','Resultado'),('Estado','Validado por Producción'),('Importe validado S/',summary['net']),('Beneficiarios',summary['count']),('Lotes evaluados',summary['lots']),('Fecha de validación',mail_date146(approval.get('at'),True)),('Responsable',approval.get('actor','')),('Observaciones',approval.get('evidence','')),('Estado de aprobación','Pendiente de aprobación gerencial. No autoriza pago.')]:control.append(row)
        for row in control:
            for cell in row:
                if isinstance(cell.value,str):cell.data_type='s'
                if cell.row==1:cell.fill=PatternFill('solid',fgColor='094780');cell.font=Font(bold=True,color='FFFFFF')
        control['B3'].number_format='#,##0.00';control.column_dimensions['A'].width=32;control.column_dimensions['B'].width=85;control.freeze_panes='B2'
    if n.get('subsanation37'):
        r=n['subsanation37'];q=w.create_sheet('Subsanación CG',0)
        for row in [('Concepto','Resultado'),('Observaciones',r['reason']),('Corrección',r['correction']),('Importe anterior S/',r['net_before']),('Importe actualizado S/',r['net_after']),('Variación S/',cents13(r['net_after']-r['net_before'])),('Siguiente revisión','Coordinación; se conserva validación de Producción' if r['direct'] else 'Nueva validación de Producción')]:q.append(row)
        for row in q:
            for c in row:
                if isinstance(c.value,str):c.data_type='s'
                if c.row==1:c.fill=PatternFill('solid',fgColor='094780');c.font=Font(bold=True,color='FFFFFF')
        q.column_dimensions['A'].width=32;q.column_dimensions['B'].width=100
        if r['direct']:sh['B8']='Subsanado · Validación de Producción conservada · Pendiente de conformidad.'
    sh.freeze_panes='B2';w.active=0
    buf=io.BytesIO();w.save(buf);w.close();blob=buf.getvalue()
    if len(blob)>2_000_000:raise RuleError('El Excel supera el límite de 2 MB.')
    return [(friendly_filename(pr,'Bono_Validado' if validated else 'Calculo_Subsanado' if n.get('subsanation37') else 'Calculo_Completo_Bono'),blob)],summary

def calculation_attachment191(state,n,user):
    return calculation_package33(state,n,user)[0] if calculation_notice191(n) else []

def executive_notice193(n):
    return n.get('activity') in ('Dar conformidad al bono','Consolidar herramientas') and n.get('action') in ('Actividad completada','Actividad validada')

def payment_notice198(n):
    return n.get('activity')==STEPS[7][1] and n.get('action') in ('Actividad completada','Actividad validada')

def payment_intro198(n):
    stage='cierre de Levante' if n['type']==TYPES[0] else str(n['type'])
    return f"{greeting26()},\n\nLuego de revisar la propuesta presentada y contando con la conformidad de la Gerencia de Planeamiento Estratégico, autorizo el pago del bono de reproductoras de la granja {n['farm']}, correspondiente a {stage}."

def paid_notice1911(n):
    return n.get('activity')==STEPS[8][1] and n.get('action') in ('Pago registrado','Actividad completada','Actividad validada')

def paid_intro1911(n):
    return f"{greeting26()},\n\nHemos registrado el pago del bono de reproductoras de {n['farm']}, conforme a la autorización de Gerencia General."

def executive_package193(state,n,user):
    from openpyxl import Workbook
    from openpyxl.styles import Font, PatternFill
    from openpyxl.utils import get_column_letter
    from io import BytesIO
    pr=state['processes'].get(n['pid'])
    paid=paid_notice1911(n); payment=payment_notice198(n); step=8 if paid else 7 if payment else 6
    if not pr or not can_act(user,pr['farm'],'gh' if paid else 'gg' if payment else 'coordinador_cg'):raise RuleError('Sin permiso para emitir este correo.')
    if len(pr['done'])!=step or (pr.get('pending_close') or {}).get('notice')!=n['id']:raise RuleError('El aviso no corresponde a la etapa vigente.')
    identity,net=approval_ready14(state,pr,step)
    if pr.get('approvals14',{}).get(str(step),{}).get('digest')!=identity:raise RuleError('Falta aprobación o conformidad vigente.')
    calc=calculate13(state,pr,pr['calc13']['records'])
    # Repartir únicamente el redondeo de presentación por DNI, sin cambiar el motor.
    groups={}; people={}; codes=[r['code'] for r in calc['lots']]
    if len(set(codes))!=len(codes):raise RuleError('Códigos de lote duplicados en el resumen.')
    raw={}
    for r in calc['workers']:
        a=people.setdefault(r['dni'],{'name':r['name'],'roles':set(),'lots':{}});a['roles'].add(r['role'])
        k=(r['dni'],r['code'],r['role']);raw[k]=raw.get(k,Decimal(0))+Decimal(str(r['net']))*100
    bylot={c:0 for c in codes}; byrole={}
    for r in calc['totals']:
        dni=r['dni'];a=people[dni];a['net']=r['net'];target=int(Decimal(str(r['net']))*100)
        keys=[k for k in raw if k[0]==dni];alloc={k:int(raw[k]) for k in keys}
        residual=target-sum(alloc.values())
        if not 0<=residual<=len(keys):raise RuleError('No se pudo conciliar el redondeo por trabajador.')
        for k in sorted(keys,key=lambda k:(-(raw[k]-alloc[k]),str(k[1]),k[2]))[:residual]:alloc[k]+=1
        for k,v in alloc.items():
            c,role=k[1:];bylot[c]+=v;byrole[role]=byrole.get(role,0)+v;a['lots'][c]=cents13(a['lots'].get(c,0)+v/100)
    groups={k:v/100 for k,v in byrole.items()}
    lot_summary=[{'code':r['code'],'genetic':r['genetic'],'base':r['base'],'net':bylot[r['code']]/100} for r in calc['lots']]
    if calc['blocked'] or calc['net']!=net or sum(bylot.values())!=int(Decimal(str(net))*100) or sum(byrole.values())!=sum(bylot.values()):raise RuleError('El resumen ejecutivo no concilia con el importe aprobado.')
    count=sum(a['net']>0 for a in people.values())
    w=Workbook();sh=w.active;sh.title='01 Resumen ejecutivo';sh.append(['Concepto','Resultado']);
    for row in [('Granja',pr['farm']),('Periodo',pr['period']),('Tipo',pr['type']),('Importe propuesto S/',net),('Beneficiarios con pago',count),('Lotes',len(codes)),('Estado','Conforme - pendiente de aprobación gerencial'),('Distribución por cargo','Importe S/')]:sh.append(row)
    for role,value in sorted(groups.items()):sh.append([role,cents13(value)])
    sh.append(['Distribución por lote','Importe S/'])
    for r in lot_summary:sh.append([str(r['genetic'])+' '+str(r['code']),r['net']])
    sh.append(['TOTAL POR LOTE',net])
    sh=w.create_sheet('02 Resultados por lote');sh.append(['Lote','Genética','Bono base S/','Importe distribuido S/','% del total'])
    for r in lot_summary:sh.append([r['code'],r['genetic'],r['base'],r['net'],r['net']/net*100 if net else 0])
    sh.append(['TOTAL','','',net,100 if net else 0])
    sh=w.create_sheet('03 Detalle de pago');sh.append(['DNI','Nombre','Cargo bono',*[str(c) for c in codes],'TOTAL S/'])
    for dni,a in sorted(people.items()):sh.append([str(dni),a['name'],' / '.join(sorted(a['roles'])),*[a['lots'].get(c,0) for c in codes],a['net']])
    if payment:
        w=Workbook();sh=w.active;sh.title='Relación de pago'
        sh.append(['DNI','Nombre','Cargo bono','Granja','Etapa','Periodo',*[f'Lote {c} S/' for c in codes],'TOTAL S/'])
        for dni,a in sorted(people.items()):
            if a['net']>0:sh.append([str(dni),a['name'],' / '.join(sorted(a['roles'])),pr['farm'],pr['type'],pr['period'],*[a['lots'].get(c,0) for c in codes],a['net']])
        if sum(Decimal(str(a['net'])) for a in people.values() if a['net']>0)!=Decimal(str(net)):raise RuleError('La relación de pago no concilia.')
        sh.append(['TOTAL GENERAL','','','','', '',*[bylot[c]/100 for c in codes],net])
    effective40='No registrada (expediente histórico)'
    if paid:
        match40=re.match(r'Fecha efectiva: (\d{4}-\d{2}-\d{2}) \|',pr['approvals14']['8'].get('evidence',''))
        if match40:effective40=mail_date146(match40.group(1))
        w=Workbook();sh=w.active;sh.title='Resumen de cierre'
        sh.append(['Concepto','Resultado'])
        for row in [('Granja',pr['farm']),('Periodo',pr['period']),('Etapa',pr['type']),('Importe autorizado S/',net),('Beneficiarios autorizados',count),('Lotes',len(codes)),('Fecha efectiva del pago',effective40),('Fecha de registro',mail_date146(pr['approvals14']['8']['at'])),('Estado','Pago registrado por Gestión Humana')]:sh.append(row)
        sh.append(['Lote','Importe autorizado S/'])
        for r in lot_summary:sh.append([r['code'],r['net']])
        sh=w.create_sheet('Relación de pago registrado');sh.append(['DNI','Nombre','Cargo bono',*[str(c) for c in codes],'TOTAL S/'])
        for dni,a in sorted(people.items()):
            if a['net']>0:sh.append([str(dni),a['name'],' / '.join(sorted(a['roles'])),*[a['lots'].get(c,0) for c in codes],a['net']])
        sh.append(['TOTAL','','',*[bylot[c]/100 for c in codes],net])
    for sh in w:
        sh.freeze_panes='D2' if sh.title.startswith('03') else 'A2';sh.auto_filter.ref=sh.dimensions
        for c in sh[1]:c.fill=PatternFill('solid',fgColor='094780');c.font=Font(bold=True,color='FFFFFF')
        for j in range(1,sh.max_column+1):sh.column_dimensions[get_column_letter(j)].width=42 if j in (1,2,3) else 19
        for row in sh.iter_rows(min_row=2):
            for c in row:
                if isinstance(c.value,str):c.data_type='s'
                elif isinstance(c.value,(float,int)):c.number_format='#,##0.00' if isinstance(c.value,float) else '0'
    out=BytesIO();w.save(out);blob=out.getvalue()
    if len(blob)>2_000_000:raise RuleError('El Excel supera 2 MB.')
    return [(friendly_filename(pr,'Bono_Pagado' if paid else 'Relacion_Pago_Bono' if payment else 'Resumen_Ejecutivo_Bono'),blob)],{'net':net,'count':count,'lots':len(codes),'groups':groups,'lot_summary':lot_summary,'registered':mail_date146(pr.get('approvals14',{}).get('8',{}).get('at')),'effective40':effective40}

def dispatch14(svc,cfg,nid,admin_only=False,transport=send14,notice=None):
    if cfg.get('enabled') is not True:raise RuleError('Correo desactivado en Secrets.')
    n=notice if notice is not None else svc.state()['notices14'].get(nid)
    if not n or n['id']!=nid or n['state']!='Pendiente':raise RuleError('Aviso no pendiente.')
    # Resolve new review notices from the journal even if the supplied draft is altered.
    current=svc.state(); authoritative=current['notices14'].get(nid)
    if authoritative and (authoritative.get('return37') or authoritative.get('subsanation37')):
        if authoritative['revision']!=n['revision'] or authoritative['state']!='Pendiente':raise RuleError('Aviso desactualizado.')
        n={**authoritative,'delivery146':{**notice_delivery146(authoritative),'recipients':notice_delivery146(n)['recipients']},'cc':n.get('cc',[]),'custom_subject':n.get('custom_subject',''),'custom_note':n.get('custom_note',review_intro37(authoritative) if authoritative.get('return37') else calculation_intro33(authoritative))}
    if n.get('return37'):
        actual=authoritative
        if not actual or actual['revision']!=n['revision'] or actual['state']!='Pendiente':raise RuleError('Aviso desactualizado.')
        attachments=review_package37(current,actual,svc.user)
        n={**actual,'delivery146':n['delivery146'],'cc':n.get('cc',[]),'custom_subject':n.get('custom_subject',''),'custom_note':n.get('custom_note',''),'attachments':attachments,'edited147':True}
    if paid_notice1911(n) or payment_notice198(n) or executive_notice193(n) or calculation_notice191(n) or participants_notice30(n) or attendance_notice32(n):
        current=svc.state(); actual=current['notices14'].get(nid)
        if not actual or actual['revision']!=n['revision'] or actual['state']!='Pendiente':raise RuleError('Aviso desactualizado.')
        if paid_notice1911(actual) or executive_notice193(actual) or payment_notice198(actual):
            attachments,summary=executive_package193(current,actual,svc.user);n={**n,'attachments':attachments,'executive193':summary,'edited147':True}
        elif attendance_notice32(actual):
            attachments,summary=attendance_package32(current,actual,svc.user);n={**n,'attachments':attachments,'attendance32':summary,'edited147':True}
        elif participants_notice30(actual):
            attachments,summary=participants_package30(current,actual,svc.user);n={**n,'attachments':attachments,'participants30':summary,'edited147':True}
        else:
            attachments,summary=calculation_package33(current,actual,svc.user);n={**n,'attachments':attachments,'calculation33':summary,'edited147':True}
            if actual.get('subsanation37'):
                n={**actual,'delivery146':n['delivery146'],'cc':n.get('cc',[]),'custom_subject':n.get('custom_subject',''),'custom_note':n.get('custom_note',calculation_intro33(actual)),'attachments':attachments,'calculation33':summary,'edited147':True}
        recipients_check=route14(cfg,n)+n.get('cc',[])
        if any(not email14_valid(a) or not a.lower().endswith('@donpollo.pe') for a in recipients_check):raise RuleError('El Excel contiene datos personales: solo destinatarios corporativos.')
    recipients=route14(cfg,n)
    if n.get('return37') or n.get('subsanation37'):
        if any(not corporate37(a) for a in recipients+n.get('cc',[])):raise RuleError('Solo destinatarios corporativos.')
        if notice_delivery146(n)['mode']=='prueba' and (recipients!=[TEST_EMAIL146] or n.get('cc')):raise RuleError('En prueba solo se permite el buzón de prueba, sin copias.')
    message14(cfg,n,recipients)
    mode=notice_delivery146(n)['mode']
    claim=svc.mail_event14(nid,n['revision'],'MAIL_CLAIM14',{'recipients':recipients,'mode146':mode,**({'edited147':True,'cc':n.get('cc',[]),'subject':n.get('custom_subject',''),'note':n.get('custom_note',''),'attachments':[name for name,_ in n.get('attachments',[])]} if n.get('edited147') else {})},admin_only)
    try:
        transport(cfg,n,recipients);result,detail='Aceptado','Aceptado por el servidor; no confirma entrega final.'
    except (smtplib.SMTPAuthenticationError,smtplib.SMTPRecipientsRefused,smtplib.SMTPSenderRefused,smtplib.SMTPDataError,RuleError):
        result,detail='Rechazado','Configuración, autenticación o mensaje rechazado por el servidor.'
    except Exception:result,detail='Incierto','No se confirmó el envío; verifica el buzón antes de reintentar.'
    svc.mail_event14(nid,claim['revision'],'MAIL_RESULT14',{'claim':claim['event_id'],'result':result,'evidence':detail},admin_only)
    return result


# ---------- V1.4.3: altas masivas y entrega ordenada por actividad ----------
MAX_LOTS15=100
GEN15=('Por confirmar','ROSS','COBB')

def genetic15(v):
    v=text(v)
    if not v or norm(v)=='POR CONFIRMAR':return 'Por confirmar'
    if norm(v) in ('ROSS','COBB'):return norm(v)
    raise RuleError('Genética inválida. Usa ROSS, COBB o Por confirmar.')

def normalize_rows15(rows):
    if not isinstance(rows,list) or not rows or len(rows)>MAX_LOTS15:raise RuleError('Ingresa entre 1 y 100 lotes por operación.')
    out=[];seen=set()
    for i,r in enumerate(rows,1):
        code=normalize_lot(r.get('code'));gen=genetic15(r.get('genetic'))
        if code in seen:raise RuleError(f'Lote repetido: {code}. Corrige la lista antes de guardar.')
        seen.add(code);out.append({'code':code,'genetic':gen})
    return out

def parse_text_lots15(raw,gen='Por confirmar'):
    return normalize_rows15([{'code':v.strip(),'genetic':gen} for v in re.split(r'[,;\n\t]+',str(raw or '')) if v.strip()])

def book15(title,headers,rows,meta,instructions):
    from openpyxl import Workbook
    from openpyxl.styles import Font,PatternFill,Alignment
    from openpyxl.utils import get_column_letter
    from openpyxl.worksheet.datavalidation import DataValidation
    w=Workbook();sh=w.active;sh.title=title;sh.append(headers)
    for r in rows:sh.append(r)
    for c in sh[1]:c.fill=PatternFill('solid',fgColor='094780');c.font=Font(color='FFFFFF',bold=True);c.alignment=Alignment(vertical='center',wrap_text=True)
    sh.row_dimensions[1].height=30;sh.freeze_panes='B2';sh.auto_filter.ref=sh.dimensions
    for j,h in enumerate(headers,1):
        sh.column_dimensions[get_column_letter(j)].width=48 if 'SUSTENTO' in h or 'REFERENCIA' in h else 24
        for row in sh.iter_rows(min_row=2,max_row=sh.max_row,min_col=j,max_col=j):
            c=row[0];c.number_format='@';c.alignment=Alignment(vertical='center',wrap_text=True)
            if isinstance(c.value,str):c.data_type='s'
            if j==len(headers) or title=='Lotes':c.fill=PatternFill('solid',fgColor='FFF3E8')
    if title=='Lotes':
        dv=DataValidation(type='list',formula1='"ROSS,COBB,Por confirmar"',allow_blank=True);dv.showErrorMessage=True;sh.add_data_validation(dv);dv.add('B2:B101')
    info=w.create_sheet('Instrucciones');info.append(['BonoRepro | Cómo completar']);info.column_dimensions['A'].width=100
    for line in instructions:info.append([line]);info.cell(info.max_row,1).alignment=Alignment(wrap_text=True);info.row_dimensions[info.max_row].height=32
    info['A1'].fill=PatternFill('solid',fgColor='094780');info['A1'].font=Font(color='FFFFFF',bold=True)
    ctrl=w.create_sheet('Control');ctrl.sheet_state='hidden'
    for k,v in meta.items():ctrl.append([k,v]);
    buf=io.BytesIO();w.save(buf);return buf.getvalue()

def lots_template15(farm):
    if farm not in FARMS:raise RuleError('Granja inválida.')
    return book15('Lotes',['LOTE','GENÉTICA'],[[None,None] for _ in range(100)],{'Formato':'BR143_LOTES','Granja':farm},['Una fila por lote. Código en texto para conservar ceros iniciales.','Genética: ROSS, COBB o Por confirmar. Puedes mezclar genéticas.','El archivo corresponde a '+farm+'. No cambies los encabezados.','No es necesario indicar galpones. El sistema identifica lotes ya registrados.'])

def read_book15(blob,title,headers,meta):
    # A workbook is data, never executable. Reject formulas even if cached.
    from openpyxl import load_workbook
    w0=open_xlsx(blob);w0.close()
    w=load_workbook(io.BytesIO(blob),read_only=True,data_only=False,keep_links=False)
    try:
        if not {'Control',title}<=set(w.sheetnames):raise RuleError('Descarga el formato de esta actividad desde BonoRepro.')
        ctrl=w['Control'];pairs=list(ctrl.iter_rows(max_row=20,max_col=2,values_only=True));found={a:b for a,b in pairs if a is not None}
        if found!=meta:raise RuleError('Formato de otra granja, expediente o revisión. Descarga el formato actual.')
        sh=w[title];it=sh.iter_rows(max_row=min(sh.max_row or 102,102),max_col=len(headers)+1)
        head=[c.value for c in next(it,())]
        if head[:len(headers)]!=headers or any(v is not None for v in head[len(headers):]):raise RuleError('No cambies los encabezados del formato.')
        if (sh.max_row or 0)>102 or (sh.max_column or 0)>len(headers)+1:raise RuleError('El formato supera el tamaño permitido.')
        out=[]
        for i,cells in enumerate(it,2):
            if any(c.data_type=='f' for c in cells):raise RuleError(f'Fila {i}: utiliza valores, no fórmulas.')
            values=[c.value for c in cells]
            if any(v is not None for v in values[len(headers):]):raise RuleError(f'Fila {i}: hay columnas adicionales.')
            row=values[:len(headers)]
            if any(v not in (None,'') for v in row):out.append(row)
        return out
    finally:w.close()

def parse_lots15(blob,farm):
    rows=read_book15(blob,'Lotes',['LOTE','GENÉTICA'],{'Formato':'BR143_LOTES','Granja':farm})
    return normalize_rows15([{'code':str(int(r[0])) if isinstance(r[0],float) and r[0].is_integer() else r[0],'genetic':r[1]} for r in rows])

def resolve_lots15(s,farm,rows,selected=()):
    if farm not in FARMS:raise RuleError('Granja inválida.')
    rows=normalize_rows15(rows) if rows else []
    local={v['code']:v for v in s['lots'].values() if v['farm']==farm}
    ids=list(selected);new=[];reused=[]
    if len(ids)!=len(set(ids)) or any(k not in s['lots'] or s['lots'][k]['farm']!=farm for k in ids):raise RuleError('Selecciona lotes de la misma granja.')
    for r in rows:
        v=local.get(r['code'])
        if v:
            if r['genetic']!='Por confirmar' and r['genetic']!=v['genetic']:raise RuleError(f"Lote {r['code']}: genética distinta del catálogo. Corrige el dato antes de continuar.")
            if v['id'] not in ids:ids.append(v['id'])
            reused.append(v['code'])
        else:new.append(r)
    if len(ids)+len(new)>MAX_LOTS15:raise RuleError('Máximo 100 lotes por expediente u operación.')
    return ids,new,reused

def stage_meta15(pr,step):return {'Formato':'BR143_ETAPA','Expediente':pr['id'],'Revision':pr['revision'],'Actividad':step+1,'Granja':pr['farm'],'Periodo':pr['period'],'Tipo':pr['type']}

def stage_rows15(pr,s,step):
    prior=pr.get('lot_refs15',{}).get('0',{});fallback=pr['done'][0]['evidence'] if step==1 and pr['done'] else ''
    return [[s['lots'][k]['code'],s['lots'][k]['genetic'],*([prior.get(k,fallback)] if step==1 else []),None] for k in pr['lots']]

def stage_headers15(step):return ['LOTE','GENÉTICA',*(['REFERENCIA CIERRE'] if step==1 else []),'SUSTENTO '+('CIERRE' if step==0 else 'ENVÍO')]

def stage_template15(pr,s,step):
    if step not in (0,1):raise RuleError('Actividad no válida para este formato.')
    return book15('Actividad',stage_headers15(step),stage_rows15(pr,s,step),stage_meta15(pr,step),['Completa únicamente la última columna naranja.','Una constancia por lote. No cambies códigos, genética, referencias anteriores ni encabezados.','Guarda el archivo y súbelo al expediente para confirmar esta actividad.'])

def validate_stage_refs15(s,pr,refs):
    if not isinstance(refs,dict) or set(refs)!=set(pr['lots']):raise RuleError('Completa el sustento de todos los lotes del expediente.')
    return {k:clean(v,'Sustento por lote',250) for k,v in refs.items()}

def parse_stage15(blob,pr,s,step):
    rows=read_book15(blob,'Actividad',stage_headers15(step),stage_meta15(pr,step));expected={r[0]:r[:-1] for r in stage_rows15(pr,s,step)};bycode={s['lots'][k]['code']:k for k in pr['lots']};refs={}
    for r in rows:
        code=normalize_lot(r[0]);k=bycode.get(code)
        if k is None or k in refs or r[:-1]!=expected[code]:raise RuleError('Lote duplicado, ajeno al expediente o datos precargados modificados.')
        refs[k]=r[-1]
    return validate_stage_refs15(s,pr,refs)

_apply15_prev=apply

def apply(s,e):
    kind=e['event_type'];p=json.loads(e['payload_json'])
    if kind=='LOT_BATCH15':
        if e['revision']!=1 or e['role'] not in ('admin','asistente_prod','asistente_cg') or e['farm'] not in FARMS or not e['actor']:raise RuleError('Alta masiva no autorizada.')
        items=p['new'];existing=p['existing'];proc=p.get('process');farm=e['farm']
        canonical=normalize_rows15([{'code':r['code'],'genetic':r['genetic']} for r in items]) if items else []
        if len(existing)+len(items)>MAX_LOTS15 or len(existing)!=len(set(existing)) or any(k not in s['lots'] or s['lots'][k]['farm']!=farm for k in existing):raise RuleError('Lotes existentes inválidos.')
        if not items and not proc:raise RuleError('No hay nuevos lotes.')
        if len({r['id'] for r in items})!=len(items):raise RuleError('Identificadores duplicados.')
        for r,canon in zip(items,canonical):
            _apply15_prev(s,{**e,'event_type':'LOT_CREATE','entity_id':r['id'],'payload_json':json.dumps({**canon,'galpones':[]},ensure_ascii=False)})
        if proc:
            _apply15_prev(s,{**e,'event_type':'PROCESS_CREATE','payload_json':json.dumps({**proc,'lots':existing+[r['id'] for r in items],'notify14':True},ensure_ascii=False)})
        return
    if kind=='COMPLETE' and 'lot_refs15' in p:
        pr=s['processes'].get(e['entity_id']);step=p['step']
        if not pr or step not in (0,1):raise RuleError('Entrega de lotes fuera de actividad.')
        refs=validate_stage_refs15(s,pr,p['lot_refs15']);_apply15_prev(s,e);pr.setdefault('lot_refs15',{})[str(step)]=refs;return
    _apply15_prev(s,e)
    if kind=='REOPEN':
        pr=s['processes'][e['entity_id']];pr['lot_refs15']={k:v for k,v in pr.get('lot_refs15',{}).items() if int(k)<p['step']}

_Service15_prev=Service
class Service(_Service15_prev):
    def batch_lots15(self,farm,rows,selected=(),process=None):
        allow(self.user,farm,'admin','asistente_prod','asistente_cg')
        def build(s):
            ids,new,reused=resolve_lots15(s,farm,rows,selected)
            if not process and not new:raise RuleError('Todos estos lotes ya están registrados. No se duplicaron.')
            if process and not (ids or new):raise RuleError('Selecciona o registra al menos un lote.')
            entity=('BON-' if process else 'BATCH-')+uuid.uuid4().hex[:16]
            return event('LOT_BATCH15',entity,1,self.user,farm,{'existing':ids,'new':[{**r,'id':'LOT-'+uuid.uuid4().hex[:16]} for r in new],'process':process,'reused':reused})
        return self.store.commit(build)
    def submit_lot_stage15(self,pid,expected,step,refs):
        if step not in (0,1):raise RuleError('Actividad inválida.')
        def build(s):
            pr=checked_process(s,pid,expected,step,self.user);valid=validate_stage_refs15(s,pr,refs)
            note=f'{len(valid)} lotes con sustento individual registrado en BonoRepro.'
            return event('COMPLETE',pid,expected+1,self.user,pr['farm'],{'step':step,'evidence':note,'lot_refs15':valid})
        return self.store.commit(build)

# ---------- V1.4.5: ruta cronológica + acceso integral de Administración ----------
SHORT_STEPS145=('Cierre de lotes','Habilitar lotes','Participantes','Asistencia','Cálculo','Validación Producción','Conformidad','Aprobación','Pago')
PHASES145=(('Preparación',0,3),('Cálculo y validación',3,6),('Aprobación y pago',6,9))

class MemoryStore145:
    """Diario temporal por sesión autenticada. Nunca usa Sheets ni archivos."""
    def __init__(self,entries,lock):self.entries=entries;self.lock=lock
    def events(self):
        from copy import deepcopy
        with self.lock:return deepcopy(self.entries)
    def commit(self,builder):
        from copy import deepcopy
        with self.lock:
            state=replay(self.events());built=builder(state);batch=built if isinstance(built,list) else [built]
            for e in batch:apply(state,e)
            self.entries.extend(deepcopy(batch));return batch[-1]

def activity_status145(pr,i,today=None):
    done=len(pr['done'])
    if i<done:return 'done','Completado'
    if pr['status']!='En gestión':return 'closed','Sin realizar'
    if i>done:return 'locked','Pendiente de las anteriores'
    if pr.get('observation'):return 'observe','Observado'
    if (today or date_today())>due(pr['period'],i):return 'late','Vencido'
    return 'active','En curso'

def validate_participants145(s,pr,rows,period):
    out=validate_participants(s,pr,rows,period)
    missing=set(pr['lots'])-{r['lot'] for r in out}
    if missing:raise RuleError('Faltan participantes para los lotes: '+', '.join(s['lots'][k]['code'] for k in pr['lots'] if k in missing)+'.')
    # No permitir asignaciones que luego no puedan calcularse.
    family=factor_table(pr['type'])
    for r in out:
        if any(r['role'] not in BONUS_FACTORS[family][gen] for gen in ('ROSS','COBB')):
            raise RuleError('Cargo sin factor económico definido: '+r['role']+'.')
    return out

def done_actor145(d):
    return str(d['actor'])+' · '+ROLES.get(d.get('role'),d.get('role',''))

# ---------- V1.4.6: notificaciones de prueba/oficiales y política persistente ----------
NOTICE_KINDS146=('PROCESS_CREATE','LOT_BATCH15','COMPLETE','APPROVAL14','OBSERVE','REOPEN','CANCEL','NOT_APPLICABLE','PROCESS_ARCHIVE14')
_apply146_prev=apply

def apply(s,e):
    kind=e['event_type'];p=json.loads(e['payload_json']);key=e['entity_id'];role=e['role']
    if kind in ('MAIL_CONFIG146','MAIL_TEST146') and dt.datetime.fromisoformat(e['timestamp']).tzinfo is None:raise RuleError('Fecha inválida de correo.')
    if kind=='MAIL_CONFIG146':
        if role!='admin' or e['farm']!='Todas' or key!='MAIL-CONFIG' or not e['actor'] or e['revision']!=mail_policy146(s)['revision']+1:raise RuleError('Configuración de correo no autorizada o desactualizada.')
        values=policy_values146(p['mode'],p['extras'])
        if values!={'mode':p['mode'],'extras':p['extras']}:raise RuleError('Configuración de correo no canónica.')
        s['mail_settings146']={**values,'revision':e['revision'],'actor':e['actor'],'at':e['timestamp']}
        return
    if kind=='MAIL_TEST146':
        if role!='admin' or e['farm'] not in FARMS or not e['actor'] or e['revision']!=1 or not key.startswith('TEST-') or set(p)!={'period'}:raise RuleError('Prueba de correo no autorizada.')
        period=period_ok(p['period']);s.setdefault('notices14',{})
        if e['event_id'] in s['notices14']:raise RuleError('Prueba duplicada.')
        s['notices14'][e['event_id']]={'id':e['event_id'],'pid':'MUESTRA · Sin expediente real','farm':e['farm'],'period':period,'type':TYPES[0],'role':'asistente_cg','next_role146':'asistente_cg','action':'Confirmación de actividad (muestra)','activity':STEPS[0][1],'next':STEPS[1][1],'due':due(period,1).isoformat(),'lots':['MUESTRA-01','MUESTRA-02'],'created':e['timestamp'],'state':'Pendiente','revision':0,'attempts':0,'actor':e['actor'],'completed146':1,'process_status146':'En gestión','sample146':True,'delivery146':snapshot_delivery146({'mode':'prueba','extras':[]})}
        return
    if kind=='MAIL_CLAIM14':
        n=s.get('notices14',{}).get(key)
        if n and (n.get('delivery146') or 'mode146' in p):
            d=notice_delivery146(n)
            if p.get('edited147') is True:
                if p.get('mode146')!=d['mode'] or edited_recipients(';'.join(p['recipients']),d['mode'])!=p['recipients']:raise RuleError('Destinatarios no válidos.')
                if edited_cc(';'.join(p.get('cc',[])),p['recipients'])!=p.get('cc',[]):raise RuleError('Copias inválidas.')
            elif p.get('mode146')!=d['mode'] or p.get('recipients')!=d['recipients']:raise RuleError('El modo o los destinatarios no coinciden con el aviso registrado.')
    _apply146_prev(s,e)
    if kind=='MAIL_CLAIM14' and 'mode146' in p:
        s['notices14'][key]['mode_sent146']=p['mode146']
        s['notices14'][key]['cc']=p.get('cc',[])
    # New and historical notices are enriched from the state at the event, never from a future revision.
    n=s.get('notices14',{}).get(e['event_id'])
    if n and kind in NOTICE_KINDS146:
        pr=s['processes'].get(n['pid']) or s.get('archived_processes14',{}).get(n['pid'])
        if pr:
            n.update(completed146=len(pr['done']),process_status146=pr['status'])
            if pr['status']=='En gestión':n['next_role146']=STEPS[len(pr['done'])][2]
        if p.get('mail146') is True:n['delivery146']=snapshot_delivery146(mail_policy146(s))

_Service146_prev=Service
class Service(_Service146_prev):
    def configure_mail146(self,expected,mode,extras):
        if self.user['role']!='admin' or self.user['farm']!='Todas':raise RuleError('Solo Administración puede cambiar la configuración.')
        values=policy_values146(mode,extras)
        def build(s):
            current=mail_policy146(s)
            if current['revision']!=expected:raise RuleError('La configuración cambió. Actualiza antes de guardar.')
            if all(current[k]==v for k,v in values.items()):raise RuleError('La configuración ya está guardada.')
            return event('MAIL_CONFIG146','MAIL-CONFIG',expected+1,self.user,'Todas',values)
        return self.store.commit(build)
    def sample_mail146(self):
        if self.user['role']!='admin' or self.user['farm']!='Todas':raise RuleError('Solo Administración puede enviar la muestra.')
        return self.store.commit(lambda s:event('MAIL_TEST146','TEST-'+uuid.uuid4().hex[:16],1,self.user,FARMS[0],{'period':date_today().strftime('%Y-%m')}))

def automatic_notice146(svc,cfg,e,practice=False,transport=send14):
    if not isinstance(e,dict) or e['event_type'] not in NOTICE_KINDS146:return ''
    if e['event_type']=='LOT_BATCH15' and not json.loads(e['payload_json']).get('process'):return ''
    if practice:return ' · Práctica: sin envío de correo.'
    if cfg.get('enabled') is not True:return ' · Correo en cola (desactivado en Secrets).'
    return ' · Aviso pendiente de revisión y envío manual.'
    n=svc.state().get('notices14',{}).get(e['event_id'])
    if not n:return ''
    result=dispatch14(svc,cfg,n['id'],transport=transport,notice=n)
    return ' · Correo '+MAIL_MODES146[notice_delivery146(n)['mode']].lower()+': '+result.lower()+'.'

# Cierre explícito de etapas: el diario histórico conserva su semántica original.
_event_close_prev=event
_apply_close_prev=apply
_checked_close_prev=checked_process

def event(kind,entity,rev,u,farm,payload,eid=None):
    if kind in ('COMPLETE','APPROVAL14'):payload={**payload,'requires_close':True}
    return _event_close_prev(kind,entity,rev,u,farm,payload,eid)

def checked_process(s,pid,expected,step,user):
    pr=_checked_close_prev(s,pid,expected,step,user)
    gn=s.get('notices14',{}).get(pr.get('return_notice36'),{})
    if step==6 and gn.get('gg38') and gn['state']!='Aceptado':raise RuleError('Envía primero las observaciones de Gerencia General.')
    if pr.get('pending_close'):raise RuleError('La etapa ya está guardada. Envía el correo y cierra la actividad.')
    return pr

def apply(s,e):
    kind=e['event_type']; payload=json.loads(e['payload_json']); pid=e['entity_id'];pr=s['processes'].get(pid)
    if kind=='RESTORE_STAGE_DATA':
        import copy
        step=len(pr['done']) if pr else -1
        saved=(pr or {}).get('reopen_backup',{}).get(str(step))
        if not pr or pr['status']!='En gestión' or pr.get('pending_close') or not saved or not pr.get('observation') or pr['observation']['step']!=step or payload.get('source')!=saved['source'] or e['revision']!=pr['revision']+1 or e['farm']!=pr['farm'] or e['role'] not in ('admin',STEPS[step][2]) or not e['actor']:
            raise RuleError('Recuperación no autorizada o desactualizada.')
        for k,v in saved['data'].items():
            if k in ('lot_refs15','approvals14'):pr.setdefault(k,{}).update(copy.deepcopy(v))
            else:pr[k]=copy.deepcopy(v)
        record=copy.deepcopy(saved['record']);pr['done'].append(record)
        if step==8:pr['status']='Pagado registrado'
        for n in s.get('notices14',{}).values():
            if n['pid']==pid and n['state']=='Pendiente':n['state']='Cancelado';n['revision']+=1
        notice14(s,{**e,'event_type':'COMPLETE'},{'step':step})
        n=s['notices14'][e['event_id']];n.update(completed146=len(pr['done']),process_status146=pr['status'],next_role146=STEPS[step+1][2] if step<8 else 'coordinador_cg',delivery146=snapshot_delivery146(mail_policy146(s)))
        pr['done'].pop();pr['status']='En gestión';pr['revision']=e['revision'];pr['observation']=None
        pr['pending_close']={'record':record,'notice':e['event_id']};pr['reopen_backup'].pop(str(step),None)
        return
    if kind=='REOPEN' and payload.get('return36') is True:
        i=len(pr['done']) if pr else -1
        if not pr or pr['status']!='En gestión' or not 1<=i<=7 or payload.get('step')!=i-1 or e['role'] not in ('admin',STEPS[i][2]) or e['revision']!=pr['revision']+1 or e['farm']!=pr['farm']:
            raise RuleError('Devolución no autorizada o desactualizada.')
        if any(n['pid']==pid and n['state'] in ('En envío','Incierto') for n in s.get('notices14',{}).values()):raise RuleError('Resuelve los avisos en envío o inciertos antes de devolver.')
        mode=mail_policy146(s)['mode']; recipients=edited_recipients(';'.join(payload['to36']),mode)
        if mode=='prueba' and recipients!=[TEST_EMAIL146]:raise RuleError('En prueba solo se permite el buzón de prueba.')
        if pr.get('pending_close'):
            old=pr.pop('pending_close');pr.get('approvals14',{}).pop(str(i),None)
        previous=pr['done'][i-1]['actor']
        # Existing reopen path preserves the source data and invalidates downstream approvals.
        import copy
        data={k:copy.deepcopy(pr[k]) for k in {2:('participants',),3:('attendance',),4:('calculation','calc13')}.get(i-1,()) if k in pr}
        for k in ('lot_refs15','approvals14'):
            if str(i-1) in pr.get(k,{}):data[k]={str(i-1):copy.deepcopy(pr[k][str(i-1)])}
        backup={'source':e['event_id'],'record':copy.deepcopy(pr['done'][i-1]),'data':data}
        _apply_close_prev(s,e)
        pr['reopen_backup']={str(i-1):backup}
        n=s['notices14'][e['event_id']];n.update(activity=STEPS[i][1],return36=True,reason36=payload['evidence'],previous36=previous,source_role36=STEPS[i][2],process_status146='Observado')
        n['delivery146']['recipients']=recipients
        if payload.get('gg38'):
            n['gg38']=True; n['review_net38']=pr['calc13']['net'] if 'net' in pr.get('calc13',{}) else payload.get('net38',0)
        pr['return_notice36']=e['event_id']
        return
    if kind=='REOPEN' and pr and not pr.get('pending_close'):
        import copy
        step=payload.get('step'); backup=None
        if type(step) is int and 0<=step<len(pr['done']):
            data={}
            for k in {2:('participants',),3:('attendance',),4:('calculation','calc13')}.get(step,()):
                if k in pr:data[k]=copy.deepcopy(pr[k])
            for k in ('lot_refs15','approvals14'):
                if str(step) in pr.get(k,{}):data[k]={str(step):copy.deepcopy(pr[k][str(step)])}
            if step not in (2,3,4) or data:backup={'source':e['event_id'],'record':copy.deepcopy(pr['done'][step]),'data':data}
        _apply_close_prev(s,e)
        if backup:pr['reopen_backup']={str(step):backup}
        else:pr.pop('reopen_backup',None)
        return

    if kind=='STAGE_CLOSE':
        pending=(pr or {}).get('pending_close');n=s.get('notices14',{}).get((pending or {}).get('notice'))
        if not pending or not n or n['state']!='Aceptado' or e['revision']!=pr['revision']+1 or e['farm']!=pr['farm'] or e['role'] not in ('admin',STEPS[len(pr['done'])][2]) or payload.get('notice')!=pending['notice']:raise RuleError('Cierre no autorizado o correo no aceptado.')
        pr['done'].append(pending['record']);pr['revision']=e['revision'];pr.pop('pending_close');pr['status']='Pagado registrado' if len(pr['done'])==9 else 'En gestión';return
    if kind in ('COMPLETE','APPROVAL14'):
        if pr and pr.get('pending_close'):raise RuleError('Cierra la actividad anterior primero.')
        if 'packed13' in payload:
            dec=zlib.decompressobj();raw=dec.decompress(base64.b64decode(payload['packed13'],validate=True),2_000_001)
            if len(raw)>2_000_000 or not dec.eof:raise RuleError('Registro comprimido inválido.')
            payload=json.loads(raw)
        _apply_close_prev(s,e)
        pr=s['processes'][pid];pr.pop('reopen_backup',None)
        if payload.get('requires_close'):
            pr=s['processes'][pid];record=pr['done'].pop();pr['status']='En gestión';pr['pending_close']={'record':record,'notice':e['event_id']}
        return
    if pr and pr.get('pending_close') and kind in ('OBSERVE','REOPEN','CANCEL','NOT_APPLICABLE','PROCESS_ARCHIVE14'):raise RuleError('Existe una etapa guardada pendiente de cierre.')
    _apply_close_prev(s,e)

_Service_close_prev=Service
class Service(_Service_close_prev):
    def return_previous36(self,pid,expected,why,to):
        def build(s):
            pr=s['processes'].get(pid)
            if not pr or pr['revision']!=expected:raise RuleError('Expediente desactualizado.')
            i=len(pr['done'])
            if not 1<=i<=7:raise RuleError('Actividad no disponible para devolución.')
            allow(self.user,pr['farm'],STEPS[i][2])
            return event('REOPEN',pid,expected+1,self.user,pr['farm'],{'step':i-1,'evidence':clean(why,'Observaciones',500),'return36':True,'to36':edited_recipients(to,mail_policy146(s)['mode']),**({'gg38':True,'net38':approval_ready14(s,pr,7)[1]} if i==7 else {})})
        return self.store.commit(build)
    def restore_stage_data(self,pid,expected):
        def build(s):
            pr=s['processes'].get(pid)
            if not pr or pr['revision']!=expected or pr['status']!='En gestión':raise RuleError('Expediente desactualizado.')
            step=len(pr['done']);saved=pr.get('reopen_backup',{}).get(str(step))
            if not saved or pr.get('pending_close'):raise RuleError('No existe una etapa recuperable.')
            allow(self.user,pr['farm'],STEPS[step][2])
            return event('RESTORE_STAGE_DATA',pid,expected+1,self.user,pr['farm'],{'source':saved['source']})
        return self.store.commit(build)
    def close_stage(self,pid,expected):
        def build(s):
            pr=s['processes'].get(pid)
            if not pr or pr['revision']!=expected or not pr.get('pending_close'):raise RuleError('Actividad desactualizada.')
            allow(self.user,pr['farm'],STEPS[len(pr['done'])][2])
            return event('STAGE_CLOSE',pid,expected+1,self.user,pr['farm'],{'notice':pr['pending_close']['notice']})
        return self.store.commit(build)

# Borrador económico persistente, sin notificación ni avance de etapa.
_apply18_prev=apply
def apply(s,e):
    kind=e['event_type'];pr=s.get('processes',{}).get(e['entity_id'])
    if kind=='LEVANTE_DRAFT18':
        p=json.loads(e['payload_json'])
        if 'packed13' in p:
            dec=zlib.decompressobj();raw=dec.decompress(base64.b64decode(p['packed13'],validate=True),2_000_001)
            if len(raw)>2_000_000 or not dec.eof or dec.unused_data:raise RuleError('Borrador comprimido inválido.')
            p=json.loads(raw)
        if not pr or pr['type']!=TYPES[0] or pr['status']!='En gestión' or len(pr['done'])!=4 or pr.get('pending_close') or e['revision']!=pr['revision']+1 or e['farm']!=pr['farm'] or e['role'] not in ('admin',STEPS[4][2]) or not e['actor']:raise RuleError('Borrador fuera de etapa o revisión.')
        records=draft_snapshot18(pr,s,p['records'])
        if records!=p['records']:raise RuleError('Borrador inconsistente.')
        pr['levante_draft18']={'records':records,'revision':e['revision'],'actor':e['actor'],'at':e['timestamp']}
        pr['revision']=e['revision'];return
    _apply18_prev(s,e)
    if kind=='COMPLETE' and pr and pr.get('calc13'):pr.pop('levante_draft18',None)
    if kind=='REOPEN' and pr and len(pr['done'])<4:pr.pop('levante_draft18',None)

_Service18_prev=Service
class Service(_Service18_prev):
    def save_draft18(self,pid,expected,records):
        def build(s):
            pr=checked_process(s,pid,expected,4,self.user)
            if pr['type']!=TYPES[0]:raise RuleError('El borrador corresponde a Levante.')
            snapshot=draft_snapshot18(pr,s,records)
            if same_draft21(pr.get('levante_draft18'),snapshot):raise RuleError('Este borrador ya está guardado. No se creó un registro duplicado.')
            return checked_event('LEVANTE_DRAFT18',pid,expected+1,self.user,pr['farm'],{'records':snapshot})
        return self.store.commit(build)

# ---------- V1.9: rectificación puntual, sin reabrir fuentes productivas ----------
import copy

RECTIFY19='RECTIFY19'

def rectify_guard19(s,pr):
    if not pr or pr['status']!='En gestión':raise RuleError('Solo se rectifican bonos activos. Los pagados y cerrados están protegidos.')
    i=len(pr['done'])
    if i>=9 or (i==8 and pr.get('pending_close')) or '8' in pr.get('approvals14',{}):
        raise RuleError('Ya se registró una constancia de pago. No se permite rectificar.')
    if not pr.get('participants') or i<2 or pr.get('reopen_backup'):
        raise RuleError('Primero registra o recupera la información de participantes.')
    if pr.get('calculation') or (i>=5 and not pr.get('calc13')):
        raise RuleError('Este cálculo histórico no dispone de entradas conciliadas para una rectificación automática.')
    if any(n['pid']==pr['id'] and n['state'] in ('En envío','Incierto') for n in s.get('notices14',{}).values()):
        raise RuleError('Existe un correo en envío o incierto. Resuelve su estado antes de rectificar.')

def rectify_master19(s,pr):
    p=pr['participants']
    v=next((v for v in s.get('payrolls',{}).get(p['period'],[]) if v['revision']==p['master_revision']),None)
    if not v:raise RuleError('No está disponible la versión original de la planilla.')
    return v

def rectify_plan19(s,pr,code,assignments,absences,why,rev):
    rectify_guard19(s,pr)
    why=clean(why,'Sustento de rectificación',500)
    code=dni(code);master=rectify_master19(s,pr)
    # Validate against the frozen payroll version, not a newer upload.
    frozen={**s,'payrolls':{**s['payrolls'],pr['participants']['period']:[master]}}
    people={r['dni']:r for r in master['rows']}
    if code not in people:raise RuleError('El DNI no pertenece a la planilla histórica del bono.')
    before=pr['participants']['rows'];old=[r for r in before if r['dni']==code]
    incoming=[{'dni':code,'lot':r['lot'],'galpon':r.get('galpon',''),'role':r['role'],'pct':r['pct']} for r in assignments]
    # Preserve identity fields of unchanged confirmed rows.
    checked=validate_participants145(frozen,pr,[r for r in before if r['dni']!=code]+incoming,pr['participants']['period'])
    new=[r for r in checked if r['dni']==code]
    def sortrows(rows):return sorted(rows,key=lambda r:(r['lot'],r.get('galpon','')))
    def values(rows):return [(r['lot'],r.get('galpon',''),r['role'],r['pct']) for r in sortrows(rows)]
    pchanged=values(old)!=values(new)
    if not pchanged:new=old
    else:
        # Retain original names/planilla role for existing assignments; only new ones use the frozen source.
        oldmap={(r['lot'],r.get('galpon','')):r for r in old}
        new=[{**r,**{k:oldmap[(r['lot'],r.get('galpon',''))][k] for k in ('name','payroll_role')}} if (r['lot'],r.get('galpon','')) in oldmap else r for r in new]
    result=copy.deepcopy(pr)
    if pchanged:
        remaining=iter(new); rows=[]
        # Keep unrelated workers and their order exactly.
        for r in before:
            if r['dni']!=code:rows.append(r)
            else:
                nxt=next(remaining,None)
                if nxt is not None:rows.append(nxt)
        rows.extend(remaining)
        result['participants']={**pr['participants'],'rows':rows,'revision':rev}
    oldatt=[];newatt=[];achanged=False
    if pr.get('attendance'):
        a=pr['attendance']; oldatt=[r for r in a['rows'] if r['dni']==code]
        oldmap={r['lot']:r for r in oldatt}; oldlots={r['lot'] for r in old}; newlots={r['lot'] for r in new}
        if set(absences)!=newlots:raise RuleError('Confirma las faltas de todos los lotes asignados.')
        for lot in sorted(newlots):
            f=numeric(absences[lot],'Faltas computables',744,True)
            if lot in oldmap and oldmap[lot]['faltas']==f:newatt.append(oldmap[lot])
            else:
                suggest,refs=suggested_absences(s,code,a['start'],a['end'])
                newatt.append({'dni':code,'lot':lot,'faltas':f,'note':why[:250],'suggested':suggest,'payroll_revisions':refs})
        # Preserve historical optional attendance cells not tied to a removed assignment.
        if newlots:newatt.extend(r for r in oldatt if r['lot'] not in oldlots|newlots)
        achanged=sorted(oldatt,key=lambda r:r['lot'])!=sorted(newatt,key=lambda r:r['lot'])
        if achanged or pchanged:
            combined=[r for r in a['rows'] if r['dni']!=code]+newatt
            validate_attendance(s,result,combined,a['start'],a['end'])
            result['attendance']={**a,'rows':combined if achanged else a['rows'],'revision':rev,'participant_revision':result['participants']['revision']}
    elif absences:raise RuleError('La asistencia aún no se ha registrado. Regístrala en su etapa.')
    if not pchanged and not achanged:raise RuleError('No hay cambios que rectificar.')
    prior=None;after=None
    records=pr.get('calc13',{}).get('records')
    if records:
        prior=calculate13(s,pr,records);after=calculate13(s,result,records)
        if prior['blocked'] or after['blocked'] or prior['net']!=pr['calc13']['net']:
            raise RuleError('La propuesta de origen no está conciliada.')
        result['calc13']={**pr['calc13'],'net':after['net'],'participant_revision':result['participants']['revision'],'attendance_revision':result['attendance']['revision'],'revision':rev}
    def total(c):return next((r['net'] for r in c['totals'] if r['dni']==code),0) if c else None
    summary={'dni':code,'name':people[code]['name'],'evidence':why,'participants_before':old,'participants_after':new,'attendance_before':oldatt,'attendance_after':newatt,'worker_before':total(prior),'worker_after':total(after),'net_before':prior['net'] if prior else None,'net_after':after['net'] if after else None,'invalidated_approvals':copy.deepcopy(pr.get('approvals14',{})) if records else {},'previous_done':copy.deepcopy(pr['done']),'previous_pending':copy.deepcopy(pr.get('pending_close')),'previous_observation':copy.deepcopy(pr.get('observation')),'previous_calc':copy.deepcopy(pr.get('calc13'))}
    # If a frozen calculation exists, preserve its productive inputs and all steps 0–3.
    # Only the corrected calculation notice and the downstream approvals must be repeated.
    i=len(pr['done']);pending=pr.get('pending_close')
    notice_step=4 if records else i if pending else None
    if records:
        if i<4:raise RuleError('El cálculo no está en una etapa consistente.')
        result['done']=result['done'][:4]
        result['approvals14']={}
        result['observation']=None
    result['revision']=rev
    return result,summary,notice_step

_apply19_prev=apply
def apply(s,e):
    if e['event_type']!=RECTIFY19:return _apply19_prev(s,e)
    p=json.loads(e['payload_json']);pr=s['processes'].get(e['entity_id'])
    if not pr or e['farm']!=pr['farm'] or e['revision']!=pr['revision']+1 or not e['actor'] or e['role'] not in ('admin','coordinador_cg') or dt.datetime.fromisoformat(e['timestamp']).tzinfo is None:
        raise RuleError('Rectificación no autorizada o desactualizada.')
    updated,audit,step=rectify_plan19(s,pr,p['dni'],p['assignments'],p['absences'],p['evidence'],e['revision'])
    if p.get('net_before')!=audit['net_before'] or p.get('net_after')!=audit['net_after'] or p.get('worker_after')!=audit['worker_after']:
        raise RuleError('La vista previa del recálculo cambió.')
    s['processes'][pr['id']]=updated
    audit.update(actor=e['actor'],role=e['role'],at=e['timestamp'],revision=e['revision'],event=e['event_id'],superseded_notices=[])
    if step is not None:
        # Every previous approval/notice remains in the journal. Obsolete notices cannot be sent again.
        for n in s.get('notices14',{}).values():
            if n['pid']!=pr['id']:continue
            ns=next((j for j,v in enumerate(STEPS) if v[1]==n.get('activity')),-1)
            if n['id']==(pr.get('pending_close') or {}).get('notice') or ns>=step:
                audit['superseded_notices'].append({'id':n['id'],'state':n['state'],'activity':n.get('activity')})
                n['superseded19']=e['event_id']
                if n['state'] in ('Pendiente','Rechazado'):n['state']='Cancelado';n['revision']+=1
        updated.pop('pending_close',None)
        record={'step':step,'actor':e['actor'],'role':e['role'],'at':e['timestamp'],'evidence':'Rectificación: '+p['evidence']}
        updated['done'].append(record)
        notice14(s,{**e,'event_type':'COMPLETE'},{'step':step})
        n=s['notices14'][e['event_id']]
        n.update(action='Rectificación registrada',completed146=len(updated['done']),process_status146='En gestión',next_role146=STEPS[step+1][2],delivery146=snapshot_delivery146(mail_policy146(s)))
        updated['done'].pop()
        updated['pending_close']={'record':record,'notice':e['event_id']}
    updated.setdefault('rectifications19',[]).append(audit)

_Service19_prev=Service
class Service(_Service19_prev):
    def rectify19(self,pid,expected,code,assignments,absences,why):
        def build(s):
            pr=s['processes'].get(pid)
            if not pr or pr['revision']!=expected:raise RuleError('El bono cambió. Actualiza y revisa los nuevos importes.')
            allow(self.user,pr['farm'],'coordinador_cg')
            _,audit,_=rectify_plan19(s,pr,code,assignments,absences,why,expected+1)
            return checked_event(RECTIFY19,pid,expected+1,self.user,pr['farm'],{'dni':code,'assignments':assignments,'absences':absences,'evidence':audit['evidence'],'net_before':audit['net_before'],'net_after':audit['net_after'],'worker_after':audit['worker_after']})
        return self.store.commit(build)

# ---------- V2.0 · Producción: HC operativo 18.12, etapas independientes ----------
RT20='BR-PRODUCCION-HC-2'
PROD20_FIRST=(10,11,12,13,20,21,24,26,27,31,56)
PROD20_SECOND=(33,35,36,40,41,51,58)
PROD20_PRIOR=(24,26,27,31,56,51)
PROD20_CALC=(16,18,25,28,29,30,34,37,38,39,44,45,46,47,48,49,53,54)
PROD20_MONEY=(44,45,46,47,48,49,51,53,54)
PROD20_PCT=(30,39)
PROD20_SECTIONS={10:'Generales',15:'Generales',16:'Primera etapa',18:'Segunda etapa',20:'Generales',24:'Primera etapa · indicadores',33:'Segunda etapa · indicadores',44:'Criterios de pago · primera etapa',47:'Criterios de pago · segunda etapa',51:'Saldo y estados'}
PROD20_LABEL={**PROD_FIELDS144,26:'Huevos producidos al corte de 41 semanas',29:'Huevos producidos según STD · primera etapa',31:'Huevos bomba (%) · primera etapa',33:'Edad evaluada (máximo 60 semanas)',35:'Huevos producidos acumulados · segunda etapa',38:'Huevos producidos según STD · segunda etapa',40:'Huevos bomba (%) · segunda etapa',46:'TOTAL PRIMER BONO',49:'TOTAL SEGUNDO BONO',51:'Base del primer bono ya pagada (S/ por lote)',53:'SALDO SEGUNDO BONO A PAGAR',54:'Base acumulada de producción'}
def prod20_inputs(typ):
    return PROD20_FIRST if typ==TYPES[1] else PROD20_FIRST+PROD20_SECOND
def prod20_rows(typ):
    return [(i,PROD20_LABEL[i]) for i in PROD_ROWS if typ==TYPES[2] or i not in (18,33,34,35,36,37,38,39,40,41,47,48,49,51,53,54,58)]
def prod20_status(v):
    if blank18(v) or v==0 or norm(v) in ('0','NO ENCONTRADO','NO EVALUADO','PENDIENTE POR PI'):return None
    return 'NO APLICA' if norm(v) in ('NO APLICA','NO APLICA PAGO') else norm(v)
def prod20_normalize(i,v):
    if blank18(v):return None
    if i in (10,11,12,13):return date18(v)
    if i in (56,58):return prod20_status(v)
    if i in (20,21):return norm(v)
    return num18(v,PROD20_LABEL[i])
def prod20_display(i,v):
    if blank18(v):return ''
    if i in (26,27,35,36,24,33,41):
        try:
            n=dec13(v)
            if n==n.to_integral_value():return str(int(n))
        except RuleError:pass
    return str(v)

def prod20(x,p,stage,preview=False):
    if p!=params17(TYPES[1]):raise RuleError('Perfil operativo de Producción no reconocido. No se modifican criterios automáticamente.')
    gen=norm(x.get('21'))
    if gen not in ('ROSS','COBB'):raise RuleError('Completa genética ROSS o COBB.')
    if not preview and norm(x.get('20')) not in ('CERRADO','ACTIVO'):raise RuleError('Completa estado del lote (CERRADO o ACTIVO).')
    def calc_part(n,age,eggs,pop,hb,status):
        a=nonneg13(x.get(str(age)),PROD20_LABEL[age]);h=nonneg13(x.get(str(eggs)),PROD20_LABEL[eggs]);pp=nonneg13(x.get(str(pop)),PROD20_LABEL[pop]);b=nonneg13(x.get(str(hb)),PROD20_LABEL[hb])
        if pp<=0:raise RuleError(PROD20_LABEL[pop]+': debe ser mayor que 0.')
        if b>100:raise RuleError(PROD20_LABEL[hb]+': usa escala 0 a 100, ej. 0.20.')
        if h!=h.to_integral_value():raise RuleError(PROD20_LABEL[eggs]+': debe ser entero.')
        if a<=0 or a!=a.to_integral_value():raise RuleError(PROD20_LABEL[age]+': indica semanas enteras positivas.')
        if n==2 and not preview and norm(x.get('20')) not in ('CERRADO','ACTIVO'):raise RuleError('Completa el estado del lote.')
        k='5' if n==1 else '6';std=pp*dec13(p[('K' if gen=='COBB' else 'L')+k]);ratio=h/std
        # HC limita edades a 41 y 60 (la tabla operativa de estándares tiene corte 55).
        a=min(a,dec13(p['J5']) if n==1 else Decimal(60))
        gate=ratio>=dec13(p['N'+k]) and (a>=41 if n==1 else (norm(x.get('20'))=='CERRADO' or a<=60))
        productivity=min(ratio*dec13(p['M'+k]),dec13(p['M'+k])) if gate else Decimal(0)
        health=lookup13(b,HEALTH13) if gate else Decimal(0)
        stt=prod20_status(x.get(str(status)))
        if not preview and stt not in ('PENDIENTE','PAGADO','NO APLICA'):raise RuleError('Completa '+PROD20_LABEL[status]+'.')
        total=Decimal(0) if stt=='NO APLICA' else productivity+health
        return a,h,pp,b,ratio,gate,productivity,health,total,h/pp,std,stt
    a,h,pop,b,r,g,m,s,t,aa,std,status=calc_part(1,24,26,27,31,56)
    out={'16':'APLICA BONO' if g else 'NO APLICA','25':'Cumple el objetivo' if g else 'Edad menor de 41 semanas' if a<41 else 'No alcanza el objetivo de producción','28':float(aa),'29':float(std),'30':float(r),'44':float(m),'45':float(s),'46':float(t),'base':float(t)}
    if stage==1:return out
    a2,h2,pop2,b2,r2,g2,m2,s2,t2,aa2,std2,st2=calc_part(2,33,35,36,40,58)
    if h2<h:raise RuleError('Huevos acumulados de segunda etapa menores que los de primera etapa.')
    # Nueva hoja BU:BW: fila 47 depende de fila 18, no de fila 16.
    # La base acumulada de ambas etapas menos base anterior (fila 51) es el saldo.
    out.update({'18':'APLICA BONO' if g2 else 'NO APLICA','34':'Cumple el objetivo de segunda etapa' if g2 else 'No alcanza el objetivo de segunda etapa','37':float(aa2),'38':float(std2),'39':float(r2),'47':float(m2),'48':float(s2),'49':float(t2),'54':float(t+t2)})
    if blank18(x.get('51')):
        if not preview:raise RuleError('Confirma la base anterior pagada (0 explícito si no hubo pago).')
        out.pop('base',None);return out
    prev=nonneg13(x['51'],PROD20_LABEL[51])
    if status=='NO APLICA' and prev!=0:raise RuleError('Una primera etapa no aplicable debe tener base pagada 0.')
    if prev>dec13(p['M5'])+max(y for _,y in HEALTH13):raise RuleError('Base previa superior al máximo de primera etapa. Requiere revisión.')
    out.update({'53':float(t+t2-prev),'base':float(t+t2-prev)})
    return out

def previous_prod20(s,pr,lot):
    if pr['type']!=TYPES[2]:return None
    candidates=[p for p in s.get('processes',{}).values() if p['type']==TYPES[1] and p['farm']==pr['farm'] and lot in p['lots'] and p['status']!='Cancelado']
    if len(candidates)>1:raise RuleError('Más de un expediente de primera etapa para el lote. Revisión requerida.')
    return candidates[0] if candidates else None
def inherited_prod20(s,pr,lot):
    old=previous_prod20(s,pr,lot)
    if not old:return {},None
    rec=next((r for r in (old.get('calc13') or {}).get('records',[]) if r['lot']==lot),None)
    x=rec['values'] if rec else {}
    values={str(i):x.get(str(i)) for i in (24,26,27,31) if not blank18(x.get(str(i)))}
    if old['status']=='Pagado registrado' and rec:
        c=prod20(x,rec['params'],1,preview=True) if rec.get('model')==RT20 else prod13(x,rec['params'],1)
        values.update({'56':'PAGADO','51':c['base']})
    elif old['status']=='No aplica':values.update({'56':'NO APLICA','51':0})
    link={'id':old['id'],'revision':old['revision'],'status':old['status'],'period':old['period']}
    return values,link

def default_prod20(s,pr,l):
    lot=s['lots'][l];gen=lot['genetic'];vals,link=inherited_prod20(s,pr,l)
    x={'15':lot['code'],'21':gen if gen in ('ROSS','COBB') else None,**vals}
    if pr['type']==TYPES[2] and '27' in vals:x['36']=vals['27']
    return {'lot':l,'model':RT20,'column':'','values':x,'params':params17(pr['type']),'source':'Ingreso manual','digest':'','source_cells':{k:'Expediente primera etapa '+link['id'] for k in vals} if link else {},'payment':None,'prior20':link}

def check_prior20(s,pr,records):
    if pr['type']!=TYPES[2]:return
    for r in records:
        vals,link=inherited_prod20(s,pr,r['lot'])
        if not link:continue
        if link['status'] not in ('Pagado registrado','No aplica'):raise RuleError('Lote '+r['values']['15']+': la primera etapa de BonoRepro sigue activa; debe cerrarse antes de registrar el segundo bono.')
        if link['status']=='Pagado registrado' and '51' not in vals:raise RuleError('Primera etapa pagada sin cálculo auditable. Requiere revisión del expediente.')
        if r.get('prior20')!=link:raise RuleError('Cambió el expediente anterior. Recupera los datos vigentes.')
        for k,v in vals.items():
            a=r['values'].get(k)
            if (norm(a)!=norm(v) if k=='56' else a is None or abs(dec13(a)-dec13(v))>Decimal('.00000001')):raise RuleError('Lote '+r['values']['15']+': el valor de primera etapa '+PROD20_LABEL[int(k)]+' difiere del expediente cerrado; no se altera un bono previo.')

def verify_prod20(w,g):
    for k,v in params17(TYPES[1]).items():
        from openpyxl.utils.cell import coordinate_to_tuple
        row,col=coordinate_to_tuple(k)
        if abs(dec13(g[row-1][col-1])-dec13(v))>Decimal('.00000001'):raise RuleError('Parámetro operativo '+k+' distinto del perfil aprobado. No se cambia automáticamente.')
    for sheet in ('CRITERIOS DE PAGO HEMBRA Y MACH','2_Datos','0_PROD_DIN'):
        if sheet not in w.sheetnames:raise RuleError('Falta hoja '+sheet)
    cr=list(w['CRITERIOS DE PAGO HEMBRA Y MACH'].iter_rows(max_row=90,max_col=10,values_only=True))
    for start in (70,86):
        for i,(x,y) in enumerate(HEALTH13):
            if dec13(cr[start+i-1][2])!=dec13(x) or dec13(cr[start+i-1][3])!=dec13(y):raise RuleError('Tabla de sanidad modificada; requiere versionar criterios.')
    ds=list(w['2_Datos'].iter_rows(max_row=104,max_col=41,values_only=True))
    found=set()
    for row in ds[3:14]:
        role=norm(row[16])
        if role not in BONUS_FACTORS['Producción']['ROSS']:continue
        if role in found:raise RuleError('Cargo duplicado: '+role)
        found.add(role)
        for gen,col in [('ROSS',17),('COBB',18)]:
            if dec13(row[col])!=dec13(BONUS_FACTORS['Producción'][gen][role]):raise RuleError('Factor distinto del perfil: '+role+' '+gen)
    if found!=set(BONUS_FACTORS['Producción']['ROSS']):raise RuleError('Tabla de cargos incompleta.')
    for i in range(7):
        if dec13(ds[3+i][39])!=i or dec13(ds[3+i][40])!=dec13(absence_factor(i)):raise RuleError('Tabla de faltas modificada.')
    return ds

def source_prod20(blob,pr,s,filename):
    from openpyxl.utils import get_column_letter as letter
    w=open18(blob);fw=open18(blob,True)
    try:
        digest=hashlib.sha256(blob).hexdigest();msgs=[];records=[]
        if 'Producción' in w.sheetnames and 'Control Producción' in w.sheetnames:
            meta=dict(w['Control Producción'].iter_rows(min_col=1,max_col=2,values_only=True))
            if (meta.get('Formato'),meta.get('Expediente'),meta.get('Revisión'),meta.get('Tipo'))!=(RT20,pr['id'],pr['revision'],pr['type']):raise RuleError('Plantilla de otro expediente, etapa o revisión. Descárgala otra vez.')
            base=(pr.get('prod_draft20') or {}).get('records')
            # Keep source history in template control, including status and prior provenance.
            import json
            chunks=[meta[k] for k in sorted((k for k in meta if k.startswith('Fuente ')),key=lambda k:int(k.split()[1]))]
            if chunks:base=json.loads(''.join(chunks))
            if not base:base=[default_prod20(s,pr,l) for l in pr['lots']]
            if {r['lot'] for r in base}!=set(pr['lots']):raise RuleError('Lotes de plantilla inválidos.')
            gg=list(fw['Producción'].iter_rows(max_row=58,max_col=2+len(pr['lots'])))
            for j,l in enumerate(pr['lots'],2):
                r=copy.deepcopy(next(r for r in base if r['lot']==l))
                if code18(gg[14][j].value)!=s['lots'][l]['code']:raise RuleError('Los códigos de lote de la plantilla fueron modificados.')
                for i in prod20_inputs(pr['type']):
                    c=gg[i-1][j]
                    if c.data_type in ('f','e'):raise RuleError('Ingresa valores, no fórmulas: '+PROD20_LABEL[i])
                    if i in (31,40) and '%' in getattr(c,'number_format',''):raise RuleError('Huevos bomba usa escala numérica: 0.20, sin formato porcentual.')
                    v=prod20_normalize(i,c.value)
                    old=r['values'].get(str(i))
                    if v!=old:r.setdefault('source_cells',{})[str(i)]='Plantilla completada · '+letter(j+1)+str(i)
                    r['values'][str(i)]=v
                records.append(r)
            return draft_prod20(pr,s,records),['Plantilla recuperada. Los importes se recalculan en BonoRepro.']
        shname='1_CALCULO DE BONOS_PROD.'
        if shname not in w.sheetnames:raise RuleError('No se encontró la hoja de cálculo de Producción ni la plantilla BonoRepro.')
        g=list(w[shname].iter_rows(max_row=58,values_only=True));f=list(fw[shname].iter_rows(max_row=58));ds=verify_prod20(w,g)
        pg=list(w['0_PROD_DIN'].iter_rows(max_row=158,values_only=True))
        from openpyxl.utils.cell import range_boundaries
        bounds={}
        for name,start in [('rg_resultado_produccion',10),('rg_resultadoProduc_41',96)]:
            dn=w.defined_names.get(name);dest=list(dn.destinations) if dn is not None else []
            if len(dest)!=1 or dest[0][0]!='0_PROD_DIN':raise RuleError('Rango productivo '+name+' no reconocido.')
            c1,r1,c2,r2=range_boundaries(dest[0][1])
            if (c1,r1)!=(2,start) or r2<start+60:raise RuleError('Estructura productiva '+name+' distinta del HC validado.')
            bounds[start]=(c1-1,c2)
        paygrid=list(w['4_Pago Produccion'].iter_rows(max_row=9,values_only=True)) if '4_Pago Produccion' in w.sheetnames else []
        for l in pr['lots']:
            code=s['lots'][l]['code'];r=default_prod20(s,pr,l)
            cols=[j for j,v in enumerate(g[14]) if j>=9 and code18(v)==code]
            if len(cols)!=1:raise RuleError('Lote '+code+': '+('no encontrado' if not cols else 'columnas duplicadas')+' en cálculo HC.')
            j=cols[0];col=letter(j+1);r.update(column=col,source=filename[:150],digest=digest)
            r['original_values']={str(i):scalar13(g[i-1][j]) for i in PROD_ROWS}
            r['formulas']={str(i):str(f[i-1][j].value) for i in PROD_ROWS if f[i-1][j].data_type=='f'}
            old_values,link=inherited_prod20(s,pr,l);r['prior20']=link
            piv={}
            for start in (10,96):
                sel=[k for k,v in enumerate(pg[start-1]) if bounds[start][0]<=k<bounds[start][1] and code18(v)==code]
                if len(sel)!=1:raise RuleError('Lote '+code+': faltante o duplicado en tabla dinámica '+str(start))
                piv[start]=sel[0]
            mappings={20:(10,2),21:(10,3),24:(96,21),26:(96,8),27:(10,23),31:(96,59),33:(10,21),35:(10,8),36:(10,23),40:(10,61)}
            statuses=[(n,row) for n,row in enumerate(ds[12:],13) if code18(row[1])==code]
            if len(statuses)>1:raise RuleError('Estado de pago duplicado de lote '+code)
            for i in prod20_inputs(pr['type']):
                raw=g[i-1][j];origin=shname+'!'+col+str(i)
                form=r['formulas'].get(str(i),'')
                if i in mappings and 'HLOOKUP(' in form.upper():
                    start,offset=mappings[i];k=piv[start];row=start+offset-1
                    raw=pg[row-1][k];origin='0_PROD_DIN!'+letter(k+1)+str(row)+' → '+col+str(i)
                    if i==24 and isinstance(raw,(int,float)):raw=min(raw,41)
                    if i==33 and isinstance(raw,(int,float)):raw=min(raw,60)
                elif i in (56,58) and statuses:
                    n,row=statuses[0];raw=row[3 if i==56 else 4];origin='2_Datos!'+('D' if i==56 else 'E')+str(n)
                elif i==41 and raw==0 and 'IFERROR' in form.upper():raw=None
                if i in (31,40) and f[i-1][j].data_type!='f' and '%' in getattr(f[i-1][j],'number_format',''):
                    # HC expects numerical percentage points. A true percent-formatted literal is ambiguous.
                    raise RuleError('Lote '+code+': huevos bomba en formato porcentual. Confirma escala numérica 0 a 100.')
                try:v=prod20_normalize(i,raw)
                except (RuleError,ValueError,TypeError):v=None
                if v is None and i not in (10,11,12,13,41):msgs.append('Lote '+code+' · '+PROD20_LABEL[i]+': sin dato válido en '+origin+'. Completar o confirmar manualmente.')
                if str(i) in old_values:
                    v=old_values[str(i)];origin='Expediente primera etapa '+link['id']
                r['values'][str(i)]=v;r['source_cells'][str(i)]=origin
            r['source_status20']={str(i):prod20_status(g[i-1][j]) for i in (56,58)}
            r['raw_status20']={str(i):scalar13(g[i-1][j]) for i in (56,58)}
            if statuses:
                n,row=statuses[0];r['source_status20']={'56':prod20_status(row[3]),'58':prod20_status(row[4])}
                r['raw_status20']={'56':scalar13(row[3]),'58':scalar13(row[4])}
            # Payment sheet's status 0 is a blank lookup, not proof of pending payment.
            # A paid/no-applicable source must not be silently overwritten in the editor.
            if paygrid:
                pcols=[k for k,v in enumerate(paygrid[3]) if code18(v)==code and norm(paygrid[4][k]) in ('ROSS','COBB')]
                r['payment20']=[{'column':letter(k+1),'genetic':norm(paygrid[4][k]),'base':scalar13(paygrid[5][k]),'first':scalar13(paygrid[6][k]),'second':scalar13(paygrid[7][k]),'total':scalar13(paygrid[8][k])} for k in pcols]
            if pr['type']==TYPES[2] and r.get('formulas',{}).get('47') and col+'16=' in r['formulas']['47']:
                msgs.append('Lote '+code+': el HC histórico enlaza fila 47 con primera etapa. En V2.0 se aplica el criterio actualizado de segunda etapa (fila 18). Confirma la vigencia.')
            records.append(r)
        return draft_prod20(pr,s,records),msgs
    finally:w.close();fw.close()

def draft_prod20(pr,s,records):
    if pr['type'] not in TYPES[1:] or len(records)!=len(pr['lots']) or {r['lot'] for r in records}!=set(pr['lots']):raise RuleError('Borrador de Producción incompleto.')
    out=copy.deepcopy(records)
    for r in out:
        if r.get('model')!=RT20 or r.get('params')!=params17(pr['type']) or code18(r['values'].get('15'))!=s['lots'][r['lot']]['code']:raise RuleError('Registro productivo incompatible.')
        r.pop('calculated',None);r.pop('preview_calculated',None)
        try:r['calculated']=prod20(r['values'],r['params'],1 if pr['type']==TYPES[1] else 2)
        except RuleError:
            try:r['preview_calculated']=prod20(r['values'],r['params'],1 if pr['type']==TYPES[1] else 2,preview=True)
            except RuleError:pass
    return out

def prod20_observations(r,typ):
    field='56' if typ==TYPES[1] else '58';status=prod20_status(r['values'].get(field));src=(r.get('source_status20') or {}).get(field)
    obs=[]
    if src in ('PAGADO','NO APLICA'):obs.append('El HC registra este bono como '+src+'. No se autoriza un nuevo pago.')
    raw=norm((r.get('raw_status20') or {}).get(field))
    if raw in ('NO EVALUADO','PENDIENTE POR PI'):obs.append('Estado fuente '+raw+'. Actualiza el HC antes de registrar el bono.')
    for p in r.get('payment20',[]):
        ps=prod20_status(p['first'] if field=='56' else p['second'])
        if ps in ('PAGADO','NO APLICA') and not obs:obs.append('4_Pago Produccion registra este bono como '+ps+'.')
        if p['genetic']!=r['values'].get('21'):obs.append('Genética difiere de 4_Pago Produccion.');break
    if status!='PENDIENTE':obs.append('Confirma estado PENDIENTE del bono actual.')
    return obs

def seed_participants20(s,pr,master,allowed):
    rows={};excluded=set();sources=set()
    if pr['type']!=TYPES[2]:return [],[],[]
    for l in pr['lots']:
        old=previous_prod20(s,pr,l)
        if not old or not old.get('participants'):continue
        sources.add(old['id'])
        for r in old['participants']['rows']:
            if r['lot']!=l:continue
            d=r['dni'];role=r['role']
            if d not in master or role not in allowed:excluded.add(d);continue
            person=master[d];key=(d,role)
            dest=rows.setdefault(key,{'DNI':d,'Nombre':person['name'],'Cargo planilla':person['role'],'Cargo bono':role,**{f'% Lote {s["lots"][k]["code"]}':None for k in pr['lots']}})
            col=f'% Lote {s["lots"][l]["code"]}';dest[col]=(dest[col] or 0)+r['pct']
    return list(rows.values()),sorted(excluded),sorted(sources)

_apply20_prev=apply
def apply(s,e):
    kind=e['event_type'];pr=s.get('processes',{}).get(e['entity_id'])
    if kind=='PROD_DRAFT20':
        payload=json.loads(e['payload_json'])
        if 'packed13' in payload:
            dec=zlib.decompressobj();raw=dec.decompress(base64.b64decode(payload['packed13'],validate=True),2_000_001)
            if len(raw)>2_000_000 or not dec.eof or dec.unused_data:raise RuleError('Borrador comprimido inválido.')
            payload=json.loads(raw)
        if not pr or pr['type'] not in TYPES[1:] or pr['status']!='En gestión' or len(pr['done'])!=4 or pr.get('pending_close') or e['revision']!=pr['revision']+1 or e['farm']!=pr['farm'] or e['role'] not in ('admin',STEPS[4][2]) or not e['actor']:raise RuleError('Borrador de Producción fuera de etapa o revisión.')
        records=draft_prod20(pr,s,payload['records'])
        if records!=payload['records']:raise RuleError('Borrador inconsistente.')
        pr['prod_draft20']={'records':records,'revision':e['revision'],'actor':e['actor'],'at':e['timestamp']};pr['revision']=e['revision'];return
    # Check the link at the time of the write (replay is chronological).
    if kind=='COMPLETE' and pr:
        payload=json.loads(e['payload_json'])
        if payload.get('step')==4:
            if 'packed13' in payload:
                dec=zlib.decompressobj();raw=dec.decompress(base64.b64decode(payload['packed13'],validate=True),2_000_001)
                if len(raw)>2_000_000 or not dec.eof or dec.unused_data:raise RuleError('Registro comprimido inválido.')
                payload=json.loads(raw)
            records=(payload.get('data') or {}).get('records',[])
            if records and all(r.get('model')==RT20 for r in records):check_prior20(s,pr,records)
    _apply20_prev(s,e)
    if pr and kind=='COMPLETE' and pr.get('calc13'):pr.pop('prod_draft20',None)

_Service20_prev=Service
class Service(_Service20_prev):
    def save_draft20(self,pid,expected,records):
        def build(s):
            pr=checked_process(s,pid,expected,4,self.user)
            snapshot=draft_prod20(pr,s,records)
            if same_draft21(pr.get('prod_draft20'),snapshot):raise RuleError('Este borrador ya está guardado. No se creó un registro duplicado.')
            return checked_event('PROD_DRAFT20',pid,expected+1,self.user,pr['farm'],{'records':snapshot})
        return self.store.commit(build)
    def submit_calc13(self,pid,expected,records,reference):
        if not records or not all(r.get('model')==RT20 for r in records):return super().submit_calc13(pid,expected,records,reference)
        def build(s):
            pr=checked_process(s,pid,expected,4,self.user)
            records2=draft_prod20(pr,s,records);check_prior20(s,pr,records2)
            calc=calculate13(s,pr,records2)
            if calc['blocked']:raise RuleError('Hay observaciones de cálculo o pago. Corrige antes de registrar.')
            ref=clean(reference,'Sustento de revisión de criterios y pagos anteriores',400)
            data={'version':RT13,'motor':RT20,'records':records2,'net':calc['net'],'reference':ref,'participant_revision':pr['participants']['revision'],'attendance_revision':pr['attendance']['revision']}
            return checked_event('COMPLETE',pid,expected+1,self.user,pr['farm'],{'step':4,'evidence':'Cálculo de Producción: '+ref,'data':data})
        return self.store.commit(build)

# ---------- V3.7: revisión de Coordinación, evidencia y subsanación ----------
import copy
MAX_REVIEW37=1_800_000
NOTICE_KINDS146=(*NOTICE_KINDS146,'RETURN_CALC37')

def review_subject37(n):
    return f"Bono observado | {n['farm']} | {n['type']} | {mail_period146(n['period'])}"

def review_intro37(n):
    return f"{greeting26()},\n\nDurante la revisión de Control de Gestión hemos identificado observaciones al cálculo del bono de reproductoras. Solicitamos su atención y subsanación en BonoRepro. Una vez corregidas, remitir el cálculo actualizado para la revisión correspondiente."

def review_note37(value):
    return clean(' '.join(str(value or '').split()),'Observaciones',500)

def corporate37(value):
    value=str(value or '').strip().lower()
    return value if email14_valid(value) and value.endswith('@donpollo.pe') else ''

def review_dest37(raw,mode):
    if mode=='prueba':return [TEST_EMAIL146]
    return edited_recipients(raw,mode)

def semantic37(pr,calc):
    # Only provenance and the narrative may change without a new validation.
    lots=[{k:r.get(k) for k in ('lot','code','genetic','model','values','params','calc','base','status','prior20','payment','payment20','source_status20')} for r in calc['lots']]
    obj={'lots':sorted(lots,key=lambda r:r['lot']),'workers':calc['workers'],'totals':calc['totals'],'net':calc['net'],'participants':pr['participants'],'attendance':pr['attendance']}
    return hashlib.sha256(json.dumps(obj,sort_keys=True,ensure_ascii=False,separators=(',',':')).encode()).hexdigest()

def active_review37(pr):
    return next((r for r in pr.get('reviews37',[]) if r['id']==pr.get('review_active37')),None)

def review_workbook37(s,pr):
    from openpyxl import load_workbook
    calc=calculate13(s,pr,pr['calc13']['records'])
    w=load_workbook(io.BytesIO(export_calc13(pr,calc)))
    w['Control'].append(['Huella de cálculo',calc_identity14(pr)])
    w['Control'].append(['Revisión de revisión',pr['revision']])
    out=io.BytesIO();w.save(out);w.close()
    return out.getvalue()

def validate_review_file37(blob,pr):
    if not isinstance(blob,bytes) or not blob or len(blob)>MAX_REVIEW37:raise RuleError('Excel de observaciones inválido o superior al límite.')
    try:
        with zipfile.ZipFile(io.BytesIO(blob)) as z:
            if sum(f.file_size for f in z.infolist())>30_000_000 or any(any(x in f.filename.lower() for x in ('vbaproject','externallinks','embeddings','activex')) for f in z.infolist()):
                raise RuleError('Usa el Excel de BonoRepro sin macros, archivos incrustados ni conexiones externas.')
        w=open_xlsx(blob)
        try:
            if 'Control' not in w.sheetnames:raise RuleError('Descarga primero el Excel de esta revisión.')
            meta={a:b for a,b in w['Control'].iter_rows(min_row=1,max_row=12,max_col=2,values_only=True) if a}
            if meta.get('Expediente')!=pr['id'] or meta.get('Huella de cálculo')!=calc_identity14(pr) or meta.get('Revisión de revisión')!=pr['revision']:
                raise RuleError('El Excel corresponde a otro expediente o revisión. Descarga el archivo vigente, marca las observaciones y vuelve a cargarlo.')
        finally:w.close()
    except RuleError:raise
    except Exception as ex:raise RuleError('No se pudo validar el Excel de observaciones.') from ex

def chunk_events37(pr,u,group,kind,blob):
    if not blob:return []
    raw=base64.b64encode(blob).decode('ascii');parts=[raw[i:i+30000] for i in range(0,len(raw),30000)]
    digest=hashlib.sha256(blob).hexdigest()
    return [event('FILE37',pr['id'],pr['revision']+1,u,pr['farm'],{'group':group,'kind':kind,'index':i,'total':len(parts),'sha256':digest,'data':part}) for i,part in enumerate(parts)]

def blob37(s,group,kind):
    f=s.get('files37',{}).get(group,{}).get(kind)
    if not f:return None
    if len(f['parts'])!=f['total'] or set(f['parts'])!=set(range(f['total'])):raise RuleError('Evidencia incompleta.')
    try:raw=base64.b64decode(''.join(f['parts'][i] for i in range(f['total'])),validate=True)
    except Exception as ex:raise RuleError('Evidencia inválida.') from ex
    if len(raw)>MAX_REVIEW37 or hashlib.sha256(raw).hexdigest()!=f['sha256']:raise RuleError('Huella de evidencia incorrecta.')
    return raw

def review_access37(u,pr):
    return scope(u,pr['farm']) and u['role'] in ('admin','coordinador_cg','asistente_cg')

def review_files37(s,pr,r,u):
    if not review_access37(u,pr):raise RuleError('No autorizado para consultar la evidencia.')
    files=[]
    for kind,label in [('original','Calculo_Original_Revision'),('observed','Calculo_Observado')]:
        b=blob37(s,r['id'],kind)
        if b:files.append((friendly_filename(pr,label+'_'+r['id'][:8]),b))
    if not files or sum(len(b) for _,b in files)>MAX_REVIEW37:raise RuleError('Evidencia ausente o superior al límite.')
    return files

def review_package37(s,n,u):
    pr=s['processes'].get(n['pid']);r=active_review37(pr or {})
    if not pr or not r or r['id']!=n['id'] or len(pr['done'])!=4 or not can_act(u,pr['farm'],'coordinador_cg'):
        raise RuleError('Notificación de observaciones fuera de etapa o perfil.')
    return review_files37(s,pr,r,u)

_apply37_prev=apply
def apply(s,e):
    kind=e['event_type'];pid=e['entity_id'];pr=s.get('processes',{}).get(pid);p=json.loads(e['payload_json'])
    if kind in ('FILE37','RETURN_CALC37'):
        if not pr or pr['status']!='En gestión' or len(pr['done'])!=6 or pr.get('pending_close') or pr.get('review_active37') or e['revision']!=pr['revision']+1 or e['farm']!=pr['farm'] or e['role'] not in ('admin','coordinador_cg') or not e['actor'] or dt.datetime.fromisoformat(e['timestamp']).tzinfo is None:
            raise RuleError('Revisión de Coordinación no autorizada o desactualizada.')
    if kind=='FILE37':
        group=p['group'];k=p['kind'];i=p['index'];total=p['total']
        if not re.fullmatch(r'[a-f0-9]{32}',group) or k not in ('original','observed') or not 0<=i<total<=81 or not re.fullmatch(r'[a-f0-9]{64}',p['sha256']) or not re.fullmatch(r'[A-Za-z0-9+/=]{1,30000}',p['data']):raise RuleError('Fragmento de evidencia inválido.')
        f=s.setdefault('files37',{}).setdefault(group,{}).setdefault(k,{'pid':pid,'revision':e['revision'],'actor':e['actor'],'sha256':p['sha256'],'total':total,'parts':{}})
        if (f['pid'],f['revision'],f['actor'],f['sha256'],f['total'])!=(pid,e['revision'],e['actor'],p['sha256'],total) or i in f['parts']:raise RuleError('Evidencia duplicada o incompatible.')
        f['parts'][i]=p['data'];return
    if kind=='RETURN_CALC37':
        group=e['event_id'];reason=review_note37(p['evidence']);identity,net=approval_ready14(s,pr,6)
        if identity!=p['digest']:raise RuleError('El cálculo cambió.')
        if any(n['pid']==pid and n['state'] in ('En envío','Incierto') for n in s.get('notices14',{}).values()):raise RuleError('Resuelve los avisos en envío o inciertos antes de devolver.')
        mode=mail_policy146(s)['mode']
        for k in ('to','coord','prod'):
            if p[k]!=review_dest37(';'.join(p[k]),mode):raise RuleError('Destinatarios inválidos.')
        original=blob37(s,group,'original');obs=blob37(s,group,'observed')
        if not original or bool(obs)!=p['observed'] or sum(map(len,[original,obs or b'']))>MAX_REVIEW37:raise RuleError('Evidencia incompleta o demasiado grande.')
        for f in s['files37'][group].values():
            if (f['pid'],f['revision'],f['actor'])!=(pid,e['revision'],e['actor']):raise RuleError('Evidencia pertenece a otra revisión.')
        validate_review_file37(original,pr)
        if obs:validate_review_file37(obs,pr)
        calc=calculate13(s,pr,pr['calc13']['records'])
        r={'id':group,'reason':reason,'actor':e['actor'],'at':e['timestamp'],'revision':e['revision'],'digest_before':identity,'semantic':semantic37(pr,calc),'net_before':net,'production_done':copy.deepcopy(pr['done'][5]),'production_approval':copy.deepcopy(pr['approvals14']['5']),'coord':p['coord'],'prod':p['prod'],'delivery':snapshot_delivery146(mail_policy146(s)),'observed':bool(obs),'status':'Pendiente de subsanación'}
        previous=pr['done'][4]['actor']
        _apply37_prev(s,{**e,'event_type':'REOPEN','payload_json':json.dumps({'step':4,'evidence':reason,'notify14':True,'mail146':True},ensure_ascii=False)})
        pr['reviews37']=pr.get('reviews37',[])+[r];pr['review_active37']=group;pr['return_notice36']=group
        n=s['notices14'][group];n.update(activity=STEPS[6][1],return36=True,return37=True,reason36=reason,previous36=previous,source_role36='coordinador_cg',process_status146='Observado',review_net37=net)
        n['delivery146']['recipients']=p['to'];return
    r=active_review37(pr or {})
    if r and kind in ('REOPEN','RESTORE_STAGE_DATA',RECTIFY19,'PROCESS_ARCHIVE14'):
        raise RuleError('Concluye la subsanación vigente antes de devolver, recuperar o rectificar por otra vía.')
    if r and kind in ('COMPLETE','LEVANTE_DRAFT18','PROD_DRAFT20'):
        if s['notices14'][r['id']]['state']!='Aceptado':raise RuleError('Primero debe enviarse y confirmarse el correo de observaciones.')
    if kind in ('MAIL_CLAIM14','MAIL_RESULT14'):
        n=s.get('notices14',{}).get(pid,{})
        if n.get('return37') or n.get('subsanation37'):
            if e['role'] not in ('admin','coordinador_cg' if n.get('return37') else 'asistente_cg'):raise RuleError('Perfil no autorizado para este aviso.')
            if kind=='MAIL_CLAIM14':
                if notice_delivery146(n)['mode']=='prueba' and (p.get('recipients')!=[TEST_EMAIL146] or p.get('cc')):raise RuleError('En prueba solo se permite el buzón de prueba, sin copias.')
                if not p.get('edited147') or not p.get('attachments'):raise RuleError('La notificación requiere su Excel.')
    _apply37_prev(s,e)
    if not r:return
    if kind=='COMPLETE' and pr.get('pending_close') and pr.get('calc13'):
        calc=calculate13(s,pr,pr['calc13']['records'])
        direct=semantic37(pr,calc)==r['semantic']
        correction=pr['calc13']['reference']
        r.update(net_after=calc['net'],digest_after=calc_identity14(pr),direct=direct,correction=correction,status='Corrección registrada · pendiente de correo y cierre',corrected_by=e['actor'],corrected_at=e['timestamp'])
        n=s['notices14'][e['event_id']]
        n['subsanation37']={k:r[k] for k in ('id','reason','net_before','net_after','direct','correction')}
        step=6 if direct else 5
        n.update(next=STEPS[step][1],role=STEPS[step][2],next_role146=STEPS[step][2],due=due(pr['period'],step).isoformat(),completed146=step)
        n['delivery146']={**r['delivery'],'recipients':r['coord' if direct else 'prod']}
    elif kind=='STAGE_CLOSE' and len(pr['done'])==5 and 'direct' in r:
        if r['direct']:
            calc=calculate13(s,pr,pr['calc13']['records'])
            if semantic37(pr,calc)!=r['semantic'] or calc_identity14(pr)!=r['digest_after']:raise RuleError('La información cambió después de la subsanación.')
            pr['done'].append(copy.deepcopy(r['production_done']))
            a=copy.deepcopy(r['production_approval']);a['digest']=r['digest_after'];a['retained37']={'review':r['id'],'previous_digest':r['digest_before'],'at':e['timestamp']}
            pr.setdefault('approvals14',{})['5']=a
        r.update(status='Remitido a Coordinación' if r['direct'] else 'Remitido a nueva validación de Producción',closed_at=e['timestamp'])
        pr.pop('review_active37',None)
    elif kind in ('CANCEL','NOT_APPLICABLE'):
        r.update(status='Expediente cerrado sin pago',closed_at=e['timestamp']);pr.pop('review_active37',None)

_Service37_prev=Service
class Service(_Service37_prev):
    def return_calculation37(self,pid,expected,why,to,coord,prod,observed=None,original=None):
        def build(s):
            pr=checked_process(s,pid,expected,6,self.user)
            allow(self.user,pr['farm'],'coordinador_cg')
            identity,net=approval_ready14(s,pr,6);mode=mail_policy146(s)['mode']
            reason=review_note37(why);group=uuid.uuid4().hex
            generated=review_workbook37(s,pr)
            original_blob=generated if original is None else original
            validate_review_file37(original_blob,pr)
            # Preserve the bytes downloaded in this session, but do not accept
            # user-edited content as the original. Ignore only ZIP/core timestamps.
            if original is not None:
                def fingerprint(blob):
                    with zipfile.ZipFile(io.BytesIO(blob)) as z:
                        return {name:hashlib.sha256(z.read(name)).hexdigest() for name in z.namelist() if name!='docProps/core.xml'}
                if fingerprint(original)!=fingerprint(generated):raise RuleError('El Excel original cambió; descarga nuevamente la versión vigente.')
            if observed:validate_review_file37(observed,pr)
            if len(original_blob)+len(observed or b'')>MAX_REVIEW37:raise RuleError('Los dos Excel juntos no pueden superar 1.8 MB.')
            payload={'evidence':reason,'digest':identity,'to':review_dest37(to,mode),'coord':review_dest37(coord,mode),'prod':review_dest37(prod,mode),'observed':bool(observed)}
            return chunk_events37(pr,self.user,group,'original',original_blob)+chunk_events37(pr,self.user,group,'observed',observed)+[event('RETURN_CALC37',pid,expected+1,self.user,pr['farm'],payload,eid=group)]
        return self.store.commit(build)


def result_prod20(r,typ):
    if r.get('calc'):return r['calc']
    if r.get('calculated'):return r['calculated']
    try:return prod20(r['values'],r['params'],1 if typ==TYPES[1] else 2,preview=True)
    except (RuleError,KeyError,ValueError):
        try:
            c=prod20(r['values'],r['params'],1,preview=True)
            if typ==TYPES[2]:c.pop('base',None)
            return c
        except (RuleError,KeyError,ValueError):return {}
def format_prod20(i,v):
    if blank18(v):return '—'
    if i in PROD20_MONEY:return f'S/ {float(v):,.2f}'
    if i in PROD20_PCT:return f'{float(v):.2%}'
    if i in (31,40):return f'{float(v):.3f}%'
    if i in (24,26,27,33,35,36,41):return f'{float(v):,.0f}'
    if i in (28,29,37,38):return f'{float(v):,.2f}'
    return str(v)
def matrix_html20(records,typ):
    from html import escape
    def safe(v):return escape(str(v),quote=True)
    results=[result_prod20(r,typ) for r in records]
    style=matrix_html18([]).split('<div class="br18-wrap">')[0]
    h=['<div class="br18-wrap"><table class="br18-matrix"><thead><tr><th>Indicador / código de lote</th>']
    for r in records:h.append('<th>'+safe(r['values']['15'])+'</th>')
    h.append('</tr></thead><tbody>')
    for i,label in prod20_rows(typ):
        if i==15:continue
        if i in PROD20_SECTIONS:h.append('<tr class="br18-section"><th>'+safe(PROD20_SECTIONS[i])+'</th>'+'<td></td>'*len(records)+'</tr>')
        cl='total' if i in (46,49,53,54) else 'key' if i in (30,31,39,40) else 'metric' if i in (21,29,38) else ''
        h.append(f'<tr class="{cl}"><th>{safe(label)}</th>')
        for rec,c in zip(records,results):
            val=c.get(str(i)) if i in PROD20_CALC else rec['values'].get(str(i))
            css='missing' if blank18(val) and i in (20,21,24,26,27,31,33,35,36,40,51,56,58) else ''
            if i in (44,45,47,48) and not blank18(val):css='yes' if val>0 else 'no'
            if i in (16,18) and not blank18(val):css='yes' if val=='APLICA BONO' else 'no'
            h.append(f'<td class="{css}">{safe(format_prod20(i,val))}</td>')
        h.append('</tr>')
    return style+''.join(h)+'</tbody></table></div>'

def criteria_book20(w):
    from openpyxl.styles import Font,PatternFill
    sh=w.create_sheet('Criterios Producción')
    sh.append(['CRITERIOS OPERATIVOS HC','PRIMERA ETAPA','SEGUNDA ETAPA'])
    p=params17(TYPES[1])
    for row in [('Semana de referencia STD',p['J5'],p['J6']),('STD COBB',p['K5'],p['K6']),('STD ROSS',p['L5'],p['L6']),('Máximo productividad',p['M5'],p['M6']),('Restricción',p['N5'],p['N6']),('Tope edad evaluada',41,60)]:sh.append(list(row))
    sh.append(['Sanidad (% huevos bomba)','Monto primera etapa','Monto segunda etapa'])
    for a,b in HEALTH13:sh.append([float(a),b,b])
    for row in range(9,14):sh.cell(row,1).number_format='0.00000'
    sh.append(['Cargo','ROSS','COBB'])
    for role,factor in BONUS_FACTORS['Producción']['ROSS'].items():sh.append([role,factor,BONUS_FACTORS['Producción']['COBB'][role]])
    sh.append(['Faltas','Factor',''])
    for n in range(7):sh.append([n,absence_factor(n)])
    sh.append(['Fuente: hoja operativa J5:N6; criterios C70:D74 y C86:D90; 2_Datos.'])
    sh.append(['La hoja descriptiva menciona 60 semanas; se conservan los parámetros del HC operativo (55).'])
    for n in (1,8,14,23):
        for cell in sh[n]:cell.fill=PatternFill('solid',fgColor='094780');cell.font=Font(color='FFFFFF',bold=True)
    sh.column_dimensions['A'].width=72
    for c in ('B','C'):sh.column_dimensions[c].width=24
    return sh

def matrix_sheet20(w,records,typ,template=False):
    from openpyxl.styles import Font,PatternFill,Alignment,Protection,Border,Side
    from openpyxl.utils import get_column_letter as L
    from openpyxl.worksheet.datavalidation import DataValidation
    sh=w.create_sheet('Producción',0);sh.sheet_view.showGridLines=False;sh.freeze_panes='C16'
    sh['B2']='PRODUCCIÓN · '+('PRIMERA ETAPA' if typ==TYPES[1] else 'SEGUNDA ETAPA')
    sh['B2'].font=Font(size=15,bold=True,color='094780')
    sh['B4']='Perfil operativo HC · 41/55 semanas; edad máxima de evaluación 60.'
    sh.column_dimensions['A'].width=22;sh.column_dimensions['B'].width=58
    criteria_book20(w);p="'Criterios Producción'!"
    for j,r in enumerate(records,3):
        col=L(j);sh.column_dimensions[col].width=23;c=result_prod20(r,typ)
        for i,label in prod20_rows(typ):
            if j==3:
                sh.cell(i,1,PROD20_SECTIONS.get(i,''));sh.cell(i,2,label)
            val=c.get(str(i)) if i in PROD20_CALC else r['values'].get(str(i))
            cell=sh.cell(i,j,val)
            if isinstance(val,str):cell.data_type='s'
            cell.number_format='0.00%' if i in PROD20_PCT else '"S/ "#,##0.00' if i in PROD20_MONEY else '0.00000' if i in (31,40) else '#,##0.00' if i in (28,29,37,38) else '#,##0' if i in (24,26,27,33,35,36,41) else 'General'
            if template and i in prod20_inputs(typ):cell.protection=Protection(locked=False)
        if template:
            def f(i,formula):sh.cell(i,j,formula)
            for n,age,eggs,pop,hb,aa,std,ratio,gate,valid,prod,san,total,st,param,maxage in [(1,24,26,27,31,28,29,30,16,25,44,45,46,56,'B',41)]+([(2,33,35,36,40,37,38,39,18,34,47,48,49,58,'C',60)] if typ==TYPES[2] else []):
                a,e,pp,b,stc=[f'{col}{i}' for i in (age,eggs,pop,hb,st)]
                f(aa,f'=IF(OR(COUNT({e},{pp})<2,{pp}<=0),"",{e}/{pp})')
                f(std,f'=IF(OR({pp}="",{col}21="",{pp}<=0),"",{pp}*IF({col}21="COBB",{p}${param}$3,{p}${param}$4))')
                f(ratio,f'=IF(OR({col}{std}="",{e}="",{col}{std}=0),"",{e}/{col}{std})')
                cond=f'{a}>=41' if n==1 else f'OR({col}20="CERRADO",MIN({a},60)<=60)'
                f(gate,f'=IF(OR({a}="",{col}{ratio}="",{col}20=""),"",IF(AND({col}{ratio}>={p}${param}$6,{cond}),"APLICA BONO","NO APLICA"))')
                f(valid,f'=IF({col}{gate}="","",IF({col}{gate}="APLICA BONO","Cumple el objetivo","No cumple el objetivo"))')
                f(prod,f'=IF({col}{gate}="","",IF({col}{gate}="APLICA BONO",MIN({col}{ratio}*{p}${param}$5,{p}${param}$5),0))')
                f(san,f'=IF(OR({col}{gate}="",{b}=""),"",IF({col}{gate}="APLICA BONO",VLOOKUP({b},{p}$A$9:$C$13,{2 if n==1 else 3},TRUE),0))')
                f(total,f'=IF(OR(COUNT({col}{prod},{col}{san})<2,{stc}=""),"",IF({stc}="NO APLICA",0,SUM({col}{prod}:{col}{san})))')
            if typ==TYPES[2]:
                f(53,f'=IF(COUNT({col}46,{col}49,{col}51)<3,"",SUM({col}46,{col}49)-{col}51)')
                f(54,f'=IF(COUNT({col}46,{col}49)<2,"",SUM({col}46,{col}49))')
            for i,choices in ((21,'ROSS,COBB'),(20,'CERRADO,ACTIVO'),(56,'PENDIENTE,PAGADO,NO APLICA'),(58,'PENDIENTE,PAGADO,NO APLICA')):
                if i not in prod20_inputs(typ):continue
                dv=DataValidation(type='list',formula1='"'+choices+'"',allow_blank=True);dv.showErrorMessage=True;sh.add_data_validation(dv);dv.add(sh.cell(i,j))
    for i,label in prod20_rows(typ):
        sh.row_dimensions[i].height=32 if i in (25,34) else 22
        for j in range(1,len(records)+3):
            cell=sh.cell(i,j);fill='70A94A' if i==15 else 'FFE292' if i in (30,31,39,40) else 'D9D9D9' if i in (21,29,38) else 'DDEED3' if i in (46,49,53,54) else 'FFF1D5' if template and j>=3 and i in prod20_inputs(typ) else 'FFFFFF'
            if not template and j>=3 and i in (44,45,47,48) and isinstance(cell.value,(int,float)):fill='C6E0B4' if cell.value>0 else 'FCE1DD'
            cell.fill=PatternFill('solid',fgColor=fill);cell.font=Font(size=11,bold=j<=2 or i in (15,30,39,46,49,53,54),color='FFFFFF' if i==15 else '203548')
            cell.alignment=Alignment(horizontal='left' if j<=2 else 'right',vertical='center',wrap_text=True)
            cell.border=Border(bottom=Side(style='thin',color='C7D0D6'),right=Side(style='thin',color='C7D0D6'))
    if template:sh.protection.sheet=True
    sh.sheet_properties.pageSetUpPr.fitToPage=True;sh.page_setup.orientation='landscape';sh.page_setup.fitToWidth=1;sh.page_setup.fitToHeight=1
    return sh

def template_prod20(pr,s,records):
    from openpyxl import Workbook
    w=Workbook();w.remove(w.active);matrix_sheet20(w,records,pr['type'],True)
    meta=w.create_sheet('Control Producción')
    for k,v in [('Formato',RT20),('Expediente',pr['id']),('Revisión',pr['revision']),('Tipo',pr['type'])]:meta.append([k,v])
    raw=json.dumps(records,ensure_ascii=False,separators=(',',':'))
    for j in range(0,len(raw),28000):meta.append(['Fuente '+str(j//28000),raw[j:j+28000]])
    meta.sheet_state='hidden'
    guide=w.create_sheet('Instrucciones')
    for line in ['Completa las celdas de entrada. Los resultados se recalculan en la aplicación.','Huevos bomba se escribe como 0.20 si es 0.20%; no usar formato porcentual.','En segundo bono, los datos de primera etapa se recuperan del expediente anterior si existe. Confirma la base previa realmente registrada.','No copies faltas ni aprobaciones de primera etapa.','La celda en blanco no equivale a cero. Estado de pago: PENDIENTE cuando corresponde un nuevo pago.']:
        guide.append([line])
    guide.column_dimensions['A'].width=115
    b=io.BytesIO();w.save(b);w.close();return b.getvalue()

def export_prod20(w,pr,calc):
    matrix_sheet20(w,calc['lots'],pr['type'])
    add_pay_matrix18(w,calc);w['4_Pago Levante'].title='4_Pago Produccion'
    sh=w.create_sheet('Origen Producción');sh.append(['LOTE','INDICADOR','FUENTE','VALOR UTILIZADO','VALOR HC GUARDADO'])
    for r in calc['lots']:
        for k,origin in r.get('source_cells',{}).items():
            sh.append([r['code'],PROD20_LABEL.get(int(k),k),origin,r['values'].get(k),r.get('original_values',{}).get(k)])
        link=r.get('prior20')
        if link:sh.append([r['code'],'Primera etapa vinculada',link['id']+' · revisión '+str(link['revision']),link['status'],link['period']])
        for pay in r.get('payment20',[]):sh.append([r['code'],'Referencia de hoja de pago (no monto objetivo)','4_Pago Produccion!'+pay['column'],pay['base'],pay['first']+' / '+str(pay['second']) if isinstance(pay['first'],str) else str(pay['first'])+' / '+str(pay['second'])])
    from openpyxl.styles import Font,PatternFill
    for cell in sh[1]:cell.fill=PatternFill('solid',fgColor='094780');cell.font=Font(color='FFFFFF',bold=True)
    for row in sh.iter_rows(min_row=2):
        for cell in row:
            if isinstance(cell.value,str):cell.data_type='s'
    for c,ww in [('A',15),('B',55),('C',62),('D',24),('E',24)]:sh.column_dimensions[c].width=ww
    sh.freeze_panes='C2';sh.auto_filter.ref=sh.dimensions


def same_draft21(saved,records):
    if not saved:return False
    def canonical(items):
        return sorted(items,key=lambda r:r['lot'])
    return canonical(saved.get('records',[]))==canonical(records)

def mail_result21(result,context='Correo'):
    if result=='Aceptado':return 'success',context+': aceptado por el servidor. No confirma entrega final.'
    if result=='Rechazado':return 'error',context+': rechazado por el servidor. Revisa Correos antes de reintentar.'
    return 'warning',context+': envío no confirmado. Verifica el buzón y el estado del aviso antes de repetir.'

# V4.1 · Guías de aprendizaje. Selectores y textos controlados por la app.
# La lógica de ayuda no lee ni escribe Google Sheets, ni ejecuta operaciones.
def key150(prefix):
    return '[class*="st-key-'+prefix+'"]'

def step150(title,description,*prefixes):
    return title,description,','.join(key150(k) for k in prefixes)

def fallback150(target,fallback):
    a=key150(target); b=key150(fallback)
    return a+',body:not(:has('+a+')) '+b

def guide_step41(title,description,targets=(),fallback=None):
    selector=','.join(key150(k) for k in targets)
    if fallback:
        back=key150(fallback)
        selector += (',body:not(:has(:is('+selector+'))) ' if selector else '')+back
    return title,description,selector

def create_guide150(method=None):
    steps=[
        step150('Granja del expediente','Selecciona la granja correspondiente. La lista respeta tu ámbito de acceso.','new_pr_farm'),
        step150('Periodo y tipo de bono','Indica año, mes y Levante, Producción · Primera etapa o Producción · Segunda etapa. Cada etapa tiene su propio expediente.','new_year15','new_month15','new_type15'),
        step150('Lotes ya registrados','Selecciona los lotes existentes. Puedes usar Seleccionar todos los lotes disponibles. Si necesitas códigos nuevos, activa Agregar otros lotes por texto o Excel.','new_lots15_','all_lots147_','new_add15_')]
    if method!='Sin lotes nuevos':
        steps.append(('Cómo ingresar lotes','Escribe o pega códigos de lote; si las genéticas son distintas, selecciona Importar Excel.',key150('new15_')+'[class*="_method"],'+key150('new_add15_')))
        if method in (None,'Importar Excel'):
            steps += [('Descargar y completar formato','Descarga el formato de lotes, completa código y genética, una fila por lote, y súbelo sin cambiar su estructura.',key150('new15_')+'[class*="_download"],'+key150('new15_')+'[class*="_file_"]')]
        if method in (None,'Escribir o pegar códigos'):
            steps += [('Códigos y genética','Pega los códigos separados por coma, punto y coma o línea. Selecciona la genética común.',key150('new15_')+'[class*="_codes_"],'+key150('new15_')+'[class*="_gen_"]')]
    steps.append(guide_step41('Crear y continuar al cierre de lotes','Revisa el número de lotes. Crea una sola vez; si hay un lote duplicado en el mismo tipo de bono, corrige la selección. La creación no confirma el cierre.',('create15',),'new_lots15_'))
    return steps

def payroll_guide150():
    return [
        guide_step41('Planilla de Gestión Humana','Abre el panel de planilla en Enviar lotes para bonos o Registrar participantes. Sube el archivo habitual actualizado, hoja BD. No es obligatorio que el nombre indique el corte.',('master_upload',),'guide41_payroll_context'),
        guide_step41('Mes de referencia y validación','Si el archivo no indica corte, selecciona el mes. Revisa las filas identificadas, errores y candidatos; las faltas sin corte no se asumen como históricas.',('master_reference',),'master_upload'),
        guide_step41('Confirmar y guardar la versión','Verifica DNI y planilla autorizada. Si existe una versión distinta del mismo periodo, confirma la nueva versión. Una planilla idéntica no se vuelve a guardar.',('id_confirm_','replace_','guide41_save_master'), 'master_upload')]
    
def activity_guide150(i,excel=False,has_payroll=True,typ=None,participant_mode=None,personal=True,subsanation=False):
    if i in (0,1):
        steps=[step150('Sustento de la actividad','Elige Una constancia para todos o Excel por lote. Usa la segunda opción para registrar referencias individuales.','stage15_mode_')]
        if excel:
            steps += [step150('Descargar formato precargado','Conserva los lotes y su genética; completa las referencias en las celdas editables.','stage15_down_'),
                      step150('Subir y validar','Carga el .xlsx completado. Corrige las observaciones hasta que todos los lotes sean válidos.','stage15_up_'),
                      step150('Confirmar actividad','Pulsa Confirmar cierre de lotes y continuar o Confirmar envío de lotes y continuar. Queda guardada, pero no habilita la siguiente etapa hasta enviar el correo y cerrar.','stage15_save_')]
        else:
            steps += [('Referencia o constancia común','Escribe un sustento válido para todos los lotes y confirma. Tras guardar, debe enviarse el correo y cerrarse la actividad.', '[data-testid="stForm"]:has('+key150('stage15_ref_')+')')]
        return steps
    if not personal:
        return [step150('Datos de personal deshabilitados','Solicita al administrador habilitar el tratamiento de datos personales antes de registrar o revisar esta actividad. La guía no puede habilitarlo.','work146')]
    if i==2:
        if not has_payroll:return [step150('Planilla pendiente','Gestión Humana, Coordinación o Administración con acceso a todas las granjas debe importar una planilla autorizada. No vuelvas a crear el bono.','work146')]
        steps=[step150('Planilla de referencia','Selecciona la versión mensual disponible; el maestro identifica candidatos, no beneficiarios ni su granja de participación.','part_period_')]
        if typ in (None,TYPES[2]):
            steps.append(guide_step41('Segunda etapa: recuperar sugerencias','Si existe una primera etapa vinculada, se sugieren trabajadores, cargos y participaciones. Verifica la lista, recupera sugerencias solo si hace falta y ajusta al nuevo corte. No se reutiliza la asistencia.',('seed20_',),'part_period_'))
        steps.append(step150('Cómo agregar participantes','Pegar DNI es útil para 30–40 personas; Buscar personal permite elegir individualmente; Importar Excel permite cargar una lista con cargo y porcentajes.','part_mode_'))
        if participant_mode in (None,'Pegar DNI'):
            steps.append(guide_step41('Pegar DNI y agregar encontrados','Copia DNI como texto, separados por líneas, espacios, coma o punto y coma. Revisa no encontrados, duplicados y pulsa Agregar todos los encontrados.',('part_bulk_','part_bulk_add_'),'part_mode_'))
        if participant_mode in (None,'Buscar personal'):
            steps.append(guide_step41('Buscar y seleccionar','Busca DNI, nombre o apellido; selecciona trabajadores y pulsa Agregar seleccionados.',('part_search_','part_select_','part_add_'),'part_mode_'))
        if participant_mode in (None,'Importar Excel'):
            steps.append(guide_step41('Importar lista desde Excel','Descarga el formato vacío, completa DNI, cargo y porcentajes, sube el archivo y pulsa Agregar desde Excel. No incorpores filas duplicadas.',('dpart_','upart_','part_import_'),'part_mode_'))
        steps += [
            guide_step41('Cargo de bono y participación','En Participantes seleccionados, revisa cada cargo de bono y los porcentajes por lote. En pantalla escribe 75 para 75%; deja en blanco si no participó en ese lote. Si todo es cero, registra 0 explícitamente.',('part_editor_',),'part_mode_'),
            guide_step41('Descargar matriz precargada','Completar participación en Excel contiene solo las personas seleccionadas. Descarga la matriz con sus cargos y porcentajes; registra los porcentajes en el formato del Excel.',('part_export_selected_',),'part_mode_'),
            guide_step41('Subir matriz completada','Sube el Excel y pulsa Validar y actualizar matriz. Si el DNI falta o sobra, revisa el cuadro de observaciones, corrige y vuelve a subir. No se cambia la matriz si hay errores.',('part_replace_upload_','part_replace_'),'part_mode_'),
            guide_step41('Ajustar la selección','Aplica cambios de la matriz local, retira seleccionados si corresponde o deshaz la última importación si está disponible. Nada de esto confirma el expediente.',('part_apply_','part_remove_','part_del_','part_undo_'),'part_mode_'),
            guide_step41('Confirmar participantes','Revisa todas las asignaciones válidas y marca la confirmación. Pulsa Confirmar participantes una sola vez; luego se habilita el correo de esta actividad.',('cp_','sp_'),'part_editor_')]
        return steps
    if i==3:return [
        step150('Participantes recuperados e intervalo','No vuelvas a registrar personas. Verifica los participantes, cargos y lotes de Producción. Escribe mes inicial y final en AAAA-MM, según el periodo real.','att_start_','att_end_'),
        step150('Descargar formato de asistencia precargado','Completa únicamente las faltas verificadas por persona y lote. Celdas vacías equivalen a 0. No cambies DNI ni estructura; el histórico sugerido no sustituye la verificación.','datt_'),
        step150('Subir asistencia completada','Carga el .xlsx, corrige las observaciones y verifica la matriz de faltas. No es necesario volver a cargar la planilla aunque falten meses históricos.','uatt_'),
        guide_step41('Confirmar asistencia','Marca la declaración de Gestión Humana y confirma la asistencia. Guarda una sola vez; la siguiente etapa depende del aviso y cierre.',('ca_','sa_'),'uatt_')]
    if i==4:
        lev=typ==TYPES[0]; prod=typ in TYPES[1:]
        steps=[]
        if subsanation:
            steps.append(step150('Revisar observaciones y evidencia','Abre Observaciones y subsanaciones de Control de Gestión. Descarga el Excel original y el marcado, si existe. El Excel marcado es evidencia; corrige en la herramienta oficial.','guide41_review_history'))
        if typ==TYPES[2] or typ is None:
            steps.append(guide_step41('Segunda etapa: base anterior','Comprueba la primera etapa vinculada y la base ya pagada. Si no existe expediente anterior, importa el HC o registra y sustenta los datos históricos. No dupliques pagos.',('calc13_input_',),'work146'))
        steps += [
            guide_step41('Importar HC o descargar plantilla','Utiliza el HC de la etapa o la plantilla de BonoRepro. Los lotes, participantes y faltas ya vienen del expediente. Descarga la plantilla y revisa los indicadores de entrada.',('calc13_template_','calc13_input_'),'work146'),
            guide_step41('Completar o editar indicadores','Abre la matriz de indicadores, verifica unidades y fuente. No sustituyas indicadores pendientes por cero. '+('Uniformidad de 0 a 100 y pesos en kg.' if lev else 'En Producción, huevos bomba: 0.20 representa 0.20%; confirma el estado de pago solo si corresponde.' if prod else 'Revisa las unidades del tipo de bono seleccionado.'),('lev18_editor_','prod20_editor_','pending20_'),'calc13_input_'),
            guide_step41('Guardar borrador','Guarda el borrador si necesitas continuar más tarde. No constituye cálculo definitivo ni abre la etapa siguiente.',('lev18_draft_','prod20_draft_'),'calc13_input_'),
            guide_step41('Criterios y distribución','Consulta los criterios de pago de la etapa, matriz por lote, factores por cargo y faltas, alertas, propuesta total y distribución por trabajador. Corrige los bloqueos sin alterar criterios para forzar importes.',('guide41_criteria','guide41_calc_distribution','calc13_export_'),'calc13_input_'),
            guide_step41('Descargar cálculo y sustentar','Descarga el Excel calculado, consigna el sustento y confirma datos, criterios y ausencia de duplicidad. Si faltan controles, resuelve las alertas antes de avanzar.',('calc13_export_','calc13_ref_','calc13_ok_'),'calc13_input_'),
            guide_step41('Registrar cálculo del bono','Pulsa Registrar cálculo de Levante o de Producción. '+('Si se trata de subsanación, explica la corrección en el sustento: el sistema determina si conserva la validación de Producción o requiere nueva validación.' if subsanation else 'El cálculo queda guardado, pendiente del correo con el Excel completo y del cierre.'),('calc13_save_',),'calc13_input_')]
        return steps
    if i in (5,6,7,8):
        steps=[guide_step41('Ver distribución y cálculo','Activa Ver distribución y cálculo y abre sus detalles. Revisa la propuesta conciliada por lote y DNI, criterios y antecedentes. Si no aparece, atiende primero la advertencia.',('show_approval146_',),'work146'),
               guide_step41('Revisar Excel de cálculo','Si desplegaste la distribución, descarga el Excel de revisión y contrasta los importes. No cambies el cálculo desde la aprobación.',('calc13_export_approval14_',),'show_approval146_')]
        if i==8:
            steps += [guide_step41('Fecha efectiva e importe pagado','Registra la fecha real del pago fuera de BonoRepro y el importe efectivamente pagado. El importe debe coincidir a centavos con la propuesta autorizada; un pago parcial no permite cerrar.',('guide41_pay_date','guide41_pay_amount'),'work146'),
                      guide_step41('Registrar pago','Ingresa la referencia y confirma que todos recibieron íntegramente el importe autorizado. Pulsa Registrar pago; la app no transfiere dinero. Después envía la confirmación de pago y cierra la etapa.',('guide41_approval_form',),'work146')]
        else:
            labels={5:'Validar y continuar',6:'Confirmar conformidad',7:'Aprobar incentivo'}
            steps += [guide_step41(labels[i],'Si todo está correcto, escribe el sustento de la decisión, marca la confirmación y registra. Si hay observaciones, usa la ruta de observaciones de esta etapa, no apruebes. Tras registrar, envía el correo y cierra.',('guide41_approval_form',),'work146')]
        return steps
    return []

def mail_guide41(i,state_name='Pendiente',mode='oficial',variant='stage',can_send=True,has_attachment=None):
    if not can_send:
        return [step150('Notificación pendiente de otro responsable','Estado: '+str(state_name)+'. Solo el perfil autorizado puede enviar y cerrar; solicita al responsable que complete el aviso. No repitas el registro.','work146')]
    if state_name=='Aceptado':
        if variant=='stage':
            return [guide_step41('Cerrar etapa y habilitar siguiente','El servidor aceptó el correo; eso no confirma la entrega final. Pulsa Cerrar etapa y habilitar siguiente una sola vez. En Gestión Humana finaliza el expediente después de esta acción.',('close_',),'guide41_stage_mail')]
        return [step150('Observaciones notificadas','El correo fue aceptado. El responsable puede atender la actividad devuelta; consulta su estado sin crear otro expediente.','work146')]
    if state_name!='Pendiente':
        return [step150('No repetir un aviso sin verificar','Estado del aviso: '+str(state_name)+'. Verifica el buzón y solicita al administrador gestionar Correos. Solo reabre un intento si comprobaste que no fue enviado.','guide41_stage_mail' if variant=='stage' else 'guide41_return_mail')]
    if variant=='review':
        return [step150('Correo de observaciones de Coordinación','Revisa los destinatarios Para y CC; en prueba están restringidos. Edita asunto y mensaje sin eliminar las observaciones formales.','review_to37_','review_cc37_','review_sub37_','review_note37_'),
                guide_step41('Evidencia y vista previa','Verifica la lista de adjuntos (Excel original y marcado si se cargó), activa Vista previa y comprueba el contenido.',('review_preview37_',),'guide41_return_mail'),
                guide_step41('Enviar correo de observaciones','Confirma destinatarios y contenido. Envía el correo; solo una vez aceptado se habilita la subsanación. Si falla, verifica el aviso antes de reintentar.',('review_ok37_','review_send37_'),'guide41_return_mail')]
    if variant=='return':
        return [guide_step41('Notificación de devolución','Abre el aviso, verifica las observaciones y el destinatario que quedó registrado al devolver la actividad. Gerencia General puede modificar el asunto y mensaje de su correo.',('ggsub_','ggnote_'),'guide41_return_mail'),
                guide_step41('Enviar correo de observaciones','Pulsa Enviar correo de observaciones. Verifica estado Aceptado. No apruebes ni registres otra devolución para volver a enviar.',('send_return36_',),'guide41_return_mail')]
    attach={2:'Matriz de participantes / formato de asistencia',3:'Asistencia validada',4:'Excel completo con cálculo y datos del bono',5:'Excel del bono validado',6:'Resumen ejecutivo para Gerencia General',7:'Relación de personas e importes autorizados para Gestión Humana',8:'Consolidado final del pago'}
    steps=[step150('Información registrada, no volver a guardar','El expediente conserva la actividad. Envía el aviso de esta etapa y después ciérrala; no repitas la carga o confirmación.','guide41_stage_mail'),
           guide_step41('Para y CC','Revisa destinatarios corporativos y copias. '+('Estás en modo prueba: conserva las restricciones del formulario y la indicación de prueba. No autoriza un pago.' if mode=='prueba' else 'Estás en modo oficial: valida cuidadosamente a quién se envían los datos.'),('mail_to_','mail_cc_'),'guide41_stage_mail'),
           guide_step41('Asunto y mensaje','Edita el asunto y mensaje disponible. La información generada (lotes, importes, resultados y firma) procede de los datos guardados.',('mail_sub_','mail_closure23_','mail_enabled28_','mail_part30_','mail_att32_','mail_calc33_','mail_paid1911_','mail_intro198_','mail_intro195_','mail_note_'),'guide41_stage_mail')]
    if i in attach and has_attachment is not False:
        steps += [guide_step41('Comprobar adjunto',attach[i]+'. Descarga el Excel que se adjuntará y verifica que corresponda al expediente. Si aparece la casilla de adjunto opcional, actívala solo cuando corresponda.',('mail_download_','mail_att_'),'guide41_stage_mail')]
    steps += [guide_step41('Vista previa del correo','Activa Vista previa del correo. Revisa contenido, destinatarios, copias, adjuntos y modo. Si hay errores de validación, corrígelos antes de enviar.',('mail_preview_',),'guide41_stage_mail'),
              guide_step41('Confirmar destinatarios y enviar','Marca la confirmación y pulsa Enviar correo. Espera el resultado. En práctica o con correo deshabilitado no se puede enviar; no fuerces el avance.',('mail_ok_','mail_send_'),'guide41_stage_mail')]
    return steps

def observation_guide41(route):
    if route=='cg':
        return [step150('Observar el bono y devolver al asistente de cálculo','Abre este panel, no la devolución genérica. Descarga el Excel completo para revisar; el cálculo y validación anteriores se conservan como evidencia.','guide41_review_return'),
                guide_step41('Marcar Excel y registrar observaciones','Escribe observaciones concretas, adjunta opcionalmente el .xlsx marcado (máximo 1.8 MB entre ambos libros), revisa los tres correos y confirma Registrar observaciones. El archivo marcado no modifica el cálculo.',('guide41_review_form',),'guide41_review_return'),
                step150('Notificar y recibir subsanación','Envía el aviso pendiente. Si el cálculo subsanado no cambia los datos o resultados validados, retorna a Coordinación; si cambia, requiere nueva validación de Producción.','guide41_review_return')]
    who='Coordinación de Control de Gestión' if route=='gg' else 'el responsable de la actividad anterior'
    return [step150('Observar y devolver','Abre el panel de observaciones. Escribe el motivo concreto y revisa el correo de '+who+'. La devolución invalida las revisiones posteriores correspondientes.','guide41_return_panel'),
            guide_step41('Registrar observaciones y devolver','Marca la confirmación, luego registra una sola vez. El aviso de devolución queda pendiente; envíalo desde la nueva actividad. No registres aprobación cuando hay observaciones.',('guide41_return_form',),'guide41_return_panel')]

def rectify_guide41():
    return [
        step150('Rectificar bono activo','En Acciones, elige Rectificar bono activo. Conserva etapas y datos previos según corresponda. No se rectifican bonos pagados.','action146_'),
        guide_step41('Elegir trabajador','Selecciona modificar/retirar o agregar trabajador, busca por DNI o nombre y escoge sus lotes.',('rect_mode_','rect_dni_','rect_lots_'),'action146_'),
        guide_step41('Rectificar cargo, participación o faltas','Corrige cada asignación y faltas solo si ya están registradas. Puedes aplicar un mismo cargo a sus lotes, quitar un lote o retirar al trabajador.',('rect_bulk_','rect_role_','rect_r_','rect_p_','rect_f_','rect_remove_','rect_del_'),'rect_dni_'),
        guide_step41('Motivo y recálculo','Escribe el sustento obligatorio (ejemplo: el cargo correcto es Volante alimento, no Galponero). Revisa bono anterior, corregido, total e invalidaciones si ya hay cálculo.',('rect_reason_',),'rect_dni_'),
        guide_step41('Guardar rectificación','Confirma cambios e importes. Guarda una vez; si hay cálculo afectado, vuelve a notificar/cerrar y a validar las aprobaciones invalidadas. El histórico conserva ambas versiones.',('rect_confirm_','rect_save_'),'rect_reason_')]

def action_guide41(action):
    if action=='Rectificar bono activo':return rectify_guide41()
    steps=[step150('Acción a realizar','Elige una acción permitida para este bono. Registrar observación no devuelve la actividad; cancelar o no aplica cierra sin pago; retirar es administrativo y conserva auditoría.','action146_')]
    if action=='Devolver actividad anterior':
        steps.append(step150('Actividad a devolver','Selecciona una actividad anterior; las revisiones posteriores quedan sin vigencia. Utiliza los paneles específicos en Continuar para avisos de observación.','target146_'))
    steps += [('Sustento obligatorio','Indica el motivo, revisa el efecto sobre el expediente y confirma únicamente si corresponde. La guía no ejecuta esta acción.','[data-testid="stForm"]:has('+key150('br150_actionref_')+')')]
    return steps

def page_guide41(page,can_create=False,admin=False,can_payroll=False,can_audit=False):
    if page=='Centro de gestión':
        return [step150('Filtrar bonos','Selecciona periodo, granja y tipo. Si no hay resultados, ajusta estos filtros.','home_period','home_farm','home_type'),
                step150('Mis actividades y finalizados','Usa Mis actividades para encontrar las que te corresponden; Todos los bonos muestra el seguimiento y Finalizados los cerrados.','home_scope148'),
                guide_step41('Abrir expediente','Cada tarjeta muestra el avance, responsable y fecha límite. Abre el expediente que necesitas.',('open_',),'home_scope148')]+([step150('Iniciar nuevo bono','Si no existe el expediente, puedes crearlo desde aquí.','home_new')] if can_create else [])
    if page=='Expedientes':
        return [step150('Seleccionar expediente','Elige un bono, revisa su actividad actual. Si no existe y tienes permisos, crea uno nuevo.','exp_select','new145','new_empty145'),step150('Vistas del expediente','Continuar muestra la actividad actual; Consultar permite revisar datos; Acciones solo aparece si tu perfil puede actuar.','exp_view146_')]
    if page=='Catálogo de lotes':
        steps=[step150('Seleccionar granja','Consulta los lotes registrados de esta granja.','catalog_farm')]
        if can_create:
            steps += [guide_step41('Registrar uno o varios lotes','Abre Registrar lotes. Pega códigos o importa Excel; asigna genética y revisa los existentes. Guarda una sola vez.',('guide41_catalog_register',),'catalog_farm'),
                      guide_step41('Guardar lotes','Revisa la lista y pulsa Guardar lotes. Los existentes se reutilizan. Si no aparece el botón, completa y valida el ingreso.',('save_catalog15_',),'guide41_catalog_register')]
        steps += [guide_step41('Buscar y abrir expediente','Busca el código del lote; si está vinculado a un bono, selecciona lote y tipo para abrirlo.',('lot_search_','catalog_check146_','catalog_bono146_','open_lot146_'),'catalog_farm')]
        if admin:steps += [guide_step41('Retirar lote incorrecto','Solo el administrador puede retirar lotes sin expedientes vinculados. Selecciona lote, sustenta y confirma; conserva la auditoría.',('guide41_archive_lot',),'catalog_farm')]
        return steps
    if page=='Histórico y auditoría':
        steps=[step150('Filtrar el histórico','Selecciona periodo, granja y tipo; Todos permite ver otros periodos.','history_period','history_farm','history_type'),
               guide_step41('Descargar reporte operativo Excel','Exporta los expedientes de la selección. Si no hay datos, cambia los filtros.',('report_operativo',),'history_period')]
        if can_audit:steps += [step150('Registro de actividades','Alterna Histórico de bonos y Registro de actividades. Revisa revisión, usuario, perfil, sustento y fecha.','hist146')]
        if can_payroll:steps += [guide_step41('Historial de planillas','Abre el historial, selecciona periodo y versión; busca por DNI, nombre o cargo y consulta equivalencias. No altera lo confirmado en expedientes.',('guide41_payroll_history','master_period','master_version_','master_query','history_roles148'),'history_period')]
        return steps
    if page=='Calendario':return [step150('Calendario de actividades','Consulta las nueve actividades, fechas previstas y responsables. Las actividades pueden realizarse antes de la fecha prevista; respetan su orden.','guide41_calendar')]
    if page=='Correos':
        return [
            step150('Modo y estado de correo','Solo Administración: revisa si el correo está habilitado. Cambia Prueba/Oficial únicamente con autorización; conserva el modo de los avisos ya registrados.','guide41_mail_policy'),
            step150('Destinatarios y guardar configuración','Revisa destinatarios base y adicionales. Confirma antes de guardar; el modo se aplica a nuevos avisos.','guide41_mail_policy'),
            step150('Enviar correo de prueba y ver ejemplo','Ver ejemplo no envía nada. Enviar correo de prueba usa la configuración definida; está bloqueado en práctica.','sample_send146','sample_preview146'),
            guide_step41('Bandeja de avisos','Filtra Por gestionar o Todos. Aceptado significa que el servidor aceptó el mensaje, no que se entregó finalmente. Gestiona el aviso correcto.',('mail_filter146','mail_select146'),'guide41_mail_queue'),
            guide_step41('Enviar o reabrir un aviso','Si está pendiente, confirma destinatarios cuando se requiera y envía. Si está incierto, rechazado o en envío, verifica primero que no salió; registra sustento para reabrir. No dupliques.',('mail_send146_','guide41_retry_form'),'guide41_mail_queue')]
    if page=='Administración':
        return [step150('Conexión y usuarios','Consulta el entorno de datos y actualiza la información. Los usuarios se administran mediante Secrets; no desde esta lista.','guide41_admin_conn'),
                step150('Registros retirados','Revisa lotes y expedientes retirados, su motivo y auditoría. No desaparecen del registro de cambios.','guide41_admin_removed')]
    return []

def guide_context41(p,state,u,can_do,personal,can_payroll):
    """Devuelve fase y permiso de guía usando solo estado ya cargado."""
    i=len(p['done'])
    if p['status']!='En gestión':return 'finished',None,False
    notices=state.get('notices14',{})
    r=notices.get(p.get('return_notice36'),{})
    if r and r.get('state') not in ('Aceptado','Cancelado'):
        source=can_act(u,p['farm'],r.get('source_role36','')) if not r.get('return37') else can_act(u,p['farm'],'coordinador_cg') and personal
        if r.get('return37') and p.get('review_active37') or r.get('gg38') and i==6 or source:
            return 'return-review' if r.get('return37') else 'return',r,source
    pending=p.get('pending_close')
    if pending:return 'mail',notices.get(pending['notice'],{}),can_do
    if i in (1,2) and can_payroll and not state.get('payrolls'):return 'payroll',None,True
    if not can_do:return 'readonly',None,False
    if i>=2 and not personal:return 'personal-blocked',None,False
    return 'activity',None,True

if __name__ == "__main__" and sys.argv[1:] == ["--crear-usuario"]:
    crear_usuario_cli()
elif __name__ == "__main__":
    import datetime as dt
    import html, os, threading, time
    from pathlib import Path
    import streamlit as st

    st.set_page_config(page_title='BonoRepro | Don Pollo',page_icon='💠',layout='wide',initial_sidebar_state='auto')
    st.markdown('''<style>
    :root{--blue:#094780;--navy:#07345e;--orange:#ed701b;--ink:#17354e;--muted:#526b80;--line:#dbe5ee;--soft:#f1f5f9;--green:#16845d;--red:#b73943;--white:#fff}
    [data-testid="stAppViewContainer"],[data-testid="stMain"]{background:#edf2f6;color:var(--ink);color-scheme:light}
    [data-testid="stHeader"]{background:var(--navy);border-bottom:3px solid var(--orange);color:#fff}
    [data-testid="stHeader"] button,[data-testid="stHeader"] a{color:#fff!important}
    [data-testid="stMainBlockContainer"]{max-width:1680px;padding:3.8rem clamp(1rem,2.3vw,2.8rem) 1.5rem!important}
    [data-testid="stSidebar"]{background:#fff;border-right:1px solid var(--line);color:var(--ink);color-scheme:light}
    [data-testid="stSidebar"] [data-testid="stSidebarUserContent"]{padding-top:.35rem}
    [data-testid="stSidebar"] .stButton button{border:0;border-radius:8px;justify-content:flex-start;text-align:left;color:var(--ink);background:transparent;min-height:2.7rem;padding:.7rem 1rem;box-shadow:none;gap:.65rem}[data-testid="stSidebar"] .stButton button [data-testid="stMarkdownContainer"],[data-testid="stSidebar"] .stButton button p{width:100%!important;text-align:left!important;justify-content:flex-start!important;line-height:1.25!important}[data-testid="stSidebar"] .element-container{margin-bottom:.14rem}
    [data-testid="stSidebar"] .stButton button[kind="primary"]{background:var(--blue);color:white;box-shadow:inset 3px 0 var(--orange),0 4px 12px #09478022}
    [data-testid="stSidebar"] .stButton button:hover{background:#eaf1f8;color:var(--blue)}
    [data-testid="stSidebar"] .stButton button[kind="primary"]:hover{background:var(--navy);color:white}
    .brand{display:flex;align-items:flex-start;justify-content:flex-start;gap:12px;margin:3px 0 22px;text-align:left}.mark{display:grid;place-items:center;width:44px;height:44px;background:#e8f0f8;border-radius:12px;flex:none}.mark svg{width:29px;height:29px}.brand strong{display:block;font-size:1.55rem;letter-spacing:-.05em;color:var(--blue);line-height:1.05;text-align:left}.brand small{display:block;font-size:.74rem;color:var(--muted);font-weight:600;line-height:1.35;letter-spacing:.01em;text-align:left;margin-top:3px}
    .context{display:flex;justify-content:space-between;align-items:center;gap:8px;flex-wrap:wrap;font-size:.71rem;font-weight:700;color:var(--muted);padding:3px 2px;letter-spacing:.035em}
    .hero{position:relative;overflow:hidden;padding:22px 25px 23px;background:linear-gradient(112deg,#07345e 0%,#094780 64%,#22679e 100%);border-radius:11px;box-shadow:0 5px 14px #07345e19;margin:0 0 4px;color:white}
    .hero:after{content:"";position:absolute;width:210px;height:210px;right:-30px;top:-65px;border:28px solid #ffffff0c;transform:rotate(35deg);border-radius:24px;pointer-events:none}.hero>*{position:relative;z-index:1}
    .hero .eyebrow{font-size:.68rem;font-weight:700;letter-spacing:.13em;color:#d7eaff;margin:0 0 5px;display:block}.hero h1{font-size:clamp(1.65rem,2.65vw,2.3rem);color:#fff!important;letter-spacing:-.04em;font-weight:740;padding:0;margin:0 0 6px;line-height:1.18}.hero p{color:#e7f1fa;font-size:.9rem;margin:0;max-width:800px}
    [data-testid="stMetric"]{background:white;border:1px solid var(--line);border-radius:10px;padding:13px 17px;border-left:4px solid var(--blue);box-shadow:0 3px 9px #143c620b;min-height:90px}[data-testid="stMetricValue"]{color:var(--blue);font-weight:720;letter-spacing:-.04em}[data-testid="stMetricLabel"] p{color:var(--muted);font-size:.8rem}
    [data-testid="stMain"] button[kind="primary"],[data-testid="stMain"] button[data-testid="stBaseButton-primary"]{background:var(--blue);border-color:var(--blue);color:white}.stButton button,.stFormSubmitButton button,.stDownloadButton button{border-radius:8px;font-weight:620;min-height:2.5rem}.stButton button[kind="secondary"],.stDownloadButton button{background:white;border-color:#cddce9;color:var(--blue)}.stButton button:hover,.stDownloadButton button:hover{border-color:var(--orange)}
    h2,h3,[data-testid="stWidgetLabel"] p{color:var(--ink)}h2{font-size:1.24rem!important;letter-spacing:-.02em}h3{font-size:1.08rem!important;letter-spacing:-.015em}[data-testid="stCaptionContainer"]{color:var(--muted)}
    [data-testid="stVerticalBlockBorderWrapper"],[data-testid="stForm"],[data-testid="stExpander"]{background:white;border:1px solid var(--line);border-radius:10px;box-shadow:0 2px 8px #153b6009}
    [data-testid="stExpander"] summary{color:var(--blue);font-weight:600;background:#fff;border-radius:10px}
    [data-baseweb="input"],[data-baseweb="select"]>div,[data-baseweb="textarea"]{background:white!important;border-color:#cddbe6!important;border-radius:8px!important;color:var(--ink)!important}
    [data-testid="stFileUploaderDropzone"]{background:#f7faff;border:1px dashed #a5bdd3;border-radius:9px}
    [data-testid="stDataFrame"]{border:1px solid var(--line);border-radius:9px;overflow:hidden;background:white}
    [data-testid="stTabs"] [role="tablist"]{background:#fff;border:1px solid var(--line);border-radius:9px;padding:4px;gap:5px;overflow-x:auto}[data-testid="stTabs"] [role="tab"]{padding:.5rem .9rem;color:var(--muted);font-weight:600}[data-testid="stTabs"] [aria-selected="true"]{color:var(--blue);background:#e8f1fa;border-radius:6px}[data-testid="stTabs"] [data-baseweb="tab-highlight"]{background:var(--orange)}
    .kpi{display:flex;gap:12px;align-items:center;background:white;border:1px solid var(--line);border-radius:10px;padding:14px;min-height:100px;box-shadow:0 3px 10px #17354e0b}.kpi-icon{width:42px;height:42px;display:grid;place-items:center;flex:none;border-radius:10px;background:var(--tint);color:var(--accent)}.kpi-icon svg{width:23px;height:23px}.kpi .k-label{color:var(--muted);font-size:.76rem;font-weight:600}.kpi .k-num{font-size:1.7rem;color:var(--ink);font-weight:750;line-height:1.3;letter-spacing:-.04em}.kpi .k-note{font-size:.68rem;color:var(--muted)}
    .timeline-card{background:#fff;border:1px solid var(--line);border-radius:12px;overflow:hidden;box-shadow:0 2px 8px #17354e0a;margin-top:6px}.timeline-head{padding:14px 16px 10px;background:#f7fafc}.timeline-top{display:flex;justify-content:space-between;align-items:flex-start;gap:12px}.timeline-title{font-size:1rem;font-weight:760;color:var(--blue)}.timeline-sub{font-size:.75rem;color:var(--muted);margin-top:2px}.timeline-pct{font-size:1.6rem;font-weight:760;color:var(--blue)}.timeline-progress{height:6px;background:#e4edf5;border-radius:999px;overflow:hidden;margin-top:12px}.timeline-progress>span{display:block;height:100%;background:linear-gradient(90deg,var(--orange),#f19346);border-radius:999px}.flow{display:block;padding:10px}.phase{background:#f6f9fc;border:1px solid #e7eff6;border-radius:10px;overflow:hidden;margin-bottom:12px}.phase:last-child{margin-bottom:0}.phase-head{background:#eaf1f8;padding:10px 14px;font-size:.9rem;color:var(--blue);font-weight:760}.tile{display:flex;align-items:flex-start;gap:12px;padding:13px 14px;border-bottom:1px solid #edf2f6;background:#fff;min-height:76px}.tile:last-child{border-bottom:0}.tile .node{width:22px;height:22px;border-radius:50%;display:grid;place-items:center;background:#d9e2ea;color:#7a8e9f;font-weight:700;font-size:.72rem;flex:none;margin-top:3px}.tile.done .node{background:#1f9d63;color:#fff}.tile.active .node,.tile.observe .node{background:#fff;color:#ed701b;border:2px solid #ed701b}.tile.late .node{background:#fff;color:#b73943;border:2px solid #b73943}.tile.active{background:#fff8f0}.tile.observe{background:#fffaf0}.tile.late{background:#fff7f8}.tile-main{flex:1;min-width:0}.tile b{display:block;font-size:.95rem;color:var(--ink);line-height:1.3;margin:0 0 3px}.tile small{display:block;color:var(--muted);font-size:.76rem;line-height:1.3}.tile .day{font-size:.8rem;color:#60788f;font-weight:700;white-space:nowrap;margin-left:auto;padding-left:8px}.tile .state{display:none}
    .farm-tabs{display:flex;gap:18px;align-items:center;margin:12px 0 8px;padding:0 2px}.farm-tab{font-size:.88rem;font-weight:700;color:#6b7f91;padding-bottom:8px;border-bottom:2px solid transparent}.farm-tab.active{color:var(--ink);border-color:var(--orange)}.stats-strip{display:grid;grid-template-columns:repeat(3,minmax(0,1fr));gap:10px;margin:10px 0 14px}.mini-stat{background:#fff;border:1px solid var(--line);border-radius:10px;padding:10px 14px}.mini-stat .label{font-size:.78rem;color:var(--muted)}.mini-stat .value{font-size:1.8rem;font-weight:760;color:var(--blue);line-height:1.2}.galpon-grid{display:grid;grid-template-columns:repeat(4,minmax(0,1fr));gap:10px;margin-top:8px}.galpon{background:#fff;border:1px solid var(--line);border-radius:10px;padding:14px 10px 10px;min-height:116px;box-shadow:0 2px 6px #143b6009;text-align:center}.galpon.has{border-color:#c8d7e5}.galpon.selected{border:2px solid var(--orange);background:#fffaf4}.g-top{display:flex;justify-content:center;align-items:center}.g-icon{color:var(--blue);width:38px;height:32px;display:grid;place-items:center;margin:0 auto 4px auto}.g-icon svg{width:28px;height:28px}.galpon b{display:block;font-size:1.16rem;color:var(--ink);letter-spacing:-.04em;margin-top:2px}.galpon .g-label{display:none}.galpon p{font-size:.75rem;color:var(--blue);margin:4px 0 2px;min-height:18px;overflow-wrap:anywhere}.galpon small{font-size:.72rem;color:var(--muted)}.pill{display:inline-block;font-size:.66rem;font-weight:700;border-radius:5px;padding:3px 7px;background:#edf2f6;color:#526b80}.pill.has{background:#e2effa;color:var(--blue)}.selection-card{background:#fff;border:1px solid var(--line);border-radius:10px;padding:14px 16px;margin-top:12px}.selection-card .section-title{font-size:.82rem;color:#6a8195;font-weight:700;letter-spacing:.02em}.selection-card .selection-name{font-size:1.35rem;font-weight:760;color:var(--blue);margin:2px 0 8px}.selection-card .lot-row{display:grid;grid-template-columns:1.2fr 1.2fr 1.2fr .9fr;gap:10px;align-items:center;padding:10px 0;border-top:1px solid #ebf1f6}.selection-card .lot-row:first-of-type{border-top:0}.selection-card .linkish{color:var(--blue);font-weight:700;text-align:right}
    .empty{background:#fff;border:1px dashed #b9cbdc;border-radius:11px;padding:20px 24px;color:var(--muted)}.empty b{display:block;color:var(--blue);font-size:1rem;margin-bottom:5px}.empty p{margin:0;font-size:.83rem}.notice{border-left:4px solid var(--orange);padding:12px 15px;background:white;border-radius:8px;color:var(--ink);font-size:.86rem}.notice b{color:var(--blue)}.footer{border-top:1px solid #cddce7;margin-top:24px;padding:13px 0;color:var(--muted);font-size:.72rem;letter-spacing:.01em}
    @media(max-width:900px){[data-testid="stMainBlockContainer"]{padding:3.5rem 1rem 1.5rem!important}.hero{padding:17px 18px}.tile{min-height:0}.kpi{min-height:86px}.stats-strip,.galpon-grid,.selection-card .lot-row{grid-template-columns:1fr}}

    /* Shared control rhythm; override the nested Streamlit markdown flex container. */
    [data-testid="stSidebar"] [data-testid="stButton"] button,
    [data-testid="stSidebar"] .stButton button{display:flex!important;justify-content:flex-start!important;align-items:center!important;text-align:left!important;width:100%!important;min-height:42px!important;padding:10px 12px!important;gap:8px!important}
    [data-testid="stSidebar"] .stButton button [data-testid="stMarkdownContainer"]{width:auto!important;min-width:0!important;flex:1!important;text-align:left!important;justify-content:flex-start!important;align-items:flex-start!important}
    [data-testid="stSidebar"] .stButton button [data-testid="stIconMaterial"]{flex:0 0 20px!important;width:20px!important;font-size:18px!important;text-align:center!important}
    [data-testid="stSidebar"] .stButton button p{width:100%!important;text-align:left!important;margin:0!important;line-height:1.35!important}
    [data-testid="stSidebar"] .stButton{margin:0!important}
    [data-testid="stSidebar"] [data-testid="stVerticalBlock"]{gap:.45rem!important}
    [data-testid="stMain"] :is(.stButton,.stFormSubmitButton,.stDownloadButton){margin-block:6px!important}
    [data-testid="stMain"] :is(.stButton,.stFormSubmitButton,.stDownloadButton) button{min-height:42px!important;padding:9px 16px!important;border-radius:8px!important;line-height:1.35!important;white-space:normal!important}
    [data-testid="stMain"] [data-testid="stExpander"]{margin-block:10px!important;overflow:hidden}
    [data-testid="stExpander"] details summary{padding:12px 16px!important;min-height:44px!important;align-items:center!important;border-radius:9px!important}
    [data-testid="stExpander"] [data-testid="stExpanderDetails"]{padding:16px!important}
    [data-testid="stMain"] [data-testid="stForm"]{padding:16px!important}
    [data-testid="stMain"] [data-testid="stHorizontalBlock"]{gap:12px!important}
    .empty{padding:16px 18px;margin:4px 0 10px}.notice{margin:4px 0 10px}.hero{margin-bottom:8px}
    .timeline-card{margin:8px 0 14px}.timeline-card .flow{padding:8px}.timeline-card .phase{margin-bottom:8px}.timeline-card .phase:last-child{margin-bottom:0}.timeline-card .phase-head{padding:9px 12px}.timeline-card .tile{min-height:53px;padding:9px 12px;align-items:center}.timeline-card .tile .node{margin:0}.timeline-card .tile .day{font-size:.73rem}.timeline-card .tile .state{display:block;font-size:.67rem;font-weight:650;color:var(--muted);margin-top:2px}.timeline-card .tile.done .state{color:#11774b}.timeline-card .tile.active .state{color:#a84c0c}.timeline-card .tile.late .state{color:#a32634}.timeline-card .tile.observe .state{color:#875600}
    .st-key-rt_farm_tabs [role="radiogroup"]{gap:8px!important;flex-wrap:wrap!important}.st-key-rt_farm_tabs [data-baseweb="radio"]{padding:7px 12px!important;border:1px solid var(--line);border-radius:8px;background:white;margin:0!important}.st-key-rt_farm_tabs [data-baseweb="radio"]:has(input:checked){border-color:var(--blue);background:#e7eff8}
    .st-key-rt_galpon_grid [data-testid="stVerticalBlock"]{gap:8px!important}
    .st-key-rt_galpon_grid [data-testid="stHorizontalBlock"]{gap:10px!important;flex-wrap:wrap!important}
    .st-key-rt_galpon_grid [data-testid="stColumn"]{min-width:0!important;flex:1 1 calc(25% - 10px)!important}
    [data-testid="stMain"] .st-key-rt_galpon_grid .stButton{margin:0!important}
    [data-testid="stMain"] .st-key-rt_galpon_grid .stButton button{display:flex!important;flex-direction:column!important;justify-content:center!important;align-items:center!important;text-align:center!important;gap:4px!important;width:100%!important;min-height:100px!important;height:100%!important;padding:10px 6px!important;background:#fff!important;border:1px solid #d2dfe9!important;border-radius:9px!important;color:var(--muted)!important;box-shadow:0 1px 3px #17354e08!important}
    .st-key-rt_galpon_grid .stButton button:before{content:"";display:block;width:34px;height:29px;flex:none;background:center/contain no-repeat url("data:image/svg+xml,%3Csvg xmlns='http://www.w3.org/2000/svg' viewBox='0 0 64 46'%3E%3Cpath d='M4 17L32 3L60 17' fill='none' stroke='%239aafbf' stroke-width='3' stroke-linejoin='round'/%3E%3Crect x='8' y='17' width='48' height='26' rx='2' fill='%23f0f4f7' stroke='%239aafbf' stroke-width='1.5'/%3E%3Crect x='25' y='26' width='14' height='17' fill='white' stroke='%239aafbf'/%3E%3Cpath d='M13 23H20M44 23H51' stroke='%239aafbf' stroke-width='2'/%3E%3C/svg%3E")}
    .st-key-rt_galpon_grid [class*="st-key-rt_has_"] .stButton button:before{filter:brightness(.65) saturate(2.5)}
    [data-testid="stMain"] .st-key-rt_galpon_grid .stButton button[kind="primary"], [data-testid="stMain"] .st-key-rt_galpon_grid .stButton button[data-testid="stBaseButton-primary"]{background:#fff8ef!important;border:2px solid var(--orange)!important;color:var(--blue)!important}
    .st-key-rt_galpon_grid .stButton button:hover{border-color:var(--orange)!important;background:#fff8ef!important}
    .st-key-rt_galpon_grid .stButton button:focus-visible{outline:2px solid var(--blue)!important;outline-offset:2px}
    .st-key-rt_galpon_grid .stButton button p{font-size:.72rem!important;line-height:1.35!important;margin:0!important;color:inherit!important;text-align:center!important;overflow-wrap:anywhere!important}
    .st-key-rt_galpon_grid .stButton button strong{display:block!important;font-size:1rem!important;color:var(--ink)!important}
    .st-key-rt_galpon_grid .stButton button [data-testid="stMarkdownContainer"]{text-align:center!important;overflow:hidden}
    .stats-strip{margin:6px 0 10px}.mini-stat{padding:9px 12px}.mini-stat .value{font-size:1.5rem}.selection-name{color:var(--blue);font-size:1.1rem;font-weight:720;margin:2px 0 8px}
    @media(max-width:700px){.st-key-rt_galpon_grid [data-testid="stColumn"]{flex:1 1 calc(50% - 10px)!important;width:calc(50% - 10px)!important}.stats-strip{grid-template-columns:repeat(3,minmax(0,1fr))!important}.mini-stat{padding:7px}.mini-stat .label{font-size:.67rem}.timeline-card .tile .day{font-size:.66rem}.timeline-card .tile b{font-size:.83rem}.timeline-card .tile small{font-size:.69rem}}

    .guide{background:#fff;border:1px solid var(--line);border-radius:12px;padding:14px 16px;margin:10px 0 16px;box-shadow:0 2px 8px #153b6009}.guide h4{margin:0 0 6px;color:var(--blue);font-size:1rem}.guide p{margin:0 0 10px;color:var(--muted);font-size:.84rem}.guide ol{margin:0;padding-left:1.15rem}.guide li{margin:.3rem 0;color:var(--ink);font-size:.84rem}.guide .tip{margin-top:10px;padding:8px 10px;background:#f8fbfe;border-left:3px solid var(--orange);border-radius:8px;color:var(--muted);font-size:.8rem}

    /* V1.4.2: sistema de diseño responsive, aplicado a todos los módulos. */
    [data-testid="stSidebar"] [data-testid="stSidebarHeader"]{padding:.3rem .65rem 0!important;min-height:32px!important;height:auto!important}
    [data-testid="stSidebar"] [data-testid="stSidebarUserContent"]{padding:.15rem 1rem .85rem!important}
    [data-testid="stSidebar"] [data-testid="stSidebarContent"]{padding-top:0!important}
    [data-testid="stSidebar"] .brand{margin:0 0 10px;align-items:center}
    [data-testid="stSidebar"] .stButton button{display:flex!important;justify-content:flex-start!important;align-items:center!important;gap:10px!important;text-align:left!important;padding:9px 12px!important;min-height:44px!important;white-space:normal!important}
    [data-testid="stSidebar"] .stButton button>div{display:flex!important;flex:1 1 auto!important;justify-content:flex-start!important;align-items:center!important;text-align:left!important;min-width:0!important;gap:9px!important}
    [data-testid="stSidebar"] .stButton button [data-testid="stMarkdownContainer"], [data-testid="stSidebar"] .stButton button p{flex:1 1 auto!important;width:100%!important;min-width:0!important;text-align:left!important;justify-content:flex-start!important;margin:0!important}
    [data-testid="stSidebar"] .stButton button :is([data-testid="stIconMaterial"],span.material-symbols-rounded){flex:0 0 22px!important;width:22px!important;min-width:22px!important;text-align:center!important;margin:0!important}
    [data-testid="stSidebar"] [data-testid="stVerticalBlock"]{gap:.32rem!important}
    [data-testid="stMain"] :is([data-testid="stVerticalBlock"],[data-testid="stHorizontalBlock"],[data-testid="stColumn"],[data-testid="stElementContainer"],.element-container){min-width:0!important;max-width:100%!important;box-sizing:border-box}
    [data-testid="stMain"] [data-testid="stHorizontalBlock"]>[data-testid="stColumn"]{min-width:0!important}
    [data-testid="stMain"] :is(h1,h2,h3,p,small,.k-label,.k-note,.tile-main,.guide,.empty,.notice){overflow-wrap:anywhere}
    [data-testid="stMain"] :is([data-testid="stAlert"],[data-testid="stNotification"], [data-testid="stToast"]){width:100%!important;max-width:100%!important;box-sizing:border-box;margin:4px 0!important;text-align:left!important}
    :is([data-testid="stAlert"],[data-testid="stNotification"],[data-testid="stToast"]) [role="alert"]{display:flex!important;align-items:flex-start!important;text-align:left!important;gap:10px!important;border-radius:9px!important;padding:12px 14px!important;overflow-wrap:anywhere!important;min-width:0!important}
    :is([data-testid="stAlert"],[data-testid="stNotification"],[data-testid="stToast"]) :is([data-testid="stMarkdownContainer"],p){text-align:left!important;white-space:normal!important;overflow-wrap:anywhere!important;min-width:0!important;margin-block:0!important;line-height:1.45!important}
    [data-testid="stMain"] :is([data-testid="stDataFrame"],[data-testid="stTable"]){max-width:100%!important;min-width:0!important}
    [data-testid="stMain"] [data-testid="stTable"]{overflow-x:auto!important}
    [data-testid="stMain"] [data-testid="stMetricValue"]{white-space:normal!important;overflow-wrap:anywhere!important;font-size:clamp(1.15rem,2.5vw,1.8rem)!important}
    [data-testid="stMain"] [data-testid="stMetricLabel"]{white-space:normal!important}
    [data-testid="stMain"] [data-testid="stTabs"] [role="tablist"]{max-width:100%!important;overflow-x:auto!important;flex-wrap:nowrap!important;scrollbar-width:thin}
    [data-testid="stMain"] [data-testid="stTabs"] [role="tab"]{flex:0 0 auto!important;white-space:nowrap!important;min-height:44px!important}
    .kpi>div:last-child{min-width:0}.kpi .k-num{overflow-wrap:anywhere}
    @media(max-width:900px){
      [data-testid="stMainBlockContainer"]{padding:3.25rem 1rem 1.25rem!important;max-width:100%!important}
      [data-testid="stMain"] [data-testid="stHorizontalBlock"]{flex-wrap:wrap!important;gap:10px!important;align-items:stretch!important}
      [data-testid="stMain"] [data-testid="stHorizontalBlock"]>[data-testid="stColumn"]{flex:1 1 100%!important;width:100%!important;max-width:100%!important}
      /* Only rows composed exclusively of KPI cards keep two columns. */
      [data-testid="stMain"] [class*="st-key-rt_kpis_"] [data-testid="stHorizontalBlock"]>[data-testid="stColumn"]{flex:1 1 calc(50% - 6px)!important;width:calc(50% - 6px)!important;max-width:calc(50% - 6px)!important}
      [data-testid="stMain"] :is(.stButton,.stFormSubmitButton,.stDownloadButton) button{width:100%!important;min-height:46px!important;padding:10px 12px!important;font-size:.92rem!important}
      [data-testid="stMain"] :is(.stButton,.stFormSubmitButton,.stDownloadButton){width:100%!important;margin-block:4px!important}
      [data-testid="stMain"] :is([data-testid="stTextInput"],[data-testid="stTextArea"],[data-testid="stNumberInput"],[data-testid="stSelectbox"],[data-testid="stMultiSelect"],[data-testid="stFileUploader"],[data-testid="stRadio"]){width:100%!important;min-width:0!important;max-width:100%!important}
      [data-testid="stMain"] :is(input,textarea,[role="combobox"]){font-size:16px!important}
      [data-testid="stMain"] [data-baseweb="select"]>div{min-height:44px!important;flex-wrap:wrap!important}
      [data-testid="stMain"] [data-testid="stFileUploaderDropzone"]{flex-wrap:wrap!important;padding:12px!important;gap:8px!important}
      [data-testid="stMain"] [data-testid="stFileUploaderDropzone"] button{width:100%!important;min-height:44px!important}
      [data-testid="stMain"] [data-testid="stForm"],[data-testid="stExpander"] [data-testid="stExpanderDetails"]{padding:12px!important}
      [data-testid="stMain"] [data-testid="stExpander"] details summary{padding:10px 12px!important;min-height:46px!important;white-space:normal!important}
      [data-testid="stMain"] [role="radiogroup"]{flex-wrap:wrap!important;gap:7px!important}
      .context{font-size:.65rem;gap:4px}.hero{padding:16px 17px!important;margin-bottom:4px}.hero h1{font-size:1.55rem!important}.hero p{font-size:.83rem}
      .kpi{gap:8px;padding:10px;min-height:84px}.kpi-icon{width:31px;height:31px}.kpi-icon svg{width:18px;height:18px}.kpi .k-num{font-size:1.4rem}.kpi .k-label{font-size:.72rem}.kpi .k-note{font-size:.65rem}
      .timeline-head{padding:12px}.timeline-pct{font-size:1.35rem}.timeline-card .flow{padding:6px}.timeline-card .tile{padding:9px 9px;gap:8px;align-items:center}.timeline-card .tile-main{min-width:0}.timeline-card .tile .day{flex:none;font-size:.68rem}.timeline-card .tile small{font-size:.72rem}.timeline-card .tile b{font-size:.84rem}
      .guide{padding:12px}.footer{text-align:left;line-height:1.6;overflow-wrap:anywhere}
    }
    @media(max-width:360px){[data-testid="stMainBlockContainer"]{padding-inline:.65rem!important}.kpi{display:block}.kpi-icon{margin-bottom:5px}.timeline-card .tile{gap:6px}.timeline-card .tile .day{font-size:.64rem}}


    .current15{background:#fff;border:1px solid var(--line);border-left:4px solid var(--orange);border-radius:10px;padding:15px 18px;margin:4px 0 6px}.current15 span{font-size:.72rem;color:var(--blue);font-weight:750;letter-spacing:.04em}.current15 h3{color:var(--blue);margin:6px 0;padding:0}.current15 p{color:var(--muted);margin:4px 0;font-size:.85rem}
    [data-testid="stMain"] :is(button[kind="primary"],button[data-testid="stBaseButton-primary"],button[data-testid="stBaseButton-primaryFormSubmit"]){background:#094780!important;border-color:#094780!important;color:white!important}
    [data-testid="stMain"] :is(button[kind="primary"],button[data-testid="stBaseButton-primary"],button[data-testid="stBaseButton-primaryFormSubmit"]):hover:not(:disabled){background:#07345e!important;border-color:#07345e!important}
    [data-testid="stMain"] button:disabled{opacity:.55!important;cursor:not-allowed!important}
    [data-testid="stMain"] [role="radio"][aria-checked="true"]{color:var(--blue)!important}
    @media(max-width:700px){.current15{padding:12px 14px}.current15 h3{font-size:1rem!important}}
    /* V1.4.5: resumen cronológico compacto y actividad única */
    .journey{background:white;border:1px solid var(--line);border-radius:12px;padding:15px 18px;box-shadow:0 3px 10px #17354e08}
    .journey-top{display:flex;justify-content:space-between;align-items:center;gap:10px}.journey-top strong{display:block;color:var(--blue);font-size:1rem}.journey-top small{display:block;color:var(--muted);font-size:.76rem}.journey-top>b{color:var(--blue);font-size:1.65rem;font-variant-numeric:tabular-nums}
    .journey-track{height:7px;background:#e5edf4;border-radius:99px;overflow:hidden;margin:10px 0 14px}.journey-track span{display:block;height:100%;background:#16845d;border-radius:99px;transition:width .2s}
    .journey-phases{display:grid;grid-template-columns:repeat(3,minmax(0,1fr));gap:9px}.journey-phase{min-width:0;border-radius:9px;padding:11px 12px;background:#f4f7fa;border:1px solid #e4ebf1;color:#496278}
    .journey-phase.focus{border-color:#ed701b;background:#fff7ee;color:#094780}.journey-phase.complete{border-color:#b5e0cb;background:#eef9f3;color:#11774b}
    .journey-phase>div:first-child{display:flex;align-items:center;justify-content:space-between;gap:5px;flex-wrap:wrap}.journey-phase strong{font-size:.81rem}.journey-phase small{font-size:.72rem;font-variant-numeric:tabular-nums}
    .journey-dots{display:flex;align-items:center;gap:7px;margin-top:9px}.journey-dot{display:grid;place-items:center;width:27px;height:27px;border-radius:50%;background:#e1e8ef;color:#60748a;font-weight:700;font-size:.74rem;flex:none}.journey-dot.checked{background:#16845d;color:white}.journey-dot.now{background:#094780;color:white;outline:2px solid #ed701b;outline-offset:2px}
    .step145{border:1px solid #cddde9;border-top:4px solid var(--blue);border-radius:10px;background:#f7fbff;padding:15px 17px;margin-bottom:3px}.step145-meta{display:flex;justify-content:space-between;align-items:center;gap:6px;flex-wrap:wrap;color:var(--blue);font-size:.75rem;font-weight:750;letter-spacing:.03em}.step145-state{border-radius:6px;background:#dfeaf5;padding:4px 8px;letter-spacing:0}.step145-state.late{color:#a32634;background:#fde9eb}.step145-state.observe{color:#875600;background:#fff1d3}.step145 h2{margin:9px 0 3px!important;padding:0!important;color:var(--blue)!important;font-size:clamp(1.15rem,2.3vw,1.65rem)!important;line-height:1.25}.step145 p{font-size:.85rem;margin:5px 0;color:var(--muted)}.step145 .step145-role{font-weight:700;color:#324d65}.step145-neighbors{display:flex;gap:7px 18px;flex-wrap:wrap;border-top:1px solid #dce8f1;padding-top:9px;margin-top:10px;font-size:.75rem;color:var(--muted)}
    @media(max-width:700px){.journey{padding:12px}.journey-phases{grid-template-columns:1fr;gap:6px}.journey-phase{display:flex;align-items:center;justify-content:space-between;gap:8px;padding:8px 10px}.journey-phase>div:first-child{flex:1}.journey-dots{margin:0;gap:5px}.journey-dot{width:24px;height:24px}.step145{padding:12px}.step145-neighbors{display:grid;gap:5px}}
    /* V1.4.6 · recorrido nombrado, menos altura y contraste consistente */
    [data-testid="stMainBlockContainer"]{max-width:1460px;padding-top:3.25rem!important}
    [data-testid="stMain"] [data-testid="stVerticalBlock"]{gap:.72rem}
    [data-testid="stMain"] [data-testid="stCaptionContainer"] :is(p,span){color:#526b80!important}
    [data-testid="stSidebar"] [data-testid="stCaptionContainer"] p{color:#526b80!important}
    .page146{padding:1px 0 8px;border-bottom:1px solid #d8e3ed;margin-bottom:3px}.page146 h1{margin:0!important;padding:0!important;color:#094780!important;font-size:clamp(1.55rem,2.7vw,2.05rem)!important;font-weight:760;letter-spacing:-.035em;line-height:1.15}.page146 p{color:#526b80;font-size:.87rem;margin:5px 0 0}
    .route146{background:#fff;border:1px solid #d7e3ec;border-radius:11px;padding:11px 13px;box-shadow:0 2px 7px #17354e08}.route146-head{display:flex;align-items:center;justify-content:space-between;gap:8px;margin-bottom:9px;color:#17354e;font-size:.85rem;font-weight:700}.route146-head b{font-size:.78rem;color:#526b80;font-weight:650}
    .route146-grid{display:grid;grid-template-columns:repeat(9,minmax(0,1fr));gap:5px}.route146-step{min-width:0;display:flex;flex-direction:column;align-items:center;justify-content:center;gap:5px;padding:8px 3px;border-radius:7px;border:1px solid #e0e7ef;background:#f8fafc;text-align:center;color:#526b80;line-height:1.2;min-height:64px}.route146-step strong{font-size:.7rem;line-height:1.24;font-weight:650;overflow-wrap:anywhere}.route146-step span{width:22px;height:22px;display:grid;place-items:center;border-radius:50%;background:#e1e8ef;color:#496278;font-size:.72rem;font-weight:700;flex:none}.route146-step.done{background:#eef8f2;border-color:#cce7d7;color:#176b56}.route146-step.done span{background:#16845d;color:#fff}.route146-step.active,.route146-step.late,.route146-step.observe{background:#eaf3fc;border-color:#094780;color:#094780;box-shadow:inset 0 -2px #ed701b}.route146-step.active span,.route146-step.late span,.route146-step.observe span{background:#094780;color:#fff}.route146-step.closed{opacity:.8}
    .st-key-work146,.st-key-detail146,.st-key-actions146,.st-key-mailpanel146{background:#fff!important;border:1px solid #d7e3ec;border-radius:11px;padding:15px 17px!important;box-sizing:border-box;box-shadow:0 2px 8px #17354e08}
    .step146-head{display:flex;align-items:flex-start;justify-content:space-between;gap:10px;flex-wrap:wrap;margin-bottom:1px}.step146-head h2{font-size:clamp(1.13rem,2.3vw,1.45rem)!important;margin:0!important;padding:0!important;color:#094780!important;line-height:1.27}.step146-head p{margin:4px 0 0;color:#526b80;font-size:.82rem}.step146-label{border-radius:5px;background:#e6eff8;color:#094780;padding:5px 9px;font-size:.73rem;font-weight:700;white-space:nowrap}.step146-label.late{background:#fde9eb;color:#a32634}.step146-label.observe{background:#fff1d3;color:#875600}
    .lots146{display:flex;gap:8px 12px;align-items:baseline;flex-wrap:wrap;background:#f5f8fb;border-radius:7px;padding:8px 10px;color:#17354e;font-size:.8rem}.lots146 b{color:#094780}.lots146 span{overflow-wrap:anywhere;min-width:0}
    .st-key-work146 [data-testid="stForm"]{padding:0!important;margin:0!important;box-shadow:none!important;border:0!important;background:transparent!important}
    [data-testid="stSidebarCollapsedControl"],[data-testid="stSidebarCollapsedControl"] :is(button,span,svg),[data-testid="stExpandSidebarButton"],[data-testid="stExpandSidebarButton"] :is(span,svg){color:#fff!important;fill:currentColor!important}
    [data-testid="stMain"] [data-baseweb="radio"]:has(input:checked)>div:first-child{background-color:#094780!important;border-color:#094780!important}
    [data-testid="stMain"] [data-baseweb="radio"]:has(input:checked)>div:first-child>div{background-color:#fff!important}
    .mail-mode146{background:#eaf3fc;padding:9px 12px;border-radius:7px;color:#094780;font-size:.82rem;font-weight:700;border-left:3px solid #094780}.mail-mode146.official{background:#eaf7ef;border-color:#16845d;color:#176b56}.mail-mode146.disabled{background:#fff1e4;border-color:#ed701b;color:#96531b}
    @media(max-width:1000px){.route146-grid{grid-template-columns:repeat(3,minmax(0,1fr))}.route146-step{flex-direction:row;justify-content:flex-start;text-align:left;min-height:38px;padding:6px 7px}.route146-step strong{font-size:.72rem}.route146-step span{width:20px;height:20px}}
    @media(max-width:700px){[data-testid="stMainBlockContainer"]{padding-top:3.1rem!important}.route146{padding:9px}.route146-grid{gap:4px}.route146-step{gap:5px;padding:5px;min-height:40px}.route146-step strong{font-size:.69rem}.route146-step span{font-size:.67rem;width:18px;height:18px}.st-key-work146,.st-key-detail146,.st-key-actions146,.st-key-mailpanel146{padding:12px!important}.step146-head h2{font-size:1.16rem!important}.step146-head p{font-size:.77rem}.lots146{font-size:.76rem}.page146 h1{font-size:1.52rem!important}}

    /* V1.4.7 — unified, responsive document surfaces; no overlapping tabs. */
    :root{--canvas:#f1f4f8;--surface:#ffffff;--line:#dfe7ef;--ink:#16334d;--muted:#526778;--radius:14px;--cardshadow:0 2px 9px rgba(13,50,84,.055)}
    [data-testid="stMain"],[data-testid="stAppViewContainer"]{background:var(--canvas)!important}
    [data-testid="stMainBlockContainer"]{max-width:1472px;padding:3.45rem clamp(1rem,2.3vw,2.5rem) 1.5rem!important}
    [data-testid="stMain"] [data-testid="stVerticalBlock"]{gap:.9rem}
    [data-testid="stMain"] h2,[data-testid="stMain"] h3{scroll-margin-top:64px}
    .page146{border:0;padding:3px 0 8px;margin:0}
    .page146 h1{font-size:clamp(1.65rem,2.7vw,2.15rem)!important;line-height:1.15}
    .page146 p{font-size:.88rem}
    .context{font-size:.7rem;padding:0;gap:4px 12px}
    .footer{margin-top:14px}
    [data-testid="stSidebar"]{border-right:1px solid #dfe7ef!important}
    [data-testid="stSidebar"] .stButton button{border-radius:10px!important;min-height:44px!important}
    [data-testid="stSidebar"] [data-testid="stVerticalBlock"]{gap:.4rem!important}
    [data-testid="stSidebar"] .brand{margin:3px 0 16px}
    [data-testid="stMain"] :is([data-testid="stVerticalBlockBorderWrapper"],[data-testid="stVerticalBlock"][data-border="true"],[data-testid="stForm"],[data-testid="stExpander"]){background:#fff!important;border-color:var(--line)!important;border-radius:var(--radius)!important;box-shadow:var(--cardshadow)}
    [data-testid="stMain"] :is(.st-key-work146,.st-key-detail146,.st-key-actions146,.st-key-mailpanel146,.st-key-create146,.st-key-br147_catalog,.st-key-br147_payroll,.st-key-br147_flow,[class*="st-key-br147_task_"]){background:var(--surface)!important;border:1px solid var(--line)!important;border-radius:var(--radius)!important;padding:18px!important;box-shadow:var(--cardshadow)!important;min-width:0!important}
    [data-testid="stMain"] [class*="st-key-br147_task_"]{padding:15px!important;gap:10px!important}
    [data-testid="stMain"] :is(.stButton,.stFormSubmitButton,.stDownloadButton){margin-block:0!important}
    [data-testid="stMain"] :is(.stButton,.stFormSubmitButton,.stDownloadButton) button{border-radius:10px!important;min-height:46px!important;line-height:1.35!important;padding:10px 14px!important;font-weight:620!important}
    [data-testid="stMain"] :is(.stButton,.stFormSubmitButton,.stDownloadButton) button:focus-visible{outline:2px solid #ed701b!important;outline-offset:2px}
    [data-testid="stMain"] [data-testid="stExpander"]{margin:0!important}
    [data-testid="stMain"] [data-testid="stExpander"] summary{min-height:48px!important}
    [data-testid="stMain"] [data-testid="stWidgetLabel"] p{font-weight:560;font-size:.87rem}
    [data-testid="stMain"] [data-testid="stCaptionContainer"] p{color:#526778!important}
    [data-testid="stMain"] [data-testid="stHorizontalBlock"]{gap:14px!important}
    [data-testid="stMain"] :is([data-baseweb="input"],[data-baseweb="textarea"],[data-baseweb="select"]>div){background:#fff!important;border-radius:10px!important;border-color:#d4e0eb!important}
    [data-testid="stMain"] [data-baseweb="radio"]>div:first-child:has(+div){flex-shrink:0}
    [data-testid="stMain"] [data-baseweb="radio"]:has(input:checked)>div:first-child{background:#094780!important;border-color:#094780!important}
    .kpi{border-radius:var(--radius);box-shadow:var(--cardshadow);border-color:var(--line);gap:11px;min-height:108px}
    .kpi .k-label{font-size:.78rem}.kpi .k-note{color:#526778}
    .task147{display:grid;gap:13px;padding-bottom:10px}.task147-head,.task147-next{display:flex;justify-content:space-between;align-items:flex-start;gap:12px}
    .task147-head strong{display:block;color:var(--ink);font-size:1.02rem;line-height:1.3}
    .task147 small,.farm147 small{display:block;color:var(--muted);font-size:.77rem;line-height:1.4;margin-top:4px;overflow-wrap:anywhere}
    .task147-next{align-items:center;padding-top:11px;border-top:1px solid #e9eef3}
    .task147-next b{font-size:.88rem;color:var(--ink);font-weight:650}.task147-next span{font-size:.8rem;color:#094780;font-weight:750;white-space:nowrap}
    .state147{font-size:.73rem;font-weight:700;padding:5px 9px;border-radius:99px;white-space:nowrap;background:#e9f1fb;color:#094780}
    .state147.bad{background:#fce9ec;color:#a32634}.state147.warn{background:#fff0d9;color:#855000}.state147.good{background:#e6f6ef;color:#126947}
    .progress147{width:100%;height:7px;border-radius:20px;overflow:hidden;background:#e6edf4}.progress147>span{height:100%;display:block;background:#16845d;border-radius:20px}.progress147.no-data{background:#edf1f5}
    .farm147-grid{display:grid;grid-template-columns:repeat(2,minmax(0,1fr));gap:12px}
    .farm147{background:#fff;border:1px solid var(--line);border-radius:var(--radius);padding:15px 13px;box-shadow:var(--cardshadow);min-width:0;display:grid;gap:14px}
    .farm147-top{display:flex;gap:9px;align-items:center}.farm147-top>div{min-width:0;flex:1}
    .farm147-icon{width:30px;height:30px;display:grid;place-items:center;border-radius:9px;background:#e7f0fa;color:#094780;font-size:.9rem;font-weight:700;flex:none}
    .farm147 strong{font-size:.93rem;color:var(--ink);display:block;line-height:1.25}.farm147 b{font-size:1rem;color:#094780;white-space:nowrap}
    .route146{padding:14px 15px;border-radius:var(--radius);border-color:var(--line);box-shadow:var(--cardshadow);margin:0 0 15px}
    .route146-grid{gap:7px}.route146-step{border-radius:9px;min-height:66px}.route146-head{margin-bottom:12px}
    [data-testid="stMain"] [class*="st-key-br147_nav_"]{background:transparent!important;margin:10px 0 7px!important;padding:0!important;border:0!important;box-shadow:none!important;position:static!important}
    [data-testid="stMain"] [class*="st-key-br147_nav_"] [data-testid="stHorizontalBlock"]{gap:8px!important;align-items:stretch!important;flex-wrap:nowrap!important}
    [data-testid="stMain"] [class*="st-key-br147_nav_"] button{background:#fff!important;border:1px solid #dce5ee!important;color:#34536c!important;min-height:46px!important;padding:9px 7px!important;box-shadow:0 1px 3px #17354e08!important}
    [data-testid="stMain"] [class*="st-key-br147_nav_"] button[kind="primary"]{background:#094780!important;border-color:#094780!important;color:#fff!important}
    [data-testid="stMain"] [class*="st-key-br147_nav_"] button:hover:not(:disabled){border-color:#094780!important}
    .step146-head h2{font-size:clamp(1.2rem,2vw,1.55rem)!important}.step146-head{margin-bottom:3px}
    .lots146{background:#f0f5fa;border:1px solid #e6edf4;border-radius:9px;padding:10px 12px}
    [data-testid="stMain"] .st-key-work146 [data-testid="stForm"]{padding:0!important;box-shadow:none!important;border:none!important}
    @media(max-width:1150px){.farm147-grid{grid-template-columns:1fr}}
    @media(max-width:900px){
      [data-testid="stMainBlockContainer"]{padding:3.5rem 1rem 1.2rem!important}
      [data-testid="stMain"] [data-testid="stHorizontalBlock"]{gap:10px!important}
      .farm147-grid{grid-template-columns:repeat(2,minmax(0,1fr))}
      [data-testid="stMain"] [class*="st-key-br147_nav_"] [data-testid="stHorizontalBlock"]>[data-testid="stColumn"]{flex:1 1 0!important;width:auto!important;max-width:100%!important}
      [data-testid="stMain"] .st-key-br147_nav_tools [data-testid="stHorizontalBlock"]{flex-wrap:wrap!important}
      [data-testid="stMain"] .st-key-br147_nav_tools [data-testid="stHorizontalBlock"]>[data-testid="stColumn"]{flex:1 1 calc(50% - 8px)!important;max-width:100%!important}
      [data-testid="stMain"] [class*="st-key-br147_nav_"] button{padding:9px 5px!important;font-size:.82rem!important}
    }
    @media(max-width:480px){
      [data-testid="stMain"] :is(.st-key-work146,.st-key-detail146,.st-key-actions146,.st-key-mailpanel146,.st-key-create146,.st-key-br147_catalog,.st-key-br147_payroll,.st-key-br147_flow,[class*="st-key-br147_task_"]){padding:13px!important}
      .farm147-grid{grid-template-columns:repeat(2,minmax(0,1fr));gap:9px}
      .farm147{padding:11px 10px;gap:10px}.farm147-icon{display:none}.farm147 small{font-size:.7rem}.farm147 b{font-size:.83rem}
      .task147-head{gap:7px}.task147-head strong{font-size:.94rem}.state147{font-size:.68rem;padding:5px 7px}
      .route146{padding:12px 10px}.route146-grid{gap:5px}.route146-step{min-height:44px;padding:6px 4px}.route146-step strong{font-size:.69rem}
      .kpi{min-height:112px;gap:8px;padding:10px;margin-bottom:10px}
      [data-testid="stMain"] [class*="st-key-rt_kpis_"] [data-testid="stHorizontalBlock"]>[data-testid="stColumn"]:last-child:nth-child(3){flex:1 1 100%!important;width:100%!important;max-width:100%!important}
      [data-testid="stMain"] .st-key-br147_nav_tools button [data-testid="stMarkdownContainer"] p{white-space:normal!important;overflow:visible!important;text-overflow:clip!important}
      [data-testid="stMain"] [class*="st-key-br147_nav_"] button [data-testid="stMarkdownContainer"]{min-width:0!important;overflow:visible!important}
      [data-testid="stMain"] [class*="st-key-br147_nav_"] button p{white-space:normal!important;overflow-wrap:anywhere!important}.kpi .k-label{font-size:.73rem}
    }
    /* Streamlit's current radio DOM uses a React Aria label rather than BaseWeb. */
    [data-testid="stMain"] [data-testid="stRadioOption"][data-selected="true"]>div>div:first-child{background:#094780!important;border-color:#094780!important}
    [data-testid="stMain"] [data-testid="stRadioOption"][data-selected="true"]>div>div:first-child>div{background:#fff!important}
    @media(max-width:360px){
      .route146-step{flex-direction:column;justify-content:center;align-items:center;text-align:center;gap:4px;padding:6px 3px;min-height:62px}
      .route146-step strong{overflow-wrap:normal;word-break:normal;font-size:.67rem}
    }
    @media(prefers-reduced-motion:reduce){*,*:before,*:after{transition:none!important;animation:none!important}}

    /* V1.4.8 · flujo integrado con semáforo y cronología horizontal */
    .legend148{display:flex;align-items:center;gap:9px 18px;flex-wrap:wrap;padding:2px 0 10px;color:#415c71;font-size:.82rem}
    .legend148 span{display:flex;align-items:center;gap:6px;white-space:nowrap}
    .legend148 i{width:12px;height:12px;border-radius:50%;display:inline-block;flex:none}
    .legend148 i.done{background:#16845d}.legend148 i.running{background:#c36310}.legend148 i.waiting{background:#be3e4a}.legend148 i.closed{background:#8291a0}
    .timeline148{position:relative;padding:15px 15px 13px!important;background:#fff!important}
    .timeline148.embedded{padding:0 0 10px!important;border:0!important;box-shadow:none!important;margin:0!important}
    .timeline148 .timeline148-scroll{overflow-x:auto;overflow-y:hidden;scrollbar-width:thin;scrollbar-color:#bdcad8 #f2f5f8;padding:0 0 8px;overscroll-behavior-x:contain;min-width:0}
    .timeline148 .route146-grid{display:grid;grid-template-columns:repeat(9,minmax(88px,1fr))!important;gap:0!important;min-width:792px;position:relative;align-items:start}
    .timeline148 .route146-step{--node:#be3e4a;--tint:#fdecee;position:relative;display:flex!important;flex-direction:column!important;justify-content:flex-start!important;align-items:center!important;text-align:center!important;gap:6px!important;padding:5px 4px!important;border:0!important;background:transparent!important;box-shadow:none!important;border-radius:0!important;min-height:126px!important;min-width:0!important;color:var(--ink)}
    .timeline148 .route146-step:not(:last-child):after{content:"";height:3px;width:100%;background:#dce5ed;position:absolute;left:50%;top:49px;z-index:0}
    .timeline148 .route146-step.done{--node:#16845d;--tint:#e3f5eb}
    .timeline148 .route146-step.done:after{background:#9fcfb8}
    .timeline148 .route146-step.running{--node:#b65a0b;--tint:#fff0dc}
    .timeline148 .route146-step.closed{--node:#78899a;--tint:#e9eef3;opacity:1}
    .timeline148 .route146-step small{font-size:.75rem!important;color:#526778!important;font-weight:700;line-height:1.2}
    .timeline148 .route146-step span{position:relative;z-index:1;width:43px!important;height:43px!important;border-radius:50%;background:var(--node)!important;border:3px solid #fff!important;box-shadow:0 0 0 2px var(--node);display:grid;place-items:center;color:#fff!important;font-size:1.04rem!important;font-weight:750}
    .timeline148 .route146-step.running span{box-shadow:0 0 0 2px var(--node),0 0 0 5px #f6d9ba}
    .timeline148 .route146-step strong{font-size:.77rem!important;line-height:1.2!important;min-height:2.0em;display:flex;align-items:center;justify-content:center;overflow-wrap:normal!important;word-break:normal!important;color:#17354e}
    .timeline148 .route146-step em{font-size:.66rem;font-style:normal;line-height:1.2;color:var(--node);font-weight:670;padding:3px 5px;border-radius:5px;background:var(--tint);white-space:normal}
    .timeline148-hint{display:none;color:#526778;font-size:.76rem;padding-top:2px}
    .st-key-work146 .lots146{margin-bottom:12px}
    .st-key-rt_kpis_1800 .kpi{margin-bottom:12px!important}
    .card148-status{display:flex;flex-direction:column;align-items:flex-end;gap:4px;flex:none}.card148-status small{font-variant-numeric:tabular-nums}
    .next148{display:flex;align-items:center;border-top:1px solid #e6edf4;padding:11px 0 12px;gap:10px;margin:0 0 13px}
    .next148 small{display:block;color:#526778;line-height:1.35;font-size:.78rem}
    .next148 b{display:block;font-size:.94rem;color:#094780;margin:3px 0}
    [data-testid="stMain"] .st-key-br147_nav_home{margin:0 0 12px!important}
    @media(max-width:1100px){.timeline148-hint{display:block}}
    @media(max-width:700px){
       .timeline148 .route146-grid{grid-template-columns:repeat(9,94px)!important;min-width:846px}
       .timeline148{padding:12px 10px!important}
       .timeline148 .route146-step{min-height:118px!important}
       .legend148{font-size:.74rem;gap:6px 12px}
       .card148-status small{font-size:.7rem}
    }

    /* V1.4.9 — Organic Soft UI
       Organic accents are decorative, never hit targets. Raised white surfaces and
       recessed controls retain visible borders and readable contrast. */
    :root{
      --canvas:#eef3f8;--surface:#ffffff;--line:#dbe5ed;--ink:#16334d;
      --muted:#4d6579;--blue:#094780;--navy:#07345e;--orange:#ed701b;
      --radius:22px;--surface-rise:0 5px 15px rgba(33,68,99,.085),0 1px 3px rgba(33,68,99,.06),inset 0 1px 0 rgba(255,255,255,.95);
      --soft-rise:4px 5px 12px rgba(32,66,96,.085),-3px -3px 9px rgba(255,255,255,.85);
      --soft-inset:inset 2px 3px 6px rgba(34,64,93,.065),inset -2px -2px 5px rgba(255,255,255,.7)
    }
    [data-testid="stMain"],[data-testid="stAppViewContainer"]{
      background:radial-gradient(ellipse at 96% 2%,#e1eaf4 0%,transparent 34%),radial-gradient(ellipse at 2% 82%,#e6eef5 0%,transparent 30%),var(--canvas)!important;color:var(--ink)
    }
    [data-testid="stHeader"]{background:linear-gradient(105deg,#07345e,#0b4f85)!important;border-bottom:2px solid #ed701b!important;box-shadow:0 2px 10px #16334d1a}
    [data-testid="stMainBlockContainer"]{padding-top:3.6rem!important}
    .context{color:#425e76;font-weight:700;margin-bottom:3px}
    .page146{
      isolation:isolate;position:relative;overflow:hidden;display:block;
      padding:14px 22px 15px!important;margin:0 0 6px!important;
      border:1px solid #dde7f1!important;border-radius:23px!important;
      background:linear-gradient(112deg,#fff 0%,#fbfdff 49%,#e6eff8 100%)!important;
      box-shadow:var(--surface-rise)
    }
    .page146:before,.page146:after{content:"";position:absolute;z-index:-1;pointer-events:none;display:block}
    .page146:before{width:clamp(145px,30%,310px);height:200px;right:-35px;top:-96px;border-radius:63% 37% 39% 61% / 52% 44% 56% 48%;background:linear-gradient(135deg,#c6d9ee9c,#e1ebf766);transform:rotate(-22deg);box-shadow:inset 6px 7px 22px #c0d1e63b,4px 8px 26px #a7c1db20}
    .page146:after{width:90px;height:72px;right:clamp(18px,6%,85px);bottom:-42px;transform:rotate(-28deg);border-radius:57% 43% 69% 31% / 42% 49% 51% 58%;background:linear-gradient(145deg,#f5c29ab5,#f9e3d455)}
    .page146 h1{position:relative;color:#094780!important;letter-spacing:-.033em;font-weight:750;line-height:1.16!important}
    .page146 p{position:relative;max-width:740px;color:#415e77!important;margin-top:5px!important;font-size:.88rem}
    /* Side navigation: soft rail, sculpted active selection, strong focus. */
    [data-testid="stSidebar"]{background:linear-gradient(160deg,#fcfdff 0%,#f6f9fc 72%,#f1f5f9 100%)!important;border-right:1px solid #d9e4ed!important;box-shadow:3px 0 20px #17354e08}
    [data-testid="stSidebar"] .brand{gap:12px!important;margin-bottom:20px!important}
    .mark{width:49px;height:49px;border-radius:17px 20px 18px 22px;background:linear-gradient(145deg,#f7fbff,#dce9f5);border:1px solid #d5e1ec;box-shadow:var(--soft-rise)}
    [data-testid="stSidebar"] .stButton button{border-radius:14px!important;min-height:46px!important;background:transparent;color:#17354e;padding-inline:12px!important}
    [data-testid="stSidebar"] .stButton button[kind="primary"]{background:linear-gradient(145deg,#145c99,#094780)!important;color:white!important;box-shadow:inset 3px 0 #ed701b,4px 5px 12px #09478028,-2px -2px 6px #ffffffa0!important}
    [data-testid="stSidebar"] .stButton button:hover:not([kind="primary"]){background:#e8f0f8!important;color:#094780!important}
    [data-testid="stSidebar"] .stButton button:focus-visible{outline:2px solid #b85813!important;outline-offset:2px!important}
    /* Every operable card shares the same material. */
    [data-testid="stMain"] :is(.st-key-work146,.st-key-detail146,.st-key-actions146,.st-key-create146,.st-key-br147_catalog,.st-key-br147_payroll,.st-key-mailpanel146,.st-key-br147_flow,[class*="st-key-br147_task_"]){
       border:1px solid #dce6ef!important;border-radius:22px!important;background:linear-gradient(156deg,#fff 0%,#fff 58%,#fbfdff 100%)!important;box-shadow:var(--surface-rise)!important
    }
    [data-testid="stMain"] [class*="st-key-br147_task_"]{padding:18px 19px!important}
    [data-testid="stMain"] :is([data-testid="stForm"],[data-testid="stExpander"],[data-testid="stVerticalBlockBorderWrapper"],[data-testid="stVerticalBlock"][data-border="true"]){
      border-radius:19px!important;border-color:#dce5ed!important;background:#fff!important;box-shadow:var(--surface-rise)!important
    }
    [data-testid="stMain"] [data-testid="stExpander"] details,[data-testid="stMain"] [data-testid="stExpander"] summary{border-radius:18px!important}
    [data-testid="stMain"] [data-testid="stExpander"] summary{background:linear-gradient(150deg,#fff,#f7fafc)!important}
    [data-testid="stMain"] .st-key-work146 [data-testid="stForm"]{border:0!important;box-shadow:none!important;background:transparent!important;padding:0!important}
    [data-testid="stMain"] .st-key-mailpanel146 [data-testid="stForm"]{box-shadow:none!important;border:1px solid #dce5ed!important}
    .kpi{isolation:isolate;position:relative;overflow:hidden;min-height:111px;border-radius:20px!important;background:linear-gradient(145deg,#ffffff 20%,#f9fcff 100%)!important;border:1px solid #dce6ef!important;box-shadow:var(--surface-rise)!important}
    .kpi:after{content:"";position:absolute;right:-23px;bottom:-43px;width:100px;height:90px;border-radius:60% 40% 52% 48% / 45% 63% 37% 55%;background:var(--tint);opacity:.52;z-index:-1;pointer-events:none;transform:rotate(-15deg)}
    .kpi-icon{border-radius:15px 18px 15px 19px!important;background:linear-gradient(140deg,#ffffff65,transparent),var(--tint)!important;box-shadow:inset 1px 1px 0 #ffffffb3,2px 3px 6px #16334d13;border:1px solid #ffffffad}
    .kpi .k-label{font-weight:650;color:#425e76}.kpi .k-num{color:#123651}.kpi .k-note{color:#4d6579}
    .farm147,.timeline-card,.guide,.empty,.notice{border:1px solid #dce6ef!important;border-radius:20px!important;background:linear-gradient(145deg,#fff,#f9fcff)!important;box-shadow:var(--surface-rise)!important}
    .guide .tip,.lots146,.mail-mode146{border-radius:13px!important}
    .lots146{background:linear-gradient(145deg,#edf4fa,#f8fbfe)!important;box-shadow:var(--soft-inset);border:1px solid #e0e8f0!important}
    .empty{border-style:dashed!important}.notice{border-left:4px solid #ed701b!important}
    .progress147,.journey-track,.timeline-progress{height:8px;border-radius:99px;background:#e2ebf3;box-shadow:var(--soft-inset)}
    /* Native actions keep semantic roles, visible borders and coherent raised/pressed material. */
    [data-testid="stMain"] :is(.stButton,.stFormSubmitButton,.stDownloadButton) button{border-radius:14px!important;min-height:46px!important;transition:box-shadow .15s ease,background .15s ease,border-color .15s ease}
    [data-testid="stMain"] :is(.stButton,.stFormSubmitButton,.stDownloadButton) button[kind="secondary"],
    [data-testid="stMain"] :is(button[data-testid="stBaseButton-secondary"],button[data-testid="stBaseButton-secondaryFormSubmit"],button[data-testid="stBaseButton-secondaryDownload"]){
       background:linear-gradient(155deg,#fff,#f4f8fc)!important;border:1px solid #c6d7e7!important;color:#094780!important;box-shadow:var(--soft-rise)!important
    }
    [data-testid="stMain"] :is(button[kind="primary"],button[data-testid="stBaseButton-primary"],button[data-testid="stBaseButton-primaryFormSubmit"]){
       color:white!important;background:linear-gradient(145deg,#14609d,#094780 64%,#073b70)!important;border:1px solid #094780!important;box-shadow:0 4px 10px #09478025,inset 0 1px 0 #ffffff25!important
    }
    [data-testid="stMain"] :is(.stButton,.stFormSubmitButton,.stDownloadButton) button:hover:not(:disabled){border-color:#094780!important;box-shadow:0 3px 10px #09478024!important}
    [data-testid="stMain"] :is(.stButton,.stFormSubmitButton,.stDownloadButton) button:active:not(:disabled){box-shadow:inset 2px 3px 6px #07345e26!important}
    [data-testid="stMain"] :is(.stButton,.stFormSubmitButton,.stDownloadButton) button:focus-visible{outline:2px solid #bd560c!important;outline-offset:3px!important}
    [data-testid="stMain"] button:disabled{box-shadow:none!important}
    [data-testid="stMain"] [class*="st-key-br147_nav_"] button{background:linear-gradient(145deg,#fff,#f4f8fc)!important;border:1px solid #ccdce9!important;box-shadow:var(--soft-rise)!important;border-radius:14px!important}
    [data-testid="stMain"] [class*="st-key-br147_nav_"] button[kind="primary"]{background:linear-gradient(145deg,#125c9a,#094780)!important;color:white!important;box-shadow:inset 0 2px 5px #07345e26,2px 3px 8px #09478022!important}
    /* Input wells: recessed but never invisible; native current and legacy widget DOMs. */
    [data-testid="stMain"] :is([data-baseweb="input"],[data-baseweb="textarea"],[data-baseweb="select"]>div,[data-testid="stTextInputRootElement"],[data-testid="stTextAreaRootElement"]){
      background:#f2f6f9!important;border:1px solid #c9d8e5!important;border-radius:13px!important;box-shadow:var(--soft-inset)!important
    }
    [data-testid="stMain"] :is([data-baseweb="input"],[data-baseweb="textarea"],[data-baseweb="select"]>div,[data-testid="stTextInputRootElement"],[data-testid="stTextAreaRootElement"]):focus-within{border-color:#094780!important;box-shadow:0 0 0 2px #09478022,var(--soft-inset)!important}
    [data-testid="stMain"] :is(input,textarea,[role="combobox"]){color:#17354e}
    [data-testid="stMain"] :is(input,textarea)::placeholder{color:#617587!important;opacity:1}
    [data-testid="stMain"] [data-testid="stWidgetLabel"] p{color:#25445d!important;font-weight:620}
    [data-testid="stMain"] [data-testid="stFileUploaderDropzone"]{background:linear-gradient(140deg,#f1f6fa,#f8fbfe)!important;box-shadow:var(--soft-inset);border:1px dashed #9db7cd!important;border-radius:15px!important}
    [data-testid="stMain"] [data-testid="stDataFrame"]{background:#fff!important;border:1px solid #d8e4ee!important;border-radius:13px!important;box-shadow:0 2px 6px #16334d0c}
    [data-testid="stMain"] [data-testid="stCaptionContainer"] :is(p,span){color:#4d6579!important}
    [data-testid="stMain"] [data-testid="stAlert"]{border-radius:14px!important}
    /* Streamlit React Aria ComboBox skin; no changes to its input events or ARIA. */
    :is([data-testid="stMain"],[data-testid="stSidebar"]) :is([data-testid="stSelectbox"],[data-testid="stMultiSelect"]) div[role="group"]:has(input[role="combobox"]){
      background:#f2f6fa!important;border:1px solid #c9d8e5!important;border-radius:13px!important;box-shadow:var(--soft-inset)!important;min-height:42px
    }
    :is([data-testid="stMain"],[data-testid="stSidebar"]) :is([data-testid="stSelectbox"],[data-testid="stMultiSelect"]) div[role="group"]:has(input[role="combobox"]):focus-within{
      border-color:#094780!important;box-shadow:0 0 0 2px #09478022,var(--soft-inset)!important
    }
    :is([data-testid="stMain"],[data-testid="stSidebar"]) :is([data-testid="stSelectbox"],[data-testid="stMultiSelect"]) input[role="combobox"]{background:transparent!important;color:#17354e!important}
    :is([data-testid="stMain"],[data-testid="stSidebar"]) :is([data-testid="stSelectbox"],[data-testid="stMultiSelect"]) div[role="group"] button[aria-haspopup="listbox"]{background:transparent!important;color:#34536c!important}
    [data-testid="stMain"] [data-testid="stCaptionContainer"] a{color:#094780!important}
    /* The process signal is intentionally high contrast, with visible state words.
       Preserve original saturated status colors and chronological spacing. */
    .route146.timeline148{background:linear-gradient(160deg,#ffffff 35%,#f8fbfe 100%)!important;border-radius:22px!important;border:1px solid #dce6ef!important;box-shadow:var(--surface-rise)!important}
    .route146.timeline148.embedded{background:transparent!important;border:0!important;box-shadow:none!important}
    .timeline148 .route146-step span{box-shadow:0 0 0 2px var(--node),0 3px 7px #17354e32,inset 0 2px 4px #ffffff25}
    .timeline148 .route146-step.running span{box-shadow:0 0 0 2px var(--node),0 0 0 5px #f6d9ba,0 4px 9px #a05b1a30,inset 0 2px 4px #ffffff28}
    .timeline148 .route146-step em{border-radius:8px!important;font-weight:680}
    .timeline148 .route146-step:not(:last-child):after{border-radius:3px;box-shadow:inset 0 1px 2px #16334d10}
    .legend148{color:#365269}.legend148 i{box-shadow:0 1px 3px #16334d26}
    .step146-head h2,.task147-head strong{color:#094780}
    .step146-label,.state147{border-radius:99px!important}
    .state147,.step146-label{border:1px solid #d9e3ee;color:#094780}
    .state147.bad,.step146-label.late{border-color:#f1cbd1;color:#9a2131}
    .state147.warn,.step146-label.observe{border-color:#f0d7ae;color:#82500a}
    .state147.good{border-color:#bce3cf;color:#146747}
    .next148{border-color:#e0e8f0}
    .footer{border-color:#d9e4ed;color:#4d6579}
    @media(max-width:900px){
      [data-testid="stMainBlockContainer"]{padding-top:3.55rem!important}
      .page146{padding:13px 17px!important;border-radius:19px!important}
      .page146:before{right:-42px;opacity:.68;width:180px;top:-112px}
      .page146:after{right:17px;opacity:.67}
      [data-testid="stMain"] [class*="st-key-br147_task_"]{padding:15px!important}
    }
    @media(max-width:480px){
      .page146{padding:12px 14px!important;margin-bottom:9px!important}
      .page146 h1{font-size:1.48rem!important;line-height:1.18!important}
      .page146 p{font-size:.82rem;line-height:1.42}
      .page146:before{width:128px;height:154px;right:-44px;top:-96px;opacity:.55}
      .page146:after{width:58px;height:57px;right:9px;bottom:-37px;opacity:.5}
      .kpi{border-radius:17px!important;min-height:112px}
      .kpi:after{width:75px;height:66px;right:-21px;bottom:-30px;opacity:.42}
      [data-testid="stMain"] :is(.st-key-work146,.st-key-detail146,.st-key-actions146,.st-key-create146,.st-key-br147_catalog,.st-key-br147_payroll,.st-key-mailpanel146,[class*="st-key-br147_task_"]){padding:13px!important;border-radius:19px!important}
      .route146.timeline148{border-radius:19px!important}
      [data-testid="stMain"] :is(.stButton,.stFormSubmitButton,.stDownloadButton) button{border-radius:13px!important}
      [data-testid="stMain"] [class*="st-key-br147_nav_"] button{border-radius:12px!important;padding-inline:5px!important}
      .mark{width:44px;height:44px}
    }
    @media(prefers-reduced-motion:reduce){*,*:before,*:after{transition:none!important;animation:none!important}}


    /* V1.5.1: keep the support/account section at the bottom on tall screens.
       Flexible layout (never fixed positioning) preserves native scrolling
       when the account expands or the viewport is short. */
    [data-testid="stSidebarContent"]:has(.st-key-br151_sidebar_help){
      display:flex!important;flex-direction:column!important;overflow-y:auto!important;
    }
    [data-testid="stSidebarContent"]:has(.st-key-br151_sidebar_help) > [data-testid="stSidebarHeader"]{
      flex:0 0 auto!important;
    }
    [data-testid="stSidebarUserContent"]:has(.st-key-br151_sidebar_help),
    [data-testid="stSidebarUserContent"]:has(.st-key-br151_sidebar_help) > div:has(.st-key-br151_sidebar_help){
      display:flex!important;flex-direction:column!important;flex:1 0 auto!important;
    }
    [data-testid="stSidebarUserContent"] > [data-testid="stVerticalBlock"]:has(.st-key-br151_sidebar_help),
    [data-testid="stSidebarUserContent"] > div > [data-testid="stVerticalBlock"]:has(.st-key-br151_sidebar_help){
      flex:1 0 auto!important;
    }
    [data-testid="stSidebarUserContent"] > [data-testid="stVerticalBlock"] > :is(.st-key-br151_sidebar_help,:has(.st-key-br151_sidebar_help)),
    [data-testid="stSidebarUserContent"] > div > [data-testid="stVerticalBlock"] > :is(.st-key-br151_sidebar_help,:has(.st-key-br151_sidebar_help)){
      margin-top:auto!important;flex:0 0 auto!important;
    }
    /* V1.5.0 — focused training and compact account rail */
    [data-testid="stSidebar"] .stLinkButton a{
       display:flex!important;justify-content:flex-start!important;align-items:center!important;gap:10px;
       min-height:44px!important;padding:8px 12px!important;border-radius:14px!important;
       background:#eaf7f0!important;border:1px solid #cde9d8!important;color:#145f43!important;text-decoration:none!important;font-weight:650
    }
    [data-testid="stSidebar"] .stLinkButton a > :is(div,span){justify-content:flex-start!important;margin-inline:0!important}
    [data-testid="stSidebar"] .stLinkButton a:hover{background:#daefe3!important}
    [data-testid="stSidebar"] .st-key-toggle_guide150 button{background:#eaf1f8!important;border:1px solid #d8e5f0!important;color:#094780!important}
    [data-testid="stSidebar"] [data-testid="stExpander"]{border:1px solid #dbe5ed!important;border-radius:15px!important;background:#fff!important;box-shadow:0 2px 8px #17354e0d!important}
    [data-testid="stSidebar"] [data-testid="stExpander"] summary{border-radius:15px!important;padding:12px!important;color:#17354e!important}
    [data-testid="stSidebar"] [data-testid="stExpander"] button{min-height:40px!important;font-size:.85rem!important}
    [data-testid="stSidebar"] [data-testid="stExpander"] [data-testid="stCaptionContainer"] p{color:#4d6579!important}
    [class*="st-key-br150_guide_"]{background:#fffdfb!important;border:1px solid #eccbd0!important;border-left:4px solid #c82d3e!important;padding:16px!important;border-radius:18px!important;box-shadow:0 5px 13px #8b263216!important;margin:5px 0 12px!important}
    .br150-guidehead{display:flex;flex-wrap:wrap;gap:8px;justify-content:space-between;color:#a12639;font-size:.76rem;line-height:1.4;font-weight:700;letter-spacing:.02em}
    .br150-guidebody strong{display:block;color:#094780;font-size:1.12rem;margin:8px 0 5px}
    .br150-guidebody p{color:#294860;font-size:.95rem;margin:0 0 8px;line-height:1.5}
    .br150-guidehint{font-size:.78rem;color:#784752;line-height:1.4}
    .br150-mock{background:#f1f6fa;padding:15px;border-radius:14px;color:#4d6579;font-size:.72rem;font-weight:650}
    .br150-mock>div{border:3px solid #c82d3e;background:white;border-radius:11px;padding:14px;margin-top:8px;color:#094780;font-size:1rem}
    [class*="st-key-br150_guide_"] [data-testid="stHorizontalBlock"]{gap:.5rem!important;flex-wrap:nowrap!important}
    [class*="st-key-br150_guide_"] [data-testid="stColumn"]{min-width:0!important;flex:1 1 0!important;width:auto!important}
    [class*="st-key-br150_guide_"] button{min-height:40px!important;font-size:.81rem!important;padding:5px 4px!important;white-space:normal!important}
    [class*="st-key-br150_guide_"] button :is(p,span,div){white-space:normal!important;text-overflow:clip!important;overflow:visible!important;line-height:1.25!important}
    @media(max-width:480px){[class*="st-key-br150_guide_"]{padding:11px!important}.br150-guidebody strong{font-size:1rem}.br150-guidebody p{font-size:.86rem}.br150-guidehead{font-size:.70rem}}
    @media(max-width:400px){[class*="st-key-br150_guide_"] button{font-size:.72rem!important;letter-spacing:0!important;padding:4px 2px!important;white-space:normal!important}[class*="st-key-br150_guide_"] button :is(p,span,div){font-size:.72rem!important;letter-spacing:0!important;white-space:normal!important}}
    </style>''',unsafe_allow_html=True)

    def esc(v): return html.escape(str(v))
    def brand():
        st.markdown('''<div class="brand"><div class="mark"><svg viewBox="0 0 32 32" fill="none"><rect x="4" y="5" width="24" height="22" rx="5" stroke="#094780" stroke-width="2"/><path d="M9 16l5 5 9-10" stroke="#ed701b" stroke-width="3" stroke-linecap="round" stroke-linejoin="round"/><path d="M10 5v4m12-4v4" stroke="#094780" stroke-width="2" stroke-linecap="round"/></svg></div><div><strong>BonoRepro</strong><small>Pago de bonos de reproductoras</small></div></div>''',unsafe_allow_html=True)
    def hero(title,sub=''): st.markdown(f'<div class="page146"><h1>{esc(title)}</h1>'+ (f'<p>{esc(sub)}</p>' if sub else '')+'</div>',unsafe_allow_html=True)
    # La guía solo conserva progreso en session_state; no opera sobre Service.
    def tour150(context,title,steps,standalone=False):
        if not steps or (not standalone and not st.session_state.get('rt_live_manual',False)):return
        tag=hashlib.sha256((u['role']+'|'+context+'|'+str([s[0] for s in steps])).encode()).hexdigest()[:16]
        slot='br150_lesson_pos' if standalone else 'br150_live_pos'
        saved=st.session_state.get(slot,('',0));idx=max(0,min(saved[1],len(steps)-1)) if saved[0]==tag else 0
        st.session_state[slot]=(tag,idx)
        name,description,selector=steps[idx]
        with st.container(key='br150_guide_'+tag):
            st.markdown(f'<div class="br150-guidehead"><span>{"MANUAL INTERACTIVO" if standalone else "GUÍA EN VIVO"} · {esc(title)}</span><b>{idx+1} / {len(steps)}</b></div><div class="br150-guidebody"><strong>{esc(name)}</strong><p>{esc(description)}</p><div class="br150-guidehint">'+('Lección de consulta · no modifica ningún expediente.' if standalone else 'Busca el marco rojo. Si el control está dentro de un panel, ábrelo; si todavía no aparece, completa el requisito indicado. La guía no guarda, aprueba ni envía.')+'</div></div>',unsafe_allow_html=True)
            if standalone:
                st.markdown(f'<div class="br150-mock"><span>CONTROL O SECCIÓN DE REFERENCIA (EJEMPLO)</span><div>{esc(name)}</div></div>',unsafe_allow_html=True)
            elif selector:
                # Closed expanders keep their controls in the DOM. Mark their summary
                # too, using only atomic key selectors (never nest :has()).
                keys=re.findall(r'\[class\*="st-key-[^"]+"\]',selector)
                collapsed=','.join('details:not([open]):has('+k+') > summary' for k in dict.fromkeys(keys))
                marking='{outline:3px solid #c82d3e!important;outline-offset:3px!important;border-radius:8px!important;scroll-margin-top:100px!important;box-shadow:0 0 0 4px #c82d3e18!important}'
                st.markdown('<style>'+selector+marking+(collapsed+marking if collapsed else '')+'</style>',unsafe_allow_html=True)
            st.progress((idx+1)/len(steps))
            a,b,c=st.columns([1,1,1])
            def move(n):st.session_state[slot]=(tag,n)
            a.button('Anterior',key='br150_prev_'+tag,disabled=idx==0,on_click=move,args=(max(0,idx-1),),use_container_width=True)
            if idx<len(steps)-1:b.button('Siguiente',key='br150_next_'+tag,on_click=move,args=(idx+1,),use_container_width=True)
            else:b.button('Reiniciar guía',key='br150_end_'+tag,on_click=move,args=(0,),use_container_width=True)
            if not standalone:c.button('Cerrar guía',key='br150_close_'+tag,on_click=close_guide150,use_container_width=True)
            else:c.caption('Último paso' if idx==len(steps)-1 else 'Sin cambios en datos')
            if idx==len(steps)-1 and not standalone:st.caption('Fin de esta guía. Al cambiar de actividad, la ayuda se actualizará automáticamente.')
    def close_guide150():
        st.session_state.rt_live_manual=False;st.session_state.pop('br150_live_pos',None)
    def toggle_guide150():
        if st.session_state.get('rt_live_manual',False):close_guide150()
        else:st.session_state.rt_live_manual=True;st.session_state.pop('br150_live_pos',None)
    def open_manual41():
        st.session_state.rt_nav='Más herramientas'
        st.session_state.tools_view146='Manual'
    def live_manual(page):
        steps=page_guide41(page,can_create,u['role']=='admin',can_manage_payroll148(),u['role'] in ('admin','coordinador_cg','gg'))
        tour150(page,page,steps)
    def manual_library150():
        st.subheader('Manual en vivo · Centro de aprendizaje')
        st.caption('Consulta todas las rutas sin guardar, enviar ni modificar datos. Activa la guía en vivo para ver los controles reales de tu perfil.')
        typ=st.selectbox('Tipo de bono',TYPES,key='br41_lesson_type')
        lessons=[]
        def add(group,name,role,steps):lessons.append((group,name,role,steps))
        for page in ('Centro de gestión','Expedientes','Catálogo de lotes','Histórico y auditoría','Calendario'):
            add('Navegación y consulta',page,'Todos',page_guide41(page,True,True,True,True))
        add('Navegación y consulta','Consultar expediente','Todos',[step150('Selecciona el expediente','Abre Expedientes; selecciona el bono y la vista Consultar.','exp_select','exp_view146_'),step150('Información registrada','Selecciona Lotes, Personal y asistencia, Cálculo o Historial según tus permisos. Descarga los Excel disponibles y revisa auditoría.','detail_view147_')])
        add('Flujo del bono','Crear nuevo bono',('asistente_prod','asistente_cg'),create_guide150())
        add('Flujo del bono','Planilla de Gestión Humana',('gh','coordinador_cg'),payroll_guide150())
        for j in range(len(STEPS)):
            add('Flujo del bono',f'{j+1}. {STEPS[j][1]}',STEPS[j][2],activity_guide150(j,typ=typ))
            if j in (0,1):add('Flujo del bono',f'{j+1}. {STEPS[j][1]} · Excel por lote',STEPS[j][2],activity_guide150(j,excel=True,typ=typ))
            add('Correos y cierre',f'{j+1}. Notificar · {STEPS[j][1]}',STEPS[j][2],mail_guide41(j)+mail_guide41(j,'Aceptado'))
        for route,role,name in [('prod','jefe_prod','Producción: observar y devolver a Cálculo'),('cg','coordinador_cg','Coordinación: observar con Excel marcado'),('gg','gg','Gerencia General: observar a Coordinación')]:
            add('Observaciones y rectificación',name,role,observation_guide41(route)+mail_guide41(4,variant='review' if route=='cg' else 'return'))
        add('Observaciones y rectificación','Subsanación del cálculo','asistente_cg',activity_guide150(4,typ=typ,subsanation=True)+mail_guide41(4)+mail_guide41(4,'Aceptado'))
        add('Observaciones y rectificación','Rectificar bono activo','coordinador_cg',rectify_guide41())
        add('Observaciones y rectificación','Devolver, observar, cancelar o retirar','coordinador_cg',action_guide41('Devolver actividad anterior'))
        add('Correos y cierre','Aviso rechazado o incierto','admin',mail_guide41(4,'Incierto')+page_guide41('Correos'))
        add('Administración','Configuración y bandeja de correos','admin',page_guide41('Correos'))
        add('Administración','Conexión y usuarios','admin',page_guide41('Administración'))
        add('Administración','Práctica temporal y sesión','admin',[step150('Entrar a modo práctica','En el menú de usuario, el administrador puede activar práctica temporal. Usa solo datos ficticios; no se modifica Google Sheets ni se envían correos.','enter_practice145'),step150('Salir de práctica','Sal de práctica únicamente cuando termines; se descartan todos sus registros temporales. Cierra sesión al finalizar.','leave_practice145','br150_logout')])
        add('Navegación y consulta','Usar la guía, pedir ayuda y cerrar sesión','Todos',[step150('Activar y recorrer la guía','Activa Manual en vivo desde el menú lateral. Usa Anterior, Siguiente y Reiniciar guía. Se adapta al expediente y etapa actual. Cierra la guía cuando ya no la necesites.','toggle_guide150'),step150('Pedir ayuda','Si un control no aparece, verifica tu perfil y los requisitos. Utiliza Ayuda por WhatsApp para comunicarte con soporte. No compartas DNI, contraseñas o importes en canales no autorizados.','br151_sidebar_help'),step150('Cerrar sesión','Expande tu usuario al terminar y cierra sesión. No compartas credenciales.','br150_logout')])
        st.caption('Perfil actual: '+ROLES[u['role']]+'. Las lecciones de otros perfiles son informativas; no otorgan permisos.')
        c1,c2=st.columns(2)
        group=c1.selectbox('Tema',['Todos',*dict.fromkeys(x[0] for x in lessons)],key='br41_lesson_group')
        profile=c2.selectbox('Perfil',['Todos',*ROLES],format_func=lambda v:ROLES.get(v,v),key='br41_lesson_profile')
        q=norm(st.text_input('Buscar en el manual',placeholder='Ej. DNI, asistencia, observación, correo, pago',key='br41_lesson_search'))
        visible=[x for x in lessons if (group=='Todos' or x[0]==group) and (profile=='Todos' or x[2] in ('Todos',profile) or isinstance(x[2],tuple) and profile in x[2] or profile=='admin') and (not q or all(t in norm(' '.join([x[1],*[s[0]+' '+s[1] for s in x[3]]])) for t in q.split()))]
        if not visible:
            st.info('No hay lecciones con esa búsqueda. Cambia el tema, perfil o texto.');return
        names={x[1]:x for x in visible}
        if st.session_state.get('br150_lesson') not in names:st.session_state.pop('br150_lesson',None)
        lesson=st.selectbox('¿Qué quieres aprender?',list(names),key='br150_lesson')
        selected=names[lesson]
        st.caption('Perfil de referencia: '+(' / '.join(ROLES.get(r,r) for r in selected[2]) if isinstance(selected[2],tuple) else ROLES.get(selected[2],selected[2])))
        tour150('lesson:'+typ+':'+lesson,lesson,selected[3],standalone=True)
        if st.button('Activar guía en Expedientes →',type='primary',key='br150_activate',use_container_width=True):
            st.session_state.rt_live_manual=True;st.session_state.pop('br150_live_pos',None)
            st.session_state.rt_nav='Expedientes';st.rerun()

    def work_guide41(p,i,can_do):
        if not st.session_state.get('rt_live_manual',False):return
        phase,n,allowed=guide_context41(p,state,u,can_do,personal_enabled(),can_manage_payroll148())
        tag=p['id']+'_'+str(p['revision'])+'_'+phase
        title=STEPS[i][1]
        if phase in ('return-review','return'):
            steps=mail_guide41(i,n.get('state','Sin aviso'),notice_delivery146(n)['mode'],variant='review' if phase=='return-review' else 'return',can_send=allowed)
            title='Notificar observaciones' if allowed else 'Esperar notificación de observaciones'
        elif phase=='mail':
            if n:
                mode=notice_delivery146(n)['mode']
                steps=mail_guide41(i,n.get('state','Sin aviso'),mode,can_send=allowed,has_attachment=(i!=5 or mode=='oficial' or calculation_notice191(n)))
                if n.get('subsanation37') and n.get('state')=='Pendiente':
                    r=n['subsanation37']
                    steps.insert(0,step150('Ruta de subsanación','El cálculo quedó guardado. '+('La validación de Producción se conserva; el aviso corresponde a Coordinación.' if r['direct'] else 'Los datos o resultados cambiaron; se requiere nueva validación de Producción.'),'guide41_stage_mail'))
            else:steps=[step150('Aviso no disponible','Solicita apoyo al administrador para revisar el aviso de esta revisión. No vuelvas a registrar la actividad.','work146')]
            title='Notificar y cerrar · '+title
            tag+='_'+str(n.get('state',''))
        elif phase=='payroll':
            title='Planilla de referencia pendiente';steps=payroll_guide150()
        elif phase=='readonly':
            if i in (1,2) and can_manage_payroll148():
                steps=payroll_guide150()+[step150('Actividad de otro responsable','La planilla es independiente. La actividad corresponde a '+ROLES[STEPS[i][2]]+'. Consulta los avances sin modificar el bono.','exp_select')]
            else:steps=[step150('Consultar actividad actual','Esta actividad corresponde a '+ROLES[STEPS[i][2]]+'. Puedes consultar la información que permite tu perfil. No debes repetir ni suplir la tarea del responsable.','exp_select','exp_view146_')]
        elif phase=='personal-blocked':
            steps=activity_guide150(i,personal=False)
        else:
            if i in (1,2) and can_manage_payroll148():
                # Opción explícita: evita obligar a recorrer una carga que ya existe.
                options=['Realizar actividad','Actualizar planilla']
            else:options=['Realizar actividad']
            if i==6 and personal_enabled():options.append('Observar y devolver a Cálculo')
            if 1<=i<=7 and not p.get('review_active37') and not (i==6 and state.get('notices14',{}).get(p.get('return_notice36'),{}).get('gg38')):options.append('Observar y devolver actividad anterior')
            focus=st.selectbox('Ruta de ayuda',options,key='br41_focus_'+tag) if len(options)>1 else options[0]
            tag+='_'+focus
            if focus=='Actualizar planilla':steps=payroll_guide150()
            elif focus=='Observar y devolver a Cálculo':steps=observation_guide41('cg')
            elif focus=='Observar y devolver actividad anterior':steps=observation_guide41('gg' if i==7 else 'prod')
            else:
                excel=st.session_state.get('stage15_mode_'+p['id']+'_'+str(p['revision']))=='Excel por lote'
                partmode=None
                if i==2 and state.get('payrolls'):
                    periods=state['payrolls']
                    period=st.session_state.get('part_period_'+p['id']+'_'+str(p['revision']),max(periods,key=lambda k:periods[k][-1]['at']))
                    if period in periods:
                        draftkey='part_draft_'+u['login']+'_'+p['id']+'_'+str(p['revision'])+'_'+period+'_'+str(periods[period][-1]['revision'])
                        partmode=st.session_state.get('part_mode_'+draftkey,'Pegar DNI')
                steps=activity_guide150(i,excel,bool(state.get('payrolls')),p['type'],partmode,personal_enabled(),bool(p.get('review_active37')))
                saved=p.get('reopen_backup',{}).get(str(i))
                if saved and p.get('observation') and not p.get('review_active37') and not (i==6 and state.get('notices14',{}).get(p.get('return_notice36'),{}).get('gg38')):
                    steps.insert(0,step150('Información recuperable','Si los datos anteriores son correctos y la observación no exige cambiarlos, puedes recuperar la información guardada y continuar con el correo. Si requiere corrección, revisa los campos antes de registrar.','restore_'))
        tour150(tag,title,steps)


    LOCAL_DEMO=os.getenv('REPROTRACK_DEMO','').strip()=='1'
    DEMO=LOCAL_DEMO
    def demo_store():
        path=Path(os.getenv('REPROTRACK_DEMO_DB',str(Path(__file__).parent/'reprotrack_demo.sqlite3'))); path.parent.mkdir(parents=True,exist_ok=True); return SQLiteStore(path)
    @st.cache_resource(show_spinner=False)
    def shared_lock(): return threading.RLock()
    @st.cache_resource(show_spinner=False)
    def google_book144(sid, key_id):
        import gspread
        from google.oauth2.service_account import Credentials
        cfg=dict(st.secrets['gcp_service_account'])
        if not sid: raise RuntimeError('SPREADSHEET_ID vacío.')
        credentials=Credentials.from_service_account_info(cfg,scopes=['https://www.googleapis.com/auth/spreadsheets'])
        return gspread.authorize(credentials).open_by_key(sid)
    def google_store():
        sid=text(st.secrets['SPREADSHEET_ID']);key_id=text(st.secrets['gcp_service_account'].get('private_key_id'))
        return SheetsStore(google_book144(sid,key_id),shared_lock())
    @st.cache_resource(show_spinner=False)
    def login_attempts(): return threading.Lock(),{}

    def authenticate(users,login,password):
        lock,attempts=login_attempts(); login=text(login).lower(); u=users.get(login); key=login if u else '__unknown__'
        with lock:
            n,until,last=attempts.get(key,(0,0,0)); tick=time.monotonic()
            if tick<until: return 'LOCKED'
            if tick-last>600:n=0
            if verify_password(password,u['password_hash'] if u else '0'*32+':'+'0'*64) and u:
                attempts.pop(key,None);return {'login':login,'fingerprint':fingerprint(u),'last':tick}
            n+=1;attempts[key]=(n,tick+30 if n>=5 else 0,tick);return None

    def clear_session():
        for k in list(st.session_state): del st.session_state[k]

    LOGIN_CSS='''<style>
    [data-testid="stToolbar"],[data-testid="stDecoration"],[data-testid="manage-app-button"],.stAppDeployButton,footer{display:none!important}
    [data-testid="stHeader"]{background:transparent!important;border-bottom:0!important;box-shadow:none!important}
    [data-testid="stAppViewContainer"],[data-testid="stMain"]{background:radial-gradient(1100px 600px at 15% 0%,#dbe8f5 0%,transparent 60%),radial-gradient(900px 520px at 100% 100%,#fde6d4 0%,transparent 55%),#edf2f6!important}
    [data-testid="stMainBlockContainer"]{min-height:100vh;min-height:100dvh;display:flex;flex-direction:column;padding:1.2rem 1.2rem calc(1.2rem + 28px)!important;box-sizing:border-box}
    [data-testid="stMainBlockContainer"]>[data-testid="stVerticalBlock"]{flex:1;width:100%;justify-content:center}
    .st-key-login_shell{width:min(440px,100%);margin:0 auto;background:#fff;border:1px solid var(--line);border-top:4px solid var(--orange);border-radius:18px;padding:30px 30px 22px!important;box-shadow:0 22px 55px #07345e24;gap:.2rem}
    .st-key-login_shell .brand{justify-content:center;align-items:center;margin:0 0 14px}
    .st-key-login_shell .brand strong,.st-key-login_shell .brand small{text-align:left}
    .lg-welcome{text-align:center;margin:0 0 16px;padding-bottom:14px;border-bottom:1px solid var(--line)}
    .lg-welcome h1{margin:0!important;padding:0!important;color:var(--blue)!important;font-size:1.9rem!important;font-weight:780;letter-spacing:-.04em}
    .lg-welcome p{margin:4px 0 0;color:var(--muted);font-size:.9rem}
    .st-key-login_shell [data-testid="stForm"],.st-key-login_shell [data-testid="stForm"]>*,.st-key-login_shell [data-testid="stVerticalBlockBorderWrapper"]{border:0!important;box-shadow:none!important;background:transparent!important}.st-key-login_shell [data-testid="stForm"]{padding:0!important}
    .st-key-login_shell button[kind="primaryFormSubmit"],.st-key-login_shell button[data-testid="stBaseButton-primaryFormSubmit"]{min-height:2.8rem;font-size:1rem;background:linear-gradient(120deg,#0d5a9e,#07345e);border:0;color:#fff;margin-top:.3rem}
    .lg-foot{text-align:center;color:#7a8da0;font-size:.72rem;letter-spacing:.05em;margin-top:.9rem}
    </style>'''

    def gate():
        if DEMO:
            with st.sidebar:
                st.warning('PRÁCTICA LOCAL · Sin conexión a Google')
                role=st.selectbox('Simular responsable',list(ROLES),format_func=ROLES.get,key='demo_role')
                farm=st.selectbox('Ámbito de práctica',['Todas',*FARMS],key='demo_farm') if role!='admin' else 'Todas'
            return {'login':'demo_'+role,'name':'Usuario de práctica','role':role,'farm':farm}
        try: users=load_users(st.secrets['reprotrack_auth']['users'])
        except Exception:
            hero('BonoRepro','Acceso corporativo');st.error('Falta configurar usuarios válidos en Secrets. Genera un usuario con python app.py --crear-usuario. No existe acceso anónimo.');st.stop()
        state=st.session_state.get('rt_identity',{}); user=users.get(state.get('login'))
        if user and state.get('fingerprint')==fingerprint(user) and time.monotonic()-state.get('last',0)<1800:
            state['last']=time.monotonic();return user
        if state: clear_session()
        st.markdown(LOGIN_CSS,unsafe_allow_html=True)
        with st.container(key='login_shell'):
            brand()
            st.markdown('<div class="lg-welcome"><h1>Bienvenido</h1><p>Gestión de bonos de reproductoras</p></div>',unsafe_allow_html=True)
            with st.form('login',clear_on_submit=False,border=False):
                login=st.text_input('Usuario',placeholder='Tu usuario corporativo');pwd=st.text_input('Contraseña',type='password',placeholder='••••••••');submit=st.form_submit_button('Ingresar',type='primary',use_container_width=True)
            if submit:
                ident=authenticate(users,login,pwd)
                if ident=='LOCKED': st.warning('Demasiados intentos fallidos. Espera 30 segundos e inténtalo de nuevo.')
                elif ident: st.session_state.rt_identity=ident;st.rerun()
                else: st.error('No se pudo ingresar. Verifica tus datos o inténtalo más tarde.')
            with st.expander('Ayuda de acceso'):
                st.caption('Ingresa con tu usuario corporativo. Si no tienes acceso, solicita al administrador la asignación de usuario y perfil. Después de ingresar encontrarás Manual en vivo y Biblioteca del manual en el menú lateral.')
            st.markdown('<div class="lg-foot">Acceso corporativo · Don Pollo</div>',unsafe_allow_html=True)
        st.stop()

    u=gate()
    PRACTICE=not LOCAL_DEMO and u['role']=='admin' and st.session_state.get('practice145',False) is True
    DEMO=LOCAL_DEMO or PRACTICE

    def switch_practice145(enabled):
        # Los formularios, archivos cargados y selecciones de un entorno nunca pasan al otro.
        auth=st.session_state.get('rt_identity')
        clear_session()
        if auth:st.session_state.rt_identity=auth
        if enabled:st.session_state.practice145=True

    try:
        if PRACTICE:
            if 'practice_events145' not in st.session_state:st.session_state.practice_events145=[]
            store=MemoryStore145(st.session_state.practice_events145,shared_lock())
        else:store=demo_store() if LOCAL_DEMO else google_store()
        if not DEMO and not store.initialized():
            hero('Primera instalación','Crea únicamente las hojas RT1_Granjas y RT1_Registro.')
            st.info('No se cambiarán las hojas de IncubaTrack. Utiliza primero un libro de prueba privado.')
            if u['role']=='admin':
                st.button('Entrar a modo práctica',key='practice_install145',on_click=switch_practice145,args=(True,))
                confirm=st.checkbox('Confirmo que este es el libro autorizado y que sus permisos son adecuados.')
                if st.button('Inicializar BonoRepro',disabled=not confirm,type='primary'):
                    store.initialize();st.session_state.rt_flash='Base de BonoRepro inicializada correctamente.';st.rerun()
            else: st.warning('Un administrador debe inicializar la base.')
            if st.button('Cerrar sesión'):clear_session();st.rerun()
            st.stop()
        svc=Service(store,u);state=svc.state()
    except Exception as ex:
        hero('No se pudo abrir la base','La aplicación no continuará con datos parciales ni guardará datos en otro destino.')
        st.error(str(ex) if isinstance(ex,(RuleError,StorageError)) else 'Revisa Secrets, conectividad y permisos del libro. No se mostraron detalles sensibles.')
        if st.button('Reintentar'):st.rerun()
        if u['role']=='admin' and not LOCAL_DEMO and not PRACTICE:st.button('Entrar a modo práctica',key='practice_on_error145',on_click=switch_practice145,args=(True,))
        if not LOCAL_DEMO and st.button('Cerrar sesión'):clear_session();st.rerun()
        st.stop()

    lots={k:v for k,v in state['lots'].items() if scope(u,v['farm'])}; processes={k:v for k,v in state['processes'].items() if scope(u,v['farm'])}
    farms=[f for f in FARMS if scope(u,f)]; can_create=u['role'] in ('admin','asistente_prod','asistente_cg')
    NAV=['Centro de gestión','Expedientes','Histórico y auditoría','Más herramientas']
    with st.sidebar:
        brand()
        st.caption('GESTIÓN OPERATIVA')
        if st.session_state.get('rt_nav')=='Granjas y lotes':
            st.session_state.rt_nav='Más herramientas';st.session_state.tools_view146='Catálogo de lotes'
        if st.session_state.get('rt_nav')=='Maestro de personal':st.session_state.rt_nav='Histórico y auditoría'
        if st.session_state.get('rt_nav') not in NAV:st.session_state.rt_nav=NAV[0]
        nav_icons={'Centro de gestión':'dashboard','Expedientes':'folder_open','Histórico y auditoría':'history','Más herramientas':'settings'}
        for p in NAV:
            if st.button(p,icon=':material/'+nav_icons[p]+':',key='nav_'+p,use_container_width=True,type='primary' if st.session_state.rt_nav==p else 'secondary'):
                st.session_state.rt_nav=p;st.rerun()
        with st.container(key='br151_sidebar_help'):
            st.divider()
            st.caption('AYUDA')
            st.button('Cerrar guía en vivo' if st.session_state.get('rt_live_manual') else 'Manual en vivo',key='toggle_guide150',icon=':material/help_outline:',on_click=toggle_guide150,use_container_width=True)
            st.button('Biblioteca del manual',key='br41_library',icon=':material/menu_book:',on_click=open_manual41,use_container_width=True)
            st.link_button('Ayuda por WhatsApp','https://wa.me/51977321232',icon=':material/chat:',use_container_width=True)
            with st.expander(u['name'],expanded=False,icon=':material/account_circle:'):
                st.caption(ROLES[u['role']]+' · '+u['farm'])
                if u['role']=='admin':
                    if not DEMO:
                        mode_label=MAIL_MODES146[mail_policy146(state)['mode']]
                        st.caption('Correos: '+mode_label)
                        if st.button('Configurar correos',key='sidebar_mail146',use_container_width=True):
                            st.session_state['tools_view146']='Correos';st.session_state.rt_nav='Más herramientas';st.rerun()
                    if not LOCAL_DEMO:
                        if PRACTICE:
                            st.warning('Práctica temporal · sin cambios reales')
                            st.button('Salir de práctica',key='leave_practice145',on_click=switch_practice145,args=(False,),use_container_width=True,help='Descarta todos los registros temporales.')
                        else:
                            st.button('Entrar a modo práctica',key='enter_practice145',on_click=switch_practice145,args=(True,),use_container_width=True,help='Empieza con un registro temporal vacío, sin modificar Google Sheets ni enviar correos.')
                if not LOCAL_DEMO and st.button('Cerrar sesión',key='br150_logout',use_container_width=True):clear_session();st.rerun()

    st.markdown(f'<div class="context"><span>GRUPO DON POLLO &nbsp; / &nbsp; GERENCIA DE PLANEAMIENTO ESTRATÉGICO</span><span>{"ENTORNO DE PRÁCTICA" if DEMO else ""} {now():%d/%m/%Y}</span></div>',unsafe_allow_html=True)
    if PRACTICE:st.info('Modo práctica: usa solo datos ficticios. No se guarda en Google Sheets, no se envían correos y al salir se descartan los registros.')
    def notify21(message,level='success',rerun=True):
        st.session_state['rt_feedback21']={'message':str(message),'level':level,'at':now().strftime('%d/%m/%Y %H:%M:%S'),'fresh':True}
        if rerun:st.rerun()
    def mail_feedback21(result,context='Correo'):
        level,message=mail_result21(result,context)
        notify21(message,level)
    old_flash=st.session_state.pop('rt_flash',None)
    if old_flash:notify21(old_flash,rerun=False)
    feedback_slot=st.empty()
    def render_feedback21():
        item=st.session_state.get('rt_feedback21')
        if not item:return
        with feedback_slot.container():
            a,b=st.columns([8,1])
            getattr(a,item['level'])(item['message'])
            a.caption('Última operación · '+item['at'])
            if b.button('✕',key='dismiss_feedback21',help='Cerrar confirmación'):
                st.session_state.pop('rt_feedback21',None);st.rerun()
        if item.pop('fresh',False) and hasattr(st,'toast'):
            st.toast(item['message'],icon={'success':'✅','warning':'⚠️','error':'❌','info':'ℹ️'}[item['level']])
    render_feedback21()
    def email_config14():
        return {} if DEMO else st.secrets.get('email',{})
    def perform(fn,message,open_process=False):
        st.session_state.pop('rt_feedback21',None);feedback_slot.empty()
        try:
            with st.spinner('Registrando operación…'):
                e=fn()
        except RuleError as ex:notify21(str(ex),'warning',False);st.warning(str(ex));return
        except StorageError as ex:
            ref=uuid.uuid4().hex[:8];detail=diagnostic144(ex)
            logging.getLogger('bonorepro').warning('BR %s almacenamiento %s: %s',VERSION144,ref,detail)
            notify21(str(ex),'error',False);st.error(str(ex))
            if u['role']=='admin':
                st.caption('Diagnóstico de almacenamiento');st.code('BonoRepro '+VERSION144+' | '+ref+' | '+detail,language='text')
            return
        except Exception as ex:
            ref=uuid.uuid4().hex[:8];detail=diagnostic144(ex)
            logging.getLogger('bonorepro').error('BR %s operación %s: %s',VERSION144,ref,detail)
            notify21(f'No se pudo confirmar la operación. Referencia: {ref}. Actualiza antes de repetir.','error',False)
            st.error(f'No se pudo confirmar la operación. Referencia: {ref}.')
            if u['role']=='admin':
                st.caption('Diagnóstico de la operación');st.code('BonoRepro '+VERSION144+' | '+ref+' | '+detail,language='text')
                st.caption('Comparte esta referencia con Control de Gestión. No contiene credenciales ni datos de personal.')
            return
        try:
            cfg=email_config14()
            if isinstance(e,dict) and e['event_type'] in NOTICE_KINDS146 and not DEMO and cfg.get('enabled') is True and cfg.get('auto_send',True) is True:
                with st.spinner('Registrando notificación…'):
                    message+=automatic_notice146(svc,cfg,e)
            else:message+=automatic_notice146(svc,cfg,e,practice=DEMO)
        except Exception as ex:
            logging.getLogger('bonorepro').warning('BR %s aviso no confirmado: %s',VERSION144,type(ex).__name__)
            message+=' · Actividad guardada; revisa el estado del aviso en Correos.'
        if open_process and isinstance(e,dict):
            st.session_state.rt_selected=e['entity_id'];st.session_state.rt_nav='Expedientes';st.session_state.exp_mode145='work';st.session_state.pop('exp_view146',None)
            for k in ('exp_period','exp_farm','exp_type','exp_select'):st.session_state.pop(k,None)
        notify21(message,'warning' if 'revisa el estado del aviso' in message else 'success')

    def review_history_ui37(p,where):
        if not personal_enabled() or not review_access37(u,p) or not p.get('reviews37'):return
        with st.container(key='guide41_review_history_'+where), st.expander('Observaciones y subsanaciones de Control de Gestión',expanded=bool(p.get('review_active37'))):
            for r in reversed(p['reviews37']):
                st.markdown('**'+r['status']+'**')
                st.caption(mail_date146(r['at'],True)+' · '+r['actor']+' · Revisión '+str(r['revision']))
                st.write(r['reason'])
                st.caption(f"Importe anterior: S/ {r['net_before']:,.2f}")
                if 'net_after' in r:
                    st.write(f"Importe actualizado: S/ {r['net_after']:,.2f} · Variación: S/ {r['net_after']-r['net_before']:+,.2f}")
                    st.write('Corrección: '+r['correction'])
                try:
                    for f,b in review_files37(state,p,r,u):st.download_button('Descargar '+('Excel observado' if f.startswith('Calculo_Observado') else 'Excel original'),b,f,key='reviewfile37_'+where+r['id']+f)
                except RuleError as ex:st.warning(str(ex))

    def review_return_ui37(p):
        with st.container(key='guide41_review_return'), st.expander('Observar el bono y devolver al asistente de cálculo'):
            st.caption('Se conserva el cálculo original, la validación previa, los participantes y la asistencia. El Excel marcado es evidencia, no cambia el cálculo oficial.')
            try:
                approval_ready14(state,p,6)
                key=p['id']+str(p['revision']);cache='review_original37_'+key
                if cache not in st.session_state:st.session_state[cache]=review_workbook37(state,p)
                original=st.session_state[cache]
                st.download_button('Descargar Excel completo para marcar observaciones',original,friendly_filename(p,'Calculo_Para_Revision_CG'),key='review_original_button37_'+key)
                mode=mail_policy146(state)['mode'];test=mode=='prueba'
                with st.container(key='guide41_review_form'), st.form('review_return37_'+key):
                    why=st.text_area('Observaciones obligatorias',max_chars=500,height=110)
                    file=st.file_uploader('Adjuntar Excel con celdas marcadas o comentarios (opcional)',type=['xlsx'])
                    to=st.text_input('Para: asistente de cálculo',value=TEST_EMAIL146 if test else corporate37(p['done'][4]['actor']),disabled=test)
                    coord=st.text_input('Correo de Coordinación para recibir la subsanación',value=TEST_EMAIL146 if test else corporate37(u['login']),disabled=test)
                    prod=st.text_input('Correo de Producción si requiere nueva validación',value=TEST_EMAIL146 if test else corporate37(p['done'][5]['actor']),disabled=test)
                    st.caption('Si no cambia ningún dato validado, retorna a Coordinación. Si cambia, vuelve a Producción. Máximo 1.8 MB entre ambos Excel.')
                    ok=st.checkbox('Confirmo las observaciones y la devolución a Cálculo del bono.')
                    if st.form_submit_button('Registrar observaciones',type='primary'):
                        if not ok:st.warning('Confirma la devolución.')
                        else:perform(lambda:svc.return_calculation37(p['id'],p['revision'],why,to,coord,prod,file.getvalue() if file else None,original),'Observaciones registradas. Envía el correo para habilitar la subsanación.')
            except RuleError as ex:st.warning(str(ex))

    def review_mail_ui37(p,n):
        if not personal_enabled() or not review_access37(u,p):return
        with st.container(key='guide41_return_mail'), st.expander('Correo de observaciones de Coordinación',expanded=n['state']=='Pendiente'):
            st.caption('Estado: '+n['state'])
            if n['state']!='Pendiente' or not can_act(u,p['farm'],'coordinador_cg'):return
            d=notice_delivery146(n);mode=d['mode'];test=mode=='prueba';nid=n['id'];cfg=email_config14()
            try:
                files=review_package37(state,n,u)
                raw=st.text_input('Para',value='; '.join(d['recipients']),key='review_to37_'+nid,disabled=test)
                cc=st.text_input('CC',key='review_cc37_'+nid,disabled=test)
                subject=st.text_input('Asunto',value=review_subject37(n),key='review_sub37_'+nid,max_chars=180)
                note=st.text_area('Mensaje del correo (editable)',value=review_intro37(n),key='review_note37_'+nid,max_chars=4000)
                recipients=review_dest37(raw,mode);copies=[] if test else edited_cc(cc,recipients)
                if not subject.strip() or '\n' in subject or '\r' in subject:raise RuleError('Asunto inválido.')
                draft={**n,'delivery146':{**d,'recipients':recipients},'cc':copies,'custom_subject':subject,'custom_note':note,'attachments':files,'edited147':True}
                st.caption('Adjuntos: '+', '.join(f for f,_ in files))
                if st.checkbox('Vista previa',key='review_preview37_'+nid):
                    import streamlit.components.v1 as components
                    _,markup=message14({**cfg,'sender':cfg.get('sender') or TEST_EMAIL146},draft,recipients);components.html(markup,height=650,scrolling=True)
                ok=st.checkbox('Confirmo destinatarios y contenido',key='review_ok37_'+nid)
                if st.button('Enviar correo de observaciones',key='review_send37_'+nid,type='primary',disabled=not ok or DEMO or not cfg.get('enabled')):
                    mail_feedback21(dispatch14(svc,cfg,nid,notice=draft),'Correo de observaciones')
            except (RuleError,StorageError) as ex:st.warning(str(ex))
            except Exception:st.error('No se confirmó el envío. Consulta el estado en Correos antes de repetir.')

    def stage_mail_ui(p):
        # Only the completion that produced the current process revision is eligible.
        # Never fall back to older notices, even for administrators.
        pending=p.get('pending_close')
        if not pending:return
        step=len(p['done']);nid=pending['notice'];n=state.get('notices14',{}).get(nid)
        if not n or not can_act(u,p['farm'],STEPS[step][2]):return
        with st.container(key='guide41_stage_mail'), st.expander('Notificar actividad realizada por correo',expanded=True):
            st.markdown('**Cierre de lotes confirmado**' if closure_notice23(n) else '**Confirmación de pago**' if paid_notice1911(n) else '**Actividad completada: '+STEPS[step][1]+'**')
            d=notice_delivery146(n);mode=d['mode'];cfg=email_config14()
            st.caption('Siguiente responsable: '+ROLES.get(n.get('next_role146',n['role']),'—')+' · '+MAIL_MODES146[mode])
            if n['state']!='Pendiente':
                st.info('Estado del aviso: '+n['state'])
                if n['state']=='Aceptado':
                    if st.button('Cerrar etapa y habilitar siguiente',key='close_'+nid,type='primary'):perform(lambda:svc.close_stage(p['id'],p['revision']),'Etapa cerrada.')
                else:st.warning('El correo debe ser aceptado antes de cerrar. Consulta Correos para gestionar el reintento.')
                return
            locked_test=bool(n.get('subsanation37') and mode=='prueba')
            raw=st.text_area('Para (correos corporativos)',value=TEST_EMAIL146 if locked_test else '; '.join(d['recipients']),key='mail_to_'+nid,disabled=locked_test)
            raw_cc=st.text_area('CC (con copia)',key='mail_cc_'+nid,placeholder='correo@donpollo.pe; otro@donpollo.pe',disabled=locked_test)
            if mode=='prueba':st.caption('Prueba: asunto [PRUEBA]. En Cálculo del bono se adjunta el Excel real; verifica los destinatarios corporativos.')
            subject=st.text_input('Asunto',value=(closure_subject23(n) if closure_notice23(n) else enabled_subject28(n) if enabled_notice28(n) else participants_subject30(n) if participants_notice30(n) else attendance_subject32(n) if attendance_notice32(n) else calculation_subject33(n) if calculation_notice191(n) else f"Bono pagado | {n['farm']} | {n['type']} | {mail_period146(n['period'])}" if paid_notice1911(n) else f"Autorización de pago de bono | {n['farm']} | {n['type']} | {mail_period146(n['period'])}" if payment_notice198(n) else f"Solicitud de aprobación de bono | {n['farm']} | {n['type']} | {mail_period146(n['period'])}" if executive_notice193(n) else f"BonoRepro | {'Rectificación · ' if n.get('action')=='Rectificación registrada' else ''}{n['activity']} | {n['farm']} | {mail_period146(n['period'])}"),max_chars=180,key='mail_sub_'+nid)
            if closure_notice23(n):
                note=st.text_area('Mensaje del correo (editable)',value=closure_intro23(n),max_chars=4000,height=150,key='mail_closure23_'+nid)
            elif enabled_notice28(n):
                note=st.text_area('Mensaje del correo (editable)',value=enabled_intro28(n),max_chars=4000,height=150,key='mail_enabled28_'+nid)
            elif participants_notice30(n):
                note=st.text_area('Mensaje del correo (editable)',value=participants_intro30(n),max_chars=4000,height=150,key='mail_part30_'+nid)
            elif attendance_notice32(n):
                note=st.text_area('Mensaje del correo (editable)',value=attendance_intro32(n),max_chars=4000,height=150,key='mail_att32_'+nid)
            elif calculation_notice191(n):
                note=st.text_area('Mensaje del correo (editable)',value=calculation_intro33(n),max_chars=4000,height=160,key='mail_calc33_'+nid,help='Los resultados y el Excel se generan automáticamente a partir del cálculo guardado.')
            elif paid_notice1911(n):
                note=st.text_area('Mensaje del correo (editable)',value=paid_intro1911(n),max_chars=4000,height=180,key='mail_paid1911_'+nid)
            elif payment_notice198(n):
                note=st.text_area('Mensaje del correo (editable)',value=payment_intro198(n),max_chars=4000,height=150,key='mail_intro198_'+nid)
            elif executive_notice193(n):
                note=st.text_area('Mensaje del correo (editable)',value=executive_intro195(n,[lots[k]['code'] for k in p['lots']]),max_chars=4000,height=150,key='mail_intro195_'+nid,help='Puedes cambiar el saludo y toda la introducción. Los importes, lotes, validaciones y el Excel se generan automáticamente.')
            else:
                note=st.text_area('Mensaje adicional',max_chars=1000,key='mail_note_'+nid)
            attachments=[]
            step=next((j for j,v in enumerate(STEPS) if v[1]==n['activity']),-1)
            summary=None;part_summary=None;att_summary=None;calc_summary=None
            if attendance_notice32(n):
                try:
                    if not personal_enabled():raise RuleError('Habilita el tratamiento de datos personales.')
                    attachments,att_summary=attendance_package32(state,n,u)
                    st.download_button('Descargar asistencia validada adjunta',attachments[0][1],attachments[0][0],key='mail_download_'+nid)
                except RuleError as ex:st.warning(str(ex));return
                except Exception:st.error('No se pudo generar el Excel de asistencia.');return
            elif participants_notice30(n):
                try:
                    if not personal_enabled():raise RuleError('Habilita el tratamiento de datos personales.')
                    attachments,part_summary=participants_package30(state,n,u)
                    st.download_button('Descargar formato de asistencia adjunto',attachments[0][1],attachments[0][0],key='mail_download_'+nid)
                except RuleError as ex:st.warning(str(ex));return
                except Exception:st.error('No se pudo generar el Excel de participantes.');return
            elif paid_notice1911(n) or executive_notice193(n) or payment_notice198(n):
                try:
                    if not personal_enabled():raise RuleError('Habilita el tratamiento de datos personales.')
                    attachments,summary=executive_package193(state,n,u)
                    st.download_button('Descargar consolidado final adjunto' if paid_notice1911(n) else 'Descargar relación de pago adjunta' if payment_notice198(n) else 'Descargar resumen ejecutivo adjunto',attachments[0][1],attachments[0][0],key='mail_download_'+nid)
                except RuleError as ex:st.warning(str(ex));return
                except Exception:st.error('No se pudo generar el resumen ejecutivo.');return
            elif calculation_notice191(n):
                try:
                    if not personal_enabled():raise RuleError('Habilita el tratamiento de datos personales.')
                    attachments,calc_summary=calculation_package33(state,n,u)
                    st.caption('Excel completo obligatorio · '+attachments[0][0])
                    st.download_button('Descargar Excel que se adjuntará',attachments[0][1],attachments[0][0],key='mail_download_'+nid)
                except RuleError as ex:st.warning(str(ex));return
                except Exception:st.error('No se pudo generar el Excel completo.');return
            elif mode=='oficial' and step in (2,3,4,5,6,7,8) and len(p['done'])==step and personal_enabled():
                if st.checkbox('Adjuntar Excel confirmado de esta etapa',key='mail_att_'+nid):
                    try:
                        if step==2 and p.get('participants'):attachments=[(friendly_filename(p,'Participantes_confirmados'),xlsx_template('Participantes',p,state,period=p['participants']['period'],filled=True))]
                        elif step==3 and p.get('attendance'):
                            a=p['attendance'];attachments=[(friendly_filename(p,'Asistencia_confirmada'),xlsx_template('Asistencia',p,state,start=a['start'],end=a['end'],filled=True))]
                        elif p.get('calc13'):attachments=[(friendly_filename(p,'Calculo_bono'),export_calc13(p,calculate13(state,p,p['calc13']['records'])))]
                        if not attachments:st.warning('No hay Excel confirmado disponible.')
                    except Exception:st.warning('No se pudo generar el adjunto.');return
            try:
                recipients=edited_recipients(raw,mode)
                cc=edited_cc(raw_cc,recipients)
                if not subject.strip() or '\n' in subject or '\r' in subject:raise RuleError('Asunto inválido.')
                if sum(len(b) for _,b in attachments)>2_000_000:raise RuleError('Adjuntos superiores a 2 MB.')
                draft={**n,'delivery146':{**d,'recipients':recipients},'edited147':True,'cc':cc,'custom_subject':subject.strip(),'custom_note':note,'attachments':attachments,'executive193':summary,'participants30':part_summary,'attendance32':att_summary,'calculation33':calc_summary}
                if st.checkbox('Vista previa del correo',key='mail_preview_'+nid):
                    import streamlit.components.v1 as components
                    _,markup=message14({**cfg,'sender':cfg.get('sender') or TEST_EMAIL146},draft,recipients);components.html(markup,height=750,scrolling=True)
                if attachments:st.caption('Adjunto: '+', '.join(a for a,_ in attachments))
                ok=st.checkbox('Confirmo destinatarios y contenido del correo',key='mail_ok_'+nid)
                if st.button('Enviar correo',key='mail_send_'+nid,type='primary',disabled=not ok or DEMO or cfg.get('enabled') is not True):
                    st.session_state.pop('rt_feedback21',None);feedback_slot.empty()
                    try:
                        with st.spinner('Enviando correo…'):
                            result=dispatch14(svc,cfg,nid,notice=draft)
                        mail_feedback21(result)
                    except (RuleError,StorageError) as ex:notify21(str(ex),'warning',False);st.warning(str(ex))
                    except Exception:notify21('Envío no confirmado. Consulta la bandeja de avisos antes de repetir.','error',False);st.error('Envío no confirmado. Consulta la bandeja de avisos antes de repetir.')
            except RuleError as ex:st.warning(str(ex))

    def status(p):return display_status(p)
    def labels(p):return ', '.join(lots[k]['code'] for k in p['lots'])
    def process_label145(p):
        codes=[lots[k]['code'] for k in p['lots']]
        shown=', '.join(codes[:3])+(' +'+str(len(codes)-3) if len(codes)>3 else '')
        return f"{p['farm']} | {p['type']} | {shown} | {p['period']}"
    def nextstep(p):return STEPS[len(p['done'])][1] if p['status']=='En gestión' else '—'
    def go(p):
        st.session_state.rt_selected=p['id'];st.session_state.rt_nav='Expedientes';st.session_state.exp_mode145='work';st.session_state.pop('exp_view146',None)
        for k in ('exp_period','exp_farm','exp_type','exp_select'):st.session_state.pop(k,None)
        st.rerun()
    def filter_processes(prefix,all_period=False):
        current=date_today().strftime('%Y-%m'); options=sorted({current,*[p['period'] for p in processes.values()]},reverse=True)
        a,b,c=st.columns(3)
        period=a.selectbox('Periodo',['Todos',*options] if all_period else options,index=0 if all_period else options.index(current),key=prefix+'_period')
        farm=b.selectbox('Granja',['Todas',*farms],key=prefix+'_farm'); typ=c.selectbox('Tipo de bono',['Todos',*TYPES],key=prefix+'_type')
        return sorted([p for p in processes.values() if (period=='Todos' or p['period']==period) and (farm=='Todas' or p['farm']==farm) and (typ=='Todos' or p['type']==typ)],key=lambda p:(p['period'],p['created']),reverse=True)

    ICONS={'folder':'<path d="M3 7h7l2 2h9v11H3z"/><path d="M3 7V4h7l2 2h7v3"/>','clock':'<circle cx="12" cy="12" r="9"/><path d="M12 7v5l4 2"/>','alert':'<path d="M12 3 2 21h20z"/><path d="M12 9v5m0 3v1"/>','check':'<circle cx="12" cy="12" r="9"/><path d="m7 12 3 3 7-7"/>','barn':'<path d="m2 10 10-7 10 7M4 9v12h16V9M9 21v-8h6v8M8 10h8"/>','list':'<rect x="5" y="3" width="14" height="18" rx="2"/><path d="M8 8h8M8 12h8M8 16h5"/>'}
    def icon_svg(name):return '<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.8" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true">'+ICONS[name]+'</svg>'
    def kpi(label,val,note,icon='folder',color='#094780',tint='#e8f1fa'):
        st.markdown(f'<div class="kpi" style="--accent:{color};--tint:{tint}"><div class="kpi-icon">{icon_svg(icon)}</div><div><div class="k-label">{esc(label)}</div><div class="k-num">{esc(val)}</div><div class="k-note">{esc(note)}</div></div></div>',unsafe_allow_html=True)
    def navigate(page):
        st.session_state.rt_nav=page;st.rerun()
    def empty(title,body):st.markdown(f'<div class="empty"><b>{esc(title)}</b><p>{esc(body)}</p></div>',unsafe_allow_html=True)
    def timeline(p=None):
        done=len(p['done']) if p else 0
        short_names=('Cierre de lotes','Habilitar lotes','Participantes','Asistencia','Herramienta de cálculo','Validación de Producción','Conformidad','Aprobación','Gestión del pago')
        phase_names=('1. Preparar el bono','2. Completar y validar','3. Aprobar y pagar')
        chunks=[]
        for i,(day,name,role,_) in enumerate(STEPS):
            if p is None:style,node,mark='','◦','Programado'
            elif i<done:style,node,mark='done','✓','Realizado'
            elif p['status']!='En gestión':style,node,mark='','—','Cerrado'
            elif i>done:style,node,mark='','•','Pendiente de las anteriores'
            elif p['observation']:style,node,mark='observe','!','Observado'
            elif date_today()>due(p['period'],i):style,node,mark='late','!','Vencido'
            else:style,node,mark='active','◌','Por realizar'
            chunks.append(f'<div class="tile {style}"><div class="node">{node}</div><div class="tile-main"><b>{esc(short_names[i])}</b><small>{esc(ROLES[role])}</small><div class="state">{mark}</div></div><div class="day">Día {day}</div></div>')
        pct=round((done/9)*100) if p else 0
        groups=''.join([f'<div class="phase"><div class="phase-head">{phase_names[i]}</div>'+''.join(chunks[i*3:i*3+3])+'</div>' for i in range(3)])
        subtitle=esc('Calendario mensual · días 13 al 21' if p is None else f"{p['farm']} · {labels(p)}")
        st.markdown('<div class="timeline-card"><div class="timeline-head"><div class="timeline-top"><div><div class="timeline-title">Seguimiento del bono</div><div class="timeline-sub">'+subtitle+'</div></div><div class="timeline-pct">'+(str(pct)+'%' if p else '9 etapas')+'</div></div><div class="timeline-progress"><span style="width:'+str(pct)+'%"></span></div></div><div class="flow">'+groups+'</div></div>',unsafe_allow_html=True)
    def legend148():
        st.markdown('<div class="legend148" aria-label="Leyenda de estados"><span><i class="done"></i> Listo</span><span><i class="running"></i> En proceso</span><span><i class="waiting"></i> No realizado</span><span><i class="closed"></i> Cerrado sin ejecutar</span></div>',unsafe_allow_html=True)

    def journey145(p,embedded=False):
        done=len(p['done']);chunks=[]
        names=('Cierre','Habilitar lotes','Participantes','Asistencia','Cálculo','Validar bono','Conformidad','Aprobar','Registrar pago')
        for i,name in enumerate(names):
            original,label=activity_status145(p,i)
            css='done' if original=='done' else 'closed' if original=='closed' else 'waiting' if original=='locked' else 'running'
            state_label={'done':'Listo','running':'En proceso','waiting':'No realizado','closed':'Cerrado sin ejecutar'}[css]
            if i==done and p.get('pending_close'):state_label='Pendiente de cierre'
            day=due(p['period'],i).strftime('%d/%m')
            number='✓' if css=='done' else str(i+1)
            aria=f'{i+1}. {name}, {state_label}, {label}. Responsable: {ROLES[STEPS[i][2]]}. Fecha prevista: {day}'
            marker=' aria-current="step"' if css=='running' else ''
            chunks.append(f'<div class="route146-step {css}" role="listitem" aria-label="{esc(aria)}" title="{esc(aria)}"{marker}><small>{day}</small><span>{number}</span><strong>{esc(name)}</strong><em>{state_label}</em></div>')
        head='' if embedded else f'<div class="route146-head"><span>Ruta del bono</span><b>{done} de 9 actividades realizadas</b></div>'
        markup=f'{head}<div class="timeline148-scroll" tabindex="0" role="region" aria-label="Cronología de las nueve actividades"><div class="route146-grid" role="list">{"".join(chunks)}</div></div><div class="timeline148-hint">Desliza para recorrer las actividades →</div>'
        st.markdown(f'<div class="route146 timeline148 {"embedded" if embedded else ""}">{markup}</div>',unsafe_allow_html=True)

    def current145(p):
        i=len(p['done']);_,name,role,hint=STEPS[i]
        css,label=activity_status145(p,i)
        st.markdown(f'<div class="step146-head"><div><h2>{esc(name)}</h2><p>{esc(ROLES[role])} · Hasta el {due(p["period"],i):%d/%m/%Y}</p></div><span class="step146-label {css}">{esc(label)}</span></div>',unsafe_allow_html=True)
        if p['observation']:st.warning('Observación: '+p['observation']['evidence'])

    def lot_summary146(p):
        groups={}
        for k in p['lots']:
            row=lots[k];groups.setdefault(row['genetic'],[]).append(row['code'])
        items=[]
        for gen,codes in groups.items():
            shown=', '.join(codes[:12])+(' +'+str(len(codes)-12) if len(codes)>12 else '')
            items.append(f'<span><b>{esc(gen)}:</b> {esc(shown)}</span>')
        st.markdown(f'<div class="lots146"><b>{len(p["lots"])} lotes</b>{"".join(items)}</div>',unsafe_allow_html=True)

    def choose_view147(key,options,default=None,style='normal'):
        """Native buttons, outside cards, no radio/input overlay or custom JS."""
        if st.session_state.get(key) not in options:
            st.session_state[key]=default if default in options else options[0]
        current=st.session_state[key]
        with st.container(key='br147_nav_'+style):
            cols=st.columns(len(options),gap='small')
            for j,(col,option) in enumerate(zip(cols,options)):
                col.button(option,key=key+'_btn_'+str(j),type='primary' if current==option else 'secondary',
                           use_container_width=True,on_click=lambda v=option:st.session_state.update({key:v}))
        return current

    def can_manage_payroll148():
        return personal_enabled() and u['role'] in PERSONAL_ROLES and u['farm']=='Todas'

    def payroll_pending148(p):
        return p['status']=='En gestión' and len(p['done']) in (1,2,3) and not state.get('payrolls',{})

    def actionable148(p):
        return p['status']=='En gestión' and (can_act(u,p['farm'],STEPS[len(p['done'])][2]) or (can_manage_payroll148() and payroll_pending148(p)))

    def cards(ps):
        for p in ps:
            current=status(p);done=len(p['done'])
            tone='bad' if current=='Vencido' else 'warn' if current=='Observado' else 'good' if current=='Pagado registrado' else 'neutral'
            codes=[lots[k]['code'] for k in p['lots']]
            short=', '.join(codes[:6])+(' +'+str(len(codes)-6) if len(codes)>6 else '')
            with st.container(key='br147_task_'+p['id']):
                st.markdown(f'<div class="task147"><div class="task147-head"><div><strong>{esc(p["farm"])} · {esc(p["type"])}</strong><small>{esc(mail_period146(p["period"]))} · {len(codes)} lote(s): {esc(short)}</small></div><div class="card148-status"><span class="state147 {tone}">{esc(current)}</span><small>{done}/9 realizadas</small></div></div></div>',unsafe_allow_html=True)
                journey145(p,embedded=True)
                if p['status']=='En gestión':
                    deadline=due(p['period'],done).strftime('%d/%m/%Y')
                    responsible=ROLES[STEPS[done][2]]
                    st.markdown(f'<div class="next148"><div><small>Actividad actual</small><b>{esc(nextstep(p))}</b><small>{esc(responsible)} · Hasta el {deadline}</small></div></div>',unsafe_allow_html=True)
                    if can_manage_payroll148() and payroll_pending148(p):
                        st.caption('Planilla de referencia pendiente · Gestión Humana puede cargarla desde el expediente.')
                else:
                    st.caption('Pago registrado' if p['status']=='Pagado registrado' else 'Este expediente ya no está en ejecución.')
                if st.button('Abrir expediente →',key='open_'+p['id'],type='primary' if actionable148(p) else 'secondary',use_container_width=True):go(p)

    def farm_cards147(ps):
        blocks=[]
        for f in farms:
            local=[p for p in ps if p['farm']==f]
            progress=sum(len(p['done']) for p in local)/(9*len(local)) if local else 0
            count=len(local)
            note=f'{count} expediente'+('s' if count!=1 else '') if count else 'Sin expedientes'
            number=f'{progress:.0%}' if count else '—'
            blocks.append(f'<article class="farm147"><div class="farm147-top"><div><strong>{esc(f)}</strong><small>{esc(note)}</small></div><b>{number}</b></div><div class="progress147 {"no-data" if not count else ""}" role="progressbar" aria-label="{esc(f)}" aria-valuenow="{round(progress*100)}" aria-valuemin="0" aria-valuemax="100"><span style="width:{progress*100:.2f}%"></span></div></article>')
        st.markdown('<div class="farm147-grid">'+''.join(blocks)+'</div>',unsafe_allow_html=True)

    def lot_input15(farm,key,optional=False):
        mime='application/vnd.openxmlformats-officedocument.spreadsheetml.sheet'
        method=st.radio('Cómo ingresar los lotes', ['Escribir o pegar códigos','Importar Excel'],horizontal=True,key=key+'_method')
        try:
            if method=='Importar Excel':
                st.download_button('Descargar formato de lotes',lots_template15(farm),file_name=f'01_Lotes_{farm.replace(" ","_")}.xlsx',mime=mime,key=key+'_download',use_container_width=True)
                upload=st.file_uploader('Subir formato completado',type=['xlsx'],key=key+'_file_'+farm)
                if not upload:return [] if optional else None
                rows=parse_lots15(upload.getvalue(),farm)
            else:
                raw=st.text_area('Códigos de lote',placeholder='228, 229, 230, 231, 232, 233',height=90,key=key+'_codes_'+farm,help='Separa con coma, punto y coma o una línea por lote. No necesitas escribirlos uno por uno.')
                gen=st.selectbox('Genética para estos lotes',GEN15,key=key+'_gen_'+farm)
                if not raw.strip():return [] if optional else None
                rows=parse_text_lots15(raw,gen)
            _,new,reused=resolve_lots15(state,farm,rows)
            st.caption(f'{len(new)} nuevos · {len(reused)} existentes (se reutilizan, no se duplican).')
            if st.checkbox('Ver lista de lotes',key=key+'_preview'):
                st.dataframe([{'Lote':r['code'],'Genética':r['genetic'],'Estado':'Ya registrado' if r['code'] in reused else 'Nuevo'} for r in rows],hide_index=True,use_container_width=True)
            return rows
        except RuleError as ex:st.error(str(ex));return None

    def create_process_ui(expanded=False):
        if not can_create:return
        with st.container(key='create146'):
            st.subheader('Configurar nuevo bono');st.caption('Selecciona la granja, el periodo y los lotes. Puedes incorporar nuevos lotes sin salir de esta pantalla.')
            guide_farm=st.session_state.get('new_pr_farm') or farms[0];guide_typ=st.session_state.get('new_type15') or TYPES[0]
            guide_suffix=guide_farm+'_'+guide_typ
            guide_eligible=any(v['farm']==guide_farm and not any(k in pr['lots'] and pr['type']==guide_typ and pr['status']!='Cancelado' for pr in processes.values()) for k,v in lots.items())
            guide_add=st.session_state.get('new_add15_'+guide_suffix,not guide_eligible)
            guide_method=st.session_state.get('new15_'+guide_suffix+'_method','Escribir o pegar códigos') if guide_add else 'Sin lotes nuevos'
            tour150('create:'+guide_suffix,'Crear nuevo bono',create_guide150(guide_method))
            farm=st.selectbox('Granja del expediente',farms,key='new_pr_farm')
            a,b=st.columns(2);year=a.number_input('Año',min_value=2000,max_value=2099,value=date_today().year,step=1,key='new_year15');month=b.selectbox('Mes',list(range(1,13)),index=date_today().month-1,format_func=lambda m:f'{m:02}',key='new_month15')
            typ=st.selectbox('Tipo de bono',TYPES,key='new_type15');eligible={k:v for k,v in lots.items() if v['farm']==farm and not any(k in pr['lots'] and pr['type']==typ and pr['status']!='Cancelado' for pr in processes.values())}
            lot_key='new_lots15_'+farm+'_'+typ
            if eligible:
                st.button('Seleccionar todos los lotes disponibles',key='all_lots147_'+farm+'_'+typ,
                          on_click=lambda k=lot_key,ids=list(eligible):st.session_state.update({k:ids}),use_container_width=True)
            ls=st.multiselect('Lotes ya registrados',list(eligible),format_func=lambda k:eligible[k]['code']+' · '+eligible[k]['genetic'],key=lot_key)
            add=st.checkbox('Agregar otros lotes por texto o Excel',value=not bool(eligible),key='new_add15_'+farm+'_'+typ)
            rows=lot_input15(farm,'new15_'+farm+'_'+typ,True) if add else []
            note=st.text_input('Comentario (opcional)',max_chars=500,key='new_note15')
            try:
                if rows is not None:
                    ids,new,_=resolve_lots15(state,farm,rows,ls);blocked=[lots[k]['code'] for k in ids if k not in eligible]
                    if blocked:raise RuleError('Estos lotes ya tienen expediente de este tipo: '+', '.join(blocked))
                    count=len(ids)+len(new);st.caption(f'{count} lote(s) en el nuevo expediente.')
                    if st.button('Crear y continuar al cierre de lotes',type='primary',use_container_width=True,disabled=not count,key='create15'):
                        perform(lambda:svc.batch_lots15(farm,rows,ls,{'period':f'{year:04}-{month:02}','type':typ,'note':note}),'Expediente creado. Continúa con la primera actividad.',open_process=True)
            except RuleError as ex:st.error(str(ex))

    def lot_stage_ui15(p,i):
        key=p['id']+'_'+str(p['revision'])
        method=st.radio('Sustento de la actividad',['Una constancia para todos','Excel por lote'],horizontal=True,key='stage15_mode_'+key,help='Elige una sola constancia común o un archivo con referencias individuales.')
        label='Confirmar '+('cierre de lotes' if i==0 else 'envío de lotes')+' y continuar'
        if method=='Excel por lote':
            st.download_button('Descargar formato precargado',stage_template15(p,state,i),file_name=friendly_filename(p,'Cierre_lotes' if i==0 else 'Envio_lotes'),mime='application/vnd.openxmlformats-officedocument.spreadsheetml.sheet',key='stage15_down_'+key,use_container_width=True)
            up=st.file_uploader('Subir formato completado',type=['xlsx'],key='stage15_up_'+key)
            refs=None
            if up:
                try:
                    refs=parse_stage15(up.getvalue(),p,state,i);st.success(f'{len(refs)} lotes validados.')
                except RuleError as ex:st.error(str(ex))
            if st.button(label,type='primary',use_container_width=True,disabled=refs is None,key='stage15_save_'+key):
                perform(lambda:svc.submit_lot_stage15(p['id'],p['revision'],i,refs),'Actividad registrada.')
        else:
            with st.form('stage146_form_'+key,border=False):
                why=st.text_area('Referencia o constancia para todos los lotes',max_chars=250,height=75,key='stage15_ref_'+key,placeholder='Ej. acta de cierre o fecha / correo de confirmación' if i==0 else 'Ej. correo o documento que habilita los lotes para el bono')
                if st.form_submit_button(label,type='primary',use_container_width=True):
                    if not why.strip():st.warning('Ingresa la referencia o constancia antes de continuar.')
                    else:perform(lambda:svc.submit_lot_stage15(p['id'],p['revision'],i,{k:why for k in p['lots']}),'Actividad registrada.')

    def personal_enabled():
        return DEMO or st.secrets.get('REPROTRACK_PERSONAL_DATA_ENABLED',False) is True

    def personal_table(rows):
        return [{'DNI':r['dni'],'Nombre':r['name'],'Cargo planilla':r['role'],'Área':r['area'],'Sección':r['section'],'Sede':r['site'],'Ingreso':r['start'],'Cese':r['end'],'Faltas planilla':r['absences']} for r in rows]

    def payroll_import145():
        if not can_manage_payroll148():return
        payrolls=state.get('payrolls',{})
        with st.container(key='br147_payroll'):
            st.subheader('Actualizar planilla de referencia');st.caption('Pestaña BD. Se importan exclusivamente personas vinculadas a Reproductoras por área o sección. No se guardan las demás columnas ni el Excel original.')
            upload=st.file_uploader('Planilla de Gestión Humana (.xlsx)',type=['xlsx'],key='master_upload')
            if upload:
                try:
                    ref=st.date_input('Mes de referencia si el archivo no indica corte',value=date_today().replace(day=1),key='master_reference');parsed=parse_payroll(upload.getvalue(),ref.strftime('%Y-%m'));a,b,c=st.columns(3);a.metric('Filas leídas',parsed['total']);b.metric('Candidatos',len(parsed['rows']));c.metric('Observaciones',len(parsed['issues']));st.caption('Periodo detectado: '+(parsed['period'] or 'No válido'))
                    if parsed['undated']:st.info('Hay filas sin corte válido. Se usará el mes de referencia indicado para identificar personal; sus faltas no se asumirán como asistencia histórica.')
                    if parsed['issues']:st.error('\n'.join(parsed['issues'][:30]))
                    else:
                        st.dataframe(personal_table(parsed['rows']),hide_index=True,use_container_width=True)
                        vs=payrolls.get(parsed['period'],[]);duplicate=any(v['digest']==parsed['digest'] or v['content']==payroll_digest(parsed['rows']) for v in vs)
                        if duplicate:st.info('Esta planilla ya está registrada; no se volverá a guardar.')
                        else:
                            identity=st.checkbox('Confirmo que CODIGO TRABAJADOR corresponde al DNI oficial y que esta es la planilla autorizada.',key='id_confirm_'+parsed['digest'][:12]);replace=st.checkbox('Guardar como nueva versión del periodo (conserva el histórico y no altera expedientes anteriores).',key='replace_'+parsed['digest'][:12]) if vs else False
                            if st.button('Guardar planilla en la memoria',type='primary',disabled=not identity or (bool(vs) and not replace),key='guide41_save_master'):perform(lambda:svc.import_payroll(parsed,len(vs),replace),'Planilla importada. Disponible para participantes y asistencia.')
                except RuleError as ex:st.error(str(ex))
    def payroll_history148():
        if not can_manage_payroll148():return
        payrolls=state.get('payrolls',{});periods=sorted(payrolls,reverse=True)
        with st.container(key='guide41_payroll_history'), st.expander('Historial de planillas de Gestión Humana'):
            st.caption('Consulta de las versiones guardadas. La carga se realiza dentro del expediente al preparar participantes o asistencia.')
            if not periods:
                st.info('Todavía no hay planillas registradas.');return
            period=st.selectbox('Periodo de planilla',periods,key='master_period');vs=payrolls[period]
            v=st.selectbox('Versión',[x['revision'] for x in reversed(vs)],key='master_version_'+period)
            source=vs[v-1];st.caption('Importado por '+source['actor']+' · '+source['at'])
            query=norm(st.text_input('Buscar DNI, nombre o cargo',key='master_query'))
            rows=[r for r in source['rows'] if not query or query in norm(' '.join([r['dni'],r['name'],r['role']]))]
            st.dataframe(personal_table(rows),hide_index=True,use_container_width=True)
            if st.checkbox('Consultar equivalencias de cargo',key='history_roles148'):
                st.caption('Sugerencias no económicas. El supervisor confirma el cargo de bono por asignación.')
                st.dataframe([{'Cargo planilla':r,'Sugerencia':ROLE_SUGGEST.get(norm(r),'Por homologar')} for r in sorted({r['role'] for r in source['rows']})],hide_index=True,use_container_width=True)

    def payroll_context148(p,i):
        # The monthly master remains a separate, permission-protected append.
        # This panel never completes the production step or changes its owner.
        if i not in (1,2) or not personal_enabled() or not can_manage_payroll148():return
        payrolls=state.get('payrolls',{})
        latest=max(payrolls,key=lambda k:payrolls[k][-1]['at']) if payrolls else None
        current=payrolls.get(latest,[])
        if i==3:
            caption='Carga los meses faltantes del intervalo de evaluación; la asistencia se confirma por separado.'
            expanded=not bool(current)
        else:
            caption='Carga el archivo habitual para que Producción pueda registrar participantes. No reemplaza ni confirma su actividad.'
            expanded=not bool(current)
        with st.container(key='guide41_payroll_context'), st.expander('Planilla de Gestión Humana · '+('Disponible' if current else 'Pendiente'),expanded=expanded):
            if current:
                v=current[-1]
                st.success(f'Planilla {latest} registrada · versión {v["revision"]} · {len(v["rows"])} personas.')
            else:st.info('Todavía no hay una planilla de referencia. Puedes importar la última disponible aquí.')
            st.caption(caption)
            payroll_import145()

    def rectify_ui19(p):
        st.subheader('Rectificación puntual del bono')
        st.caption('Corrige un trabajador sin volver a cargar la planilla, la asistencia ni los indicadores productivos. Solo se modifican los datos seleccionados.')
        try:
            rectify_guard19(state,p)
            master=rectify_master19(state,p)
        except RuleError as ex:st.warning(str(ex));return
        tag=p['id']+'_'+str(p['revision'])
        people={r['dni']:r for r in master['rows']}
        existing={r['dni'] for r in p['participants']['rows']}
        mode=st.radio('Trabajador', ['Modificar / retirar participante','Agregar trabajador'],horizontal=True,key='rect_mode_'+tag)
        codes=sorted(existing if mode.startswith('Modificar') else set(people)-existing,key=lambda k:(people.get(k,{}).get('name',''),k))
        if not codes:st.info('No hay trabajadores disponibles en esta selección.');return
        code=st.selectbox('Buscar por DNI o nombre',codes,format_func=lambda k:k+' · '+people.get(k,{}).get('name',''),key='rect_dni_'+tag+mode)
        if code not in people:st.warning('El DNI no figura en la planilla original.');return
        key=tag+'_'+code
        old=[r for r in p['participants']['rows'] if r['dni']==code]
        roles=[r for r in BONUS_ROLES if all(r in BONUS_FACTORS[factor_table(p['type'])][g] for g in ('ROSS','COBB'))]
        available=[k for k in p['lots'] if k not in {r['lot'] for r in old}]
        added=st.multiselect('Agregar participación en lotes',available,format_func=lambda k:lots[k]['code'],key='rect_lots_'+key)
        defaults=old+[{'lot':k,'galpon':'','role':ROLE_SUGGEST.get(norm(people[code]['role']),'') ,'pct':0.0} for k in added]
        if not defaults:st.info('Selecciona los lotes en los que participa el trabajador.');return
        retire=st.checkbox('Retirar completamente al trabajador del bono',key='rect_remove_'+key,disabled=not old)
        bulk=st.checkbox('Asignar un mismo cargo a todos sus lotes',key='rect_bulk_'+key,disabled=retire)
        selected_role=st.selectbox('Cargo corregido',roles,index=None,placeholder='Selecciona el cargo',key='rect_role_'+key) if bulk and not retire else None
        assignments=[]
        if not retire:
            for j,r in enumerate(defaults):
                rid=key+'_'+r['lot']+'_'+r.get('galpon','')
                a,b,c,d=st.columns([1.2,2,1.2,0.85],vertical_alignment='bottom')
                with a:st.write('**Lote '+lots[r['lot']]['code']+'**');st.caption(r.get('galpon') or 'Por lote')
                with b:role=st.selectbox('Cargo bono',roles,index=roles.index(r['role']) if r['role'] in roles else None,key='rect_r_'+rid,disabled=bulk)
                with c:pct=st.number_input('Participación %',min_value=0.0,max_value=100.0,value=float(r['pct']),step=1.0,format='%.4f',key='rect_p_'+rid)
                with d:remove=st.checkbox('Retirar lote',key='rect_del_'+rid)
                if not remove:assignments.append({'lot':r['lot'],'galpon':r.get('galpon',''),'role':selected_role if bulk else role,'pct':pct})
        absences={}
        if p.get('attendance') and assignments:
            st.markdown('**Faltas confirmadas por lote**')
            oldatt={r['lot']:r['faltas'] for r in p['attendance']['rows'] if r['dni']==code}
            for k in p['lots']:
                if k in {r['lot'] for r in assignments}:
                    absences[k]=st.number_input('Faltas · Lote '+lots[k]['code'],min_value=0,max_value=744,value=oldatt.get(k),step=1,key='rect_f_'+key+'_'+k,placeholder='Indica las faltas')
        elif not p.get('attendance'):st.info('La asistencia todavía no está registrada. Se completará en su etapa correspondiente.')
        why=st.text_area('Motivo / sustento obligatorio',max_chars=500,key='rect_reason_'+key)
        if not why.strip():st.info('Indica el motivo para visualizar el recálculo y confirmar.');return
        try:
            _,a,step=rectify_plan19(state,p,code,assignments,absences,why,p['revision']+1)
        except RuleError as ex:st.warning(str(ex));return
        if a['net_after'] is not None:
            x,y,z=st.columns(3)
            x.metric('Bono anterior',f"S/ {a['worker_before']:,.2f}")
            y.metric('Bono corregido',f"S/ {a['worker_after']:,.2f}",delta=f"S/ {a['worker_after']-a['worker_before']:,.2f}",delta_color='off')
            z.metric('Total nuevo del expediente',f"S/ {a['net_after']:,.2f}",delta=f"S/ {a['net_after']-a['net_before']:,.2f}",delta_color='off')
            st.warning('Se conserva la información productiva y las etapas previas. Se requiere notificar y cerrar el cálculo corregido antes de validar nuevamente.')
        else:st.info('Se conserva el avance actual; el cálculo económico utilizará la información corregida.')
        if a['invalidated_approvals']:st.warning('Aprobaciones que perderán vigencia: '+', '.join(STEPS[int(k)][1] for k in sorted(a['invalidated_approvals'])))
        confirm=st.checkbox('Confirmo los cambios, el sustento y los importes mostrados.',key='rect_confirm_'+key+'_'+hashlib.sha256(json.dumps([assignments,absences,why],sort_keys=True).encode()).hexdigest()[:16])
        if st.button('Guardar rectificación',type='primary',disabled=not confirm,key='rect_save_'+key):
            perform(lambda:svc.rectify19(p['id'],p['revision'],code,assignments,absences,why),'Rectificación guardada. Se conserva el historial.')

    def rectify_history19(p):
        if not p.get('rectifications19'):return
        if not personal_enabled() or u['role'] not in ('admin','coordinador_cg','gh','asistente_cg','jefe_prod','gg'):return
        st.subheader('Rectificaciones del bono')
        for a in reversed(p['rectifications19']):
            with st.expander(f"Rev. {a['revision']} · {a['name']} · {a['at'][:10]}"):
                st.caption(a['actor']+' · '+ROLES.get(a['role'],a['role']))
                st.write(a['evidence'])
                if a['worker_before'] is not None:
                    st.write(f"Bono personal: S/ {a['worker_before']:,.2f} → S/ {a['worker_after']:,.2f} | Expediente: S/ {a['net_before']:,.2f} → S/ {a['net_after']:,.2f}")
                rows=[]
                for label in ('before','after'):
                    amap={r['lot']:r['faltas'] for r in a['attendance_'+label]}
                    rows.extend({'Versión':'Anterior' if label=='before' else 'Corregida','Lote':lots.get(r['lot'],{}).get('code',r['lot']),'Galpón':r.get('galpon',''),'Cargo':r['role'],'Participación %':r['pct'],'Faltas':amap.get(r['lot'])} for r in a['participants_'+label])
                st.dataframe(rows,hide_index=True,use_container_width=True)
                if a['invalidated_approvals']:
                    st.caption('Aprobaciones invalidadas (conservadas para auditoría)')
                    st.dataframe([{'Etapa':STEPS[int(k)][1],'Aprobó':v['actor'],'Fecha':v['at'],'Monto S/':v['net'],'Sustento':v['evidence']} for k,v in a['invalidated_approvals'].items()],hide_index=True,use_container_width=True)


    def personal_summary(p):
        if not personal_enabled():return
        if u['role'] not in ('admin','gh','supervisor','asistente_cg','coordinador_cg','jefe_prod','gg'):return
        if p.get('participants'):
            source=p['participants'];rows=source['rows'];st.subheader('Participantes confirmados');a,b,c=st.columns(3);a.metric('Personas',len({r['dni'] for r in rows}));b.metric('Asignaciones',len(rows));c.metric('Planilla fuente',source['period']);st.caption('Versión de planilla '+str(source['master_revision'])+' · datos congelados al confirmar.')
            with st.container(key='guide41_personal'), st.expander('Ver participantes y descargar Excel'):
                st.dataframe([{'DNI':r['dni'],'Nombre':r['name'],'Cargo planilla':r['payroll_role'],'Cargo bono':r['role'],'Lote':lots[r['lot']]['code'],'Participación %':r['pct']} for r in rows],hide_index=True,use_container_width=True)
                st.download_button('Descargar participantes confirmados',xlsx_template('Participantes',p,state,period=source['period'],filled=True),file_name=friendly_filename(p,'Participantes_confirmados'),mime='application/vnd.openxmlformats-officedocument.spreadsheetml.sheet',key='export_p_'+p['id'])
        if p.get('attendance'):
            source=p['attendance'];st.subheader('Asistencia confirmada');st.caption(f"Evaluación: {source['start']} a {source['end']} · {len(source['rows'])} registros DNI/lote")
            with st.container(key='guide41_asistencia'), st.expander('Ver asistencia y descargar Excel'):
                st.dataframe([{'DNI':r['dni'],'Lote':lots[r['lot']]['code'],'Faltas sugeridas':r['suggested'],'Faltas confirmadas':r['faltas'],'Sustento':r['note']} for r in source['rows']],hide_index=True,use_container_width=True)
                st.download_button('Descargar asistencia confirmada',xlsx_template('Asistencia',p,state,start=source['start'],end=source['end'],filled=True),file_name=friendly_filename(p,'Asistencia_confirmada'),mime='application/vnd.openxmlformats-officedocument.spreadsheetml.sheet',key='export_a_'+p['id'])

    def view_calc13(p,calc,tag):
        a,b,c=st.columns(3);a.metric('Lotes',len(calc['lots']));b.metric('Trabajadores',len(calc['totals']));c.metric('Propuesta total',f"S/ {calc['net']:,.2f}")
        st.caption('Importes calculados · precisión interna por lote; consolidado por DNI a centavos. No autoriza el pago.')
        st.dataframe([{'Lote':r['code'],'Genética':r['genetic'],'Base S/':r['base'],'Estado de pago':r['status'],'Validación':', '.join(r['diffs']) if r['diffs'] else 'Validado' if r.get('model') in (RT17,RT18,RT20) else 'Coincide'} for r in calc['lots']],hide_index=True,use_container_width=True)
        if calc['blocked']:st.error('Hay datos o estados observados. Corrige lo indicado por lote antes de registrar.')
        if any(r.get('model')==RT17 and r['calc'].get('conflict') for r in calc['lots']):st.warning('La fórmula HC de productividad de segunda etapa depende de la elegibilidad de primera etapa (fila 47). La sanidad depende de la segunda. Se conserva esa lógica; revisa ambas condiciones.')
        if p['type']==TYPES[0]:
            st.markdown('#### Matriz de evaluación de Levante')
            st.markdown(matrix_html18(calc['lots']),unsafe_allow_html=True)
        elif any(r.get('model')==RT20 for r in calc['lots']):
            st.markdown('#### Matriz de evaluación de Producción')
            st.markdown(matrix_html20(calc['lots'],p['type']),unsafe_allow_html=True)
        with st.expander('Desglose de indicadores y componentes del bono',expanded=p['type']!=TYPES[0]):
            fields=(31,32,33,34,35,37,42) if p['type']==TYPES[0] else (44,45,46) if p['type']==TYPES[1] else (44,45,46,47,48,49,53,54)
            st.dataframe([{'Lote':r['code'],**{fields144(p['type'])[k]:cents13(r['calc'][str(k)]) for k in fields}} for r in calc['lots']],hide_index=True,use_container_width=True)
        with st.expander('Distribución por DNI y lote',expanded=False):
            st.dataframe([{'DNI':r['dni'],'Nombre':r['name'],'Lote':r['code'],'Cargo':r['role'],'Participación %':r['pct'],'Factor cargo':r['factor'],'Faltas':r['faltas'],'Factor faltas':r['af'],'Neto S/':cents13(r['net'])} for r in calc['workers']],hide_index=True,use_container_width=True)
        with st.expander('Consolidado por trabajador'):
            st.dataframe([{'DNI':r['dni'],'Nombre':r['name'],'Bruto S/':r['gross'],'Neto S/':r['net']} for r in calc['totals']],hide_index=True,use_container_width=True)
        with st.expander('Ficha productiva · indicadores y cálculo'):
            for r in calc['lots']:
                st.markdown('**Lote '+esc(r['code'])+' · '+esc(r['genetic'])+'**')
                st.caption('Columna '+r['column']+' · datos de entrada y resultados del motor.')
                if r.get('source_cells'):
                    st.dataframe([{'Indicador':(LEV18_LABEL if p['type']==TYPES[0] else PROD20_LABEL).get(int(k),k),'Fuente':v,'Valor utilizado':r['values'].get(k)} for k,v in r['source_cells'].items()],hide_index=True,use_container_width=True)
                st.dataframe([{k:('' if v is None else str(v)) for k,v in f.items()} for f in field_rows144(p['type'],r,r['calc'])],hide_index=True,use_container_width=True)
                st.dataframe([{'Celda':k,'Parámetro':PARAM_FIELDS144.get(k,k),'Valor':v} for k,v in r.get('params',{}).items()],hide_index=True,use_container_width=True)
                st.caption('Origen de pago: '+str((r.get('payment') or {}).get('column','—'))+' · Total original: '+str((r.get('payment') or {}).get('total_excel','Sin dato histórico')))
                if r.get('pivot_cutoff'):st.caption('Última fecha registrada en la tabla dinámica (no equivale automáticamente a fecha fin de Levante): '+str(r['pivot_cutoff'])[:10])
        st.download_button('Descargar cálculo del bono (Excel)',export_calc13(p,calc),file_name=friendly_filename(p,'Revision_calculo'),mime='application/vnd.openxmlformats-officedocument.spreadsheetml.sheet',key='calc13_export_'+tag,use_container_width=True)
    def calculation_step18(p,key):
        import copy
        import pandas as pd
        st.markdown('### Herramienta de cálculo · Levante')
        st.caption('Importa el Excel HC habitual o completa la matriz. Se recuperan los lotes, participantes y faltas del expediente.')
        saved=p.get('levante_draft18')
        backup=(p.get('reopen_backup',{}).get('4',{}).get('data',{}).get('calc13') or {})
        prior=backup.get('records',[])
        base=copy.deepcopy(saved['records']) if saved else copy.deepcopy(prior) if prior and all(r.get('model')==RT18 for r in prior) else [default_record18(state,p,l) for l in p['lots']]
        for r in base:r.setdefault('source_cells',{})
        if saved:st.success('Borrador recuperado · '+str(saved['at'])[:16].replace('T',' '))
        # Download a familiar template with the current saved inputs. No extra external connections.
        st.download_button('Descargar plantilla Levante',template18(p,state,base),file_name=friendly_filename(p,'Herramienta_Levante'),mime='application/vnd.openxmlformats-officedocument.spreadsheetml.sheet',key='calc13_template_'+key,use_container_width=True)
        up=st.file_uploader('Importar HC Levante o plantilla completada',type=['xlsx'],key='calc13_input_'+key)
        source_tag='manual_'+str(p['revision'])
        if up:
            try:
                blob=up.getvalue();digest=hashlib.sha256(blob).hexdigest();cache='lev18_source_'+key
                old=st.session_state.get(cache)
                if not old or old['digest']!=digest or old['revision']!=p['revision']:
                    items,notes=source18(blob,p,state,up.name)
                    old={'digest':digest,'revision':p['revision'],'records':items,'notes':notes};st.session_state[cache]=old
                base=copy.deepcopy(old['records']);source_tag=digest[:12]
                for note in old['notes']:st.caption(note)
            except (RuleError,ValueError,KeyError,TypeError,zipfile.BadZipFile) as ex:
                st.error('No se pudo importar: '+str(ex));return
        # Edit by transposed row, keeping the original familiar lot columns.
        # Use text columns because each lot contains mixed numeric, date and categorical cells.
        rows=[]
        for i,group,label in LEV18_ROWS:
            if i not in LEV18_INPUT:continue
            row={'Indicador':group+' · '+label}
            for r in base:
                v=r['values'].get(str(i));row[r['values']['8']]=display_input18(i,v)
            rows.append(row)
        edkey='lev18_editor_'+key+'_'+str(p['revision'])+'_'+source_tag
        # Lote columns are editable; source/previous payment observations remain tracked and cannot be silently overwritten.
        incomplete=any(blank18(r['values'].get(str(i))) for r in base for i in LEV18_REQUIRED)
        with st.expander('Completar o editar indicadores de entrada',expanded=incomplete):
            st.caption('Uniformidad de 0 a 100; pesos en kg. Ingresa 0 si no hubo bonos recibidos. Fechas opcionales.')
            edited=st.data_editor(pd.DataFrame(rows),hide_index=True,use_container_width=True,num_rows='fixed',disabled=['Indicador'],column_config={'Indicador':st.column_config.TextColumn(width='large'),**{r['values']['8']:st.column_config.TextColumn(width='medium') for r in base}},key=edkey,height=min(690,38+35*len(rows)))
        records=copy.deepcopy(base);errors=[]
        for r in records:
            code=r['values']['8'];r.pop('calculated',None);r.pop('preview_calculated',None)
            for j,i in enumerate(LEV18_INPUT):
                # The row list is ordered by the original matrix rows.
                try:
                    old=normalize_input18(i,r['values'].get(str(i)));shown=edited.iloc[j][code]
                    v=old if shown==display_input18(i,r['values'].get(str(i))) else normalize_input18(i,shown)
                    if v!=old:r['source_cells'][str(i)]='Edición manual · '+(r['source_cells'].get(str(i),'sin fuente previa'))
                    r['values'][str(i)]=v
                except (RuleError,ValueError,TypeError) as ex:errors.append('Lote '+code+' · '+LEV18_LABEL[i]+': '+str(ex));r['values'][str(i)]=None
        st.markdown('#### Matriz de evaluación por lote')
        st.caption('Verde: criterio con importe. Rojo: criterio sin importe o condición no cumplida. Los campos pendientes no se convierten en cero.')
        st.markdown(matrix_html18(records),unsafe_allow_html=True)
        for msg in errors:st.warning(msg)
        # Keep intermediate and calculated information in the journal; no email or closure at this point.
        if st.button('Guardar borrador de Levante',key='lev18_draft_'+key,disabled=bool(errors),use_container_width=True):
            perform(lambda:svc.save_draft18(p['id'],p['revision'],records),'Borrador guardado. Puedes volver a esta etapa sin perder los indicadores.')
        with st.container(key='guide41_criteria'), st.expander('Criterios de pago de Levante'):
            st.caption('Base máxima S/ 1,000 por lote. Elegibilidad: edad de hembra ≥ 21 semanas, uniformidad mínima 81% en hembras y machos.')
            st.dataframe([{'Componente':'Uniformidad hembras','Máximo S/':300},{'Componente':'Aves entregadas ≥ 96%','Máximo S/':180},{'Componente':'Peso hembras','Máximo S/':120},{'Componente':'Uniformidad machos','Máximo S/':200},{'Componente':'Peso machos','Máximo S/':200}],hide_index=True,use_container_width=True)
            st.dataframe([{'Criterio':label,'Desde':f'{float(x):.8%}' if label in ('Peso hembras','Peso machos','Aves entregadas') else float(x),'Monto S/':y} for label,_,_,_,table in LEV18_TABLES for x,y in table],hide_index=True,use_container_width=True)
            st.caption('Tramos exactos de BUSCARV aproximado en la hoja de criterios. Aves entregadas: S/180 al alcanzar 96%; por debajo, S/0.')
            st.dataframe([{'Cargo':role,'ROSS':factor,'COBB':BONUS_FACTORS['Levante']['COBB'][role]} for role,factor in BONUS_FACTORS['Levante']['ROSS'].items()],hide_index=True,use_container_width=True)
            st.dataframe([{'Faltas':str(n) if n<6 else '6 o más','Factor':absence_factor(n)} for n in range(7)],hide_index=True,use_container_width=True)
        if errors:return
        issues=[]
        for r in records:
            try:levante18(r['values'],r['params'])
            except RuleError as ex:issues.append('Lote '+r['values']['8']+': '+str(ex))
        if issues:
            for msg in issues:st.warning(msg)
            return
        try:calc=calculate13(state,p,records)
        except (RuleError,ValueError,KeyError) as ex:st.error(str(ex));return
        st.markdown('#### Propuesta y distribución')
        # Matriz ya mostrada arriba; mostrar resultados económicos sin duplicar toda la tabla.
        a,b,c=st.columns(3);a.metric('Lotes',len(calc['lots']));b.metric('Trabajadores',len(calc['totals']));c.metric('Propuesta total',f"S/ {calc['net']:,.2f}")
        if calc['blocked']:
            for r in calc['lots']:
                if r['diffs']:st.error('Lote '+r['code']+': '+', '.join(r['diffs']))
        with st.container(key='guide41_calc_distribution'), st.expander('Pago Levante por trabajador y lote',expanded=True):
            by={(r['dni'],r['code']):r for r in calc['workers']}
            st.dataframe([{'DNI':t['dni'],'Nombre':t['name'],'Cargo bono':', '.join(sorted({r['role'] for r in calc['workers'] if r['dni']==t['dni']})),**{r['code']:cents13(by[(t['dni'],r['code'])]['net']) if (t['dni'],r['code']) in by else None for r in calc['lots']},'TOTAL S/':t['net']} for t in calc['totals']],hide_index=True,use_container_width=True)
        st.download_button('Descargar matriz de cálculo y pago Levante',export_calc13(p,calc),file_name=friendly_filename(p,'Calculo_Levante'),mime='application/vnd.openxmlformats-officedocument.spreadsheetml.sheet',key='calc13_export_'+key,use_container_width=True)
        if calc['blocked']:return
        checkkey=hashlib.sha256(json.dumps(records,sort_keys=True).encode()).hexdigest()[:12]
        ref=st.text_input('Sustento / referencia de revisión',max_chars=400,key='calc13_ref_'+key+checkkey)
        ok=st.checkbox('Confirmo el corte, pesos estándar, indicadores, criterios de Levante y pagos anteriores. No existe duplicidad.',key='calc13_ok_'+key+checkkey)
        if st.button('Registrar cálculo de Levante',type='primary',use_container_width=True,disabled=not ok or not ref.strip(),key='calc13_save_'+key):
            perform(lambda:svc.submit_calc13(p['id'],p['revision'],records,ref),'Cálculo guardado. Envía el correo y cierra la etapa.')


    def calculation_step13(p,key):
        if p['type']==TYPES[0]:return calculation_step18(p,key)
        import pandas as pd
        typ=p['type'];stage=1 if typ==TYPES[1] else 2
        st.markdown('### Herramienta de cálculo · '+('Primera etapa' if stage==1 else 'Segunda etapa'))
        st.caption('Importa el HC habitual o completa la matriz. Los participantes, cargos y faltas se recuperan del expediente actual.')
        st.info('Perfil operativo HC: STD 41/55 semanas, edad evaluada máxima 60 en segunda etapa. Productividad y sanidad se evalúan para cada etapa. El segundo bono descuenta la base de primera etapa previamente pagada.')
        saved=p.get('prod_draft20')
        backup=(p.get('reopen_backup',{}).get('4',{}).get('data',{}).get('calc13') or {})
        prior=backup.get('records',[])
        base=copy.deepcopy(saved['records']) if saved else copy.deepcopy(prior) if prior and all(r.get('model')==RT20 for r in prior) else [default_prod20(state,p,l) for l in p['lots']]
        if saved:st.success('Borrador recuperado · '+saved['at'][:16].replace('T',' '))
        if stage==2:
            for r in base:
                vals,link=inherited_prod20(state,p,r['lot'])
                if link:
                    st.caption('Lote '+r['values']['15']+' · Primera etapa '+link['id']+' · '+link['status']+' · '+link['period'])
                    if r.get('prior20')!=link:
                        r['prior20']=link
                        for k,v in vals.items():r['values'][k]=v;r.setdefault('source_cells',{})[k]='Expediente primera etapa '+link['id']
                else:st.caption('Lote '+r['values']['15']+' · Sin expediente anterior de primera etapa; importa el HC o completa los datos históricos y sustenta la base pagada.')
        up=st.file_uploader('Importar HC Producción o plantilla completada',type=['xlsx'],key='calc13_input_'+key)
        source_tag='manual'
        if up:
            try:
                blob=up.getvalue();digest=hashlib.sha256(blob).hexdigest();cache='prod20_source_'+key
                old=st.session_state.get(cache)
                if not old or old['digest']!=digest:
                    items,notes=source_prod20(blob,p,state,up.name);old={'digest':digest,'records':items,'notes':notes};st.session_state[cache]=old
                base=copy.deepcopy(old['records']);source_tag=digest[:12]
                for note in old['notes']:st.warning(note)
            except (RuleError,ValueError,KeyError,TypeError,zipfile.BadZipFile) as ex:
                st.error('No se pudo importar: '+str(ex));return
        current_status='56' if stage==1 else '58'
        if any(blank18(r['values'].get(current_status)) for r in base):
            if st.checkbox('Confirmo que los lotes sin estado registrado están pendientes de pago',key='pending20_'+key+'_'+source_tag):
                for r in base:
                    if blank18(r['values'].get(current_status)):
                        r['values'][current_status]='PENDIENTE'
                        r.setdefault('source_cells',{})[current_status]='Confirmación explícita del responsable'
                source_tag+='confirmed'
        inputs=prod20_inputs(typ)
        rows=[]
        for i in inputs:
            rows.append({'Indicador':PROD20_LABEL[i],**{r['values']['15']:prod20_display(i,r['values'].get(str(i))) for r in base}})
        mandatory=(20,21,24,26,27,31,56)+((33,35,36,40,51,58) if stage==2 else ())
        incomplete=any(blank18(r['values'].get(str(i))) for r in base for i in mandatory)
        with st.expander('Completar o editar indicadores de entrada',expanded=incomplete):
            st.caption('Huevos bomba: escribe 0.20 para 0.20%. Población debe ser positiva; cero es válido para huevos y base anterior. Fechas y edad de cierre son opcionales. No se puede cambiar la primera etapa ya cerrada.')
            edited=st.data_editor(pd.DataFrame(rows),hide_index=True,use_container_width=True,num_rows='fixed',disabled=['Indicador'],column_config={'Indicador':st.column_config.TextColumn(width='large'),**{r['values']['15']:st.column_config.TextColumn(width='medium') for r in base}},key='prod20_editor_'+key+'_'+source_tag,height=min(680,38+35*len(rows)))
        records=copy.deepcopy(base);errors=[]
        for r in records:
            code=r['values']['15'];r.pop('calculated',None);r.pop('preview_calculated',None)
            for j,i in enumerate(inputs):
                k=str(i)
                try:
                    original=r['values'].get(k);shown=edited.iloc[j][code]
                    v=original if shown==prod20_display(i,original) else prod20_normalize(i,shown)
                    if v!=original:r.setdefault('source_cells',{})[k]='Edición manual · '+r.get('source_cells',{}).get(k,'sin fuente previa')
                    r['values'][k]=v
                except (RuleError,ValueError,TypeError) as ex:errors.append('Lote '+code+' · '+PROD20_LABEL[i]+': '+str(ex))
        st.markdown('#### Matriz de evaluación por lote')
        st.markdown(matrix_html20(records,typ),unsafe_allow_html=True)
        for err in errors:st.warning(err)
        st.download_button('Descargar plantilla Producción precargada',template_prod20(p,state,records),file_name=friendly_filename(p,'Herramienta_Produccion_'+('Primera' if stage==1 else 'Segunda')),mime='application/vnd.openxmlformats-officedocument.spreadsheetml.sheet',key='calc13_template_'+key,use_container_width=True,disabled=bool(errors))
        if st.button('Guardar borrador de Producción',key='prod20_draft_'+key,disabled=bool(errors),use_container_width=True):
            perform(lambda:svc.save_draft20(p['id'],p['revision'],records),'Borrador guardado. Puedes volver y editar sin perder datos.')
        with st.container(key='guide41_criteria'), st.expander('Criterios de pago de Producción'):
            q=params17(typ)
            st.dataframe([{'Etapa':'Primera','Semana STD':q['J5'],'STD COBB':q['K5'],'STD ROSS':q['L5'],'Máx. productividad S/':q['M5'],'Mín. cumplimiento':f"{q['N5']:.0%}"},{'Etapa':'Segunda','Semana STD':q['J6'],'STD COBB':q['K6'],'STD ROSS':q['L6'],'Máx. productividad S/':q['M6'],'Mín. cumplimiento':f"{q['N6']:.0%}"}],hide_index=True,use_container_width=True)
            st.dataframe([{'Huevos bomba desde (%)':float(a),'Sanidad S/':b} for a,b in HEALTH13],hide_index=True,use_container_width=True)
            st.dataframe([{'Cargo':role,'ROSS':factor,'COBB':BONUS_FACTORS['Producción']['COBB'][role]} for role,factor in BONUS_FACTORS['Producción']['ROSS'].items()],hide_index=True,use_container_width=True)
            st.dataframe([{'Faltas':str(n) if n<6 else '6 o más','Factor':absence_factor(n)} for n in range(7)],hide_index=True,use_container_width=True)
        if errors:return
        issues=[]
        for r in records:
            try:prod20(r['values'],r['params'],stage)
            except RuleError as ex:issues.append('Lote '+r['values']['15']+': '+str(ex))
        if issues:
            for msg in issues:st.warning(msg)
            return
        try:calc=calculate13(state,p,records)
        except (RuleError,ValueError,KeyError,TypeError) as ex:st.error(str(ex));return
        st.markdown('#### Propuesta y distribución')
        a,b,c=st.columns(3);a.metric('Lotes',len(calc['lots']));b.metric('Trabajadores',len(calc['totals']));c.metric('Propuesta total',f"S/ {calc['net']:,.2f}")
        if calc['blocked']:
            for r in calc['lots']:
                if r['diffs']:st.error('Lote '+r['code']+': '+', '.join(r['diffs']))
        with st.container(key='guide41_calc_distribution'), st.expander('Pago por trabajador y lote',expanded=True):
            by={(r['dni'],r['code']):r for r in calc['workers']}
            st.dataframe([{'DNI':t['dni'],'Nombre':t['name'],'Cargo bono':', '.join(sorted({r['role'] for r in calc['workers'] if r['dni']==t['dni']})),**{r['code']:cents13(by[(t['dni'],r['code'])]['net']) if (t['dni'],r['code']) in by else None for r in calc['lots']},'TOTAL S/':t['net']} for t in calc['totals']],hide_index=True,use_container_width=True)
        st.download_button('Descargar cálculo y pago de Producción',export_calc13(p,calc),file_name=friendly_filename(p,'Calculo_Produccion_'+('Primera' if stage==1 else 'Segunda')),mime='application/vnd.openxmlformats-officedocument.spreadsheetml.sheet',key='calc13_export_'+key,use_container_width=True)
        try:check_prior20(state,p,records)
        except RuleError as ex:st.error(str(ex));return
        if calc['blocked']:return
        checkkey=hashlib.sha256(json.dumps(records,sort_keys=True).encode()).hexdigest()[:12]
        ref=st.text_input('Sustento / referencia de revisión',max_chars=400,key='calc13_ref_'+key+checkkey)
        ok=st.checkbox('Confirmo el corte, los indicadores, criterios operativos y estado de pago. Verifiqué la base anterior y que no existe duplicidad de pago.',key='calc13_ok_'+key+checkkey)
        if st.button('Registrar cálculo de Producción',type='primary',use_container_width=True,disabled=not ok or not ref.strip(),key='calc13_save_'+key):
            perform(lambda:svc.submit_calc13(p['id'],p['revision'],records,ref),'Cálculo guardado. Envía el correo y cierra la etapa.')


    def calculation_summary(p):
        if not personal_enabled() or u['role'] not in ('admin','gh','asistente_cg','coordinador_cg','jefe_prod','gg'):return
        if p.get('calc13'):
            st.caption('Referencia de revisión: '+p['calc13']['reference']+' · Modelo: '+p['calc13'].get('motor',RT13));view_calc13(p,calculate13(state,p,p['calc13']['records']),'saved_'+p['id']);return
        if not p.get('calculation'): return
        st.warning('Registro histórico RT12: simulación no conciliada. No utilizar para pagos.')
        cdata=p['calculation']
        st.subheader('Motor de cálculo del bono')
        a,b,c=st.columns(3)
        a.metric('Base por lotes',f"S/ {cdata['summary']['base_total']:.2f}")
        b.metric('Distribución bruta',f"S/ {cdata['summary']['gross_total']:.2f}")
        c.metric('Importe simulado',f"S/ {cdata['summary']['final_total']:.2f}")
        st.caption(f"Versión de cálculo {cdata.get('version','RT12')} · {cdata['summary']['person_count']} personas · {cdata['summary']['assignment_count']} asignaciones")
        with st.container(key='guide41_consult_calc'), st.expander('Ver cálculo por lote y por trabajador'):
            st.markdown('**Resumen por lote**')
            st.dataframe([{'Lote':r['lot_code'],'Genética':r['genetic'],'Base del lote':r['base_total']} for r in cdata['lots']],hide_index=True,use_container_width=True)
            st.markdown('**Distribución por trabajador**')
            st.dataframe([{'DNI':r['dni'],'Nombre':r['name'],'Lote':r['lot_code'],'Cargo bono':r['role'],'Partic. %':r['participation_pct'],'Factor cargo':r['factor'],'Faltas':r['absence_days'],'Factor faltas':r['absence_factor'],'Bruto S/':r['gross_bonus'],'Final S/':r['final_bonus']} for r in cdata['workers']],hide_index=True,use_container_width=True)
            st.markdown('**Consolidado por trabajador**')
            st.dataframe([{'DNI':r['dni'],'Nombre':r['name'],'Lotes':r['lots'],'Bruto S/':r['gross_bonus'],'Final S/':r['final_bonus']} for r in cdata['totals']],hide_index=True,use_container_width=True)

    def structured_step(p,i):
        if not personal_enabled():st.warning('El administrador debe habilitar el almacenamiento de datos personales antes de continuar.');return
        key=p['id']+'_'+str(p['revision']);periods=sorted(state.get('payrolls',{}),reverse=True)
        if i==2:
            if not periods:
                st.info('Gestión Humana debe registrar primero la planilla habitual en este expediente. Después podrás asignar participantes por lote.')
                return
            period=st.selectbox('Planilla de referencia',periods,index=periods.index(max(periods,key=lambda k:state['payrolls'][k][-1]['at'])),key='part_period_'+key);v=master_latest(state,period);st.caption(f"{len(v['rows'])} candidatos · versión {v['revision']} · la planilla no identifica granja o galpón, confirma cada asignación.")
            import pandas as pd
            master=master_index(state,period)
            draftkey='part_draft_'+u['login']+'_'+key+'_'+period+'_'+str(v['revision'])
            draft=st.session_state.setdefault(draftkey,{'rows':[], 'epoch':0, 'imports':[]})
            epoch=draft['epoch']
            pendingkey=draftkey+'_pending'
            if st.session_state.get(pendingkey,{}).get('epoch')==epoch:
                pending=st.session_state[pendingkey]['rows']
            else:pending=draft['rows']
            family=factor_table(p['type'])
            allowed=[r for r in BONUS_ROLES if all(r in BONUS_FACTORS[family][g] for g in ('ROSS','COBB'))]
            cols=['DNI','Nombre','Cargo planilla','Cargo bono',*[f'% Lote {lots[l]["code"]}' for l in p['lots']]]
            if p['type']==TYPES[2]:
                precargados,omitidos,origenes=seed_participants20(state,p,master,allowed)
                if not draft.get('seed20_done'):
                    draft['seed20_done']=True
                    if not draft['rows'] and precargados:
                        draft['rows']=precargados
                        pending=draft['rows']
                if origenes:
                    st.info('Participantes y cargos sugeridos desde primera etapa. Puedes agregar, retirar o corregir; confirma los porcentajes de este nuevo corte. La asistencia se registrará por separado.')
                    if omitidos:st.warning('No figuran en la planilla actual o requieren homologar cargo: '+', '.join(omitidos))
                    if st.button('Recuperar sugerencias de primera etapa',key='seed20_'+draftkey):
                        draft['undo']=list(pending);draft['rows']=precargados;draft['epoch']+=1;notify21('Sugerencias de primera etapa recuperadas en la matriz. Confirma participantes para guardar.')

            st.caption('Agrega solo a quienes participaron. La planilla es una referencia, no una lista de beneficiarios.')
            mode=st.radio('Cómo agregar participantes',['Pegar DNI','Buscar personal','Importar Excel'],horizontal=True,key='part_mode_'+draftkey)
            if mode=='Pegar DNI':
                raw=st.text_area('Pega los DNI desde Excel (uno por línea o separados por espacios, comas o punto y coma)',key='part_bulk_'+draftkey)
                tokens=[x for x in re.split(r'[\s,;]+',raw.strip()) if x]
                codes=list(dict.fromkeys(tokens)); existing={r['DNI'] for r in pending}
                found=[d for d in codes if d in master and d not in existing]
                missing=[d for d in codes if d not in master]
                st.caption(f'{len(found)} nuevos · {len(codes)-len(found)-len(missing)} ya agregados · {len(tokens)-len(codes)} repetidos')
                if missing:st.warning('DNI no encontrados o inválidos: '+', '.join(missing))
                if found:
                    with st.expander('Revisar trabajadores encontrados'):
                        st.dataframe([{'DNI':d,'Nombre':master[d]['name'],'Cargo planilla':master[d]['role']} for d in found],hide_index=True,use_container_width=True)
                if st.button('Agregar todos los encontrados',disabled=not found,key='part_bulk_add_'+draftkey):
                    draft.pop('undo',None);draft['rows']=list(pending)
                    for d in found:
                        r=master[d];suggest=ROLE_SUGGEST.get(norm(r['role']),'')
                        draft['rows'].append(dict(zip(cols,[d,r['name'],r['role'],suggest if suggest in allowed else '',*[None]*len(p['lots'])])))
                    draft['epoch']+=1;notify21('Participantes agregados a la matriz. Pendiente de confirmar y guardar.')
            elif mode=='Buscar personal':
                q=st.text_input('Buscar por DNI, nombres o apellidos',key='part_search_'+draftkey)
                matches=[d for d,r in master.items() if q.strip() and all(t in norm(d+' '+r['name']) for t in norm(q).split()) and d not in {x['DNI'] for x in draft['rows']}]
                selected=st.multiselect('Selecciona trabajadores',matches,format_func=lambda d:d+' · '+master[d]['name'],key='part_select_'+draftkey+str(epoch))
                if st.button('Agregar seleccionados',disabled=not selected,key='part_add_'+draftkey):
                    draft.pop('undo',None);draft['rows']=list(pending)
                    for d in selected:
                        r=master[d];suggest=ROLE_SUGGEST.get(norm(r['role']),'')
                        draft['rows'].append(dict(zip(cols,[d,r['name'],r['role'],suggest if suggest in allowed else '',*[None]*len(p['lots'])])))
                    draft['epoch']+=1;notify21('Participantes agregados a la matriz. Pendiente de confirmar y guardar.')
            else:
                st.download_button('Descargar formato vacío de participantes',matrix13('Participantes',p,state,period=period,blank=True),file_name=friendly_filename(p,'Participantes'),mime='application/vnd.openxmlformats-officedocument.spreadsheetml.sheet',key='dpart_'+draftkey)
                upload=st.file_uploader('Subir formato completado',type=['xlsx'],key='upart_'+draftkey)
                if upload and st.button('Agregar desde Excel',key='part_import_'+draftkey):
                    try:
                        digest=hashlib.sha256(upload.getvalue()).hexdigest()
                        if digest in draft['imports']:raise RuleError('Este archivo ya fue incorporado.')
                        incoming=parse_template(upload.getvalue(),'Participantes',p,state,period=period)
                        if not incoming:raise RuleError('El archivo no contiene participaciones.')
                        grouped={}
                        for r in incoming:
                            person=master.get(r['dni'])
                            if not person:raise RuleError('DNI no encontrado: '+r['dni'])
                            k=(r['dni'],r['role']);row=grouped.setdefault(k,dict(zip(cols,[r['dni'],person['name'],person['role'],r['role'],*[None]*len(p['lots'])])))
                            row[cols[4+p['lots'].index(r['lot'])]]=r['pct']
                        existing={(r['DNI'],r['Cargo bono']) for r in draft['rows']}
                        if existing & set(grouped):raise RuleError('Hay personas y cargos ya registrados. Retira esas filas antes de importar para evitar duplicados.')
                        draft.pop('undo',None);draft['rows']=list(pending);draft['rows'].extend(grouped.values());draft['imports'].append(digest);draft['epoch']+=1;notify21('Excel incorporado a la matriz. Confirma participantes para guardar.')
                    except RuleError as ex:st.error(str(ex))
            st.markdown('### Participantes seleccionados')
            if not draft['rows']:
                st.info('Todavía no has agregado participantes.');return
            st.caption(f"{len({r['DNI'] for r in draft['rows']})} personas seleccionadas · escribe 75 para 75%. Si no participó en ningún lote, registra 0% explícitamente.")
            config={'Cargo bono':st.column_config.SelectboxColumn('Cargo bono',options=allowed)}
            config.update({c:st.column_config.NumberColumn(c,min_value=0,max_value=100,format='%.2f') for c in cols[4:]})
            frame=pd.DataFrame(draft['rows'],columns=cols)
            edited=st.data_editor(frame,disabled=cols[:3],column_config=config,hide_index=True,use_container_width=True,key='part_editor_'+draftkey+str(epoch))
            updated=edited.astype(object).where(pd.notna(edited),None).to_dict('records')
            st.session_state[pendingkey]={'epoch':epoch,'rows':updated}
            with st.expander('Completar participación en Excel',expanded=True):
                st.caption('Descarga únicamente los participantes seleccionados, con sus cargos y porcentajes actuales. Completa los porcentajes en Excel (ej. 75%) y vuelve a subir el archivo.')
                st.download_button('01 · Descargar matriz precargada',matrix13('Participantes',p,state,period=period,draft_rows=updated),file_name=friendly_filename(p,'Matriz_participantes'),mime='application/vnd.openxmlformats-officedocument.spreadsheetml.sheet',key='part_export_selected_'+draftkey)
                completed=st.file_uploader('02 · Subir matriz completada',type=['xlsx'],key='part_replace_upload_'+draftkey+str(epoch))
                if completed and st.button('03 · Validar y actualizar matriz',key='part_replace_'+draftkey):
                    try:
                        incoming=parse_template(completed.getvalue(),'Participantes',p,state,period=period)
                        expected={r['DNI'] for r in updated}
                        received={r['dni'] for r in incoming}
                        missing=expected-received; extra=received-expected
                        if missing or extra:
                            st.error(f'Hay {len(missing)+len(extra)} trabajadores con observaciones. No se modificó la matriz.')
                            observations=[]
                            for code in sorted(missing):
                                observations.append({'DNI':code,'Nombre':master.get(code,{}).get('name','No disponible'),'Observación':'Sin porcentajes registrados en Excel o DNI ausente','Cómo corregir':'Registra los porcentajes, incluso 0%, o verifica que el DNI esté en el Excel.'})
                            for code in sorted(extra):
                                observations.append({'DNI':code,'Nombre':master.get(code,{}).get('name','No encontrado en planilla'),'Observación':'DNI no seleccionado en la matriz','Cómo corregir':'Corrige el DNI en Excel o agrega primero al trabajador en la aplicación.'})
                            st.dataframe(pd.DataFrame(observations),hide_index=True,use_container_width=True)
                            st.caption(f'{len(missing)} sin participación válida · {len(extra)} adicionales. Corrige el Excel y vuelve a subirlo.')
                        else:
                            valid=validate_participants145(state,p,incoming,period)
                            grouped={}
                            for r in valid:
                                person=master[r['dni']];k=(r['dni'],r['role'])
                                row=grouped.setdefault(k,dict(zip(cols,[r['dni'],person['name'],person['role'],r['role'],*[None]*len(p['lots'])])))
                                row[cols[4+p['lots'].index(r['lot'])]]=r['pct']
                            draft['undo']=[dict(r) for r in updated];draft['rows']=list(grouped.values());draft['epoch']+=1
                            notify21('Matriz actualizada desde Excel. Confirma participantes para guardar.')
                    except (RuleError,ValueError,KeyError,TypeError) as ex:st.error(str(ex))
            if 'undo' in draft and st.button('Deshacer última importación de Excel',key='part_undo_'+draftkey):
                draft['rows']=draft.pop('undo');draft['epoch']+=1;notify21('Última importación deshecha en la matriz local.')
            # Keep the editor baseline stable across reruns; commit edits before changing the row set.
            if st.button('Aplicar cambios de la matriz',key='part_apply_'+draftkey):
                draft['rows']=updated;draft['epoch']+=1;notify21('Cambios aplicados a la matriz local. Confirma participantes para guardar.')
            remove=st.multiselect('Retirar participantes',sorted({r['DNI'] for r in updated}),format_func=lambda d:d+' · '+master[d]['name'],key='part_remove_'+draftkey+str(epoch))
            if st.button('Retirar seleccionados',disabled=not remove,key='part_del_'+draftkey):
                draft.pop('undo',None);draft['rows']=[r for r in updated if r['DNI'] not in remove];draft['imports']=[];draft['epoch']+=1;notify21('Participantes retirados de la matriz local. Confirma para guardar.')
            try:
                rows=[]
                for r in updated:
                    active=False
                    for j,l in enumerate(p['lots']):
                        pct=r[cols[4+j]]
                        if pct is None:continue
                        if pct==0 and any(r[c] not in (None,0) for c in cols[4:]):continue
                        active=True;rows.append({'dni':r['DNI'],'role':r['Cargo bono'],'lot':l,'galpon':'','pct':pct})
                    if not active:raise RuleError('Completa la participación de '+r['Nombre']+' o retíralo de la lista.')
                valid=validate_participants145(state,p,rows,period)
                st.success(f'{len(valid)} asignaciones válidas · {len({r["dni"] for r in valid})} personas')
                signature=hashlib.sha256(json.dumps(valid,sort_keys=True).encode()).hexdigest()[:16]
                confirmed=st.checkbox('Confirmo los trabajadores, cargos y porcentajes seleccionados.',key='cp_'+draftkey+signature)
                if st.button('Confirmar participantes',type='primary',disabled=not confirmed,key='sp_'+draftkey):perform(lambda:svc.submit_participants(p['id'],p['revision'],period,v['revision'],rows),'Participantes guardados. Envía el correo y cierra la etapa para habilitar asistencia.')
            except RuleError as ex:st.info(str(ex))
        elif i==3:
            if not p.get('participants'):st.warning('Expediente anterior sin participantes estructurados. Solicita a Coordinación devolver la actividad de participantes.');return
            source=p['participants']; assignments=source['rows']
            st.caption(f'Participantes recuperados automáticamente de Producción · planilla de referencia {source["period"]}. No necesitas volver a registrar personal.')
            a,b=st.columns(2);a.metric('Trabajadores',len({r['dni'] for r in assignments}));b.metric('Lotes',len({r['lot'] for r in assignments}))
            # Vista matricial: una fila por DNI, sin alterar los registros por lote.
            matrix={}; roles_by_dni={}
            pct_cols=[f'% Lote {lots[l]["code"]}' for l in p['lots']]
            for r in assignments:
                dni=r['dni']; row=matrix.setdefault(dni,{'DNI':dni,'Nombre':r['name'],'Cargo bono':'',**dict.fromkeys(pct_cols,0.0)})
                roles_by_dni.setdefault(dni,{}).setdefault(r['role'],[]).append(lots[r['lot']]['code'])
                row[f'% Lote {lots[r["lot"]]["code"]}']+=float(r['pct'])
            for dni,row in matrix.items():
                roles=roles_by_dni[dni]
                row['Cargo bono']=next(iter(roles)) if len(roles)==1 else ' · '.join(f'{role} ({", ".join(dict.fromkeys(codes))})' for role,codes in roles.items())
            st.dataframe(list(matrix.values()),hide_index=True,use_container_width=True,column_config={c:st.column_config.NumberColumn(c,format='%.2f%%') for c in pct_cols})
            st.caption('Define el intervalo real de asistencia. Completa las faltas verificadas en el Excel. Las celdas vacías se consideran 0 faltas; verifica el periodo antes de confirmar.')
            a,b=st.columns(2);start=a.text_input('Mes inicial (AAAA-MM)',p['period'],key='att_start_'+key);end=b.text_input('Mes final (AAAA-MM)',p['period'],key='att_end_'+key)
            try:months=month_range(start,end)
            except RuleError as ex:st.error(str(ex));return
            missing=[m for m in months if m not in state.get('payrolls',{})]
            if missing:st.info('Sin histórico de faltas para '+', '.join(missing)+'. Puedes descargar y completar la asistencia verificada sin volver a cargar la planilla de personal.')
            st.download_button('01 · Descargar formato de asistencia precargado',xlsx_template('Asistencia',p,state,start=start,end=end),file_name=friendly_filename(p,'Asistencia'),mime='application/vnd.openxmlformats-officedocument.spreadsheetml.sheet',key='datt_'+key)
            upload=st.file_uploader('02 · Subir asistencia completada',type=['xlsx'],key='uatt_'+key+'_'+start+'_'+end)
            if upload:
                try:
                    rows=parse_template(upload.getvalue(),'Asistencia',p,state,start=start,end=end);valid=validate_attendance(state,p,rows,start,end);st.success(f'{len(valid)} registros de asistencia validados.')
                    absence_cols=[f'Faltas {lots[l]["code"]}' for l in p['lots']]
                    preview={dni:{**row,**dict.fromkeys(absence_cols,None)} for dni,row in matrix.items()}
                    for r in valid:
                        if r['dni'] in preview:preview[r['dni']][f'Faltas {lots[r["lot"]]["code"]}']=r['faltas']
                    st.dataframe(list(preview.values()),hide_index=True,use_container_width=True,column_config={**{c:st.column_config.NumberColumn(c,format='%.2f%%') for c in pct_cols},**{c:st.column_config.NumberColumn(c,format='%d') for c in absence_cols}})
                    confirmed=st.checkbox('Confirmo que las faltas computables corresponden al intervalo real del bono y han sido verificadas por Gestión Humana.',key='ca_'+key+'_'+hashlib.sha256(upload.getvalue()).hexdigest()[:12])
                    if st.button('03 · Confirmar asistencia',type='primary',disabled=not confirmed,key='sa_'+key):perform(lambda:svc.submit_attendance(p['id'],p['revision'],start,end,rows),'Asistencia guardada. Envía el correo y cierra la etapa para habilitar el cálculo.')
                except RuleError as ex:st.error(str(ex))
        else:
            if not p.get('participants') or not p.get('attendance'):
                st.warning('Debes confirmar participantes y asistencia antes de calcular el bono.');return
            calculation_step13(p,key)

    def catalogue147():
        st.subheader('Catálogo de lotes')
        st.caption('Consulta o corrige el registro de lotes sin abrir un bono. Para registrar un bono, usa Expedientes.')
        live_manual('Catálogo de lotes')
        with st.container(key='rt_farm_tabs'):
            farm=st.radio('Selecciona una granja',farms,horizontal=True,key='catalog_farm',label_visibility='collapsed')
        local=sorted([v for v in lots.values() if v['farm']==farm],key=lambda x:x['code']);fps=[p for p in processes.values() if p['farm']==farm]
        if can_create:
            with st.container(key='guide41_catalog_register'), st.expander('＋ Registrar lotes',expanded=not local):
                st.caption('Registra uno o varios lotes en una sola operación. Usa Excel si cada lote tiene una genética diferente.')
                rows=lot_input15(farm,'catalog15_'+farm)
                if rows is not None:
                    if st.button('Guardar lotes',type='primary',use_container_width=True,key='save_catalog15_'+farm):
                        perform(lambda:svc.batch_lots15(farm,rows),'Lotes registrados correctamente. Los existentes no se duplicaron.')
        if local:
            query=norm(st.text_input('Buscar lote',key='lot_search_'+farm,placeholder='Código de lote'))
            rows=[];matches_by_lot={}
            for v in local:
                if query and query not in norm(v['code']):continue
                row={'Lote':v['code'],'Genética':v['genetic']};matches_by_lot[v['id']]=[]
                for label,typ in zip(('Levante','Primera etapa','Segunda etapa'),TYPES):
                    matches=[p for p in fps if p['type']==typ and v['id'] in p['lots'] and p['status']!='Cancelado']
                    row[label]=status(matches[0]) if matches else 'Sin expediente'
                    if matches:matches_by_lot[v['id']].append(matches[0])
                rows.append(row)
            if rows:st.dataframe(rows,hide_index=True,use_container_width=True)
            else:st.caption('No se encontraron lotes.')
            linked={k:v for k,v in matches_by_lot.items() if v}
            if linked:
                if st.session_state.get('catalog_check146_'+farm) not in linked:st.session_state.pop('catalog_check146_'+farm,None)
                c1,c2,c3=st.columns([1,2,1],vertical_alignment='bottom')
                selection=c1.selectbox('Lote a consultar',list(linked),format_func=lambda k:lots[k]['code'],key='catalog_check146_'+farm)
                available={v['id']:v for v in linked[selection]}
                if st.session_state.get('catalog_bono146_'+selection) not in ['',*available]:st.session_state.pop('catalog_bono146_'+selection,None)
                pid=c2.selectbox('Bono',['']+list(available),format_func=lambda k:'Selecciona tipo' if not k else available[k]['type']+' · '+available[k]['period'],key='catalog_bono146_'+selection)
                if c3.button('Abrir expediente',key='open_lot146_'+selection,use_container_width=True,disabled=not pid):go(available[pid])
            if can_create and st.button('Crear expediente de bono →',key='farm_exp',type='primary',use_container_width=True):
                st.session_state['new_pr_farm']=farm;st.session_state.exp_mode145='new';navigate('Expedientes')
        else:empty('Sin lotes registrados','Registra un lote para comenzar el bono.')
        if u['role']=='admin' and local:
            with st.container(key='guide41_archive_lot'), st.expander('Retirar lote incorrecto · administrador'):
                eligible=[v for v in local if not any(v['id'] in p['lots'] for p in fps)]
                if not eligible:st.caption('Los lotes con expedientes vinculados no se pueden retirar. Revisa primero sus expedientes.')
                else:
                    selection=st.selectbox('Lote a retirar',[v['id'] for v in eligible],format_func=lambda k:lots[k]['code'],key='archive_lot14_'+farm)
                    with st.form('archive_lot_form14_'+selection):
                        why=st.text_area('Motivo de eliminación',max_chars=500);ok=st.checkbox('Confirmo retirar este lote del registro operativo. Se conservará su auditoría.')
                        if st.form_submit_button('Retirar lote',type='primary',use_container_width=True):
                            if ok:perform(lambda:svc.archive14(selection,lots[selection]['revision'],'LOT_ARCHIVE14',why),f'Lote {lots[selection]["code"]} retirado correctamente. Su historial se conserva.')
                            else:st.error('Confirma la eliminación.')

    nav=st.session_state.rt_nav
    if nav=='Centro de gestión':
        hero('Centro de gestión','Consulta el avance y continúa el bono desde su actividad actual.')
        live_manual(nav)
        ps=filter_processes('home');open_ps=[p for p in ps if p['status']=='En gestión']; late=[p for p in open_ps if date_today()>due(p['period'],len(p['done']))];paid=[p for p in ps if p['status']=='Pagado registrado']
        with st.container(key='rt_kpis_1800'):
            for col,values in zip(st.columns(4),[('Expedientes',len(ps),'En la selección','folder','#094780','#e6f0fa'),('En gestión',len(open_ps),'Por completar','clock','#bd560c','#fff0e3'),('Vencidos',len(late),'Requieren atención','alert','#b73943','#fdebed'),('Pagos registrados',len(paid),'Constancias registradas','check','#16845d','#e3f5eb')]):
                with col:kpi(*values)
        if can_create:
            head,action=st.columns([3,1.2],vertical_alignment='center')
            head.subheader('Línea de tiempo de bonos')
            if action.button('＋ Iniciar nuevo bono',key='home_new',type='primary',use_container_width=True):
                st.session_state.exp_mode145='new';navigate('Expedientes')
        else:st.subheader('Línea de tiempo de bonos')
        legend148()
        options=['Todos los bonos','Mis actividades','Finalizados']
        scope_view=choose_view147('home_scope148',options,default='Todos los bonos',style='home')
        if scope_view=='Mis actividades':visible=[p for p in ps if actionable148(p)]
        elif scope_view=='Finalizados':visible=[p for p in ps if p['status']!='En gestión']
        else:visible=ps
        # Open first, overdue/observed first, then by deadline; closed newest first as supplied by filters.
        visible=sorted(visible,key=lambda p:(0 if p['status']=='En gestión' else 1,0 if actionable148(p) else 1,0 if status(p) in ('Vencido','Observado') else 1,due(p['period'],len(p['done'])) if p['status']=='En gestión' else date_today()))
        if not visible:
            empty('Sin bonos en esta selección','Ajusta los filtros o inicia un bono si tienes permisos.')
        else:
            page_size=6
            pages=list(range(1,(len(visible)+page_size-1)//page_size+1));page_key='home_page148_'+scope_view
            if st.session_state.get(page_key) not in pages:st.session_state.pop(page_key,None)
            page=st.selectbox('Página de bonos',pages,key=page_key) if len(pages)>1 else 1
            cards(visible[(page-1)*page_size:page*page_size])
        with st.expander('Avance por granja'):farm_cards147(ps)
        with st.expander('Consultar calendario mensual'):timeline()
    elif nav=='Expedientes':
        hero('Expedientes')
        mode=st.session_state.get('exp_mode145','work' if processes else 'new')
        if mode=='new' and can_create:
            if processes and st.button('← Volver a expedientes',key='exp_back145'):
                st.session_state.exp_mode145='work';st.rerun()
            create_process_ui(expanded=True)
        else:
            # El Centro de gestión concentra seguimiento y filtros.
            ps=sorted(processes.values(),key=lambda p:(p['status']=='En gestión',p['period'],p['created']),reverse=True)
            if not ps:
                tour150('exp-empty','Expedientes',[step150('Sin expedientes disponibles','Crea un bono si tienes permiso; de lo contrario solicita al responsable que lo registre o revisa tu granja asignada.','new_empty145')])
                empty('Sin expedientes','Inicia un bono para comenzar.')
                if can_create and st.button('Iniciar nuevo bono',key='new_empty145',type='primary'):
                    st.session_state.exp_mode145='new';st.rerun()
            else:
                ids=[p['id'] for p in ps];selected=st.session_state.get('rt_selected')
                if st.session_state.get('exp_select') not in ids:st.session_state.pop('exp_select',None)
                left,right=st.columns([5,1.25],vertical_alignment='bottom')
                with left:
                    pid=st.selectbox('Selecciona el bono',ids,index=ids.index(selected) if selected in ids else 0,format_func=lambda k:process_label145(processes[k]),key='exp_select')
                with right:
                    if can_create and st.button('＋ Nuevo bono',key='new145',use_container_width=True):
                        st.session_state.exp_mode145='new';st.rerun()
                p=processes[pid];st.session_state.rt_selected=pid
                active=p['status']=='En gestión';i=len(p['done'])
                can_do=active and can_act(u,p['farm'],STEPS[i][2])
                can_coord=active and can_act(u,p['farm'],'coordinador_cg')
                can_archive=u['role']=='admin' and p['status'] not in ('Pagado registrado','No aplica') and i<8 and not any(e['entity_id']==pid and e['event_type'] in ('COMPLETE','APPROVAL14') and json.loads(e['payload_json']).get('step',-1)>=7 for e in state['events'])
                journey145(p)
                views=['Continuar','Consultar']+(['Acciones'] if can_do or can_coord or can_archive else [])
                vkey='exp_view146_'+pid+'_'+str(p['revision'])
                view=choose_view147(vkey,views,default='Continuar',style='exp')
                # Explicit per-revision key returns to current activity after any committed transition.
                if view=='Continuar':
                    with st.container(key='work146'):
                        if active:
                            current145(p)
                            lot_summary146(p)
                            work_guide41(p,i,can_do)
                            if p.get('pending_close'):
                                st.info('Información guardada · pendiente de notificación y cierre.')
                                if i==4 and p.get('calc13') and personal_enabled() and u['role'] in ('admin','asistente_cg','coordinador_cg','jefe_prod','gh','gg'):
                                    calculation_summary(p)
                            else:payroll_context148(p,i)
                            review_history_ui37(p,'work')
                            ggobs38=state.get('notices14',{}).get(p.get('return_notice36'),{})
                            if i==6 and ggobs38.get('gg38'):st.warning('Observaciones de Gerencia General: '+ggobs38['reason36'])
                            review37=active_review37(p)
                            if review37 and state['notices14'][review37['id']]['state']!='Aceptado':
                                st.warning('La corrección se habilita cuando Coordinación envíe el correo de observaciones.')
                            ggnotice38=state.get('notices14',{}).get(p.get('return_notice36'),{})
                            ggblocked38=i==6 and ggnotice38.get('gg38') and ggnotice38['state']!='Aceptado'
                            if ggblocked38:st.warning('Pendiente de envío del correo de observaciones de Gerencia General.')
                            if can_do and not ggblocked38 and not p.get('pending_close') and (not review37 or state['notices14'][review37['id']]['state']=='Aceptado'):
                                saved=p.get('reopen_backup',{}).get(str(i))
                                if saved and p.get('observation') and not p.get('review_active37') and not (i==6 and state.get('notices14',{}).get(p.get('return_notice36'),{}).get('gg38')):
                                    st.info('Existe información guardada antes de devolver esta etapa. Puedes recuperarla sin volver a registrar los datos.')
                                    if i==2 and saved['data'].get('participants'):
                                        old=saved['data']['participants']['rows'];st.caption(f'{len({r["dni"] for r in old})} trabajadores · {len(old)} asignaciones recuperables')
                                    if st.button('Recuperar información y continuar con el correo',type='primary',key='restore_'+pid+str(p['revision'])):
                                        perform(lambda:svc.restore_stage_data(pid,p['revision']),'Información recuperada. Envía el correo y cierra la etapa.')
                                if i in (0,1):lot_stage_ui15(p,i)
                                elif i in (2,3,4):structured_step(p,i)
                                elif not personal_enabled():
                                    st.warning('Habilita los datos de personal para revisar la propuesta económica.')
                                else:
                                    try:
                                        identity,net=approval_ready14(state,p,i)
                                        st.markdown('**Propuesta conciliada: S/ '+f'{net:,.2f}'+'**')
                                        if st.checkbox('Ver distribución y cálculo',key='show_approval146_'+pid+'_'+str(p['revision'])):
                                            view_calc13(p,calculate13(state,p,p['calc13']['records']),'approval14_'+pid)
                                        with st.container(key='guide41_approval_form'), st.form('approve14_'+pid+'_'+str(p['revision'])):
                                            why=st.text_area('Referencia de la decisión',max_chars=500,height=75,key='br150_approvalref_'+pid+'_'+str(p['revision']),placeholder='Documento o sustento de la revisión' if i<8 else 'Referencia del pago ya efectuado')
                                            pay_date=st.date_input('Fecha efectiva del pago',value=now().date(),max_value=now().date(),key='guide41_pay_date_'+pid+'_'+str(p['revision'])) if i==8 else None
                                            pay_amount=st.number_input('Importe efectivamente pagado (S/)',min_value=0.0,value=0.0,step=0.01,format='%.2f',key='guide41_pay_amount_'+pid+'_'+str(p['revision'])) if i==8 else None
                                            check=st.checkbox(('Confirmo que revisé el bono y doy mi conformidad.' if i==6 else 'Confirmo que revisé y valido esta actividad.') if i<8 else 'Confirmo que todos los beneficiarios recibieron íntegramente el importe autorizado fuera de BonoRepro.')
                                            if st.form_submit_button({5:'Validar y continuar',6:'Confirmar conformidad',7:'Aprobar incentivo',8:'Registrar pago'}[i],type='primary',use_container_width=True):
                                                if check:perform(lambda:svc.approve14(pid,p['revision'],i,why or ('Conformidad otorgada.' if i==6 else 'Pago del bono autorizado.' if i==7 else ''),pay_date,pay_amount),'Decisión registrada.')
                                                else:st.error('Confirma tu decisión.')
                                        if i>=7:st.caption('BonoRepro registra la aprobación y constancia; no realiza transferencias.')
                                    except RuleError as ex:st.warning(str(ex))
                            elif not can_do:st.info('La confirmación de esta actividad corresponde a '+ROLES[STEPS[i][2]]+'.')
                        else:
                            tour150('finished:'+pid,'Expediente finalizado',[step150('Consultar el historial','El bono está cerrado. Abre Consultar para revisar los datos y la trazabilidad permitidos por tu perfil. Un pago registrado no se puede rectificar.','exp_view146_')])
                            if p['status']=='Pagado registrado':st.success('Bono finalizado · Pago registrado.')
                            else:st.info('Expediente cerrado: '+p['status']+'.')
                            if p.get('closure'):st.caption('Motivo: '+p['closure']['evidence'])
                    if can_do and i==6 and not p.get('pending_close') and personal_enabled() and not ggblocked38:review_return_ui37(p)
                    if can_do and 1<=i<=7 and not p.get('review_active37') and not (i==6 and ggnotice38.get('gg38')):
                        with st.container(key='guide41_return_panel'), st.expander('Observar y solicitar revisión a Coordinación' if i==7 else 'Observar y devolver actividad anterior'):
                            st.caption('Devolver a: '+STEPS[i-1][1]+' · '+ROLES[STEPS[i-1][2]]+' · Registrado por: '+p['done'][i-1]['actor'])
                            mode36=mail_policy146(state)['mode']
                            with st.container(key='guide41_return_form'), st.form('return36_'+pid+str(p['revision'])):
                                why36=st.text_area('Observaciones obligatorias',max_chars=500)
                                to36=st.text_input('Correo del responsable anterior',value=TEST_EMAIL146 if mode36=='prueba' else corporate37(p['done'][i-1]['actor']),disabled=mode36=='prueba')
                                ok36=st.checkbox('Confirmo devolver la actividad e invalidar las validaciones posteriores.')
                                if st.form_submit_button('Registrar observaciones y devolver',type='primary'):
                                    if not ok36:st.warning('Confirma la devolución.')
                                    else:perform(lambda:svc.return_previous36(pid,p['revision'],why36,to36),'Observaciones registradas. Envía el aviso pendiente.')
                    rn36=state.get('notices14',{}).get(p.get('return_notice36'))
                    if rn36 and rn36.get('return37') and p.get('review_active37'):
                        review_mail_ui37(p,rn36)
                    elif rn36 and not rn36.get('return37') and rn36['state']!='Cancelado':
                        with st.container(key='guide41_return_mail'), st.expander('Notificación de devolución',expanded=rn36['state']=='Pendiente'):
                            st.write(rn36['reason36']);st.caption('Estado: '+rn36['state']+' · Para: '+', '.join(notice_delivery146(rn36)['recipients']))
                            if rn36['state']=='Pendiente' and can_act(u,p['farm'],rn36['source_role36']):
                                cfg36=email_config14()
                                draft36=rn36
                                if rn36.get('gg38'):
                                    subject38=st.text_input('Asunto',value=review_subject37(rn36),key='ggsub_'+rn36['id'])
                                    note38=st.text_area('Mensaje editable',value=greeting26()+',\n\nHe revisado la propuesta del bono y solicito atender las observaciones antes de proceder con su aprobación.',key='ggnote_'+rn36['id'])
                                    draft36={**rn36,'custom_subject':subject38,'custom_note':note38,'edited147':True}
                                if st.button('Enviar correo de observaciones',key='send_return36_'+rn36['id'],disabled=DEMO or not cfg36.get('enabled')):
                                    try:mail_feedback21(dispatch14(svc,cfg36,rn36['id'],notice=draft36),'Correo de observaciones')
                                    except (RuleError,StorageError) as ex:st.error(str(ex))
                    stage_mail_ui(p)
                elif view=='Consultar':
                    with st.container(key='detail146'):
                        options=['Lotes','Historial']
                        if personal_enabled() and u['role'] in ('admin','gh','supervisor','asistente_cg','coordinador_cg','jefe_prod','gg') and (p.get('participants') or p.get('attendance')):options.insert(1,'Personal y asistencia')
                        if personal_enabled() and u['role'] in ('admin','gh','asistente_cg','coordinador_cg','jefe_prod','gg') and (p.get('calculation') or p.get('calc13') or i>4):options.insert(-1,'Cálculo')
                        details=st.selectbox('Información registrada',options,key='detail_view147_'+pid+'_'+str(p['revision']))
                        detail_help={
                            'Lotes':[step150('Consultar lotes','Verifica lotes, genéticas, constancias de cierre y de envío. No modifica los datos.','detail146')],
                            'Personal y asistencia':[guide_step41('Datos confirmados','Abre los paneles para revisar los participantes, su planilla fuente y la asistencia; descarga los Excel si corresponde.',('guide41_personal','guide41_asistencia','export_p_','export_a_'),'detail146')],
                            'Cálculo':[guide_step41('Consultar cálculo','Revisa indicadores, distribución por lote y trabajador y descarga el Excel cuando esté disponible.',('guide41_consult_calc','calc13_export_'),'detail146')],
                            'Historial':[guide_step41('Trazabilidad','Revisa actividades, responsables, rectificaciones y observaciones si tu perfil las permite. Abre Registro de cambios para consultar la auditoría.',('guide41_journal','guide41_review_history'),'detail146')]}
                        tour150('detail:'+pid+':'+details,'Consultar expediente',[step150('Información registrada','Selecciona entre las opciones autorizadas para tu perfil.','detail_view147_')]+detail_help[details])
                        if details=='Lotes':
                            st.dataframe([{'Lote':lots[k]['code'],'Genética':lots[k]['genetic'],'Constancia de cierre':p.get('lot_refs15',{}).get('0',{}).get(k,''),'Constancia de envío':p.get('lot_refs15',{}).get('1',{}).get(k,'')} for k in p['lots']],hide_index=True,use_container_width=True)
                        elif details=='Personal y asistencia':personal_summary(p)
                        elif details=='Cálculo':
                            if not p.get('calculation') and not p.get('calc13'):st.info(p['done'][4]['evidence'])
                            else:calculation_summary(p)
                        else:
                            st.caption(p['id']+' · Revisión '+str(p['revision']))
                            if p['note']:st.write('Comentario: '+p['note'])
                            if p['done']:
                                st.dataframe([{'Actividad':STEPS[d['step']][1],'Responsable previsto':ROLES[STEPS[d['step']][2]],'Registrado por':done_actor145(d),'Fecha':d['at'],'Referencia':d['evidence']} for d in p['done']],hide_index=True,use_container_width=True)
                            else:st.caption('El expediente aún no tiene actividades completadas.')
                            rectify_history19(p)
                            review_history_ui37(p,'history')
                            with st.container(key='guide41_journal'), st.expander('Registro de cambios'):
                                st.dataframe([{'Revisión':e['revision'],'Evento':e['event_type'],'Usuario':e['actor'],'Perfil real':ROLES.get(e['role'],e['role']),'Fecha':mail_date146(e['timestamp'],True),'Detalle':json.loads(e['payload_json']).get('evidence',e['event_type'])} for e in state['events'] if e['entity_id']==pid],hide_index=True,use_container_width=True)
                else:
                    with st.container(key='actions146'):
                        choices=[]
                        if can_coord and personal_enabled() and p.get('participants') and not p.get('review_active37'):choices.append('Rectificar bono activo')
                        if can_do:choices.append('Registrar observación')
                        if can_coord:
                            if i and not p.get('review_active37'):choices.append('Devolver actividad anterior')
                            if i<8:choices+=['Cancelar expediente','No aplica pago']
                        if can_archive and not p.get('review_active37'):choices.append('Retirar expediente incorrecto')
                        action=st.selectbox('Acción a realizar',choices,key='action146_'+pid+'_'+str(p['revision']))
                        tour150('actions:'+pid+':'+action,'Acciones · '+action,action_guide41(action))
                        if action=='Rectificar bono activo':rectify_ui19(p)
                        else:
                            target=None
                            if action=='Devolver actividad anterior':
                                target=st.selectbox('Actividad a devolver',list(range(i)),format_func=lambda j:f'{j+1}. {STEPS[j][1]}',key='target146_'+pid+'_'+str(p['revision']))
                            descriptions={'Registrar observación':'Mantiene el bono en la actividad actual.','Devolver actividad anterior':'Anula las validaciones posteriores y vuelve a la actividad seleccionada.','Cancelar expediente':'Cierra el expediente sin continuar el pago.','No aplica pago':'Registra que este bono no corresponde.','Retirar expediente incorrecto':'Lo retira de la vista operativa, sin borrar la auditoría.'}
                            st.caption(descriptions[action])
                            with st.form('action_form146_'+pid+'_'+str(p['revision'])+'_'+action):
                                why=st.text_area('Sustento obligatorio',max_chars=500,height=80,key='br150_actionref_'+pid+'_'+str(p['revision'])+'_'+action)
                                accept=st.checkbox('Confirmo esta acción.') if action!='Registrar observación' else True
                                if st.form_submit_button('Confirmar acción',type='primary',use_container_width=True):
                                    if not accept:st.warning('Confirma la acción.')
                                    elif action=='Retirar expediente incorrecto':perform(lambda:svc.archive14(pid,p['revision'],'PROCESS_ARCHIVE14',why),'Expediente retirado; se conserva el historial.')
                                    else:perform(lambda:svc.change(pid,p['revision'],{'Registrar observación':'OBSERVE','Devolver actividad anterior':'REOPEN','Cancelar expediente':'CANCEL','No aplica pago':'NOT_APPLICABLE'}[action],why,target),'Acción registrada.')
    elif nav=='Histórico y auditoría':
        hero('Histórico y auditoría','Consulta los expedientes de cualquier periodo y el historial de cada actividad.')
        live_manual(nav)
        ps=filter_processes('history',True)
        ids={p['id'] for p in ps};journal=[e for e in state['events'] if e['entity_id'] in ids]
        with st.container(key='rt_kpis_1961'):
            for col,values in zip(st.columns(3),[('Expedientes',len(ps),'En la selección','folder','#094780','#e6f0fa'),('Pagos registrados',sum(p['status']=='Pagado registrado' for p in ps),'Constancias históricas','check','#16845d','#e3f5eb'),('Actividades registradas',sum(len(p['done']) for p in ps),'Avance vigente','clock','#bd560c','#fff0e3')]):
                with col:kpi(*values)
        rows=[{'Expediente':p['id'],'Periodo':p['period'],'Granja':p['farm'],'Tipo':p['type'],'Lotes':labels(p),'Estado':status(p),'Avance':f'{len(p["done"])}/9','Siguiente':nextstep(p)} for p in ps]
        if ps:
            st.download_button('Descargar reporte operativo Excel',operational_report(ps,lots),file_name='BonoRepro_Seguimiento_'+date_today().isoformat()+'.xlsx',mime='application/vnd.openxmlformats-officedocument.spreadsheetml.sheet',key='report_operativo',use_container_width=True)
        if u['role'] in ('admin','coordinador_cg','gg'):
            history_view=choose_view147('hist146',['Histórico de bonos','Registro de actividades'],style='history')
            if history_view=='Histórico de bonos':
                if rows:st.dataframe(rows,hide_index=True,use_container_width=True)
                else:empty('Sin historial en esta selección','Cambia los filtros para consultar otros periodos.')
            else:
                if journal:st.dataframe([{'Fecha':mail_date146(e['timestamp'],True),'Expediente':e['entity_id'],'Acción':e['event_type'],'Revisión':e['revision'],'Usuario':e['actor'],'Perfil real':ROLES.get(e['role'],e['role']),'Sustento':json.loads(e['payload_json']).get('evidence',e['event_type'])} for e in reversed(journal)],hide_index=True,use_container_width=True)
                else:empty('Sin actividades registradas','El historial se actualiza al realizar cada actividad.')
        elif rows:st.dataframe(rows,hide_index=True,use_container_width=True)
        else:empty('Sin historial en esta selección','Cambia los filtros para consultar otros periodos.')
        payroll_history148()
    elif nav=='Más herramientas':
        hero('Más herramientas')
        tools=['Manual','Calendario','Catálogo de lotes']+(['Correos','Administración'] if u['role']=='admin' else [])
        panel=choose_view147('tools_view146',tools,default='Manual',style='tools')
        if panel=='Manual':
            manual_library150()
        elif panel=='Calendario':
            live_manual('Calendario')
            with st.container(key='guide41_calendar'):
                timeline();st.caption('Las actividades pueden realizarse antes de la fecha prevista; se conserva el orden.')
        elif panel=='Catálogo de lotes':
            with st.container(key='br147_catalog'):
                catalogue147()
        elif panel=='Administración':
            if u['role']=='admin':
                live_manual('Administración')
                with st.container(key='mailpanel146'), st.container(key='guide41_admin_conn'):
                    st.subheader('Conexión y usuarios')
                    st.caption('BonoRepro '+VERSION144+' · '+('Memoria temporal de sesión' if PRACTICE else 'SQLite local de práctica' if LOCAL_DEMO else 'Google Sheets'))
                    if st.button('Actualizar información',type='primary'):st.rerun()
                    if not DEMO:
                        users=load_users(st.secrets['reprotrack_auth']['users']);st.dataframe([{'Usuario':v['login'],'Nombre':v['name'],'Perfil':ROLES[v['role']],'Granja':v['farm']} for v in users.values()],hide_index=True,use_container_width=True);st.caption('Los usuarios se administran en Secrets.')
                with st.container(key='guide41_admin_removed'):
                    st.subheader('Registros retirados')
                    removed=[{'Tipo':'Lote','Código':v['code'],'Granja':v['farm'],**v['archived14']} for v in state.get('archived_lots14',{}).values()]+[{'Tipo':'Expediente','Código':v['id'],'Granja':v['farm'],**v['archived14']} for v in state.get('archived_processes14',{}).values()]
                    if removed:st.dataframe(removed,hide_index=True,use_container_width=True)
                    else:st.caption('No hay registros retirados.')
        elif panel=='Correos' and u['role']=='admin':
            live_manual('Correos')
            cfg=email_config14();policy=mail_policy146(state);send_enabled=not DEMO and cfg.get('enabled') is True
            with st.container(key='mailpanel146'):
                st.subheader('Notificaciones automáticas')
                if DEMO:status_mail='Práctica temporal · correos bloqueados'
                elif not send_enabled:status_mail='Correo deshabilitado · activa [email].enabled en Secrets'
                elif True:status_mail='Envío manual · revisar destinatarios y confirmar'
                else:status_mail='Envío automático · '+MAIL_MODES146[policy['mode']]
                st.markdown(f'<div class="mail-mode146 {"disabled" if not send_enabled else "official" if policy["mode"]=="oficial" else ""}">{esc(status_mail)}</div>',unsafe_allow_html=True)
                with st.container(key='guide41_mail_policy'), st.form('mail_policy146_'+str(policy['revision'])):
                    mode_choice=st.radio('Modo para nuevas actividades',['prueba','oficial'],format_func=MAIL_MODES146.get,index=0 if policy['mode']=='prueba' else 1,horizontal=True)
                    st.caption('Prueba: únicamente '+TEST_EMAIL146+'. Oficial: los seis destinatarios base y los adicionales.')
                    st.markdown('**Destinatarios oficiales base**')
                    st.write(' · '.join(OFFICIAL_BASE146))
                    extras=st.text_area('Agregar correos oficiales (@donpollo.pe)',value='\n'.join(policy['extras']),height=90,placeholder='Un correo por línea; también puedes separar con coma o punto y coma.')
                    confirm=st.checkbox('Autorizo el modo elegido; en Oficial se habilita la revisión y envío manual.')
                    if st.form_submit_button('Guardar configuración',type='primary',use_container_width=True):
                        if not confirm:st.warning('Confirma la configuración.')
                        else:perform(lambda:svc.configure_mail146(policy['revision'],mode_choice,extras),'Configuración guardada. Se aplicará a los próximos avisos.')
                st.caption('Los avisos ya registrados conservan su modo y destinatarios originales.')
                left,right=st.columns([1,1])
                if left.button('Enviar correo de prueba',type='primary',key='sample_send146',disabled=not send_enabled,use_container_width=True):
                    st.session_state.pop('rt_feedback21',None);feedback_slot.empty()
                    try:
                        e=svc.sample_mail146()
                        with st.spinner('Enviando muestra a '+TEST_EMAIL146+'…'):
                            result=dispatch14(svc,cfg,e['event_id'],True)
                        mail_feedback21(result,'Correo de prueba')
                    except (RuleError,StorageError) as ex:notify21(str(ex),'warning',False);st.warning(str(ex))
                    except Exception:notify21('No se confirmó el envío. Revisa la bandeja de avisos antes de repetir.','error',False);st.error('No se confirmó el envío. Revisa la bandeja de avisos antes de repetir.')
                show_preview=right.checkbox('Ver ejemplo del correo',key='sample_preview146')
                if show_preview:
                    sample_state=replay([])
                    fake=event('MAIL_TEST146','TEST-PREVIEW',1,u,FARMS[0],{'period':date_today().strftime('%Y-%m')})
                    apply(sample_state,fake);n=sample_state['notices14'][fake['event_id']]
                    try:
                        _,markup=message14({'sender':cfg.get('sender') or 'controldegestiongdp@donpollo.pe','app_url':cfg.get('app_url','')},n,[TEST_EMAIL146])
                        import streamlit.components.v1 as components
                        components.html(markup,height=810,scrolling=True)
                    except RuleError as ex:st.warning(str(ex))
            with st.container(key='guide41_mail_queue'):
                st.subheader('Bandeja de avisos')
                ns=sorted(state.get('notices14',{}).values(),key=lambda x:(x['created'],x['id']),reverse=True)
                if not ns:st.caption('Los avisos aparecerán al registrar las actividades.')
                else:
                    counts={k:sum(n['state']==k for n in ns) for k in ('Pendiente','Aceptado')}
                    st.caption(f"{counts['Pendiente']} pendientes · {counts['Aceptado']} aceptados por el servidor · {sum(n['state'] in ('En envío','Incierto','Rechazado') for n in ns)} por verificar")
                    f=st.selectbox('Mostrar avisos',['Por gestionar','Todos'],key='mail_filter146')
                    visible=[n for n in ns if f=='Todos' or n['state'] in ('Pendiente','En envío','Incierto','Rechazado')]
                    def mode_for(n):
                        return MAIL_MODES146.get(n.get('mode_sent146') or (n.get('delivery146') or {}).get('mode'), 'Anterior')
                    if visible:
                        st.dataframe([{'Fecha':mail_date146(n['created'],True),'Granja':n['farm'],'Aviso':n['action'],'Modo':mode_for(n),'Estado':n['state'],'Intentos':n['attempts']} for n in visible],hide_index=True,use_container_width=True)
                    else:st.caption('No hay avisos por gestionar.')
                    active=[n for n in visible if n['state'] in ('Pendiente','En envío','Incierto','Rechazado')]
                    if active:
                        lookup={n['id']:n for n in active}
                        nid=st.selectbox('Gestionar aviso',[n['id'] for n in active],format_func=lambda k:lookup[k]['action']+' · '+lookup[k]['farm']+' · '+mail_date146(lookup[k]['created'],True)+' · '+lookup[k]['state'],key='mail_select146')
                        n=lookup[nid];d=notice_delivery146(n)
                        if n.get('recipients') and not n.get('delivery146') and n['state']!='Pendiente' and not n.get('mode_sent146'):
                            st.caption('Destinatarios del intento anterior: '+', '.join(n['recipients'])+'. Si se reabre, se enviará únicamente como prueba.')
                        st.caption('Próximo intento '+MAIL_MODES146[d['mode']]+': '+', '.join(d['recipients']))
                        if n.get('detail'):st.caption(n['detail'])
                        if n['state']=='Pendiente':
                            ok=st.checkbox('Confirmo enviar este aviso a los destinatarios indicados.',key='mail_confirm146_'+nid) if d['mode']=='oficial' else True
                            if st.button('Enviar aviso pendiente',type='primary',key='mail_send146_'+nid,use_container_width=True,disabled=not send_enabled or not ok):
                                st.session_state.pop('rt_feedback21',None);feedback_slot.empty()
                                try:
                                    with st.spinner('Enviando aviso…'):
                                        result=dispatch14(svc,cfg,nid,True,notice=n)
                                    mail_feedback21(result,'Correo '+MAIL_MODES146[d['mode']].lower())
                                except (RuleError,StorageError) as ex:notify21(str(ex),'warning',False);st.warning(str(ex))
                                except Exception:notify21('No se confirmó el envío. Revisa el buzón antes de repetir.','error',False);st.error('No se confirmó el envío. Revisa el buzón antes de repetir.')
                        else:
                            with st.container(key='guide41_retry_form'), st.form('mail_retry146_'+nid):
                                why=st.text_area('Sustento de reintento',max_chars=250,height=75)
                                ok=st.checkbox('Verifiqué que no se envió y autorizo un nuevo intento.')
                                if st.form_submit_button('Reabrir aviso',use_container_width=True):
                                    if ok:perform(lambda:svc.mail_event14(nid,n['revision'],'MAIL_RETRY14',{'evidence':why},True),'Aviso habilitado para nuevo intento.')
                                    else:st.warning('Verifica el envío antes de repetir.')
