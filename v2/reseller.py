"""Inventory and guarded IP changes. Session cookies stay in memory."""
import asyncio, ipaddress, json, os
import re
import aiohttp
from yarl import URL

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

async def request(session,method,path,**kwargs):
    async with session.request(method,SITE+path,allow_redirects=False,**kwargs) as response:
        if method=='GET' and response.status==401:
            raise Expired('会话已失效。')
        if response.status!=200:
            if response.status in (401,403,429) or (method=='POST' and response.status<500):
                raise AuthError('认证或权限受限：HTTP '+str(response.status))
            raise SyncError(('登录' if method=='POST' else '读取实例')+'失败：HTTP '+str(response.status))
        result=await response.json()
        if method=='GET' and result.get('code') in (401,'401'):
            raise Expired('会话已失效。')
        if result.get('code')!=200:
            if path=='/api/ecs/refresh' and str(result.get('code')) not in ('403','429'):
                raise SyncError('实例状态刷新失败。')
            raise AuthError('登录未通过，请核对账号密码或验证要求。' if method=='POST' else '实例列表请求未通过，请检查会话与读取权限。')
        return result['data']

async def inventory(account,password,jar=None,reconcile=None):
    timeout=aiohttp.ClientTimeout(total=20)
    async with aiohttp.ClientSession(timeout=timeout,trust_env=False,cookie_jar=jar) as session:
        if session.cookie_jar.filter_cookies(URL(SITE+'/api/instances')):
            try:
                return await read_pages(session,reconcile)
            except Expired:
                session.cookie_jar.clear()
        user=await request(session,'POST','/api/login',json={'username':account,'password':password})
        if not isinstance(user,dict) or 'user_id' not in user:
            raise AuthError('无法确认登录成功。')
        return await read_pages(session,reconcile)

async def read_pages(session,reconcile=None):
    regions={}
    meters={}
    rows={}
    page=1
    while True:
        data=await request(session,'GET','/api/instances',params={
            'page':page,'sort_column':'created_at','sort_order':'desc'})
        if page==1:
            total,pages=data['total'],data['pages']
            if not (type(total) is int and type(pages) is int and 0<=total<=10000 and
                    (1<=pages<=total if total else pages in (0,1))):
                raise SyncError('实例总数或分页信息不符合预期。')
        if (data['page']!=page or data['total']!=total or data['pages']!=pages or
                not isinstance(data['items'],list) or (total and not data['items'])):
            raise SyncError('同步期间分页发生变化，请重新同步。')
        for item in data['items']:
            key=item['instance_id']
            if not re.fullmatch('i-[a-zA-Z0-9]{1,100}',key) or key in rows:
                raise SyncError('实例 ID 无效或重复，请重新同步。')
            regions[key]=item.get('region')
            try:
                used,total=float(item['traffic_used']),float(item['traffic_total'])
                if (0<=used<1e9 and 0<total<1e9 and type(item['traffic_used']) is not bool
                        and type(item['traffic_total']) is not bool):
                    meters[key]=(used,total,item.get('traffic_exceeded') is False)
            except (KeyError,ValueError,TypeError,OverflowError):pass
            ip=item['public_ip']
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
    except (SyncError,aiohttp.ClientError,asyncio.TimeoutError,ValueError,KeyError,TypeError,AttributeError):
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
    message=str(result.get('msg',''))[:2048].lower()
    for hint,pattern in [('登录失效','登录|session expired'),('权限受限','权限|forbidden|denied'),
                         ('频率受限','频繁|限流|too many'),('额度限制','额度|次数|quota'),
                         ('流量限制','流量|traffic'),('即将到期','到期|expire'),
                         ('任务进行中','进行中|处理中|in progress'),('超时','超时|timeout')]:
        if re.search(pattern,message):return label+' · '+hint
    return label

async def verify_change(session,key,old,expected):
    try:
        rows=await asyncio.wait_for(read_pages(session),25)
        ip=next((r[1] for r in rows if r[0]==key),'')
        if not ip:return '','列表未找到公网 IP'
        if ip==old:return '','列表仍为旧 IP'
        if expected and ip!=expected:return '','列表与换址响应不一致'
        addr=ipaddress.IPv4Address(ip)
        if not addr.is_global or addr.is_multicast or sum(r[1]==ip for r in rows)!=1:
            return '','公网 IP 无效或冲突'
        return ip,'平台列表已核实'
    except (SyncError,asyncio.TimeoutError,aiohttp.ClientError,ValueError,TypeError,KeyError,AttributeError) as exc:
        return '','核对失败 · '+type(exc).__name__


async def change_ip(session,key,region,old):
    # Never replay an ambiguous write, including on session expiry.
    try:
        headers={'Origin':SITE,'Referer':SITE+'/instances','Accept':'*/*','Content-Type':'application/json',
                 'Sec-Fetch-Dest':'empty','Sec-Fetch-Mode':'cors','Sec-Fetch-Site':'same-origin'}
        async with session.post(SITE+'/api/ecs/change_ip',allow_redirects=False,timeout=aiohttp.ClientTimeout(total=120),
                                headers=headers,
                                json=dict(instance_id=key,region=region,eip=old)) as response:
            if response.status!=200:
                label=f'HTTP {response.status}'
                if response.content_type=='application/json':
                    result=await response.json()
                    if isinstance(result,dict):label+=' · '+change_error(result)
                return '',label
            result=await response.json()
            if result.get('code')!=200:return '',change_error(result)
            if not result.get('ip_address'):return '','平台未返回新 IP'
            new=ipaddress.IPv4Address(result.get('ip_address',''))
            if new.is_global and str(new)!=old:return str(new),''
            return '','未返回不同的公网 IP'
    except (asyncio.TimeoutError,aiohttp.ClientError,ValueError,TypeError,AttributeError) as exc:
        return '',type(exc).__name__


async def start_instance(session,key,region):
    try:
        async with session.post(SITE+'/api/ecs/start',allow_redirects=False,timeout=8,
                                json=dict(instance_id=key,region=region)) as response:
            if response.status!=200:return '待核实'
            result=await response.json()
            if result.get('code')==200:return '开机中'
            return '拒绝' if result.get('code') in (400,409) else '待核实'
    except (aiohttp.ClientError,asyncio.TimeoutError,ValueError,AttributeError):
        return '待核实'
