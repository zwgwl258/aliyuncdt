"""Inventory and guarded IP changes. Session cookies stay in memory."""
import asyncio, ipaddress, json, os
import re
import httpx
from http.cookiejar import CookieJar
from contextlib import asynccontextmanager

SITE='https://yoomiao.com'
STATES={'running':'运行中','stopped':'已停止','starting':'启动中','stopping':'停止中'}

class SyncError(Exception):
    pass

class AuthError(SyncError):
    pass

class Expired(AuthError):
    pass

def credentials(path,token=None,values=None):
    from cryptography.fernet import Fernet
    if values is not None and not path.exists():
        with os.fdopen(os.open(path,os.O_WRONLY|os.O_CREAT|os.O_EXCL,0o600),'wb') as f:
            f.write(Fernet.generate_key())
    cipher=Fernet(path.read_bytes())
    if values is not None:
        return cipher.encrypt(json.dumps(values).encode()).decode()
    return json.loads(cipher.decrypt(token.encode()))

@asynccontextmanager
async def exchange(session,method,url,timeout=20,**kwargs):
    call=session.post if method=='POST' else session.get
    response=await asyncio.wait_for(call(url,timeout=timeout,**kwargs),timeout)
    if not getattr(session,'cdt_logged',False):
        print('代理商连接协议：'+response.http_version,flush=True)
        session.cdt_logged=True
    yield response

async def request(session,method,path,**kwargs):
    async with exchange(session,method,SITE+path,**kwargs) as response:
        if method=='GET' and response.status_code==401:
            raise Expired('会话已失效。')
        if response.status_code!=200:
            if response.status_code in (401,403,429) or (method=='POST' and response.status_code<500):
                raise AuthError('认证或权限受限：HTTP '+str(response.status_code))
            raise SyncError(('登录' if method=='POST' else '读取实例')+'失败：HTTP '+str(response.status_code))
        result=response.json()
        if method=='GET' and result.get('code') in (401,'401'):
            raise Expired('会话已失效。')
        if result.get('code')!=200:
            if path=='/api/ecs/refresh' and str(result.get('code')) not in ('403','429'):
                raise SyncError('实例状态刷新失败。')
            raise AuthError('登录未通过，请核对账号密码或验证要求。' if method=='POST' else '实例列表请求未通过，请检查会话与读取权限。')
        return result['data']

def identity(data,id_field,account):
    if (not isinstance(data,dict) or type(data.get(id_field)) is not int
            or data.get('username')!=account or not isinstance(data.get('role'),str)
            or not data['role'].strip()):
        raise AuthError('代理商身份资料不完整或账号不符，已停止本轮操作。')
    return data[id_field],data['username'],data['role']

async def verify_identity(session,account,expected):
    current=await request(session,'GET','/api/current_user')
    if identity(current,'id',account)!=expected:
        raise AuthError('代理商账号 ID 或角色与登录记录不符，已停止本轮操作。')

async def inventory(account,password,jar=None,reconcile=None,user_agent=''):
    if jar is None:jar=CookieJar()
    async with httpx.AsyncClient(http2=True,timeout=20,trust_env=False,cookies=jar) as session:
        if user_agent:session.headers['User-Agent']=user_agent
        expected=getattr(jar,'cdt_identity',None)
        if expected and 'cookie' in session.build_request('GET',SITE+'/api/instances').headers:
            try:
                await verify_identity(session,account,expected)
                return await read_pages(session,reconcile)
            except Expired:
                jar.clear()
        user=await request(session,'POST','/api/login',json={'username':account,'password':password})
        expected=identity(user,'user_id',account)
        await verify_identity(session,account,expected)
        jar.cdt_identity=expected
        return await read_pages(session,reconcile)

def field(item,*names):
    return next((item[k] for k in names if item.get(k) not in (None,'','-','—')),None)


async def read_pages(session,reconcile=None):
    regions={}
    meters={}
    rows={}
    page=1
    while True:
        data=await request(session,'GET','/api/instances',params={
            'page':page,'sort_column':'created_at','sort_order':'desc'})
        if not isinstance(data,dict):raise SyncError('实例列表缺少分页信息。')
        items=field(data,'items','list','instances')
        if page==1:
            total,pages=data.get('total'),data.get('pages')
            if not (type(total) is int and type(pages) is int and 0<=total<=10000 and
                    (1<=pages<=total if total else pages in (0,1))):
                raise SyncError('实例总数或分页信息不符合预期。')
        if (data.get('page')!=page or data.get('total')!=total or data.get('pages')!=pages or
                not isinstance(items,list) or (total and not items)):
            raise SyncError('同步期间分页发生变化，请重新同步。')
        for item in items:
            if not isinstance(item,dict):raise SyncError('实例记录格式异常。')
            key=field(item,'instance_id','ecs_id')
            if not key:
                key=next((v for v in (item.get('id'),item.get('uuid')) if isinstance(v,str) and v.startswith('i-')),None)
            if not isinstance(key,str) or not re.fullmatch('i-[a-zA-Z0-9]{1,100}',key) or key in rows:
                raise SyncError('实例 ID 无效或重复，请重新同步。')
            regions[key]=field(item,'region','region_id','zone_region')
            try:
                used,quota=float(item['traffic_used']),float(item['traffic_total'])
                if (0<=used<1e9 and 0<quota<1e9 and type(item['traffic_used']) is not bool
                        and type(item['traffic_total']) is not bool):
                    meters[key]=(used,quota,item.get('traffic_exceeded') is False)
            except (KeyError,ValueError,TypeError,OverflowError):pass
            ip=field(item,'public_ip','eip','public_ip_address')
            if ip is None:
                fallback=item.get('ip')
                if isinstance(fallback,str) and fallback not in ('','-','—'):
                    addr=ipaddress.ip_address(fallback)
                    if addr.is_global and not addr.is_multicast:ip=fallback
            if ip and not isinstance(ip,str):raise SyncError('公网 IP 类型无效。')
            ip=str(ipaddress.ip_address(ip)) if ip and ip not in ('-','—') else ''
            state=item['status']
            if not isinstance(state,str) or len(state)>40:raise SyncError('实例状态格式异常。')
            rows[key]=[key,ip,STATES.get(state.lower(),state),
                       item.get('created_at') or '',item.get('expired_time') or '']
        if page>=pages:break
        page+=1
    if len(rows)!=total:raise SyncError('已读取数量与平台总数不符。')
    result=list(rows.values())
    if reconcile:
        await reconcile(session,result,regions,meters)
    return result

async def refresh_power(session,row,region):
    if not isinstance(region,str) or not region.strip():return False
    try:
        data=await request(session,'GET','/api/ecs/refresh',
                           params={'instance_id':row[0],'region':region},timeout=8)
    except AuthError:
        raise
    except (SyncError,httpx.HTTPError,asyncio.TimeoutError,ValueError,KeyError,TypeError,AttributeError):
        return False
    if not isinstance(data,dict) or data.get('instance_id',row[0])!=row[0]:return False
    status=data.get('status')
    if not isinstance(status,str) or not status.strip() or len(status)>40:return False
    row[2]=STATES.get(status.lower(),status)
    return True


def change_error(result):
    # Only fixed labels and numeric codes leave this function, never raw provider text.
    code=str(result.get('code',''))
    label='平台错误码 '+code if re.fullmatch('[0-9]{1,6}',code) else '平台未确认成功'
    fields=[result[k][:1024].lower() for k in ('msg','message','detail','error')
            if isinstance(result.get(k),str) and result[k].strip()]
    message='\n'.join(fields)
    for hint,pattern in [('来源校验失败','csrf|origin|referer|来源|跨站'),
                         ('登录状态异常','登录|会话|session|unauthenticated'),
                         ('参数异常','参数|parameter|invalid argument'),
                         ('频率受限','频繁|限流|too many|rate limit'),('额度限制','额度|次数|quota'),
                         ('流量限制','流量|traffic'),('到期限制','到期|expire'),
                         ('任务进行中','进行中|处理中|in progress'),('超时','超时|timeout'),
                         ('权限受限','权限|无权|禁止|forbidden|denied')]:
        if re.search(pattern,message):
            label+=' · '+hint
            break
    # Keep only the diagnostic clause, never identifiers, credentials or echoed payloads.
    clause=re.split(r'密码|密钥|令牌|账号|邮箱|手机|用户名|token|cookie|password|authorization|secret|bearer|https?://|[<>{}\r\n]',fields[0] if fields else '',1)[0]
    parts=re.findall(r'[\u4e00-\u9fff]{2,}',clause)
    text='…'.join(x for x in parts if re.search('失败|异常|拒绝|不允许|错误|权限|禁止|限制|验证|无权|频繁|登录|不足|过期|无法|次数|不支持|未开启|不合法|无效|不匹配|操作|认证|到期|安全|绑定|需要',x))[:90]
    return label+(' · '+text if text else '')

def response_info(response):
    kind=response.headers.get('content-type','').split(';',1)[0].strip().lower()
    if kind not in ('text/html','text/plain','application/json','application/problem+json'):kind='其他'
    info=f'HTTP {response.status_code} · {kind} · 协议 {response.http_version}'
    for name in ('X-Request-ID','X-Trace-ID','CF-Ray'):
        value=response.headers.get(name,'')
        if re.fullmatch('[a-zA-Z0-9_-]{6,80}',value):
            info+=f' · {name}={value}'
            break
    return info

async def confirm_target(session,key,region,old):
    fresh={}
    async def capture(_,rows,regions,meters):
        fresh.update(regions)
    try:
        rows=await asyncio.wait_for(read_pages(session,capture),25)
    except (SyncError,asyncio.TimeoutError,httpx.HTTPError,ValueError,TypeError,KeyError,AttributeError):
        return False
    return (fresh.get(key)==region and sum(row[1]==old for row in rows)==1
            and any(row[:3]==[key,old,'运行中'] for row in rows))


async def verify_change(session,key,old,expected):
    try:
        # Only poll after an acknowledged change. Never resubmit the write.
        attempts=6 if expected else 1
        loop=asyncio.get_running_loop()
        deadline=loop.time()+(60 if expected else 25)
        for attempt in range(1,attempts+1):
            if expected:await asyncio.sleep(3)
            remaining=deadline-loop.time()
            if remaining<=0:raise asyncio.TimeoutError
            rows=await asyncio.wait_for(read_pages(session),min(25,remaining))
            ip=next((r[1] for r in rows if r[0]==key),'')
            if ip and ip!=old:break
        else:
            reason='列表仍为旧 IP' if ip else '列表未找到公网 IP'
            return '',reason+(f' · 已核对 {attempts} 次' if expected else '')
        if expected and ip!=expected:return '','列表与换址响应不一致'
        addr=ipaddress.IPv4Address(ip)
        if not addr.is_global or addr.is_multicast or sum(r[1]==ip for r in rows)!=1:
            return '','公网 IP 无效或冲突'
        return ip,'平台列表已核实'+(f' · 第 {attempt} 次' if expected else '')
    except (SyncError,asyncio.TimeoutError,httpx.HTTPError,ValueError,TypeError,KeyError,AttributeError) as exc:
        return '','核对失败 · '+type(exc).__name__


def check_change_fields(key,region,old):
    if not isinstance(key,str) or not re.fullmatch(r'i-[a-zA-Z0-9]{1,100}',key):
        raise ValueError('instance_id')
    if not isinstance(region,str) or not re.fullmatch(r'[a-z][a-z0-9]*(?:-[a-z0-9]+)+',region) or len(region)>64:
        raise ValueError('region')
    try:
        addr=ipaddress.IPv4Address(old)
    except ValueError:
        raise ValueError('eip') from None
    if not isinstance(old,str) or not addr.is_global or addr.is_multicast:
        raise ValueError('eip')
    return f'instance_id=i-***{key[-4:] if len(key)>6 else ""} · region={region} · eip={old.split(".")[0]}.*.*.{old.split(".")[-1]}'


async def change_ip(session,key,region,old,pause):
    # Never replay an ambiguous write, including on session expiry.
    try:
        headers={'Origin':SITE,'Referer':SITE+'/instances','Accept':'*/*','Content-Type':'application/json',
                 'Sec-Fetch-Dest':'empty','Sec-Fetch-Mode':'cors','Sec-Fetch-Site':'same-origin'}
        async with exchange(session,'POST',SITE+'/api/ecs/change_ip',timeout=120,
                                headers=headers,
                                json=dict(instance_id=key,region=region,eip=old)) as response:
            info=response_info(response)
            if response.status_code==403:pause()
            try:
                result=response.json()
            except (ValueError,httpx.HTTPError,asyncio.TimeoutError) as exc:
                return '',info+' · '+type(exc).__name__
            if not isinstance(result,dict):return '',info+' · 响应格式异常'
            if response.status_code!=403 and str(result.get('code')).strip()=='403':pause()
            if response.status_code!=200 or result.get('code')!=200:return '',info+' · '+change_error(result)
            if not result.get('ip_address'):return '','平台未返回新 IP'
            new=ipaddress.IPv4Address(result.get('ip_address',''))
            if new.is_global and str(new)!=old:return str(new),''
            return '','未返回不同的公网 IP'
    except (asyncio.TimeoutError,httpx.HTTPError,ValueError,TypeError,AttributeError) as exc:
        return '',type(exc).__name__


async def manual_power(session,rows,regions,target):
    action,key,ip=target
    title,expected,final,path={'power-on':('开机',('已停止','已关机'),'运行中','/api/ecs/start'),
                               'power-off':('关机',('运行中',),'已停止','/api/ecs/stop')}[action]
    matches=[row for row in rows if row[0]==key and row[1]==ip]
    region=regions.get(key)
    if len(matches)!=1 or not isinstance(region,str) or not region.strip():
        return '实例信息已变化，未提交。'
    row=matches[0]
    if not await refresh_power(session,row,region) or row[2] not in expected:
        return '电源状态已变化或未能核实，未提交。'
    # Never propagate Expired after a write: inventory may retry a read with fresh login.
    try:
        async with exchange(session,'POST',SITE+path,timeout=30,
                                json=dict(instance_id=key,region=region)) as response:
            if response.status_code!=200:return f'{title}未确认：HTTP {response.status_code}，请核对状态。'
            result=response.json()
            if not isinstance(result,dict) or result.get('code')!=200:
                return title+'未确认：'+(change_error(result) if isinstance(result,dict) else '响应异常')
    except (httpx.HTTPError,asyncio.TimeoutError,ValueError):
        return title+'结果未知，请先核对状态，不要重复提交。'
    for delay in (2,4,6):
        await asyncio.sleep(delay)
        try:
            if await refresh_power(session,row,region) and (row[2]==final or (action=='power-off' and row[2]=='已关机')):
                return title+'成功，已核实。'
        except SyncError:
            break
    row[2]=title+'待核实'
    return title+'请求已受理，电源状态待核实，请稍后同步。'


async def start_instance(session,key,region):
    try:
        async with exchange(session,'POST',SITE+'/api/ecs/start',timeout=8,
                                json=dict(instance_id=key,region=region)) as response:
            if response.status_code!=200:return '待核实'
            result=response.json()
            if result.get('code')==200:return '开机中'
            return '拒绝' if result.get('code') in (400,409) else '待核实'
    except (httpx.HTTPError,asyncio.TimeoutError,ValueError,AttributeError):
        return '待核实'
