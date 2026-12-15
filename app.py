"""ReproTrack V1.1 | seguimiento y gestión de personal, sin cálculo monetario.
El diario es la única fuente de verdad. No se modifica ni borra el historial.
"""
from __future__ import annotations
import calendar, datetime as dt, hashlib, hmac, json, re, secrets, sqlite3, threading, unicodedata, uuid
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
 (18,'Enviar herramienta','asistente_cg','Referencia del Excel de cálculo enviado; V1 no calcula importes.'),
 (18,'Validar herramienta','jefe_prod','Referencia de conformidad de Producción.'),
 (19,'Validar y consolidar herramientas','coordinador_cg','Referencia de consolidación y validación externa de Control de Gestión.'),
 (20,'Aprobar pago del incentivo','gg','Referencia de aprobación emitida fuera de ReproTrack.'),
 (21,'Gestionar pago del bono','gh','Referencia de confirmación de pago fuera de ReproTrack.'),
)
HEADER=['event_id','entity_id','event_type','revision','actor','role','farm','timestamp','payload_json']
CAT_HEADER=['granja','galpon']
CATALOG=[[farm,f'G-{i:02}'] for farm in FARMS for i in range(1,13)]
SHEETS={'RT1_Granjas':CAT_HEADER,'RT1_Registro':HEADER}
ITERATIONS=600_000
class RuleError(ValueError): pass
class StorageError(RuntimeError): pass

def now(): return dt.datetime.now(TZ)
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
def allow(u,farm,*roles):
    if not scope(u,farm) or u['role'] not in roles: raise RuleError('No tienes permiso para esta actividad o granja.')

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
        if not gs or len(gs)!=len(set(gs)) or any(g not in [r[1] for r in CATALOG if r[0]==farm] for g in gs): raise RuleError('Selecciona galpones válidos y sin duplicados.')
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
        if i>=len(STEPS) or p['step']!=i or role!=STEPS[i][2]: raise RuleError('Actividad fuera de secuencia o responsable incorrecto.')
        if kind=='COMPLETE':
            pr['done'].append({'step':i,'actor':e['actor'],'role':role,'at':e['timestamp'],'evidence':evidence}); pr['observation']=None
            if len(pr['done'])==len(STEPS): pr['status']='Pagado registrado'
        else: pr['observation']={'step':i,'actor':e['actor'],'at':e['timestamp'],'evidence':evidence}
    elif kind=='REOPEN':
        if role!='coordinador_cg' or not isinstance(p['step'],int) or not 0<=p['step']<i: raise RuleError('Solo Coordinación puede devolver una actividad ya realizada.')
        pr['done']=pr['done'][:p['step']]; pr['observation']={'step':p['step'],'actor':e['actor'],'at':e['timestamp'],'evidence':evidence}
    elif kind in ('CANCEL','NOT_APPLICABLE'):
        if role!='coordinador_cg' or i>=8: raise RuleError('Solo Coordinación puede cerrar sin pago antes de la aprobación registrada.')
        pr['status']='Cancelado' if kind=='CANCEL' else 'No aplica'; pr['closure']={'actor':e['actor'],'at':e['timestamp'],'evidence':evidence}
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
            c.execute('BEGIN IMMEDIATE'); ev=[json.loads(r[0]) for r in c.execute('SELECT body FROM events ORDER BY seq')]; s=replay(ev); e=builder(s); apply(s,e)
            c.execute('INSERT INTO events(id,body) VALUES (?,?)',(e['event_id'],json.dumps(e,ensure_ascii=False))); return e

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
    def events(self):
        if not self.initialized(): raise StorageError('Base RT1 aún no inicializada.')
        result=self.book.values_batch_get(["'RT1_Granjas'","'RT1_Registro'"],params={'valueRenderOption':'UNFORMATTED_VALUE'}).get('valueRanges',[])
        if len(result)!=2: raise StorageError('Lectura incompleta de Sheets.')
        if result[0].get('values',[])!=[CAT_HEADER]+CATALOG: raise StorageError('Catálogo RT1 modificado. No se permiten escrituras.')
        return read_rows(result[1].get('values',[]))
    def commit(self,builder):
        with self.lock:
            s=replay(self.events()); e=builder(s); apply(s,e)
            sid=self.sheets()['RT1_Registro'].id
            try:
                self.book.batch_update({'requests':[{'appendCells':{'sheetId':sid,'rows':[self.cells(row_of(e))],'fields':'userEnteredValue'}}]})
            except Exception as exc:
                # No repetir ciegamente: la API puede haber confirmado sin devolver respuesta.
                try:
                    events=self.events(); replay(events)
                    if any(x==e for x in events): return e
                except Exception: pass
                raise StorageError('No se confirmó la escritura. Actualiza la vista antes de volver a intentar; no se reenvió automáticamente.') from exc
            confirmed=self.events(); replay(confirmed)
            if not any(x==e for x in confirmed): raise StorageError('No se pudo verificar la escritura. Actualiza la vista.')
            return e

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


# ---------- V1.1: personal, plantillas y asistencia (sin importes) ----------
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

def parse_payroll(blob):
    w=open_xlsx(blob); issues=[]; rows=[]; periods=set(); all_codes=Counter(); total=0
    try:
        if 'BD' not in w.sheetnames:raise RuleError('La planilla debe contener la pestaña BD.')
        sh=w['BD']; it=sh.iter_rows(); head=next(it,()); names=[norm(c.value) for c in head]
        aliases={'dni':('DNI','CODIGO TRABAJADOR'),'name':('NOMBRE TRABAJADOR','NOMBRE_TRABAJADOR'),'area':('AREA',),'section':('SECCION',),'role':('CARGO',),'site':('SEDE',),'start':('FECHA_INGRESO_EMPRESA','FECHA INGRESO EMPRESA'),'end':('FECHA_CESE','FECHA CESE'),'absences':('_DIAS FALTAS','DIAS FALTAS'),'period':('MESANO','MES ANO')}
        idx={}
        for k,choices in aliases.items():
            found=[i for i,n in enumerate(names) if n in choices]
            if len(found)!=1:raise RuleError('Columna ausente o ambigua: '+choices[0])
            idx[k]=found[0]
        for n,cells in enumerate(it,2):
            if n>50000:raise RuleError('La hoja excede 50 mil filas.')
            if not any(c.value is not None for c in cells):continue
            total+=1
            val=lambda k:cells[idx[k]].value
            cell=cells[idx['dni']]; candidate='REPRODUCTOR' in norm(val('area')) or 'REPRODUCTOR' in norm(val('section'))
            try:code=dni(cell.value,getattr(cell,'number_format',''))
            except RuleError as ex:
                if candidate:issues.append(f'Fila {n}: {ex}')
                continue
            all_codes[code]+=1
            if not candidate:continue
            try:
                period=month_field(val('period'));periods.add(period)
                start=date_field(val('start'));end=date_field(val('end'))
                if start and end and end<start:raise RuleError('Cese anterior al ingreso.')
                a=val('absences'); a=None if a is None or a=='' else numeric(a,'Faltas planilla',31)
                rows.append({'dni':code,'name':clean(val('name'),'Nombre',150),'role':clean(val('role'),'Cargo',100),'area':clean(val('area'),'Área',100),'section':text(val('section'))[:100],'site':clean(val('site'),'Sede',100),'start':start,'end':end,'absences':a})
            except RuleError as ex:issues.append(f'Fila {n}: {ex}')
        duplicated={r['dni'] for r in rows if all_codes[r['dni']]>1}
        if duplicated:issues.append(f'{len(duplicated)} códigos de candidatos aparecen repetidos en la planilla. Corregir origen antes de importar.')
        if len(periods)!=1:issues.append('La selección debe pertenecer a un solo periodo válido.')
        if not rows:issues.append('No se encontraron registros de Reproductoras por área o sección.')
        return {'period':next(iter(periods)) if len(periods)==1 else '', 'rows':sorted(rows,key=lambda r:r['dni']),'issues':issues,'total':total,'digest':hashlib.sha256(blob).hexdigest()}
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
    if not rows or len(rows)>500:raise RuleError('Registra entre 1 y 500 participaciones.')
    master=master_index(s,period); seen=set();out=[];errors=[]
    for i,r in enumerate(rows,2):
        try:
            code=dni(r.get('dni'),known=master);person=master.get(code)
            if not person:raise RuleError('DNI no encontrado en el maestro seleccionado.')
            lot=r.get('lot');galpon=r.get('galpon');role=r.get('role')
            if lot not in pr['lots'] or galpon not in s['lots'][lot]['galpones']:raise RuleError('Lote o galpón no pertenece al expediente.')
            if role not in BONUS_ROLES:raise RuleError('Cargo de bono no reconocido; selecciona uno oficial.')
            if pr['type']!='Levante' and role in ('GRADING','VACUNADORES'):raise RuleError('Cargo sin criterio de producción confirmado.')
            pct=numeric(r.get('pct'),'Participación %',100)
            if pct<=0:raise RuleError('Participación debe ser mayor que cero.')
            key=(code,lot,galpon)
            if key in seen:raise RuleError('Asignación DNI / lote / galpón duplicada.')
            seen.add(key)
            out.append({'dni':code,'name':person['name'],'payroll_role':person['role'],'role':role,'lot':lot,'galpon':galpon,'pct':pct})
        except (RuleError,TypeError) as ex:errors.append(f'Fila {i}: {ex}')
    # El factor se aplica por lote; no permitir que varias asignaciones sumen >100% del mismo DNI/lote.
    totals={};roles={}
    for r in out:
        k=(r['dni'],r['lot']);totals[k]=totals.get(k,Decimal(0))+Decimal(str(r['pct']));roles.setdefault(k,set()).add(r['role'])
    if any(x>100 for x in totals.values()):errors.append('La participación acumulada de un DNI en un mismo lote supera 100%.')
    if any(len(x)>1 for x in roles.values()):errors.append('Un DNI tiene distintos cargos de bono en el mismo lote; revisar.')
    if errors:raise RuleError('\n'.join(errors[:20])+(' …' if len(errors)>20 else ''))
    return out

def validate_attendance(s,pr,rows,start,end):
    month_range(start,end)
    source=pr.get('participants')
    if not source:raise RuleError('No hay participantes V1.1. Coordinación debe devolver la etapa de participantes.')
    expected={(r['dni'],r['lot']) for r in source['rows']};seen=set();out=[]
    for i,r in enumerate(rows,2):
        code=dni(r.get('dni'),known={k[0] for k in expected});key=(code,r.get('lot'))
        if key not in expected or key in seen:raise RuleError(f'Fila {i}: DNI/lote ajeno o duplicado.')
        seen.add(key); f=numeric(r.get('faltas'),'Faltas computables',744,True);suggest,refs=suggested_absences(s,code,start,end);note=text(r.get('note'))
        if len(note)>250:raise RuleError('Sustento máximo 250 caracteres.')
        if (suggest is None or f!=suggest) and not note:raise RuleError(f'Fila {i}: sustenta la falta de histórico o diferencia frente a planilla.')
        out.append({'dni':code,'lot':key[1],'faltas':f,'note':note,'suggested':suggest,'payroll_revisions':refs})
    if seen!=expected:raise RuleError('Faltan participantes del expediente. No se aceptan registros parciales.')
    return out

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
        if not pr or step not in (2,3):raise RuleError('Datos fuera de etapa.')
        if step==2:
            period=data['period'];version=master_latest(s,period)
            if data['master_revision']!=version['revision']:raise RuleError('La planilla cambió; actualiza participantes.')
            if validate_participants(s,pr,data['rows'],period)!=data['rows']:raise RuleError('Participantes inconsistentes.')
        else:
            if data['participant_revision']!=pr.get('participants',{}).get('revision'):raise RuleError('Participantes cambiaron.')
            if validate_attendance(s,pr,data['rows'],data['start'],data['end'])!=data['rows']:raise RuleError('Asistencia inconsistente.')
    _apply_v10(s,e)
    if pr and kind=='COMPLETE' and data is not None:
        pr['participants' if step==2 else 'attendance']={**data,'revision':e['revision']}
    if pr and kind=='REOPEN':
        if step<=2:pr.pop('participants',None)
        if step<=3:pr.pop('attendance',None)

_ServiceV10=Service
class Service(_ServiceV10):
    def import_payroll(self,parsed,expected,replace=False):
        if self.user['role'] not in PERSONAL_ROLES or self.user['farm']!='Todas':raise RuleError('Solo Gestión Humana, Coordinación o administración global pueden importar.')
        if parsed['issues']:raise RuleError('Corrige las observaciones de la planilla.')
        def build(s):
            vs=s.get('payrolls',{}).get(parsed['period'],[])
            if len(vs)!=expected or (vs and not replace):raise RuleError('Confirma la nueva versión y actualiza la vista.')
            return checked_event('PAYROLL_IMPORT','PLAN-'+parsed['period'],expected+1,self.user,'Todas',{k:parsed[k] for k in ('period','rows','digest')})
        return self.store.commit(build)
    def change(self,pid,expected,kind,evidence,step=None):
        if kind=='COMPLETE':
            # Check inside the commit, avoiding a race and preventing manual bypass.
            def build(s):
                pr=s['processes'].get(pid)
                if not pr or pr['revision']!=expected:raise RuleError('Expediente desactualizado.')
                i=len(pr['done'])
                if i in (2,3):raise RuleError('Completa el formato validado en ReproTrack.')
                if i>=9:raise RuleError('Expediente cerrado.')
                allow(self.user,pr['farm'],STEPS[i][2]);return event(kind,pid,expected+1,self.user,pr['farm'],{'step':i,'evidence':clean(evidence,'Sustento',500)})
            return self.store.commit(build)
        return super().change(pid,expected,kind,evidence,step)
    def submit_participants(self,pid,expected,period,master_revision,rows):
        def build(s):
            pr=checked_process(s,pid,expected,2,self.user);version=master_latest(s,period)
            if version['revision']!=master_revision:raise RuleError('La planilla cambió; descarga un formato actualizado.')
            data={'period':period,'master_revision':master_revision,'rows':validate_participants(s,pr,rows,period)}
            return checked_event('COMPLETE',pid,expected+1,self.user,pr['farm'],{'step':2,'evidence':'Participantes registrados y validados en ReproTrack V1.1.','data':data})
        return self.store.commit(build)
    def submit_attendance(self,pid,expected,start,end,rows):
        def build(s):
            pr=checked_process(s,pid,expected,3,self.user); out=validate_attendance(s,pr,rows,start,end)
            data={'start':start,'end':end,'participant_revision':pr['participants']['revision'],'rows':out}
            return checked_event('COMPLETE',pid,expected+1,self.user,pr['farm'],{'step':3,'evidence':'Asistencia confirmada por Gestión Humana en ReproTrack V1.1.','data':data})
        return self.store.commit(build)

def checked_event(*args):
    e=event(*args)
    if len(e['payload_json'].encode('utf-16-le'))//2>45000:raise RuleError('Registro supera el límite seguro de una celda de Sheets. Solicita una ampliación del almacenamiento; no se guardaron datos parciales.')
    return e

def checked_process(s,pid,expected,step,user):
    pr=s['processes'].get(pid)
    if not pr or pr['revision']!=expected or pr['status']!='En gestión' or len(pr['done'])!=step:raise RuleError('Expediente cambió o actividad no habilitada.')
    allow(user,pr['farm'],STEPS[step][2]);return pr

P_HEADERS=['DNI','NOMBRE','CARGO PLANILLA','CARGO BONO','LOTE','GALPON','PARTICIPACION %']
A_HEADERS=['DNI','NOMBRE','LOTE','FALTAS SUGERIDAS','FALTAS COMPUTABLES','SUSTENTO']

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
        saved={(r['dni'],r['lot']):r for r in pr.get('attendance',{}).get('rows',[])} if filled else {}
        for (code,lot),name in sorted(names.items()):
            suggestion,_=suggested_absences(s,code,start,end);r=saved.get((code,lot),{});sh.append([code,name,s['lots'][lot]['code'],r.get('suggested',suggestion),r.get('faltas',suggestion),r.get('note','')])
        dv=DataValidation(type='whole',operator='between',formula1=0,formula2=744);dv.showErrorMessage=True;sh.add_data_validation(dv);dv.add('E2:E501')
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
        it=w[kind].iter_rows();head=[c.value for c in next(it,())];expected=P_HEADERS if kind=='Participantes' else A_HEADERS
        if head!=expected:raise RuleError('Encabezados modificados.')
        lookup={s['lots'][k]['code']:k for k in pr['lots']};out=[];known=master_index(s,period) if kind=='Participantes' else {r['dni'] for r in pr['participants']['rows']}
        for i,cells in enumerate(it,2):
            if i>1000:raise RuleError('Formato demasiado extenso.')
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


if __name__ == "__main__" and sys.argv[1:] == ["--crear-usuario"]:
    crear_usuario_cli()
elif __name__ == "__main__":
    import datetime as dt
    import html, os, threading, time
    from pathlib import Path
    import streamlit as st

    st.set_page_config(page_title='ReproTrack | Don Pollo',page_icon='🐔',layout='wide',initial_sidebar_state='expanded')
    st.markdown('''<style>
    :root{--blue:#094780;--orange:#ed701b;--line:#dce6ee;--soft:#f4f8fb;--muted:#56718a}
    [data-testid="stAppViewContainer"],[data-testid="stMain"],[data-testid="stHeader"]{background:#fff;color:var(--blue);color-scheme:light}
    [data-testid="stMainBlockContainer"]{max-width:1420px;padding:4.5rem clamp(1.2rem,3vw,3rem) 2rem!important}
    [data-testid="stSidebar"]{background:#fff;border-right:1px solid var(--line);color:var(--blue);color-scheme:light}
    [data-testid="stSidebar"] .stButton button{border:1px solid transparent;border-radius:9px;text-align:left;justify-content:flex-start;color:var(--blue);background:white;min-height:2.65rem}
    [data-testid="stSidebar"] .stButton button[kind="primary"]{background:var(--soft);border-color:var(--line);box-shadow:inset 3px 0 var(--orange);color:var(--blue)}
    [data-testid="stSidebar"] .stButton button:hover{background:var(--soft);border-color:var(--line)}
    .brand{display:flex;align-items:center;gap:11px;margin:6px 0 18px}.mark{display:grid;place-items:center;width:44px;height:44px;background:#eef4f9;border:1px solid var(--line);border-radius:13px;flex:none}.mark svg{width:29px;height:29px}.brand strong{font-size:1.34rem;letter-spacing:-.045em;color:var(--blue)}.brand small{display:block;font-size:.64rem;letter-spacing:.07em;color:var(--muted);font-weight:700}
    .context{display:flex;justify-content:space-between;gap:12px;flex-wrap:wrap;border-bottom:1px solid var(--line);padding:8px 0 13px;font-size:.75rem;font-weight:700;color:var(--muted)}.dot{color:var(--orange)}
    .hero h1{font-size:clamp(1.75rem,2.8vw,2.4rem);color:var(--blue);letter-spacing:-.045em;font-weight:750;padding:0;margin:8px 0}.hero p{color:var(--muted);font-size:.94rem;margin:0 0 8px}
    [data-testid="stMetric"]{border:1px solid var(--line);border-radius:14px;padding:16px 20px;border-top:3px solid var(--blue);box-shadow:0 4px 14px #0947800b;min-height:103px}[data-testid="stMetricValue"]{color:var(--blue);font-weight:720;letter-spacing:-.04em}[data-testid="stMetricLabel"] p{color:var(--muted);font-size:.84rem}
    [data-testid="stMain"] button[kind="primary"],[data-testid="stMain"] button[data-testid="stBaseButton-primary"]{background:var(--blue);border-color:var(--blue);color:white}.stButton button,.stFormSubmitButton button,.stDownloadButton button{border-radius:9px;font-weight:620;min-height:2.6rem}
    h2,h3,[data-testid="stWidgetLabel"] p{color:var(--blue)}[data-testid="stCaptionContainer"]{color:var(--muted)}[data-testid="stVerticalBlockBorderWrapper"]{border-color:var(--line);border-radius:14px}
    .flow{display:grid;grid-template-columns:repeat(9,minmax(105px,1fr));gap:6px;overflow-x:auto;padding:4px 0 10px}.tile{border:1px solid var(--line);border-top:3px solid #ccd8e3;border-radius:9px;padding:10px 9px;background:#fff;min-height:140px}.tile.done{border-top-color:#18814c;background:#f5fbf7}.tile.active{border-top-color:var(--orange);background:#fff9f3}.tile.late{border-top-color:#ba3b39;background:#fff8f8}.tile.observe{border-top-color:#b87a1b;background:#fff9ed}.tile b{display:block;font-size:.78rem;color:var(--blue);line-height:1.35;margin:8px 0}.tile small{display:block;color:var(--muted);font-size:.68rem;line-height:1.35}.tile .day{font-weight:700;font-size:.71rem;color:var(--blue)}.tile .state{font-size:.71rem;font-weight:700;margin-top:8px}.done .state{color:#18814c}.late .state{color:#ba3b39}.active .state{color:#a54b00}
    .galpon{border:1px solid var(--line);border-radius:11px;padding:12px;min-height:112px;background:var(--soft)}.galpon b{font-size:1rem;color:var(--blue)}.galpon p{font-size:.78rem;color:var(--muted);margin:5px 0;overflow-wrap:anywhere}.galpon .n{font-size:.68rem;font-weight:700;color:var(--blue);letter-spacing:.03em}.footer{border-top:1px solid var(--line);margin-top:24px;padding-top:13px;color:var(--muted);font-size:.72rem}
    @media(max-width:800px){[data-testid="stMainBlockContainer"]{padding:3.7rem 1rem 1.5rem!important}.flow{grid-template-columns:repeat(9,130px)}}
    </style>''',unsafe_allow_html=True)

    def esc(v): return html.escape(str(v))
    def brand():
        st.markdown('''<div class="brand"><div class="mark"><svg viewBox="0 0 32 32" fill="none"><rect x="4" y="5" width="24" height="22" rx="5" stroke="#094780" stroke-width="2"/><path d="M9 16l5 5 9-10" stroke="#ed701b" stroke-width="3" stroke-linecap="round" stroke-linejoin="round"/><path d="M10 5v4m12-4v4" stroke="#094780" stroke-width="2" stroke-linecap="round"/></svg></div><div><strong>ReproTrack</strong><small>CONTROL DE GESTIÓN · GDP</small></div></div>''',unsafe_allow_html=True)
    def hero(title,sub): st.markdown(f'<div class="hero"><h1>{esc(title)}</h1><p>{esc(sub)}</p></div>',unsafe_allow_html=True)

    DEMO=os.getenv('REPROTRACK_DEMO','').strip()=='1'
    @st.cache_resource(show_spinner=False)
    def demo_store():
        path=Path(os.getenv('REPROTRACK_DEMO_DB',str(Path(__file__).parent/'reprotrack_demo.sqlite3'))); path.parent.mkdir(parents=True,exist_ok=True); return SQLiteStore(path)
    @st.cache_resource(show_spinner=False)
    def shared_lock(): return threading.RLock()
    @st.cache_resource(show_spinner=False)
    def google_store():
        import gspread
        from google.oauth2.service_account import Credentials
        cfg=dict(st.secrets['gcp_service_account']); sid=text(st.secrets['SPREADSHEET_ID'])
        if not sid: raise RuntimeError('SPREADSHEET_ID vacío.')
        credentials=Credentials.from_service_account_info(cfg,scopes=['https://www.googleapis.com/auth/spreadsheets'])
        return SheetsStore(gspread.authorize(credentials).open_by_key(sid),shared_lock())
    @st.cache_resource(show_spinner=False)
    def login_attempts(): return threading.Lock(),{}

    def authenticate(users,login,password):
        lock,attempts=login_attempts(); login=text(login).lower(); u=users.get(login); key=login if u else '__unknown__'
        with lock:
            n,until,last=attempts.get(key,(0,0,0)); tick=time.monotonic()
            if tick<until: return None
            if tick-last>600:n=0
            if verify_password(password,u['password_hash'] if u else '0'*32+':'+'0'*64) and u:
                attempts.pop(key,None);return {'login':login,'fingerprint':fingerprint(u),'last':tick}
            n+=1;attempts[key]=(n,tick+30 if n>=5 else 0,tick);return None

    def clear_session():
        for k in list(st.session_state): del st.session_state[k]

    def gate():
        if DEMO:
            with st.sidebar:
                st.warning('PRÁCTICA LOCAL · Sin conexión a Google')
                role=st.selectbox('Simular responsable',list(ROLES),format_func=ROLES.get,key='demo_role')
                farm=st.selectbox('Ámbito de práctica',['Todas',*FARMS],key='demo_farm') if role!='admin' else 'Todas'
            return {'login':'demo_'+role,'name':'Usuario de práctica','role':role,'farm':farm}
        try: users=load_users(st.secrets['reprotrack_auth']['users'])
        except Exception:
            hero('ReproTrack','Acceso corporativo');st.error('Falta configurar usuarios válidos en Secrets. Genera un usuario con python app.py --crear-usuario. No existe acceso anónimo.');st.stop()
        state=st.session_state.get('rt_identity',{}); user=users.get(state.get('login'))
        if user and state.get('fingerprint')==fingerprint(user) and time.monotonic()-state.get('last',0)<1800:
            state['last']=time.monotonic();return user
        if state: clear_session()
        a,b,c=st.columns([1,1.4,1]);
        with b:
            brand();hero('Bienvenido','Gestión de bonos de reproductoras');
            with st.form('login',clear_on_submit=True):
                login=st.text_input('Usuario');pwd=st.text_input('Contraseña',type='password');submit=st.form_submit_button('Ingresar',type='primary',use_container_width=True)
            if submit:
                ident=authenticate(users,login,pwd)
                if ident: st.session_state.rt_identity=ident;st.rerun()
                else: st.error('No se pudo ingresar. Verifica tus datos o inténtalo más tarde.')
        st.stop()

    with st.sidebar: brand()
    u=gate()
    try:
        store=demo_store() if DEMO else google_store()
        if not DEMO and not store.initialized():
            hero('Primera instalación','Crea únicamente las hojas RT1_Granjas y RT1_Registro.')
            st.info('No se cambiarán las hojas de IncubaTrack. Utiliza primero un libro de prueba privado.')
            if u['role']=='admin':
                confirm=st.checkbox('Confirmo que este es el libro autorizado y que sus permisos son adecuados.')
                if st.button('Inicializar ReproTrack',disabled=not confirm,type='primary'):
                    store.initialize();st.rerun()
            else: st.warning('Un administrador debe inicializar la base.')
            if st.button('Cerrar sesión'):clear_session();st.rerun()
            st.stop()
        svc=Service(store,u);state=svc.state()
    except Exception as ex:
        hero('No se pudo abrir la base','La aplicación no continuará con datos parciales ni guardará datos en otro destino.')
        st.error(str(ex) if isinstance(ex,(RuleError,StorageError)) else 'Revisa Secrets, conectividad y permisos del libro. No se mostraron detalles sensibles.')
        if st.button('Reintentar'):st.rerun()
        if not DEMO and st.button('Cerrar sesión'):clear_session();st.rerun()
        st.stop()

    lots={k:v for k,v in state['lots'].items() if scope(u,v['farm'])}; processes={k:v for k,v in state['processes'].items() if scope(u,v['farm'])}
    farms=[f for f in FARMS if scope(u,f)]; can_create=u['role'] in ('admin','asistente_prod','asistente_cg')
    NAV=['Centro de gestión','Flujo de bonos','Granjas y lotes','Expedientes','Histórico y auditoría','Más herramientas']
    if u['role'] in PERSONAL_ROLES and u['farm']=='Todas':NAV.insert(4,'Maestro de personal')
    with st.sidebar:
        st.caption('GESTIÓN OPERATIVA')
        if st.session_state.get('rt_nav') not in NAV:st.session_state.rt_nav=NAV[0]
        for p in NAV:
            if st.button(p,key='nav_'+p,use_container_width=True,type='primary' if st.session_state.rt_nav==p else 'secondary'):
                st.session_state.rt_nav=p;st.rerun()
        st.divider();st.markdown('**'+esc(u['name'])+'**');st.caption(ROLES[u['role']]+' · '+u['farm'])
        if not DEMO and st.button('Cerrar sesión',use_container_width=True):clear_session();st.rerun()
        st.caption('REPROTRACK V1.1 · GDP')

    st.markdown(f'<div class="context"><span>GRUPO DON POLLO &nbsp; / &nbsp; REPRODUCTORAS</span><span><span class="dot">●</span> {"PRÁCTICA LOCAL" if DEMO else "GOOGLE SHEETS · Lectura actual"} &nbsp; | &nbsp; {now():%d/%m/%Y %H:%M}</span></div>',unsafe_allow_html=True)
    if st.session_state.get('rt_flash'):st.success(st.session_state.pop('rt_flash'))
    def perform(fn,message):
        try:fn();st.session_state.rt_flash=message;st.rerun()
        except (RuleError,StorageError) as ex:st.error(str(ex))
        except Exception:st.error('Operación no confirmada. Actualiza la vista y revisa antes de volver a intentar.')

    def status(p):return display_status(p)
    def labels(p):return ', '.join(lots[k]['code'] for k in p['lots'])
    def nextstep(p):return STEPS[len(p['done'])][1] if p['status']=='En gestión' else '—'
    def go(p):
        st.session_state.rt_selected=p['id'];st.session_state.rt_nav='Expedientes'
        for k in ('exp_period','exp_farm','exp_type','exp_select'):st.session_state.pop(k,None)
        st.rerun()
    def filter_processes(prefix,all_period=False):
        current=date_today().strftime('%Y-%m'); options=sorted({current,*[p['period'] for p in processes.values()]},reverse=True)
        a,b,c=st.columns(3)
        period=a.selectbox('Periodo',['Todos',*options] if all_period else options,index=0 if all_period else options.index(current),key=prefix+'_period')
        farm=b.selectbox('Granja',['Todas',*farms],key=prefix+'_farm'); typ=c.selectbox('Tipo de bono',['Todos',*TYPES],key=prefix+'_type')
        return sorted([p for p in processes.values() if (period=='Todos' or p['period']==period) and (farm=='Todas' or p['farm']==farm) and (typ=='Todos' or p['type']==typ)],key=lambda p:(p['period'],p['created']),reverse=True)

    def timeline(p):
        done=len(p['done']); chunks=[]
        for i,(day,name,role,_) in enumerate(STEPS):
            if i<done: style,mark='done','✓ Realizado'
            elif p['status']!='En gestión':style,mark='','Cerrado'
            elif i>done:style,mark='','Pendiente'
            elif p['observation']:style,mark='observe','Observado'
            elif date_today()>due(p['period'],i):style,mark='late','Vencido'
            else:style,mark='active','Por realizar'
            chunks.append(f'<div class="tile {style}"><div class="day">{i+1:02} · DÍA {day}</div><b>{esc(name)}</b><small>{esc(ROLES[role])}</small><div class="state">{mark}</div></div>')
        st.markdown('<div class="flow">'+''.join(chunks)+'</div>',unsafe_allow_html=True)

    def cards(ps):
        if not ps:st.info('No hay expedientes en esta selección. Registra los lotes y crea un expediente para comenzar.');return
        for p in ps:
            with st.container(border=True):
                a,b,c=st.columns([3,2,1]);a.markdown(f"**{p['farm']} · {p['type']}**");a.caption('Lotes: '+labels(p)+' · '+p['period']+' · '+p['id']);b.markdown('**'+status(p)+'**');b.caption(nextstep(p));c.markdown(f"**{len(p['done'])}/9**");c.progress(len(p['done'])/9)
                if st.button('Abrir expediente',key='open_'+p['id']):go(p)

    def create_process_ui():
        if not can_create:return
        with st.expander('＋ Nuevo expediente de bono',expanded=not bool(processes)):
            farm=st.selectbox('Granja del expediente',farms,key='new_pr_farm'); eligible={k:v for k,v in lots.items() if v['farm']==farm}
            if not eligible:st.info('Primero registra un lote en Granjas y lotes.');return
            with st.form('create_process',clear_on_submit=False):
                a,b=st.columns(2); year=a.number_input('Año',min_value=2000,max_value=2099,value=date_today().year,step=1);month=b.selectbox('Mes',list(range(1,13)),index=date_today().month-1,format_func=lambda m:f'{m:02}')
                typ=st.selectbox('Tipo de bono',TYPES);ls=st.multiselect('Lotes incluidos',list(eligible),format_func=lambda k:eligible[k]['code']+' · '+', '.join(eligible[k]['galpones']));note=st.text_area('Comentario inicial (opcional)',max_chars=500)
                if st.form_submit_button('Crear expediente',type='primary'):perform(lambda:svc.create_process(farm,f'{year:04}-{month:02}',typ,ls,note),'Expediente creado. Ya está disponible para el responsable del cierre.')

    def personal_enabled():
        return DEMO or st.secrets.get('REPROTRACK_PERSONAL_DATA_ENABLED',False) is True

    def personal_table(rows):
        return [{'DNI':r['dni'],'Nombre':r['name'],'Cargo planilla':r['role'],'Área':r['area'],'Sección':r['section'],'Sede':r['site'],'Ingreso':r['start'],'Cese':r['end'],'Faltas planilla':r['absences']} for r in rows]

    def show_personal():
        hero('Maestro de personal','Carga la planilla habitual de Gestión Humana · sin formatos adicionales.')
        if not personal_enabled():st.warning('Almacenamiento de datos personales deshabilitado. El administrador debe verificar permisos del libro privado y activar REPROTRACK_PERSONAL_DATA_ENABLED en Secrets.');return
        if u['role'] not in PERSONAL_ROLES or u['farm']!='Todas':st.info('Solo Gestión Humana, Coordinación y administración global pueden consultar este maestro.');return
        payrolls=state.get('payrolls',{});periods=sorted(payrolls,reverse=True)
        a,b,c=st.columns(3);a.metric('Periodos importados',len(periods));b.metric('Personal del último periodo',len(payrolls[periods[0]][-1]['rows']) if periods else 0);c.metric('Versiones guardadas',sum(len(v) for v in payrolls.values()))
        with st.container(border=True):
            st.subheader('Actualizar planilla mensual');st.caption('Pestaña BD. Se importan exclusivamente personas vinculadas a Reproductoras por área o sección. No se guardan las demás columnas ni el Excel original.')
            upload=st.file_uploader('Planilla de Gestión Humana (.xlsx)',type=['xlsx'],key='master_upload')
            if upload:
                try:
                    parsed=parse_payroll(upload.getvalue());a,b,c=st.columns(3);a.metric('Filas leídas',parsed['total']);b.metric('Candidatos',len(parsed['rows']));c.metric('Observaciones',len(parsed['issues']));st.caption('Periodo detectado: '+(parsed['period'] or 'No válido'))
                    if parsed['issues']:st.error('\n'.join(parsed['issues'][:30]))
                    else:
                        st.dataframe(personal_table(parsed['rows']),hide_index=True,use_container_width=True)
                        vs=payrolls.get(parsed['period'],[]);duplicate=any(v['digest']==parsed['digest'] or v['content']==payroll_digest(parsed['rows']) for v in vs)
                        if duplicate:st.info('Esta planilla ya está registrada; no se volverá a guardar.')
                        else:
                            identity=st.checkbox('Confirmo que CODIGO TRABAJADOR corresponde al DNI oficial y que esta es la planilla autorizada.',key='id_confirm_'+parsed['digest'][:12]);replace=st.checkbox('Guardar como nueva versión del periodo (conserva el histórico y no altera expedientes anteriores).',key='replace_'+parsed['digest'][:12]) if vs else False
                            if st.button('Guardar planilla en la memoria',type='primary',disabled=not identity or (bool(vs) and not replace)):perform(lambda:svc.import_payroll(parsed,len(vs),replace),'Planilla importada. Disponible para participantes y asistencia.')
                except RuleError as ex:st.error(str(ex))
        if periods:
            st.subheader('Consultar histórico');period=st.selectbox('Periodo de planilla',periods,key='master_period');vs=payrolls[period];v=st.selectbox('Versión',[x['revision'] for x in reversed(vs)],key='master_version_'+period);source=vs[v-1];st.caption('Importado por '+source['actor']+' · '+source['at']);query=norm(st.text_input('Buscar DNI, nombre o cargo',key='master_query'))
            rows=[r for r in source['rows'] if not query or query in norm(' '.join([r['dni'],r['name'],r['role']]))];st.dataframe(personal_table(rows),hide_index=True,use_container_width=True)
            st.subheader('Equivalencias de cargo');st.caption('Sugerencias no económicas. El supervisor debe confirmar el cargo de bono por asignación. No se asignan factores monetarios en V1.1.')
            st.dataframe([{'Cargo planilla':r,'Sugerencia':ROLE_SUGGEST.get(norm(r),'Por homologar')} for r in sorted({r['role'] for r in source['rows']})],hide_index=True,use_container_width=True)

    def personal_summary(p):
        if not personal_enabled():return
        if u['role'] not in ('admin','gh','supervisor','asistente_cg','coordinador_cg','jefe_prod','gg'):return
        if p.get('participants'):
            source=p['participants'];rows=source['rows'];st.subheader('Participantes confirmados');a,b,c=st.columns(3);a.metric('Personas',len({r['dni'] for r in rows}));b.metric('Asignaciones',len(rows));c.metric('Planilla fuente',source['period']);st.caption('Versión de planilla '+str(source['master_revision'])+' · datos congelados al confirmar.')
            with st.expander('Ver participantes y descargar Excel'):
                st.dataframe([{'DNI':r['dni'],'Nombre':r['name'],'Cargo planilla':r['payroll_role'],'Cargo bono':r['role'],'Lote':lots[r['lot']]['code'],'Galpón':r['galpon'],'Participación %':r['pct']} for r in rows],hide_index=True,use_container_width=True)
                st.download_button('Descargar participantes confirmados',xlsx_template('Participantes',p,state,period=source['period'],filled=True),file_name=f'{p["id"]}_Participantes_confirmados.xlsx',mime='application/vnd.openxmlformats-officedocument.spreadsheetml.sheet',key='export_p_'+p['id'])
        if p.get('attendance'):
            source=p['attendance'];st.subheader('Asistencia confirmada');st.caption(f"Evaluación: {source['start']} a {source['end']} · {len(source['rows'])} registros DNI/lote")
            with st.expander('Ver asistencia y descargar Excel'):
                st.dataframe([{'DNI':r['dni'],'Lote':lots[r['lot']]['code'],'Faltas sugeridas':r['suggested'],'Faltas confirmadas':r['faltas'],'Sustento':r['note']} for r in source['rows']],hide_index=True,use_container_width=True)
                st.download_button('Descargar asistencia confirmada',xlsx_template('Asistencia',p,state,start=source['start'],end=source['end'],filled=True),file_name=f'{p["id"]}_Asistencia_confirmada.xlsx',mime='application/vnd.openxmlformats-officedocument.spreadsheetml.sheet',key='export_a_'+p['id'])

    def structured_step(p,i):
        if not personal_enabled():st.warning('El administrador debe habilitar el almacenamiento de datos personales antes de continuar.');return
        key=p['id']+'_'+str(p['revision']);periods=sorted(state.get('payrolls',{}),reverse=True)
        if i==2:
            if not periods:st.info('Gestión Humana debe importar la planilla mensual en Maestro de personal.');return
            period=st.selectbox('Planilla de referencia',periods,index=periods.index(p['period']) if p['period'] in periods else 0,key='part_period_'+key);v=master_latest(state,period);st.caption(f"{len(v['rows'])} candidatos · versión {v['revision']} · la planilla no identifica granja o galpón, confirma cada asignación.")
            st.info('Descarga el Excel. Completa DNI, cargo de bono, lote, galpón y participación (0 a 100; ejemplo 75). El nombre y cargo de planilla se obtienen del maestro. El formato incluye las referencias y el listado de personal candidato.')
            st.download_button('01 · Descargar formato de participantes',xlsx_template('Participantes',p,state,period=period),file_name=f'{p["id"]}_01_Participantes.xlsx',mime='application/vnd.openxmlformats-officedocument.spreadsheetml.sheet',key='dpart_'+key)
            upload=st.file_uploader('02 · Subir participantes completados',type=['xlsx'],key='upart_'+key+'_'+period+'_'+str(v['revision']))
            if upload:
                try:
                    rows=parse_template(upload.getvalue(),'Participantes',p,state,period=period);valid=validate_participants(state,p,rows,period);st.success(f'{len(valid)} asignaciones válidas · {len({r["dni"] for r in valid})} personas')
                    st.dataframe([{'DNI':r['dni'],'Nombre':r['name'],'Cargo bono':r['role'],'Lote':lots[r['lot']]['code'],'Galpón':r['galpon'],'Participación %':r['pct']} for r in valid],hide_index=True,use_container_width=True)
                    confirmed=st.checkbox('Confirmo la asignación, participación y cargo de bono de cada trabajador, incluidos ingresos o ceses relevantes.',key='cp_'+key+'_'+hashlib.sha256(upload.getvalue()).hexdigest()[:12])
                    if st.button('03 · Confirmar participantes',type='primary',disabled=not confirmed,key='sp_'+key):perform(lambda:svc.submit_participants(p['id'],p['revision'],period,v['revision'],rows),'Participantes confirmados. Gestión Humana puede continuar.')
                except RuleError as ex:st.error(str(ex))
        else:
            if not p.get('participants'):st.warning('Expediente anterior sin participantes estructurados. Solicita a Coordinación devolver la actividad de participantes.');return
            st.info('Elige los meses completos que corresponden a la evaluación. Para cortes parciales, utiliza las faltas reales del intervalo y documenta el ajuste. La suma de planilla es sugerida, no un descuento automático.')
            a,b=st.columns(2);start=a.text_input('Mes inicial (AAAA-MM)',p['period'],key='att_start_'+key);end=b.text_input('Mes final (AAAA-MM)',p['period'],key='att_end_'+key)
            try:months=month_range(start,end)
            except RuleError as ex:st.error(str(ex));return
            missing=[m for m in months if m not in state.get('payrolls',{})]
            if missing:st.warning('Sin planilla en '+', '.join(missing)+'. Completa faltas verificadas y sustento; nunca se asume cero.')
            st.download_button('01 · Descargar formato de asistencia precargado',xlsx_template('Asistencia',p,state,start=start,end=end),file_name=f'{p["id"]}_02_Asistencia.xlsx',mime='application/vnd.openxmlformats-officedocument.spreadsheetml.sheet',key='datt_'+key)
            upload=st.file_uploader('02 · Subir asistencia completada',type=['xlsx'],key='uatt_'+key+'_'+start+'_'+end)
            if upload:
                try:
                    rows=parse_template(upload.getvalue(),'Asistencia',p,state,start=start,end=end);valid=validate_attendance(state,p,rows,start,end);st.success(f'{len(valid)} registros de asistencia validados.')
                    st.dataframe([{'DNI':r['dni'],'Lote':lots[r['lot']]['code'],'Sugeridas':r['suggested'],'Computables':r['faltas'],'Sustento':r['note']} for r in valid],hide_index=True,use_container_width=True)
                    confirmed=st.checkbox('Confirmo que las faltas computables corresponden al intervalo real del bono y que los ajustes están sustentados.',key='ca_'+key+'_'+hashlib.sha256(upload.getvalue()).hexdigest()[:12])
                    if st.button('03 · Confirmar asistencia',type='primary',disabled=not confirmed,key='sa_'+key):perform(lambda:svc.submit_attendance(p['id'],p['revision'],start,end,rows),'Asistencia confirmada. Control de Gestión puede continuar.')
                except RuleError as ex:st.error(str(ex))
        with st.expander('Registrar una observación sin avanzar'):
            why=st.text_area('Motivo',max_chars=500,key='struct_obs_'+key)
            if st.button('Guardar observación',key='obs_'+key):perform(lambda:svc.change(p['id'],p['revision'],'OBSERVE',why),'Observación registrada.')

    nav=st.session_state.rt_nav
    if nav=='Centro de gestión':
        hero('Centro de gestión de bonos','Seguimiento mensual, responsables y avance de los incentivos.')
        ps=filter_processes('home'); cs=st.columns(4)
        for col,label,val in zip(cs,['Expedientes','En gestión','Vencidos','Pagos registrados'],[len(ps),sum(p['status']=='En gestión' for p in ps),sum(status(p)=='Vencido' or (p['status']=='En gestión' and date_today()>due(p['period'],len(p['done']))) for p in ps),sum(p['status']=='Pagado registrado' for p in ps)]):col.metric(label,val)
        st.subheader('Mi bandeja de actividades');mine=[p for p in ps if p['status']=='En gestión' and STEPS[len(p['done'])][2]==u['role']]
        if mine:cards(mine)
        else:st.info('No tienes actividades asignadas en esta selección.')
        st.subheader('Seguimiento por granja');
        for f in farms:
            local=[p for p in ps if p['farm']==f]
            with st.container(border=True):
                a,b,c=st.columns([2,2,1]);a.markdown('**'+f+'**');a.caption('12 galpones');b.caption(f'{len(local)} expedientes · {sum(p["status"]=="Pagado registrado" for p in local)} pagos registrados');c.progress(sum(len(p['done']) for p in local)/(9*len(local)) if local else 0)
        create_process_ui()
    elif nav=='Flujo de bonos':
        hero('Flujo de bonos','Días 13 al 21 · El cronograma admite atención anticipada.');ps=filter_processes('flow',True)
        if not ps:cards(ps)
        for p in ps:
            with st.container(border=True):
                st.markdown(f"**{p['farm']} · {p['type']}**");st.caption(f"{p['period']} · Lotes {labels(p)} · {status(p)}");timeline(p)
                if st.button('Gestionar actividad',key='flow_'+p['id']):go(p)
        create_process_ui()
    elif nav=='Granjas y lotes':
        hero('Granjas y lotes','Catálogo de 48 galpones y registro libre de lotes.');farm=st.selectbox('Granja',farms,key='catalog_farm');local=[v for v in lots.values() if v['farm']==farm]
        for start in range(1,13,4):
            for col,i in zip(st.columns(4),range(start,start+4)):
                g=f'G-{i:02}';members=[v['code'] for v in local if g in v['galpones']];shown=', '.join(members[:5]) if members else 'Sin lotes registrados';suffix=f' +{len(members)-5}' if len(members)>5 else ''
                with col:st.markdown(f'<div class="galpon"><span class="n">GALPÓN</span><br><b>{g}</b><p>{esc(shown+suffix)}</p><p>{len(members)} lote(s) histórico(s)</p></div>',unsafe_allow_html=True)
        st.caption('Los galpones representan el catálogo y el historial de asociaciones, no la ocupación actual.')
        if can_create:
            with st.expander('＋ Registrar lote',expanded=not local):
                with st.form('lot_create'):
                    code=st.text_input('Código de lote',max_chars=60,placeholder='Ej. 228 o PR-2026-001');gs=st.multiselect('Galpones asociados',[f'G-{i:02}' for i in range(1,13)]);gen=st.selectbox('Genética',['Por confirmar','ROSS','COBB'])
                    if st.form_submit_button('Guardar lote',type='primary'):perform(lambda:svc.create_lot(farm,code,gs,gen),'Lote registrado y guardado.')
        st.subheader('Lotes registrados');st.dataframe([{'Lote':v['code'],'Genética':v['genetic'],'Galpones':', '.join(v['galpones']),'Registro':v['created'][:10],'Expedientes':sum(v['id'] in p['lots'] for p in processes.values())} for v in local],hide_index=True,use_container_width=True)
    elif nav=='Expedientes':
        hero('Expedientes de bonos','Un solo lugar para consultar y continuar cada proceso.');create_process_ui();ps=filter_processes('exp',True)
        if not ps:cards(ps)
        else:
            ids=[p['id'] for p in ps];selected=st.session_state.get('rt_selected')
            if st.session_state.get('exp_select') not in ids:st.session_state.pop('exp_select',None)
            pid=st.selectbox('Selecciona expediente',ids,index=ids.index(selected) if selected in ids else 0,format_func=lambda k:f"{processes[k]['farm']} | {processes[k]['type']} | {labels(processes[k])} | {processes[k]['period']}",key='exp_select')
            p=processes[pid];st.session_state.rt_selected=pid
            with st.container(border=True):
                st.markdown('### '+p['type']);st.caption(p['id']+' · '+p['farm']+' · '+p['period']+' · Lotes '+labels(p));a,b,c=st.columns(3);a.metric('Avance',f'{len(p["done"])}/9');b.metric('Revisión',p['revision']);c.write('**'+status(p)+'**');c.caption(nextstep(p));st.progress(len(p['done'])/9);timeline(p)
                if p['note']:st.write('Comentario: '+p['note'])
                if p['observation']:st.warning('Observación vigente: '+p['observation']['evidence'])
                if p.get('closure'):st.info('Motivo de cierre: '+p['closure']['evidence'])
            if p['status']=='En gestión':
                i=len(p['done']);day,name,role,hint=STEPS[i];st.subheader('Siguiente actividad · '+name);st.caption(ROLES[role]+' · Fecha planificada: '+due(p['period'],i).strftime('%d/%m/%Y'));st.info(hint)
                if i>=4:st.caption('V1.1 registra constancias externas de cálculo, aprobación y pago. No calcula importes ni autoriza pagos.')
                if i in (2,3) and u['role']==role:structured_step(p,i)
                elif u['role']==role:
                    with st.form('action_'+pid+'_'+str(p['revision'])):
                        evidence=st.text_area('Referencia verificable o motivo de observación (sin DNI ni importes)',max_chars=500);confirmed=st.checkbox('Confirmo que he realizado y verificado esta actividad fuera del sistema.')
                        a,b=st.columns(2);complete=a.form_submit_button('Marcar realizado',type='primary');observe=b.form_submit_button('Registrar observación')
                        if complete:
                            if not confirmed:st.error('Confirma la actividad antes de marcarla realizada.')
                            else:perform(lambda:svc.change(pid,p['revision'],'COMPLETE',evidence),'Actividad registrada. El siguiente responsable ya puede continuar.')
                        if observe:perform(lambda:svc.change(pid,p['revision'],'OBSERVE',evidence),'Observación registrada; el flujo permanece en esta actividad.')
                else:st.caption('Solo el responsable asignado puede completar u observar esta actividad.')
                if u['role']=='coordinador_cg':
                    with st.expander('Devoluciones y cierre sin pago'):
                        options=(['Devolver actividad anterior'] if i else [])+(['Cancelar expediente','No aplica pago'] if i<8 else [])
                        if options:
                            with st.form('reopen_'+pid+'_'+str(p['revision'])):
                                action=st.selectbox('Acción',options);target=st.selectbox('Actividad a devolver',list(range(i)),format_func=lambda j:STEPS[j][1]) if i else None;why=st.text_area('Sustento obligatorio',max_chars=500);accept=st.checkbox('Entiendo que la devolución invalida las actividades posteriores.')
                                if st.form_submit_button('Confirmar decisión'):
                                    if not accept:st.error('Confirma la decisión.')
                                    else:perform(lambda:svc.change(pid,p['revision'],{'Devolver actividad anterior':'REOPEN','Cancelar expediente':'CANCEL','No aplica pago':'NOT_APPLICABLE'}[action],why,target),'Decisión registrada con trazabilidad.')
            personal_summary(p)
            st.subheader('Actividades realizadas');st.dataframe([{'Actividad':STEPS[d['step']][1],'Responsable':d['actor'],'Fecha':d['at'],'Referencia':d['evidence']} for d in p['done']],hide_index=True,use_container_width=True)
            with st.expander('Historial de este expediente'):
                st.dataframe([{'Revisión':e['revision'],'Evento':e['event_type'],'Usuario':e['actor'],'Fecha':e['timestamp'],'Detalle':json.loads(e['payload_json']).get('evidence',e['event_type'])} for e in state['events'] if e['entity_id']==pid],hide_index=True,use_container_width=True)
    elif nav=='Maestro de personal':
        show_personal()
    elif nav=='Histórico y auditoría':
        hero('Histórico y auditoría','Consulta el estado de los expedientes y el diario de operaciones.');ps=filter_processes('history',True)
        rows=[{'Expediente':p['id'],'Periodo':p['period'],'Granja':p['farm'],'Tipo':p['type'],'Lotes':labels(p),'Estado':status(p),'Avance':f'{len(p["done"])}/9','Siguiente':nextstep(p)} for p in ps];st.dataframe(rows,hide_index=True,use_container_width=True)
        if u['role'] in ('admin','coordinador_cg','gg'):
            ids={p['id'] for p in ps};st.subheader('Diario de expedientes seleccionados');st.dataframe([{'Fecha':e['timestamp'],'Expediente':e['entity_id'],'Acción':e['event_type'],'Revisión':e['revision'],'Usuario':e['actor'],'Sustento':json.loads(e['payload_json']).get('evidence',e['event_type'])} for e in state['events'] if e['entity_id'] in ids],hide_index=True,use_container_width=True)
    elif nav=='Más herramientas':
        hero('Más herramientas','Configuración, integridad y alcance de esta versión.')
        st.subheader('Calendario y responsables');st.dataframe([{'Día':d,'Actividad':n,'Responsable':ROLES[r]} for d,n,r,h in STEPS],hide_index=True,use_container_width=True)
        st.subheader('Estado de la base');st.write('Modo: '+('SQLite local de práctica' if DEMO else 'Google Sheets · RT1_Granjas / RT1_Registro'));st.caption('Lectura y reconstrucción del diario completadas. Esto no certifica concurrencia distribuida ni seguridad de los permisos del libro.')
        if st.button('Actualizar información',type='primary'):st.rerun()
        if not DEMO and u['role']=='admin':
            st.subheader('Usuarios autorizados');users=load_users(st.secrets['reprotrack_auth']['users']);st.dataframe([{'Usuario':v['login'],'Nombre':v['name'],'Perfil':ROLES[v['role']],'Granja':v['farm']} for v in users.values()],hide_index=True,use_container_width=True);st.caption('Alta, baja y cambio de permisos desde Secrets; no se guardan contraseñas en Sheets.')
        st.subheader('Próximas integraciones');st.write('V1.1 · Personal, participación y asistencia disponibles. V1.2 · Motor de cálculo conciliado. V1.3 · Aprobación digital y notificaciones automáticas.');st.warning('Esta versión no emite autorizaciones de pago ni envía correos. Solo registra seguimiento y constancias de actividades externas.')
    st.markdown('<div class="footer">GRUPO DON POLLO · CONTROL DE GESTIÓN &nbsp; | &nbsp; ReproTrack V1.1 · Personal y seguimiento</div>',unsafe_allow_html=True)
